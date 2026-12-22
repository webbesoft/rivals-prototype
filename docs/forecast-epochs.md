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

## GW15 and GW16 review · 22 December 2026

**Keep Decision v12 live.** It beat combined and the previously proposed 50/50 blend on player RMSE in both weeks. The strongest lead for a new trial is to keep the club minutes and defensive contribution estimates while dropping the set-piece and assist adjustments and the simulated bonus.

The deployed study froze its forecasts at 13:28 UTC on 12 December and 10:57 UTC on 19 December, before the respective deadlines. [GW15 scores](https://fantasy.premierleague.com/api/event/15/live/) agreed with the saved final scores. All ten GW16 matches had finished, but [FPL event status](https://fantasy.premierleague.com/api/bootstrap-static/) still showed both finalisation flags as false at 09:28 UTC on 22 December. **[GW16 scores](https://fantasy.premierleague.com/api/event/16/live/) and all totals including them are provisional.** No live labels were written to the study.

### Player error and selection returns

The [player-level CSV](forecast-gw15-16-2026-27.csv) contains everyone in either v12's or combined's top 40 each week. RMSE measures error in FPL points and penalises large misses more heavily. Lower is better. The pooled column uses all 109 player scores. XI points use each model's own legal picks from the full pool, including a second copy of the captain's score.

| Forecast | GW15 RMSE (57) | GW16 RMSE (52) | Pooled RMSE | GW15 XI | GW16 XI |
|---|---:|---:|---:|---:|---:|
| Decision v12 | 4.048 | 4.077 | 4.062 | 51 | 96 |
| Combined | 4.355 | 4.336 | 4.346 | 43 | 60 |
| Combined without attacker calibration | 4.352 | 4.315 | 4.334 | 43 | 68 |
| 50/50 blend | 4.145 | 4.136 | 4.141 | 46 | 66 |
| Team xG | 4.018 | 4.026 | 4.021 | 56 | 82 |
| Club minutes with defensive contribution, exploratory | 4.019 | 4.009 | 4.014 | 52 | 97 |
| Market | 4.304 | 4.271 | 4.289 | 37 | 76 |
| Decision v11 | 4.083 | 4.102 | 4.092 | 51 | 95 |
| Heuristic | 4.213 | 3.961 | 4.095 | 49 | 71 |
| Season points per game | 3.942 | 4.022 | 3.980 | 25 | 62 |
| Form | 4.529 | 4.084 | 4.322 | 48 | 72 |
| FPL ep_next | 4.529 | 4.126 | 4.341 | 48 | 76 |

The public Best XI locked earlier and scored **50 and 96**. The last GW15 forecast picked Branthwaite in place of Silva, gaining one point. The published fixture-difficulty selections scored 48 and 75. The four-match experiment scored 42 and 70. The saved Scout XI scored 43 in GW15. No GW16 Scout selection was saved.

Season points per game led on the fixed shortlist. On the union of its own and v12's top 40 (121 observations), it lost 4.283 to 4.078. Across all 1,362 forecasts it lost 2.321 to 2.141. A model can fit another model's shortlist well while picking poor starters itself.

### What changed the predictions

* Six players gained at least two projected points each week at the set-piece and assist stage. Rice, Tavernier, Rudoni, Szoboszlai, Hall and Gibbs-White scored 40 points between them over both weeks. The minutes stage predicted 52.3, the set-piece stage 87.3 and combined 95.4. Hall was an exception with 16 actual points. The aggregate increase came before simulated bonus amplified it.
* Szoboszlai rose from 4.22 and 4.38 after minutes to 8.90 and 9.23 after set pieces and assists. Combined projected 1.18 and 1.24 assists alone, then captained him at 10.01 and 10.35 points. He scored 3 and 2. V12 captained Haaland for 6 and 13. Removing attacker calibration alone still left Szoboszlai at 9.74 and 10.08.
* Both models missed Jackson's 20 in GW15 and Barnes's 18 in GW16. V12 projected 4.07 and 4.90, combined 4.02 and 5.47. Both already expected them to start. Minutes alone cannot explain these misses.
* The minutes stage alone has a separate defect. In GW15 it scaled Botman's defensive contribution with expected minutes from a 0.13-minute baseline and projected 15.27 total points. He scored 1. The later defensive contribution stage replaces that estimate. Avoid using the intermediate minutes scores directly for picks.

### Test from GW17

The single-deadline report now scores `club-minutes-with-defensive-contribution` (CSV column `simple`) once checked results cover the registered candidates. It uses the frozen weekly values below. The difference carries over the defensive contribution adjustment while retaining the simpler bonus. This is a comparison of saved scores, including any rounding or clipping already applied.

```text
max(0, club-minutes + (defensive-contribution − set-pieces))
```

Against v12, this reduced pooled shortlist RMSE from 4.062 to 4.014, mean absolute error from 3.123 to 3.069 and Poisson deviance from 2.874 to 2.829. On their own top-40 union it reduced RMSE from 4.218 to 4.143. Across all players RMSE improved from 2.141 to 2.111, though mean absolute error worsened from 1.116 to 1.130.

The four deployed GW13–16 captures give exploratory shortlist RMSE of 3.651 versus 3.684 for v12. GW14 and GW15 are the last two checked weeks. Their v12 errors were 3.650 and 4.048 against combined's 3.736 and 4.355. The earlier GW14 entry used a different, earlier local capture. GW13 and GW14 have different study fingerprints from GW15–16. These four weeks helped choose the new comparison and cannot establish a prospective gain.

Use GW17 onward for fresh evidence. Check the common shortlist, each model's own picks and the full pool before considering a change. The registered combined comparison and its ten-week review policy remain unchanged.

```sh
python manage.py report_forecasts --experiment-version forecast-study-v2 --season 2026/27 --gameweek 17
```
