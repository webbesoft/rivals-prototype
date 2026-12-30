"""Compare legal six-deadline paths using one frozen set of player forecasts."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
from itertools import combinations, product
from math import prod, comb, sqrt

from .decision_engine import FORMATIONS, SQUAD_SHAPE, _planner, digest, transfer_hit
from .chip_advice_service import BENCH_BOOST_THRESHOLD, FREE_HIT_GAIN_THRESHOLD
from .planned_lineup import replace_lineup, validate_lineup

BOOST = "bboost"
FREE_HIT = "freehit"
CHIP_NAMES = {BOOST: "Bench Boost", FREE_HIT: "Free Hit", "": ""}
FREE_HIT_MARGIN = 0.5
VERSION = 7


def window_sale_prices(frame, *, confirmed_only=False):
    """Price a manual plan from its FPL snapshot, preserving known sale proceeds."""
    sales = {
        int(pid): price for pid, price in frame["sales"].items() if price is not None
    }
    if not confirmed_only:
        players = frame["players"]
        for pid in set(frame["ids"]).difference(sales):
            player = players.get(pid) or players[str(pid)]
            market = player.get("price") or 0
            if market > 0:
                sales[pid] = market
    return sales


def freeze_window(engine):
    data = engine.inputs()
    engine.prepare({**data, "horizon": 6})
    if data["bank"] is None or data["free_transfers"] is None:
        raise ValueError("Enter your bank and free transfers to compare full plans.")
    rival = engine.rival_context(data, engine.evaluate(engine.ids)) or {}
    players = {}
    for pid, p in engine.players.items():
        market = p.get("now_cost") or 0
        players[str(pid)] = {
            "name": engine.name(pid),
            "pos": p["element_type"],
            "club": p["team"],
            "price": market,
            "risk": engine.risk[pid],
            "buy": market > 0
            and not p.get("removed")
            and p.get("status", "a") in ("a", "d"),
            "scores": [engine.projections[pid][w] for w in engine.weeks],
            "fixtures": [f["opponents"] for f in engine.player_fixtures[pid]],
        }
    usage = list(
        engine.team.gameweek_data.filter(
            season=engine.context["season"],
            gameweek__lt=engine.weeks[0],
            chip_name__in=(BOOST, FREE_HIT),
        ).values_list("chip_name", "gameweek")
    )
    chips = engine.bootstrap.get("chips") or [
        {"name": name, "start_event": start, "stop_event": end}
        for name in (BOOST, FREE_HIT)
        for start, end in ((1 if name == BOOST else 2, 19), (20, 38))
    ]
    windows = [
        [ch["name"], ch["start_event"], ch["stop_event"]]
        for ch in chips
        if ch.get("name") in (BOOST, FREE_HIT)
        and ch["start_event"] <= engine.weeks[-1]
        and ch["stop_event"] >= engine.weeks[0]
        and not any(
            n == ch["name"] and ch["start_event"] <= w <= ch["stop_event"]
            for n, w in usage
        )
    ]
    return {
        "version": VERSION,
        "season": engine.context["season"],
        "fpl_team_id": engine.team.fpl_team_id,
        "weeks": engine.weeks,
        "deadline": engine.context["next_deadline"].isoformat(),
        "model": engine.model_info()["player_model"],
        "ids": engine.ids,
        "bank": data["bank"],
        "ft": data["free_transfers"],
        "sales": data["confirmed_sales"],
        "lineup": engine.planned_lineup,
        "rival": rival.get("ids", []),
        "players": players,
        "chips": windows,
        "last_fh": max((w for n, w in usage if n == FREE_HIT), default=0),
    }


@dataclass(frozen=True)
class Week:
    moves: tuple
    chip: str
    squad: tuple
    xi: tuple
    captain: int
    points: float
    hit: int
    bank: int
    ft: int
    chip_gain: float
    picked_vice: int | None = None


@dataclass(frozen=True)
class Path:
    squad: tuple
    discounts: frozenset
    bank: int
    ft: int
    used: int = 0
    rows: tuple = ()
    total: float = 0

    def first_action(self):
        row = self.rows[0]
        return row.moves, row.chip


class WindowPlanner:
    def __init__(self, frame, *, deep=False, confirmed_only=False):
        self.frame = frame
        self.players = {int(k): v for k, v in frame["players"].items()}
        self.weeks = frame["weeks"]
        self.chips = frame["chips"]
        # The personal planner has the fixture schedule needed to value later chips.
        has_schedule = all("fixtures" in p for p in self.players.values())
        self.reserved = {
            (chip, week)
            for chip, start, end in self.chips
            if has_schedule and start >= 20 and end > self.weeks[-1]
            for week in self.weeks
            if start <= week <= end
        }
        self.deep = deep
        self.width = 20 if deep else 5
        self.by_pos = {
            pos: [
                pid for pid, p in self.players.items() if p["pos"] == pos and p["buy"]
            ]
            for pos in SQUAD_SHAPE
        }
        self.price = {pid: p["price"] for pid, p in self.players.items()}
        self.sale = window_sale_prices(frame, confirmed_only=confirmed_only)
        squad = tuple(sorted(frame["ids"]))
        self.unknown_sales = set(squad).difference(self.sale)
        self.root = Path(
            squad,
            frozenset(
                p for p in squad if self.sale.get(p, self.price[p]) != self.price[p]
            ),
            frame["bank"],
            frame["ft"],
        )
        self.scores = [
            {pid: p["scores"][i] for pid, p in self.players.items()}
            for i in range(len(self.weeks))
        ]
        # Keep memoized evaluations local to this report and bound worker memory.
        self.line = lru_cache(maxsize=24000)(self._line)
        self.free_hit = lru_cache(maxsize=4000)(self._free_hit)
        self.pools = []
        self.values = []
        for i, scores in enumerate(self.scores):
            value = {
                p: (
                    scores[p]
                    + sum(self.players[p]["scores"][i:]) / (len(self.weeks) - i)
                )
                / 2
                for p in self.players
            }
            self.values.append(value)
            self.pools.append(
                {
                    k: sorted(ids, key=lambda p: (-value[p], p))
                    for k, ids in self.by_pos.items()
                }
            )
        self.fh_candidates = lru_cache(maxsize=128)(self.free_hit_candidates)

    def _line(self, squad, i):
        score = self.scores[i]
        if _planner is not None:
            xi, cap, _, points, bench = _planner.select(
                [(p, self.players[p]["pos"], score[p]) for p in squad], True
            )
            return tuple(xi), cap, points, bench
        groups = defaultdict(list)
        for p in sorted(squad, key=lambda p: (-score[p], p)):
            groups[self.players[p]["pos"]].append(p)
        # Minimum legal formation plus the four highest remaining outfield players.
        xi = groups[1][:1] + groups[2][:3] + groups[3][:2] + groups[4][:1]
        rest = groups[2][3:] + groups[3][2:] + groups[4][1:]
        xi += sorted(rest, key=lambda p: (-score[p], p))[:4]
        cap = max(xi, key=lambda p: (score[p], -p))
        return (
            tuple(xi),
            cap,
            sum(score[p] for p in xi) + score[cap],
            sum(score[p] for p in squad if p not in xi),
        )

    def free_hit_pool(self, retained):
        by_pos = {k: ids.copy() for k, ids in self.by_pos.items()}
        for pid in retained:
            by_pos[self.players[pid]["pos"]].append(pid)
        return by_pos

    def free_hit_candidates(self, i, retained):
        by_pos = self.free_hit_pool(retained)
        sizes = [comb(len(by_pos[k]), n) for k, n in SQUAD_SHAPE.items()]
        if prod(sizes) <= 3500:
            pools = [combinations(by_pos[k], n) for k, n in SQUAD_SHAPE.items()]
            return [
                tuple(sorted(p for group in groups for p in group))
                for groups in product(*pools)
                if max(
                    Counter(
                        self.players[p]["club"] for group in groups for p in group
                    ).values()
                )
                <= 3
            ]
        # An unknown selling price reserves a squad place, including on the bench.
        required = self.unknown_sales
        penalties = (
            (0, 0.025, 0.05, 0.08, 0.11, 0.16, 0.24, 0.4)
            if self.deep
            else (0, 0.04, 0.09, 0.17, 0.4)
        )
        if _planner is not None:
            return [
                tuple(ids)
                for ids in _planner.free_hit_squads(
                    [
                        (
                            p,
                            k,
                            self.players[p]["club"],
                            self.price[p],
                            self.scores[i][p],
                        )
                        for k, group in by_pos.items()
                        for p in group
                    ],
                    list(required),
                    penalties,
                    FORMATIONS,
                )
            ]
        required_clubs = Counter(self.players[p]["club"] for p in required)
        if any(count > 3 for count in required_clubs.values()):
            return []
        open_slots = Counter(SQUAD_SHAPE)
        open_slots.subtract(self.players[p]["pos"] for p in required)
        found = set()
        # Vary the price penalty to build affordable XIs, then buy a legal bench.
        for penalty in penalties:
            order = {
                k: sorted(
                    pool,
                    key=lambda p: (-self.scores[i][p] + penalty * self.price[p], p),
                )
                for k, pool in by_pos.items()
            }
            cheap = {
                k: sorted(pool, key=lambda p: (self.price[p], -self.scores[i][p], p))
                for k, pool in by_pos.items()
            }
            for d, m, f in FORMATIONS:
                counts = required_clubs.copy()
                remaining = open_slots.copy()
                squad = set(required)

                def fill(pos, pool, starters=None):
                    for p in pool[pos]:
                        if not remaining[pos] or starters == 0:
                            break
                        if p not in squad:
                            club = self.players[p]["club"]
                            if counts[club] >= 3:
                                continue
                            squad.add(p)
                            counts[club] += 1
                            remaining[pos] -= 1
                        if starters is not None:
                            starters -= 1

                starters = {1: 1, 2: d, 3: m, 4: f}
                for k in (4, 3, 2, 1):
                    fill(k, order, starters[k])
                for k in SQUAD_SHAPE:
                    fill(k, cheap)
                if len(squad) == 15:
                    found.add(tuple(sorted(squad)))
        return sorted(found)

    def legal_temporary_squad(self, ids):
        return (
            len(set(ids)) == 15
            and Counter(self.players[p]["pos"] for p in ids) == SQUAD_SHAPE
            and max(Counter(self.players[p]["club"] for p in ids).values()) <= 3
        )

    def free_hit_budget(self, squad, discounts, bank):
        prices = self.price
        if discounts:
            prices = prices | {p: self.sale[p] for p in discounts}
        return prices, bank + sum(prices[p] for p in squad)

    def _free_hit(self, squad, discounts, bank, i):
        prices, budget = self.free_hit_budget(squad, discounts, bank)
        best = squad if bank >= 0 and self.legal_temporary_squad(squad) else None
        best_score = self.line(best, i)[2] if best else float("-inf")
        retained = tuple(p for p in squad if not self.players[p]["buy"])
        affordable = [
            ids
            for ids in self.fh_candidates(i, retained)
            if self.unknown_sales.issubset(ids)
            and sum(prices[p] for p in ids) <= budget
        ]
        if not affordable:
            fallback = self.feasible_free_hit(i, retained, prices, budget)
            if fallback:
                affordable.append(fallback)
        for ids in affordable:
            score = self.line(ids, i)[2]
            if score > best_score:
                best, best_score = ids, score
        return best

    def feasible_free_hit(self, i, retained, prices, budget):
        """Find a legal, affordable squad when ranked greedy fills miss one."""
        required = self.unknown_sales
        clubs = Counter(self.players[p]["club"] for p in required)
        if any(count > 3 for count in clubs.values()):
            return None
        positions = Counter(self.players[p]["pos"] for p in required)
        target = tuple(SQUAD_SHAPE[pos] - positions[pos] for pos in SQUAD_SHAPE)
        available = budget - sum(prices[p] for p in required)
        groups = defaultdict(lambda: defaultdict(list))
        for pos, players in self.free_hit_pool(retained).items():
            for pid in players:
                if pid not in required:
                    groups[self.players[pid]["club"]][pos].append(pid)

        # Keep the cheapest way to fill each set of position slots, one club at a time.
        best = {(0, 0, 0, 0): (0, ())}
        for club, players_by_position in groups.items():
            capacity = 3 - clubs[club]
            states = {(shape, 0): value for shape, value in best.items()}
            for pos, players in players_by_position.items():
                order = sorted(
                    players, key=lambda p: (prices[p], -self.scores[i][p], p)
                )
                for pid in order[: min(target[pos - 1], capacity)]:
                    for (shape, used), (cost, squad) in list(states.items()):
                        amount = cost + prices[pid]
                        if (
                            used == capacity
                            or shape[pos - 1] == target[pos - 1]
                            or amount > available
                        ):
                            continue
                        filled = list(shape)
                        filled[pos - 1] += 1
                        key = (tuple(filled), used + 1)
                        if key not in states or amount < states[key][0]:
                            states[key] = (amount, (*squad, pid))
            for (shape, _), option in states.items():
                if shape not in best or option[0] < best[shape][0]:
                    best[shape] = option
        if target in best and best[target][0] <= available:
            return tuple(sorted((*required, *best[target][1])))
        return None

    def free_hit_choices(self, path, i, original):
        """Refine the chosen week's temporary squad and draw a close scoring XI."""
        prices, budget = self.free_hit_budget(path.squad, path.discounts, path.bank)
        pool = self.free_hit_pool(p for p in path.squad if not self.players[p]["buy"])
        for ids in pool.values():
            ids.sort()
        starters, _, score, _ = self.line(original, i)
        original_xi = tuple(sorted(starters))
        options = {original_xi: (score, original)}

        def add_swaps(squad):
            spare = budget - sum(prices[p] for p in squad)
            clubs = Counter(self.players[p]["club"] for p in squad)
            for old in squad:
                if old in self.unknown_sales:
                    continue
                player = self.players[old]
                for new in pool[player["pos"]]:
                    if new in squad or prices[new] > spare + prices[old]:
                        continue
                    club = self.players[new]["club"]
                    if club != player["club"] and clubs[club] >= 3:
                        continue
                    ids = tuple(sorted(new if p == old else p for p in squad))
                    xi, _, points, _ = self.line(ids, i)
                    if points >= score - FREE_HIT_MARGIN:
                        options.setdefault(tuple(sorted(xi)), (points, ids))

        add_swaps(original)
        first_best = max(points for points, _ in options.values())
        seeds = sorted(
            (
                option
                for xi, option in options.items()
                if xi != original_xi and option[0] >= first_best - FREE_HIT_MARGIN
            ),
            key=lambda option: (-option[0], option[1]),
        )
        # Bound the second pass once per selected chip week, outside the path search.
        for _, ids in seeds[:8]:
            add_swaps(ids)
        best_xi = max(options, key=lambda xi: options[xi][0])
        best_score, best = options[best_xi]
        eligible = defaultdict(list)
        best_starters = set(best_xi)
        for xi, (points, _) in options.items():
            if points >= best_score - FREE_HIT_MARGIN:
                eligible[len(best_starters.difference(xi))].append(xi)
        candidates = eligible[2] or eligible[1] or [best_xi]
        seed = [self.frame["fpl_team_id"], self.frame["season"], self.weeks[i]]
        personal_xi = max(candidates, key=lambda xi: digest([*seed, xi]))
        return best, options[personal_xi][1]

    def free_hit_routes(self, route, baseline):
        highest = personal = self.root
        hold_rows = baseline["rows"].copy()
        for i, row in enumerate(route["rows"]):
            chip = row["chip"]
            moves = tuple((m["out"], m["in"]) for m in row["moves"])
            best = pick = None
            if chip == FREE_HIT:
                original = tuple(sorted(row["ids"]))
                best, pick = self.free_hit_choices(highest, i, original)
                # Credit the hold benchmark too when it used the same temporary squad.
                hold = hold_rows[i]
                if (
                    best != original
                    and hold["chip"] == chip
                    and hold["ids"] == row["ids"]
                ):
                    xi, captain, *_ = self.line(best, i)
                    hold_rows[i] = {**hold, "ids": best, "xi": xi, "captain": captain}
            pin = {"chip": chip or "none"}
            highest = next(self.extend(highest, i, pin, False, moves, best))
            personal = next(self.extend(personal, i, pin, False, moves, pick))
        hold = self.replay(hold_rows) or self.replay(baseline["rows"])
        return (
            self.describe(highest, hold),
            self.describe(personal, hold) if highest != personal else None,
            self.describe(hold, hold),
        )

    def actions(self, path, i, pin, hold):
        yield ()
        if hold or pin.get("move") == "roll":
            return
        width = 5 if self.deep else 2
        moves = []
        for old in path.squad:
            if old in self.unknown_sales:
                continue
            if pin.get("move") == "keep" and pin["out"] == old:
                continue
            pool = self.pools[i][self.players[old]["pos"]]
            available = [p for p in pool if p not in path.squad]
            sell = self.sale[old] if old in path.discounts else self.price[old]
            affordable = [p for p in available if self.price[p] <= path.bank + sell]
            picks = set(available[:width] + affordable[:width])
            if available:
                picks.add(
                    min(available, key=lambda p: (self.price[p], -self.values[i][p], p))
                )
            if len(self.players) <= 19:
                picks.update(available)
            if pin.get("in") in available:
                picks.add(pin["in"])
            for new in sorted(picks):
                moves.append((old, new))
        moves.sort(key=lambda m: (self.values[i][m[0]] - self.values[i][m[1]], m))
        exact = len(self.players) <= 19
        singles = moves if exact else moves[: (50 if self.deep else 16)]
        pinned = [
            m
            for m in moves
            if m[1] == pin.get("in") and (not pin.get("out") or m[0] == pin["out"])
        ]
        for m in dict.fromkeys(singles + pinned):
            yield (m,)
        pairs = (
            moves
            if exact
            else list(
                dict.fromkeys(
                    singles[: (14 if self.deep else 5)]
                    + pinned
                    + sorted(
                        moves,
                        key=lambda m: self.price[m[1]]
                        - (
                            self.sale[m[0]]
                            if m[0] in path.discounts
                            else self.price[m[0]]
                        ),
                    )[: (6 if self.deep else 2)]
                )
            )
        )
        for left, right in combinations(pairs, 2):
            if left[0] != right[0] and left[1] != right[1]:
                yield tuple(sorted((left, right)))

    def transfer(self, path, moves):
        if not moves:
            return path
        if any(a in self.unknown_sales for a, _ in moves):
            return None
        bank = path.bank + sum(
            (self.sale[a] if a in path.discounts else self.price[a]) - self.price[b]
            for a, b in moves
        )
        if bank < 0:
            return None
        swaps = dict(moves)
        squad = tuple(sorted(swaps.get(p, p) for p in path.squad))
        if max(Counter(self.players[p]["club"] for p in squad).values()) > 3:
            return None
        return replace(
            path, squad=squad, bank=bank, discounts=path.discounts.difference(swaps)
        )

    def chips_for(self, path, i, moves, pin):
        requested = pin.get("chip", "")
        if requested not in (BOOST, FREE_HIT):
            yield "", 0
        for idx, (chip, start, end) in enumerate(self.chips):
            if (
                requested
                and requested != chip
                and not (requested == "save-boost" and chip == FREE_HIT)
                and not (requested == "save-freehit" and chip == BOOST)
            ):
                continue
            mask = 1 << idx
            if not start <= self.weeks[i] <= end or path.used & mask:
                continue
            if chip == FREE_HIT:
                if moves or pin.get("move") in ("buy", "roll"):
                    continue
                if (path.rows and path.rows[-1].chip == FREE_HIT) or self.frame[
                    "last_fh"
                ] == self.weeks[i] - 1:
                    continue
            yield chip, mask

    def chip_opportunity(self, chip, i, squad, xi, gain):
        if (chip, self.weeks[i]) not in self.reserved:
            return True
        if chip == BOOST:
            bench = [p for p in squad if p not in xi]
            return (
                gain >= BENCH_BOOST_THRESHOLD
                and all(self.scores[i][p] > 0 for p in bench)
                and any(len(self.players[p]["fixtures"][i]) > 1 for p in bench)
            )
        return (
            gain >= FREE_HIT_GAIN_THRESHOLD
            and i + 1 < len(self.weeks)
            and sum(not self.players[p]["fixtures"][i] for p in xi) >= 3
            and sum(
                not self.players[p]["fixtures"][i + 1]
                for p in self.line(squad, i + 1)[0]
            )
            <= 1
        )

    def extend(
        self, path, i, pin, hold, forced=None, temporary=None, saved_lineup=None
    ):
        for moves in self.actions(path, i, pin, hold) if forced is None else (forced,):
            if pin.get("move") == "buy" and not any(
                b == pin["in"] and (not pin.get("out") or a == pin["out"])
                for a, b in moves
            ):
                continue
            if pin.get("move") == "keep" and pin["out"] not in path.squad:
                continue
            state = self.transfer(path, moves)
            if state is None:
                continue
            xi, cap, normal, bench = self.line(state.squad, i)
            line = saved_lineup if pin.get("chip") != FREE_HIT else None
            if not line and i == 0 and self.frame["lineup"]:
                line = replace_lineup(self.frame["lineup"], moves)
            if line:
                xi, cap = tuple(line["xi"]), line["captain"]
                normal = sum(self.scores[i][p] for p in (*xi, cap))
                bench = sum(self.scores[i][p] for p in state.squad if p not in xi)
            for chip, mask in self.chips_for(path, i, moves, pin):
                ids, starters, captain, points = state.squad, xi, cap, normal
                ft = min(5, max(0, path.ft - len(moves)) + 1)
                hit = transfer_hit(len(moves), path.ft)
                if chip == BOOST:
                    points += bench
                if chip == FREE_HIT:
                    ids = temporary or self.free_hit(
                        state.squad, state.discounts, state.bank, i
                    )
                    if ids is None:
                        continue
                    if saved_lineup:
                        starters = tuple(saved_lineup["xi"])
                        captain = saved_lineup["captain"]
                        points = (
                            sum(self.scores[i][p] for p in starters)
                            + self.scores[i][captain]
                        )
                    else:
                        starters, captain, points, _ = self.line(ids, i)
                    ft = path.ft
                if (
                    chip
                    and pin.get("chip") != chip
                    and not self.chip_opportunity(
                        chip,
                        i,
                        state.squad,
                        xi,
                        bench if chip == BOOST else points - normal,
                    )
                ):
                    continue
                row = Week(
                    moves,
                    chip,
                    ids,
                    starters,
                    captain,
                    points,
                    hit,
                    state.bank,
                    ft,
                    points - normal,
                    (
                        saved_lineup["vice"]
                        if saved_lineup and saved_lineup.get("selection") == "planned"
                        else None
                    ),
                )
                yield replace(
                    state,
                    rows=(*path.rows, row),
                    ft=ft,
                    used=path.used | mask,
                    total=path.total + points - hit,
                )

    def estimate(self, path, i):
        # Rank partial paths by finishing with this squad and assigning unused chips.
        normal = []
        bench = []
        for j in range(i + 1, len(self.weeks)):
            _, _, score, extra = self.line(path.squad, j)
            normal.append(score)
            bench.append(extra)
        future = 0
        opportunities = [(0, 0)]
        for idx, (chip, start, end) in enumerate(self.chips):
            if path.used & (1 << idx):
                continue
            prior = opportunities[:]
            for offset, score in enumerate(normal):
                j = i + 1 + offset
                if not start <= self.weeks[j] <= end:
                    continue
                extra = (
                    bench[offset]
                    if chip == BOOST
                    else max(0, self.fh_ceiling[j] - score)
                )
                if not self.chip_opportunity(
                    chip, j, path.squad, self.line(path.squad, j)[0], extra
                ):
                    continue
                opportunities.extend(
                    (taken | 1 << j, points + extra)
                    for taken, points in prior
                    if not taken & (1 << j)
                )
            future = max(points for _, points in opportunities)
        return path.total + sum(normal) + future

    @cached_property
    def reference(self):
        squad = tuple(sorted(self.frame["rival"] or self.root.squad))
        return [self.line(squad, i) for i in range(len(self.weeks))]

    def exposure(self, path):
        weights = Counter()
        for i, row in enumerate(path.rows):
            reference = self.reference[i]
            base_ids = reference[0] + (reference[1],)
            scoring = (row.squad if row.chip == BOOST else row.xi) + (row.captain,)
            for p in scoring:
                weights[p] += self.scores[i][p]
            for p in base_ids:
                weights[p] -= self.scores[i][p]
        return sqrt(sum((v * self.players[p]["risk"]) ** 2 for p, v in weights.items()))

    def _native_search(self, pin, hold):
        assert _planner is not None
        lineup = self.frame["lineup"]
        rows = [
            (pid, p["pos"], p["club"], p["price"], p["buy"], p["scores"])
            for pid, p in self.players.items()
        ]
        routes = _planner.search(
            self,
            rows,
            (self.root.squad, list(self.root.discounts), self.root.bank, self.root.ft),
            [tuple(chip) for chip in self.chips],
            self.frame["last_fh"],
            (lineup["xi"], lineup["captain"]) if lineup else None,
            [xi + (cap,) for xi, cap, *_ in self.reference],
            {pid: p["risk"] for pid, p in self.players.items()},
            {
                pid: (
                    list(map(len, p["fixtures"]))
                    if "fixtures" in p
                    else [0] * len(self.weeks)
                )
                for pid, p in self.players.items()
            },
            (BENCH_BOOST_THRESHOLD, FREE_HIT_GAIN_THRESHOLD),
            {
                "week": 0 if pin.get("week") == "all" else pin.get("week", 0),
                "action": pin.get("move", ""),
                "chip": pin.get("chip", ""),
                "incoming": pin.get("in"),
                "outgoing": pin.get("out"),
                "fixed": (
                    [tuple(m) for m in pin["fixed_moves"]]
                    if "fixed_moves" in pin
                    else None
                ),
            },
            hold,
        )
        # Materialise only the survivors through the same rules as saved routes.
        paths = []
        for route in routes:
            path = self.root
            for i, (moves, chip, temporary) in enumerate(route):
                path = next(
                    self.extend(
                        path,
                        i,
                        {"chip": chip or "none"},
                        hold,
                        tuple(moves),
                        tuple(temporary) if temporary else None,
                    )
                )
            paths.append(path)
        return paths

    def search(self, pin=None, *, hold=False, exhaustive=False, start=None):
        pin = pin or {}
        self.fh_ceiling = [0.0] * len(self.weeks)
        if any(chip == FREE_HIT for chip, _, _ in self.chips):
            for i in range(len(self.weeks)):
                ids = self.free_hit(
                    self.root.squad, self.root.discounts, self.root.bank, i
                )
                if ids is not None:
                    self.fh_ceiling[i] = self.line(ids, i)[2]
        if (
            _planner is not None
            and type(self) is WindowPlanner
            and not exhaustive
            and start is None
        ):
            return self._native_search(pin, hold)
        paths = [start or self.root]
        for i in range(len(paths[0].rows), len(self.weeks)):
            w = self.weeks[i]
            constraint = pin if pin.get("week") == w or pin.get("week") == "all" else {}
            forced = None
            if "fixed_moves" in pin and w <= pin["week"]:
                forced = (
                    tuple(tuple(m) for m in pin["fixed_moves"])
                    if w == pin["week"]
                    else ()
                )
            candidates = {}
            for path in paths:
                for choice in self.extend(path, i, constraint, hold, forced):
                    # Preserve the player and chip required for an explicit future choice.
                    if isinstance(pin.get("week"), int) and w < pin["week"]:
                        if pin.get("in") in choice.squad or (
                            pin.get("out") and pin["out"] not in choice.squad
                        ):
                            continue
                        if any(
                            pin.get("chip") == chip
                            and start <= pin["week"] <= end
                            and choice.used & (1 << idx)
                            for idx, (chip, start, end) in enumerate(self.chips)
                        ):
                            continue
                    key = (
                        choice.squad,
                        choice.discounts,
                        choice.ft,
                        choice.bank,
                        choice.used,
                        choice.rows[-1].chip == FREE_HIT,
                        choice.first_action(),
                    )
                    if key not in candidates or choice.total > candidates[key].total:
                        candidates[key] = choice
            if not candidates:
                return []
            ranked = sorted(
                candidates.values(),
                key=lambda p: (
                    self.estimate(p, i),
                    p.ft,
                    -sum(len(r.moves) for r in p.rows),
                ),
                reverse=True,
            )
            if exhaustive or hold:
                paths = ranked
                continue
            # Preserve genuinely different first actions while exploring future moves.
            paths = ranked[: self.width]
            first = {p.first_action() for p in paths}
            for p in ranked:
                if len(paths) >= self.width * 2:
                    break
                if p.first_action() not in first:
                    paths.append(p)
                    first.add(p.first_action())
            # Keep an opportunity to use each chip before its expiry even when
            # several similar transfer paths occupy the highest scoring slots.
            chip_states = set()
            for p in ranked:
                bucket = (p.used, not any(r.moves for r in p.rows))
                if bucket not in chip_states:
                    chip_states.add(bucket)
                    if p not in paths:
                        paths.append(p)
            chase = max(
                ranked[: self.width * 4],
                key=lambda p: self.estimate(p, i) + 0.25 * self.exposure(p),
            )
            if chase not in paths:
                paths.append(chase)
        return paths

    def validate_free_hit(self, path, ids, lineup=None):
        if len(ids) != 15 or len(set(ids)) != 15:
            raise ValueError("Choose 15 different players.")
        if not self.unknown_sales.issubset(ids):
            raise ValueError(
                "Keep players with no selling price available for this plan."
            )
        if any(
            p not in self.players
            or (p not in path.squad and not self.players[p]["buy"])
            for p in ids
        ):
            raise ValueError(
                "Choose an available replacement for each Free Hit signing."
            )
        if not self.legal_temporary_squad(ids):
            raise ValueError(
                "Choose 2 goalkeepers, 5 defenders, 5 midfielders and 3 forwards, with at most 3 from each club."
            )
        prices, budget = self.free_hit_budget(path.squad, path.discounts, path.bank)
        over = sum(prices[p] for p in ids) - budget
        if over > 0:
            raise ValueError(f"Your Free Hit squad is £{over / 10:.1f}m over budget.")
        if lineup is not None:
            xi, captain = lineup
            if (
                not isinstance(xi, (list, tuple))
                or len(xi) != 11
                or len(set(xi)) != 11
                or not set(xi).issubset(ids)
            ):
                raise ValueError(
                    "Choose 11 different starters from your Free Hit squad."
                )
            positions = Counter(self.players[p]["pos"] for p in xi)
            if (positions[2], positions[3], positions[4]) not in FORMATIONS:
                raise ValueError(
                    "Start one goalkeeper, at least three defenders, two midfielders and one forward."
                )
            if captain not in xi:
                raise ValueError("Choose your captain from the starting XI.")

    def replay(self, rows, *, extend_window=True):
        """Reprice the saved weekly decisions against the current permanent squad."""
        path = self.root
        rows = [r for r in rows if self.weeks[0] <= r["gameweek"] <= self.weeks[-1]]
        if not rows or [r["gameweek"] for r in rows] != self.weeks[: len(rows)]:
            return None
        for i, r in enumerate(rows):
            moves = tuple((m["out"], m["in"]) for m in r["moves"])
            if any(
                a not in path.squad
                or b in path.squad
                or b not in self.players
                or not self.players[b]["buy"]
                or self.players[a]["pos"] != self.players[b]["pos"]
                for a, b in moves
            ):
                return None
            temporary = None
            saved_lineup = None
            if r["chip"] == FREE_HIT:
                temporary = tuple(sorted(r["ids"]))
                if "xi" in r or "captain" in r:
                    saved_lineup = r
                try:
                    self.validate_free_hit(
                        path,
                        temporary,
                        (r.get("xi"), r.get("captain")) if saved_lineup else None,
                    )
                except ValueError:
                    return None
            if r.get("selection") == "planned":
                squad = temporary or (
                    (set(path.squad) - {a for a, _ in moves}) | {b for _, b in moves}
                )
                try:
                    validate_lineup(r, squad, self.players, position_key="pos")
                except ValueError:
                    return None
                saved_lineup = r
            path = next(
                self.extend(
                    path,
                    i,
                    {"chip": r["chip"] or "none"},
                    False,
                    moves,
                    temporary,
                    saved_lineup,
                ),
                None,
            )
            if path is None:
                return None
        if extend_window and len(rows) < len(self.weeks):
            extensions = self.search(start=path)
            return max(extensions, key=lambda p: p.total, default=None)
        return path

    def describe(self, path, baseline):
        rows = []
        estimated_sales = (
            self.sale.keys()
            - window_sale_prices(self.frame, confirmed_only=True).keys()
        )
        for i, (r, base) in enumerate(zip(path.rows, baseline.rows, strict=True)):
            moves = []
            for a, b in r.moves:
                move = {
                    "out": a,
                    "in": b,
                    "out_name": self.players[a]["name"],
                    "in_name": self.players[b]["name"],
                }
                if a in estimated_sales:
                    move["estimated_sale"] = self.sale[a] / 10
                    estimated_sales.remove(a)
                moves.append(move)
            rows.append(
                {
                    "gameweek": self.weeks[i],
                    "moves": moves,
                    "chip": r.chip,
                    "chip_name": CHIP_NAMES[r.chip],
                    "ids": list(r.squad),
                    "xi": list(r.xi),
                    "captain": r.captain,
                    "captain_name": self.players[r.captain]["name"],
                    **(
                        {"vice": r.picked_vice, "selection": "planned"}
                        if r.picked_vice
                        else {}
                    ),
                    "points": r.points - r.hit,
                    "gain": r.points - r.hit - base.points + base.hit,
                    "hit": r.hit,
                    "bank": r.bank / 10,
                    "free_next": r.ft,
                    "chip_gain": r.chip_gain,
                    "temporary_xi": (
                        [self.players[p]["name"] for p in r.xi]
                        if r.chip == FREE_HIT
                        else []
                    ),
                    "bench_names": (
                        [self.players[p]["name"] for p in r.squad if p not in r.xi]
                        if r.chip
                        else []
                    ),
                }
            )
        return {
            "rows": rows,
            "chase_score": path.total + 0.25 * self.exposure(path),
            "total": path.total,
            "gain": path.total - baseline.total,
            "hits": sum(r.hit for r in path.rows),
        }

    def report(self, pin=None):
        base = self.search(hold=True)[0]
        paths = self.search(pin)
        if not paths:
            return {"paths": [], "baseline": self.describe(base, base)}
        if not pin:
            paths.append(base)
        paths.sort(
            key=lambda p: (p.total, p.ft, -sum(len(r.moves) for r in p.rows)),
            reverse=True,
        )
        best = paths[0]
        choices = [("Highest projected points", best)]
        other = next(
            (p for p in paths if p.first_action() != best.first_action()), None
        )
        if other:
            choices.append(("Different first decision", other))
        chase = max(paths, key=lambda p: p.total + 0.25 * self.exposure(p))
        if chase != best:
            if other == chase:
                choices[-1] = ("Different first decision · Chase", chase)
            else:
                choices.append(("Chase alternative", chase))
        return {
            "paths": [
                {"label": label, **self.describe(p, base)} for label, p in choices
            ],
            "baseline": self.describe(base, base),
        }
