"""Phase 3 — engine analysis. Two passes of Stockfish over every position I played.

Usage (always via the venv):
    .venv/bin/python src/analyze.py --pass1 [--limit N] [--workers N]
    .venv/bin/python src/analyze.py --pass2
    .venv/bin/python src/analyze.py --pass1 --pass2

Pass 1 sweeps every position once at a fixed movetime. One sweep yields both sides of
every move, because eval_after(ply i) *is* eval_before(ply i+1) -- so a game of N plies
costs N+1 position analyses, not 2N.

Pass 2 revisits only the plies pass 1 flagged as possibly-bad and re-analyses them
properly: once at depth to get the position's true eval and best move, and once with
`root_moves=[played]` to get the played move's own eval rather than inferring it from
the next position. Every statistic in Phases 4-6 filters on `is_mine = 1`.
"""
from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import sqlite3
import sys
import time
from pathlib import Path

import chess
import chess.engine
import chess.pgn
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, MATE_CP, ROOT, load_config, win_pct  # noqa: E402

STOCKFISH = "/opt/homebrew/bin/stockfish"

# Per-process engine handle, created once by the pool initializer.
_engine: chess.engine.SimpleEngine | None = None
_cfg: dict = {}


# ---------------------------------------------------------------- engine plumbing

def _init_worker(cfg: dict) -> None:
    global _engine, _cfg
    _cfg = cfg
    _engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH)
    _engine.configure({
        "Threads": cfg["engine"]["threads_per_worker"],
        "Hash": cfg["engine"]["hash_mb"],
    })


def _shutdown_worker() -> None:
    global _engine
    if _engine is not None:
        try:
            _engine.quit()
        except Exception:
            pass
        _engine = None


def _white_cp(score: chess.engine.PovScore) -> tuple[int, int | None]:
    """(centipawns from White's POV, mate-in-N or None). Mates clamp to +-MATE_CP."""
    white = score.white()
    mate = white.mate()
    if mate is not None:
        cp = MATE_CP if mate > 0 else -MATE_CP
        return cp, mate
    return white.score(mate_score=MATE_CP), None


def engine_version() -> str:
    eng = chess.engine.SimpleEngine.popen_uci(STOCKFISH)
    name = eng.id.get("name", "unknown")
    eng.quit()
    return name


# ---------------------------------------------------------------- schema

def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS moves (
          game_id TEXT, ply INTEGER,
          mover TEXT, is_mine INTEGER, move_number INTEGER,
          san TEXT, uci TEXT, epd_before TEXT,
          opening_family TEXT, in_book INTEGER,
          cp_before INTEGER, mate_before INTEGER,
          cp_after INTEGER,  mate_after INTEGER,
          best_san TEXT, best_uci TEXT,
          cp_loss INTEGER, wp_before REAL, wp_after REAL, wp_loss REAL,
          classification TEXT, mistake_type TEXT,
          depth INTEGER, verified INTEGER,
          PRIMARY KEY (game_id, ply)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_moves_epd ON moves(epd_before)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_moves_classification ON moves(classification)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_moves_mine ON moves(is_mine)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS runs (
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          started_at INTEGER, finished_at INTEGER,
          engine_version TEXT, pass1_limit TEXT, pass2_depth INTEGER,
          games_analyzed INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed (
          game_id TEXT, stage TEXT, run_id INTEGER,
          engine_version TEXT, pass1_limit TEXT, pass2_depth INTEGER,
          done_at INTEGER,
          PRIMARY KEY (game_id, stage)
        )
    """)
    conn.commit()


# ---------------------------------------------------------------- pass 1

def _analyze_game_pass1(task: tuple) -> tuple[str, list]:
    """Sweep every position of one game once. Returns (game_id, rows)."""
    game_id, pgn_path, my_color, book_exit_ply, opening_family = task
    movetime = _cfg["engine"]["pass1_movetime_ms"] / 1000.0
    limit = chess.engine.Limit(time=movetime)

    with open(ROOT / pgn_path, encoding="utf-8") as f:
        game = chess.pgn.read_game(f)
    if game is None:
        return game_id, []

    board = game.board()
    moves = list(game.mainline_moves())
    if not moves:
        return game_id, []

    # Positions 0..N. evals[i] is the eval of the position after i plies.
    evals: list[tuple[int, int | None, str | None, str | None]] = []
    positions_boards = []

    b = game.board()
    positions_boards.append(b.copy())
    for mv in moves:
        b.push(mv)
        positions_boards.append(b.copy())

    for idx, pos in enumerate(positions_boards):
        if pos.is_game_over():
            # Terminal position: no eval needed beyond the outcome.
            outcome = pos.outcome()
            if outcome is not None and outcome.winner is not None:
                cp = MATE_CP if outcome.winner == chess.WHITE else -MATE_CP
            else:
                cp = 0
            evals.append((cp, None, None, None))
            continue
        info = _engine.analyse(pos, limit)
        cp, mate = _white_cp(info["score"])
        pv = info.get("pv")
        best_uci = pv[0].uci() if pv else None
        best_san = pos.san(pv[0]) if pv else None
        evals.append((cp, mate, best_san, best_uci))

    rows = []
    board = game.board()
    for i, mv in enumerate(moves):
        ply = i + 1
        mover = "white" if board.turn == chess.WHITE else "black"
        san = board.san(mv)
        epd_before = board.epd()
        cp_before, mate_before, best_san, best_uci = evals[i]
        cp_after, mate_after, _, _ = evals[i + 1]

        if mover == "white":
            loss_cp = max(0, cp_before - cp_after)
            wp_b = win_pct(cp_before)
            wp_a = win_pct(cp_after)
        else:
            loss_cp = max(0, cp_after - cp_before)
            wp_b = 100 - win_pct(cp_before)
            wp_a = 100 - win_pct(cp_after)

        rows.append((
            game_id, ply, mover, 1 if mover == my_color else 0, (ply + 1) // 2,
            san, mv.uci(), epd_before,
            opening_family, 1 if (book_exit_ply and ply <= book_exit_ply) else 0,
            cp_before, mate_before, cp_after, mate_after,
            best_san, best_uci,
            loss_cp, wp_b, wp_a, max(0.0, wp_b - wp_a),
            None, None,
            None, 0,
        ))
        board.push(mv)

    return game_id, rows


INSERT_MOVE = """
    INSERT OR REPLACE INTO moves (
      game_id, ply, mover, is_mine, move_number, san, uci, epd_before,
      opening_family, in_book, cp_before, mate_before, cp_after, mate_after,
      best_san, best_uci, cp_loss, wp_before, wp_after, wp_loss,
      classification, mistake_type, depth, verified
    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def run_pass1(conn: sqlite3.Connection, cfg: dict, run_id: int, ev: str,
              limit: int | None, workers: int) -> int:
    rows = conn.execute("""
        SELECT g.game_id, g.pgn_path, g.my_color, g.book_exit_ply, g.opening_family
        FROM games g
        LEFT JOIN processed p ON p.game_id = g.game_id AND p.stage = 'pass1'
        WHERE g.variant = 'standard' AND p.game_id IS NULL
        ORDER BY g.played_at
    """).fetchall()
    if limit:
        rows = rows[:limit]
    if not rows:
        print("pass1: nothing to do — all games already processed.")
        return 0

    total_plies = conn.execute(
        "SELECT COALESCE(SUM(total_plies),0) FROM games WHERE game_id IN (%s)"
        % ",".join("?" * len(rows)), [r[0] for r in rows]
    ).fetchone()[0]
    print(f"pass1: {len(rows)} games, ~{total_plies:,} plies, {workers} workers, "
          f"{cfg['engine']['pass1_movetime_ms']}ms/position")

    pass1_limit = f"movetime={cfg['engine']['pass1_movetime_ms']}ms"
    done = 0
    started = time.time()
    with mp.Pool(workers, initializer=_init_worker, initargs=(cfg,)) as pool:
        for game_id, move_rows in tqdm(
            pool.imap_unordered(_analyze_game_pass1, rows, chunksize=1),
            total=len(rows), desc="pass1",
        ):
            if move_rows:
                conn.executemany(INSERT_MOVE, move_rows)
            conn.execute(
                "INSERT OR REPLACE INTO processed (game_id, stage, run_id, engine_version,"
                " pass1_limit, pass2_depth, done_at) VALUES (?,?,?,?,?,?,?)",
                (game_id, "pass1", run_id, ev, pass1_limit, None, int(time.time())),
            )
            done += 1
            if done % 25 == 0:
                conn.commit()
    conn.commit()
    elapsed = time.time() - started
    print(f"pass1: {done} games in {elapsed/60:.1f} min ({done/max(elapsed,1):.2f} games/s)")
    return done


# ---------------------------------------------------------------- pass 2

def _analyze_game_pass2(task: tuple) -> tuple[str, list]:
    """Re-analyse the flagged plies of one game at depth. Returns (game_id, updates)."""
    game_id, pgn_path, plies = task
    depth = _cfg["engine"]["pass2_depth"]
    limit = chess.engine.Limit(depth=depth)
    wanted = set(plies)

    with open(ROOT / pgn_path, encoding="utf-8") as f:
        game = chess.pgn.read_game(f)
    if game is None:
        return game_id, []

    updates = []
    board = game.board()
    ply = 0
    for mv in game.mainline_moves():
        ply += 1
        if ply not in wanted:
            board.push(mv)
            continue

        mover_is_white = board.turn == chess.WHITE

        # The position's true eval and best move.
        info_best = _engine.analyse(board, limit)
        cp_best, mate_best = _white_cp(info_best["score"])
        pv = info_best.get("pv")
        best_uci = pv[0].uci() if pv else None
        best_san = board.san(pv[0]) if pv else None

        # The played move's own eval, rather than inferring it from the next position.
        info_played = _engine.analyse(board, limit, root_moves=[mv])
        cp_played, mate_played = _white_cp(info_played["score"])

        if mover_is_white:
            loss_cp = max(0, cp_best - cp_played)
            wp_b, wp_a = win_pct(cp_best), win_pct(cp_played)
        else:
            loss_cp = max(0, cp_played - cp_best)
            wp_b, wp_a = 100 - win_pct(cp_best), 100 - win_pct(cp_played)

        updates.append((
            cp_best, mate_best, cp_played, mate_played,
            best_san, best_uci,
            loss_cp, wp_b, wp_a, max(0.0, wp_b - wp_a),
            depth, 1,
            game_id, ply,
        ))
        board.push(mv)

    return game_id, updates


UPDATE_MOVE = """
    UPDATE moves SET cp_before=?, mate_before=?, cp_after=?, mate_after=?,
      best_san=?, best_uci=?, cp_loss=?, wp_before=?, wp_after=?, wp_loss=?,
      depth=?, verified=?
    WHERE game_id=? AND ply=?
"""


def run_pass2(conn: sqlite3.Connection, cfg: dict, run_id: int, ev: str, workers: int) -> int:
    threshold = cfg["engine"]["pass2_min_wp_loss"]
    depth = cfg["engine"]["pass2_depth"]
    rows = conn.execute("""
        SELECT m.game_id, g.pgn_path, m.ply
        FROM moves m JOIN games g USING (game_id)
        WHERE m.wp_loss >= ? AND m.verified = 0
        ORDER BY m.game_id, m.ply
    """, (threshold,)).fetchall()
    if not rows:
        print("pass2: nothing flagged.")
        return 0

    by_game: dict[str, tuple[str, list]] = {}
    for game_id, pgn_path, ply in rows:
        by_game.setdefault(game_id, (pgn_path, []))[1].append(ply)
    tasks = [(gid, pgn, plies) for gid, (pgn, plies) in by_game.items()]

    print(f"pass2: {len(rows):,} flagged plies (wp_loss >= {threshold}) "
          f"across {len(tasks)} games, depth {depth}, {workers} workers")

    started = time.time()
    n = 0
    games_done = 0
    with mp.Pool(workers, initializer=_init_worker, initargs=(cfg,)) as pool:
        for game_id, updates in tqdm(
            pool.imap_unordered(_analyze_game_pass2, tasks, chunksize=1),
            total=len(tasks), desc="pass2",
        ):
            if updates:
                conn.executemany(UPDATE_MOVE, updates)
                n += len(updates)
            conn.execute(
                "INSERT OR REPLACE INTO processed (game_id, stage, run_id, engine_version,"
                " pass1_limit, pass2_depth, done_at) VALUES (?,?,?,?,?,?,?)",
                (game_id, "pass2", run_id, ev, None, depth, int(time.time())),
            )
            # Commit on a game count, not a ply count: `n % 500 < 10` silently skips the
            # final commit whenever the remainder is smaller than the stride, which leaves
            # the last few hundred plies uncommitted and invisible to any progress query.
            games_done += 1
            if games_done % 25 == 0:
                conn.commit()
    conn.commit()
    elapsed = time.time() - started
    print(f"pass2: {n:,} plies verified in {elapsed/60:.1f} min")
    return n


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Engine analysis (Phase 3).")
    ap.add_argument("--pass1", action="store_true")
    ap.add_argument("--pass2", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="Only N games (pass 1), for calibration.")
    ap.add_argument("--workers", type=int, default=None)
    args = ap.parse_args()
    if not (args.pass1 or args.pass2):
        args.pass1 = args.pass2 = True

    cfg = load_config()
    workers = args.workers or cfg["engine"]["workers"]
    if not os.path.exists(STOCKFISH):
        sys.exit(f"Stockfish not found at {STOCKFISH}")

    conn = sqlite3.connect(DB_PATH, timeout=120)
    ensure_schema(conn)
    ev = engine_version()
    print(f"engine: {ev}")

    cur = conn.execute(
        "INSERT INTO runs (started_at, engine_version, pass1_limit, pass2_depth)"
        " VALUES (?,?,?,?)",
        (int(time.time()), ev,
         f"movetime={cfg['engine']['pass1_movetime_ms']}ms", cfg["engine"]["pass2_depth"]),
    )
    run_id = cur.lastrowid
    conn.commit()

    n_games = 0
    if args.pass1:
        n_games = run_pass1(conn, cfg, run_id, ev, args.limit, workers)
    if args.pass2:
        run_pass2(conn, cfg, run_id, ev, workers)

    conn.execute("UPDATE runs SET finished_at=?, games_analyzed=? WHERE run_id=?",
                 (int(time.time()), n_games, run_id))
    conn.commit()

    total = conn.execute("SELECT COUNT(*) FROM moves").fetchone()[0]
    mine = conn.execute("SELECT COUNT(*) FROM moves WHERE is_mine=1").fetchone()[0]
    print(f"\nmoves table: {total:,} rows, {mine:,} mine ({100*mine/max(total,1):.1f}%)")
    conn.close()


if __name__ == "__main__":
    main()
