"""Phase 7 — repeat runs and regression: do newer games still show the mistakes found before?

Usage (always via the venv):
    .venv/bin/python src/regression.py [--baseline-days 90] [--min-recent N]

Resume logic is not regression tracking. This module identifies *patterns* with keys that
are stable across runs, then asks whether each pattern still shows up in games played
after a cutoff.

The comparison is a date split rather than a run-to-run diff. A run-to-run diff only says
something once two runs are separated by new games; a date split answers the same question
from the data already on disk, and behaves identically once repeat runs exist -- the cutoff
just moves to the previous run's timestamp.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH  # noqa: E402

# A "resolved" verdict backed by 3 games is much weaker than one backed by 60, so every
# row carries its sample size and anything under this is reported as insufficient data.
DEFAULT_MIN_RECENT = 20


def pattern_key(kind: str, family: str | None, color: str | None,
                scope: str | None, mistake_type: str | None) -> str:
    """SHA-1 over the canonical scope tuple. Stable across runs -- that is what makes
    'the same mistake' identifiable months later."""
    canon = "|".join([kind, family or "", color or "", scope or "", mistake_type or ""])
    return hashlib.sha1(canon.encode()).hexdigest()


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS findings (
          pattern_key TEXT PRIMARY KEY, kind TEXT,
          opening_family TEXT, my_color TEXT, scope_json TEXT, label TEXT,
          first_seen_run INTEGER, last_seen_run INTEGER,
          first_seen_at INTEGER, last_seen_at INTEGER,
          occurrences INTEGER, severity REAL, status TEXT);
        CREATE TABLE IF NOT EXISTS finding_hits (
          pattern_key TEXT, game_id TEXT, ply INTEGER,
          run_id INTEGER, played_at INTEGER,
          PRIMARY KEY (pattern_key, game_id, ply));
        CREATE INDEX IF NOT EXISTS idx_hits_key ON finding_hits(pattern_key);
    """)
    conn.commit()


def current_run_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(run_id) FROM runs").fetchone()
    return row[0] or 0


# ---------------------------------------------------------------- pattern discovery

def discover(conn: sqlite3.Connection) -> list[dict]:
    """Every pattern worth tracking, with its individual hits (game_id, ply, played_at)."""
    out: list[dict] = []

    # 1 — repeated position mistakes: the same move, in the same position, 3+ times.
    rows = conn.execute("""
        SELECT m.epd_before, m.san, g.my_color, m.opening_family,
               COUNT(*) n, AVG(m.wp_loss) sev
        FROM moves m JOIN games g USING (game_id)
        WHERE m.is_mine=1 AND g.variant='standard' AND m.ply >= 8
          AND m.classification IS NOT NULL
        GROUP BY m.epd_before, m.san, g.my_color
        HAVING COUNT(*) >= 3
    """).fetchall()
    for epd, san, color, family, n, sev in rows:
        key = pattern_key("repeated_position", family, color, f"{epd}|{san}", None)
        hits = conn.execute("""
            SELECT m.game_id, m.ply, g.played_at FROM moves m JOIN games g USING (game_id)
            WHERE m.is_mine=1 AND m.epd_before=? AND m.san=? AND g.my_color=?
              AND m.ply>=8 AND m.classification IS NOT NULL
        """, (epd, san, color)).fetchall()
        out.append({
            "pattern_key": key, "kind": "repeated_position",
            "opening_family": family, "my_color": color,
            "scope_json": json.dumps({"epd": epd, "san": san}),
            "label": f"plays {san} as {color} in {family or 'unknown'}",
            "severity": sev, "hits": hits,
            # Denominator: games that actually reached this position at all.
            "denominator_sql": ("SELECT COUNT(DISTINCT m.game_id) FROM moves m "
                                "JOIN games g USING (game_id) WHERE m.epd_before=? "
                                "AND g.my_color=? AND g.variant='standard'"),
            "denominator_args": (epd, color),
        })

    # 2 — opening/phase weakness: blunders concentrated in one phase of one opening.
    rows = conn.execute("""
        SELECT m.opening_family, g.my_color, m.phase, COUNT(*) n,
               100.0*SUM(CASE WHEN m.classification='blunder' THEN 1 ELSE 0 END)/COUNT(*) rate
        FROM moves m JOIN games g USING (game_id)
        WHERE m.is_mine=1 AND g.variant='standard' AND m.opening_family IS NOT NULL
          AND m.phase IS NOT NULL
        GROUP BY m.opening_family, g.my_color, m.phase
        HAVING COUNT(*) >= 200 AND rate >= 8.0
    """).fetchall()
    for family, color, phase, n, rate in rows:
        key = pattern_key("family_phase_blunders", family, color, phase, None)
        hits = conn.execute("""
            SELECT m.game_id, m.ply, g.played_at FROM moves m JOIN games g USING (game_id)
            WHERE m.is_mine=1 AND m.opening_family=? AND g.my_color=? AND m.phase=?
              AND m.classification='blunder'
        """, (family, color, phase)).fetchall()
        out.append({
            "pattern_key": key, "kind": "family_phase_blunders",
            "opening_family": family, "my_color": color,
            "scope_json": json.dumps({"phase": phase}),
            "label": f"blunders in {phase} of {family} as {color}",
            "severity": rate, "hits": hits,
            "denominator_sql": ("SELECT COUNT(*) FROM moves m JOIN games g USING (game_id) "
                                "WHERE m.is_mine=1 AND m.opening_family=? AND g.my_color=? "
                                "AND m.phase=?"),
            "denominator_args": (family, color, phase),
        })

    # 3 — structural weakness by mistake type.
    rows = conn.execute("""
        SELECT m.mistake_type, g.my_color, COUNT(*) n
        FROM moves m JOIN games g USING (game_id)
        WHERE m.is_mine=1 AND g.variant='standard' AND m.mistake_type IS NOT NULL
          AND m.mistake_type <> 'positional' AND m.classification='blunder'
        GROUP BY m.mistake_type, g.my_color HAVING COUNT(*) >= 30
    """).fetchall()
    for mt, color, n in rows:
        key = pattern_key("mistake_type", None, color, None, mt)
        hits = conn.execute("""
            SELECT m.game_id, m.ply, g.played_at FROM moves m JOIN games g USING (game_id)
            WHERE m.is_mine=1 AND m.mistake_type=? AND g.my_color=? AND m.classification='blunder'
        """, (mt, color)).fetchall()
        out.append({
            "pattern_key": key, "kind": "mistake_type",
            "opening_family": None, "my_color": color,
            "scope_json": json.dumps({"mistake_type": mt}),
            "label": f"{mt} blunders as {color}",
            "severity": float(n), "hits": hits,
            "denominator_sql": ("SELECT COUNT(*) FROM moves m JOIN games g USING (game_id) "
                                "WHERE m.is_mine=1 AND g.my_color=? AND g.variant='standard'"),
            "denominator_args": (color,),
        })

    return out


def window_denominator(conn: sqlite3.Connection, f: dict, lo: int, hi: int) -> int:
    sql = f["denominator_sql"] + " AND g.played_at >= ? AND g.played_at < ?"
    return conn.execute(sql, (*f["denominator_args"], lo, hi)).fetchone()[0] or 0


def verdict(base_rate: float, recent_rate: float, recent_n: int,
            base_hits: int, min_recent: int) -> str:
    if base_hits == 0:
        return "new"
    if recent_n < min_recent:
        return "insufficient data"
    if recent_rate == 0:
        return "resolved"
    if recent_rate <= 0.5 * base_rate:
        return "improving"
    return "still recurring"


def main():
    ap = argparse.ArgumentParser(description="Regression tracking (Phase 7).")
    ap.add_argument("--baseline-days", type=int, default=90,
                    help="Games newer than this many days form the 'recent' window.")
    ap.add_argument("--min-recent", type=int, default=DEFAULT_MIN_RECENT)
    ap.add_argument("--limit", type=int, default=25)
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH, timeout=300)
    ensure_schema(conn)
    run_id = current_run_id(conn)
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - args.baseline_days * 86400 * 1000
    first_ms = conn.execute("SELECT MIN(played_at) FROM games").fetchone()[0]

    findings = discover(conn)
    print(f"patterns discovered: {len(findings)}")
    print(f"baseline window: {(cutoff-first_ms)/86400000:.0f} days  |  "
          f"recent window: last {args.baseline_days} days")

    rows = []
    for f in findings:
        base_hits = [h for h in f["hits"] if h[2] < cutoff]
        recent_hits = [h for h in f["hits"] if h[2] >= cutoff]
        base_n = window_denominator(conn, f, first_ms, cutoff)
        recent_n = window_denominator(conn, f, cutoff, now_ms)
        base_rate = 100.0 * len(base_hits) / base_n if base_n else 0.0
        recent_rate = 100.0 * len(recent_hits) / recent_n if recent_n else 0.0
        v = verdict(base_rate, recent_rate, recent_n, len(base_hits), args.min_recent)
        rows.append((f, base_rate, recent_rate, len(base_hits), len(recent_hits),
                     base_n, recent_n, v))

        conn.execute("""
            INSERT INTO findings (pattern_key, kind, opening_family, my_color, scope_json,
              label, first_seen_run, last_seen_run, first_seen_at, last_seen_at,
              occurrences, severity, status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(pattern_key) DO UPDATE SET
              last_seen_run=excluded.last_seen_run, last_seen_at=excluded.last_seen_at,
              occurrences=excluded.occurrences, severity=excluded.severity,
              status=excluded.status
        """, (f["pattern_key"], f["kind"], f["opening_family"], f["my_color"],
              f["scope_json"], f["label"], run_id, run_id,
              min((h[2] for h in f["hits"]), default=now_ms),
              max((h[2] for h in f["hits"]), default=now_ms),
              len(f["hits"]), f["severity"], v))
        conn.executemany(
            "INSERT OR REPLACE INTO finding_hits VALUES (?,?,?,?,?)",
            [(f["pattern_key"], h[0], h[1], run_id, h[2]) for h in f["hits"]])
    conn.commit()

    order = {"still recurring": 0, "improving": 1, "new": 2, "resolved": 3,
             "insufficient data": 4}
    rows.sort(key=lambda r: (order[r[7]], -(r[2] - r[1])))

    print(f"\n{'verdict':<18}{'base%':>7}{'recent%':>8}{'delta':>7}{'n_base':>8}{'n_recent':>9}  label")
    print("-" * 110)
    for f, br, rr, bh, rh, bn, rn, v in rows[:args.limit]:
        print(f"  {v:<16}{br:7.2f}{rr:8.2f}{rr-br:+7.2f}{bn:8d}{rn:9d}  {f['label'][:52]}")

    print("\nverdict counts:")
    from collections import Counter
    for v, n in Counter(r[7] for r in rows).most_common():
        print(f"  {v:<20} {n}")
    conn.close()


if __name__ == "__main__":
    main()
