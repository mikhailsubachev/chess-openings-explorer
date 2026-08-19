"""On-demand full-game analysis: the engine's top N moves for every position of one game.

Usage (always via the venv):
    .venv/bin/python src/fullgame.py <game_id> [--depth 20] [--multipv 3] [--workers 8]
                                     [--max-ply 24]

This app's whole focus is the opening, so by default only the first 24 plies (12 full
moves) of a game are analysed -- the rest of a ~50-ply game was never what "analyse this
game" meant here. Pass --max-ply 0 to analyse every stored ply instead.

Positions are looked up in src/poscache.py first: the app has 2,250 games that share a
great deal of opening theory, so most positions past the first few games have already been
searched by an earlier game through the same line. Only positions poscache has never seen
at this depth/multipv reach the engine, in parallel across worker processes with one engine
thread each -- multipv largely defeats alpha-beta pruning, so a single position is slow,
but independent positions spread across cores well.
"""
from __future__ import annotations

import argparse
import multiprocessing as mp
import sqlite3
import sys
import time
from pathlib import Path

import chess
import chess.engine

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, MATE_CP  # noqa: E402
import poscache  # noqa: E402

STOCKFISH = "/opt/homebrew/bin/stockfish"
_engine: chess.engine.SimpleEngine | None = None
_cfg: dict = {}


def _init_worker(cfg: dict) -> None:
    global _engine, _cfg
    _cfg = cfg
    _engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH)
    _engine.configure({"Threads": 1, "Hash": 256})


def _white_cp(score: chess.engine.PovScore) -> tuple[int, int | None]:
    w = score.white()
    m = w.mate()
    if m is not None:
        return (MATE_CP if m > 0 else -MATE_CP), m
    return w.score(mate_score=MATE_CP), None


def _analyse_position(task: tuple) -> tuple:
    """Top-N moves for one position. `task` is (key, epd); key is passed through unchanged
    so callers can use whatever they need to route the result back (a ply, an epd, a deck
    index -- src/cards.py uses the same worker with a deck index as key).
    Returns (key, [(rank, san, uci, cp, mate), ...])."""
    key, epd = task
    board = chess.Board(epd + " 0 1")
    if board.is_game_over():
        return key, []
    infos = _engine.analyse(
        board,
        chess.engine.Limit(depth=_cfg["depth"]),
        multipv=_cfg["multipv"],
    )
    if not isinstance(infos, list):
        infos = [infos]
    out = []
    for rank, info in enumerate(infos, 1):
        pv = info.get("pv")
        if not pv:
            continue
        cp, mate = _white_cp(info["score"])
        out.append((rank, board.san(pv[0]), pv[0].uci(), cp, mate))
    return key, out


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS move_alternatives (
          game_id TEXT, ply INTEGER, rank INTEGER,
          san TEXT, uci TEXT, cp INTEGER, mate INTEGER,
          depth INTEGER, multipv INTEGER, analysed_at INTEGER,
          PRIMARY KEY (game_id, ply, rank)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alt_game ON move_alternatives(game_id)")
    conn.commit()


def main():
    ap = argparse.ArgumentParser(description="Full-game multipv analysis.")
    ap.add_argument("game_id")
    ap.add_argument("--depth", type=int, default=20)
    ap.add_argument("--multipv", type=int, default=3)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-ply", type=int, default=24,
                    help="Only analyse plies <= this many (0 = every stored ply). "
                         "Default covers the first 12 full moves, this app's focus.")
    ap.add_argument("--force", action="store_true", help="Re-analyse even if already stored.")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH, timeout=300)
    ensure_schema(conn)

    query = "SELECT ply, epd_before FROM moves WHERE game_id=?"
    params: list = [args.game_id]
    if args.max_ply:
        query += " AND ply <= ?"
        params.append(args.max_ply)
    plies = conn.execute(query + " ORDER BY ply", params).fetchall()
    if not plies:
        sys.exit(f"no stored moves for game {args.game_id}"
                  + (f" at or below ply {args.max_ply}" if args.max_ply else ""))

    if args.force:
        placeholders = ",".join("?" * len(plies))
        conn.execute(
            f"DELETE FROM move_alternatives WHERE game_id=? AND ply IN ({placeholders})",
            [args.game_id, *(p for p, _ in plies)])
        conn.commit()
    done = {r[0] for r in conn.execute(
        "SELECT DISTINCT ply FROM move_alternatives WHERE game_id=?", (args.game_id,))}
    todo_plies = [(p, e) for p, e in plies if p not in done]
    if not todo_plies:
        print(f"already analysed: {len(plies)} plies")
        return

    # Positions repeat within a game (transpositions) and, far more often, across the
    # thousands of games in this database -- group by EPD so each distinct position is
    # asked for once, and let poscache answer as many of those as it already can.
    by_epd: dict[str, list[int]] = {}
    for ply, epd in todo_plies:
        by_epd.setdefault(epd, []).append(ply)

    cache_conn = poscache.connect()
    now = int(time.time())
    hits = 0
    to_search: list[tuple[str, str]] = []
    for epd, plies_here in by_epd.items():
        cached = poscache.lookup(epd, args.depth, args.multipv, cache_conn)
        if cached is None:
            to_search.append((epd, epd))
            continue
        hits += 1
        conn.executemany(
            "INSERT OR REPLACE INTO move_alternatives "
            "(game_id, ply, rank, san, uci, cp, mate, depth, multipv, analysed_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(args.game_id, ply, m["rank"], m["san"], m["uci"], m["cp"], m["mate"],
              args.depth, args.multipv, now)
             for ply in plies_here for m in cached])
    conn.commit()

    total = len(by_epd)
    print(f"{total} distinct position(s) ({len(todo_plies)} plies) for {args.game_id}: "
          f"{hits} already cached, {len(to_search)} need the engine", flush=True)
    if not to_search:
        cache_conn.close()
        conn.close()
        return

    cfg = {"depth": args.depth, "multipv": args.multipv}
    print(f"analysing {len(to_search)} position(s) at depth {args.depth}, "
          f"multipv {args.multipv}, {args.workers} workers", flush=True)

    started = time.time()
    n = hits
    with mp.Pool(args.workers, initializer=_init_worker, initargs=(cfg,)) as pool:
        for epd, alts in pool.imap_unordered(_analyse_position, to_search, chunksize=1):
            if alts:
                rows = [{"rank": r, "san": san, "uci": uci, "cp": cp, "mate": mate}
                        for r, san, uci, cp, mate in alts]
                poscache.store(epd, args.depth, args.multipv, rows, cache_conn)
                conn.executemany(
                    "INSERT OR REPLACE INTO move_alternatives "
                    "(game_id, ply, rank, san, uci, cp, mate, depth, multipv, analysed_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    [(args.game_id, ply, r, san, uci, cp, mate,
                      args.depth, args.multipv, int(time.time()))
                     for ply in by_epd[epd] for r, san, uci, cp, mate in alts])
            n += 1
            # Commit every position: the UI polls this table for progress, so buffered
            # writes would make a running job look stalled.
            conn.commit()
            print(f"progress {n}/{total}", flush=True)

    cache_conn.close()
    print(f"done: {len(to_search)} engine search(es), {hits} cache hit(s), "
          f"{total} position(s) total in {time.time()-started:.0f}s", flush=True)
    conn.close()


if __name__ == "__main__":
    main()
