use crate::{Selection, points, select};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::collections::HashMap;

pub type Id = i64;
pub type Move = (Id, Id);
pub type PlayerRow = (Id, usize, Id, i64, bool, Vec<f64>);
pub struct Player {
    pub pos: usize,
    pub club: Id,
    pub price: i64,
    pub buy: bool,
    pub scores: Vec<f64>,
}
pub type Market = HashMap<Id, Player>;

pub fn market(rows: Vec<PlayerRow>, squad: &[Id], weeks: usize) -> PyResult<Market> {
    let mut players = Market::new();
    for (id, pos, club, price, buy, scores) in rows {
        if !(1..=4).contains(&pos) || scores.len() != weeks || scores.iter().any(|v| !v.is_finite())
        {
            return Err(PyValueError::new_err("Invalid player forecast"));
        }
        players.insert(
            id,
            Player {
                pos,
                club,
                price,
                buy,
                scores,
            },
        );
    }
    if squad.len() != 15
        || !(1..=38).contains(&weeks)
        || squad.iter().any(|p| !players.contains_key(p))
    {
        return Err(PyValueError::new_err("Invalid planner inputs"));
    }
    Ok(players)
}

pub fn legal(players: &Market, ids: &[Id]) -> bool {
    let mut clubs = [0; 15];
    for (i, p) in ids.iter().enumerate() {
        let club = players[p].club;
        if clubs[..i].iter().filter(|&&c| c == club).count() >= 3 {
            return false;
        }
        clubs[i] = club;
    }
    true
}

pub fn line(players: &Market, ids: &[Id], i: usize, ahead: bool) -> PyResult<Selection> {
    select(
        ids.iter()
            .map(|p| (*p, players[p].pos, players[p].scores[i]))
            .collect(),
        ahead,
    )
}

pub fn swap(p: Id, moves: &[Move]) -> Id {
    moves.iter().find(|m| m.0 == p).map_or(p, |m| m.1)
}

type Evaluated = (Vec<Move>, Vec<Selection>);

// Select the same overall, immediate, funding and later-deadline options as the editor.
#[pyfunction]
pub fn transfers(
    py: Python<'_>,
    rows: Vec<PlayerRow>,
    ids: Vec<Id>,
    sales: HashMap<Id, i64>,
    bank: Option<i64>,
    weeks: usize,
) -> PyResult<Vec<Evaluated>> {
    let players = market(rows, &ids, weeks)?;
    py.detach(move || {
        let mut pools: [Vec<Id>; 4] = Default::default();
        let mut totals = HashMap::new();
        for (&p, player) in &players {
            let total = points(player.scores.iter().copied());
            if player.buy && total > 0. && !ids.contains(&p) {
                totals.insert(p, total);
                pools[player.pos - 1].push(p);
            }
        }
        let mut immediate = pools.clone();
        for pool in &mut pools {
            pool.sort_by(|a, b| totals[b].total_cmp(&totals[a]).then(a.cmp(b)));
        }
        for pool in &mut immediate {
            pool.sort_by(|a, b| {
                players[b].scores[0]
                    .total_cmp(&players[a].scores[0])
                    .then(a.cmp(b))
            });
        }
        let cheapest = pools
            .each_ref()
            .map(|pool| pool.iter().min_by_key(|p| players[p].price).copied());
        let mut opportunities = Vec::new();
        let sale = |p: &Id| sales.get(p).copied().unwrap_or(players[p].price);
        for &out in &ids {
            let pos = players[&out].pos - 1;
            let pool = &pools[pos];
            let immediate = &immediate[pos];
            let mut selected: Vec<_> = pool.iter().take(4).copied().collect();
            selected.extend(immediate.iter().take(2));
            selected.extend(cheapest[pos]);
            if let Some(bank) = bank {
                let ceiling = bank + sale(&out);
                let mut pool: Vec<_> = pool
                    .iter()
                    .copied()
                    .filter(|p| players[p].price <= ceiling)
                    .collect();
                selected.extend(pool.iter().take(2));
                if let Some(&p) = immediate.iter().find(|&&p| {
                    if players[&p].price > ceiling {
                        return false;
                    }
                    let squad: Vec<_> = ids.iter().map(|&q| if q == out { p } else { q }).collect();
                    legal(&players, &squad)
                }) {
                    selected.push(p);
                }
                pool.retain(|p| {
                    players[p].club == players[&out].club
                        || ids
                            .iter()
                            .filter(|q| players[q].club == players[p].club)
                            .count()
                            < 3
                });
                for i in 0..weeks {
                    let remaining = |p: &Id| points(players[p].scores[i..].iter().copied());
                    if let Some(&p) = pool
                        .iter()
                        .max_by(|a, b| remaining(a).total_cmp(&remaining(b)).then(b.cmp(a)))
                    {
                        selected.push(p);
                    }
                }
            }
            for p in selected {
                if !opportunities.contains(&(out, p)) {
                    opportunities.push((out, p));
                }
            }
        }
        let mut result = Vec::new();
        let mut evaluate = |moves: &[Move]| -> PyResult<()> {
            if bank.is_some_and(|b| {
                moves
                    .iter()
                    .map(|(a, p)| players[p].price - sale(a))
                    .sum::<i64>()
                    > b
            }) {
                return Ok(());
            }
            let squad: Vec<_> = ids.iter().map(|&p| swap(p, moves)).collect();
            if !legal(&players, &squad) {
                return Ok(());
            }
            let lines = (0..weeks)
                .map(|i| line(&players, &squad, i, false))
                .collect::<PyResult<_>>()?;
            result.push((moves.to_vec(), lines));
            Ok(())
        };
        for &m in &opportunities {
            evaluate(&[m])?;
        }
        for (i, &a) in opportunities.iter().enumerate() {
            for &b in &opportunities[i + 1..] {
                if a.0 != b.0 && a.1 != b.1 {
                    evaluate(&[a, b])?;
                }
            }
        }
        Ok(result)
    })
}
