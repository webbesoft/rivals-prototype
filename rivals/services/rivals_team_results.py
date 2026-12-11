"""Settle the published fifteen and place its score in real FPL standings."""

from collections import Counter
from functools import lru_cache
from itertools import combinations
from typing import NamedTuple

from .rivals_team_planner import BOOST, TRIPLE

SCORE_FIELDS = ("total_points", "minutes", "yellow_cards", "red_cards")


def score_team(decision, stats):
    xi, bench = decision["xi"], decision["bench"]
    roster = [*xi, *bench]
    if any(any(stats.get(p, {}).get(k) is None for k in SCORE_FIELDS) for p in roster):
        return None

    def played(p):
        return any(stats[p][key] for key in ("minutes", "yellow_cards", "red_cards"))

    def position(p):
        return decision["players"][str(p)]["pos"]

    def legal(ids):
        shape = Counter(position(p) for p in ids)
        return shape[1] == 1 and shape[2] >= 3 and shape[3] >= 2 and shape[4] >= 1

    def pair_substitutions(outgoing, incoming):
        remaining = list(outgoing)
        pairs = {}
        for sub in incoming:
            same = next(
                (p for p in remaining if position(p) == position(sub)),
                None,
            )
            if same is not None:
                remaining.remove(same)
                pairs[sub] = same
        # Remaining swaps move monotonically between two legal formations.
        others = iter(remaining)
        return [[pairs[sub] if sub in pairs else next(others), sub] for sub in incoming]

    substitutions = []
    counted = xi.copy()
    if decision["chip"] == BOOST:
        counted = roster
    else:
        unused = [p for p in xi if not played(p)]
        available = [p for p in bench if played(p)]
        # The largest legal assignment preserves bench priority, including multiple absences.
        for n in range(min(len(unused), len(available)), 0, -1):
            found = False
            for incoming in combinations(available, n):
                for outgoing in combinations(unused, n):
                    candidate = [p for p in xi if p not in outgoing] + list(incoming)
                    if legal(candidate):
                        counted = candidate
                        substitutions = pair_substitutions(outgoing, incoming)
                        found = True
                        break
                if found:
                    break
            if found:
                break
    captain = next(
        (p for p in (decision["captain"], decision["vice"]) if stats[p]["minutes"] > 0),
        None,
    )
    gross = sum(stats[p]["total_points"] for p in counted)
    if captain is not None:
        gross += stats[captain]["total_points"] * (
            2 if decision["chip"] == TRIPLE else 1
        )
    return {
        "gross": gross,
        "net": gross - decision["hit"],
        "captain": captain,
        "subs": substitutions,
        "points": {str(p): stats[p]["total_points"] for p in roster},
        "counted": counted,
    }


class RankBand(NamedTuple):
    bounds: list[int]
    provisional: bool = False


COHORTS = ("same_start", "overall")


def pending_ranks(ranks):
    # Older records had bounds only. Recheck ambiguous ranges while the board is current.
    return {
        key
        for key in COHORTS
        if key not in ranks
        or ranks.get("provisional", {}).get(key, ranks[key][0] != ranks[key][1])
    }


def rank_band(
    fetch_page, total, transfers, fetch_transfers, field_limit, *, page_size=None
):
    """Binary-search ordinal positions. Incomplete pages leave the rank pending."""

    @lru_cache(maxsize=None)
    def page(n):
        data = fetch_page(n)
        board = (data or {}).get("standings")
        if not board or board.get("page") != n or "results" not in board:
            raise ValueError("Standings page unavailable")
        rows = board["results"]
        if board.get("has_next") and (
            not rows or (page_size is not None and len(rows) != page_size)
        ):
            raise ValueError("Incomplete standings page")
        return board

    first_page = page(1)
    first = first_page["results"]
    if not first or field_limit <= 0:
        return None
    size = len(first)
    page_size = size
    if first_page.get("has_next") is False:
        field_limit = min(field_limit, size)

    def at(index):
        rows = page(1 + index // size)["results"]
        offset = index % size
        return rows[offset] if offset < len(rows) else None

    def boundary(lo, hi, ahead):
        while lo < hi:
            mid = (lo + hi) // 2
            row = at(mid)
            if row and ahead(row):
                lo = mid + 1
            else:
                hi = mid
        return lo

    start = boundary(0, field_limit, lambda r: r["total"] > total)
    end = boundary(start, field_limit, lambda r: r["total"] >= total)
    if start == end:
        return RankBand([start + 1, start + 1])
    # Classic standings order equal scores by counted transfers. Live profiles may lag.
    lo, hi = start, end
    while lo < hi:
        mid = (lo + hi) // 2
        row = at(mid)
        count = fetch_transfers(row["entry"], total)
        if count is None:
            return RankBand([lo + 1, hi + 1], provisional=True)
        if count == transfers:
            # FPL publishes a shared rank and also a distinct rank_sort within each tie.
            # A hypothetical entry has no official sorting position inside that group.
            shared = row["rank"]
            first_equal = boundary(lo, mid, lambda r: r["rank"] < shared)
            after_equal = boundary(mid, hi, lambda r: r["rank"] <= shared)
            return RankBand([first_equal + 1, after_equal + 1])
        if count < transfers:
            lo = mid + 1
        else:
            hi = mid
    return RankBand([lo + 1, hi + 1])


def settled_ranks(api, gw, start, total, transfers, field_limit, *, cohorts=COHORTS):
    profile = api.make_request(f"{api.BASE_URL}/entry/1/") or {}
    if profile.get("current_event") != gw:
        return {}
    leagues = {
        r.get("short_name"): r
        for r in (profile.get("leagues") or {}).get("classic", [])
    }
    overall = leagues.get("overall")
    first = next(
        (v for k, v in leagues.items() if (k or "").startswith("event-")), None
    )
    if not overall or not first:
        return {}
    base = first["id"] - int(first["short_name"].split("-")[1])

    transfer_count = lru_cache(maxsize=None)(api.fetch_settled_transfer_count)
    ranks = {}
    for key, lid, name in (
        ("same_start", base + start, f"Gameweek {start}"),
        ("overall", overall["id"], "Overall"),
    ):
        if key not in cohorts:
            continue

        def fetch(page):
            board = api.fetch_mini_league_page(lid, page)
            meta = (board or {}).get("league", {})
            if meta.get("id") != lid or meta.get("name") != name:
                return None
            return board

        first_page = fetch(1)
        if not (first_page or {}).get("standings", {}).get("results"):
            continue
        revision = first_page.get("last_updated_data")
        if not revision:
            continue

        def same_board(n):
            board = first_page if n == 1 else fetch(n)
            return (
                board if board and board.get("last_updated_data") == revision else None
            )

        count = first_page["league"].get("rank_count") or (
            overall.get("rank_count") if key == "overall" else None
        )
        try:
            bound = count or field_limit
            ranks[key] = rank_band(
                same_board,
                total,
                transfers,
                lambda entry, points: transfer_count(entry, gw, points, revision),
                bound,
                page_size=50,
            )
        except ValueError:
            continue
    return {k: v for k, v in ranks.items() if v}
