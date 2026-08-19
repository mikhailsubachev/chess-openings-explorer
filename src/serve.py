"""Phase 9 — local opening explorer over my own games, with the mistake data overlaid.

Usage (always via the venv):
    .venv/bin/python src/serve.py        # -> http://127.0.0.1:5000

Read-only against chess.db and bound to localhost. This is a viewer over the pipeline's
output, never a writer to it.

The overlay is the whole reason to build rather than borrow: an off-the-shelf explorer can
show frequency and score per move, but not *how badly you play* each one. Move legality and
SAN come from python-chess server-side, so the frontend stays a thin renderer.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import chess
from flask import Flask, jsonify, request, send_from_directory

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, ROOT  # noqa: E402
import liveeval  # noqa: E402

WEB_DIR = ROOT / "web"
app = Flask(__name__, static_folder=None)

FILTER_COLUMNS = {
    "speed": "g.speed", "tc": "g.time_control", "color": "g.my_color",
    "result": "g.result", "rated": "g.rated",
}


def connect() -> sqlite3.Connection:
    # Read-only: the explorer must never be able to mutate the analysis.
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def build_filters(args, skip: str | None = None) -> tuple[str, list]:
    """WHERE fragment for the current filter selection.

    `skip` omits one dimension, which is what makes the sidebar cascade: the valid values
    for "time control" are computed with every filter applied *except* time control itself.
    """
    clauses, params = ["g.variant = 'standard'"], []
    for key, col in FILTER_COLUMNS.items():
        val = args.get(key)
        if val and key != skip:
            clauses.append(f"{col} = ?")
            params.append(int(val) if key == "rated" else val)
    if args.get("opening") and skip != "opening":
        clauses.append("g.opening_family = ?")
        params.append(args["opening"])
    # A problem-position pattern: games where I actually played that move in that position.
    # The key is "<group>:<epd>|<san>" -- "mistake" additionally requires the move to have
    # been classified as an error; "lowwin" positions may have no classified error at all
    # (that's the point of that group), so the predicate must not be applied there.
    if args.get("repeat") and skip != "repeat":
        group, _, rest = args["repeat"].partition(":")
        epd, _, san = rest.rpartition("|")
        if epd and san:
            extra = " AND classification IS NOT NULL" if group == "mistake" else ""
            clauses.append(
                "g.game_id IN (SELECT game_id FROM moves WHERE epd_before = ? AND san = ?"
                f" AND is_mine = 1{extra})")
            params.extend([epd, san])
    for key, col, op in (("since", "g.played_at", ">="), ("until", "g.played_at", "<")):
        if args.get(key):
            clauses.append(f"{col} {op} ?")
            params.append(int(args[key]))
    return " AND ".join(clauses), params


@app.route("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.route("/<path:filename>")
def static_files(filename: str):
    return send_from_directory(WEB_DIR, filename)


def legal_moves_info(board: chess.Board) -> tuple[list[dict], bool, str | None]:
    """Every legal move from `board`, each with the EPD reached by playing it.

    This is the sole source of drag-and-drop legality on the frontend -- python-chess
    remains the only chess-rules authority in this app (see web/app.js's movesToDests).
    """
    legal = []
    for move in board.legal_moves:
        san = board.san(move)
        uci = move.uci()
        board.push(move)
        epd_after = board.epd()
        board.pop()
        legal.append({"uci": uci, "san": san, "epd_after": epd_after})
    over = board.is_game_over()
    outcome = board.result() if over else None
    return legal, over, outcome


@app.route("/api/position")
def api_position():
    """Node stats and one row per move played from this position, with the mistake overlay."""
    epd = request.args.get("epd")
    if not epd:
        return jsonify({"error": "epd required"}), 400
    where, params = build_filters(request.args)
    conn = connect()

    try:
        board = chess.Board(epd + " 0 1")
        turn = "white" if board.turn == chess.WHITE else "black"
    except ValueError:
        return jsonify({"error": "bad epd"}), 400
    legal, over, outcome = legal_moves_info(board)

    # ACPL is computed over *my moves in the games that went through this move*, not over
    # the single ply played here. The per-ply reading is useless at the top of the tree --
    # every first move scores ~3 ACPL -- and the question being asked is how the resulting
    # games go, not how good the move itself is. score_pct is cheap as a correlated
    # subquery because it scans `games` (2,250 rows); ACPL is not, because it would have to
    # scan `moves` (141k rows) the same way -- SQLite's planner drives that subquery off
    # idx_moves_mine (50% selectivity, functionally a full scan) instead of the small
    # game_id set, and a position near the top of the tree then takes minutes. A plain JOIN
    # lets the planner walk `here`'s (small) game list against the moves PK instead.
    rows = conn.execute(f"""
        WITH here AS (
            SELECT m.game_id, m.san, m.uci, m.is_mine
            FROM moves m JOIN games g USING (game_id)
            WHERE m.epd_before = ? AND {where}
        )
        SELECT h.san, h.uci,
               COUNT(DISTINCT h.game_id) n,
               COUNT(DISTINCT h.game_id) games,
               AVG(h.is_mine) mine_share,
               (SELECT 100.0*SUM(CASE WHEN g2.result='win' THEN 1.0
                                      WHEN g2.result='draw' THEN 0.5 ELSE 0 END)/COUNT(*)
                  FROM games g2 WHERE g2.game_id IN (
                      SELECT game_id FROM here h2 WHERE h2.san = h.san)) score_pct,
               AVG(MIN(mm.cp_loss, 1000)) acpl
        FROM here h
        JOIN moves mm ON mm.game_id = h.game_id AND mm.is_mine = 1
        GROUP BY h.san, h.uci
        ORDER BY n DESC
    """, [epd, *params]).fetchall()

    total = conn.execute(
        f"SELECT COUNT(DISTINCT m.game_id) FROM moves m JOIN games g USING (game_id) "
        f"WHERE m.epd_before = ? AND {where}", [epd, *params]).fetchone()[0]

    # Unfiltered count: how many of my games reach this position at all, ignoring the
    # sidebar filters. Lets the UI tell "no games matched the filters" apart from
    # "this position never occurred", which look identical from `total` alone.
    total_games_unfiltered = conn.execute(
        "SELECT COUNT(DISTINCT m.game_id) FROM moves m JOIN games g USING (game_id) "
        "WHERE m.epd_before = ? AND g.variant = 'standard'", (epd,)).fetchone()[0]

    opening = conn.execute(
        "SELECT eco, name, family FROM openings WHERE epd = ?", (epd,)).fetchone()

    # A findings badge, if any tracked pattern lives in this position.
    findings = conn.execute("""
        SELECT DISTINCT f.label, f.status, f.occurrences FROM findings f
        WHERE f.kind='repeated_position' AND f.scope_json LIKE ?
    """, (f'%{epd}%',)).fetchall()

    node = conn.execute(f"""
        SELECT COUNT(DISTINCT m.game_id) games,
               100.0*SUM(CASE WHEN g.result='win' THEN 1.0
                              WHEN g.result='draw' THEN 0.5 ELSE 0 END)/COUNT(*) score_pct
        FROM moves m JOIN games g USING (game_id)
        WHERE m.epd_before = ? AND {where}""", [epd, *params]).fetchone()

    conn.close()
    return jsonify({
        "epd": epd, "turn": turn, "total_games": total,
        "total_games_unfiltered": total_games_unfiltered,
        "legal": legal, "over": over, "outcome": outcome,
        "node": {"games": node["games"], "score_pct": node["score_pct"]},
        "opening": dict(opening) if opening else None,
        "findings": [dict(f) for f in findings],
        "moves": [{
            "san": r["san"], "uci": r["uci"], "n": r["n"], "games": r["games"],
            "is_mine": (r["mine_share"] or 0) >= 0.5,
            "score_pct": r["score_pct"], "acpl": r["acpl"],
        } for r in rows],
    })


@app.route("/api/legal")
def api_legal():
    """Legal moves from an arbitrary position, with no database access.

    Used by game-mode variations, which need fresh legality on every position reached but
    none of the tree/game statistics that /api/position also computes.
    """
    epd = request.args.get("epd")
    if not epd:
        return jsonify({"error": "epd required"}), 400
    try:
        board = chess.Board(epd + " 0 1")
        turn = "white" if board.turn == chess.WHITE else "black"
    except ValueError:
        return jsonify({"error": "bad epd"}), 400
    legal, over, outcome = legal_moves_info(board)
    return jsonify({"epd": epd, "turn": turn, "legal": legal, "over": over, "outcome": outcome})


@app.route("/api/eval")
def api_eval():
    """Live engine analysis of an arbitrary position (depth-20 multipv-3 by default).

    Backs both off-tree explorer positions and game-mode variations -- anywhere the played
    games and move_alternatives table have nothing stored, this fills in on demand.
    """
    epd = request.args.get("epd")
    if not epd:
        return jsonify({"error": "epd required"}), 400
    try:
        chess.Board(epd + " 0 1")
    except ValueError:
        return jsonify({"error": "bad epd"}), 400
    depth = min(int(request.args.get("depth", 20)), 30)
    multipv = min(int(request.args.get("multipv", 3)), 5)
    result = liveeval.analyse_epd(epd, depth=depth, multipv=multipv)
    return jsonify(result)


@app.route("/api/games")
def api_games():
    epd = request.args.get("epd")
    where, params = build_filters(request.args)
    conn = connect()
    rows = conn.execute(f"""
        SELECT DISTINCT g.game_id, g.my_color, g.result, g.speed, g.time_control,
               g.my_rating, g.opp_rating, g.opp_name, g.opening_name,
               date(g.played_at/1000,'unixepoch') played,
               m.ply, (d.game_id IS NOT NULL) is_disaster
        FROM moves m JOIN games g USING (game_id)
        LEFT JOIN disasters d ON d.game_id = g.game_id
        WHERE m.epd_before = ? AND {where}
        ORDER BY g.played_at DESC LIMIT 100
    """, [epd, *params]).fetchall()
    conn.close()
    return jsonify({"games": [dict(r) for r in rows]})


@app.route("/api/filters")
def api_filters():
    """Valid values for each sidebar control, given every *other* current selection.

    Cascading matters here: 'blitz' and '1+1' are each individually real, but no blitz game
    was ever played at 1+1, so offering the combination invites empty result sets.
    """
    conn = connect()
    out = {}
    for key, col in (("speed", "g.speed"), ("tc", "g.time_control"),
                     ("result", "g.result"), ("color", "g.my_color"),
                     ("opening", "g.opening_family")):
        where, params = build_filters(request.args, skip=key)
        out[key] = [r[0] for r in conn.execute(
            f"SELECT {col} FROM games g WHERE {where} AND {col} IS NOT NULL "
            f"GROUP BY {col} ORDER BY COUNT(*) DESC", params) if r[0]]
    conn.close()
    return jsonify(out)


def _position_label(n: int, family: str | None, color: str, san: str, score_pct: float) -> str:
    return f"{n}x - {family or 'unknown'} as {color} {san} ({score_pct:.0f}%)"


@app.route("/api/repeats")
def api_repeats():
    """Problem opening positions, in two groups:

    - "mistakes": the same move, in the same position, classified as an error 3+ times.
    - "low_winrate": any move played 2+ times in the same position whose games score
      under 45% -- catches positions like a repeated 0%-win-rate move that the engine
      never flagged as a mistake (no single move there was bad enough), but that I keep
      losing from anyway.
    """
    conn = connect()
    # agg_repeated_positions has no stored score_pct (it was built around mean_wp_loss),
    # so it's computed here the same way agg_low_winrate_positions stores it: score over
    # every game where I played this exact move in this exact position.
    mistakes = conn.execute("""
        SELECT r.epd_before, r.san, r.my_color, r.n, r.opening_family AS family,
               (SELECT 100.0*SUM(CASE WHEN g.result='win' THEN 1.0
                                      WHEN g.result='draw' THEN 0.5 ELSE 0 END)/COUNT(*)
                  FROM moves m JOIN games g USING (game_id)
                 WHERE m.epd_before = r.epd_before AND m.san = r.san
                   AND m.is_mine = 1 AND g.my_color = r.my_color
                   AND g.variant = 'standard') score_pct
        FROM agg_repeated_positions r
        WHERE r.scope = 'all'
        ORDER BY r.n DESC, score_pct ASC
        LIMIT 60
    """).fetchall()
    low_winrate = conn.execute("""
        SELECT r.epd_before, r.san, r.my_color, r.n, r.score_pct, r.opening_family AS family
        FROM agg_low_winrate_positions r
        WHERE r.scope = 'all'
        ORDER BY r.n DESC, r.score_pct ASC
        LIMIT 100
    """).fetchall()
    conn.close()

    def rows_to_json(rows, group):
        return [{
            "key": f"{group}:{r['epd_before']}|{r['san']}",
            "epd": r["epd_before"], "san": r["san"], "color": r["my_color"],
            "n": r["n"], "score_pct": r["score_pct"], "family": r["family"],
            "label": _position_label(r["n"], r["family"], r["my_color"], r["san"],
                                     r["score_pct"] or 0.0),
        } for r in rows]

    return jsonify({
        "mistakes": rows_to_json(mistakes, "mistake"),
        "low_winrate": rows_to_json(low_winrate, "lowwin"),
    })


@app.route("/api/game/<game_id>")
def api_game(game_id: str):
    """Every move of one game, with the position after each ply so it can be replayed."""
    conn = connect()
    g = conn.execute("""
        SELECT game_id, my_color, result, speed, time_control, my_rating, opp_rating,
               opp_name, opening_name, opening_family, book_exit_ply, status,
               date(played_at/1000,'unixepoch') played
        FROM games WHERE game_id = ?""", (game_id,)).fetchone()
    if not g:
        conn.close()
        return jsonify({"error": "unknown game"}), 404

    # cp_before / best_* describe the position *before* this ply: the eval under best play,
    # and the move the engine wanted. Stored by Phase 3, so nothing is re-analysed here.
    rows = conn.execute("""
        SELECT ply, move_number, mover, is_mine, san, uci, epd_before,
               cp_before, mate_before, cp_after, mate_after, wp_loss,
               classification, mistake_type,
               best_san, best_uci, verified, depth, in_book
        FROM moves WHERE game_id = ? ORDER BY ply""", (game_id,)).fetchall()

    # epd_after each ply == epd_before of the next; the final position is replayed here so
    # the last move can be shown on the board like any other.
    moves = []
    for i, r in enumerate(rows):
        nxt = rows[i + 1]["epd_before"] if i + 1 < len(rows) else None
        if nxt is None:
            board = chess.Board(r["epd_before"] + " 0 1")
            try:
                board.push(chess.Move.from_uci(r["uci"]))
                nxt = board.epd()
            except ValueError:
                nxt = r["epd_before"]
        d = dict(r)
        d["epd_after"] = nxt
        moves.append(d)

    # Engine alternatives, if a full-game analysis has been run for this game.
    alts: dict[int, list] = {}
    for r in conn.execute("""
        SELECT ply, rank, san, uci, cp, mate, depth FROM move_alternatives
        WHERE game_id = ? ORDER BY ply, rank""", (game_id,)):
        alts.setdefault(r["ply"], []).append(dict(r))
    for m in moves:
        m["alternatives"] = alts.get(m["ply"], [])

    conn.close()
    return jsonify({"game": dict(g), "moves": moves,
                    "analysed_plies": len(alts), "total_plies": len(moves)})


# Full-game analysis jobs, keyed by game id. The engine work runs in a subprocess so the
# Flask process keeps its read-only database handle and never blocks on it.
_jobs: dict[str, subprocess.Popen] = {}

# This app's focus is the opening, so "analyse" only ever covers the first 12 full moves --
# must match fullgame.py's own default and, critically, the status endpoint's ply cap below:
# if the two disagree, `done` can never reach `total` and the UI polls forever.
OPENING_MAX_PLY = 24


@app.route("/api/analyse/<game_id>", methods=["POST"])
def api_analyse(game_id: str):
    if not game_id.isalnum():
        return jsonify({"error": "bad game id"}), 400
    running = _jobs.get(game_id)
    if running and running.poll() is None:
        return jsonify({"status": "running"})
    depth = request.args.get("depth", "20")
    multipv = request.args.get("multipv", "3")
    _jobs[game_id] = subprocess.Popen(
        [str(ROOT / ".venv/bin/python"), str(ROOT / "src/fullgame.py"), game_id,
         "--depth", depth, "--multipv", multipv, "--workers", "8",
         "--max-ply", str(OPENING_MAX_PLY)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    return jsonify({"status": "started", "depth": int(depth), "multipv": int(multipv)})


@app.route("/api/analyse/<game_id>/status")
def api_analyse_status(game_id: str):
    if not game_id.isalnum():
        return jsonify({"error": "bad game id"}), 400
    conn = connect()
    total = conn.execute(
        "SELECT COUNT(*) FROM moves WHERE game_id=? AND ply <= ?",
        (game_id, OPENING_MAX_PLY)).fetchone()[0]
    try:
        done = conn.execute(
            "SELECT COUNT(DISTINCT ply) FROM move_alternatives WHERE game_id=? AND ply <= ?",
            (game_id, OPENING_MAX_PLY)).fetchone()[0]
    except sqlite3.OperationalError:
        done = 0          # table not created yet — no analysis has ever been run
    conn.close()
    proc = _jobs.get(game_id)
    if proc is None:
        status = "complete" if total and done >= total else "idle"
    elif proc.poll() is None:
        status = "running"
    else:
        status = "complete" if done >= total else "failed"
    return jsonify({"status": status, "done": done, "total": total})


@app.route("/api/deepdive/<game_id>", methods=["POST"])
def api_deepdive(game_id: str):
    if not game_id.isalnum():
        return jsonify({"error": "bad game id"}), 400
    out = ROOT / "reports" / "deepdive" / f"{game_id}.pgn"
    if not out.exists():
        proc = subprocess.run(
            [str(ROOT / ".venv/bin/python"), str(ROOT / "src/deepdive.py"),
             game_id, "--depth", "20", "--multipv", "1"],
            capture_output=True, text=True, timeout=900)
        if proc.returncode != 0:
            return jsonify({"error": proc.stderr[-500:] or "deepdive failed"}), 500
    return jsonify({"game_id": game_id, "pgn": out.read_text() if out.exists() else ""})


def main():
    ap = argparse.ArgumentParser(description="Opening explorer (Phase 9).")
    # 5000 is taken by macOS ControlCenter (AirPlay Receiver) on this machine.
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 5051)))
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    print(f"explorer on http://{args.host}:{args.port}  (read-only, localhost)")
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
