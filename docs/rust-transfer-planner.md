# I wanted to rewrite my Django app in Rust. I started with a SQL query.

*How I made RivalSpy’s six-week Fantasy Premier League search 2.5 times as fast, spent some of the savings looking for better transfers, and learned why the page still took almost as long to load.*

I built RivalSpy to help me win Fantasy Premier League (FPL). Lately, I’d been spending a ridiculous amount of time staring at the transfer planner, waiting for it to tell me whether to do absolutely nothing.

Saving a free transfer this week could let me sell an expensive midfielder and upgrade a forward next week without a four-point penalty. Maybe the midfielder has a great fixture this weekend. I wanted to know whether I’d regret selling him early. Sometimes the request timed out before I got an answer.

I started wondering how much faster the whole thing would be if I rewrote it in Rust or Go. I’ll admit I was halfway sold on Rust just for the fun of it. But rewriting an app is an awfully expensive way to find out you’ve been making the same database query in a loop.

So I went looking for where the time went.

## How much of this app is actually waiting?

RivalSpy runs on Django and SQLite. Background workers fetch FPL data, and the browser loads parts of the interface separately using HTMX. I could narrow my complaint down to one request.

```http
GET /dashboard/decisions/workspace/
HX-Request: true
```

Asking what percentage of the whole app was CPU-bound suddenly seemed less useful. A worker updating teams during an FPL outage has a very different day from one comparing six weeks of possible transfers.

In two production error reports, FPL returned HTTP 503 for team history and transfers. The client tried each request three times, sleeping for one second and then two between attempts.

I could rewrite that client in hand-optimised assembly and still spend three seconds asleep.

A third report was closer to the planner. A background job tried to build a six-week plan before it had a complete squad. It needs all 15 players to work out who can be sold, who can start and how much money is available. Running that calculation faster with 14 players would be a fairly creative way to lose my mini-league.

All three errors came from background jobs. None explained the workspace timeout, which I couldn’t reproduce locally.

## Two clocks and a copy of the database

I used a local database copy and a saved planning snapshot of 692 players to keep fixtures, prices and my squad constant between runs.

I used two clocks. Python’s `perf_counter()` measures elapsed time, including time spent waiting. `process_time()` measures CPU time consumed by the process. A stripped-down version of the measurement looks like this.

```python
from time import perf_counter, process_time

def measure(fn):
    wall_start = perf_counter()
    cpu_start = process_time()
    result = fn()
    wall = perf_counter() - wall_start
    cpu = process_time() - cpu_start
    return result, wall, cpu
```

If a single-threaded calculation takes a second and uses nearly a second of CPU, it’s probably CPU-bound. If it uses 20 milliseconds of CPU, I look for waits. It might be I/O-bound, spending most of that second waiting for data from disk or the network. It could also be blocked on a lock.

One wrinkle is that SQLite runs inside the application process, so database work can show up as CPU time too. I used Django’s query capture to inspect the SQL and Python’s `cProfile` to find repeated work. One of the clearest opportunities was on the dashboard.

## Thirty standings queries to one

The dashboard shows where I’m projected to finish in each mini-league, how far I am behind the leader and how many points I need to catch third place.

The original code avoided loading entire leagues into Python. For each visible league it read my standing, calculated aggregate counts and fetched up to three leading scores.

For ten full leagues, that’s 30 queries. There was also a count joined into the query that loaded my league memberships, before pagination.

The useful observation was buried in the projection formula. After nine completed gameweeks, a manager with 405 points is averaging 45 points a week. Carry that pace through a 38-week season and you get 1,710 points. Every other manager gets the same multiplier, so I can establish the order using current scores.

That means I only need four rows at most from each league. Give me the top three and my own row, with my position and the full league size attached. If I’m already on the podium, even better.

Here’s the shape of the query in SQL, simplified from the Django ORM implementation.

```sql
WITH ranked AS (
    SELECT league_id, team_id, points,
           ROW_NUMBER() OVER (
               PARTITION BY league_id
               ORDER BY points DESC, current_rank, id
           ) AS position,
           COUNT(*) OVER (PARTITION BY league_id) AS league_size
    FROM standings
    WHERE league_id IN (...)
)
SELECT *
FROM ranked
WHERE position <= 3 OR team_id = ?
ORDER BY league_id, position;
```

Filter too early and a manager in sixth suddenly appears to be fourth in a league of four. The window functions need to see the whole league first.

The real query substitutes the team’s current total for a zero standings score and treats rank zero as 999. Ties on both fields are settled by primary key.

I put those cases into the dashboard test. In a seven-team league, three managers have 405 points. My team should come sixth, 570 projected points behind the leader and 190 behind third. I also capture the SQL while rendering the page and count every statement touching the standings table, including joins.

One visible league, ten visible leagues, or the last two on page two of twelve, the test expects **one standings query**. SQLite still has to rank the rows. What I removed was the repeated trip through the ORM and the count across memberships I wasn’t displaying.

## The fastest form was the one I didn’t render yet

The transfer planner was building the recommendation and the controls to edit it in the same request. That meant rendering a template for every option in 15 squad dropdowns. The form even built its own forecast model.

Most of the time I just want to see whether the app thinks I should make a transfer.

The initial HTMX request now returns the recommendation and a placeholder. HTMX then fetches the editor separately with `?editor=1`. The editor renders flat lists without a template include per option and uses the decision engine’s cached forecasting method.

The cache key includes the requested weeks. I might be comparing transfers over three gameweeks while the editor needs six. Reusing the first three weeks blindly would leave half the editor’s lookups missing.

This matters for the benchmarks too. The first response can deliver the recommendation while the browser is still waiting for the controls.

## Where Rust started to make sense

**If I can make each decision cheaper to evaluate, I can afford to consider more decisions.**

Suppose I want to bring in a forward I can’t quite afford. An algorithm that only considers individually affordable transfers will never suggest him. It needs to find a cheaper player somewhere else in my squad and evaluate the pair together. The first half of a very good move can look terrible on its own.

Then there’s timing. Do I make both moves now and take a hit? Make one now and the other next week? Save the transfer and do both later? What happens if I use my Free Hit chip, which temporarily replaces my squad for one week?

At this point the planner has the player pool, prices, fixture schedule and forecasts in memory. It’s repeatedly building possible squads, rejecting illegal ones, selecting starting elevens and comparing scores. On the saved snapshot, the previous six-week calculation used about 1.15 seconds of CPU in 1.15 seconds of elapsed time.

I considered Go, either through a C interface or as a separate service. I wanted to keep one deployment and call the planner like any other Python module. Rust’s PyO3 bindings fit that design neatly. I didn’t benchmark Rust against Go.

## Putting Rust inside Django

I started with the smallest calculation I could check independently. Given 15 players, their positions and their projected points, pick a legal starting eleven, captain and vice-captain, then return the starting score and the bench total.

The Rust crate builds a shared library. These are the relevant lines from `native/Cargo.toml`.

```toml
[lib]
crate-type = ["cdylib"]

[dependencies]
pyo3 = { version = "0.30.1", features = ["abi3-py312", "extension-module"] }
```

Docker compiles it in a separate Rust build stage using `cargo build --locked --release`. The resulting library lands in the Django package as `rivals/services/_planner.so`. The image build imports it to catch loading failures. Locally, `make planner-native` builds and installs the extension.

From Python, the first integration looked roughly like this.

```python
squad = [
    (pid, players[pid]["element_type"], projections[pid][week])
    for pid in ids
]
xi, captain, vice, points, bench = _planner.select(squad, True)
```

But imagine Python generating thousands of squads, building a list of tuples for every week of every squad, calling Rust, unpacking the result and deciding what to try next. Python would still be in charge of a very busy loop.

So I moved the loop.

For deadline transfers, Python hands over the market, my squad, selling prices, bank balance and planning horizon in one call. Rust builds shortlists, combines moves, checks budgets and club limits, and scores the legal squads across the requested weeks. Python takes those results back through the existing decision logic for risk, timing and presentation.

For the six-week search, Rust keeps the intermediate plans and returns the surviving sequences of moves. Python reconstructs them through the same code that handles saved routes. That gives the UI one consistent account of the money in the bank, points spent on transfers and chips played each week.

The main search runs inside PyO3’s `py.detach`, which releases the interpreter while Rust works on data it owns. It can reattach for specific Python helpers, including a fallback that finds an affordable Free Hit squad when the shortlist misses. Releasing the interpreter doesn’t make the caller asynchronous. That request still waits for the result.

Profiling also showed the live component forecast doing repeated work. In one run it evaluated 3,460 player-week combinations. The history used to estimate a player’s scoring rate was the same every week. Rust now calculates those rates once per player and applies the week-specific adjustments and fixtures. Python still handles minutes estimates, injury returns and overrides from the reviewed forecast.

## Spending the speedup

The six-week planner uses beam search. At each deadline it expands the plans it has kept, estimates how well each could finish, then prunes the list before moving to the next deadline.

The estimate matters. A plan that looks mediocre today might have money in the bank, two free transfers coming and a chip available for a particularly good week. The planner also keeps alternatives with different opening moves and chip usage, so the shortlist doesn’t fill up with minor variations of the same idea.

The existing quick search had a beam width of five and the deeper one used 20. With Rust available and more than 19 players in the market, I added another pass with a width of 60. Those widths describe the core shortlist. The diversity rules can keep additional plans.

Why keep the narrower searches? Because a wider beam can still lose a good path. More parents produce more children competing for places at the next cut. A promising route from the smaller search can get crowded out by plans whose estimated finishes look better and whose actual finishes turn out worse.

I keep the results of all three searches and compare them on the same baseline. In a synthetic six-week regression case, the original deep search found 434 projected points. The combined search found 435.

I’m quite pleased with that one point. I’d also like to be very precise about what it means. It demonstrates a better solution under the same scoring model for one constructed case. On my saved 692-player snapshot, the automatic recommendation stayed exactly the same. Whether I’ll actually score more points over a season is a much harder question.

## The bits I was afraid of getting wrong

A faster planner that quietly changes the rules of FPL is going to be very persuasive about some dreadful transfers.

One example is the three-player club limit. If a footballer changes clubs, an existing squad can end up holding four players from one club. The planner still needs to score that squad so I can compare any transfer against doing nothing. Enforcing the transfer rule inside the lineup scorer would make the baseline disappear.

Even adding points deserves a test. Tiny floating-point differences can decide which of two nearly identical formations wins. The Rust scorer uses compensated summation to follow Python’s behaviour, and the two planner modes preserve their respective tie-breaking rules.

I kept the Python implementations as a fallback and a reference. The tests run both versions on shuffled squads, tied scores, unconfirmed selling prices and pinned decisions. They compare actual lineups, captains, bench totals and complete paths. I also checked all six weeks of projections for the 692 players in the saved snapshot. They matched.

## What got faster?

These are local medians on the same database copy, with five runs for the automatic search and seven for each workspace measurement. The workspace timings use Django’s test client. For cold requests I cleared the application cache before each run.

| Workload | Previous version | Expanded Rust integration | Change |
|---|---:|---:|---:|
| Automatic six-week planning | 1,150 ms | 460 ms | 60% less time |
| Uncached workspace request | 446 ms | 373 ms | 16% less time |
| Cached workspace request | 136 ms | 137 ms | Essentially unchanged |

The previous version already included the dashboard query changes, deferred editor and first Rust lineup scorer. The new version includes the extra width-60 search. These figures measure the incremental benefit of expanding the integration.

The 1,150 ms calculation and the 446 ms request are separate workloads. The six-week plan can be computed in the background and published for the workspace to use. You can’t subtract the time saved on that job from the time spent serving a page.

The cached result is my favourite number in the table. Once the app can reuse a recommendation, it barely matters how quickly Rust could have calculated it. Django still has to load the inputs, establish that the cached result applies and render the response.

The production timeout is still an open question. I want to see the slowest few percent of requests alongside worker activity, database lock waits and editor timings. Django’s test client can’t tell me how long a production request spent waiting to be served.

I started out asking whether I should rewrite RivalSpy. I’ve ended up with a Django app, a much better SQL query and a Rust module that lets me explore more ways of spending my imaginary football budget.

And sometimes, after considering all those extra possibilities, it still tells me to save the transfer. I’m considerably happier to hear that now.
