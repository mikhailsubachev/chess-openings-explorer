# Lichess Mistake Analyzer — revised implementation plan

## Context

`lichess-mistake-analyzer-plan.md` (in this same folder) is the original draft — a solid
skeleton. The pipeline shape (fetch → engine → classify → aggregate → report), the
two-pass engine strategy, SQLite-with-resume, and Stockfish 18 are all correct and kept
here.

But it does not yet deliver four of the seven things asked for, and two of its factual
claims are wrong. This plan corrects those and fills the gaps. Every number below was
verified against the live account and this machine during planning.

### What was verified

| Fact | Finding |
|---|---|
| Account | 8,222 games total: blitz 6,247 · bullet 1,821 · rapid 103 · chess960 8. 4,089W/3,930L/203D. Created 2023-03-11. |
| Machine | Apple M2 Pro, 12 cores, 16 GB RAM, 365 GB free. |
| Stockfish | **Not installed.** Homebrew stable is **18** — the old plan's version reference is current. |
| Python | System is 3.9.6; pyenv has **3.12.0** installed but not active. `python-chess` not installed. |
| Export API | Enforces **one concurrent request**. Parallel calls got the IP throttled to repeated `HTTP 429 "Please only run 1 request(s) at a time"` for the rest of the session. The old plan's "up to 50 req/s with a token" is wrong for this endpoint. |
| Opening naming | `lichess-org/chess-openings` TSVs fetch fine: **3,815 named openings**, format `eco\tname\tpgn`. |
| Caro-Kann | Spans **ECO B10–B19** across **110 variation rows**. Grouping by `eco`, as the old plan does, shatters it into 10+ buckets. |
| Opening explorer | `explorer.lichess.org` returned **HTTP 401** on every attempt. Not freely callable from here. |

### Gaps in the original plan

1. **No `games` table.** Everything is denormalized into `moves`, with no `speed`,
   no `variant`, no "which side was I", and a `result` that means the PGN result
   (`1-0`), not win/loss/draw *for me*. The requested filtering can't be expressed.
2. **Groups by raw `eco`.** "Caro-Kann as White vs as Black" is not answerable when
   Caro-Kann is 10 ECO codes and 110 variation names. Needs an opening-family layer.
3. **Never says "analyze only my moves."** As written, the statistics would be half
   opponent blunders.
4. **"Destroyed in my favourite openings" is absent entirely.**
5. **Repeat-run regression tracking is absent.** The old plan has resume logic, which
   is not the same thing as "do newer games still show the mistakes I found last time".
6. **No detailed single-game tool** — only a batch scanner.
7. **Position count is under by 2×** (280k assumes 40 positions/game; it's ~80 plies).
8. **cp thresholds with a `|cp| > 1000` cutoff** is a crude version of what win%
   conversion does properly.

### Decisions taken from your instructions

Last 365 days only · games *and* analysis on local disk · all Python inside a venv ·
English throughout · opening database included · custom local GUI for opening exploration.

Unstated, so assumed (all adjustable in `config.toml`): two-pass engine depth, and
bullet games kept but tagged so any report can filter them out.

---

## Layout

```
/Users/mikhail/LIchess/
├── .venv/                      # pyenv 3.12.0 — every python command runs from here
├── requirements.txt
├── config.toml                 # username, window, engine, thresholds, workers
├── .env                        # LICHESS_TOKEN (optional, gitignored)
├── data/
│   ├── chess.db                # SQLite — source of truth
│   ├── raw/games_YYYY-MM.ndjson    # append-only API payloads, resumable
│   ├── pgn/ab/abcd1234.pgn         # one PGN per game, sharded by id prefix
│   ├── openings/{a..e}.tsv         # vendored chess-openings
│   └── exports/                    # filtered PGN subfolder trees, on demand
├── reports/YYYY-MM-DD/
├── web/                        # explorer GUI: index.html, app.js, style.css,
│                               #   vendor/chessground.min.js + .css, vendor/pieces/
└── src/{fetch,openings,analyze,classify,aggregate,disasters,regression,report,export,deepdive,serve}.py
```

Games live on disk twice on purpose: `data/pgn/` is human-openable in any GUI and
survives the DB; `chess.db` is what the queries hit. Subfolder trees are generated on
demand by `export.py` rather than being the primary store — one game belongs to many
slices (blitz *and* 3+2 *and* Black *and* loss), and a folder tree can only express one.

---

## Setup (once)

```bash
brew install stockfish && ~/.pyenv/versions/3.12.0/bin/python -m venv /Users/mikhail/LIchess/.venv && /Users/mikhail/LIchess/.venv/bin/pip install -r /Users/mikhail/LIchess/requirements.txt
```

`requirements.txt`: `chess`, `requests`, `tqdm`, `python-dotenv`, `tabulate`, `flask`.

Nothing runs against system Python 3.9 or `pip install --user`. Every command in this
plan is `.venv/bin/python src/....py`.

---

## Phase 1 — Fetch (`fetch.py`)

`GET https://lichess.org/api/games/user/Mikhail911` with
`since` = now − 365 days (ms epoch), `opening=true`, `evals=true`, `clocks=true`,
`pgnInJson=true`, `Accept: application/x-ndjson`.

Given the verified throttling, the fetcher must:

- issue requests **strictly serially** — never concurrent;
- send a descriptive `User-Agent`;
- chunk by **calendar month** via `since`/`until`, writing each chunk to
  `data/raw/games_YYYY-MM.ndjson` and only advancing after a chunk completes, so an
  interrupted run resumes at the month boundary;
- honour `Retry-After`, exponential backoff on 429, and hard-fail loudly rather than
  spinning;
- read an optional `LICHESS_TOKEN` (scope `games:read`) from `.env` for a higher rate
  ceiling. Optional, not required — public games export without it.

Volume estimate: ~2,400 games in the window (8,222 games over 3.4 years). The script
prints the true count on first run.

Per game, write `data/pgn/<shard>/<id>.pgn` and one `games` row:

```sql
CREATE TABLE games (
  game_id TEXT PRIMARY KEY,
  played_at INTEGER, last_move_at INTEGER,      -- ms epoch
  speed TEXT,                                   -- bullet | blitz | rapid | classical
  variant TEXT, rated INTEGER,
  clock_initial INTEGER, clock_increment INTEGER,
  time_control TEXT,                            -- derived: '1+0', '1+1', '3+2'
  my_color TEXT,                                -- white | black
  my_rating INTEGER, opp_rating INTEGER, opp_name TEXT,
  result TEXT,                                  -- win | loss | draw, MY perspective
  status TEXT, total_plies INTEGER,
  eco TEXT, opening_name TEXT, opening_family TEXT, opening_ply INTEGER,
  pgn_path TEXT, has_lichess_eval INTEGER
);
```

Indexed on `speed`, `time_control`, `my_color`, `result`, `(opening_family, my_color)`,
`played_at`. That single table answers every filter asked for; `time_control` is derived
from the clock (`180+2` → `'3+2'`) and kept distinct from `speed`, which the old plan
conflated.

The 8 chess960 games are stored but excluded from engine analysis (`variant='standard'`
filter) — Stockfish would need `UCI_Chess960` and they're statistically irrelevant here.

Where the API already returns a Lichess `analysis` block, store it and skip engine work
for that game — the old plan's point that this is rare stands, but it's free when present.

**Incremental re-runs:** `fetch.py` with no arguments uses
`since = MAX(last_move_at) + 1`, so repeat runs download only what's new. This is the
foundation for Phase 7.

---

## Phase 2 — Opening database (`openings.py`)

This is the piece that makes "per opening per side" work, and it replaces raw ECO grouping.

**What to use.** Vendor `lichess-org/chess-openings` (`a.tsv`–`e.tsv`, 3,815 rows,
~350 KB, verified reachable). Replay each row's PGN, take the resulting EPD, and build
an `EPD → (eco, name)` table once. Then for each game, walk plies and keep the *last*
ply whose EPD is in the table — that ply is `opening_ply`, and its row gives `eco` and
`opening_name`. Fully offline and deterministic, and it's the same data Lichess names
openings with, so results match what you see on the site.

**The family layer.** `opening_family = opening_name.split(':')[0].strip()`, e.g.
`"Caro-Kann Defense: Advance Variation, Short Variation"` → `"Caro-Kann Defense"`.
This collapses B10–B19 and 110 variation rows into the one bucket you actually think in.
Aggregate at family level by default; `opening_name` stays on the row for drill-down.

**On `lila-openingexplorer`** — the repo you linked is the Rust *server* behind
lichess.org's explorer. It's not an opening database you can drop in: it indexes the
full Lichess game dump (hundreds of GB) and self-hosting it is far out of proportion to
this project. Its public API is also gated — every call to `explorer.lichess.org`
returned HTTP 401 during planning. So:

- **Naming and identification** come from the local TSV above. Required, offline, no
  network at analysis time.
- **A personal explorer** is built from your own games instead, and it is what the GUI in
  Phase 9 browses. It needs no new table: `moves.epd_before` already identifies every
  position you have ever reached, so "games that reached position X" is
  `SELECT ... FROM moves JOIN games USING (game_id) WHERE epd_before = ?` behind
  `CREATE INDEX idx_moves_epd ON moves(epd_before)`. At ~192k rows that returns in
  under a millisecond.

  Deliberately **not** a materialized `my_book` aggregate: pre-aggregating would mean
  baking in one filter combination, and the whole point is that speed / time control /
  colour / result / date filters apply *live* while you click through the tree. Grouping
  on the fly costs nothing at this scale and keeps every filter available.
- **Public theory** stays an optional enrichment: if the explorer API becomes reachable
  (or a token unlocks it), `explorer_cache(epd, payload_json, fetched_at)` caches
  lookups so the pipeline degrades gracefully when it's unavailable. Nothing depends
  on it.

---

## Phase 3 — Engine analysis (`analyze.py`)

Stockfish 18 via `chess.engine.SimpleEngine`, **10 worker processes**, `Threads=1`,
`Hash=192` each (~2 GB total, comfortable in 16 GB).

**One sweep gives before and after.** Analysing every ply position once yields both
sides of each move, because `eval_after(ply i)` *is* `eval_before(ply i+1)`. Normalize
every eval to White's point of view, then for the mover at ply *i*:

```
before = cp_before  if mover is white else -cp_before
after  = cp_after   if mover is white else -cp_after
cp_loss = max(0, before - after)
```

~2,400 games × ~80 plies ≈ **192,000 positions** (the old plan's 280k for 7,000 games
counted moves, not plies).

- **Pass 1** — `movetime=120ms` over every position. ≈ 40 min on 10 workers.
- **Pass 2** — only plies where pass 1 shows `wp_loss ≥ 8` (just under the inaccuracy
  threshold, so borderline cases aren't lost). Re-analyse at `depth=20` twice: once for
  the best move, once with `root_moves=[played_move]` to get the played move's true
  eval rather than inferring it. Sets `verified=1`. ≈ 25 min on ~5% of plies.

Total ≈ **1–1.5 hours**. Commit to SQLite every N games; `processed(game_id, run_id,
engine_version, pass2_depth)` means an interrupted run resumes and a re-run with
different settings can be told apart from an old one.

```sql
CREATE TABLE moves (
  game_id TEXT, ply INTEGER,
  mover TEXT, is_mine INTEGER, move_number INTEGER,
  san TEXT, uci TEXT, epd_before TEXT,          -- EPD = FEN minus clocks, for grouping
  opening_family TEXT, in_book INTEGER,         -- ply <= games.opening_ply
  cp_before INTEGER, mate_before INTEGER,       -- White POV
  cp_after INTEGER,  mate_after INTEGER,
  best_san TEXT, best_uci TEXT,
  cp_loss INTEGER, wp_before REAL, wp_after REAL, wp_loss REAL,
  classification TEXT, mistake_type TEXT,
  depth INTEGER, verified INTEGER,
  PRIMARY KEY (game_id, ply)
);
```

Indexed on `epd_before` (drives the Phase 9 explorer), `(game_id, ply)`, and
`classification`.

`is_mine` is the flag the old plan lacks. **Every statistic in Phases 4–6 filters on
`is_mine = 1`.**

---

## Phase 4 — Classification (`classify.py`)

**Win% instead of raw centipawns.** Convert with the Lichess formula
`wp = 50 + 50 * (2 / (1 + exp(-0.00368208 * cp)) - 1)`, mates to ±10000 cp.

This replaces the old plan's cp thresholds *and* its `|cp| > 1000` cutoff. The cutoff
was working around a real problem — 200 cp matters enormously at +50 and not at all at
+900 — and win% solves it directly instead of discarding the position. Thresholds are
then Lichess's own: **inaccuracy ≥ 10**, **mistake ≥ 20**, **blunder ≥ 30** win% lost.
`cp_loss` is kept alongside for ACPL.

**Mistake type**, heuristically, via python-chess (kept from the old plan, sharpened):

| Type | Test |
|---|---|
| `missed_mate` | best move mates, played move doesn't |
| `allowed_mate` | opponent has mate after the played move, didn't before |
| `hung_piece` | opponent gains ≥3 by SEE after the played move, couldn't before |
| `missed_material` | best move's SEE gain ≥ 2, played move ignores it |
| `missed_tactic` | best line opens with check/fork/pin winning material |
| `positional` | everything else |

---

## Phase 5 — Aggregation (`aggregate.py`)

All over `is_mine = 1`, `variant = 'standard'`.

1. **`(opening_family, my_color)`** — the headline answer to "Caro-Kann as White vs as
   Black". Per bucket: games, score%, ACPL, **blunders per 100 of my moves**, mean
   `wp_loss`. Rates, not raw counts — raw counts just rank your most-played openings.
   Minimum 15 games or the bucket is marked low-confidence.
2. **`(opening_family, my_color, phase)`** where phase is book / early (ply ≤ 24) /
   middlegame / endgame — separates "my prep is bad" from "I play the resulting
   middlegames badly", which the old plan's move-number buckets only hinted at.
3. **`(opening_name, my_color)`** — drill-down to the exact variation.
4. **`(epd_before, san)`** with `ply ≥ 8` and `COUNT ≥ 3` — literally the same mistake in
   the same position across games. Kept from the old plan, but with the ply floor,
   without which the top rows are all book moves where nobody blunders.
5. **`(mistake_type, my_color)`** — structural weaknesses independent of opening.

---

## Phase 6 — Disasters (`disasters.py`)

*"Where I got completely destroyed in my favourite openings."* Absent from the old plan.

**Favourite** = top 10 `(opening_family, my_color)` by game count.

**Destroyed** = any of, from my point of view:
- `wp ≤ 15` by ply 30 (i.e. lost by move 15);
- lost in ≤ 25 moves;
- `wp` fell ≥ 35 within 10 plies of leaving book and never recovered above 35.

Per favourite bucket the report gives: disaster rate vs. your overall loss rate in that
speed, the **modal collapse ply**, the move most often played at that ply, whether the
collapse happened in book or right after leaving it, and a `#`-anchored link to the five
worst games: `https://lichess.org/{game_id}/{my_color}#{ply}`.

Also flagged separately: disasters against opponents rated **≤ your rating + 50** — the
ones that aren't explained by facing someone stronger.

---

## Phase 7 — Repeat runs and regression (`regression.py`)

*"Run the analysis repeatedly to see if newer games show previously identified
mistakes."* This is the other thing the old plan doesn't do — resume logic is not
regression tracking.

```sql
CREATE TABLE runs (run_id INTEGER PRIMARY KEY, started_at, finished_at,
  engine_version TEXT, pass1_limit TEXT, pass2_depth INTEGER, games_analyzed INTEGER);

CREATE TABLE findings (pattern_key TEXT PRIMARY KEY, kind TEXT,
  opening_family TEXT, my_color TEXT, scope_json TEXT, label TEXT,
  first_seen_run INTEGER, last_seen_run INTEGER,
  first_seen_at INTEGER, last_seen_at INTEGER,
  occurrences INTEGER, severity REAL, status TEXT);   -- active|improving|resolved

CREATE TABLE finding_hits (pattern_key TEXT, game_id TEXT, ply INTEGER,
  run_id INTEGER, played_at INTEGER);
```

`pattern_key` is a SHA-1 of the canonical scope tuple
(`kind | opening_family | my_color | epd-or-ply-range | mistake_type`) — **stable across
runs**, which is what makes "the same mistake" identifiable months later.

The loop, run as often as you like:

```bash
cd /Users/mikhail/LIchess && .venv/bin/python src/fetch.py && .venv/bin/python src/analyze.py && .venv/bin/python src/regression.py --baseline last
```

`regression.py` takes every finding from the baseline run, counts its hits in games
played *since* that run, compares rate-then to rate-now, and labels each:

| Verdict | Meaning |
|---|---|
| **still recurring** | rate unchanged or worse in new games |
| **improving** | rate down materially but non-zero |
| **resolved** | zero hits across a meaningful number of new games in that opening |
| **new** | pattern that didn't exist at baseline |

Reported as a table with baseline rate, recent rate, delta, and sample size — so a
"resolved" backed by 3 games is visibly weaker than one backed by 60.

---

## Phase 8 — Reports and detail tools

**`report.py`** → `reports/<date>/` as Markdown: opening scorecard, per-family/per-side
mistake profile, disasters, repeated positions, regression table. Every row links back
to `https://lichess.org/{game_id}/{my_color}#{ply}`. Position diagrams via
`chess.svg.board()` at each headline pattern.

**`deepdive.py <game_id> [--depth 26] [--multipv 3]`** — the "analyze in detail" tool the
old plan lacked. Runs one game at full strength and writes an annotated PGN with
`[%eval]` comments, NAGs (`?!`/`?`/`??`) and best-line variations — openable in any GUI
or importable back to Lichess.

**`export.py`** — the subfolder trees, generated on demand from any filter combination:

```bash
.venv/bin/python src/export.py --speed blitz --tc 3+2 --color black --result loss --opening "Caro-Kann Defense"
```

→ `data/exports/blitz_3+2_black_loss_caro-kann-defense/*.pgn`

---

## Phase 9 — Opening explorer GUI (`serve.py` + `web/`)

A local web app — `.venv/bin/python src/serve.py` → `http://localhost:5000` — that walks
your own opening tree with the engine-derived mistake data overlaid on it. That overlay
is the entire reason to build rather than borrow: an off-the-shelf GUI can show you
frequency and score per move, but not *how badly you play* each one.

**Stack.** Flask reading `chess.db` directly, plus a static page using
[chessground](https://github.com/lichess-org/chessground) — Lichess's own board widget,
GPL, vendored into `web/vendor/` along with the piece sprites. Move legality and SAN come
from `python-chess` server-side, so the frontend stays a thin renderer and there's no
second chess implementation to keep honest. Entirely offline; no CDN, no external assets.

**Layout.** Board on the left, position panel on the right, filters in a sidebar.

**The move table** — for the current position, one row per move played from it, sorted by
frequency:

| column | meaning |
|---|---|
| move | SAN, clickable to advance the tree |
| N | how many of your games went through it |
| score% | your W/D/L from this move onward |
| ACPL | your average centipawn loss in those games |
| **blunder rate** | share of those plies classified blunder/mistake — **colour-scaled red** |
| **disaster rate** | share that became Phase 6 disasters |

Colour-scaling the last two is what makes the tree readable: the branch where you fall
apart is visibly red before you've read a single number. Moves are split into *yours* and
*your opponents'* depending on side to move, so you can see both what you choose and what
gets played against you.

**Filters** — speed, time control, colour, result, rated, date range — as sidebar
controls that re-query live on every change. This is where the Phase 1 filtering
requirement actually becomes useful: the same opening node, filtered to `blitz / 3+2 /
black / loss`, is a different and far more pointed question than the unfiltered one.

**Also on the panel:**
- **Opening name and family** for the current node, from the Phase 2 table.
- **Book boundary** marked on the tree — the ply where you leave known theory is where
  Phase 6 shows most collapses starting, so it's worth seeing in place.
- **Findings badge** — if the position matches a `findings` pattern, show its label and
  regression verdict (still recurring / improving / resolved) inline.
- **Game list** for the node: opponent, rating, result, date, a link to
  `lichess.org/{game_id}/{my_color}#{ply}`, and a button that runs `deepdive.py` on it
  and shows the annotated result.

**Endpoints:** `GET /api/position?epd=…&<filters>` → node stats, move rows, opening info;
`GET /api/games?epd=…&<filters>` → the game list; `POST /api/deepdive/<game_id>`.

Read-only against the DB and bound to localhost — it's a viewer over the pipeline's
output, never a writer to it.

---

## Build order

1. `fetch.py` + schema — serial, backoff, monthly chunking. Verify on `--max 20` first.
2. `openings.py` — build the EPD table, spot-check family assignment on known games.
3. `analyze.py` single-game path — hand-check 5 games against Lichess's own analysis.
4. Batch runner: multiprocessing, resume, two-pass. Run the full window.
5. `aggregate.py` + `disasters.py` + `report.py`.
6. `regression.py` + `export.py` + `deepdive.py`.
7. `serve.py` + `web/` — board and tree navigation first, then the stats overlay, then
   live filters, then the findings and deepdive integration.

## Verification

- **Fetch** — `SELECT speed, COUNT(*) FROM games GROUP BY speed` should be roughly
  proportional to the account's 6247/1821/103 blitz/bullet/rapid split, scaled to the
  window. `SELECT result, COUNT(*)` should sit near the lifetime 50/48/2 W/L/D shape.
  Re-running `fetch.py` immediately must insert **0** rows.
- **Openings** — `SELECT opening_family, COUNT(*) ... ORDER BY 2 DESC LIMIT 20` must show
  recognisable families, *not* bare ECO codes. Cross-check three games' family and ECO
  against their Lichess page.
- **Engine** — take 3 games and request computer analysis on Lichess; blunder/mistake
  counts should match within one or two. Confirm `is_mine=1` rows are exactly half the
  plies (±1).
- **Filters** — each of `--speed`, `--tc`, `--color`, `--result`, `--opening` returns the
  right game count and `export.py` writes matching PGN files that open in a GUI.
- **Disasters** — open the top 3 disaster links and confirm they really are collapses,
  not misclassified long grinds.
- **Regression** — run the full loop twice with no new games: every finding must come
  back **identical**, with stable `pattern_key`s and no spurious "new" rows. Then
  backdate the baseline to 90 days ago and confirm the verdicts move sensibly.
- **Explorer GUI** — from the start position, click `1.e4 c6` and confirm the panel names
  *Caro-Kann Defense*, that the game count matches
  `SELECT COUNT(*) FROM games WHERE opening_family='Caro-Kann Defense'`, and that the
  move rows sum to that count. Toggle colour to White and back and confirm the numbers
  change and are not mirrored copies. Apply `blitz + black + loss` and check the game
  list against the same filter run through `export.py`. Confirm the reddest branch in the
  tree is one that also appears in the Phase 6 disaster report — the two views are
  derived from the same data and must agree.
- **Venv** — `head -1 .venv/bin/pip` points into `/Users/mikhail/LIchess/.venv`, and
  `python3 -c "import chess"` against *system* Python still fails, proving nothing leaked
  out of the venv.
