use crate::market::Id;
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::{BTreeSet, HashMap};

// The restricted market includes retained players who cannot be bought back.
#[pyfunction]
pub fn free_hit_squads(
    py: Python<'_>,
    pool: Vec<(Id, usize, Id, i64, f64)>,
    required: Vec<Id>,
    penalties: Vec<f64>,
    formations: Vec<(usize, usize, usize)>,
) -> PyResult<Vec<Vec<Id>>> {
    let mut positions: [Vec<Id>; 4] = Default::default();
    let mut clubs = HashMap::new();
    let mut slots = HashMap::new();
    let mut prices = HashMap::new();
    let mut scores = HashMap::new();
    for (pid, k, club, price, score) in pool {
        if !(1..=4).contains(&k) {
            return Err(PyValueError::new_err("Invalid Free Hit position"));
        }
        positions[k - 1].push(pid);
        slots.insert(pid, k - 1);
        clubs.insert(pid, club);
        prices.insert(pid, price);
        scores.insert(pid, score);
    }
    let mut limits = [2usize, 5, 5, 3];
    let mut initial = HashMap::new();
    for p in &required {
        let Some(&k) = slots.get(p) else {
            return Ok(vec![]);
        };
        let count = initial.entry(clubs[p]).or_insert(0usize);
        if limits[k] == 0 || *count >= 3 {
            return Ok(vec![]);
        }
        limits[k] -= 1;
        *count += 1;
    }
    py.detach(move || {
        let mut found = BTreeSet::new();
        let mut cheap = positions.clone();
        for group in &mut cheap {
            group.sort_by(|a, b| {
                prices[a]
                    .cmp(&prices[b])
                    .then(scores[b].total_cmp(&scores[a]))
                    .then(a.cmp(b))
            });
        }
        for penalty in penalties {
            let cost = |p: &Id| penalty * prices[p] as f64 - scores[p];
            for group in &mut positions {
                group.sort_by(|a, b| cost(a).total_cmp(&cost(b)).then(a.cmp(b)));
            }
            for &(d, m, f) in &formations {
                let mut squad = required.clone();
                let mut counts = initial.clone();
                let mut remaining = limits;
                let mut fill = |k: usize, group: &[Id], mut starters: usize| {
                    for &p in group {
                        if remaining[k] == 0 || starters == 0 {
                            break;
                        }
                        if !squad.contains(&p) {
                            let count = counts.entry(clubs[&p]).or_default();
                            if *count >= 3 {
                                continue;
                            }
                            squad.push(p);
                            *count += 1;
                            remaining[k] -= 1;
                        }
                        starters -= 1;
                    }
                };
                for k in (0..4).rev() {
                    fill(k, &positions[k], [1, d, m, f][k]);
                }
                for (k, group) in cheap.iter().enumerate() {
                    fill(k, group, usize::MAX);
                }
                if squad.len() == 15 {
                    squad.sort_unstable();
                    found.insert(squad);
                }
            }
        }
        Ok(found.into_iter().collect())
    })
}
