"""Printable A6 study cards for repeated opening mistakes.

Usage (always via the venv):
    .venv/bin/python src/cards.py [--scope all] [--depth 22] [--limit N]
                                  [--no-analyse] [--html-only]

Front of each card: the position, board turned so the side to move is at the bottom,
plus the move I habitually play there. Back: the three best engine moves.

Four cards per A4 (2x2, A6 each). The back sheet is mirrored horizontally so that
long-edge duplex printing lands each answer exactly behind its own position.
Writes reports/cards/cards_<scope>_<date>.{html,pdf}.
"""
from __future__ import annotations

import argparse
import html
import multiprocessing as mp
import shutil
import subprocess
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

import chess
import chess.svg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, ROOT, load_config  # noqa: E402
from fullgame import _analyse_position, _init_worker, ensure_schema  # noqa: E402
import poscache  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

# Cell order on the back sheet. The paper flips about its vertical axis on long-edge
# duplex, so the left and right columns swap while the rows stay put: the card printed
# top-left on the front has its answer printed top-right on the back.
MIRROR = [1, 0, 3, 2]
PER_SHEET = 4


# --------------------------------------------------------------------------- data

def fetch_deck(conn: sqlite3.Connection, scope: str, limit: int | None) -> list[dict]:
    """Repeated positions, worst first: frequency x average damage.

    score_pct is the real win rate across every game where I played this move in this
    position (win + half a draw, out of 100) -- distinct from mean_wp_loss, which is the
    engine's average win% *lost* on the moves that were actually classified as errors.
    The correlated subquery needs idx_moves_epd_mine (moves(epd_before, is_mine)) to stay
    cheap; without it the planner drives off idx_moves_mine's 50% selectivity instead,
    which is a full scan of a 141k-row table per card.
    """
    rows = conn.execute("""
        SELECT r.epd_before, r.san, r.opening_family, r.my_color, r.n, r.mean_wp_loss,
               r.blunders, r.example_game, r.example_ply,
               (SELECT 100.0*SUM(CASE WHEN g.result='win' THEN 1.0
                                      WHEN g.result='draw' THEN 0.5 ELSE 0 END)/COUNT(*)
                  FROM moves m JOIN games g USING (game_id)
                 WHERE m.epd_before = r.epd_before AND m.san = r.san
                   AND m.is_mine = 1 AND g.my_color = r.my_color
                   AND g.variant = 'standard') score_pct
        FROM agg_repeated_positions r
        WHERE r.scope=?
        ORDER BY r.n * r.mean_wp_loss DESC""", (scope,)).fetchall()

    deck = []
    for (epd, san, family, color, n, wp_loss, blunders, game_id, ply, score_pct) in rows:
        try:
            board = chess.Board(epd + " 0 1")
        except ValueError:
            print(f"  skipping unparseable EPD for {family} {san}: {epd}")
            continue
        # The card only makes sense if the side to move is the side I was playing.
        turn = "white" if board.turn == chess.WHITE else "black"
        if turn != color:
            print(f"  skipping {family} {san}: side to move ({turn}) != my_color ({color})")
            continue
        if board.is_game_over():
            continue
        deck.append({
            "epd": epd, "board": board, "san": san, "family": family, "color": color,
            "n": n, "wp_loss": wp_loss or 0.0, "blunders": blunders or 0,
            "score_pct": score_pct or 0.0,
            "game_id": game_id, "ply": ply,
            "move_no": (ply + 1) // 2,
        })
        if limit and len(deck) >= limit:
            break
    return deck


def top_up_alternatives(conn: sqlite3.Connection, deck: list[dict],
                        depth: int, workers: int, multipv: int = 3) -> int:
    """Run MultiPV for any card position that has no stored lines at this depth.

    Checks src/poscache.py before the engine: repeated positions are the entire premise
    of this deck, so a fair number of cards share an EPD with one already analysed
    (here or by the explorer's live eval / a full-game run) and need no engine time at all.
    """
    ensure_schema(conn)
    cache_conn = poscache.connect()
    todo = []
    cached_hits = 0
    for i, card in enumerate(deck):
        have = conn.execute(
            "SELECT COUNT(*), MIN(depth) FROM move_alternatives WHERE game_id=? AND ply=?",
            (card["game_id"], card["ply"])).fetchone()
        if have[0] >= multipv and (have[1] or 0) >= depth:
            continue
        cached = poscache.lookup(card["epd"], depth, multipv, cache_conn)
        if cached is not None:
            conn.executemany(
                "INSERT OR REPLACE INTO move_alternatives "
                "(game_id, ply, rank, san, uci, cp, mate, depth, multipv, analysed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(card["game_id"], card["ply"], m["rank"], m["san"], m["uci"],
                  m["cp"], m["mate"], depth, multipv, int(time.time()))
                 for m in cached])
            cached_hits += 1
            continue
        todo.append((i, card["epd"]))
    conn.commit()

    if not todo:
        cache_conn.close()
        print(f"engine lines: {cached_hits} from cache, "
              f"{len(deck) - cached_hits} already stored at depth >= {depth}")
        return 0

    print(f"engine lines: {cached_hits} from cache, analysing {len(todo)} of {len(deck)} "
          f"positions at depth {depth}, multipv {multipv}, {workers} workers", flush=True)
    started = time.time()
    cfg = {"depth": depth, "multipv": multipv}
    done = 0
    with mp.Pool(workers, initializer=_init_worker, initargs=(cfg,)) as pool:
        for idx, alts in pool.imap_unordered(_analyse_position, todo, chunksize=1):
            card = deck[idx]
            if alts:
                rows = [{"rank": r, "san": san, "uci": uci, "cp": cp, "mate": mate}
                        for r, san, uci, cp, mate in alts]
                poscache.store(card["epd"], depth, multipv, rows, cache_conn)
                conn.executemany(
                    "INSERT OR REPLACE INTO move_alternatives "
                    "(game_id, ply, rank, san, uci, cp, mate, depth, multipv, analysed_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    [(card["game_id"], card["ply"], r, san, uci, cp, mate,
                      depth, multipv, int(time.time()))
                     for r, san, uci, cp, mate in alts])
                conn.commit()
            done += 1
            print(f"  progress {done}/{len(todo)}", flush=True)
    cache_conn.close()
    print(f"  done in {time.time() - started:.0f}s", flush=True)
    return len(todo)


def load_answers(conn: sqlite3.Connection, deck: list[dict]) -> None:
    """Attach the played move's cost and the engine's top three to each card."""
    for card in deck:
        row = conn.execute(
            "SELECT best_san, cp_loss, wp_loss, classification, mistake_type "
            "FROM moves WHERE game_id=? AND ply=?",
            (card["game_id"], card["ply"])).fetchone()
        card["played"] = {
            "best_san": row[0], "cp_loss": row[1], "wp_loss": row[2],
            "classification": row[3], "mistake_type": row[4],
        } if row else {}
        card["alts"] = [
            {"rank": r, "san": san, "cp": cp, "mate": mate}
            for r, san, cp, mate in conn.execute(
                "SELECT rank, san, cp, mate FROM move_alternatives "
                "WHERE game_id=? AND ply=? ORDER BY rank LIMIT 3",
                (card["game_id"], card["ply"]))
        ]


def fmt_eval(cp: int | None, mate: int | None, white_to_move: bool) -> str:
    """Stored evals are from White's point of view; cards read from the mover's."""
    sign = 1 if white_to_move else -1
    if mate is not None:
        return f"#{'' if sign * mate > 0 else '-'}{abs(mate)}"
    if cp is None:
        return "?"
    return f"{sign * cp / 100:+.2f}"


# --------------------------------------------------------------------------- render

def board_svg(board: chess.Board, size: int) -> str:
    return chess.svg.board(board, size=size, coordinates=True, orientation=board.turn)


def front_card(card: dict, num: int, total: int) -> str:
    side = "White" if card["color"] == "white" else "Black"
    blunder = (f' &middot; {card["blunders"]} blunder'
               f'{"s" if card["blunders"] != 1 else ""}') if card["blunders"] else ""
    return f"""
<div class="card front">
  <div class="head">
    <span class="id">#{num:02d}</span>
    <span class="fam">{html.escape(card["family"])}</span>
    <span class="side">{side} to move &middot; move {card["move_no"]}</span>
  </div>
  <div class="board">{board_svg(card["board"], 420)}</div>
  <div class="prompt">
    You usually play <b>{html.escape(card["san"])}</b> here
    &mdash; {card["n"]}&times;, &minus;{card["wp_loss"]:.1f}% win{blunder}.<br>
    <span class="ask">Name the three best moves.</span>
  </div>
  <div class="foot">{num} / {total}</div>
</div>"""


def back_card(card: dict, num: int, total: int) -> str:
    white_to_move = card["board"].turn == chess.WHITE
    p = card["played"]
    cost = []
    if p.get("classification"):
        cost.append(html.escape(p["classification"]))
    if p.get("cp_loss") is not None:
        cost.append(f'&minus;{p["cp_loss"]}cp')
    if p.get("wp_loss") is not None:
        cost.append(f'&minus;{p["wp_loss"]:.1f}% win')
    cost_txt = ", ".join(cost) if cost else f'&minus;{card["wp_loss"]:.1f}% win (average)'

    if card["alts"]:
        rows = "".join(
            f'<li><span class="mv">{html.escape(a["san"])}</span>'
            f'<span class="ev">{fmt_eval(a["cp"], a["mate"], white_to_move)}</span></li>'
            for a in card["alts"])
    else:
        rows = '<li><span class="mv">no engine lines stored</span></li>'

    return f"""
<div class="card back">
  <div class="head">
    <span class="id">#{num:02d}</span>
    <span class="fam">{html.escape(card["family"])}</span>
    <span class="side">{"White" if white_to_move else "Black"} to move</span>
  </div>
  <div class="answer">
    <div class="played">Instead of <b>{html.escape(card["san"])}</b>
      <span class="cost">({cost_txt})</span></div>
    <ol class="best">{rows}</ol>
    <div class="pov">Evaluations from {"White" if white_to_move else "Black"}'s side
      &mdash; higher is better for you.</div>
  </div>
  <div class="thumbwrap">
    <div class="thumb">{board_svg(card["board"], 200)}</div>
    <div class="ref">lichess.org/{card["game_id"]}/{card["color"]}#{card["ply"]}<br>
      seen {card["n"]}&times; in your games</div>
  </div>
  <div class="foot">{num} / {total}</div>
</div>"""


CSS = """
@page { size: A4; margin: 0; }
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: #fff; color: #000;
  font-family: "Helvetica Neue", Helvetica, Arial, sans-serif;
  -webkit-print-color-adjust: exact; print-color-adjust: exact; }
.sheet { width: 210mm; height: 297mm; display: grid;
  grid-template-columns: 105mm 105mm; grid-template-rows: 148.5mm 148.5mm;
  page-break-after: always; break-after: page; }
.sheet:last-child { page-break-after: auto; break-after: auto; }
.cell { width: 105mm; height: 148.5mm; padding: 4mm; overflow: hidden;
  border: 0.2mm dashed #bbb; }
.card { width: 100%; height: 100%; display: flex; flex-direction: column;
  padding: 3mm; overflow: hidden; }
.head { display: flex; align-items: baseline; gap: 2mm; font-size: 8pt;
  border-bottom: 0.3mm solid #000; padding-bottom: 1.2mm; }
.head .id { font-weight: 700; }
.head .fam { font-weight: 600; flex: 1; }
.head .side { color: #444; white-space: nowrap; }
/* auto margins above the board and below the prompt centre the block in the
   leftover height, so a short card does not sag to the top of its A6 cell. */
.board { margin: auto auto 0; width: 88mm; }
.board svg { width: 100%; height: auto; display: block; }
.prompt { margin: 3mm 0 auto; font-size: 9.5pt; line-height: 1.35; text-align: center; }
.prompt .ask { color: #444; font-style: italic; }
.foot { font-size: 7pt; color: #888; text-align: right; }
/* back */
.answer { margin-top: auto; }
.pov { font-size: 7pt; color: #888; text-transform: uppercase;
  letter-spacing: 0.4pt; margin-top: 1mm; }
.played { font-size: 9.5pt; }
.played .cost { color: #444; }
ol.best { list-style: none; counter-reset: best; margin: 3mm 0 0; padding: 0; }
ol.best li { counter-increment: best; display: flex; align-items: baseline;
  gap: 2mm; padding: 1.8mm 0; border-bottom: 0.2mm solid #ddd; }
ol.best li::before { content: counter(best) "."; width: 5mm; font-size: 10pt;
  color: #666; }
ol.best .mv { font-size: 15pt; font-weight: 700; flex: 1; }
ol.best .ev { font-size: 11pt; font-variant-numeric: tabular-nums; color: #222; }
.thumbwrap { margin: 5mm 0 auto; display: flex; gap: 3mm; align-items: flex-end; }
.thumb { width: 34mm; }
.thumb svg { width: 100%; height: auto; display: block; }
.ref { font-size: 7pt; color: #666; line-height: 1.4; }
"""


def build_html(deck: list[dict], scope: str, when: str) -> str:
    total = len(deck)
    sheets = []
    for start in range(0, total, PER_SHEET):
        group = deck[start:start + PER_SHEET]
        # Pad so every front sheet has a matching back sheet of the same shape.
        cells = [(i, c) for i, c in enumerate(group)] + \
                [(i, None) for i in range(len(group), PER_SHEET)]

        fronts = "".join(
            f'<div class="cell">{front_card(c, start + i + 1, total) if c else ""}</div>'
            for i, c in cells)
        backs = "".join(
            f'<div class="cell">'
            f'{back_card(cells[j][1], start + j + 1, total) if cells[j][1] else ""}'
            f'</div>'
            for j in MIRROR)
        sheets.append(f'<div class="sheet">{fronts}</div>')
        sheets.append(f'<div class="sheet">{backs}</div>')

    return (f'<!DOCTYPE html><html><head><meta charset="utf-8">'
            f'<title>Opening mistake cards &mdash; {scope} &mdash; {when}</title>'
            f'<style>{CSS}</style></head><body>{"".join(sheets)}</body></html>')


def render_pdf(html_path: Path, pdf_path: Path) -> bool:
    chrome = CHROME if Path(CHROME).exists() else shutil.which("google-chrome")
    if not chrome:
        print(f"Chrome not found; open {html_path} and print to PDF with Cmd-P "
              f"(A4, margins none, background graphics on).")
        return False
    cmd = [chrome, "--headless", "--disable-gpu", "--no-pdf-header-footer",
           f"--print-to-pdf={pdf_path}", html_path.as_uri()]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not pdf_path.exists():
        print("Chrome failed to render the PDF:\n" + (res.stderr or "")[-800:])
        print(f"The HTML is still usable: {html_path}")
        return False
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="Printable A4 opening-mistake study cards.")
    ap.add_argument("--scope", default="all", help="all | blitz | bullet")
    ap.add_argument("--depth", type=int, default=22)
    ap.add_argument("--multipv", type=int, default=3)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--limit", type=int, default=None, help="Cap the number of cards.")
    ap.add_argument("--no-analyse", action="store_true",
                    help="Use only the engine lines already stored.")
    ap.add_argument("--html-only", action="store_true", help="Skip the PDF render.")
    args = ap.parse_args()

    cfg = load_config()
    workers = args.workers or cfg.get("engine", {}).get("workers", 8)

    conn = sqlite3.connect(DB_PATH, timeout=300)
    deck = fetch_deck(conn, args.scope, args.limit)
    if not deck:
        sys.exit(f"no repeated positions for scope '{args.scope}'")
    print(f"{len(deck)} card(s) from scope '{args.scope}'")

    if not args.no_analyse:
        top_up_alternatives(conn, deck, args.depth, workers, args.multipv)
    load_answers(conn, deck)
    missing = [i + 1 for i, c in enumerate(deck) if not c["alts"]]
    if missing:
        print(f"warning: no engine lines for card(s) {missing}")

    when = date.today().isoformat()
    out_dir = ROOT / "reports" / "cards"
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / f"cards_{args.scope}_{when}.html"
    html_path.write_text(build_html(deck, args.scope, when), encoding="utf-8")
    sheets = -(-len(deck) // PER_SHEET)
    print(f"wrote {html_path}  ({sheets} sheet(s), {sheets * 2} printed pages)")

    if not args.html_only:
        pdf_path = out_dir / f"cards_{args.scope}_{when}.pdf"
        if render_pdf(html_path, pdf_path):
            print(f"wrote {pdf_path}")
            print("Print double-sided, flip on LONG edge, A4, scale 100%, then cut in 4.")
    conn.close()


if __name__ == "__main__":
    main()
