# Forecast delivery epochs

## Epoch 11 · Deadline capture and replay

The worker freezes six target gameweeks per origin, through GW38, in a separate study record. It archives public bookmaker quotes, match rosters and set-piece orders and collects final FPL labels by fixture. Candidate inputs use completed season history, with the recent six fixtures available to the minutes and attack calculations. Coverage is recorded by club. The frozen GW12 reference reproduced all 674 v12 scores exactly. Seven focused replay and capture tests passed at this checkpoint.

## Epoch 12 · A shared goal estimate per side

Fit venue, difficulty and opponent-adjusted xG on the 2022/23 archive and selected on 2023/24. Team-goal deviance was 1.249, 1.235 and 1.109 respectively. The selected xG model also had the lowest deviance on the inspected 2024/25 and 2025/26 diagnostic seasons. Historical difficulty is a lagged proxy. Every attacking allocation, including the reserve for own goals and missing players, reconciles to the opponent's conceded mean. The parameters, source hashes and diagnostic scores are in [the fitted artifact](forecast-study-team.json).

## Epoch 13 · Starts and minutes

Each side allocates one goalkeeper and ten outfield starts under per-player availability caps. Missing capacity is explicit. Conditional starter and cameo minutes supply the probabilities of playing and reaching 60 minutes and the clean-sheet exposure. Rest uses previous league fixtures, matched cup appearances and earlier legs in the forecast. Sunderland's GW12 starts sum to eleven in the challenger, versus 8.55 in the frozen reference. Four focused study tests passed at this checkpoint.

## Epoch 14 · Set pieces and Fantasy assists

Joined player-match shot events identify the penalty portion of historical xG. The model redistributes a club's existing goal expectation using the penalty order and likely minutes on the pitch. Matched direct free-kick goals and dead-ball assists support separate role adjustments. Missing event coverage keeps the original allocation. Season-specific FPL assist totals fit shrinkage factors by position. The deputy-taker regression preserves the team's goal total.

## Epoch 15 · Defensive contribution and bonus

A season-specific model estimates the probability of crossing the official defensive threshold conditional on position, minutes and opponent workload. A separate ridge model fits BPS to match events and player residuals. Deterministic simulations award bonus across the two clubs using competition ranks and ties. The study captures DC-only, bonus-only and combined variants and reports the available goalkeeper save detail. Six focused tests passed and the legacy GW12 replay remained exact.

## Epoch 16 · Market benchmarks and promotion decision

**Keep the challenger in shadow.** v12 is the registered comparison model. The final combined challenger performed better in one inspected season and slightly worse in the next. Each comparison uses the union of the two models’ top 40 players for that deadline. RMSE is pooled across those players. The interval is for the mean of paired gameweek RMSE differences, challenger minus v12.

| Diagnostic season | Gameweeks | Candidate observations | v12 RMSE | Combined RMSE | Mean weekly difference [95% interval] | XI / captain mean point differences |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 2024/25 | 34 | 1,660 | 3.960 | 3.931 | −0.031 [−0.052, −0.008] | +4.35 / +1.00 |
| 2025/26 | 35 | 1,742 | 3.612 | 3.627 | +0.010 [−0.022, +0.045] | +2.89 / −0.23 |

The historical CSVs reconstruct the next gameweek, fixture difficulty and availability. They lack contemporary market quotes, official expected-points snapshots, taker orders and news overrides. The set-piece comparison in these seasons primarily measures the FPL assist adjustment. Exact multi-horizon comparisons and market/news attribution start with genuine prospective captures. The machine-readable report includes team-goal errors, clean-sheet and appearance Brier scores (the MSE of each binary label), minutes MAE, individual component errors, position and fixture calibration, stage-by-stage comparisons and source hashes. [Historical diagnostics](forecast-study-diagnostics.json) · [Promotion policy](forecast-study-policy.json)

The first local study origin captured 674 players for GW13–18. Replaying its frozen inputs reproduced all six target forecasts exactly. Ten public league and European match summaries were available. The odds feed had zero matching quotes across those target fixtures at capture time. The local GW13 FPL capture reports `heuristic-v1` as the selected planner, while the earlier GW12 capture reports v12. The study uses a separate version and leaves planner selection under the existing deployment setting. [Local GW13 verification](forecast-study-live-check.json)

## Epoch 17 · Completed matches and shadow weight comparisons

Player forecasts and study captures now use FPL's `finished` flag. The history worker records which fixtures were complete before fetching each player's rows. An in-play snapshot stays ineligible after the final whistle. Legacy snapshots also need three hours between kickoff and retrieval. Historical CSV reconstructions use the three-hour proxy for fixtures absent from the reconstructed schedule. Genuine zero-minute appearances in completed fixture histories remain eligible observations.

The worker still fetches at most 20 player histories in a batch. It reserves up to 15 places for forecast candidates and up to three for likely missing starters in recent fixtures nearest to eleven observed starters on both sides. Remaining places include the oldest due histories. `check_forecast_history` reports candidate readiness alongside the last study capture's source coverage for each target. Counts distinguish team xG, fixture-difficulty fallback, matched player-events, bookmaker quotes and news overrides with a previous issued forecast.

New captures use `forecast-experiment-v5` and `forecast-study-v2`. Prior versions retain their own records. The registered challenger is still the calibrated combined model. The study also scores v12 and combined with attacker calibration removed on each pair's shared top-40 union. The table shows the mean weekly RMSE difference for removing calibration, with paired 95% gameweek-bootstrap intervals. Lower is better.

| Inspected reconstruction | Weeks | V12 without attacker calibration | Combined without attacker calibration |
| --- | ---: | ---: | ---: |
| 2024/25 | 34 | −0.015 [−0.035, +0.006] | −0.025 [−0.042, −0.007] |
| 2025/26 | 35 | −0.031 [−0.047, −0.016] | −0.040 [−0.053, −0.026] |

The horizon reports compare start, appearance, 60-minute and minutes forecasts for realised starters, substitutes and unused players. They isolate the dated-return assumption against the same lineup model holding next-round availability fixed. Team-goal and player errors are split by team xG availability. The set-piece comparison holds the FPL assist correction fixed and scores players with joined historical events. The odds comparison requires every fixture in a player's target week to have a quote. News reports pair affected players with the last forecast issued for that fixture before the override when available. The defensive-contribution stage retains the simpler bonus estimate for its comparison against combined.

The archives supply next-week diagnostics. Genuine pre-deadline captures supply longer-horizon and external-source evidence. The promotion thresholds continue to apply to the registered next-gameweek comparison. [Study policy](forecast-study-policy-v2.json)

### Running the study

Set `FPL_PLAYER_MODEL=reviewed` to use Decision v12 while the study collects evidence. After reviewing a qualifying live report, run `python manage.py promote_forecast_study --season 2026/27`. The command rechecks the criteria and records the decision for that season, model fingerprint and policy.

After approval, the planner, Best XI, captain estimates and transfer comparisons use the combined forecast for the next gameweek. The registered accuracy test covers that horizon. Later gameweeks use v12, as do weeks with a changed schedule and players whose club or availability has changed since capture. Web and worker processes read the model setting at startup.

Apply migration `rivals.0029` and run the normal FPL worker. Its study jobs freeze GW+1 through GW+6, collect free source observations, and score final fixture results as player histories arrive. The live report identifies which origins match the registered fingerprint, pending targets, club history coverage, benchmark coverage and the outstanding promotion gates. The comparison requires ten completed live gameweeks under one policy and model fingerprint. A positive verdict opens a rollout review.

```sh
python manage.py migrate
python manage.py report_forecasts --experiment-version forecast-study-v2 --season 2026/27 --gameweek 13 --player 127 --player 400
python manage.py report_forecasts --experiment-version forecast-study-v2 --summary
python manage.py report_forecasts --experiment-version forecast-study-v2 --export /tmp/study-frames.json
python manage.py backtest_forecasts --study --snapshots /tmp/study-frames.json \
  --holdout-seasons 2026/27 --output /tmp/study-replay.json
python manage.py backtest_forecasts --study --vaastav-root /path/to/Fantasy-Premier-League \
  --holdout-seasons 2025-26 --output /tmp/study-diagnostic.json
```

Fit the team-goal artifact with `fit_forecast_study --csv-2022 PATH --csv-2023 PATH --csv-2024 PATH --csv-2025 PATH --output PATH`. The first two CSVs supply fitting and selection data. The last two supply diagnostic labels. Each input is the respective season’s merged gameweek CSV. The DC and BPS fits use the season-to-date player history available at each origin.

The worker archives bookmaker win/draw/loss and over/under 2.5 quotes together. It removes the margin separately from each market and fits two Poisson goal means to the total and home–away balance. Each observation records its retrieval time. Fixtures without eligible prices, including partially quoted doubles, are excluded from the market comparison. Free match summaries provide cup minutes and penalty/dead-ball events where rosters and player identities match. Coverage can vary by deadline. [Football-Data fixture odds](https://football-data.co.uk/data.php) · [ESPN public match data](https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard)

For a confirmed news update, use `record_forecast_news --season SEASON --fixture ID --player ID --availability PROBABILITY --source SOURCE`. Probability runs from zero to one. The worker freezes the ordinary and news-adjusted predictions together, with the source and observation time. A completed or expired origin cannot be rewritten.

## GW14 prospective comparison · 7 December 2026

The 4 December 15:15 UTC study capture preceded the 5 December 11:00 UTC deadline. All ten fixtures had provisional full-time scores on 7 December. FPL still marked the event unchecked. These GW14 figures use the official live points and remain provisional. The candidate pool is the union of the registered models’ top 40, with 55 players in each week. [Official GW14 points](https://fantasy.premierleague.com/api/event/14/live/)

| Forecast | GW13 RMSE | GW14 RMSE | GW14 Poisson deviance |
|---|---:|---:|---:|
| Decision v12 | 2.910 | 3.903 | 3.300 |
| Reviewed combined | 3.274 | 3.856 | 3.162 |
| Combined without attacker calibration | 3.175 | 3.803 | 3.068 |
| Equal-weight average of v12 and combined without attacker calibration | 2.968 | 3.803 | 3.107 |

The frozen combined XI scored 56 with Rudoni captain (8). V12 scored 38 with Haaland captain (6). Both underestimated Calvert-Lewin’s 13, projecting 6.17 and 4.72 respectively. Tavernier was overestimated by combined in both weeks, with 9.2 predicted versus 1 in GW13 and 7.1 versus 2 in GW14.

For GW15 onward, track the existing forecast without attacker calibration and a fixed 50/50 blend of that forecast and v12 on the same candidates. The blend can be reconstructed from the two frozen inputs. GW13 and GW14 informed this choice and count only as exploratory evidence for the blend. The single-deadline study report now outputs both comparisons whenever checked points and both frozen forecasts are available. The registered challenger and ten-week promotion gate retain their original definitions.
