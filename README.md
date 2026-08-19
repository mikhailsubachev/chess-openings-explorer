# chess-openings-explorer

A local pipeline and web UI that analyzes your own Lichess games with Stockfish, finds
the openings and positions where you actually lose points, and lets you explore them
interactively — move by move, with engine evaluations overlaid.

Everything runs locally against your own game history. Games, engine analysis, and
reports are stored on disk (`data/`, `reports/`) and excluded from version control.

## Pipeline

Each phase is a standalone script in `src/`, run in order:

| Script | Purpose |
|---|---|
| `fetch.py` | Pull games from the Lichess export API into `data/chess.db` and `data/pgn/`. |
| `openings.py` | Build the opening database and tag every game with its opening family. |
| `analyze.py` | Two-pass Stockfish analysis of every position you played. |
| `classify.py` | Classify each move's severity (inaccuracy/mistake/blunder) and mistake type. |
| `aggregate.py` | Turn move-level data into opening- and position-level statistics. |
| `disasters.py` | Surface where you got destroyed in your own favourite openings. |
| `regression.py` | Check whether newer games still repeat previously found mistakes. |
| `report.py` | Render a Markdown report with position diagrams. |
| `export.py` | Export filtered PGN subfolder trees on demand. |
| `deepdive.py` | Annotate one game move-by-move in detail. |
| `cards.py` | Printable A6 study cards for repeated opening mistakes. |
| `serve.py` | Local web app: explore your games and openings with the mistake data overlaid. |

Supporting modules: `common.py` (config + win% conversion), `poscache.py` (shared engine
cache keyed by position), `liveeval.py` (evaluate arbitrary positions), `positions.py`
(position diagrams), `fullgame.py` (on-demand full-game engine lines).

## Setup

```bash
brew install stockfish
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Configure your Lichess username and analysis thresholds in [config.toml](config.toml).
Optionally add a `LICHESS_TOKEN` to a local `.env` file for a higher API rate ceiling.

## Usage

Run the pipeline phases in order, then start the explorer:

```bash
.venv/bin/python src/fetch.py
.venv/bin/python src/openings.py
.venv/bin/python src/analyze.py
.venv/bin/python src/classify.py
.venv/bin/python src/aggregate.py
.venv/bin/python src/serve.py
```

The explorer ([web/](web/)) is a Flask app with a [chessground](https://github.com/lichess-org/chessground)
board for browsing your opening tree, weak positions, and repeated mistakes.

See [PLAN.md](PLAN.md) for the full design rationale and schema.
