"""A six-deadline manager for one persistent, budgeted FPL entry."""

from dataclasses import replace
from functools import lru_cache
from typing import TypedDict

from .decision_engine import SQUAD_SHAPE
from .window_planner import BOOST, FREE_HIT, Week, WindowPlanner

WILDCARD = "wildcard"
TRIPLE = "3xc"
CHIPS = {
    BOOST: "Bench Boost",
    FREE_HIT: "Free Hit",
    WILDCARD: "Wildcard",
    TRIPLE: "Triple Captain",
}


class TeamPlayer(TypedDict):
    name: str
    pos: int
    club: int
    team: str
    price: int
    buy: bool
    scores: list[float]


class TeamPlanner(WindowPlanner):
    def __init__(self, frame):
        super().__init__(frame)
        self.rebuild = lru_cache(maxsize=512)(self._rebuild)

    def _rebuild(self, squad, discounts, bank, i):
        prices, budget = self.free_hit_budget(squad, discounts, bank)
        retained = tuple(p for p in squad if not self.players[p]["buy"])
        candidates = {squad} if squad and self.legal_temporary_squad(squad) else set()
        for j in range(i, len(self.weeks)):
            candidates.update(self.fh_candidates(j, retained))
        affordable = [
            s for s in sorted(candidates) if sum(prices[p] for p in s) <= budget
        ]
        if not affordable:
            return self.feasible_free_hit(i, retained, prices, budget)

        def value(ids):
            lines = [self.line(ids, j) for j in range(i, len(self.weeks))]
            return sum(row[2] for row in lines), sum(row[3] for row in lines)

        return max(affordable, key=value)

    def chips_for(self, path, i, moves, pin):
        for chip, mask in super().chips_for(path, i, moves, pin):
            if chip in ("", BOOST, FREE_HIT):
                yield chip, mask

    def choices(self, path, i, opening):
        forced = () if opening and i == 0 else None
        special = {
            name: 1 << index
            for index, (name, start, end) in enumerate(self.chips)
            if start <= self.weeks[i] <= end and not path.used & (1 << index)
        }
        for choice in self.extend(path, i, {}, False, forced=forced):
            yield choice
            row = choice.rows[-1]
            if row.chip or TRIPLE not in special:
                continue
            extra = self.scores[i][row.captain]
            yield replace(
                choice,
                used=choice.used | special[TRIPLE],
                total=choice.total + extra,
                rows=(
                    *path.rows,
                    replace(
                        row, chip=TRIPLE, points=row.points + extra, chip_gain=extra
                    ),
                ),
            )
        if WILDCARD not in special:
            return
        squad = self.rebuild(path.squad, path.discounts, path.bank, i)
        if not squad or squad == path.squad:
            return
        removed, added = set(path.squad) - set(squad), set(squad) - set(path.squad)
        moves = tuple(
            pair
            for pos in SQUAD_SHAPE
            for pair in zip(
                sorted(p for p in removed if self.players[p]["pos"] == pos),
                sorted(p for p in added if self.players[p]["pos"] == pos),
                strict=True,
            )
        )
        state = self.transfer(path, moves)
        if state is not None:
            xi, captain, points, _ = self.line(squad, i)
            row = Week(
                moves, WILDCARD, squad, xi, captain, points, 0, state.bank, path.ft, 0
            )
            yield replace(
                state,
                rows=(*path.rows, row),
                total=path.total + points,
                used=path.used | special[WILDCARD],
            )

    def decision(self):
        opening = not self.root.squad
        root = self.root
        if opening:
            squad = self.rebuild((), frozenset(), root.bank, 0)
            if not squad:
                raise ValueError("No affordable opening squad")
            root = replace(
                root, squad=squad, bank=root.bank - sum(self.price[p] for p in squad)
            )
        # Compare complete paths after hits. Reserve beam places for paths saving chips.
        paths = [root]
        for i in range(len(self.weeks)):
            states = {}
            for path in paths:
                for choice in self.choices(path, i, opening):
                    key = (
                        choice.squad,
                        choice.bank,
                        choice.ft,
                        choice.used,
                        choice.discounts,
                        choice.rows[-1].chip == FREE_HIT,
                    )
                    if key not in states or choice.total > states[key].total:
                        states[key] = choice

            def value(path):
                future = sum(
                    self.line(path.squad, j)[2] for j in range(i + 1, len(self.weeks))
                )
                return (
                    path.total + future,
                    path.ft,
                    -sum(len(row.moves) for row in path.rows),
                )

            ranked = sorted(states.values(), key=value, reverse=True)
            paths = ranked[:5]
            seen = {p.used for p in paths}
            for p in ranked:
                if p.used not in seen:
                    paths.append(p)
                    seen.add(p.used)
            if not paths:
                raise ValueError("No legal Rivals team decision")
        return paths[0].rows[0]


def choose_team(players, weeks, chip_windows, previous, initial_budget):
    purchases = (previous or {}).get("purchases", {})
    prices = {pid: p["price"] for pid, p in players.items()}
    sales = {
        int(pid): min(prices[int(pid)], (prices[int(pid)] + paid) // 2)
        for pid, paid in purchases.items()
    }
    used = list((previous or {}).get("used", []))
    chips = []
    for ch in chip_windows:
        start, end, name = ch["start_event"], ch["stop_event"], ch["name"]
        if not previous and name in (WILDCARD, FREE_HIT):
            start = max(start, weeks[0] + 1)
        if (
            name in CHIPS
            and start <= weeks[-1]
            and end >= weeks[0]
            and [name, end] not in used
        ):
            chips.append((name, start, end))
    frame = dict(
        weeks=weeks,
        players=players,
        chips=chips,
        sales=sales,
        ids=sorted(sales),
        bank=previous["bank"] if previous else initial_budget,
        ft=previous["ft"] if previous else 0,
        last_fh=(previous or {}).get("last_fh", -1),
        lineup=None,
        rival=[],
    )
    planner = TeamPlanner(frame)
    row = planner.decision()
    roster = list(row.squad)
    bench = sorted(
        set(roster) - set(row.xi),
        key=lambda p: (players[p]["pos"] != 1, -planner.scores[0][p], p),
    )
    vice = max(
        (p for p in row.xi if p != row.captain),
        key=lambda p: (planner.scores[0][p], -p),
    )
    lineup = {"xi": list(row.xi), "bench": bench, "captain": row.captain, "vice": vice}
    temporary_moves = []
    temporary_bank = None
    if row.chip == FREE_HIT:
        permanent = previous["permanent"]
        outgoing, incoming = set(sales) - set(roster), set(roster) - set(sales)
        temporary_moves = [
            [a, b]
            for pos in SQUAD_SHAPE
            for a, b in zip(
                sorted(p for p in outgoing if players[p]["pos"] == pos),
                sorted(p for p in incoming if players[p]["pos"] == pos),
                strict=True,
            )
        ]
        temporary_bank = row.bank + sum(
            sales[a] - prices[b] for a, b in temporary_moves
        )
    else:
        permanent = lineup
        purchases = {str(p): purchases.get(str(p), prices[p]) for p in roster}
    if row.chip:
        end = next(
            end
            for name, start, end in chips
            if name == row.chip and start <= weeks[0] <= end
        )
        used.append([row.chip, end])
    return dict(
        **lineup,
        chip=row.chip,
        moves=[list(m) for m in row.moves],
        temporary_moves=temporary_moves,
        temporary_bank=temporary_bank,
        hit=row.hit,
        bank=row.bank,
        ft=row.ft,
        purchases=purchases,
        permanent=permanent,
        used=used,
        last_fh=weeks[0] if row.chip == FREE_HIT else frame["last_fh"],
        transfers=(previous or {}).get("transfers", 0)
        + (0 if row.chip in (WILDCARD, FREE_HIT) else len(row.moves)),
        forecast=round(row.points - row.hit, 2),
    )
