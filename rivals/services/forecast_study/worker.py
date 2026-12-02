import base64
import json
import zlib

from datetime import datetime

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from rivals.models import (
    AchievementEvent,
    ForecastObservation,
    FplSnapshot,
    GameweekForecast,
)
from ..gameweek_context_service import GameweekContextService
from ..gameweek_forecast_service import EXPERIMENT_VERSION, publish_forecast
from ..calibrated_component_forecast import CalibratedComponentForecast
from .engine import VERSION, LABEL_FIELDS, fingerprint, freeze, predict
from .evaluation import source_coverage
from ..forecast_promotion_policy import promotion_policy


def capture(context, guard=None):
    now = timezone.now()
    origin = GameweekForecast.objects.filter(
        season=context["season"],
        gameweek=context.get("decision_gameweek"),
        version=EXPERIMENT_VERSION,
        deadline__gt=now,
        captured_at__lte=now,
    ).first()
    if not origin:
        return False
    targets = [
        f["id"]
        for f in origin.inputs["fixtures"]
        if f.get("event") in range(origin.gameweek, min(39, origin.gameweek + 6))
        and "id" in f
    ]
    observations = ForecastObservation.objects.filter(
        Q(kind="match") | Q(kind__in=("market", "override"), data__fixture__in=targets),
        season=origin.season,
        observed_at__lte=now,
    ).order_by("observed_at", "pk")
    # Keep every quote in the source archive. Only the latest applicable quote and
    # override per fixture belong in a single frozen model input.
    observed = {}
    for o in observations.iterator(chunk_size=50):
        key = (
            (
                o.kind,
                o.data.get("fixture"),
                o.data.get("player"),
                o.data.get("kickoff_time"),
            )
            if o.kind != "match"
            else (o.kind, o.identity)
        )
        observed[key] = {
            "kind": o.kind,
            "observed_at": o.observed_at.isoformat(),
            **o.data,
        }
    source = origin.inputs.copy()
    source["captured_at"] = now.isoformat()
    prior = (
        GameweekForecast.objects.filter(
            version__in=(EXPERIMENT_VERSION, "forecast-experiment-v4"),
            season=origin.season,
            gameweek__lt=origin.gameweek,
            deadline__lt=now,
        )
        .order_by("-gameweek", "-version")
        .values_list("inputs__players", flat=True)
        .first()
    )
    if prior:
        keys = (
            "penalties_order",
            "direct_freekicks_order",
            "corners_and_indirect_freekicks_order",
        )
        previous = {p["id"]: tuple(p.get(k) for k in keys) for p in prior}
        source["changed_takers"] = [
            str(p["id"])
            for p in source["players"]
            if p["id"] in previous
            and tuple(p.get(k) for k in keys) != previous[p["id"]]
        ]

    frame = freeze(source, observed.values())
    # Preserve exactly the selected v12 calculation, including whole-week clipping
    # and the availability/history inputs used by the contemporaneous control.
    reference = CalibratedComponentForecast(
        source["players"],
        source["fixtures"],
        source["scoring_gameweek"],
        teams=source["teams"],
        histories=source["histories"],
        season=source["season"],
        parameters=source["revised_parameters"],
    )
    frame["reference_forecasts"] = {
        str(w): {str(pid): reference.points(pid, w) for pid in reference.players}
        for w in range(origin.gameweek, min(39, origin.gameweek + 6))
    }
    frame["reference_forecasts"][str(origin.gameweek)] = origin.predictions[
        reference.version
    ]
    frame["source_times"] = source.get(
        "source_times", {"fpl_capture": origin.captured_at.isoformat()}
    )
    frame["promotion_policy"] = promotion_policy(VERSION)
    frame["fpl_observed_at"] = origin.captured_at.isoformat()
    frame["model_fingerprint"] = fingerprint(frame["parameters"])
    predictions = predict(frame)
    frame["source_coverage_by_target"] = {
        week: source_coverage(target) for week, target in predictions.items()
    }
    return publish_forecast(
        {"frame": frame, "predictions": pack(predictions), "selections": {}},
        publication_guard=guard,
        version=VERSION,
    )


def collect_labels(api, bootstrap, season, guard=None, *, fixtures=None):
    """Merge verified final rows as player histories arrive, including explicit zeroes."""
    origins = GameweekForecast.objects.filter(
        season=season, version__in=(VERSION, "forecast-study-v1")
    ).values_list("gameweek", "inputs__players")
    pools = {}
    for origin, players in origins:
        ids = {str(p["id"]) for p in (players or [])}
        for week in range(origin, min(39, origin + 6)):
            pools.setdefault(week, set()).update(ids)
    finals = {}
    boundary = timezone.now()
    finalised = dict(
        AchievementEvent.objects.filter(
            season=season, finished=True, data_checked=True, finalised_at__isnull=False
        ).values_list("gameweek", "finalised_at")
    )
    if fixtures is None:
        fixtures = api.fetch_fixtures_data() or []
    finished_weeks = {f.get("event") for f in fixtures if f.get("finished")} - {
        f.get("event") for f in fixtures if not f.get("finished")
    }
    for e in bootstrap.get("events", []):
        week = e["id"]
        if (
            week not in pools
            or week not in finished_weeks
            or not (e.get("finished") and e.get("data_checked"))
        ):
            continue
        with transaction.atomic():
            if guard:
                guard()
            final, _ = ForecastObservation.objects.get_or_create(
                season=season,
                kind="results",
                identity=str(week),
                defaults={
                    "observed_at": boundary,
                    "data": {"actual": {}, "fixtures": {}},
                },
            )
        finals[week] = final
    if not finals:
        return 0
    # A legacy publication can have a checked bootstrap but no durable event timestamp.
    if finals.keys() - finalised.keys():
        publication = (
            FplSnapshot.objects.filter(key="bootstrap", updated_at__lte=boundary)
            .values_list("updated_at", "payload__events")
            .first()
        )
        if publication:
            at, events = publication
            if GameweekContextService.derive(events or [], now=at)["season"] == season:
                for event in events:
                    week = event["id"]
                    if (
                        week in finals
                        and event.get("finished")
                        and event.get("data_checked")
                    ):
                        finalised.setdefault(week, min(at, finals[week].observed_at))
    # Scan each newly published player history once across all eligible weeks.
    since = {}
    for week, final in finals.items():
        start = finalised.setdefault(week, final.observed_at)
        # An older cursor may have skipped histories published before the first label pass.
        if final.data.get("history_start") == start.isoformat():
            since[week] = datetime.fromisoformat(final.data["history_cursor"])
        else:
            since[week] = start
    updates = {w: {} for w in finals}
    snapshots = FplSnapshot.objects.filter(
        key__startswith=f"element:{season}:",
        updated_at__gte=min(since.values()),
        updated_at__lt=boundary,
    )
    for key, at, payload in snapshots.values_list(
        "key", "updated_at", "payload"
    ).iterator(chunk_size=20):
        pid = key.rsplit(":", 1)[1]
        for r in payload.get("history", []):
            week = r.get("round")
            if (
                week not in finals
                or at < since[week]
                or any(r.get(k) in (None, "") for k in LABEL_FIELDS)
            ):
                continue
            updates[week].setdefault(str(r["fixture"]), {})[pid] = {
                k: r.get(k) for k in (*LABEL_FIELDS, "team_h_score", "team_a_score")
            }
    count = 0
    for week, final in finals.items():
        actual = {}
        if not final.data["actual"] or not pools[week] <= final.data["actual"].keys():
            payload = api.fetch_gameweek_live(week, season, force_refresh=True) or {}
            actual = {
                str(p["id"]): p["stats"]["total_points"]
                for p in payload.get("elements", [])
                if p.get("stats", {}).get("total_points") is not None
            }
        with transaction.atomic():
            if guard:
                guard()
            locked = ForecastObservation.objects.select_for_update().get(pk=final.pk)
            data = locked.data
            data["actual"].update(actual)
            for fid, rows in updates[week].items():
                data["fixtures"].setdefault(fid, {}).update(rows)
            data["history_start"] = finalised[week].isoformat()
            data["history_cursor"] = max(
                data.get("history_cursor", ""), boundary.isoformat()
            )
            locked.save(update_fields=["data"])
            count += bool(actual or updates[week])
    return count


def pack(predictions):
    data = json.dumps(predictions, separators=(",", ":"), allow_nan=False).encode()
    return {
        "format": "zlib-json-v1",
        "payload": base64.b64encode(zlib.compress(data, 3)).decode("ascii"),
    }


def unpack(predictions):
    if predictions.get("format") == "zlib-json-v1":
        return json.loads(zlib.decompress(base64.b64decode(predictions["payload"])))
    return predictions
