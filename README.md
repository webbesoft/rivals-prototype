# RivalSpy

![Python 3.12+, Django 6.1, SQLite and installable PWA](docs/images/badges.svg)

I built this to answer a single question: can I use data to maximise my score in Fantasy Premier League and possibly win the game? And, while I'm at it, also keep track of my mini leagues.

Through this app, I can: see who’s around me in my mini leagues, find the picks that changed the gap, and plan my next move before the deadline.

## Features

- **Mini-league tracking.** Connect your FPL team and follow the managers around you. Standings, squads and transfers refresh in the background.
- **Head-to-head comparisons.** Compare your captain, transfer hits and players only one of you owns to see where you gained or lost points.
- **Transfer planner.** Compare keeping your squad with making one or two transfers, see the projected gain after hits, and save your choice to revisit after the gameweek.
- **Weekly forecasts.** Explore the projected Best XI and captain, then check how earlier picks scored against the actual best XI.
- **Season achievements.** Each team has a trophy cabinet for milestones such as 100-point gameweeks, rank climbs and mini-league titles.
- **Optional AI tools.** Bring your own Gemini key for deadline briefings, or connect an assistant through MCP for read-only access to your published FPL data.

![RivalSpy’s landing page shows Alex closing a 22-point gap to eight, with seven points gained from captaincy alone.](docs/images/landing-page.webp)

## Stack

Django and SQLite, with [Django Cotton](https://django-cotton.com/) templates and Tailwind CSS compiled using the standalone binary.

Docker builds the Rust extension for lineup scoring, live component forecasts, transfer comparisons, six-week search and chip planning. Large markets get an additional search that keeps 60 promising paths per week alongside the usual 20, plus alternatives. For local development on macOS or Linux, run `make planner-native` with Rust 1.95 installed and restart the web and worker processes. Rebuild after changing the Rust source. Without the extension, both planners use Python. Run `uv run pytest tests/unit/test_native_planner.py` after building to compare both implementations.

## Test coverage

Run `make coverage` with uv and Node.js 26. Use `make coverage-python` or
`make coverage-js` for one suite. Python measures statements and branches in the
six Django application packages, excluding tests and migrations. Its terminal
total combines statements and branches. Node reports lines, branches, and
functions for every file in `assets/js` and the service worker. The coverage
targets require a Python total of 93%, plus 100% line and function coverage and
99% branch coverage in JavaScript. After a Python coverage run,
`uv run coverage html` writes the per-line report to `htmlcov/index.html`.

## Deployment

See [deployment safeguards](docs/deployment.md) for production environment requirements and the release gate. The default Docker web command validates configuration and completes migrations before accepting traffic. Start from `.env.production.example` when preparing deployment settings.

Google and email-link sign-in are available behind `PASSWORDLESS_AUTH_ENABLED`, with required FPL onboarding before dashboard access. See [authentication rollout](docs/authentication.md) for configuration, account migration and API changes.

## Progressive web app

RivalSpy supports browser installation and a connection message when opened
offline. See [PWA behavior and verification](docs/pwa.md) for installation,
caching policy and deployment checks.

## AI assistant connections

The **MCP** tab in AI settings connects an assistant to read your published Rivals data. See [MCP setup and operations](docs/mcp.md) for ASGI hosting, account linking, configuration and verification.

## Automatic FPL refreshes

After installing dependencies, apply migrations and run both processes:

```sh
uv run python manage.py migrate --noinput
uv run python manage.py runserver
# In a second terminal:
uv run python manage.py fpl_worker
```

The worker refreshes players, subscribed leagues, your team, and tracked rivals without manual sync clicks. Check it with `uv run python manage.py check_fpl_worker`.

The worker automatically reconciles league memberships for each active account
on its next successful profile refresh. It adds current FPL leagues and deactivates
missing account imports, including older unclassified memberships. Historical
standings and memberships explicitly marked as manually added are retained.
Failed or incomplete FPL responses never retire memberships. No per-user cleanup
command is required after deployment or season changes.

For troubleshooting, an optional command previews the same legacy cleanup:

```sh
uv run python manage.py reconcile_fpl_leagues --user-id 1 --retire-legacy
# After reviewing the dry run:
uv run python manage.py reconcile_fpl_leagues --user-id 1 --retire-legacy --apply
```

SQLite uses WAL mode on the shared local volume so atomic league imports do not
block session and standings reads. Publication remains atomic; concurrent writers
still serialize. Initialization queues network work after its database transaction.

The transfer planner includes the squad forecast in the initial page. Transfer
comparisons load next, and editing controls load when opened. Rival choices
are limited to 50 matches with search. Planner responses support gzip compression
and expose a `Server-Timing` header in browser Network tools. Responses taking over
10 seconds on the server are logged as `Slow planner response`.

See [refresh operations](docs/background-refresh.md) and the [delivery epochs](docs/epochs.md).

## Achievements

Each team's **Achievements** tab keeps a seasonal trophy cabinet for 100/125/150-point
gameweeks, consecutive overall-rank improvements, captain hauls before multiplication,
above-average streaks, private classic league leadership and season championships.
Scores qualify before transfer-hit deductions; chips count, and inherited
vice-captaincy qualifies. Official tied-first league positions count when at least
two entrants are confirmed. League trophies are visible only to viewers with access
to that league.

Apply migrations through `0026_achievements` and restart the existing `fpl_worker`.
The worker quietly backfills the current season, fetching at most two historical
lineups per team per dispatcher pass. It waits for finished, data-checked events
and results refreshed afterward. Verified corrections reconcile existing awards;
missing data never extends a streak. Settled captain results are rechecked daily.
The dashboard groups newly earned badges and supports per-user dismissal.
Refresh pages to see completed background work. The `achievements:<team_id>`
`SyncState` records expose evaluation status, missing lineups and streak progress
alongside existing refresh diagnostics. Older seasons are retained, without
inferring unsupported awards from past-season totals.

## Forecasts and accuracy

The planner and public Best XI share a player-points model. The worker saves
pre-deadline forecasts and scores their frozen XI/captain against final results
and a hindsight benchmark. Apply migrations through `0024` before starting it.
See [the current formula](docs/gameweek-predictions.md) and
[model evaluation and experimental challengers](docs/decision-engine.md) for
assumptions, historical backtesting and reporting commands.

The [component validation results](docs/component-validation-results.md) compare
the challenger on a fresh historical season and isolate the effects of fixtures,
underlying stats, minutes and missing histories. Run `validate_components` to
repeat the study; the challenger remains in shadow mode.

The [calibration and history follow-up](docs/component-calibration-results.md)
adds a versioned shadow revision and candidate-prioritised history refreshes.
`check_forecast_history` reports input coverage without writing; optional bounded
warmup and capture flags are documented there. Restart the FPL worker after deploying
the revision so future captures use experiment v4.

To use the revised calculations in the UI, set
`FPL_PLAYER_MODEL=decision-v12-calibrated` and deploy both roles with `kamal deploy`.
See [activation instructions](docs/deployment.md#using-the-revised-calculations-in-the-ui).

## Rivals Team

The public **Rivals Team** page at `/rivals-team/` follows one £100m FPL entry through the season. The worker chooses a legal 15 over a six-gameweek window, compares transfers and all four chips, and publishes one immutable decision per deadline. Settlement uses checked FPL results, bench order, captain fallback and transfer hits. The headline rank compares Rivals with managers who started in the same gameweek. Overall rank includes the zero points before entry. Tied standings can produce a range.

The [GW15 opening record](rivals/data/opening_team_2026_27.json) contains the purchases, starters, bench, captain, price and forecast at selection time. A fresh installation can adopt it before the GW15 deadline. Afterward a new installation starts at its first open deadline. An existing entry that misses a deadline carries forward its permanent lineup.

Run migrations and the normal FPL worker to publish and score the team. To run a job immediately with the current snapshots:

```sh
python manage.py rivals_team publish
python manage.py rivals_team compare
python manage.py rivals_team settle
python manage.py rivals_team report
```

The weekly Best XI has its own record. The landing page scores the published selection and labels older heuristic results. The Rivals Team page compares matches and points for the published XI, the fixture-adjusted XI and the official Scout when available. Before each deadline, the worker checks for the Premier League’s Scout Selection article until it can identify all eleven players and the captain. It saves the first verified selection and its source for that gameweek.

The internal `rivals_team report` command also includes the challenger that searches for four matches across 256 joint gameweek simulations. The challenger uses legal one-player swaps from multiple starting lineups. The prospective review starts after ten settled weeks with all three model selections.
