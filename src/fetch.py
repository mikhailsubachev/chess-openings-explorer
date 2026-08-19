"""Phase 1 — fetch games from the Lichess export API into data/chess.db and data/pgn/.

Usage (always via the venv):
    .venv/bin/python src/fetch.py [--max N] [--since-days N] [--refetch]

Strictly serial requests, chunked by calendar month, resumable at the month
boundary via data/raw/games_YYYY-MM.ndjson.done marker files. See PLAN.md
"Phase 1 — Fetch" for the full spec this implements.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import sqlite3
import sys
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "chess.db"
RAW_DIR = ROOT / "data" / "raw"
PGN_DIR = ROOT / "data" / "pgn"
CONFIG_PATH = ROOT / "config.toml"

USER_AGENT = "lichess-mistake-analyzer/0.1 (personal analysis tool; contact: mikhail911@gmail.com)"
API_BASE = "https://lichess.org/api/games/user"
MAX_RETRIES = 6


def load_config() -> dict:
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS games (
          game_id TEXT PRIMARY KEY,
          played_at INTEGER, last_move_at INTEGER,
          speed TEXT,
          variant TEXT, rated INTEGER,
          clock_initial INTEGER, clock_increment INTEGER,
          time_control TEXT,
          my_color TEXT,
          my_rating INTEGER, opp_rating INTEGER, opp_name TEXT,
          result TEXT,
          status TEXT, total_plies INTEGER,
          eco TEXT, opening_name TEXT, opening_family TEXT, opening_ply INTEGER,
          pgn_path TEXT, has_lichess_eval INTEGER
        )
        """
    )
    for col in ("speed", "time_control", "my_color", "result", "played_at"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_games_{col} ON games({col})")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_games_opening_family_color "
        "ON games(opening_family, my_color)"
    )
    conn.commit()


def month_chunks(since_ms: int, until_ms: int):
    """Yield (label, chunk_since_ms, chunk_until_ms) covering [since_ms, until_ms) by calendar month."""
    cur = datetime.fromtimestamp(since_ms / 1000, tz=timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    end = datetime.fromtimestamp(until_ms / 1000, tz=timezone.utc)
    while cur <= end:
        last_day = calendar.monthrange(cur.year, cur.month)[1]
        month_end = cur.replace(day=last_day, hour=23, minute=59, second=59, microsecond=999000)
        chunk_since = max(since_ms, int(cur.timestamp() * 1000))
        chunk_until = min(until_ms, int(month_end.timestamp() * 1000))
        if chunk_since <= chunk_until:
            label = cur.strftime("%Y-%m")
            yield label, chunk_since, chunk_until
        if cur.month == 12:
            cur = cur.replace(year=cur.year + 1, month=1)
        else:
            cur = cur.replace(month=cur.month + 1)


def request_with_backoff(url: str, params: dict, headers: dict) -> requests.Response:
    for attempt in range(1, MAX_RETRIES + 1):
        resp = requests.get(url, params=params, headers=headers, stream=True, timeout=60)
        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 0))
            wait = retry_after if retry_after > 0 else min(60, 2 ** attempt)
            print(f"  429 rate limited; waiting {wait}s (attempt {attempt}/{MAX_RETRIES})", file=sys.stderr)
            time.sleep(wait)
            continue
        if resp.status_code >= 500:
            wait = min(60, 2 ** attempt)
            print(f"  HTTP {resp.status_code}; retrying in {wait}s (attempt {attempt}/{MAX_RETRIES})", file=sys.stderr)
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError(f"Giving up on {url} after {MAX_RETRIES} attempts (persistent 429/5xx).")


def derive_time_control(initial: int | None, increment: int | None) -> str | None:
    if initial is None or increment is None:
        return None
    minutes = initial / 60
    minutes_str = str(int(minutes)) if minutes == int(minutes) else f"{minutes:g}"
    return f"{minutes_str}+{increment}"


def game_to_row(game: dict, username_lower: str, pgn_path: str) -> tuple:
    players = game.get("players", {})
    white = players.get("white", {})
    black = players.get("black", {})
    white_name = (white.get("user", {}) or {}).get("name", "")
    is_white = white_name.lower() == username_lower
    my = white if is_white else black
    opp = black if is_white else white
    my_color = "white" if is_white else "black"

    winner = game.get("winner")
    if winner is None:
        result = "draw"
    else:
        result = "win" if winner == my_color else "loss"

    clock = game.get("clock", {})
    opening = game.get("opening", {})

    return (
        game["id"],
        game.get("createdAt"),
        game.get("lastMoveAt"),
        game.get("speed"),
        game.get("variant"),
        1 if game.get("rated") else 0,
        clock.get("initial"),
        clock.get("increment"),
        derive_time_control(clock.get("initial"), clock.get("increment")),
        my_color,
        my.get("rating"),
        opp.get("rating"),
        (opp.get("user", {}) or {}).get("name", opp.get("aiLevel") and f"Stockfish AI L{opp.get('aiLevel')}") or "Anonymous",
        result,
        game.get("status"),
        len(game.get("moves", "").split()) if game.get("moves") else 0,
        opening.get("eco"),
        opening.get("name"),
        None,  # opening_family — filled in Phase 2
        opening.get("ply"),
        pgn_path,
        1 if game.get("analysis") else 0,
    )


def write_pgn(game: dict) -> str:
    game_id = game["id"]
    shard = game_id[:2]
    shard_dir = PGN_DIR / shard
    shard_dir.mkdir(parents=True, exist_ok=True)
    path = shard_dir / f"{game_id}.pgn"
    pgn_text = game.get("pgn", "")
    path.write_text(pgn_text)
    return str(path.relative_to(ROOT))


def fetch_month(username: str, label: str, chunk_since: int, chunk_until: int, token: str | None,
                 conn: sqlite3.Connection, max_games: int | None, remaining: list) -> tuple[int, bool]:
    """Fetch one calendar-month chunk. Returns (games_inserted, completed_fully)."""
    raw_path = RAW_DIR / f"games_{label}.ndjson"
    done_marker = RAW_DIR / f"games_{label}.ndjson.done"

    # The current month is never "done" — more games can still be played in it.
    is_current_month = label == datetime.now(timezone.utc).strftime("%Y-%m")

    if done_marker.exists() and not is_current_month:
        print(f"[{label}] already complete (marker present) — skipping")
        return 0, True

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/x-ndjson",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    params = {
        "since": chunk_since,
        "until": chunk_until,
        "opening": "true",
        "evals": "true",
        "clocks": "true",
        "pgnInJson": "true",
    }

    url = f"{API_BASE}/{username}"
    resp = request_with_backoff(url, params, headers)

    inserted = 0
    fully_streamed = True
    username_lower = username.lower()
    try:
        with open(raw_path, "a", encoding="utf-8") as raw_f:
            for line in resp.iter_lines():
                if not line:
                    continue
                if isinstance(line, bytes):
                    line = line.decode("utf-8")
                raw_f.write(line + "\n")
                raw_f.flush()
                game = json.loads(line)
                pgn_path = write_pgn(game)
                row = game_to_row(game, username_lower, pgn_path)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO games (
                      game_id, played_at, last_move_at, speed, variant, rated,
                      clock_initial, clock_increment, time_control, my_color,
                      my_rating, opp_rating, opp_name, result, status, total_plies,
                      eco, opening_name, opening_family, opening_ply, pgn_path, has_lichess_eval
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    row,
                )
                if cur.rowcount:
                    inserted += 1
                conn.commit()
                remaining[0] -= 1
                if max_games is not None and remaining[0] <= 0:
                    fully_streamed = False
                    break
    finally:
        resp.close()

    if fully_streamed and max_games is None and not is_current_month:
        done_marker.touch()

    return inserted, fully_streamed and max_games is None


def main():
    parser = argparse.ArgumentParser(description="Fetch Lichess games into chess.db (Phase 1).")
    parser.add_argument("--max", type=int, default=None, help="Stop after N games total (verification runs).")
    parser.add_argument("--since-days", type=int, default=None, help="Override window days from config.toml.")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    token = os.environ.get("LICHESS_TOKEN") or None

    config = load_config()
    username = config["account"]["username"]
    window_days = args.since_days or config["window"]["days"]

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    PGN_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    ensure_schema(conn)

    now_ms = int(time.time() * 1000)
    row = conn.execute("SELECT MAX(last_move_at) FROM games").fetchone()
    max_last_move = row[0] if row else None

    if max_last_move:
        since_ms = max_last_move + 1
        print(f"Incremental run: since = last_move_at + 1ms ({datetime.fromtimestamp(since_ms/1000, tz=timezone.utc).isoformat()})")
    else:
        since_ms = now_ms - window_days * 86400 * 1000
        print(f"Initial run: since = now - {window_days}d ({datetime.fromtimestamp(since_ms/1000, tz=timezone.utc).isoformat()})")

    until_ms = now_ms

    if since_ms > until_ms:
        print("Nothing to fetch (since > until). Up to date.")
        return

    chunks = list(month_chunks(since_ms, until_ms))
    print(f"Fetching {username}'s games across {len(chunks)} month chunk(s), token={'yes' if token else 'no'}")

    remaining = [args.max if args.max is not None else float("inf")]
    total_inserted = 0
    for label, chunk_since, chunk_until in tqdm(chunks, desc="months"):
        if args.max is not None and remaining[0] <= 0:
            break
        inserted, completed = fetch_month(username, label, chunk_since, chunk_until, token, conn, args.max, remaining)
        total_inserted += inserted
        print(f"[{label}] inserted {inserted} new game(s){'  (partial — --max reached)' if not completed and args.max else ''}")

    total_games = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    print(f"\nDone. Inserted {total_inserted} new row(s) this run. games table now has {total_games} row(s) total.")
    conn.close()


if __name__ == "__main__":
    main()
