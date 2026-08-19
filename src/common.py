"""Shared helpers: config loading and the Lichess win% conversion."""
from __future__ import annotations

import math
import sqlite3
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "chess.db"
CONFIG_PATH = ROOT / "config.toml"

# Mates are clamped to this centipawn magnitude before any win% conversion.
MATE_CP = 10000


def load_config() -> dict:
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def connect() -> sqlite3.Connection:
    return sqlite3.connect(DB_PATH, timeout=60)


def win_pct(cp: float) -> float:
    """Lichess's centipawn -> win% curve, White's point of view.

    wp = 50 + 50 * (2 / (1 + exp(-0.00368208 * cp)) - 1)

    This is what makes thresholds meaningful: 200cp matters enormously at +50 and
    barely at all at +900, and the sigmoid encodes that directly rather than needing
    an arbitrary |cp| cutoff to work around it.
    """
    cp = max(-MATE_CP, min(MATE_CP, cp))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)
