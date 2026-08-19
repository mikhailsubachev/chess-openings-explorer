"""Phase 8 — analyse one game in detail and write an annotated PGN.

Usage (always via the venv):
    .venv/bin/python src/deepdive.py <game_id> [--depth 26] [--multipv 3]

Writes reports/deepdive/<game_id>.pgn with [%eval] comments, NAGs (?!/?/??) and the
engine's best line at every move I got wrong -- openable in any GUI, or importable back
into Lichess.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import chess
import chess.engine
import chess.pgn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, MATE_CP, ROOT, load_config, win_pct  # noqa: E402

STOCKFISH = "/opt/homebrew/bin/stockfish"
OUT_DIR = ROOT / "reports" / "deepdive"

# python-chess writes these as ?!, ? and ?? respectively.
NAG_INACCURACY, NAG_MISTAKE, NAG_BLUNDER = 6, 2, 4


def white_cp(score: chess.engine.PovScore) -> tuple[int, int | None]:
    w = score.white()
    m = w.mate()
    if m is not None:
        return (MATE_CP if m > 0 else -MATE_CP), m
    return w.score(mate_score=MATE_CP), None


def fmt_eval(cp: int, mate: int | None) -> str:
    if mate is not None:
        return f"#{mate}"
    # Stored mate scores are clamped to +-MATE_CP; printing that as "-100.00" reads as a
    # hundred-pawn evaluation rather than a mate.
    if abs(cp) >= MATE_CP:
        return "#-0" if cp < 0 else "#0"
    return f"{cp/100:+.2f}"


def main():
    ap = argparse.ArgumentParser(description="Deep-dive one game (Phase 8).")
    ap.add_argument("game_id")
    ap.add_argument("--depth", type=int, default=26)
    ap.add_argument("--multipv", type=int, default=3)
    args = ap.parse_args()

    cfg = load_config()
    conn = sqlite3.connect(DB_PATH, timeout=120)
    row = conn.execute(
        "SELECT pgn_path, my_color, result, speed, opening_name FROM games WHERE game_id=?",
        (args.game_id,)).fetchone()
    if not row:
        sys.exit(f"game {args.game_id} not found in the database")
    pgn_path, my_color, result, speed, opening = row

    t = cfg["thresholds"]
    with open(ROOT / pgn_path, encoding="utf-8") as f:
        game = chess.pgn.read_game(f)
    if game is None:
        sys.exit("could not parse the stored PGN")

    print(f"{args.game_id}: {opening} | me {my_color} | {result} | {speed}")
    print(f"analysing at depth {args.depth}, multipv {args.multipv} ...")

    engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH)
    engine.configure({"Threads": 4, "Hash": 1024})
    limit = chess.engine.Limit(depth=args.depth)

    # Phase 3 already evaluated every ply of this game, and re-deriving all of it is pure
    # waste: a 20-ply game with one error of mine does not need 40 fresh depth-26 searches.
    # Stored evals fill the [%eval] comments; the engine is only asked about plies where I
    # actually erred, which is also the only place the annotated PGN needs a variation.
    stored = {
        ply: (cp_after, mate_after, wp_loss, cls, verified)
        for ply, cp_after, mate_after, wp_loss, cls, verified in conn.execute(
            "SELECT ply, cp_after, mate_after, wp_loss, classification, verified "
            "FROM moves WHERE game_id=?", (args.game_id,))
    }
    deep_plies = {ply for ply, v in stored.items() if v[3] is not None}
    print(f"  {len(stored)} plies stored; deep-analysing {len(deep_plies)} error ply/plies "
          f"(reusing the rest)")

    board = game.board()
    moves = list(game.mainline_moves())
    annotated = chess.pgn.Game.from_board(chess.Board())
    annotated.headers = game.headers
    cur = annotated

    counts = {"inaccuracy": 0, "mistake": 0, "blunder": 0}
    for i, move in enumerate(moves):
        ply = i + 1
        mover_is_white = board.turn == chess.WHITE
        is_mine = (mover_is_white and my_color == "white") or \
                  (not mover_is_white and my_color == "black")

        cp_after, mate_after, wp_loss, cls, _ = stored.get(ply, (None, None, 0.0, None, 0))
        wp_loss = wp_loss or 0.0
        cp_best, mate_best, best_pv = None, None, []

        if ply in deep_plies:
            info = engine.analyse(board, limit, multipv=args.multipv)
            best_infos = info if isinstance(info, list) else [info]
            cp_best, mate_best = white_cp(best_infos[0]["score"])
            best_pv = best_infos[0].get("pv", [])
            played = engine.analyse(board, limit, root_moves=[move])
            cp_played, mate_played = white_cp(played["score"])
            if mover_is_white:
                wp_loss = win_pct(cp_best) - win_pct(cp_played)
            else:
                wp_loss = (100 - win_pct(cp_best)) - (100 - win_pct(cp_played))
            wp_loss = max(0.0, wp_loss)
            cp_after, mate_after = cp_played, mate_played

        cur = cur.add_variation(move)
        if cp_after is not None:
            cur.comment = f"[%eval {fmt_eval(cp_after, mate_after)}]"

        if is_mine and wp_loss >= t["inaccuracy_wp"]:
            if wp_loss >= t["blunder_wp"]:
                cur.nags.add(NAG_BLUNDER); counts["blunder"] += 1
            elif wp_loss >= t["mistake_wp"]:
                cur.nags.add(NAG_MISTAKE); counts["mistake"] += 1
            else:
                cur.nags.add(NAG_INACCURACY); counts["inaccuracy"] += 1
            cur.comment += f" (-{wp_loss:.0f}% win)"
            # Attach the engine's preferred line as a sibling variation.
            if best_pv and best_pv[0] != move:
                var = cur.parent.add_variation(best_pv[0])
                var.comment = f"[%eval {fmt_eval(cp_best, mate_best)}] engine"
                vb = board.copy(stack=False)
                vb.push(best_pv[0])
                for nxt in best_pv[1:6]:
                    if not vb.is_legal(nxt):
                        break
                    var = var.add_variation(nxt)
                    vb.push(nxt)

        board.push(move)

    engine.quit()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{args.game_id}.pgn"
    with open(out, "w", encoding="utf-8") as f:
        print(annotated, file=f, end="\n\n")

    print(f"my errors — blunders {counts['blunder']}, mistakes {counts['mistake']}, "
          f"inaccuracies {counts['inaccuracy']}")
    print(f"wrote {out.relative_to(ROOT)}")
    conn.close()


if __name__ == "__main__":
    main()
