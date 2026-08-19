"""Phase 8 — render the analysis as a Markdown report with position diagrams.

Usage (always via the venv):
    .venv/bin/python src/report.py [--scope all] [--date YYYY-MM-DD]

Writes reports/<date>/report_<scope>.md plus SVG diagrams. Every row links back to
https://lichess.org/{game_id}/{my_color}#{ply}.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date
from pathlib import Path

import chess
import chess.svg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, ROOT  # noqa: E402


def game_link(game_id: str, color: str, ply: int | None = None) -> str:
    url = f"https://lichess.org/{game_id}/{color}"
    return f"{url}#{ply}" if ply else url


def write_diagram(out_dir: Path, name: str, epd: str, uci: str | None) -> str | None:
    """Render the position with the played move arrowed. Returns the relative path."""
    try:
        board = chess.Board(epd + " 0 1")
    except ValueError:
        return None
    arrows = []
    if uci:
        try:
            mv = chess.Move.from_uci(uci)
            arrows = [chess.svg.Arrow(mv.from_square, mv.to_square, color="#e74c3c")]
        except ValueError:
            pass
    svg = chess.svg.board(board, size=320, arrows=arrows,
                          orientation=board.turn)
    diagrams = out_dir / "diagrams"
    diagrams.mkdir(parents=True, exist_ok=True)
    path = diagrams / f"{name}.svg"
    path.write_text(svg)
    return f"diagrams/{name}.svg"


def section_scorecard(conn, scope: str, out: list[str]) -> None:
    out.append("## Opening scorecard\n")
    out.append("Rates over my moves only. Buckets under 15 games are marked *low-confidence*.\n")
    out.append("| games | score% | ACPL | blunders/100 | mistakes/100 | side | family |")
    out.append("|---:|---:|---:|---:|---:|---|---|")
    for r in conn.execute("""
        SELECT games, score_pct, acpl, blunders_per_100, mistakes_per_100,
               my_color, opening_family, low_confidence
        FROM agg_family_color WHERE scope=? ORDER BY games DESC LIMIT 25""", (scope,)):
        mark = " *(low-confidence)*" if r[7] else ""
        out.append(f"| {r[0]} | {r[1]:.1f} | {r[2]:.0f} | {r[3]:.2f} | {r[4]:.2f} | "
                   f"{r[5]} | {r[6]}{mark} |")
    out.append("")


def section_phase(conn, scope: str, out: list[str]) -> None:
    out.append("## Where the errors happen\n")
    out.append("Blunders per 100 of my moves, by game phase. This separates *bad prep* from "
               "*badly played middlegames*.\n")
    out.append("| side | family | book | early | middlegame | endgame |")
    out.append("|---|---|---:|---:|---:|---:|")
    tops = conn.execute("""SELECT opening_family, my_color FROM agg_family_color
        WHERE scope=? AND low_confidence=0 ORDER BY games DESC LIMIT 12""", (scope,)).fetchall()
    for fam, col in tops:
        cells = []
        for ph in ("book", "early", "middlegame", "endgame"):
            row = conn.execute("""SELECT blunders_per_100 FROM agg_family_color_phase
                WHERE scope=? AND opening_family=? AND my_color=? AND phase=?""",
                               (scope, fam, col, ph)).fetchone()
            cells.append(f"{row[0]:.2f}" if row and row[0] is not None else "–")
        out.append(f"| {col} | {fam} | " + " | ".join(cells) + " |")
    out.append("")


def section_repeated(conn, scope: str, out: list[str], out_dir: Path) -> None:
    out.append("## The same mistake, in the same position\n")
    rows = conn.execute("""
        SELECT epd_before, san, my_color, n, mean_wp_loss, opening_family,
               example_game, example_ply
        FROM agg_repeated_positions WHERE scope=? ORDER BY n DESC, mean_wp_loss DESC LIMIT 10
    """, (scope,)).fetchall()
    for i, (epd, san, color, n, wp, fam, gid, ply) in enumerate(rows, 1):
        out.append(f"### {i}. `{san}` as {color} — {n}×, mean −{wp:.1f}% win\n")
        out.append(f"*{fam or 'unknown opening'}* · example: "
                   f"[{gid} ply {ply}]({game_link(gid, color, ply)})\n")
        uci = conn.execute("""SELECT uci FROM moves WHERE epd_before=? AND san=? LIMIT 1""",
                           (epd, san)).fetchone()
        rel = write_diagram(out_dir, f"repeat_{i}", epd, uci[0] if uci else None)
        if rel:
            out.append(f"![position]({rel})\n")
        out.append(f"`{epd}`\n")


def section_disasters(conn, scope: str, out: list[str], out_dir: Path) -> None:
    out.append("## Disasters in my favourite openings\n")
    out.append("*dis%* is the share of games that became disasters; *loss%* is the plain "
               "loss rate in the same bucket.\n")
    out.append("| games | disasters | dis% | loss% | modal ply | modal move | vs ≤+50 | side | family |")
    out.append("|---:|---:|---:|---:|---:|---|---:|---|---|")
    for r in conn.execute("""SELECT games,disasters,disaster_rate,loss_rate,modal_collapse_ply,
            modal_move,vs_similar_rating,my_color,opening_family
        FROM agg_disasters WHERE scope=? ORDER BY disaster_rate DESC""", (scope,)):
        out.append(f"| {r[0]} | {r[1]} | {r[2]:.1f} | {r[3]:.1f} | {r[4] or '–'} | "
                   f"`{r[5] or '–'}` | {r[6]} | {r[7]} | {r[8]} |")
    out.append("")

    out.append("### The five worst collapses\n")
    for i, r in enumerate(conn.execute("""
        SELECT game_id,my_color,opening_family,collapse_ply,collapse_san,collapse_wp_loss,
               reasons,my_rating,opp_rating,speed FROM disasters
        ORDER BY collapse_wp_loss DESC LIMIT 5"""), 1):
        out.append(f"**{i}. `{r[4]}` at ply {r[3]} — −{r[5]:.0f}% win** · {r[2]} · {r[9]} · "
                   f"me {r[7]} vs {r[8]} · `{r[6]}`  \n"
                   f"[{r[0]}]({game_link(r[0], r[1], r[3])})\n")
        epd = conn.execute("SELECT epd_before, uci FROM moves WHERE game_id=? AND ply=?",
                           (r[0], r[3])).fetchone()
        if epd:
            rel = write_diagram(out_dir, f"disaster_{i}", epd[0], epd[1])
            if rel:
                out.append(f"![position]({rel})\n")


def section_regression(conn, out: list[str]) -> None:
    out.append("## Regression — are these getting better?\n")
    rows = conn.execute("""SELECT status, label, occurrences, severity FROM findings
        WHERE kind='family_phase_blunders' ORDER BY occurrences DESC LIMIT 12""").fetchall()
    if not rows:
        out.append("*No findings recorded — run `regression.py` first.*\n")
        return
    out.append("| verdict | hits | severity | pattern |")
    out.append("|---|---:|---:|---|")
    for st, label, occ, sev in rows:
        out.append(f"| {st} | {occ} | {sev:.2f} | {label} |")
    out.append("")
    out.append("| verdict | patterns |")
    out.append("|---|---:|")
    for st, n in conn.execute(
            "SELECT status, COUNT(*) FROM findings GROUP BY status ORDER BY 2 DESC"):
        out.append(f"| {st} | {n} |")
    out.append("")


def section_mistake_types(conn, scope: str, out: list[str]) -> None:
    out.append("## Structural weaknesses\n")
    out.append("| type | as white | as black |")
    out.append("|---|---:|---:|")
    types = [r[0] for r in conn.execute(
        "SELECT DISTINCT mistake_type FROM agg_mistake_type WHERE scope=?", (scope,))]
    for mt in sorted(types):
        cells = []
        for col in ("white", "black"):
            row = conn.execute("""SELECT n, per_100_moves FROM agg_mistake_type
                WHERE scope=? AND mistake_type=? AND my_color=?""", (scope, mt, col)).fetchone()
            cells.append(f"{row[0]:,} ({row[1]:.2f}/100)" if row else "–")
        out.append(f"| `{mt}` | " + " | ".join(cells) + " |")
    out.append("")


def main():
    ap = argparse.ArgumentParser(description="Render the Markdown report (Phase 8).")
    ap.add_argument("--scope", default="all")
    ap.add_argument("--date", default=date.today().isoformat())
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH, timeout=120)
    out_dir = ROOT / "reports" / args.date
    out_dir.mkdir(parents=True, exist_ok=True)

    n_games = conn.execute(
        "SELECT COUNT(*) FROM games WHERE variant='standard'").fetchone()[0]
    n_moves = conn.execute("SELECT COUNT(*) FROM moves WHERE is_mine=1").fetchone()[0]
    span = conn.execute(
        "SELECT date(MIN(played_at)/1000,'unixepoch'), date(MAX(played_at)/1000,'unixepoch')"
        " FROM games").fetchone()

    out: list[str] = [
        f"# Lichess mistake analysis — {args.date}",
        "",
        f"**{n_games:,} standard games** ({span[0]} → {span[1]}), "
        f"**{n_moves:,} of my moves** analysed by Stockfish 18. Scope: `{args.scope}`.",
        "",
        "Every statistic below is over **my moves only**. Severity uses win% lost on "
        "Lichess's scale (inaccuracy ≥5, mistake ≥10, blunder ≥15).",
        "",
    ]
    section_scorecard(conn, args.scope, out)
    section_phase(conn, args.scope, out)
    section_disasters(conn, args.scope, out, out_dir)
    section_repeated(conn, args.scope, out, out_dir)
    section_mistake_types(conn, args.scope, out)
    section_regression(conn, out)

    path = out_dir / f"report_{args.scope}.md"
    path.write_text("\n".join(out))
    print(f"wrote {path.relative_to(ROOT)}")
    n_svg = len(list((out_dir / 'diagrams').glob('*.svg'))) if (out_dir / 'diagrams').exists() else 0
    print(f"  {len(out)} lines, {n_svg} diagrams")
    conn.close()


if __name__ == "__main__":
    main()
