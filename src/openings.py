"""Phase 2 — build the opening database and tag every game with its opening family.

Usage (always via the venv):
    .venv/bin/python src/openings.py [--rebuild-book]

Two jobs, per PLAN.md "Phase 2 — Opening database":

1. Replay every row of the vendored lichess-org/chess-openings TSVs and build an
   EPD -> (eco, name) table. Fully offline, deterministic, and the same data Lichess
   names openings with, so our names match what the site shows.
2. For each game, walk its plies and keep the *last* ply whose EPD is in that table.
   That ply is `opening_ply`; its row supplies `eco` and `opening_name`. The family
   layer -- `opening_name.split(':')[0]` -- collapses e.g. Caro-Kann's 10 ECO codes and
   110 variation rows into the one bucket you actually think in.
"""
from __future__ import annotations

import argparse
import csv
import io
import sqlite3
import sys
from pathlib import Path

import chess
import chess.pgn
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "chess.db"
OPENINGS_DIR = ROOT / "data" / "openings"
TSV_FILES = ["a.tsv", "b.tsv", "c.tsv", "d.tsv", "e.tsv"]


def family_of(name: str) -> str:
    """'Caro-Kann Defense: Advance Variation, Short Variation' -> 'Caro-Kann Defense'."""
    return name.split(":")[0].strip()


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS openings (
          epd TEXT PRIMARY KEY,
          eco TEXT,
          name TEXT,
          family TEXT,
          ply INTEGER,          -- number of plies in this opening's defining line
          pgn TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_openings_family ON openings(family)")
    # Every position reachable along any book line, including intermediate positions that
    # are not themselves the terminal position of a named opening. The TSVs only name
    # terminal positions, so membership in `openings` alone is not "still in theory":
    # e.g. after 1.e4 d5 2.exd5 nothing is named, yet the game is squarely in book.
    conn.execute("CREATE TABLE IF NOT EXISTS opening_positions (epd TEXT PRIMARY KEY)")
    # `opening_ply` names the opening (tolerates transpositions); `book_exit_ply` is the
    # honest end of continuous theory and is what `in_book` must key off downstream.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(games)")]
    if "book_exit_ply" not in cols:
        conn.execute("ALTER TABLE games ADD COLUMN book_exit_ply INTEGER")
    conn.commit()


def build_book(conn: sqlite3.Connection) -> int:
    """Replay every TSV row into an EPD -> (eco, name) row. Returns rows written."""
    rows = []
    seen_epds: dict[str, tuple[str, str]] = {}
    prefix_epds: set[str] = set()
    collisions = 0

    for filename in TSV_FILES:
        path = OPENINGS_DIR / filename
        if not path.exists():
            sys.exit(f"Missing {path}. Download the chess-openings TSVs first.")
        with open(path, encoding="utf-8") as f:
            reader = csv.DictReader(f, delimiter="\t")
            for row in reader:
                eco, name, pgn_text = row["eco"], row["name"], row["pgn"]
                board = chess.Board()
                game = chess.pgn.read_game(io.StringIO(pgn_text))
                if game is None:
                    print(f"  ! unparseable pgn for {eco} {name}", file=sys.stderr)
                    continue
                ply = 0
                for move in game.mainline_moves():
                    board.push(move)
                    ply += 1
                    prefix_epds.add(board.epd())
                epd = board.epd()
                if epd in seen_epds:
                    # Transpositions: two named lines reaching the same position.
                    # Keep the first (shorter/earlier-sorted) name, matching Lichess.
                    collisions += 1
                    continue
                seen_epds[epd] = (eco, name)
                rows.append((epd, eco, name, family_of(name), ply, pgn_text))

    conn.execute("DELETE FROM openings")
    conn.executemany(
        "INSERT INTO openings (epd, eco, name, family, ply, pgn) VALUES (?,?,?,?,?,?)", rows
    )
    conn.execute("DELETE FROM opening_positions")
    conn.executemany(
        "INSERT INTO opening_positions (epd) VALUES (?)", [(e,) for e in prefix_epds]
    )
    conn.commit()
    print(f"Book built: {len(rows)} named positions "
          f"({collisions} transposition collisions skipped), "
          f"{len(prefix_epds)} total in-theory positions")
    return len(rows)


def load_book(conn: sqlite3.Connection) -> dict[str, tuple[str, str, str]]:
    return {
        epd: (eco, name, family)
        for epd, eco, name, family in conn.execute("SELECT epd, eco, name, family FROM openings")
    }


def classify_game(pgn_path: Path, book: dict, in_theory: set[str]):
    """Return (eco, name, family, name_ply, book_exit_ply), or None if nothing matched.

    These are two different questions, and conflating them into a single `opening_ply`
    gets one of them wrong:

    `name_ply` / the name -- the deepest *named* position the game ever reached, scanning
    the whole opening. This is what the opening "is", and it tolerates transpositions: a
    game can reach a named position by a move order the TSV doesn't record, and it is
    still that opening. Matching Lichess's own naming requires allowing this.

    `book_exit_ply` -- the last ply up to which the game was *continuously* in theory,
    i.e. the largest P where every ply 1..P is a prefix of some book line. This is the
    honest book boundary and the one Phase 3 onward needs for
    `in_book = ply <= book_exit_ply`: it marks where preparation actually ran out. A game
    that leaves theory at ply 5 and transposes back at ply 11 left book at 5, whatever it
    ends up being called.

    Note the prefix set, not the named set, defines "in theory" -- the TSVs name only the
    terminal position of each line, so after 1.e4 d5 2.exd5 nothing is named even though
    the game is squarely in book.
    """
    with open(pgn_path, encoding="utf-8") as f:
        game = chess.pgn.read_game(f)
    if game is None:
        return None

    board = game.board()
    best = None
    book_exit_ply = 0
    still_contiguous = True
    ply = 0
    for move in game.mainline_moves():
        board.push(move)
        ply += 1
        epd = board.epd()
        if still_contiguous:
            if epd in in_theory:
                book_exit_ply = ply
            else:
                still_contiguous = False
        hit = book.get(epd)
        if hit:
            best = (hit[0], hit[1], hit[2], ply)
        if ply > 40:  # openings never run this deep
            break

    if best is None:
        return None
    return (*best, book_exit_ply)


def main():
    parser = argparse.ArgumentParser(description="Build opening book and tag games (Phase 2).")
    parser.add_argument("--rebuild-book", action="store_true",
                        help="Rebuild the EPD table even if it already has rows.")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    ensure_schema(conn)

    existing = conn.execute("SELECT COUNT(*) FROM openings").fetchone()[0]
    if existing == 0 or args.rebuild_book:
        build_book(conn)
    else:
        print(f"Book already built ({existing} positions). Use --rebuild-book to redo.")

    book = load_book(conn)
    in_theory = {epd for (epd,) in conn.execute("SELECT epd FROM opening_positions")}

    games = conn.execute(
        "SELECT game_id, pgn_path FROM games WHERE variant = 'standard' ORDER BY played_at"
    ).fetchall()
    print(f"Tagging {len(games)} standard games...")

    tagged = 0
    untagged = 0
    for game_id, pgn_path in tqdm(games, desc="games"):
        result = classify_game(ROOT / pgn_path, book, in_theory)
        if result is None:
            untagged += 1
            continue
        eco, name, family, name_ply, book_exit_ply = result
        conn.execute(
            "UPDATE games SET eco=?, opening_name=?, opening_family=?, opening_ply=?, "
            "book_exit_ply=? WHERE game_id=?",
            (eco, name, family, name_ply, book_exit_ply, game_id),
        )
        tagged += 1
    conn.commit()

    print(f"\nTagged {tagged} game(s); {untagged} had no book position.")
    n_families = conn.execute(
        "SELECT COUNT(DISTINCT opening_family) FROM games WHERE opening_family IS NOT NULL"
    ).fetchone()[0]
    print(f"{n_families} distinct opening families present.")
    conn.close()


if __name__ == "__main__":
    main()
