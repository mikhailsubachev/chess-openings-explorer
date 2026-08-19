"""Phase 6 — disasters: where I got completely destroyed in my favourite openings.

Usage (always via the venv):
    .venv/bin/python src/disasters.py [--scope all|blitz|bullet] [--top-n 10]

"Favourite" is the top N (opening_family, my_color) buckets by game count. "Destroyed"
is any of the three criteria from PLAN.md, all from my point of view.

Note on win% orientation: `moves.wp_before/wp_after` are stored from the *mover's* point
of view, so they flip sign every ply and cannot be read as "how I stood". This module
derives my own win% from `cp_after`, which is stored consistently in White's POV.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, win_pct  # noqa: E402

# Criteria thresholds (PLAN.md Phase 6).
WP_FLOOR = 15          # "wp <= 15 by ply 30"
FLOOR_BY_PLY = 30
QUICK_LOSS_MOVES = 25  # "lost in <= 25 moves"
BOOK_EXIT_WINDOW = 10  # "within 10 plies of leaving book"
BOOK_EXIT_DROP = 35    # "wp fell >= 35 ... and never recovered above 35"


def my_wp(cp_white_pov: int, my_color: str) -> float:
    """Win% from *my* point of view, from a White-POV centipawn score."""
    wp = win_pct(cp_white_pov)
    return wp if my_color == "white" else 100.0 - wp


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS disasters (
          game_id TEXT PRIMARY KEY, opening_family TEXT, my_color TEXT, speed TEXT,
          result TEXT, total_plies INTEGER, my_rating INTEGER, opp_rating INTEGER,
          reasons TEXT,
          collapse_ply INTEGER, collapse_san TEXT, collapse_wp_loss REAL,
          wp_at_book_exit REAL, min_wp_by_ply30 REAL, final_wp REAL,
          collapse_in_book INTEGER, collapse_near_book_exit INTEGER,
          opp_within_50 INTEGER);
        CREATE TABLE IF NOT EXISTS agg_disasters (
          scope TEXT, opening_family TEXT, my_color TEXT,
          games INTEGER, disasters INTEGER, disaster_rate REAL, loss_rate REAL,
          modal_collapse_ply INTEGER, modal_move TEXT,
          in_book_share REAL, near_exit_share REAL, vs_similar_rating INTEGER,
          PRIMARY KEY (scope, opening_family, my_color));
    """)
    conn.commit()


def classify_game(g: dict, moves: list[tuple]) -> dict | None:
    """Decide whether one game was a disaster. `moves` is [(ply, is_mine, san, cp_after, wp_loss)]."""
    if not moves:
        return None
    color = g["my_color"]
    book_exit = g["book_exit_ply"] or 0

    wp_series = [(ply, my_wp(cp, color)) for ply, _, _, cp, _ in moves if cp is not None]
    if not wp_series:
        return None

    reasons = []

    # A game that was won was not a disaster, whatever the graph did in between. Without
    # this, a game recovered from 12% and won gets filed as "destroyed", which is wrong.
    lost_or_drawn = g["result"] != "win"

    # 1 — collapsed to a lost position by move 15 *and stayed there*.
    # The recovery test is essential: in blitz the eval swings hard, and a momentary dip
    # to 9% at ply 8 that is back at 60% by ply 30 is a wild game, not a collapse.
    early = [w for ply, w in wp_series if ply <= FLOOR_BY_PLY]
    min_wp_30 = min(early) if early else None
    if lost_or_drawn and min_wp_30 is not None and min_wp_30 <= WP_FLOOR:
        first_bad = next(ply for ply, w in wp_series if ply <= FLOOR_BY_PLY and w <= WP_FLOOR)
        after = [w for ply, w in wp_series if ply > first_bad]
        if not after or max(after) <= BOOK_EXIT_DROP:
            reasons.append("floor_by_ply30")

    # 2 — lost outright in 25 moves or fewer.
    if g["result"] == "loss" and g["total_plies"] <= QUICK_LOSS_MOVES * 2:
        reasons.append("quick_loss")

    # 3 — fell apart on leaving theory and never came back.
    wp_at_exit = None
    if book_exit and lost_or_drawn:
        at_exit = [w for ply, w in wp_series if ply == book_exit]
        if at_exit:
            wp_at_exit = at_exit[0]
            window = [(ply, w) for ply, w in wp_series
                      if book_exit < ply <= book_exit + BOOK_EXIT_WINDOW]
            if window:
                worst = min(w for _, w in window)
                if wp_at_exit - worst >= BOOK_EXIT_DROP:
                    # Recovery is measured from the ply the drop happened, not from book
                    # exit. Measuring from book exit counts the still-healthy plies before
                    # the collapse as "recovery", which suppresses the criterion entirely.
                    drop_ply = min(ply for ply, w in window if wp_at_exit - w >= BOOK_EXIT_DROP)
                    after = [w for ply, w in wp_series if ply > drop_ply]
                    if not after or max(after) <= BOOK_EXIT_DROP:
                        reasons.append("book_exit_collapse")

    if not reasons:
        return None

    # The collapse is my worst move *inside the window that decided the game* -- up to the
    # ply where the position first became lost. Taking the worst move anywhere in the game
    # instead puts the "collapse" at ply 72 of a game that was already lost by ply 30,
    # which makes the modal-collapse-ply statistic meaningless.
    first_lost = next((ply for ply, w in wp_series if w <= WP_FLOOR), None)
    window_end = first_lost if first_lost is not None else max(ply for ply, _ in wp_series)
    mine = [(ply, san, wl) for ply, is_mine, san, _, wl in moves
            if is_mine and wl is not None and ply <= window_end]
    if not mine:
        mine = [(ply, san, wl) for ply, is_mine, san, _, wl in moves if is_mine and wl is not None]
    if not mine:
        return None
    collapse_ply, collapse_san, collapse_loss = max(mine, key=lambda r: r[2])

    return {
        "game_id": g["game_id"], "opening_family": g["opening_family"],
        "my_color": color, "speed": g["speed"], "result": g["result"],
        "total_plies": g["total_plies"], "my_rating": g["my_rating"],
        "opp_rating": g["opp_rating"], "reasons": ",".join(reasons),
        "collapse_ply": collapse_ply, "collapse_san": collapse_san,
        "collapse_wp_loss": collapse_loss,
        "wp_at_book_exit": wp_at_exit, "min_wp_by_ply30": min_wp_30,
        "final_wp": wp_series[-1][1],
        "collapse_in_book": 1 if book_exit and collapse_ply <= book_exit else 0,
        "collapse_near_book_exit": 1 if book_exit and book_exit < collapse_ply <= book_exit + BOOK_EXIT_WINDOW else 0,
        "opp_within_50": 1 if (g["opp_rating"] or 0) <= (g["my_rating"] or 0) + 50 else 0,
    }


def find_disasters(conn: sqlite3.Connection) -> int:
    games = conn.execute("""
        SELECT game_id, opening_family, my_color, speed, result, total_plies,
               my_rating, opp_rating, book_exit_ply
        FROM games WHERE variant='standard' AND opening_family IS NOT NULL
    """).fetchall()
    cols = ["game_id", "opening_family", "my_color", "speed", "result", "total_plies",
            "my_rating", "opp_rating", "book_exit_ply"]

    by_game: dict[str, list] = {}
    for row in conn.execute(
            "SELECT game_id, ply, is_mine, san, cp_after, wp_loss FROM moves ORDER BY game_id, ply"):
        by_game.setdefault(row[0], []).append(row[1:])

    conn.execute("DELETE FROM disasters")
    found = []
    for row in games:
        g = dict(zip(cols, row))
        d = classify_game(g, by_game.get(g["game_id"], []))
        if d:
            found.append(d)

    conn.executemany("""
        INSERT INTO disasters VALUES (:game_id,:opening_family,:my_color,:speed,:result,
          :total_plies,:my_rating,:opp_rating,:reasons,:collapse_ply,:collapse_san,
          :collapse_wp_loss,:wp_at_book_exit,:min_wp_by_ply30,:final_wp,
          :collapse_in_book,:collapse_near_book_exit,:opp_within_50)
    """, found)
    conn.commit()
    return len(found)


def aggregate(conn: sqlite3.Connection, scope: str, top_n: int) -> list[tuple]:
    sc, sp = ("", []) if scope == "all" else (" AND speed = ? ", [scope])

    favourites = conn.execute(f"""
        SELECT opening_family, my_color, COUNT(*) n FROM games
        WHERE variant='standard' AND opening_family IS NOT NULL {sc}
        GROUP BY opening_family, my_color ORDER BY n DESC LIMIT ?
    """, [*sp, top_n]).fetchall()

    conn.execute("DELETE FROM agg_disasters WHERE scope=?", (scope,))
    out = []
    for fam, color, n_games in favourites:
        losses = conn.execute(f"""SELECT COUNT(*) FROM games WHERE variant='standard'
            AND opening_family=? AND my_color=? AND result='loss' {sc}""",
                              [fam, color, *sp]).fetchone()[0]
        ds = conn.execute(f"""SELECT collapse_ply, collapse_san, collapse_in_book,
              collapse_near_book_exit, opp_within_50 FROM disasters
            WHERE opening_family=? AND my_color=? {sc}""", [fam, color, *sp]).fetchall()
        n_d = len(ds)
        modal_ply, modal_move = None, None
        if ds:
            modal_ply = Counter(d[0] for d in ds).most_common(1)[0][0]
            at_ply = [d[1] for d in ds if d[0] == modal_ply]
            modal_move = Counter(at_ply).most_common(1)[0][0] if at_ply else None
        row = (scope, fam, color, n_games, n_d,
               100.0 * n_d / n_games if n_games else 0.0,
               100.0 * losses / n_games if n_games else 0.0,
               modal_ply, modal_move,
               100.0 * sum(d[2] for d in ds) / n_d if n_d else 0.0,
               100.0 * sum(d[3] for d in ds) / n_d if n_d else 0.0,
               sum(d[4] for d in ds))
        out.append(row)
    conn.executemany("INSERT INTO agg_disasters VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", out)
    conn.commit()
    return out


def report(conn: sqlite3.Connection, scope: str) -> None:
    print(f"\n{'='*100}\nDISASTERS — scope: {scope}\n{'='*100}")
    print(f"  {'games':>5} {'dis':>4} {'dis%':>6} {'loss%':>6} {'ply':>4} {'move':<6} "
          f"{'nearExit%':>9} {'vs<=+50':>7}  side   family")
    for r in conn.execute("""SELECT games,disasters,disaster_rate,loss_rate,modal_collapse_ply,
            modal_move,near_exit_share,vs_similar_rating,my_color,opening_family
        FROM agg_disasters WHERE scope=? ORDER BY disaster_rate DESC""", (scope,)):
        print(f"  {r[0]:5d} {r[1]:4d} {r[2]:6.1f} {r[3]:6.1f} {r[4] or 0:4d} {(r[5] or '-'):<6} "
              f"{r[6]:9.0f} {r[7]:7d}  {r[8]:<6} {r[9]}")

    print("\n  worst 5 disasters (biggest single collapse):")
    for r in conn.execute("""SELECT game_id,my_color,opening_family,collapse_ply,collapse_san,
            collapse_wp_loss,reasons,opp_rating,my_rating,speed FROM disasters
        ORDER BY collapse_wp_loss DESC LIMIT 5"""):
        print(f"    https://lichess.org/{r[0]}/{r[1]}#{r[3]}  {r[4]:<6} -{r[5]:4.0f}%  "
              f"{r[2][:26]:<26} {r[9]:6} me {r[8]} vs {r[7]}  [{r[6]}]")


def main():
    ap = argparse.ArgumentParser(description="Disasters (Phase 6).")
    ap.add_argument("--scope", default=None)
    ap.add_argument("--top-n", type=int, default=10)
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH, timeout=300)
    ensure_schema(conn)
    n = find_disasters(conn)
    total = conn.execute("SELECT COUNT(*) FROM games WHERE variant='standard'").fetchone()[0]
    print(f"disasters found: {n:,} of {total:,} standard games ({100*n/total:.1f}%)")
    for scope in ([args.scope] if args.scope else ["all", "blitz", "bullet"]):
        aggregate(conn, scope, args.top_n)
        report(conn, scope)
    conn.close()


if __name__ == "__main__":
    main()
