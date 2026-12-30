// Points-only equivalent of CalibratedComponentForecast for the live planner.
// Compute rates once per player, then apply the scheduled fixtures each week.
use crate::points;
use pyo3::prelude::*;

type Week = (f64, f64, f64, f64, Vec<(f64, f64)>);
type Match = (f64, Option<f64>, Option<f64>, [f64; 8]);

fn poisson_floor(lambda: f64, divisor: usize) -> f64 {
    let mut probability = (-lambda).exp();
    let mut score = 0.;
    for count in 1..100 {
        probability *= lambda / count as f64;
        score += (count / divisor) as f64 * probability;
    }
    score
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn project(
    position: usize,
    season: usize,
    played: f64,
    attack: [(f64, f64); 2],
    history: Vec<Match>,
    config: (f64, f64, f64),
    calibration: (f64, f64),
    weeks: Vec<Week>,
) -> PyResult<Vec<f64>> {
    let (goal, clean) = match position {
        1 => (if season >= 2024 { 10. } else { 6. }, 4.),
        2 => (6., 4.),
        3 => (5., 1.),
        4 => (4., 0.),
        _ => return Err(pyo3::exceptions::PyValueError::new_err("Invalid position")),
    };
    let (prior, recent_prior, weight) = config;
    let minutes = points(history.iter().map(|h| h.0));
    let rates = [0.2, 0.15, 0.01, 3., 0., 0., 0.];
    let [bonus, yellow, red, saves, saved, missed, own] = std::array::from_fn(|i| {
        (points(history.iter().map(|h| h.3[i])) * 90. + prior * rates[i]) / (minutes + prior)
    });
    let (threshold, base) = if position == 2 {
        (10., 0.15)
    } else {
        (12., 0.05)
    };
    let eligible = history.iter().filter(|h| h.0 > 0.);
    let successes = eligible.clone().filter(|h| h.3[7] >= threshold).count();
    let defensive = if season >= 2025 && position != 1 {
        2. * ((successes as f64 + 5. * base) / (eligible.count() as f64 + 5.))
    } else {
        0.
    };
    let recent = &history[history.len().saturating_sub(6)..];
    let weights: Vec<_> = (0..recent.len())
        .rev()
        .map(|i| weight.powf(i as f64))
        .collect();
    let recent_minutes = points(recent.iter().zip(&weights).map(|(h, w)| h.0 * w));
    let [goals, assists] = std::array::from_fn(|i| {
        let (value, base) = attack[i];
        let rate = (value * 90. + prior * base) / (played + prior);
        let field = |h: &Match| if i == 0 { h.1 } else { h.2 };
        let latest = recent.iter().any(|h| field(h).is_some()).then(|| {
            let stat = points(
                recent
                    .iter()
                    .zip(&weights)
                    .map(|(h, w)| field(h).unwrap_or(0.) * w),
            );
            (90. * stat + recent_prior * rate) / (recent_minutes + recent_prior)
        });
        (rate, latest)
    });
    let (slope, intercept) = calibration;
    Ok(weeks
        .into_iter()
        .map(|(decay, expected, play, sixty, fixtures)| {
            let rate = |(base, latest): (f64, Option<f64>)| {
                latest.map_or(base, |r| decay * r + (1. - decay) * base)
            };
            let exposure = expected / 90.;
            let conditional = if play > 0. { exposure / play } else { 0. };
            let appearances = play * fixtures.len() as f64;
            let mut totals = [0.; 11];
            for (factor, conceded) in fixtures {
                totals[0] += play + sixty;
                totals[1] += rate(goals) * exposure * factor * goal;
                totals[2] += rate(assists) * exposure * factor * 3.;
                totals[3] += (-conceded).exp() * sixty * clean;
                if position == 1 {
                    totals[4] += play * poisson_floor(saves * conditional, 3);
                }
                totals[5] += bonus * exposure;
                totals[6] -= (yellow + 3. * red) * exposure;
                if position <= 2 {
                    totals[7] -= play * poisson_floor(conceded * conditional, 2);
                }
                totals[8] += defensive * play;
                totals[9] += (5. * saved - 2. * missed) * exposure;
                totals[10] -= 2. * own * exposure;
            }
            (slope * points(totals.into_iter()) + intercept * appearances).max(0.)
        })
        .collect())
}
