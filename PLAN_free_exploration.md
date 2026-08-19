# Free exploration + live engine analysis — phased implementation plan

## Context

The explorer (`src/serve.py` + `web/app.js`) is today a strict *replay* tool. By design the frontend
implements no chess rules: drag targets come only from moves that games in the DB actually played
(`movesToDests`, `web/app.js:390`), and in game mode the only draggable move is the one played next
(`web/app.js:418`). So you can walk the tree of your own games, but you can never ask "what if I had
played *this* instead?" — the board physically refuses the move.

Two goals:

1. **Explorer:** drag *any* legal move in the position. The page re-queries and shows the games
   matching the new position; if none match, it says so clearly — and says *why* (never played vs.
   filtered out).
2. **Game mode:** from any position of an opened game, play moves that diverge from the game. Each
   new position gets a fresh Stockfish **depth-20, multipv-3** analysis, shown as a top-3 list plus
   board arrows.

Design invariants kept:

- **python-chess stays the only legality authority.** The server sends the legal-move list with the
  exact `epd` after each move, so the frontend still computes no chess rules. This also lets us
  delete the hand-rolled FEN mutator `applyUci()` (`web/app.js:342`), whose EPDs drift from the
  `board.epd()` keys stored in `moves.epd_before` (castling rights never revoked, en-passant always
  `-`) and can silently break position lookups.
- **The explorer never writes to `chess.db`** (`src/serve.py:37` opens it `mode=ro`). The live-eval
  cache lives in a separate SQLite file.

Engine execution: **one long-lived Stockfish process inside Flask behind a lock** — ~1–3 s for a
depth-20 multipv-3 position with no process-start overhead.

---

## Phase 1 — Live engine service (backend only, independently testable)

**New file `src/liveeval.py`.** Modelled on `src/fullgame.py` (`_white_cp` at `src/fullgame.py:41`
and the analyse shape at `src/fullgame.py:49` are reused almost verbatim).

- `STOCKFISH = "/opt/homebrew/bin/stockfish"` (as elsewhere; Stockfish 18 confirmed installed).
- Module-level `_engine` + `threading.Lock`. Lazy start, `configure({"Threads": 4, "Hash": 512})`.
  Flask's dev server is threaded, so every `analyse` call holds the lock. Catch
  `chess.engine.EngineTerminatedError` / `EngineError`, drop the handle, retry once.
  `atexit.register(...)` to quit the engine.
- Cache DB `data/live_eval.db` (new file — **not** `chess.db`):
  ```sql
  CREATE TABLE IF NOT EXISTS position_eval (
    epd TEXT, depth INTEGER, multipv INTEGER, rank INTEGER,
    san TEXT, uci TEXT, cp INTEGER, mate INTEGER, analysed_at INTEGER,
    PRIMARY KEY (epd, depth, multipv, rank));
  ```
- `analyse_epd(epd, depth=20, multipv=3) -> dict`
  - `board = chess.Board(epd + " 0 1")` — the convention used everywhere (`src/serve.py:95`).
  - `board.is_game_over()` → `{"over": True, "outcome": board.result(), "moves": []}`, no engine call.
  - Cache hit → same shape with `"cached": True`.
  - Else analyse, store, return `{"depth", "cached": False, "moves": [{rank, san, uci, cp, mate}]}`.
  - `cp` / `mate` are **white-POV**, matching `move_alternatives` and the existing `fmtCp`
    (`web/app.js:163`), so the frontend display code is shared unchanged.
- CLI `main()` so the phase is testable without the web app.
- Add `data/live_eval.db` to `.gitignore`.

**Checkpoint**
```bash
.venv/bin/python src/liveeval.py "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq -" --depth 20
```
Three moves with white-POV cp; run it again → `cached: true`, returns instantly.

---

## Phase 2 — API surface (backend only, independently testable)

**`src/serve.py`** — no behaviour change for the existing UI; purely additive.

1. **Extend `GET /api/position`** (`src/serve.py:85`, it already builds a `chess.Board`):
   - `"legal": [{"uci", "san", "epd_after"}]` for every `board.legal_moves` (push → `epd()` → pop).
   - `"over"` / `"outcome"` for terminal positions.
   - `"total_games_unfiltered"`: the `COUNT(DISTINCT m.game_id)` query at `src/serve.py:130` repeated
     with only `g.variant='standard'`. This is what lets the UI distinguish *never occurred* from
     *filtered out*.
2. **New `GET /api/legal?epd=`** → `{turn, legal, over, outcome}`. No DB access. Game mode needs legal
   moves on every rendered ply but none of the tree statistics.
3. **New `GET /api/eval?epd=&depth=20&multipv=3`** → delegates to `liveeval.analyse_epd`. Validates
   the EPD (400 on bad), clamps `depth ≤ 30` and `multipv ≤ 5`.

`connect()` stays read-only; nothing here writes to `chess.db`.

**Checkpoint** — with the server running on 5051:
```bash
curl -s "http://127.0.0.1:5051/api/legal?epd=rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR%20w%20KQkq%20-" | head -c 400
```
20 legal moves; `/api/position` for `1.e4`'s EPD still returns the same `moves` rows as before, now
with a `legal` array; `/api/eval` returns three moves and is fast on the second call.

---

## Phase 3 — Drag any legal move (explorer/tree mode)

**`web/app.js`**

- `renderBoard()` (`web/app.js:415`) builds `dests` from `state.legal` (every legal move) instead of
  from the played-move rows, in both modes; `turnColor` comes from the server's `turn`. Rewrite the
  comment block at `web/app.js:383` to state the new rule (server-supplied legality — still no
  client-side chess).
- `advance()` (`web/app.js:120`) takes `{san, uci, epd_after}` from the legal list and sets
  `state.epd` directly. **Delete `applyUci`, `expand`, `collapse`** (`web/app.js:342-381`).
- `onPieceDropped()` in tree mode: prefer the matching stats row (unchanged history label and
  behaviour), otherwise advance on the legal entry.
- **Promotion picker**: when a drop's `orig+dest` matches more than one legal uci, show a small
  absolutely-positioned Q/R/B/N overlay on the destination square (board rect ÷ 8,
  orientation-aware), resolve a promise with the choice, then apply.
  New `#promo` element in `web/index.html` + CSS in `web/style.css`.
- Update `#kbd-hint` (`web/index.html:51`) to say any legal move can be dragged.

**Checkpoint** — drag `1. a4`, then `1... h5`, then keep going off-book: every drag lands, the board
tracks correctly, `←`/back unwinds. Check that after dragging `1. e4` the games list is still
populated — that verifies the server-generated EPD matches `moves.epd_before` (the exact regression
the old `applyUci` caused). Promotion picker: reach a 7th-rank pawn, drop on the 8th, pick a knight.

---

## Phase 4 — "No games match" reporting (explorer)

**`web/app.js` + `web/index.html` + `web/style.css`** — new `#position-info` block at the top of
`#tree-view`, filled by `load()`:

- `node.games > 0` → today's move table and games list, info block hidden.
- `node.games === 0 && total_games_unfiltered > 0` → *"No games match the current filters. **N** of
  your games reach this position without them."* plus a **clear filters** button reusing the
  `#reset` handler (`web/app.js:542`).
- `total_games_unfiltered === 0` → *"This position never occurred in your games."*
- Terminal positions (`over`) show the outcome instead.

**Checkpoint** — `1. a4` → "never occurred". Then `1. e4` with Colour=black plus a Result filter that
excludes it → the "filtered out — N games without filters" variant; **clear filters** restores rows.

---

## Phase 5 — Variations in game mode

**`web/app.js`**

- New `state.variation = { fromIdx, line: [{san, uci, epd, moveNumber, mover}] }`, `null` when on the
  mainline.
- After every position change in game mode, fetch `/api/legal` for the shown position (ticket-guarded
  like `loadTicket`, `web/app.js:45`) so dragging is always possible.
- `onPieceDropped()` in game mode: uci equal to the next played move → step forward as today;
  anything else → push onto `state.variation.line`, creating it from the current `idx`.
- `renderGame()` (`web/app.js:180`) keeps the mainline list and, when a variation is active, renders
  it beneath as a highlighted block with a **back to game** button; clicking a variation move
  truncates the line to it. New `#variation` block in `web/index.html` under `#game-moves`.
- `step(-1)` / `ArrowLeft` and `Escape` pop the variation before touching the game index;
  `exitGame()` clears it.

**Checkpoint** — open a game, step to any ply, drag a move the game did not play: the variation block
appears and the board follows. Play 2–3 more variation moves, `←` pops them one by one, **back to
game** returns to the mainline with the stored evals intact.

---

## Phase 6 — Live top-3 analysis in the UI

**`web/app.js`** — one rule for both modes: *if the position has stored `move_alternatives`, use them;
otherwise call `/api/eval` automatically.* Mainline plies of an already-analysed game stay instant
(existing behaviour, `web/app.js:232`); every variation position and every off-tree explorer position
gets a fresh depth-20 multipv-3 result.

- `requestEval(epd)` — ticket + `AbortController`, so fast clicking cancels stale requests. While
  pending, `#alternatives` shows *"analysing at depth 20…"* and the arrows are cleared.
- Render through the existing `renderAlternatives()` (`web/app.js:259`) and the existing
  green / blue / yellow `state.bestShape` arrows (`web/app.js:236`) — no new display code, just a
  `depth 20 · live` vs `cached` tag.
- Game-over positions show the outcome instead of a move list.
- CSS: an "analysing" pulse in `web/style.css`.

**Checkpoint** — in a variation, each move shows *analysing…* then 3 moves at depth 20 with the three
coloured arrows; stepping back to a previously visited variation position returns instantly
(`cached`). In the explorer, `1. a4` shows a live top-3 even though no game matches.

---

## Files touched

| File | Phase | Change |
|---|---|---|
| `src/liveeval.py` | 1 | **new** — persistent Stockfish + `data/live_eval.db` cache |
| `.gitignore` | 1 | add `data/live_eval.db` |
| `src/serve.py` | 2 | `legal` / `over` / `total_games_unfiltered` on `/api/position`; new `/api/legal`, `/api/eval` |
| `web/app.js` | 3–6 | legal-move dests, promotion picker, no-games info, variations, live eval; delete `applyUci` / `expand` / `collapse` |
| `web/index.html` | 3–6 | `#promo` overlay, `#position-info`, `#variation`, hint text |
| `web/style.css` | 3–6 | promotion overlay, info block, variation block, analysing pulse |

## End-to-end verification

1. Start the explorer (`.claude/launch.json`, config `explorer`, port 5051) via the preview tooling —
   not a bare shell — and keep `read_console_messages` / `preview_logs` clean throughout.
2. Run every phase checkpoint above in order.
3. Regression pass on untouched behaviour: filters cascade, repeated-mistake jump, "Analyse full game"
   progress polling, board flip, `Home`/`End`, opening a game from the games list.
