"""Prepare live planner inputs without changing the historical study model."""

from .player_forecast import number
from .reviewed_player_forecast import LivePlayerForecast

STATS = (
    "bonus",
    "yellow_cards",
    "red_cards",
    "saves",
    "penalties_saved",
    "penalties_missed",
    "own_goals",
    "defensive_contribution",
)


def project(model, weeks, native):
    if native is None or not isinstance(model, LivePlayerForecast):
        return model.project(weeks)

    def factors(team, fixture, home):
        venue, opposite = ("home", "away") if home else ("away", "home")
        opponent = fixture["team_a"] if home else fixture["team_h"]
        return (
            model.strength(team, f"strength_attack_{venue}")
            / model.strength(opponent, f"strength_defence_{opposite}"),
            (1.2 if home else 1.5)
            * model.strength(opponent, f"strength_attack_{opposite}")
            / model.strength(team, f"strength_defence_{venue}"),
        )

    schedule = {
        (team, week): [factors(team, f, home) for f, home in fixtures]
        for (team, week), fixtures in model.fixtures.items()
        if week in weeks
    }
    config = model.config
    parameters = (
        config["season_prior_minutes"],
        config["recent_prior_minutes"],
        config["recency_weight"],
    )
    result = {}
    for pid, player in model.players.items():
        pos = player["element_type"]
        calibration = model.parameters["calibration"].get(str(pos), {})
        played = max(0, number(player.get("minutes")))
        attack = [
            (number(player.get(field), prior * played / 90), prior)
            for field, prior in zip(
                ("expected_goals", "expected_assists"), model.priors[pos]
            )
        ]
        history = [
            (
                number(h["minutes"]),
                (
                    number(h["expected_goals"])
                    if h.get("expected_goals") not in (None, "")
                    else None
                ),
                (
                    number(h["expected_assists"])
                    if h.get("expected_assists") not in (None, "")
                    else None
                ),
                [number(h.get(field)) for field in STATS],
            )
            for h in model.histories.get(pid, ())
        ]
        inputs = []
        for week in weeks:
            offset = max(0, week - model.scoring_gameweek - 1)
            fixtures = schedule.get((player["team"], week), [])
            minutes = model.minutes(pid, offset, len(fixtures) > 1)
            inputs.append(
                (
                    config["horizon_decay"] ** offset,
                    minutes["expected"],
                    minutes["play"],
                    minutes["sixty"],
                    fixtures,
                )
            )
        scores = native.project(
            pos,
            model.season_year,
            played,
            attack,
            history,
            parameters,
            (calibration.get("slope", 1.0), calibration.get("offset", 0.0)),
            inputs,
        )
        result[pid] = dict(zip(weeks, scores, strict=True))
    if getattr(model, "reviewed_week", None) in weeks:
        for pid, score in model.reviewed_points.items():
            result[pid][model.reviewed_week] = score
    return result
