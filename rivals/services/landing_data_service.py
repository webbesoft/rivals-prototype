import logging
from typing import Dict, List, Optional, TypedDict

from django.core.cache import cache

from .fpl_api_service import FplApiService
from .xi_benchmark import best_projected_xi
from .active_player_forecast import (
    active_model_identity,
    active_model_name,
    build_player_forecast,
)
from .gameweek_context_service import GameweekContextService

logger = logging.getLogger(__name__)


class Matchup(TypedDict):
    team: str
    opponent: str
    difficulty: int


class LandingDataService:
    """Service to aggregate public FPL data for the landing page."""

    def __init__(self):
        self.fpl_api = FplApiService(snapshot_only=True)
        self.cache_timeout = 900  # 15 minutes

    def get_current_gameweek(self) -> int | None:
        """Get the current active gameweek."""
        cache_key = "landing_current_gameweek"
        cached = cache.get(cache_key)
        if cached:
            return cached

        gameweek = self.fpl_api.fetch_current_gameweek()
        cache.set(cache_key, gameweek, self.cache_timeout)
        return gameweek

    def get_best_xi(self, *, published_only=False) -> Optional[Dict]:
        """Maximise next-gameweek expected points with legal formations and club caps.

        Uses the same player model as the squad planner. This is an
        unrestricted-budget starting XI, not a complete 15-player FPL squad.
        """
        if published_only:
            from rivals.models import RivalsGameweek

            context = GameweekContextService.cached()
            record = (
                RivalsGameweek.objects.filter(season=context["season"])
                .exclude(best_xi={})
                .order_by("-gameweek")
                .values("gameweek", "best_xi")
                .first()
            )
            return (
                {**record["best_xi"], "gameweek": record["gameweek"]}
                if record
                else None
            )
        if active_model_name() == "heuristic-v1":
            cached = cache.get("landing_best_xi_shared_v4_heuristic-v1")
            if cached is not None:
                return None if cached is False else cached
        bootstrap = self.fpl_api.fetch_bootstrap_static()
        if not bootstrap:
            return None
        context = GameweekContextService.derive(bootstrap.get("events", []))
        fixtures = self.fpl_api.fetch_fixtures_data()
        if not context["decision_gameweek"] or fixtures is None:
            return None
        forecast = build_player_forecast(
            bootstrap.get("elements", []),
            fixtures,
            context["scoring_gameweek"],
            teams=bootstrap.get("teams", []),
            season=context["season"],
            decision_gameweek=context["decision_gameweek"],
        )
        cache_key = f"landing_best_xi_shared_v4_{forecast.cache_identity}"
        cached = cache.get(cache_key)
        if cached is not None:
            return None if cached is False else cached
        clubs = {team["id"]: team for team in bootstrap.get("teams", [])}
        players = {}
        for player in bootstrap.get("elements", []):
            position = player.get("element_type")
            if position not in (1, 2, 3, 4) or player.get("team") not in clubs:
                continue
            if player.get("removed", False):
                continue
            expected_points = forecast.points(
                player["id"], context["decision_gameweek"]
            )
            player = {**player, "expected_points": expected_points}
            players[player["id"]] = player

        benchmark = best_projected_xi(players.values(), captaincy=True)
        if benchmark is None:
            return None
        shape, points, ids = benchmark["shape"], benchmark["points"], benchmark["ids"]
        if points <= 0:
            cache.set(cache_key, False, self.cache_timeout)
            return None
        selected = [players[player_id] for player_id in ids]
        rows = []
        for position, label in (
            (1, "Goalkeeper"),
            (2, "Defenders"),
            (3, "Midfielders"),
            (4, "Forwards"),
        ):
            rows.append(
                {
                    "label": label,
                    "players": [
                        {
                            "id": p["id"],
                            "name": p["web_name"],
                            "team": clubs[p["team"]].get("short_name", "UNK"),
                            "expected_points": p["expected_points"],
                            "cost": p.get("now_cost", 0) / 10,
                            "captain": p["id"] == benchmark["captain"],
                        }
                        for p in sorted(
                            selected, key=lambda p: (-p["expected_points"], p["id"])
                        )
                        if p["element_type"] == position
                    ],
                }
            )
        result = {
            "formation": "–".join(str(count) for count in shape[1:]),
            "expected_points": points,
            "cost": sum(p.get("now_cost", 0) for p in selected) / 10,
            "rows": rows,
        }
        cache.set(cache_key, result, self.cache_timeout)
        return result

    def _next_points(self, player):
        bootstrap = self.fpl_api.fetch_bootstrap_static()
        fixtures = self.fpl_api.fetch_fixtures_data()
        if not bootstrap or fixtures is None:
            return None
        context = GameweekContextService.derive(bootstrap.get("events", []))
        if not context["decision_gameweek"]:
            return None
        if not hasattr(self, "_points_forecast"):
            self._points_forecast = build_player_forecast(
                bootstrap.get("elements", []) or [player],
                fixtures,
                context["scoring_gameweek"],
                teams=bootstrap.get("teams", []),
                season=context["season"],
                decision_gameweek=context["decision_gameweek"],
            )
        return self._points_forecast.points(player["id"], context["decision_gameweek"])

    def get_forecast_history(self):
        from rivals.models import GameweekForecast, RivalsGameweek
        from .gameweek_forecast_service import EXPERIMENT_VERSION

        context = GameweekContextService.cached()
        records = (
            GameweekForecast.objects.filter(
                season=context["season"],
                version__in=(EXPERIMENT_VERSION, "forecast-experiment-v4"),
            )
            .only("season", "gameweek", "outcomes")
            .exclude(outcomes={})
            .order_by("-gameweek", "-version")
        )
        published = RivalsGameweek.objects.filter(season=context["season"])
        start = (
            published.order_by("gameweek").values_list("gameweek", flat=True).first()
        )
        if start:
            records = records.filter(gameweek__lt=start)
        latest: dict[int, RivalsGameweek | GameweekForecast] = {
            r.gameweek: r
            for r in published.filter(
                result__comparisons__published__isnull=False
            ).order_by("-gameweek")[:5]
        }
        for record in records[:10]:
            latest.setdefault(record.gameweek, record)
        return sorted(latest.values(), key=lambda r: -r.gameweek)[:5]

    def get_top_captain_picks(self, limit: int = 5) -> List[Dict]:
        """Get the most captained players this gameweek."""
        cache_key = f"landing_captain_picks_{limit}_{active_model_identity()}"
        # Reviewed captain scores can change on each capture or rollout decision.
        use_cache = active_model_name() != "reviewed"
        cached = cache.get(cache_key) if use_cache else None
        if cached:
            return cached

        elements = self.fpl_api.fetch_elements()
        if not elements:
            return []

        # Sort by selected_by_percent (captaincy proxy)
        sorted_players = sorted(
            elements,
            key=lambda x: float(x.get("selected_by_percent", 0)),
            reverse=True,
        )[:limit]

        captain_picks = [
            {
                "name": player["web_name"],
                "team": self._get_team_short_name(player.get("team")),
                "captaincy_percent": player.get("selected_by_percent", "0"),
                "form": player.get("form", "0"),
                "expected_points": self._next_points(player),
            }
            for player in sorted_players
        ]

        if use_cache:
            cache.set(cache_key, captain_picks, self.cache_timeout)
        return captain_picks

    def get_transfer_trends(self, limit: int = 5) -> Dict[str, List[Dict]]:
        """Get the most transferred in/out players."""
        cache_key = f"landing_transfer_trends_{limit}_{active_model_identity()}"
        cached = cache.get(cache_key)
        if cached:
            return cached

        elements = self.fpl_api.fetch_elements()
        if not elements:
            return {"transfers_in": [], "transfers_out": []}

        # Sort by transfers_in_event
        sorted_in = sorted(
            elements,
            key=lambda x: int(x.get("transfers_in_event", 0)),
            reverse=True,
        )[:limit]

        # Sort by transfers_out_event
        sorted_out = sorted(
            elements,
            key=lambda x: int(x.get("transfers_out_event", 0)),
            reverse=True,
        )[:limit]

        trends = {
            "transfers_in": [
                {
                    "name": player["web_name"],
                    "team": self._get_team_short_name(player.get("team")),
                    "transfers_in_delta": player.get("transfers_in_event", 0),
                    "cost": player.get("now_cost", 0) / 10,
                }
                for player in sorted_in
            ],
            "transfers_out": [
                {
                    "name": player["web_name"],
                    "team": self._get_team_short_name(player.get("team")),
                    "transfers_out_delta": player.get("transfers_out_event", 0),
                    "cost": player.get("now_cost", 0) / 10,
                }
                for player in sorted_out
            ],
        }

        cache.set(cache_key, trends, self.cache_timeout)
        return trends

    def get_fixture_difficulty_highlights(self) -> dict[str, list[Matchup]]:
        """Get best and worst upcoming fixtures dynamically from live FPL fixture data."""
        cache_key = "landing_fixture_highlights"
        cached = cache.get(cache_key)
        if cached:
            return cached

        fixtures = self.fpl_api.fetch_fixtures_data()
        teams_map = self._get_teams_map()

        if not fixtures or not teams_map:
            return {"best_fixtures": [], "worst_fixtures": []}

        # Filter for upcoming fixtures: not started, not finished, and with a scheduled event
        upcoming = [
            f
            for f in fixtures
            if not f.get("started") and not f.get("finished") and f.get("event")
        ]
        if not upcoming:
            return {"best_fixtures": [], "worst_fixtures": []}

        # Find the next upcoming gameweek event id
        next_event = min(f["event"] for f in upcoming)
        next_gw_fixtures = [f for f in upcoming if f["event"] == next_event]

        team_matchups: list[Matchup] = []
        for fix in next_gw_fixtures:
            home_id = fix.get("team_h")
            away_id = fix.get("team_a")
            h_diff = fix.get("team_h_difficulty", 3)
            a_diff = fix.get("team_a_difficulty", 3)

            home_team_name = self._get_team_name(home_id)
            away_team_short = self._get_team_short_name(away_id)
            away_team_name = self._get_team_name(away_id)
            home_team_short = self._get_team_short_name(home_id)

            team_matchups.append(
                {
                    "team": home_team_name,
                    "opponent": away_team_short,
                    "difficulty": h_diff,
                }
            )
            team_matchups.append(
                {
                    "team": away_team_name,
                    "opponent": home_team_short,
                    "difficulty": a_diff,
                }
            )

        best = sorted(team_matchups, key=lambda x: (x["difficulty"], x["team"]))[:3]
        worst = sorted(team_matchups, key=lambda x: (-x["difficulty"], x["team"]))[:3]

        highlights = {
            "best_fixtures": best,
            "worst_fixtures": worst,
        }

        cache.set(cache_key, highlights, self.cache_timeout)
        return highlights

    def get_demo_team_data(self, team_id: Optional[int] = None) -> Optional[Dict]:
        """Get full stats for a showcase team."""
        # Use a popular team as demo (e.g., FPL Focal's team or a top-ranked team)
        demo_team_id = team_id or 2833701  # Example: popular FPL content creator

        cache_key = f"landing_demo_team_{demo_team_id}"
        cached = cache.get(cache_key)
        if cached:
            return cached

        team_info = self.fpl_api.fetch_team_basic_info(demo_team_id)
        team_history = self.fpl_api.fetch_team_history(str(demo_team_id))

        if not team_info or not team_history:
            return None

        demo_data = {
            "team_name": team_info.get("name"),
            "manager_name": team_info.get("player_first_name", "")
            + " "
            + team_info.get("player_last_name", ""),
            "overall_rank": team_info.get("summary_overall_rank"),
            "total_points": team_info.get("summary_overall_points"),
            "gameweek_points": team_info.get("summary_event_points"),
            "value": team_info.get("last_deadline_value", 1000) / 10,
            "bank": team_info.get("last_deadline_bank", 0) / 10,
            "recent_performance": team_history.get("current", [])[-5:],
        }

        cache.set(cache_key, demo_data, self.cache_timeout)
        return demo_data

    def _get_teams_map(self) -> Dict[int, Dict]:
        """Cache and return mapping of team ID to team dictionary."""
        cache_key = "landing_teams_map"
        cached = cache.get(cache_key)
        if cached:
            return cached

        teams = self.fpl_api.fetch_teams()
        if not teams:
            return {}

        teams_map = {t["id"]: t for t in teams}
        cache.set(cache_key, teams_map, 3600)  # 1 hour TTL
        return teams_map

    def _get_team_short_name(self, team_id: Optional[int]) -> str:
        """Get team short name from ID dynamically from bootstrap data."""
        if not team_id:
            return "UNK"
        teams_map = self._get_teams_map()
        if team_id in teams_map:
            return teams_map[team_id].get("short_name", "UNK")
        return "UNK"

    def _get_team_name(self, team_id: Optional[int]) -> str:
        """Get team display name from ID dynamically from bootstrap data."""
        if not team_id:
            return "Unknown"
        teams_map = self._get_teams_map()
        if team_id in teams_map:
            return teams_map[team_id].get("name", "Unknown")
        return "Unknown"
