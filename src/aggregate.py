"""Phase 5 — aggregation. Turns the move-level data into the answers actually asked for.

Usage (always via the venv):
    .venv/bin/python src/aggregate.py [--scope all|blitz|bullet|rapid] [--min-games N]

Everything here filters on `is_mine = 1` and `variant = 'standard'`. Rates, not raw
counts: raw counts only ever rank the openings played most.

Results are written to `agg_*` tables tagged with a `scope`, so Phase 8 can render any
slice without recomputing, and so blitz and bullet stay separable -- bullet is 45% of
this dataset and blunders ~18% more often, so an unscoped per-opening comparison would
largely be measuring which openings happened to be played fast.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, load_config  # noqa: E402

PIECE_CP = {"p": 100, "n": 300, "b": 300, "r": 500, "q": 900}

# Per-move centipawn loss is capped before averaging into ACPL. A missed mate scores
# 10000cp and would otherwise let a single move dominate a whole opening's average.
ACPL_CAP = 1000


def phase_of(epd: str, ply: int, book_exit_ply: int | None) -> str:
    """book / early / middlegame / endgame.

    Endgame is tested before `early` on purpose: a position that has reached an endgame
    by ply 20 is an endgame, not an opening. Endgame = no queens on the board, or total
    non-pawn material (both sides) <= 2000cp.
    """
    if book_exit_ply and ply <= book_exit_ply:
        return "book"
    board = epd.split(" ", 1)[0]
    non_pawn = 0
    queens = 0
    for ch in board:
        low = ch.lower()
        if low == "q":
            queens += 1
        if low in PIECE_CP and low != "p":
            non_pawn += PIECE_CP[low]
    if queens == 0 or non_pawn <= 2000:
        return "endgame"
    if ply <= 24:
        return "early"
    return "middlegame"


def ensure_phase_column(conn: sqlite3.Connection) -> None:
    cols = [r[1] for r in conn.execute("PRAGMA table_info(moves)")]
    if "phase" not in cols:
        conn.execute("ALTER TABLE moves ADD COLUMN phase TEXT")
        conn.commit()
    todo = conn.execute("SELECT COUNT(*) FROM moves WHERE phase IS NULL").fetchone()[0]
    if todo == 0:
        return
    print(f"computing phase for {todo:,} moves...")
    rows = conn.execute("""
        SELECT m.game_id, m.ply, m.epd_before, g.book_exit_ply
        FROM moves m JOIN games g USING (game_id) WHERE m.phase IS NULL
    """).fetchall()
    updates = [(phase_of(epd, ply, bex), gid, ply) for gid, ply, epd, bex in rows]
    for i in tqdm(range(0, len(updates), 5000), desc="phase"):
        conn.executemany("UPDATE moves SET phase=? WHERE game_id=? AND ply=?",
                         updates[i:i + 5000])
        conn.commit()


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS agg_family_color (
          scope TEXT, opening_family TEXT, my_color TEXT,
          games INTEGER, my_moves INTEGER, score_pct REAL, acpl REAL,
          blunders_per_100 REAL, mistakes_per_100 REAL, inaccuracies_per_100 REAL,
          mean_wp_loss REAL, low_confidence INTEGER,
          PRIMARY KEY (scope, opening_family, my_color));
        CREATE TABLE IF NOT EXISTS agg_family_color_phase (
          scope TEXT, opening_family TEXT, my_color TEXT, phase TEXT,
          my_moves INTEGER, acpl REAL, blunders_per_100 REAL, mean_wp_loss REAL,
          PRIMARY KEY (scope, opening_family, my_color, phase));
        CREATE TABLE IF NOT EXISTS agg_name_color (
          scope TEXT, opening_name TEXT, opening_family TEXT, my_color TEXT,
          games INTEGER, my_moves INTEGER, score_pct REAL, acpl REAL,
          blunders_per_100 REAL, low_confidence INTEGER,
          PRIMARY KEY (scope, opening_name, my_color));
        CREATE TABLE IF NOT EXISTS agg_repeated_positions (
          scope TEXT, epd_before TEXT, san TEXT, opening_family TEXT, my_color TEXT,
          n INTEGER, mean_wp_loss REAL, blunders INTEGER, example_game TEXT, example_ply INTEGER,
          PRIMARY KEY (scope, epd_before, san, my_color));
        CREATE TABLE IF NOT EXISTS agg_low_winrate_positions (
          scope TEXT, epd_before TEXT, san TEXT, opening_family TEXT, my_color TEXT,
          n INTEGER, score_pct REAL, mean_wp_loss REAL, example_game TEXT, example_ply INTEGER,
          PRIMARY KEY (scope, epd_before, san, my_color));
        CREATE TABLE IF NOT EXISTS agg_mistake_type (
          scope TEXT, mistake_type TEXT, my_color TEXT,
          n INTEGER, per_100_moves REAL,
          PRIMARY KEY (scope, mistake_type, my_color));

        -- src/serve.py's /api/repeats runs a correlated subquery over `moves` per problem
        -- position (WHERE epd_before=? AND is_mine=?) to compute its live score%. Without
        -- this index the planner drives that subquery off idx_moves_mine instead -- 50%
        -- selectivity on a 141k-row table, functionally a full scan per row -- which measured
        -- ~1s for 39 rows and degrades linearly as agg_repeated_positions grows. With it,
        -- the same query is ~0.007s.
        CREATE INDEX IF NOT EXISTS idx_moves_epd_mine ON moves(epd_before, is_mine);
    """)
    conn.commit()


def speed_clause(scope: str) -> tuple[str, list]:
    if scope == "all":
        return "", []
    return " AND g.speed = ? ", [scope]


def run_scope(conn: sqlite3.Connection, scope: str, min_games: int, weak_cfg: dict) -> None:
    sc, sp = speed_clause(scope)
    base = f"FROM moves m JOIN games g USING (game_id) WHERE m.is_mine=1 AND g.variant='standard' {sc}"

    for tbl in ("agg_family_color", "agg_family_color_phase", "agg_name_color",
                "agg_repeated_positions", "agg_low_winrate_positions", "agg_mistake_type"):
        conn.execute(f"DELETE FROM {tbl} WHERE scope=?", (scope,))

    # Per-game facts (games played, score%) come from `games`; per-move facts (ACPL, error
    # rates) come from `moves`. Mixing the two in one aggregate silently weights the score by
    # game length, so they are computed separately and joined on (family, colour).
    game_stats = {
        (fam, col): (n, pct)
        for fam, col, n, pct in conn.execute(f"""
            SELECT opening_family, my_color, COUNT(*),
              100.0*SUM(CASE WHEN result='win' THEN 1.0
                             WHEN result='draw' THEN 0.5 ELSE 0 END)/COUNT(*)
            FROM games g WHERE g.variant='standard' AND g.opening_family IS NOT NULL {sc}
            GROUP BY opening_family, my_color
        """, sp)
    }

    # 1 — (opening_family, my_color): the headline "Caro-Kann as White vs as Black".
    rows = conn.execute(f"""
        SELECT m.opening_family, g.my_color, COUNT(*),
          AVG(MIN(m.cp_loss, {ACPL_CAP})),
          100.0*SUM(CASE WHEN m.classification='blunder' THEN 1 ELSE 0 END)/COUNT(*),
          100.0*SUM(CASE WHEN m.classification='mistake' THEN 1 ELSE 0 END)/COUNT(*),
          100.0*SUM(CASE WHEN m.classification='inaccuracy' THEN 1 ELSE 0 END)/COUNT(*),
          AVG(m.wp_loss)
        {base} AND m.opening_family IS NOT NULL
        GROUP BY m.opening_family, g.my_color
    """, sp).fetchall()
    conn.executemany(
        "INSERT INTO agg_family_color VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [(scope, fam, col, game_stats.get((fam, col), (0, 0.0))[0], my_moves,
          game_stats.get((fam, col), (0, 0.0))[1], acpl, bl, mi, ina, mwp,
          1 if game_stats.get((fam, col), (0, 0.0))[0] < min_games else 0)
         for fam, col, my_moves, acpl, bl, mi, ina, mwp in rows],
    )

    # 2 — (opening_family, my_color, phase): prep vs. resulting middlegames.
    conn.execute(f"""
        INSERT INTO agg_family_color_phase
        SELECT ?, m.opening_family, g.my_color, m.phase,
          COUNT(*), AVG(MIN(m.cp_loss, {ACPL_CAP})),
          100.0*SUM(CASE WHEN m.classification='blunder' THEN 1 ELSE 0 END)/COUNT(*), AVG(m.wp_loss)
        {base} AND m.opening_family IS NOT NULL AND m.phase IS NOT NULL
        GROUP BY m.opening_family, g.my_color, m.phase
    """, [scope, *sp])

    # 3 — (opening_name, my_color): drill-down to the exact variation.
    name_stats = {
        (nm, col): (n, pct)
        for nm, col, n, pct in conn.execute(f"""
            SELECT opening_name, my_color, COUNT(*),
              100.0*SUM(CASE WHEN result='win' THEN 1.0
                             WHEN result='draw' THEN 0.5 ELSE 0 END)/COUNT(*)
            FROM games g WHERE g.variant='standard' AND g.opening_name IS NOT NULL {sc}
            GROUP BY opening_name, my_color
        """, sp)
    }
    rows = conn.execute(f"""
        SELECT g.opening_name, g.opening_family, g.my_color, COUNT(*),
          AVG(MIN(m.cp_loss, {ACPL_CAP})),
          100.0*SUM(CASE WHEN m.classification='blunder' THEN 1 ELSE 0 END)/COUNT(*)
        {base} AND g.opening_name IS NOT NULL
        GROUP BY g.opening_name, g.my_color
    """, sp).fetchall()
    conn.executemany(
        "INSERT INTO agg_name_color VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(scope, nm, fam, col, name_stats.get((nm, col), (0, 0.0))[0], my_moves,
          name_stats.get((nm, col), (0, 0.0))[1], acpl, bl,
          1 if name_stats.get((nm, col), (0, 0.0))[0] < min_games else 0)
         for nm, fam, col, my_moves, acpl, bl in rows],
    )

    # 4 — the same mistake in the same position across games. The ply floor matters:
    # without it the top rows are all book moves, where nobody blunders.
    conn.execute(f"""
        INSERT INTO agg_repeated_positions
        SELECT ?, m.epd_before, m.san, m.opening_family, g.my_color,
          COUNT(*), AVG(m.wp_loss), SUM(CASE WHEN m.classification='blunder' THEN 1 ELSE 0 END),
          MIN(m.game_id), MIN(m.ply)
        {base} AND m.ply >= 8 AND m.classification IS NOT NULL
        GROUP BY m.epd_before, m.san, g.my_color
        HAVING COUNT(*) >= 3
    """, [scope, *sp])

    # 4b — positions that are simply bad for me, whether or not any single move there was
    # ever classified as an error. No ply floor and no error requirement on purpose: a
    # position built from several small, individually unremarkable errors (or none at all --
    # the opponent just plays better from here) can still score 0% over 4 games, and that is
    # exactly what a "problem position" list should surface. Rows already caught by the
    # mistake-based agg_repeated_positions above are excluded so each position appears in
    # exactly one group.
    conn.execute(f"""
        INSERT INTO agg_low_winrate_positions
        SELECT ?, m.epd_before, m.san, m.opening_family, g.my_color,
          COUNT(*) n,
          100.0*SUM(CASE WHEN g.result='win' THEN 1.0
                         WHEN g.result='draw' THEN 0.5 ELSE 0 END)/COUNT(*) score_pct,
          AVG(m.wp_loss), MIN(m.game_id), MIN(m.ply)
        {base}
        GROUP BY m.epd_before, m.san, g.my_color
        HAVING COUNT(*) >= ?
          AND 100.0*SUM(CASE WHEN g.result='win' THEN 1.0
                             WHEN g.result='draw' THEN 0.5 ELSE 0 END)/COUNT(*) < ?
          AND NOT EXISTS (
            SELECT 1 FROM agg_repeated_positions rp
            WHERE rp.scope = ? AND rp.epd_before = m.epd_before
              AND rp.san = m.san AND rp.my_color = g.my_color)
    """, [scope, *sp, weak_cfg["min_occurrences"], weak_cfg["score_floor_pct"], scope])

    # 5 — structural weaknesses independent of opening.
    moves_by_color = dict(conn.execute(
        f"SELECT g.my_color, COUNT(*) {base} GROUP BY g.my_color", sp).fetchall())
    rows = conn.execute(f"""
        SELECT m.mistake_type, g.my_color, COUNT(*)
        {base} AND m.mistake_type IS NOT NULL
        GROUP BY m.mistake_type, g.my_color
    """, sp).fetchall()
    conn.executemany(
        "INSERT INTO agg_mistake_type VALUES (?,?,?,?,?)",
        [(scope, mt, col, n, 100.0 * n / moves_by_color.get(col, 1))
         for mt, col, n in rows],
    )
    conn.commit()


def report(conn: sqlite3.Connection, scope: str, min_games: int) -> None:
    print(f"\n{'='*78}\nSCOPE: {scope}\n{'='*78}")
    print(f"\n--- opening family x side (>= {min_games} games), worst blunder rate first ---")
    print(f"  {'games':>5} {'score%':>7} {'ACPL':>6} {'bl/100':>7} {'side':<6} family")
    for r in conn.execute("""
        SELECT games, score_pct, acpl, blunders_per_100, my_color, opening_family
        FROM agg_family_color WHERE scope=? AND low_confidence=0
        ORDER BY blunders_per_100 DESC LIMIT 15""", (scope,)):
        print(f"  {r[0]:5d} {r[1]:7.1f} {r[2]:6.0f} {r[3]:7.2f} {r[4]:<6} {r[5]}")

    print("\n--- phase breakdown for the 5 most-played family/side buckets ---")
    tops = conn.execute("""SELECT opening_family, my_color FROM agg_family_color
        WHERE scope=? ORDER BY games DESC LIMIT 5""", (scope,)).fetchall()
    for fam, col in tops:
        parts = []
        for ph in ("book", "early", "middlegame", "endgame"):
            row = conn.execute("""SELECT my_moves, blunders_per_100 FROM agg_family_color_phase
                WHERE scope=? AND opening_family=? AND my_color=? AND phase=?""",
                               (scope, fam, col, ph)).fetchone()
            parts.append(f"{ph[:3]} {row[1]:5.2f}" if row else f"{ph[:3]}     -")
        print(f"  {col:<6} {fam[:34]:<34} " + "  ".join(parts))

    print("\n--- same mistake, same position, 3+ times ---")
    for r in conn.execute("""
        SELECT n, san, my_color, mean_wp_loss, blunders, opening_family, example_game, example_ply
        FROM agg_repeated_positions WHERE scope=?
        ORDER BY n DESC, mean_wp_loss DESC LIMIT 12""", (scope,)):
        print(f"  {r[0]:2d}x {r[1]:<7} as {r[2]:<5} mean -{r[3]:4.1f}%  {r[4]} blunders  "
              f"{(r[5] or '')[:28]:<28} lichess.org/{r[6]}#{r[7]}")

    print("\n--- low win-rate positions (no error required), worst first ---")
    for r in conn.execute("""
        SELECT n, san, my_color, score_pct, opening_family, example_game, example_ply
        FROM agg_low_winrate_positions WHERE scope=?
        ORDER BY n DESC, score_pct ASC LIMIT 12""", (scope,)):
        print(f"  {r[0]:2d}x {r[1]:<7} as {r[2]:<5} score {r[3]:5.1f}%  "
              f"{(r[4] or '')[:28]:<28} lichess.org/{r[5]}#{r[6]}")

    print("\n--- mistake types ---")
    for r in conn.execute("""SELECT mistake_type, my_color, n, per_100_moves
        FROM agg_mistake_type WHERE scope=? ORDER BY n DESC LIMIT 12""", (scope,)):
        print(f"  {r[0]:16s} as {r[1]:<6} {r[2]:6,}  ({r[3]:.2f} per 100 moves)")


def main():
    ap = argparse.ArgumentParser(description="Aggregation (Phase 5).")
    ap.add_argument("--scope", default=None, help="all | blitz | bullet | rapid")
    ap.add_argument("--min-games", type=int, default=15)
    args = ap.parse_args()

    weak_cfg = load_config()["weak_positions"]

    conn = sqlite3.connect(DB_PATH, timeout=300)
    ensure_schema(conn)
    ensure_phase_column(conn)

    scopes = [args.scope] if args.scope else ["all", "blitz", "bullet"]
    for scope in scopes:
        run_scope(conn, scope, args.min_games, weak_cfg)
        report(conn, scope, args.min_games)
    conn.close()


if __name__ == "__main__":
    main()
