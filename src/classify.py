"""Phase 4 — classify every move's severity and, for the bad ones, what kind of mistake it was.

Usage (always via the venv):
    .venv/bin/python src/classify.py [--limit N]

Severity comes from the win% the move threw away, on Lichess's own scale
(inaccuracy >= 10, mistake >= 20, blunder >= 30). A second severity is recorded on the
raw centipawn scale, because near equality the win% curve is deliberately shallow and
would otherwise classify a decisive opening error as nothing at all -- see the
`[thresholds]` note in config.toml.

Mistake type is heuristic, via static exchange evaluation (SEE). python-chess 1.11.2
exposes no SEE, so the swap-off algorithm is implemented here.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import chess
import chess.pgn
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, ROOT, load_config  # noqa: E402

PIECE_VALUES = {
    chess.PAWN: 100, chess.KNIGHT: 300, chess.BISHOP: 300,
    chess.ROOK: 500, chess.QUEEN: 900, chess.KING: 10000,
}

HUNG_PIECE_CP = 300      # "opponent gains >= 3" from the plan
MISSED_MATERIAL_CP = 200  # "best move's SEE gain >= 2"


# ---------------------------------------------------------------- SEE

def _least_valuable_attacker(board: chess.Board, square: int, color: bool) -> int | None:
    best_sq, best_val = None, None
    for sq in board.attackers(color, square):
        piece = board.piece_at(sq)
        if piece is None:
            continue
        val = PIECE_VALUES[piece.piece_type]
        if best_val is None or val < best_val:
            best_sq, best_val = sq, val
    return best_sq


def _see_recurse(board: chess.Board, square: int, occupant_value: int) -> int:
    """Value of the side-to-move continuing the exchange on `square`."""
    frm = _least_valuable_attacker(board, square, board.turn)
    if frm is None:
        return 0
    piece = board.piece_at(frm)
    move = chess.Move(frm, square)
    if piece.piece_type == chess.PAWN and chess.square_rank(square) in (0, 7):
        move = chess.Move(frm, square, promotion=chess.QUEEN)
    if not board.is_legal(move):
        return 0  # pinned, or the king cannot legally recapture
    attacker_value = PIECE_VALUES[piece.piece_type]
    board.push(move)
    value = occupant_value - _see_recurse(board, square, attacker_value)
    board.pop()
    return max(0, value)  # the side to move may simply decline the capture


def see(board: chess.Board, move: chess.Move) -> int:
    """Static exchange evaluation of `move` in centipawns, from the mover's point of view."""
    if board.is_en_passant(move):
        captured_value = PIECE_VALUES[chess.PAWN]
    else:
        captured = board.piece_at(move.to_square)
        captured_value = PIECE_VALUES[captured.piece_type] if captured else 0
    attacker = board.piece_at(move.from_square)
    if attacker is None:
        return 0
    attacker_value = PIECE_VALUES[attacker.piece_type]

    board = board.copy(stack=False)
    board.push(move)
    return captured_value - _see_recurse(board, move.to_square, attacker_value)


def best_capture_see(board: chess.Board) -> int:
    """Best SEE available to the side to move, over all captures. 0 if none is favourable."""
    best = 0
    for move in board.legal_moves:
        if not board.is_capture(move):
            continue
        val = see(board, move)
        if val > best:
            best = val
    return best


def opponent_best_capture_see(board: chess.Board) -> int:
    """Best SEE the *opponent* could get if it were their turn (null-move probe)."""
    if board.is_check():
        return 0  # a null move is illegal in check; treat as no free material
    probe = board.copy(stack=False)
    probe.push(chess.Move.null())
    return best_capture_see(probe)


# ---------------------------------------------------------------- classification

def severity_wp(wp_loss: float, cfg: dict) -> str | None:
    t = cfg["thresholds"]
    if wp_loss >= t["blunder_wp"]:
        return "blunder"
    if wp_loss >= t["mistake_wp"]:
        return "mistake"
    if wp_loss >= t["inaccuracy_wp"]:
        return "inaccuracy"
    return None


def severity_cp(cp_loss: int, cfg: dict) -> str | None:
    t = cfg["thresholds"]
    if cp_loss >= t["blunder_cp"]:
        return "blunder"
    if cp_loss >= t["mistake_cp"]:
        return "mistake"
    if cp_loss >= t["inaccuracy_cp"]:
        return "inaccuracy"
    return None


def mover_mate(mate_white_pov: int | None, mover_is_white: bool) -> int | None:
    """Mate score from the mover's point of view (positive = mover is mating)."""
    if mate_white_pov is None:
        return None
    return mate_white_pov if mover_is_white else -mate_white_pov


def mistake_type(board: chess.Board, played: chess.Move, best: chess.Move | None,
                 m_before: int | None, m_after: int | None) -> str:
    """Heuristic label, in the priority order given in PLAN.md Phase 4."""
    # missed_mate — the best move mates, the played move doesn't.
    if m_before is not None and m_before > 0:
        if m_after is None or m_after <= 0:
            return "missed_mate"

    # allowed_mate — opponent has mate after the played move, and didn't before.
    if m_after is not None and m_after < 0:
        if m_before is None or m_before >= 0:
            return "allowed_mate"

    after = board.copy(stack=False)
    after.push(played)

    # hung_piece — opponent wins material by SEE that wasn't available before.
    opp_after = best_capture_see(after)
    opp_before = opponent_best_capture_see(board)
    if opp_after >= HUNG_PIECE_CP and opp_before < HUNG_PIECE_CP:
        return "hung_piece"

    if best is not None and best != played:
        best_see = see(board, best) if board.is_capture(best) else 0
        played_see = see(board, played) if board.is_capture(played) else 0
        # missed_material — the best move wins material and the played move ignores it.
        if best_see >= MISSED_MATERIAL_CP and played_see < MISSED_MATERIAL_CP:
            return "missed_material"
        # missed_tactic — the best line opens with a check the played move declines.
        if board.gives_check(best) and not board.gives_check(played):
            return "missed_tactic"

    return "positional"


# ---------------------------------------------------------------- driver

def main():
    ap = argparse.ArgumentParser(description="Classify moves (Phase 4).")
    ap.add_argument("--limit", type=int, default=None, help="Only N games, for a smoke test.")
    args = ap.parse_args()

    cfg = load_config()
    conn = sqlite3.connect(DB_PATH, timeout=120)

    cols = [r[1] for r in conn.execute("PRAGMA table_info(moves)")]
    if "cp_classification" not in cols:
        conn.execute("ALTER TABLE moves ADD COLUMN cp_classification TEXT")
        conn.commit()

    t = cfg["thresholds"]
    print("severity (win%): "
          f"inaccuracy>={t['inaccuracy_wp']} mistake>={t['mistake_wp']} blunder>={t['blunder_wp']}")
    conn.execute("UPDATE moves SET classification = CASE "
                 " WHEN wp_loss >= ? THEN 'blunder' WHEN wp_loss >= ? THEN 'mistake'"
                 " WHEN wp_loss >= ? THEN 'inaccuracy' ELSE NULL END",
                 (t["blunder_wp"], t["mistake_wp"], t["inaccuracy_wp"]))
    print("severity (cp)  : "
          f"inaccuracy>={t['inaccuracy_cp']} mistake>={t['mistake_cp']} blunder>={t['blunder_cp']}")
    conn.execute("UPDATE moves SET cp_classification = CASE "
                 " WHEN cp_loss >= ? THEN 'blunder' WHEN cp_loss >= ? THEN 'mistake'"
                 " WHEN cp_loss >= ? THEN 'inaccuracy' ELSE NULL END",
                 (t["blunder_cp"], t["mistake_cp"], t["inaccuracy_cp"]))
    conn.commit()

    # Only moves flagged on either scale need a mistake_type.
    rows = conn.execute("""
        SELECT DISTINCT m.game_id, g.pgn_path FROM moves m JOIN games g USING (game_id)
        WHERE m.classification IS NOT NULL OR m.cp_classification IS NOT NULL
        ORDER BY g.played_at
    """).fetchall()
    if args.limit:
        rows = rows[:args.limit]

    n_to_type = conn.execute(
        "SELECT COUNT(*) FROM moves WHERE classification IS NOT NULL OR cp_classification IS NOT NULL"
    ).fetchone()[0]
    print(f"labelling mistake_type on {n_to_type:,} moves across {len(rows)} games")

    updates: list[tuple] = []
    done = 0
    for game_id, pgn_path in tqdm(rows, desc="games"):
        wanted = {
            ply: (best_uci, mb, ma)
            for ply, best_uci, mb, ma in conn.execute(
                "SELECT ply, best_uci, mate_before, mate_after FROM moves"
                " WHERE game_id=? AND (classification IS NOT NULL OR cp_classification IS NOT NULL)",
                (game_id,),
            )
        }
        if not wanted:
            continue
        with open(ROOT / pgn_path, encoding="utf-8") as f:
            game = chess.pgn.read_game(f)
        if game is None:
            continue
        board = game.board()
        ply = 0
        for move in game.mainline_moves():
            ply += 1
            hit = wanted.get(ply)
            if hit is not None:
                best_uci, mb, ma = hit
                mover_is_white = board.turn == chess.WHITE
                best = None
                if best_uci:
                    try:
                        cand = chess.Move.from_uci(best_uci)
                        if board.is_legal(cand):
                            best = cand
                    except ValueError:
                        best = None
                label = mistake_type(
                    board, move, best,
                    mover_mate(mb, mover_is_white), mover_mate(ma, mover_is_white),
                )
                updates.append((label, game_id, ply))
            board.push(move)

        done += 1
        if len(updates) >= 2000:
            conn.executemany("UPDATE moves SET mistake_type=? WHERE game_id=? AND ply=?", updates)
            conn.commit()
            updates = []

    if updates:
        conn.executemany("UPDATE moves SET mistake_type=? WHERE game_id=? AND ply=?", updates)
    conn.commit()

    print("\nmistake_type distribution (my moves only):")
    for r in conn.execute("""
        SELECT mistake_type, COUNT(*) n FROM moves
        WHERE is_mine=1 AND mistake_type IS NOT NULL
        GROUP BY mistake_type ORDER BY n DESC
    """):
        print(f"  {r[0]:18s} {r[1]:7,}")
    conn.close()


if __name__ == "__main__":
    main()
