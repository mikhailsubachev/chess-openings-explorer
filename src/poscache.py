"""Engine results cached by *position*, shared by every analysis path in the app.

The pipeline used to key engine work by (game_id, ply), which meant the same opening
position was re-searched once per game that reached it -- 2,250 games share a great many
of their first two dozen positions. Keying by EPD instead makes the second game through a
line free.

Lives in data/live_eval.db, not chess.db: src/serve.py holds a read-only handle on chess.db
and must keep it, so the one database the web process writes to has to be a different file.

A lookup is satisfied by any entry that is *at least as good* as the request -- searched
deeper, or with more lines -- so a depth-20 multipv-3 result answers a depth-18 multipv-1
question. Exact-match-only lookups were why fullgame.py's depth-18 runs and the explorer's
depth-20 live evals never shared a single position.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT  # noqa: E402

CACHE_PATH = ROOT / "data" / "live_eval.db"


def connect() -> sqlite3.Connection:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CACHE_PATH, timeout=30)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS position_eval (
          epd TEXT, depth INTEGER, multipv INTEGER, rank INTEGER,
          san TEXT, uci TEXT, cp INTEGER, mate INTEGER, analysed_at INTEGER,
          PRIMARY KEY (epd, depth, multipv, rank)
        )""")
    # The lookup below scans by epd first, then picks the best (depth, multipv) for it.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pe_epd ON position_eval(epd, depth, multipv)")
    return conn


def lookup(epd: str, depth: int, multipv: int,
           conn: sqlite3.Connection | None = None) -> list[dict] | None:
    """Top-`multipv` moves for `epd` from the best stored entry that meets the request.

    Returns None when nothing stored qualifies. Ranks are renumbered 1..multipv so a
    truncated wider entry looks exactly like one analysed at this multipv.
    """
    own = conn is None
    conn = conn or connect()
    try:
        best = conn.execute(
            "SELECT depth, multipv FROM position_eval "
            "WHERE epd=? AND depth>=? AND multipv>=? "
            "ORDER BY depth DESC, multipv DESC LIMIT 1",
            (epd, depth, multipv)).fetchone()
        if best is None:
            return None
        rows = conn.execute(
            "SELECT rank, san, uci, cp, mate FROM position_eval "
            "WHERE epd=? AND depth=? AND multipv=? ORDER BY rank LIMIT ?",
            (epd, best[0], best[1], multipv)).fetchall()
        if not rows:
            return None
        return [{"rank": i, "san": r[1], "uci": r[2], "cp": r[3], "mate": r[4]}
                for i, r in enumerate(rows, 1)]
    finally:
        if own:
            conn.close()


def store(epd: str, depth: int, multipv: int, moves: list[dict],
          conn: sqlite3.Connection | None = None) -> None:
    """Persist one position's engine lines. `moves` items need rank/san/uci/cp/mate."""
    if not moves:
        return
    own = conn is None
    conn = conn or connect()
    try:
        now = int(time.time())
        conn.executemany(
            "INSERT OR REPLACE INTO position_eval "
            "(epd, depth, multipv, rank, san, uci, cp, mate, analysed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [(epd, depth, multipv, m["rank"], m["san"], m["uci"], m["cp"], m["mate"], now)
             for m in moves])
        conn.commit()
    finally:
        if own:
            conn.close()
