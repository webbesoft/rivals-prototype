import hashlib
import json
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest

from rivals.models import ForecastObservation, FplSnapshot, GameweekForecast
from rivals.services.achievement_service import publish_events
from rivals.services.forecast_study import sources, worker
from rivals.services.forecast_study.engine import LABEL_FIELDS, VERSION
from tests.unit.test_forecast_evaluation import NOW

SEASON = "2026/27"


@pytest.mark.django_db
def test_market_retrievals_preserve_returning_prices_and_legacy_observations():
    teams = [{"name": "Home", "id": 1}, {"name": "Away", "id": 2}]
    fixtures = [
        {"id": 7, "team_h": 1, "team_a": 2, "kickoff_time": "2026-11-12T15:00:00Z"}
    ]

    def feed(price):
        return (
            "Div,Date,HomeTeam,AwayTeam,B365H,B365D,B365A,B365>2.5,B365<2.5\n"
            f"E0,12/11/2026,Home,Away,{price},3,4,2,2\n"
        )

    quote = next(sources.odds_rows(feed(2), teams, fixtures))
    legacy = ForecastObservation.objects.create(
        season=SEASON,
        kind="market",
        identity=hashlib.sha256(json.dumps(quote, sort_keys=True).encode()).hexdigest(),
        data=quote,
        observed_at=NOW,
    )
    with (
        patch.object(sources, "COMPETITIONS", ()),
        patch.object(sources.requests, "get") as get,
    ):
        for minute, price in enumerate((3, 2, 3), start=1):
            get.return_value.content = feed(price).encode()
            with patch.object(
                sources.timezone, "now", return_value=NOW + timedelta(minutes=minute)
            ):
                sources.collect(SEASON, teams, fixtures)

    rows = list(ForecastObservation.objects.order_by("observed_at"))
    assert [row.data["prices"][0] for row in rows] == [2, 3, 2, 3]
    assert [row.observed_at for row in rows] == [
        NOW + timedelta(minutes=i) for i in range(4)
    ]
    assert (rows[0].pk, rows[0].identity, rows[0].data) == (
        legacy.pk,
        legacy.identity,
        quote,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("existing_cursor", [False, True])
@pytest.mark.parametrize("durable_event", [False, True])
def test_labels_retry_with_histories_published_before_the_first_label_pass(
    existing_cursor,
    durable_event,
):
    GameweekForecast.objects.create(
        season=SEASON,
        gameweek=11,
        version=VERSION,
        captured_at=NOW - timedelta(days=4),
        deadline=NOW - timedelta(days=3),
        inputs={"players": [{"id": 1}, {"id": 2}]},
        predictions={},
        selections={},
    )
    events = [
        {
            "id": 11,
            "finished": True,
            "data_checked": True,
            "deadline_time": "2026-11-07T12:00:00Z",
        }
    ]
    if durable_event:
        with patch("django.utils.timezone.now", return_value=NOW):
            publish_events(SEASON, events)
    else:
        FplSnapshot.objects.create(
            key="bootstrap",
            payload={"events": events},
            updated_at=NOW,
            expires_at=NOW + timedelta(hours=1),
        )
    labels = dict.fromkeys(LABEL_FIELDS, 0)
    labels.update(team_h_score=1, team_a_score=0)
    row = dict(labels, round=11, fixture=7)
    for pid, minutes in [(1, 1), (2, -1)]:
        FplSnapshot.objects.create(
            key=f"element:{SEASON}:{pid}",
            payload={"history": [row]},
            updated_at=NOW + timedelta(minutes=minutes),
            expires_at=NOW + timedelta(hours=6),
        )

    assert dict(
        FplSnapshot.objects.filter(key__startswith="element:").values_list(
            "key", "updated_at"
        )
    ) == {
        f"element:{SEASON}:1": NOW + timedelta(minutes=1),
        f"element:{SEASON}:2": NOW - timedelta(minutes=1),
    }
    fixtures = [{"event": 11, "id": 7, "finished": True}]
    first_pass = NOW + timedelta(minutes=2)
    if existing_cursor:
        ForecastObservation.objects.create(
            season=SEASON,
            kind="results",
            identity="11",
            observed_at=first_pass,
            data={
                "actual": {},
                "fixtures": {},
                "history_cursor": first_pass.isoformat(),
            },
        )
    api = Mock()
    api.fetch_gameweek_live.side_effect = [
        TimeoutError,
        {"elements": [{"id": pid, "stats": {"total_points": 0}} for pid in (1, 2)]},
    ]
    with patch(
        "django.utils.timezone.now", return_value=first_pass + timedelta(minutes=1)
    ):
        with pytest.raises(TimeoutError):
            worker.collect_labels(api, {"events": events}, SEASON, fixtures=fixtures)
        assert (
            worker.collect_labels(api, {"events": events}, SEASON, fixtures=fixtures)
            == 1
        )
        assert (
            worker.collect_labels(api, {"events": events}, SEASON, fixtures=fixtures)
            == 0
        )

    result = ForecastObservation.objects.get(
        season=SEASON, kind="results", identity="11"
    )
    assert result.data["actual"] == {"1": 0, "2": 0}
    assert result.data["fixtures"] == {"7": {"1": labels}}


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["empty", "timeout"])
def test_incomplete_source_day_retries_without_blocking_other_dates(failure):
    for n in range(3, 11):
        day = (NOW - timedelta(days=n)).strftime("%Y%m%d")
        sources.store(SEASON, "source-day", f"eng.1/{day}", {}, None, observed_at=NOW)

    days, summaries = [], []
    teams = [{"id": 1, "name": "Home"}]
    competition = {
        "competitors": [{"team": {"displayName": "Home"}}],
        "status": {"type": {"completed": True}},
    }

    def get(url, params=None, **kwargs):
        response = Mock(content=b"")
        if url.endswith("scoreboard"):
            assert params is not None
            day = params["dates"]
            days.append(day)
            response.json.return_value = {
                "events": (
                    [
                        {"id": pid, "date": day, "competitions": [competition]}
                        for pid in ("a", "b")
                    ]
                    if day == "20261109"
                    else []
                )
            }
        elif url.endswith("summary"):
            assert params is not None
            pid = params["event"]
            summaries.append(pid)
            rosters = [
                {"team": {"displayName": "Home"}, "roster": [{"athlete": {"id": "9"}}]}
            ]
            if pid == "b" and summaries.count(pid) == 1:
                if failure == "timeout":
                    raise sources.requests.Timeout
                rosters = []
            response.json.return_value = {
                "header": {"competitions": [competition]},
                "rosters": rosters,
            }
        return response

    with (
        patch.object(sources, "COMPETITIONS", ("eng.1",)),
        patch.object(sources.requests, "get", side_effect=get),
        patch.object(sources.timezone, "now", return_value=NOW),
    ):
        sources.collect(SEASON, teams, [])
        complete = ForecastObservation.objects.filter(
            kind="source-day", identity="eng.1/20261109"
        )
        assert not complete.exists()
        sources.collect(SEASON, teams, [])
        sources.collect(SEASON, teams, [])
    assert complete.exists()
    assert days == ["20261109", "20261108", "20261109"]
    assert summaries == ["a", "b", "b"]


def test_completed_extra_time_match_attributes_substitutions_and_set_pieces():
    def event(kind, minute, actors, period=2, text="", goal=False):
        return {
            "type": {"text": kind},
            "clock": {"displayValue": minute},
            "period": {"number": period},
            "participants": [{"athlete": {"id": pid}} for pid in actors],
            "text": text,
            "scoringPlay": goal,
        }

    competition = {"status": {"type": {"completed": True}}}
    summary = {
        "header": {"competitions": [competition]},
        "rosters": [
            {
                "team": {"displayName": "Home"},
                "roster": [
                    {
                        "athlete": {"id": pid, "displayName": pid},
                        "starter": pid in ("A", "B"),
                    }
                    for pid in ("A", "B", "C", "D")
                ],
            }
        ],
        "keyEvents": [
            event("Goal", "30'", ["A"], text="Direct free kick", goal=True),
            event(
                "Goal", "40'", ["B", "A"], text="From a corner assisted by A", goal=True
            ),
            event("Substitution", "60'", ["C", "A"]),
            event("Penalty missed", "90+4'", ["C"]),
            event("Red Card", "105'", ["B"], period=3),
            event("Penalty scored", "120'", ["C"], period=5),
        ],
    }
    rows = {r["name"]: r for r in sources.event_rows(summary)}
    assert {pid: r["minutes"] for pid, r in rows.items()} == {
        "A": 60,
        "B": 105,
        "C": 60,
        "D": 0,
    }
    assert rows["A"]["direct_goals"] == rows["A"]["deadball_assists"] == 1
    assert rows["B"]["direct_goals"] == rows["B"]["deadball_assists"] == 0
    assert rows["C"]["penalty_attempts"] == 1
    competition["status"]["type"]["completed"] = False
    assert sources.event_rows(summary) == []
