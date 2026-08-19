"""Live position analysis for the explorer: any position, not just game/tree positions.

Usage (always via the venv):
    .venv/bin/python src/liveeval.py "<epd>" --depth 20 --multipv 3

A single Stockfish process is kept warm behind a lock and reused across calls (spawning a
fresh process per request, as src/fullgame.py does for batch jobs, costs ~0.3-0.5s of
startup that would otherwise dominate a one-off UI request). Results are cached in a
dedicated database, never in chess.db -- the explorer's read-only handle on that file
(src/serve.py connect()) must stay read-only.
"""
from __future__ import annotations

import argparse
import atexit
import sys
import threading
from pathlib import Path

import chess
import chess.engine

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import MATE_CP  # noqa: E402
import poscache  # noqa: E402

STOCKFISH = "/opt/homebrew/bin/stockfish"

_engine: chess.engine.SimpleEngine | None = None
_engine_lock = threading.Lock()


def _white_cp(score: chess.engine.PovScore) -> tuple[int, int | None]:
    w = score.white()
    m = w.mate()
    if m is not None:
        return (MATE_CP if m > 0 else -MATE_CP), m
    return w.score(mate_score=MATE_CP), None


def _start_engine() -> chess.engine.SimpleEngine:
    engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH)
    engine.configure({"Threads": 4, "Hash": 512})
    return engine


def _get_engine() -> chess.engine.SimpleEngine:
    global _engine
    if _engine is None:
        _engine = _start_engine()
    return _engine


def _quit_engine() -> None:
    global _engine
    if _engine is not None:
        try:
            _engine.quit()
        except Exception:
            pass
        _engine = None


atexit.register(_quit_engine)


def analyse_epd(epd: str, depth: int = 20, multipv: int = 3) -> dict:
    """Top-`multipv` moves for one position at `depth`, cached by (epd, depth, multipv).

    Returns {"epd", "depth", "multipv", "cached", "over", "outcome"?, "moves"}. `moves` is
    empty and `over`/`outcome` are set when the position has no legal moves; cp/mate are
    White's point of view, matching move_alternatives and the frontend's fmtCp().
    """
    board = chess.Board(epd + " 0 1")
    if board.is_game_over():
        return {"epd": epd, "depth": depth, "multipv": multipv, "cached": False,
                "over": True, "outcome": board.result(), "moves": []}

    conn = poscache.connect()
    try:
        cached = poscache.lookup(epd, depth, multipv, conn)
        if cached is not None:
            return {"epd": epd, "depth": depth, "multipv": multipv, "cached": True,
                    "over": False, "moves": cached}

        with _engine_lock:
            try:
                engine = _get_engine()
                infos = engine.analyse(board, chess.engine.Limit(depth=depth), multipv=multipv)
            except (chess.engine.EngineTerminatedError, chess.engine.EngineError):
                _quit_engine()
                engine = _get_engine()
                infos = engine.analyse(board, chess.engine.Limit(depth=depth), multipv=multipv)

        if not isinstance(infos, list):
            infos = [infos]
        moves = []
        for rank, info in enumerate(infos, 1):
            pv = info.get("pv")
            if not pv:
                continue
            cp, mate = _white_cp(info["score"])
            moves.append({"rank": rank, "san": board.san(pv[0]), "uci": pv[0].uci(),
                          "cp": cp, "mate": mate})

        poscache.store(epd, depth, multipv, moves, conn)
        return {"epd": epd, "depth": depth, "multipv": multipv, "cached": False,
                "over": False, "moves": moves}
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description="Live position analysis (single position).")
    ap.add_argument("epd")
    ap.add_argument("--depth", type=int, default=20)
    ap.add_argument("--multipv", type=int, default=3)
    args = ap.parse_args()

    result = analyse_epd(args.epd, depth=args.depth, multipv=args.multipv)
    print(f"epd: {result['epd']}")
    print(f"depth {result['depth']}, multipv {result['multipv']}, cached={result['cached']}")
    if result.get("over"):
        print(f"game over: {result['outcome']}")
    for m in result["moves"]:
        score = f"#{m['mate']}" if m["mate"] is not None else f"{m['cp']/100:+.2f}"
        print(f"  {m['rank']}. {m['san']:8s} {m['uci']:6s} {score}")
    _quit_engine()


if __name__ == "__main__":
    main()
