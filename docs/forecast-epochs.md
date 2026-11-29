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
