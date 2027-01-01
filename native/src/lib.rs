mod forecast;
mod free_hit;
mod market;
mod window;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

type Player = (i64, usize, f64);
type Selection = (Vec<i64>, i64, i64, f64, f64);

// Match Python 3.12+ sum on finite projections, including near-tied formations.
fn points(players: impl Iterator<Item = f64>) -> f64 {
    let (mut total, mut correction) = (0.0_f64, 0.0);
    for p in players {
        let next = total + p;
        correction += if total.abs() >= p.abs() {
            (total - next) + p
        } else {
            (p - next) + total
        };
        total = next;
    }
    total + correction
}

#[pyfunction]
fn select(squad: Vec<Player>, ahead: bool) -> PyResult<Selection> {
    let mut groups = [[0; 5]; 4];
    let mut counts = [0; 4];
    let invalid = || PyValueError::new_err("Invalid planner squad");
    if squad.len() != 15
        || squad
            .iter()
            .any(|p| !(1..=4).contains(&p.1) || !p.2.is_finite())
    {
        return Err(invalid());
    }
    let mut order: [usize; 15] = std::array::from_fn(|i| i);
    order.sort_unstable_by(|&a, &b| {
        squad[b]
            .2
            .partial_cmp(&squad[a].2)
            .unwrap()
            .then(squad[a].0.cmp(&squad[b].0))
    });
    for &i in &order {
        let pos = squad[i].1 - 1;
        *groups[pos].get_mut(counts[pos]).ok_or_else(invalid)? = i;
        counts[pos] += 1;
    }
    if counts != [2, 5, 5, 3] {
        return Err(invalid());
    }

    // Every formation takes the best player at each position.
    let captain = order[0];
    let mut best = Vec::with_capacity(11);
    let mut score = f64::NEG_INFINITY;
    let mut xi = Vec::with_capacity(11);
    let mut consider = |shape: [usize; 4]| {
        xi.clear();
        for (group, count) in groups.iter().zip(shape) {
            xi.extend_from_slice(&group[..count]);
        }
        if ahead {
            // Window search breaks ties by player ID across all flex positions.
            for &i in &order {
                if squad[i].1 != 1 && !xi.contains(&i) {
                    xi.push(i);
                    if xi.len() == 11 {
                        break;
                    }
                }
            }
        }
        let value = points(xi.iter().map(|&i| squad[i].2)) + squad[captain].2;
        if value > score {
            score = value;
            best.clone_from(&xi);
        }
    };
    if ahead {
        consider([1, 3, 2, 1]);
    } else {
        // Preserve the deadline planner's first-formation tie break.
        for d in 3..=5 {
            for m in 2..=5 {
                let f = 10 - d - m;
                if (1..=3).contains(&f) {
                    consider([1, d, m, f]);
                }
            }
        }
    }
    let vice = order
        .iter()
        .skip(1)
        .find(|i| best.contains(i))
        .ok_or_else(invalid)?;
    let bench = points((0..15).filter(|i| !best.contains(i)).map(|i| squad[i].2));
    Ok((
        best.iter().map(|&i| squad[i].0).collect(),
        squad[captain].0,
        squad[*vice].0,
        score,
        bench,
    ))
}

#[pymodule]
fn _planner(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(forecast::project, m)?)?;
    m.add_function(wrap_pyfunction!(free_hit::free_hit_squads, m)?)?;
    m.add_function(wrap_pyfunction!(window::search, m)?)?;
    m.add_function(wrap_pyfunction!(market::transfers, m)?)?;
    m.add_function(wrap_pyfunction!(select, m)?)
}
