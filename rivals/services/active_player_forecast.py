"""Explicit deployment choice for user-facing forecasts; experiments stay fixed."""

import hashlib
import json
from collections import defaultdict
from statistics import mean

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Count, Max
from django.utils import timezone

from .calibrated_component_forecast import (
    CalibratedComponentForecast,
    shadow_fingerprint,
)
from .completed_history import INPUT_REVISION
from .forecast_history_service import read_histories
from .historical_forecast_features import rolling_strengths
from .player_forecast import PlayerForecast, number
from . import reviewed_player_forecast as reviewed


def active_model_name():
    name = settings.FPL_PLAYER_MODEL
    if name not in (
        PlayerForecast.version,
        CalibratedComponentForecast.version,
        "reviewed",
    ):
        raise ImproperlyConfigured(
            "FPL_PLAYER_MODEL must be heuristic-v1, decision-v12-calibrated or reviewed"
        )
    return name


def active_model_identity():
    if active_model_name() == "reviewed":
        return "reviewed-live-2-" + "-".join(reviewed.study_identity())
    return (
        f"live-2-{INPUT_REVISION}-{shadow_fingerprint()}"
        if active_model_name() == CalibratedComponentForecast.version
        else PlayerForecast.version
    )


def active_cache_stamp(season, decision_gameweek=None):
    """Invalidate persisted analysis caches on model changes and history expiry."""
    identity = active_model_identity()
    if active_model_name() == PlayerForecast.version:
        return identity
    from rivals.models import FplSnapshot

    now = timezone.now()
    stamp = FplSnapshot.objects.filter(
        key__startswith=f"element:{season}:", expires_at__gt=now, updated_at__lte=now
    ).aggregate(count=Count("pk"), updated=Max("updated_at"))
    if active_model_name() == "reviewed":
        capture = (
            reviewed.approved_origin(season, decision_gameweek)
            .values_list("captured_at", flat=True)
            .first()
        )
        return identity, stamp, capture
    return identity, stamp


def live_teams(teams, fixtures):
    """Fill missing venue strengths without changing the frozen v12 control."""
    clubs = {t["id"]: t.copy() for t in teams}
    results = []
    venues = set()
    ratings = defaultdict(list)
    for f in fixtures:
        for side, venue, opposite in (("h", "home", "a"), ("a", "away", "h")):
            club = f[f"team_{side}"]
            clubs.setdefault(club, {"id": club})
            if f.get("finished"):
                if (
                    f.get("team_h_score") is not None
                    and f.get("team_a_score") is not None
                    and f.get("kickoff_time")
                    and f.get("id") is not None
                ):
                    results.append(
                        dict(f, team=club, was_home=side == "h", fixture=f["id"])
                    )
                    venues.add((club, venue))
            else:
                # A team's home rating is the difficulty shown to the away side.
                rating = number(f.get(f"team_{opposite}_difficulty"))
                if rating in (1, 2, 3, 4, 5):
                    ratings[club, venue].append(rating / 3)

    estimates = rolling_strengths(results, clubs)
    for venue in ("home", "away"):
        for kind in ("attack", "defence"):
            key = f"strength_{kind}_{venue}"
            values = [
                number(t.get(key)) for t in clubs.values() if number(t.get(key)) > 0
            ]
            scale = mean(values) if values else 1
            for estimate in estimates:
                club = estimate["id"]
                if number(clubs[club].get(key)) <= 0:
                    multiplier = (
                        estimate[key]
                        if (club, venue) in venues
                        else mean(ratings.get((club, venue), [1]))
                    )
                    clubs[club][key] = scale * multiplier
    return list(clubs.values())


def build_player_forecast(
    players,
    fixtures,
    scoring_gameweek,
    *,
    teams=(),
    season=None,
    decision_gameweek=None,
):
    players = list(players)
    fixtures = list(fixtures)
    if active_model_name() == PlayerForecast.version:
        model = PlayerForecast(players, fixtures, scoring_gameweek)
        model.cache_identity = PlayerForecast.version
        model.display_name = "Standard points model"
        model.experimental = False
        model.configured_model = PlayerForecast.version
        model.method = "Form and points per game, adjusted for season minutes, current availability and each scheduled fixture."
        return model
    if not season:
        raise ImproperlyConfigured(
            "The revised player model requires a published FPL season"
        )
    configured = active_model_name()
    forecast_class = (
        reviewed.ReviewedPlayerForecast
        if configured == "reviewed"
        else reviewed.LivePlayerForecast
    )
    model = forecast_class(
        players,
        fixtures,
        scoring_gameweek,
        teams=live_teams(teams, fixtures),
        histories=read_histories(season, fixtures=fixtures),
        season=season,
    )
    fields = (
        "id",
        "element_type",
        "team",
        "minutes",
        "expected_goals",
        "expected_assists",
        "status",
        "chance_of_playing_next_round",
        "removed",
    )
    inputs = [
        active_model_identity(),
        season,
        scoring_gameweek,
        [{key: p.get(key) for key in fields} for p in players],
        list(model.teams.values()),
        model.histories,
        model.return_model.histories,
        [
            {key: f.get(key) for key in ("event", "team_h", "team_a", "finished")}
            for f in fixtures
        ],
    ]
    model.cache_identity = hashlib.sha256(
        json.dumps(inputs, sort_keys=True).encode()
    ).hexdigest()
    model.display_name = "Revised component model · Experimental"
    model.experimental = True
    model.method = "Goals and assists reflect opponent and venue strengths. Missing ratings use recent results, then FPL fixture difficulty. After an injury, minutes estimates include appearances before the absence."
    model.configured_model = configured
    if isinstance(model, reviewed.ReviewedPlayerForecast):
        model.load_reviewed_points(season, decision_gameweek, fixtures)
    return model
