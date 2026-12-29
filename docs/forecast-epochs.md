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

## GW17 review · 29 December 2026

**Keep v12 live for now.** The simpler minutes and defensive contribution forecast won its first fresh comparison against v12 on the shortlist and scored six more XI points. V12 still had lower error across the full pool. The biggest miss was outside the shortlist. João Pedro was the week's top scorer with 17 points.

The deployed study captured GW17 at 10:57 UTC on 26 December, before the 11:00 deadline. All 691 [FPL live scores](https://fantasy.premierleague.com/api/event/17/live/) agreed with the checked results. The [player CSV](forecast-gw17-2026-27.csv) contains all 686 players forecast before the deadline. The 54 rows marked `shortlist=1` are the union of v12's and combined's top 40. The extra baselines come from the 10:59 UTC experiment capture. All scores shared between the captures agreed. GW16 is now final and all 52 points labels in the earlier CSV agree with checked results.

Lower RMSE means smaller player errors. Each XI uses the full forecast pool and includes the captain twice. The last column shows the estimate for João Pedro away to Coventry.

| Forecast | Shortlist RMSE | Full RMSE | XI points | João Pedro xP |
|---|---:|---:|---:|---:|
| Decision v12 | 2.835 | 1.969 | 59 | 0.70 |
| Combined | 3.188 | 2.055 | 66 | 1.09 |
| Club minutes with defensive contribution | 2.782 | 2.007 | 65 | 1.14 |
| Team xG | 2.773 | 1.987 | 60 | 0.73 |
| Fixture difficulty | 2.793 | 1.974 | 54 | 0.73 |
| Combined without attacker calibration | 3.071 | 2.041 | 66 | 0.90 |
| 50/50 blend | 2.872 | 1.987 | 63 | 0.80 |
| Market | 3.126 | 2.030 | 62 | 1.26 |
| Decision v11 | 2.763 | 1.963 | 59 | 0.53 |
| Heuristic | 2.912 | 2.100 | 60 | 1.52 |
| Season points per game | 2.838 | 2.238 | 77 | 6.90 |
| Form | 3.127 | 2.243 | 48 | 0.20 |
| FPL ep_next | 3.097 | 2.156 | 50 | 0.20 |

* The simpler forecast also improved shortlist MAE from 2.440 to 2.335 and Poisson deviance from 2.096 to 2.019. On the 49 players in its own top-40 union with v12, RMSE was 2.967 against 3.016. Across the full pool MAE rose from 1.015 to 1.071.
* Combined projected 10.00 for Szoboszlai, who scored 10. Captaining him added 10 points to its XI. V12 gained 12 from captaining Haaland. The published Best XI scored 59, the fixture-difficulty XI 54 and the four-match experiment 61.
* Season points per game picked João Pedro alongside Haaland. It also selected three zero scorers. On the 61 players in its top-40 union with v12, it lost on RMSE by 3.753 to 3.594.

V12 beat combined on shortlist RMSE at each of the five deployed GW13–17 deadlines. Across 275 shortlist observations, pooled RMSE was 3.533 for v12, 3.827 for combined, 3.508 for team xG and 3.511 for fixture difficulty. Over all 3,400 observations the same models scored 2.048, 2.102, 2.049 and 2.048. These comparisons span different study fingerprints and are descriptive only.

### Why João Pedro was so low

At the deadline FPL marked him available at 100%. He had started six times in six appearances before a [thigh injury and a 28-minute return against Aston Villa](https://www.chelseafc.com/en/news/article/all-you-need-to-know-coventry-city-vs-chelsea). The [minutes calculation](../rivals/services/component_forecast.py) saw 0, 0, 0, 0, 0 and 28 in the previous six league fixtures. It gave him 8.5 expected minutes, a 30% chance of playing and zero chance of reaching 60. He started, played 65 minutes and scored three goals from 1.48 xG. [FPL match history](https://fantasy.premierleague.com/api/element-summary/165/)

The club minutes stage gave him 17.1 expected minutes and a 16.5% chance of starting. Two v12 replays isolate the minutes effect, keeping the pre-deadline attacking rates fixed. Excluding GW8–15 from the recent minutes calculation alone raised his estimate to 56.3 minutes and 3.34 xP. Assuming a 65-minute start raised it to 4.18 xP. These are sensitivity checks using hindsight. Neither predicted the hat-trick.

Coventry and Ipswich were both difficulty 2 out of 5 for Chelsea. In both captures all 20 clubs had zeroes in all four venue-specific attack and defence strength fields. V12 falls back to neutral strength and does not use the separate fixture difficulty rating. Changing the opponent therefore had no effect on João Pedro's attacking rate. The fixture-difficulty study did use the rating, but at 8.5 expected minutes it moved his Coventry estimate from 0.70 in the venue model to just 0.73.

### Why the sale persisted

The 29 December 11:29 UTC study snapshot was still open for GW18. [Chelsea reported a fresh knee concern](https://www.chelseafc.com/en/news/article/xabi-alonso-on-joao-pedro-fitness-after-hat-trick-heroics-at-coventry) after Coventry. [FPL](https://fantasy.premierleague.com/api/bootstrap-static/) listed a 75% chance of playing. V12 applies that next-round factor to every week and regresses recent minutes towards the season average, which also includes the absence.

| GW18–23 input or projection | João Pedro | Calvert-Lewin |
|---|---:|---:|
| GW18 projected goals per 90 | 0.655 | 0.650 |
| GW18 expected minutes | 19.6 | 89.0 |
| GW18 xP | 1.60 | 5.62 |
| Six-week expected minutes | 132 | 530 |
| Six-week v12 xP | 10.11 | 32.70 |
| Six-week fixture-difficulty xP | 10.75 | 31.14 |
| Six-week team xG model xP | 10.83 | 32.58 |

The model already rates the two forwards similarly per minute for goals. Removing the knee discount alone raises João Pedro to 2.14 xP at Ipswich. Excluding GW8–15 from the minutes calculation alone with the flag retained raises him to 3.19. A guaranteed 65-minute start gives 5.03. The six-week player totals exclude benching, chip use and the value of the transfer.

### Returning players outside the shortlist

The GW13–17 captures allow three completed weeks with two prior deadlines. Across the full pool, select players marked injured two deadlines earlier who played zero minutes that week, then came off the bench for 1–59 minutes the following week and were fully available at the target deadline. Six players qualified in GW15–17 and three more in the GW18 snapshot. No minimum points or starts are required.

For the replay, keep the substitute appearance, skip the contiguous run of zero-minute games immediately before it, then use the same six-match window and 0.75 recency weight. This tests playing time only. The xP column always shows the issued v12 forecast.

| GW | Player | Previous minutes | V12 minutes | Replay minutes | Actual minutes | V12 xP | Points |
|---|---|---:|---:|---:|---:|---:|---:|
| 15 | Joelinton | 27 | 13.6 | 53.9 | 60 | 0.76 | 6 |
| 15 | Fernandez-Pardo | 10 | 4.6 | 18.5 | 75 | 0.73 | 13 |
| 16 | Andersen | 23 | 7.0 | 29.5 | 22 | 0.37 | 0 |
| 16 | Rashford | 45 | 13.7 | 49.8 | 90 | 0.71 | 4 |
| 16 | Tel | 18 | 8.5 | 41.5 | 70 | 0.66 | 1 |
| 17 | João Pedro | 28 | 8.5 | 56.3 | 65 | 0.70 | 17 |
| 18 | Okafor | 28 | 25.9 | 47.3 | Pending | 1.49 | Pending |
| 18 | McAtee | 24 | 13.8 | 63.3 | Pending | 1.03 | Pending |
| 18 | Ballard | 8 | 2.4 | 65.1 | Pending | 0.52 | Pending |

The six completed cases totalled **382 minutes and 41 points** against 55.8 minutes and 3.95 xP. The replay reduced mean absolute minutes error from 54.4 to 24.6. Even excluding João Pedro it went from 53.9 to 27.8. This is a small sample selected after the miss. The injury flag confirms only one week of the gap, so the replay can mistakenly discard earlier tactical omissions.

Use the three GW18 estimates above from the 11:29 UTC snapshot as the first forward check. Score the same players even if any miss the match. Track new injury warnings separately. Compare both minutes estimates with and without the existing fixture-difficulty model when strengths are missing. Record the impact on lineup choices and the gain from selling now versus waiting one deadline.

```sh
python manage.py report_forecasts --experiment-version forecast-study-v2 --season 2026/27 --gameweek 17 --player 165
```

### GW17 replay with the planner changes

The archived inputs reproduced all 686 issued v12 forecasts to six decimal places. The subsequent runs use the same inputs, final labels and original 54-player shortlist. The planner can use prior deadline injury flags for any player with a recent return, including players who have since picked up a new flag. The smaller six-player comparison above tests a narrower group.

| Replay | Shortlist RMSE | Full RMSE | XI points | João Pedro xP |
|---|---:|---:|---:|---:|
| Issued v12 | 2.835 | 1.969 | 59 | 0.70 |
| Fill missing strengths from completed results | 2.821 | 1.972 | 65 | 0.73 |
| Also skip injury absences for recent minutes | 2.821 | 1.939 | 65 | 3.49 |

Coventry's home defence strength was 0.75 against a neutral 1.00. The attacking opportunity mattered most once the model expected João Pedro to spend time on the pitch. Even at 3.49 he remained outside the replayed Best XI. The GW18 estimate at Ipswich rose from 1.60 to 1.67 with the strength correction and to 3.35 with both changes, retaining the 75% availability flag. GW17 guided these changes and cannot validate them prospectively.
