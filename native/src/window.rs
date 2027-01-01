// Beam search uses the same ordering and pruning rules as WindowPlanner.search.
use crate::market::{Id, Market, Move, PlayerRow, legal, line, market, swap};
use crate::points;
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyFrozenSet, PyTuple},
};
use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
};

const BOOST: &str = "bboost";
const FH: &str = "freehit";
type Chip = (String, usize, usize);
type Decision = (Vec<Move>, String, Option<Vec<Id>>);
type Lineup = (Vec<Id>, Id);

#[derive(FromPyObject)]
struct Config {
    weeks: Vec<usize>,
    deep: bool,
    width: usize,
    sale: HashMap<Id, i64>,
    unknown_sales: HashSet<Id>,
    values: Vec<HashMap<Id, f64>>,
    pools: Vec<HashMap<usize, Vec<Id>>>,
    reserved: HashSet<(String, usize)>,
    fh_ceiling: Vec<f64>,
}
#[derive(Default, FromPyObject)]
#[pyo3(from_item_all)]
pub(crate) struct Pin {
    week: usize,
    #[pyo3(default)]
    action: String,
    #[pyo3(default)]
    chip: String,
    #[pyo3(default)]
    incoming: Option<Id>,
    #[pyo3(default)]
    outgoing: Option<Id>,
    #[pyo3(default)]
    fixed: Option<Vec<Move>>,
}
#[derive(Clone, Hash, Eq, PartialEq)]
struct State {
    squad: Vec<Id>,
    discounts: Vec<Id>,
    bank: i64,
    ft: usize,
    used: u64,
    free_hit: bool,
    first: (Vec<Move>, String),
}
struct Step {
    decision: Decision,
    scoring: Vec<Id>,
}
struct Path {
    state: State,
    steps: Vec<Arc<Step>>,
    total: f64,
    moves: usize,
    estimate: f64,
}
struct Line {
    xi: Vec<Id>,
    captain: Id,
    score: f64,
    bench: f64,
}
type Squads = Arc<Vec<Vec<Id>>>;

struct Search {
    cfg: Config,
    players: Market,
    chips: Vec<Chip>,
    last_fh: usize,
    lineup: Option<Lineup>,
    reference: Vec<Vec<Id>>,
    risk: HashMap<Id, f64>,
    fixtures: HashMap<Id, Vec<usize>>,
    thresholds: (f64, f64),
    solver: Py<PyAny>,
    temporary: HashMap<(usize, Vec<Id>), Squads>,
    lines: HashMap<([Id; 15], usize), Arc<Line>>,
}
impl Search {
    fn price(&self, state: &State, p: Id) -> i64 {
        if state.discounts.contains(&p) {
            self.cfg.sale[&p]
        } else {
            self.players[&p].price
        }
    }
    fn actions(&self, state: &State, i: usize, pin: &Pin) -> Vec<Vec<Move>> {
        let mut actions = vec![vec![]];
        if pin.action == "roll" {
            return actions;
        }
        let exact = self.players.len() <= 19;
        let (width, limit, pair_limit, cheap_limit) = if self.cfg.deep {
            (5, 50, 14, 6)
        } else {
            (2, 16, 5, 2)
        };
        let mut moves = Vec::new();
        for &old in &state.squad {
            if self.cfg.unknown_sales.contains(&old)
                || (pin.action == "keep" && pin.outgoing == Some(old))
            {
                continue;
            }
            let pool = &self.cfg.pools[i][&self.players[&old].pos];
            let ceiling = state.bank + self.price(state, old);
            let mut affordable = 0;
            let mut cheapest = None;
            for (rank, &p) in pool.iter().filter(|p| !state.squad.contains(p)).enumerate() {
                let price = self.players[&p].price;
                if cheapest.is_none_or(|q| price < self.players[&q].price) {
                    cheapest = Some(p);
                }
                let fits = price <= ceiling;
                if exact || rank < width || (fits && affordable < width) || pin.incoming == Some(p)
                {
                    moves.push((old, p));
                }
                if fits {
                    affordable += 1;
                }
            }
            if let Some(p) = cheapest
                && !moves.contains(&(old, p))
            {
                moves.push((old, p));
            }
        }
        let value = &self.cfg.values[i];
        let cost = |&(a, b): &Move| value[&a] - value[&b];
        moves.sort_by(|a, b| cost(a).total_cmp(&cost(b)).then(a.cmp(b)));
        let pinned: Vec<_> = moves
            .iter()
            .filter(|&&(a, b)| Some(b) == pin.incoming && pin.outgoing.is_none_or(|p| p == a))
            .copied()
            .collect();
        let mut singles: Vec<_> = moves
            .iter()
            .take(if exact { moves.len() } else { limit })
            .copied()
            .collect();
        for &m in &pinned {
            if !singles.contains(&m) {
                singles.push(m);
            }
        }
        actions.extend(singles.iter().map(|&m| vec![m]));
        let pairs = if exact {
            moves
        } else {
            singles.truncate(pair_limit);
            moves.sort_by_cached_key(|&(a, b)| self.players[&b].price - self.price(state, a));
            for m in pinned
                .into_iter()
                .chain(moves.into_iter().take(cheap_limit))
            {
                if !singles.contains(&m) {
                    singles.push(m);
                }
            }
            singles
        };
        for (j, &a) in pairs.iter().enumerate() {
            for &b in &pairs[j + 1..] {
                if a.0 != b.0 && a.1 != b.1 {
                    actions.push(vec![a.min(b), a.max(b)]);
                }
            }
        }
        actions
    }
    fn transfer(&self, state: &State, moves: &[Move]) -> Option<State> {
        if moves.is_empty() {
            return Some(state.clone());
        }
        let mut bank = state.bank;
        for &(a, b) in moves {
            if !state.squad.contains(&a)
                || state.squad.contains(&b)
                || self.cfg.unknown_sales.contains(&a)
                || self.players[&a].pos != self.players.get(&b)?.pos
            {
                return None;
            }
            bank += self.price(state, a) - self.players[&b].price;
        }
        if bank < 0 {
            return None;
        }
        let mut squad: Vec<_> = state.squad.iter().map(|&p| swap(p, moves)).collect();
        if !legal(&self.players, &squad) {
            return None;
        }
        squad.sort_unstable();
        let mut discounts = state.discounts.clone();
        discounts.retain(|p| !moves.iter().any(|m| m.0 == *p));
        Some(State {
            bank,
            squad,
            discounts,
            ft: state.ft,
            used: state.used,
            free_hit: state.free_hit,
            first: state.first.clone(),
        })
    }
    fn lineup(&mut self, ids: &[Id], i: usize) -> PyResult<Arc<Line>> {
        let squad = <[Id; 15]>::try_from(ids)
            .map_err(|_| PyValueError::new_err("Invalid planner squad"))?;
        let key = (squad, i);
        if let Some(found) = self.lines.get(&key) {
            return Ok(found.clone());
        }
        let (xi, captain, _, score, bench) = line(&self.players, ids, i, true)?;
        let result = Arc::new(Line {
            xi,
            captain,
            score,
            bench,
        });
        if self.lines.len() >= 24000 {
            self.lines.clear();
        }
        self.lines.insert(key, result.clone());
        Ok(result)
    }
    fn opening(&mut self, ids: &[Id], moves: &[Move], i: usize) -> PyResult<Arc<Line>> {
        if i == 0
            && let Some((starters, cap)) = &self.lineup
        {
            let xi: Vec<_> = starters.iter().map(|&p| swap(p, moves)).collect();
            let captain = swap(*cap, moves);
            let score = points(
                xi.iter()
                    .chain([&captain])
                    .map(|p| self.players[p].scores[0]),
            );
            let bench = points(
                ids.iter()
                    .filter(|p| !xi.contains(p))
                    .map(|p| self.players[p].scores[0]),
            );
            return Ok(Arc::new(Line {
                xi,
                captain,
                score,
                bench,
            }));
        }
        self.lineup(ids, i)
    }
    fn opportunity(
        &mut self,
        chip: &str,
        i: usize,
        ids: &[Id],
        xi: &[Id],
        gain: f64,
    ) -> PyResult<bool> {
        if !self
            .cfg
            .reserved
            .iter()
            .any(|(name, week)| *week == self.cfg.weeks[i] && name == chip)
        {
            return Ok(true);
        }
        if chip == BOOST {
            let bench = ids.iter().filter(|p| !xi.contains(p));
            return Ok(gain >= self.thresholds.0
                && bench.clone().all(|p| self.players[p].scores[i] > 0.)
                && bench.into_iter().any(|p| self.fixtures[p][i] > 1));
        }
        Ok(gain >= self.thresholds.1
            && i + 1 < self.cfg.weeks.len()
            && xi.iter().filter(|p| self.fixtures[p][i] == 0).count() >= 3
            && self
                .lineup(ids, i + 1)?
                .xi
                .iter()
                .filter(|p| self.fixtures[p][i + 1] == 0)
                .count()
                <= 1)
    }
    fn estimate(&mut self, path: &Path, i: usize) -> PyResult<f64> {
        let squad = &path.state.squad;
        let future = (i + 1..self.cfg.weeks.len())
            .map(|j| self.lineup(squad, j))
            .collect::<PyResult<Vec<_>>>()?;
        let mut assignments = vec![(0u64, 0.0)];
        for idx in 0..self.chips.len() {
            if path.state.used & (1 << idx) != 0 {
                continue;
            }
            let (chip, start, end) = self.chips[idx].clone();
            let prior = assignments.len();
            for (offset, row) in future.iter().enumerate() {
                let j = i + 1 + offset;
                if !(start..=end).contains(&self.cfg.weeks[j]) {
                    continue;
                }
                let extra = if chip == BOOST {
                    row.bench
                } else {
                    (self.cfg.fh_ceiling[j] - row.score).max(0.)
                };
                if !self.opportunity(&chip, j, squad, &row.xi, extra)? {
                    continue;
                }
                for k in 0..prior {
                    let (taken, gain) = assignments[k];
                    if taken & (1 << j) == 0 {
                        assignments.push((taken | (1 << j), gain + extra));
                    }
                }
            }
        }
        Ok(path.total
            + points(future.iter().map(|row| row.score))
            + assignments.iter().map(|v| v.1).fold(0., f64::max))
    }
    fn exposure(&self, path: &Path) -> f64 {
        let mut weights = HashMap::new();
        for (i, row) in path.steps.iter().enumerate() {
            for &p in &row.scoring {
                *weights.entry(p).or_insert(0.) += self.players[&p].scores[i];
            }
            for &p in &self.reference[i] {
                *weights.entry(p).or_insert(0.) -= self.players[&p].scores[i];
            }
        }
        points(weights.iter().map(|(p, w)| (w * self.risk[p]).powi(2))).sqrt()
    }
    fn free_hit(&mut self, state: &State, i: usize) -> PyResult<Option<Vec<Id>>> {
        let retained: Vec<_> = state
            .squad
            .iter()
            .copied()
            .filter(|p| !self.players[p].buy)
            .collect();
        let key = (i, retained);
        let candidates = if let Some(pool) = self.temporary.get(&key) {
            pool.clone()
        } else {
            let mut pool: Vec<Vec<Id>> = Python::attach(|py| {
                let retained = PyTuple::new(py, &key.1)?;
                self.solver
                    .call_method1(py, "fh_candidates", (i, retained))?
                    .extract(py)
            })?;
            pool.retain(|ids| {
                ids.len() == 15
                    && ids.iter().all(|p| self.players.contains_key(p))
                    && self.cfg.unknown_sales.iter().all(|p| ids.contains(p))
            });
            if self.temporary.len() >= 128 {
                self.temporary.clear();
            }
            self.temporary
                .entry(key)
                .or_insert_with(|| Arc::new(pool))
                .clone()
        };
        let budget = state.bank
            + state
                .squad
                .iter()
                .map(|&p| self.price(state, p))
                .sum::<i64>();
        let mut best = None;
        let mut score = f64::NEG_INFINITY;
        if state.bank >= 0 && legal(&self.players, &state.squad) {
            best = Some(&state.squad);
            score = self.lineup(&state.squad, i)?.score;
        }
        let mut affordable = false;
        for ids in candidates.iter() {
            if ids.iter().map(|&p| self.price(state, p)).sum::<i64>() > budget {
                continue;
            }
            affordable = true;
            let value = self.lineup(ids, i)?.score;
            if value > score {
                score = value;
                best = Some(ids);
            }
        }
        if affordable {
            return Ok(best.cloned());
        }
        // The original club-by-club feasibility solver handles shortlist misses.
        Python::attach(|py| {
            let squad = PyTuple::new(py, &state.squad)?;
            let discounts = PyFrozenSet::new(py, &state.discounts)?;
            self.solver
                .call_method1(py, "free_hit", (squad, discounts, state.bank, i))?
                .extract(py)
        })
    }
    fn expand(&mut self, path: &Path, i: usize, pin: &Pin, hold: bool) -> PyResult<Vec<Path>> {
        let week = self.cfg.weeks[i];
        let empty = Pin::default();
        let now = if pin.week == 0 || pin.week == week {
            pin
        } else {
            &empty
        };
        if now.action == "keep" && !now.outgoing.is_some_and(|p| path.state.squad.contains(&p)) {
            return Ok(vec![]);
        }
        let actions = if let Some(fixed) = &pin.fixed
            && week <= pin.week
        {
            vec![if week == pin.week {
                fixed.clone()
            } else {
                vec![]
            }]
        } else if hold {
            vec![vec![]]
        } else {
            self.actions(&path.state, i, now)
        };
        let mut result = Vec::new();
        for moves in actions {
            if now.action == "buy"
                && !moves
                    .iter()
                    .any(|&(a, b)| Some(b) == now.incoming && now.outgoing.is_none_or(|p| a == p))
            {
                continue;
            }
            let Some(state) = self.transfer(&path.state, &moves) else {
                continue;
            };
            if week < pin.week
                && (pin.incoming.is_some_and(|p| state.squad.contains(&p))
                    || pin.outgoing.is_some_and(|p| !state.squad.contains(&p)))
            {
                continue;
            }
            let normal = self.opening(&state.squad, &moves, i)?;
            let mut available = vec![];
            if now.chip != BOOST && now.chip != FH {
                available.push(("", 0));
            }
            for (idx, (chip, start, end)) in self.chips.iter().enumerate() {
                if !(*start..=*end).contains(&week) || state.used & (1 << idx) != 0 {
                    continue;
                }
                if week < pin.week && pin.chip == *chip && pin.week <= *end {
                    continue;
                }
                if !now.chip.is_empty()
                    && now.chip != *chip
                    && !(now.chip == "save-boost" && chip == FH
                        || now.chip == "save-freehit" && chip == BOOST)
                {
                    continue;
                }
                if chip == FH
                    && (!moves.is_empty()
                        || matches!(now.action.as_str(), "buy" | "roll")
                        || state.free_hit
                        || self.last_fh + 1 == week)
                {
                    continue;
                }
                available.push((if chip == FH { FH } else { BOOST }, 1 << idx));
            }
            for (chip, mask) in available {
                let (temporary, row) = if chip == FH {
                    let Some(ids) = self.free_hit(&state, i)? else {
                        continue;
                    };
                    let row = self.lineup(&ids, i)?;
                    (Some(ids), row)
                } else {
                    (None, normal.clone())
                };
                let gain = if chip == BOOST {
                    normal.bench
                } else {
                    row.score - normal.score
                };
                if !chip.is_empty()
                    && now.chip != chip
                    && !self.opportunity(chip, i, &state.squad, &normal.xi, gain)?
                {
                    continue;
                }
                let mut next = state.clone();
                next.free_hit = chip == FH;
                if !next.free_hit {
                    next.ft = (state.ft.saturating_sub(moves.len()) + 1).min(5);
                }
                next.used |= mask;
                if i == 0 {
                    next.first = (moves.clone(), chip.to_string());
                }
                let mut scoring = if chip == BOOST {
                    state.squad.clone()
                } else {
                    row.xi.clone()
                };
                scoring.push(row.captain);
                let mut steps = path.steps.clone();
                steps.push(Arc::new(Step {
                    decision: (moves.clone(), chip.to_string(), temporary),
                    scoring,
                }));
                let hit = 4 * moves.len().saturating_sub(state.ft);
                let score = if chip == BOOST {
                    normal.score + gain
                } else {
                    row.score
                };
                result.push(Path {
                    state: next,
                    steps,
                    total: path.total + score - hit as f64,
                    moves: path.moves + moves.len(),
                    estimate: 0.,
                });
            }
        }
        Ok(result)
    }
    fn run(&mut self, root: State, pin: Pin, hold: bool) -> PyResult<Vec<Vec<Decision>>> {
        let mut paths = vec![Path {
            state: root,
            steps: vec![],
            total: 0.,
            moves: 0,
            estimate: 0.,
        }];
        for i in 0..self.cfg.weeks.len() {
            // Stable insertion order determines the winner of exact ties.
            let mut index: HashMap<State, usize> = HashMap::new();
            let mut ranked: Vec<Path> = Vec::new();
            for path in &paths {
                for choice in self.expand(path, i, &pin, hold)? {
                    if let Some(&k) = index.get(&choice.state) {
                        if choice.total > ranked[k].total {
                            ranked[k] = choice;
                        }
                    } else {
                        index.insert(choice.state.clone(), ranked.len());
                        ranked.push(choice);
                    }
                }
            }
            if ranked.is_empty() {
                return Ok(vec![]);
            }
            for path in &mut ranked {
                path.estimate = self.estimate(path, i)?;
            }
            ranked.sort_by(|a, b| {
                b.estimate
                    .total_cmp(&a.estimate)
                    .then(b.state.ft.cmp(&a.state.ft))
                    .then(a.moves.cmp(&b.moves))
            });
            let width = self.cfg.width;
            if hold || ranked.len() <= width {
                paths = ranked;
                continue;
            }
            let mut keep: Vec<_> = (0..width).collect();
            let mut first: HashSet<_> = ranked[..width].iter().map(|p| &p.state.first).collect();
            for (idx, p) in ranked.iter().enumerate().skip(width) {
                if keep.len() >= width * 2 {
                    break;
                }
                if first.insert(&p.state.first) {
                    keep.push(idx);
                }
            }
            let mut chips = HashSet::new();
            let mut chase = (0, f64::NEG_INFINITY);
            for (idx, p) in ranked.iter().enumerate() {
                if chips.insert((p.state.used, p.moves == 0)) && !keep.contains(&idx) {
                    keep.push(idx);
                }
                if idx < width * 4 {
                    let value = p.estimate + 0.25 * self.exposure(p);
                    if value > chase.1 {
                        chase = (idx, value);
                    }
                }
            }
            if !keep.contains(&chase.0) {
                keep.push(chase.0);
            }
            let mut ranked: Vec<_> = ranked.into_iter().map(Some).collect();
            paths = keep
                .into_iter()
                .map(|k| ranked[k].take().expect("unique path index"))
                .collect();
        }
        Ok(paths
            .into_iter()
            .map(|p| p.steps.iter().map(|s| s.decision.clone()).collect())
            .collect())
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(crate) fn search(
    py: Python<'_>,
    solver: Py<PyAny>,
    rows: Vec<PlayerRow>,
    root: (Vec<Id>, Vec<Id>, i64, usize),
    chips: Vec<Chip>,
    last_fh: usize,
    lineup: Option<Lineup>,
    reference: Vec<Vec<Id>>,
    risk: HashMap<Id, f64>,
    fixtures: HashMap<Id, Vec<usize>>,
    thresholds: (f64, f64),
    pin: Pin,
    hold: bool,
) -> PyResult<Vec<Vec<Decision>>> {
    let cfg: Config = solver.extract(py)?;
    let (squad, discounts, bank, ft) = root;
    let n = cfg.weeks.len();
    let players = market(rows, &squad, n)?;
    if cfg.width == 0
        || cfg.width > 10000
        || chips.len() > 8
        || cfg.values.len() != n
        || cfg.pools.len() != n
        || cfg.fh_ceiling.len() != n
        || reference.len() != n
        || reference.iter().flatten().any(|p| !players.contains_key(p))
        || discounts.iter().any(|p| !cfg.sale.contains_key(p))
        || lineup
            .as_ref()
            .is_some_and(|(xi, cap)| !squad.contains(cap) || xi.iter().any(|p| !squad.contains(p)))
        || players.keys().any(|p| {
            !risk.contains_key(p)
                || fixtures.get(p).is_none_or(|v| v.len() != n)
                || cfg.values.iter().any(|v| !v.contains_key(p))
        })
        || cfg.pools.iter().any(|pool| {
            (1..=4).any(|k| !pool.contains_key(&k))
                || pool.values().flatten().any(|p| !players.contains_key(p))
        })
    {
        return Err(PyValueError::new_err("Invalid planner window"));
    }
    let state = State {
        squad,
        discounts,
        bank,
        ft,
        used: 0,
        free_hit: false,
        first: Default::default(),
    };
    let mut search = Search {
        cfg,
        players,
        chips,
        last_fh,
        lineup,
        reference,
        risk,
        fixtures,
        thresholds,
        solver,
        temporary: HashMap::new(),
        lines: HashMap::new(),
    };
    py.detach(move || search.run(state, pin, hold))
}
