"""Grayscale BMP images of every repeated-mistake position.

Usage (always via the venv):
    .venv/bin/python src/positions.py [--scope all] [--width 480] [--height 800]
                                      [--dither 2] [--limit N] [--out reports/positions]
                                      [--no-analyse]

One image per position: a header (opening name and how often it occurred), the board
turned so the side to move is at the bottom, the move habitually played there, and the
three best engine moves -- all on one 480x800 canvas. Output is an uncompressed 24-bit
BMP (BI_RGB) whose content is grayscale -- every pixel has B == G == R. Dark squares are
a 50% dither pattern rather than a flat tone, so the board stays readable even where the
image is reduced to two tones.

The deck, its order, its numbering, and the played-move/engine-line data all come from
cards.py, so NN.bmp here is card #NN in the printable PDF.
"""
from __future__ import annotations

import argparse
import csv
import html
import re
import struct
import subprocess
import sys
import shutil
import sqlite3
import tempfile
from pathlib import Path

import chess
import chess.svg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB_PATH, ROOT, load_config  # noqa: E402
from cards import CHROME, fetch_deck, top_up_alternatives, load_answers, fmt_eval  # noqa: E402

# Flat fill for dark squares in the SVG. It is a marker, not the final look: the raster
# pass swaps every *exactly* matching pixel for the dither. Baking a <pattern> into the
# SVG instead would be scaled by size/390 and land on fractional pixels, which moirés.
SENTINEL = (0xC8, 0xC8, 0xC8)  # RGB, and BGR too -- it is deliberately symmetric.

BOARD_COLORS = {
    "square light": "#ffffff",
    "square dark": "#%02x%02x%02x" % SENTINEL,
    "margin": "#ffffff",
    "coord": "#000000",
    "inner border": "#000000",
    "outer border": "#000000",
}


def slug(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")


def san_slug(san: str) -> str:
    """SAN can hold +, #, = and x, none of which belong in a filename."""
    return (san.replace("+", "ch").replace("#", "mate").replace("=", "")
            .replace("-", "").replace("x", "x") or "move")


# --------------------------------------------------------------------------- raster

MARGIN = 20  # px either side of the board, at the reference 480px width


def card_page(card: dict, width: int, height: int) -> str:
    """A full 480x800-style page: header, board, mistake line, top-3 engine moves."""
    board_size = width - 2 * MARGIN
    svg = chess.svg.board(card["board"], size=board_size, coordinates=True,
                          orientation=card["board"].turn, colors=BOARD_COLORS)

    occurred = card["n"]
    times = "time" if occurred == 1 else "times"
    title = f'{card["family"]} {card["color"].capitalize()} {card["san"]}'
    header = (f'<div class="fam">{html.escape(title)}</div>'
              f'<div class="occ">{occurred} {times}'
              f' &middot; {card.get("score_pct", 0.0):.0f}% win rate</div>')

    p = card.get("played", {})
    cost_bits = []
    if p.get("classification"):
        cost_bits.append(html.escape(p["classification"]))
    if p.get("cp_loss") is not None:
        cost_bits.append(f'&minus;{p["cp_loss"]}cp')
    cost = f' ({", ".join(cost_bits)})' if cost_bits else ""
    mistake = (f'<div class="mistake">Common mistake: '
              f'<b>{html.escape(card["san"])}</b>{cost}</div>')

    white_to_move = card["board"].turn == chess.WHITE
    alts = card.get("alts") or []
    if alts:
        rows = "".join(
            f'<li><span class="rank">{a["rank"]}.</span>'
            f'<span class="mv">{html.escape(a["san"])}</span>'
            f'<span class="ev">{fmt_eval(a["cp"], a["mate"], white_to_move)}</span></li>'
            for a in alts)
    else:
        rows = '<li><span class="mv">no engine lines stored</span></li>'
    best = f'<ol class="best">{rows}</ol>'

    css = f"""
    html,body {{ margin:0; padding:0; background:#fff;
      font-family:"Helvetica Neue",Helvetica,Arial,sans-serif; color:#000; }}
    .page {{ width:{width}px; height:{height}px; display:flex; flex-direction:column;
      align-items:center; justify-content:center;
      padding:16px {MARGIN}px 20px; box-sizing:border-box; }}
    .fam {{ font-size:19px; font-weight:700; text-align:center; }}
    .occ {{ font-size:11px; color:#555; text-align:center; margin-top:2px; }}
    .board {{ margin-top:12px; width:{board_size}px; }}
    .board svg {{ display:block; width:100%; height:auto; }}
    .mistake {{ margin-top:12px; font-size:13px; text-align:center; }}
    .mistake b {{ font-size:15px; }}
    ol.best {{ list-style:none; counter-reset:none; margin:8px 0 0; padding:0;
      width:100%; max-width:{board_size}px; }}
    ol.best li {{ display:flex; align-items:baseline; gap:6px;
      font-size:12.5px; padding:3px 4px; border-bottom:1px solid #ddd; }}
    ol.best .rank {{ width:14px; color:#777; }}
    ol.best .mv {{ font-weight:700; font-size:14px; flex:1; }}
    ol.best .ev {{ font-variant-numeric:tabular-nums; color:#222; font-size:14px; }}
    """
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><style>{css}</style>'
            f'</head><body><div class="page">{header}'
            f'<div class="board">{svg}</div>{mistake}{best}</div></body></html>')


def rasterize(chrome: str, html_path: Path, png_path: Path, width: int, height: int) -> None:
    cmd = [chrome, "--headless", "--disable-gpu", "--hide-scrollbars",
           "--force-device-scale-factor=1", "--default-background-color=ffffffff",
           f"--window-size={width},{height}", f"--screenshot={png_path}",
           html_path.as_uri()]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if not png_path.exists():
        raise RuntimeError(f"Chrome produced no screenshot:\n{(res.stderr or '')[-600:]}")


def png_to_bmp(png_path: Path, bmp_path: Path) -> None:
    """sips is used purely as a PNG decoder; BMP is then trivial to parse ourselves."""
    res = subprocess.run(["sips", "-s", "format", "bmp", "--out", str(bmp_path),
                          str(png_path)], capture_output=True, text=True)
    if not bmp_path.exists():
        raise RuntimeError(f"sips failed to write a BMP:\n{(res.stderr or '')[-600:]}")


# --------------------------------------------------------------------------- BMP I/O

def read_bmp(path: Path) -> tuple[int, int, int, bytes]:
    """Returns (width, height, bytes_per_pixel, pixel data as top-down rows)."""
    data = path.read_bytes()
    if data[:2] != b"BM":
        raise ValueError(f"{path.name}: not a BMP")
    offset = struct.unpack_from("<I", data, 10)[0]
    header_size, width, height, planes, bpp, compression = struct.unpack_from(
        "<IiiHHI", data, 14)
    if compression != 0:
        raise ValueError(f"{path.name}: expected BI_RGB, got compression {compression}")
    if bpp not in (24, 32):
        raise ValueError(f"{path.name}: expected 24- or 32-bit, got {bpp}")

    bypp = bpp // 8
    stride = ((width * bypp + 3) // 4) * 4
    bottom_up = height > 0
    height = abs(height)

    rows = []
    for r in range(height):
        start = offset + r * stride
        rows.append(data[start:start + width * bypp])
    if bottom_up:
        rows.reverse()
    return width, height, bypp, b"".join(rows)


def write_gray_bmp(path: Path, width: int, height: int, gray: bytearray) -> None:
    """Uncompressed 24-bit BI_RGB, grayscale content (B == G == R), rows bottom-up."""
    stride = ((width * 3 + 3) // 4) * 4
    pad = b"\x00" * (stride - width * 3)

    body = bytearray()
    for y in range(height - 1, -1, -1):  # BMP stores the bottom row first.
        row = gray[y * width:(y + 1) * width]
        for g in row:
            body += bytes((g, g, g))
        body += pad

    file_header = struct.pack("<2sIHHI", b"BM", 14 + 40 + len(body), 0, 0, 14 + 40)
    info_header = struct.pack("<IiiHHIIiiII",
                              40, width, height, 1, 24,
                              0,           # BI_RGB
                              len(body),
                              2835, 2835,  # ~72 dpi
                              0, 0)        # no palette
    path.write_bytes(file_header + info_header + bytes(body))


def to_gray_with_dither(width: int, height: int, bypp: int, pixels: bytes,
                        pitch: int) -> bytearray:
    """One gray value per pixel; flat sentinel squares become a 50% checkerboard."""
    sb, sg, sr = SENTINEL[2], SENTINEL[1], SENTINEL[0]
    out = bytearray(width * height)
    i = 0
    for y in range(height):
        base = y * width
        block_y = y // pitch
        for x in range(width):
            b, g, r = pixels[i], pixels[i + 1], pixels[i + 2]
            i += bypp
            if b == sb and g == sg and r == sr:
                # Exact match only, so anti-aliased piece and coordinate edges are
                # never dithered -- they keep their intermediate gray.
                out[base + x] = 0 if (x // pitch + block_y) % 2 == 0 else 255
            else:
                out[base + x] = round(0.299 * r + 0.587 * g + 0.114 * b)
    return out


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="Grayscale BMPs of each mistake position.")
    ap.add_argument("--scope", default="all", help="all | blitz | bullet")
    ap.add_argument("--width", type=int, default=480, help="Image width in px.")
    ap.add_argument("--height", type=int, default=800, help="Image height in px.")
    ap.add_argument("--dither", type=int, default=2, help="Dither pitch in px.")
    ap.add_argument("--depth", type=int, default=22)
    ap.add_argument("--multipv", type=int, default=3)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--no-analyse", action="store_true",
                    help="Use only the engine lines already stored.")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--out", default="reports/positions")
    ap.add_argument("--keep-intermediates", action="store_true")
    args = ap.parse_args()

    chrome = CHROME if Path(CHROME).exists() else shutil.which("google-chrome")
    if not chrome:
        sys.exit("Chrome is required to rasterize the boards, and was not found.")

    cfg = load_config()
    workers = args.workers or cfg.get("engine", {}).get("workers", 8)

    conn = sqlite3.connect(DB_PATH, timeout=300)
    deck = fetch_deck(conn, args.scope, args.limit)
    if not deck:
        sys.exit(f"no repeated positions for scope '{args.scope}'")
    print(f"{len(deck)} position(s) from scope '{args.scope}'")

    if not args.no_analyse:
        top_up_alternatives(conn, deck, args.depth, workers, args.multipv)
    load_answers(conn, deck)
    conn.close()

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="positions-"))
    print(f"rendering {len(deck)} position(s), {args.width}x{args.height}px -> {out_dir}")

    rows = []
    for i, card in enumerate(deck, start=1):
        name = f"{i:02d}_{slug(card['family'])}_{san_slug(card['san'])}"
        html_path = work / f"{name}.html"
        png_path = work / f"{name}.png"
        raw_bmp = work / f"{name}.raw.bmp"
        bmp_path = out_dir / f"{name}.bmp"

        html_path.write_text(card_page(card, args.width, args.height), encoding="utf-8")
        rasterize(chrome, html_path, png_path, args.width, args.height)
        png_to_bmp(png_path, raw_bmp)

        width, height, bypp, pixels = read_bmp(raw_bmp)
        if (width, height) != (args.width, args.height):
            print(f"  warning: {name} rasterized to {width}x{height}")
        gray = to_gray_with_dither(width, height, bypp, pixels, args.dither)
        write_gray_bmp(bmp_path, width, height, gray)

        rows.append({
            "file": bmp_path.name, "card_no": i, "family": card["family"],
            "color": card["color"], "played_san": card["san"], "n": card["n"],
            "mean_wp_loss": f"{card['wp_loss']:.2f}", "epd": card["epd"],
            "game_id": card["game_id"], "ply": card["ply"],
            "best_moves": "; ".join(a["san"] for a in card.get("alts") or []),
        })
        print(f"  {i:2d}/{len(deck)}  {bmp_path.name}", flush=True)

    index = out_dir / "index.csv"
    with open(index, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    if args.keep_intermediates:
        print(f"intermediates kept in {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    print(f"wrote {len(rows)} BMP(s) and {index}")


if __name__ == "__main__":
    main()
