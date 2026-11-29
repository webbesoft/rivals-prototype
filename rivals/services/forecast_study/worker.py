from django.db import transaction
from django.utils import timezone

from rivals.models import ForecastObservation, FplSnapshot, GameweekForecast
from ..gameweek_forecast_service import EXPERIMENT_VERSION, publish_forecast
from .engine import VERSION, LABEL_FIELDS, fingerprint, freeze, predict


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
    observations = ForecastObservation.objects.filter(
        season=origin.season,
        kind__in=("market", "match", "override"),
        observed_at__lte=now,
    ).order_by("observed_at", "pk")
    source = dict(origin.inputs, captured_at=now.isoformat())
    frame = freeze(
        source,
        (
            {"kind": o.kind, "observed_at": o.observed_at.isoformat(), **o.data}
            for o in observations
        ),
    )
    frame["fpl_observed_at"] = origin.captured_at.isoformat()
    frame["model_fingerprint"] = fingerprint(frame["parameters"])
    return publish_forecast(
        {"frame": frame, "predictions": predict(frame), "selections": {}},
        publication_guard=guard,
        version=VERSION,
    )


def collect_labels(api, bootstrap, season, guard=None):
    """Merge verified final rows as player histories arrive, including explicit zeroes."""
    origins = list(
        GameweekForecast.objects.filter(season=season, version=VERSION).values_list(
            "gameweek", flat=True
        )
    )
    weeks = {w for origin in origins for w in range(origin, min(39, origin + 6))}
    finished = [
        e["id"]
        for e in bootstrap.get("events", [])
        if e.get("finished") and e.get("data_checked") and e["id"] in weeks
    ]
    if not finished:
        return 0
    count = 0
    for week in finished:
        with transaction.atomic():
            if guard:
                guard()
            final, _ = ForecastObservation.objects.get_or_create(
                season=season,
                kind="results",
                identity=str(week),
                defaults={
                    "observed_at": timezone.now(),
                    "data": {"actual": {}, "fixtures": {}},
                },
            )
        actual = final.data["actual"]
        if not actual:
            payload = api.fetch_gameweek_live(week, season, force_refresh=True) or {}
            actual = {
                str(p["id"]): p["stats"]["total_points"]
                for p in payload.get("elements", [])
                if p.get("stats", {}).get("total_points") is not None
            }
        new = {}
        for key, payload in FplSnapshot.objects.filter(
            key__startswith=f"element:{season}:", updated_at__gte=final.observed_at
        ).values_list("key", "payload"):
            pid = key.rsplit(":", 1)[1]
            for r in payload.get("history", []):
                if r.get("round") != week or any(
                    r.get(k) is None for k in LABEL_FIELDS
                ):
                    continue
                new.setdefault(str(r["fixture"]), {})[pid] = {
                    k: r[k] for k in (*LABEL_FIELDS, "team_h_score", "team_a_score")
                }
        with transaction.atomic():
            if guard:
                guard()
            locked = ForecastObservation.objects.select_for_update().get(pk=final.pk)
            data = locked.data
            data["actual"].update(actual)
            for fid, rows in new.items():
                data["fixtures"].setdefault(fid, {}).update(rows)
            if data != final.data or new or actual != final.data["actual"]:
                locked.save(update_fields=["data"])
                count += 1
    return count
