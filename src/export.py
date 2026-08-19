"""Phase 8 — export filtered PGN subfolder trees on demand.

Usage (always via the venv):
    .venv/bin/python src/export.py --speed blitz --tc 3+2 --color black --result loss \
        --opening "Caro-Kann Defense"

Games live in `data/pgn/` sharded by id and in `chess.db`; folder trees are generated
here rather than being the primary store, because one game belongs to many slices
(blitz *and* 3+2 *and* Black *and* loss) and a folder tree can only express one.
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, ROOT  # noqa: E402

EXPORT_DIR = ROOT / "data" / "exports"


def slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


def main():
    ap = argparse.ArgumentParser(description="Export filtered PGN sets (Phase 8).")
    ap.add_argument("--speed")
    ap.add_argument("--tc", help="time control, e.g. 3+2")
    ap.add_argument("--color", choices=["white", "black"])
    ap.add_argument("--result", choices=["win", "loss", "draw"])
    ap.add_argument("--opening", help="opening family, e.g. 'Caro-Kann Defense'")
    ap.add_argument("--disasters-only", action="store_true")
    ap.add_argument("--name", help="override output folder name")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    where, params, parts = ["g.variant='standard'"], [], []
    for col, val, label in (("speed", args.speed, args.speed),
                            ("time_control", args.tc, args.tc),
                            ("my_color", args.color, args.color),
                            ("result", args.result, args.result),
                            ("opening_family", args.opening, args.opening)):
        if val:
            where.append(f"g.{col} = ?")
            params.append(val)
            parts.append(slug(label))
    join = ""
    if args.disasters_only:
        join = " JOIN disasters d ON d.game_id = g.game_id "
        parts.append("disasters")

    if not parts:
        sys.exit("Refusing to export the entire database — pass at least one filter.")

    conn = sqlite3.connect(DB_PATH, timeout=120)
    rows = conn.execute(
        f"SELECT g.game_id, g.pgn_path FROM games g {join} WHERE {' AND '.join(where)} "
        f"ORDER BY g.played_at", params).fetchall()

    name = args.name or "_".join(parts)
    dest = EXPORT_DIR / name
    print(f"{len(rows)} game(s) match -> {dest.relative_to(ROOT)}")
    if args.dry_run:
        return
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)

    n = 0
    for game_id, pgn_path in rows:
        src = ROOT / pgn_path
        if src.exists():
            shutil.copyfile(src, dest / f"{game_id}.pgn")
            n += 1
    # One combined file too — most GUIs import a multi-game PGN in a single step.
    with open(dest / f"_all_{name}.pgn", "w", encoding="utf-8") as out:
        for game_id, pgn_path in rows:
            src = ROOT / pgn_path
            if src.exists():
                out.write(src.read_text().strip() + "\n\n")
    print(f"wrote {n} PGN file(s) + combined _all_{name}.pgn")
    conn.close()


if __name__ == "__main__":
    main()
