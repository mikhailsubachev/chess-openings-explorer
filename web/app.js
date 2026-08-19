import { Chessground } from './vendor/chessground.min.js';

const START_EPD = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq -';

const state = {
  mode: 'tree',              // 'tree' | 'game'
  epd: START_EPD,
  history: [],               // tree mode: [{epd, san}] walked from the start
  orientation: 'white',
  fen: fenFromEpd(START_EPD),
  lastMove: undefined,
  game: null,                // game mode: { info, moves, idx }  idx = -1 is the start position
  variation: null,           // game mode: { fromIdx, line: [{san, uci, epd, mover}] } off the mainline
  currentMoves: [],          // tree mode: the move rows for the position now on the board
  turnColor: 'white',        // side to move in the position now on the board (either mode)
  legal: [],                 // legal moves in the position now on the board (either mode)
};

let board = null;
const $ = (id) => document.getElementById(id);
const filterIds = ['speed', 'tc', 'color', 'result', 'opening', 'repeat'];

function fenFromEpd(epd) { return epd.split(' ')[0]; }

function filterParams(extra = {}) {
  const p = new URLSearchParams();
  for (const f of filterIds) {
    const el = $(`f-${f}`);
    if (el && el.value) p.set(f, el.value);
  }
  for (const [k, v] of Object.entries(extra)) p.set(k, v);
  return p;
}

/* ---------------------------------------------------------------- tree mode */

function outcomeLabel(outcome) {
  return { '1-0': 'checkmate/win for White', '0-1': 'checkmate/win for Black',
           '1/2-1/2': 'draw' }[outcome] ?? outcome ?? 'game over';
}

/* Distinguishes "no games matched the current filters" from "this position never occurred
   in any of my games" -- both look identical from an empty move table alone, but call for
   different next steps (relax filters vs. this is a genuinely unexplored line). */
function renderPositionInfo(data) {
  const el = $('position-info');
  if (state.over) {
    el.hidden = false;
    el.innerHTML = `<div class="info over">Position is game over — <b>${outcomeLabel(state.outcome)}</b></div>`;
    return;
  }
  const games = data.node.games || 0;
  if (games > 0) { el.hidden = true; el.innerHTML = ''; return; }
  const unfiltered = data.total_games_unfiltered || 0;
  el.hidden = false;
  if (unfiltered > 0) {
    el.innerHTML = `<div class="info">No games match the current filters.
      <b>${unfiltered.toLocaleString()}</b> of your games reach this position without them.
      <button id="clear-filters-inline">clear filters</button></div>`;
    $('clear-filters-inline').onclick = resetFilters;
  } else {
    el.innerHTML = '<div class="info">This position never occurred in your games.</div>';
  }
}

/* Every load takes a ticket; a response is only rendered if its ticket is still the
   latest. Without this, a filter changed while the initial load is still in flight gets
   silently overwritten when the older, unfiltered response finally lands. */
let loadTicket = 0;

async function load() {
  if (state.mode === 'game') return renderGame();
  const ticket = ++loadTicket;
  // Tree mode has no single game to take a side from, so the colour filter
  // decides: filtering to 'black' should show the board from Black's side.
  const colourFilter = $('f-color').value;
  if (colourFilter) state.orientation = colourFilter;
  const res = await fetch(`/api/position?${filterParams({ epd: state.epd })}`);
  const data = await res.json();
  if (ticket !== loadTicket) return;          // superseded by a newer load
  if (data.error) { console.error(data); return; }

  $('node-summary').innerHTML = data.node.games
    ? `<b>${data.node.games.toLocaleString()}</b> games through this position · score <b>${(data.node.score_pct ?? 0).toFixed(1)}%</b>`
    : 'no games match these filters';

  // Every legal move's epd_after is stamped onto the matching stats row (if any exist) so
  // advance() has one source for the resulting position regardless of whether the move was
  // actually played -- the frontend no longer computes the position itself (see advance()).
  const legalByUci = new Map((data.legal || []).map((l) => [l.uci, l]));
  for (const m of data.moves) {
    const l = legalByUci.get(m.uci);
    if (l) m.epd_after = l.epd_after;
  }
  state.legal = data.legal || [];
  state.over = data.over;
  state.outcome = data.outcome;

  renderPositionInfo(data);

  $('opening-info').innerHTML = data.opening
    ? `<div><span class="eco">${data.opening.eco}</span> ${data.opening.name}</div>
       <div class="tag">family: ${data.opening.family}</div>`
    : '<div class="tag">not a named book position</div>';

  $('findings').innerHTML = (data.findings || []).map(f =>
    `<div class="finding">${f.label}<br><span class="status">${f.status} · ${f.occurrences}×</span></div>`
  ).join('');

  const tbody = document.querySelector('#moves tbody');
  tbody.innerHTML = '';
  if (!data.moves.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="empty">No games continue from here.</td></tr>';
  }
  for (const m of data.moves) {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td class="san ${m.is_mine ? 'mine' : 'theirs'}">${m.san}${m.is_mine ? '' : '<span class="tag">opp</span>'}</td>
      <td>${m.n.toLocaleString()}</td>
      <td>${(m.score_pct ?? 0).toFixed(1)}</td>
      <td>${Math.round(m.acpl ?? 0)}</td>`;
    tr.onclick = () => advance(m);
    tbody.appendChild(tr);
  }

  // Kept for the drag-to-move board: dragging is only ever offered for a move that some
  // game in the filtered set actually played next, and turnColor is whose move it is here.
  state.currentMoves = data.moves;
  state.turnColor = data.turn;
  $('best-here').innerHTML = '';   // that panel is game-mode-only; clear any stale content

  loadGames(ticket);
  renderBoard();
  refreshEvaluation(null, null);   // tree positions have no stored engine data -- always live
}

async function loadGames(ticket) {
  const res = await fetch(`/api/games?${filterParams({ epd: state.epd })}`);
  const { games } = await res.json();
  if (ticket !== undefined && ticket !== loadTicket) return;   // superseded
  const box = $('games');
  box.innerHTML = games.length ? '' : '<div class="empty">No games.</div>';
  for (const g of games) {
    const div = document.createElement('div');
    div.className = 'game';
    div.innerHTML = `
      <button class="open-game" data-id="${g.game_id}">open</button>
      <a href="https://lichess.org/${g.game_id}/${g.my_color}#${g.ply}" target="_blank">${g.game_id}</a>
      <span class="res-${g.result}">${g.result}</span>
      ${g.is_disaster ? '<span class="badge">disaster</span>' : ''}
      <span class="meta">${g.my_color} · ${g.my_rating} vs ${g.opp_rating} ${g.opp_name} ·
        ${g.speed} ${g.time_control} · ${g.played}</span>`;
    div.querySelector('.open-game').onclick = () => openGame(g.game_id, g.ply);
    box.appendChild(div);
  }
}

function advance(move) {
  state.history.push({ epd: state.epd, san: move.san });
  state.epd = move.epd_after;
  state.fen = fenFromEpd(move.epd_after);
  state.lastMove = [move.uci.slice(0, 2), move.uci.slice(2, 4)];
  load();
}

/* ---------------------------------------------------------------- game mode */

async function openGame(gameId, jumpToPly) {
  const res = await fetch(`/api/game/${gameId}`);
  const data = await res.json();
  if (data.error) { console.error(data); return; }
  state.mode = 'game';
  state.game = { info: data.game, moves: data.moves, idx: -1 };
  state.variation = null;
  state.orientation = data.game.my_color;
  if (jumpToPly) state.game.idx = Math.min(jumpToPly - 1, data.moves.length - 1);
  $('tree-view').hidden = true;
  $('game-view').hidden = false;
  $('exit-game').hidden = false;
  $('analyse').disabled = false;
  $('analyse-status').textContent = data.analysed_plies
    ? `analysed ${data.analysed_plies}/${data.total_plies} positions` : '';
  renderGame();
}

function exitGame() {
  state.mode = 'tree';
  state.game = null;
  state.variation = null;
  state.bestShape = [];
  $('tree-view').hidden = false;
  $('game-view').hidden = true;
  $('exit-game').hidden = true;
  load();
}

function annotation(m) {
  if (!m.is_mine || !m.classification) return '';
  return { blunder: '??', mistake: '?', inaccuracy: '?!' }[m.classification] ?? '';
}

function fmtCp(cp, mate) {
  if (cp === null || cp === undefined) return '';
  if (mate !== null && mate !== undefined) return `#${mate}`;
  if (Math.abs(cp) >= 10000) return cp < 0 ? '#-0' : '#0';
  return (cp / 100).toFixed(2);
}

function evalText(m) { return fmtCp(m.cp_after, m.mate_after); }

/* The engine's move for the position *before* this ply, and what it was worth. Shown only
   when it differs from what was played — otherwise the played move already was the best. */
function bestInfo(m) {
  if (!m.best_san || m.best_san === m.san) return null;
  return { san: m.best_san, uci: m.best_uci, ev: fmtCp(m.cp_before, m.mate_before),
           depth: m.depth, verified: m.verified };
}

/* The ply number (1-indexed, White's 1st move = 1) the *next* variation move would be. Mainline
   plies already carry their own `ply` field from the DB; a variation continues that numbering
   from wherever it branched off, so "N." / "N..." labels line up with the mainline's. */
function variationNextPly(variation) {
  const basePly = variation.fromIdx >= 0 ? state.game.moves[variation.fromIdx].ply : 0;
  return basePly + variation.line.length + 1;
}

function renderGame() {
  const { info, moves, idx } = state.game;
  const cur = idx >= 0 ? moves[idx] : null;
  const varLast = state.variation ? state.variation.line[state.variation.line.length - 1] : null;
  state.epd = varLast ? varLast.epd : (cur ? cur.epd_after : START_EPD);
  state.fen = fenFromEpd(state.epd);
  state.lastMove = varLast
    ? [varLast.uci.slice(0, 2), varLast.uci.slice(2, 4)]
    : (cur ? [cur.uci.slice(0, 2), cur.uci.slice(2, 4)] : undefined);
  // Cleared until loadGameLegal() resolves for this exact position, below -- otherwise a
  // drag could briefly use the previous position's dests during the fetch.
  state.legal = [];

  $('node-summary').innerHTML =
    `<b>${info.game_id}</b> · ${info.my_color} · <span class="res-${info.result}">${info.result}</span>
     · ${info.speed} ${info.time_control} · ${info.played}`;

  $('game-header').innerHTML = `
    <div><b>${info.opening_name ?? '—'}</b> <span class="tag">${info.opening_family ?? ''}</span></div>
    <div class="meta">me ${info.my_rating} vs ${info.opp_name} ${info.opp_rating} ·
      ${info.status} · book exit ply ${info.book_exit_ply ?? '–'} ·
      <a href="https://lichess.org/${info.game_id}/${info.my_color}#${cur ? cur.ply : 1}"
         target="_blank">open on lichess</a></div>
    <div class="meta">move ${idx + 1} of ${moves.length}</div>`;

  const box = $('game-moves');
  box.innerHTML = '';
  for (let i = 0; i < moves.length; i += 2) {
    const row = document.createElement('div');
    row.className = 'moverow';
    row.innerHTML = `<span class="num">${moves[i].move_number}.</span>`;
    for (const m of [moves[i], moves[i + 1]].filter(Boolean)) {
      const cls = ['mv'];
      if (m.ply - 1 === idx) cls.push('current');
      if (m.is_mine && m.classification) cls.push(`err-${m.classification}`);
      if (m.in_book) cls.push('book');
      const span = document.createElement('span');
      span.className = cls.join(' ');
      const best = bestInfo(m);
      const bestTag = best
        ? `<span class="best" title="engine preferred ${best.san} (${best.ev})${
             best.verified ? ` at depth ${best.depth}` : ' — quick search only'}">${best.san}</span>`
        : '';
      span.innerHTML = `<span class="played">${m.san}${annotation(m)}</span>${bestTag}` +
                       `<span class="ev">${evalText(m)}</span>`;
      span.title = m.is_mine && m.classification
        ? `${m.classification} — lost ${m.wp_loss.toFixed(1)}% win; best was ${m.best_san ?? '?'}`
        : (best ? `engine preferred ${best.san}` : '');
      span.onclick = () => { state.variation = null; state.game.idx = m.ply - 1; renderGame(); };
      row.appendChild(span);
    }
    box.appendChild(row);
  }
  const active = box.querySelector('.current');
  if (active) active.scrollIntoView({ block: 'nearest' });

  renderVariation();

  if (state.variation) {
    // Off the mainline: move_alternatives has nothing stored for a position no game ever
    // reached, so refreshEvaluation() always goes live here.
    const num = Math.ceil((variationNextPly(state.variation) - 1) / 2);
    const mover = (variationNextPly(state.variation) - 1) % 2 === 1 ? 'white' : 'black';
    $('movepath').innerHTML = varLast
      ? `${num}${mover === 'white' ? '.' : '...'} ${varLast.san} <span class="tag">variation</span>`
      : '';
    $('best-here').innerHTML = '';
    renderBoard();
    loadGameLegal();
    refreshEvaluation(null, null);
    return;
  }

  // The best move *in the position now shown* is the engine's choice for the next ply --
  // moves[idx].best_* describes the position before move idx, which is a board back.
  const next = moves[idx + 1];
  const alts = next?.alternatives ?? [];
  refreshEvaluation(alts, next);

  const curBest = cur ? bestInfo(cur) : null;
  $('movepath').innerHTML = cur
    ? `${cur.move_number}${cur.mover === 'white' ? '.' : '...'} ${cur.san}${annotation(cur)}` +
      (curBest ? ` <span class="best-inline">best was ${curBest.san} (${curBest.ev})</span>` : '')
    : 'start position';
  $('best-here').innerHTML = next?.best_san
    ? `best here: <b>${next.best_san}</b> <span class="ev">${fmtCp(next.cp_before, next.mate_before)}</span>` +
      (next.verified ? '' : ' <span class="tag">quick search</span>')
    : '';
  renderBoard();
  loadGameLegal();
}

/* Renders the variation block beneath the mainline move list -- moves played that diverge
   from what actually happened in the game. Clicking an earlier variation move truncates the
   line back to it (the same "click to jump" pattern as the mainline list above). */
function renderVariation() {
  const box = $('variation');
  const movesBox = $('variation-moves');
  if (!state.variation) { box.hidden = true; movesBox.innerHTML = ''; return; }
  box.hidden = false;
  movesBox.innerHTML = '';
  const basePly = state.variation.fromIdx >= 0 ? state.game.moves[state.variation.fromIdx].ply : 0;
  state.variation.line.forEach((m, i) => {
    const ply = basePly + i + 1;
    const num = Math.ceil(ply / 2);
    const span = document.createElement('span');
    span.className = 'mv variation-move' + (i === state.variation.line.length - 1 ? ' current' : '');
    const prefix = ply % 2 === 1 ? `${num}. ` : (i === 0 ? `${num}… ` : '');
    span.textContent = prefix + m.san;
    span.onclick = () => { state.variation.line = state.variation.line.slice(0, i + 1); renderGame(); };
    movesBox.appendChild(span);
  });
}

/* Fetches legal moves for whatever position renderGame() just put on the board -- mainline
   or variation, either way /api/game never carries this, only /api/position (tree mode)
   does. Ticket-guarded the same way loadTicket guards tree-mode loads: a fast sequence of
   moves must not let an older response's dests overwrite a newer position's. */
let gameLegalTicket = 0;

async function loadGameLegal() {
  const ticket = ++gameLegalTicket;
  const epd = state.epd;
  const res = await fetch(`/api/legal?epd=${encodeURIComponent(epd)}`);
  const data = await res.json();
  if (ticket !== gameLegalTicket || state.mode !== 'game' || state.epd !== epd) return;
  if (data.error) { console.error(data); return; }
  state.legal = data.legal || [];
  state.turnColor = data.turn;
  state.over = data.over;
  state.outcome = data.outcome;
  renderBoard();
}

/* Extends (or starts) a game-mode variation with a legal move that diverges from what the
   game actually played. Re-treading the exact mainline move just steps forward as before,
   keeping the stored evals/annotations instead of shadowing them with a redundant variation. */
function advanceGame(legalMove) {
  if (!state.variation) {
    const next = state.game.moves[state.game.idx + 1];
    if (next && next.uci === legalMove.uci) {
      state.game.idx += 1;
      renderGame();
      return;
    }
    state.variation = { fromIdx: state.game.idx, line: [] };
  }
  state.variation.line.push({
    san: legalMove.san, uci: legalMove.uci, epd: legalMove.epd_after, mover: state.turnColor,
  });
  renderGame();
}

function renderAlternatives(alts, next, meta) {
  const box = $('alternatives');
  if (!alts.length) { box.innerHTML = ''; return; }
  const colours = ['alt-1', 'alt-2', 'alt-3'];
  const depth = meta?.depth ?? alts[0].depth;
  // meta is only passed by refreshEvaluation() for a live /api/eval result -- a stored
  // move_alternatives row (analysed via "Analyse full game") never carries a cached flag.
  const sourceTag = meta ? `<span class="tag">${meta.cached ? 'cached' : 'live'}</span>` : '';
  box.innerHTML = '<div class="alt-title">engine top ' + alts.length +
    ` in this position <span class="tag">depth ${depth}</span>${sourceTag}</div>` +
    alts.map((a, i) => {
      const played = next && next.san === a.san ? '<span class="tag">played</span>' : '';
      return `<span class="alt ${colours[i] ?? ''}">${i + 1}. ${a.san}` +
             `<span class="ev">${fmtCp(a.cp, a.mate)}</span>${played}</span>`;
    }).join('');
}

/* The big number above the move lists: the current position's evaluation, White's point of
   view. `entry` is the top engine line (stored or live) -- its cp/mate already describe the
   *position*, not "after this move" (both src/fullgame.py and src/liveeval.py analyse the
   position before any candidate move, so rank-1's score is the root eval under best play). */
function scoreText(entry) {
  if (entry.mate != null) return `#${entry.mate}`;
  const v = entry.cp / 100;
  return (v > 0 ? '+' : '') + v.toFixed(2);
}

function scoreBucket(entry) {
  if (entry.mate != null) return entry.mate > 0 ? 'white' : 'black';
  if (entry.cp > 50) return 'white';
  if (entry.cp < -50) return 'black';
  return 'even';
}

function renderScoreBanner(entry, overOutcome) {
  const el = $('score-banner');
  if (overOutcome) {
    el.textContent = outcomeLabel(overOutcome);
    el.className = 'score-banner over';
    return;
  }
  if (!entry) {
    el.textContent = '…';
    el.className = 'score-banner pending';
    return;
  }
  el.textContent = scoreText(entry);
  el.className = 'score-banner ' + scoreBucket(entry);
}

/* One rule drives the top-3 panel and board arrows in both modes: if the position already
   has stored engine data (a mainline ply from a full-game "Analyse full game" run), show it
   instantly; otherwise ask the live engine (src/liveeval.py, via /api/eval) for a fresh
   depth-20 multipv-3 read. Ticket + AbortController mean a fast sequence of moves cancels a
   stale in-flight request rather than letting its result land after a newer position's. */
let evalTicket = 0;
let evalAbort = null;

async function refreshEvaluation(storedAlts, next) {
  if (state.over) {
    state.bestShape = [];
    $('alternatives').innerHTML = `<div class="alt-title">game over — ${outcomeLabel(state.outcome)}</div>`;
    renderScoreBanner(null, state.outcome);
    renderBoard();
    return;
  }
  if (storedAlts && storedAlts.length) {
    const brushes = ['green', 'blue', 'yellow'];
    state.bestShape = storedAlts.slice(0, 3).map((a, i) => ({
      orig: a.uci.slice(0, 2), dest: a.uci.slice(2, 4), brush: brushes[i] ?? 'grey',
    }));
    renderAlternatives(storedAlts, next);
    renderScoreBanner(storedAlts[0]);
    renderBoard();
    return;
  }

  const ticket = ++evalTicket;
  const epd = state.epd;
  if (evalAbort) evalAbort.abort();
  evalAbort = new AbortController();
  state.bestShape = [];
  $('alternatives').innerHTML = '<div class="alt-title analysing">analysing at depth 20…</div>';
  renderScoreBanner(null);
  renderBoard();

  let data;
  try {
    const res = await fetch(`/api/eval?epd=${encodeURIComponent(epd)}&depth=20&multipv=3`,
      { signal: evalAbort.signal });
    data = await res.json();
  } catch (e) {
    if (e.name === 'AbortError') return;   // superseded by a newer position
    console.error(e);
    return;
  }
  if (ticket !== evalTicket || state.epd !== epd) return;   // superseded
  if (data.error) { console.error(data); return; }

  if (data.over) {
    state.bestShape = [];
    $('alternatives').innerHTML = `<div class="alt-title">game over — ${outcomeLabel(data.outcome)}</div>`;
    renderScoreBanner(null, data.outcome);
    renderBoard();
    return;
  }
  const brushes = ['green', 'blue', 'yellow'];
  state.bestShape = data.moves.slice(0, 3).map((a, i) => ({
    orig: a.uci.slice(0, 2), dest: a.uci.slice(2, 4), brush: brushes[i] ?? 'grey',
  }));
  renderAlternatives(data.moves, next, { depth: data.depth, cached: data.cached });
  renderScoreBanner(data.moves[0]);
  renderBoard();
}

async function pollAnalysis(gameId) {
  const res = await fetch(`/api/analyse/${gameId}/status`);
  const s = await res.json();
  const el = $('analyse-status');
  if (s.status === 'running') {
    el.textContent = `analysing ${s.done}/${s.total} positions…`;
    setTimeout(() => pollAnalysis(gameId), 1500);
  } else if (s.status === 'complete') {
    el.textContent = `analysed ${s.done}/${s.total} positions`;
    $('analyse').disabled = false;
    // Reload the game so the freshly stored alternatives appear.
    if (state.mode === 'game' && state.game.info.game_id === gameId) {
      const idx = state.game.idx;
      const data = await (await fetch(`/api/game/${gameId}`)).json();
      state.game = { info: data.game, moves: data.moves, idx };
      renderGame();
    }
  } else if (s.status === 'failed') {
    el.textContent = 'analysis failed — see server log';
    $('analyse').disabled = false;
  } else {
    el.textContent = '';
    $('analyse').disabled = false;
  }
}

async function startAnalysis() {
  if (state.mode !== 'game') return;
  const gameId = state.game.info.game_id;
  $('analyse').disabled = true;
  $('analyse-status').textContent = 'starting…';
  await fetch(`/api/analyse/${gameId}`, { method: 'POST' });
  pollAnalysis(gameId);
}

function step(delta) {
  if (state.mode !== 'game') {
    if (delta < 0) back();
    return;
  }
  if (state.variation) {
    // Only backward has meaning here: there's no stored "future" beyond the last move
    // played in the variation to step forward into.
    if (delta < 0) {
      state.variation.line.pop();
      if (!state.variation.line.length) state.variation = null;
      renderGame();
    }
    return;
  }
  const n = state.game.moves.length;
  state.game.idx = Math.max(-1, Math.min(n - 1, state.game.idx + delta));
  renderGame();
}

function jump(to) {
  if (state.mode !== 'game') { if (to === 'start') reset(); return; }
  state.variation = null;
  state.game.idx = to === 'start' ? -1 : state.game.moves.length - 1;
  renderGame();
}

/* ---------------------------------------------------------------- shared */

function back() {
  const prev = state.history.pop();
  if (!prev) return;
  state.epd = prev.epd;
  state.fen = fenFromEpd(prev.epd);
  state.lastMove = undefined;
  load();
}

function reset() {
  state.history = [];
  state.epd = START_EPD;
  state.fen = fenFromEpd(START_EPD);
  state.lastMove = undefined;
  load();
}

/* Squares a piece can legally be dragged to: every legal move in the position now shown,
   in either mode (state.legal, from /api/position in tree mode or /api/legal in game mode)
   -- not only moves some game actually played. The frontend still computes no chess rules
   itself, it just gets the full legal-move list from python-chess instead of a filtered
   one. Dropping anywhere else is simply not possible; chessground itself blocks it. */
function movesToDests(moveList) {
  const dests = new Map();
  for (const m of moveList || []) {
    const orig = m.uci.slice(0, 2), dest = m.uci.slice(2, 4);
    if (!dests.has(orig)) dests.set(orig, []);
    if (!dests.get(orig).includes(dest)) dests.get(orig).push(dest);
  }
  return dests;
}

function onPieceDropped(orig, dest) {
  const uci = orig + dest;
  // A promotion move's uci is 5 characters (e7e8q) and up to four legal moves share the
  // same orig/dest, one per promotion piece -- ambiguous drops open a picker instead of
  // silently defaulting to one piece.
  const legalMatches = (state.legal || []).filter((m) => m.uci.startsWith(uci));
  if (!legalMatches.length) { renderBoard(); return; }
  const resolve = (finalUci) => {
    const legalMove = legalMatches.find((m) => m.uci === finalUci) || legalMatches[0];
    if (state.mode === 'tree') {
      // Prefer the stats row for this exact move when one exists -- same epd_after
      // (stamped in load()), but keeps the row's san/history label behaviour unchanged.
      const statsMove = (state.currentMoves || []).find((m) => m.uci === legalMove.uci);
      advance(statsMove || legalMove);
    } else if (state.mode === 'game') {
      advanceGame(legalMove);
    }
  };
  if (legalMatches.length > 1) {
    showPromotionPicker(dest, state.turnColor, (piece) => resolve(uci + piece));
  } else {
    resolve(legalMatches[0].uci);
  }
}

/* Promotion picker: an absolutely-positioned Q/R/B/N overlay on the destination square,
   stacked into the board (never off the edge) since the destination is always the back
   rank. Cancelling (click elsewhere) reverts the board -- chessground has already moved the
   piece visually since the square was in `dests`, so a plain renderBoard() puts it back. */
let promoCancel = null;

function pieceGlyph(piece, color) {
  const white = color === 'white';
  return { q: white ? '♕' : '♛', r: white ? '♖' : '♜',
           b: white ? '♗' : '♝', n: white ? '♘' : '♞' }[piece];
}

function showPromotionPicker(square, color, onPick) {
  closePromotionPicker();
  const rect = $('board').getBoundingClientRect();
  const size = rect.width / 8;
  const file = square.charCodeAt(0) - 97;
  const rank = parseInt(square[1], 10) - 1;
  const col = state.orientation === 'white' ? file : 7 - file;
  const row = state.orientation === 'white' ? 7 - rank : rank;
  const dir = row === 0 ? 1 : -1;   // stack away from the edge, into the board

  const el = $('promo');
  el.innerHTML = '';
  el.hidden = false;
  ['q', 'r', 'b', 'n'].forEach((piece, i) => {
    const btn = document.createElement('button');
    btn.className = 'promo-piece';
    btn.style.left = `${rect.left + col * size}px`;
    btn.style.top = `${rect.top + (row + dir * i) * size}px`;
    btn.style.width = `${size}px`;
    btn.style.height = `${size}px`;
    btn.textContent = pieceGlyph(piece, color);
    btn.onclick = (e) => { e.stopPropagation(); closePromotionPicker(); onPick(piece); };
    el.appendChild(btn);
  });
  promoCancel = (e) => {
    if (!el.contains(e.target)) { closePromotionPicker(); renderBoard(); }
  };
  setTimeout(() => document.addEventListener('click', promoCancel), 0);
}

function closePromotionPicker() {
  const el = $('promo');
  el.hidden = true;
  el.innerHTML = '';
  if (promoCancel) { document.removeEventListener('click', promoCancel); promoCancel = null; }
}

function renderBoard() {
  // Both modes now source dests from state.legal -- tree mode from /api/position, game mode
  // from /api/legal (loadGameLegal) -- so this no longer needs a mode branch.
  const dests = movesToDests(state.legal);
  const turnColor = state.turnColor;

  const cfg = {
    fen: state.fen,
    orientation: state.orientation,
    viewOnly: false,
    coordinates: true,
    lastMove: state.lastMove,
    // Chessground tracks its own `turnColor`, separate from `movable.color`, and gates
    // whether a piece can even be picked up on the two matching (see `Xe()` in the vendored
    // source). It only updates turnColor itself when *it* applies a move via its own
    // drag/click flow -- every position change driven by us instead (arrow keys, table
    // clicks, tree navigation, opening a game) bypasses that, so turnColor silently goes
    // stale unless we set it explicitly on every render. Omitting this was the root cause
    // of drags working sometimes and not others, unpredictably, depending on whatever
    // chessground last did internally.
    turnColor,
    drawable: { enabled: false, autoShapes: state.bestShape ?? [] },
    movable: {
      free: false,
      color: dests.size ? turnColor : undefined,
      dests,
      showDests: true,
      events: { after: onPieceDropped },
    },
    // Premoves are chessground's "queue a move for after the opponent replies" feature,
    // for live play. There is no opponent here and no clock, so a premove has no meaning
    // -- and left at its default of enabled, it both drew misleading extra dots (every
    // pseudo-legal destination, not just the ones in the data) and could double-fire
    // `movable.events.after` on drop. Off entirely.
    premovable: { enabled: false },
    predroppable: { enabled: false },
  };
  if (board) {
    board.set(cfg);
    // chessground does not reliably apply `orientation` through set() when a new fen is
    // passed in the same config, which lets state and board drift apart \u2014 the symptom is
    // a flip that appears to do nothing because it is correcting the drift. Drive the
    // orientation through the dedicated API and reconcile against the board's own state.
    if (board.state.orientation !== state.orientation) board.toggleOrientation();
  } else {
    board = Chessground($('board'), cfg);
  }
  window.__cg = board;
  window.__cgState = { turnColor: board.state.turnColor, movableColor: board.state.movable.color,
    dests: [...(board.state.movable.dests ?? [])], cfgTurnColor: cfg.turnColor };
  $('flip').textContent = state.orientation === 'white'
    ? '\u21c5 flip board (white)' : '\u21c5 flip board (black)';
  if (state.mode === 'tree') {
    $('movepath').textContent = state.history.map((h, i) =>
      (i % 2 === 0 ? `${i / 2 + 1}.` : '') + h.san).join(' ') || 'start position';
  }
}

/* Filters cascade: after any change the other dropdowns are rebuilt from what actually
   co-occurs in the data, so impossible combinations (blitz at 1+1) cannot be selected. */
async function refreshFilters(changed) {
  const [optsRes, repeatsRes] = await Promise.all([
    fetch(`/api/filters?${filterParams()}`),
    fetch('/api/repeats'),
  ]);
  const opts = await optsRes.json();
  const { mistakes, low_winrate } = await repeatsRes.json();

  for (const [key, values] of Object.entries(opts)) {
    const sel = $(`f-${key}`);
    if (!sel || key === changed) continue;
    const keep = sel.value;
    sel.innerHTML = '<option value="">any</option>';
    for (const v of values) {
      const o = document.createElement('option');
      o.value = v; o.textContent = v;
      sel.appendChild(o);
    }
    sel.value = values.includes(keep) ? keep : '';
  }

  const rs = $('f-repeat');
  const keepRepeat = rs.value;
  rs.innerHTML = '<option value="">any</option>';
  // Two groups: positions with a classified error 3+ times, and positions that just score
  // badly (<45%) 2+ times whether or not any single move there was ever flagged.
  const groups = [['Repeated mistakes', mistakes], ['Low win rate (<45%)', low_winrate]];
  for (const [label, rows] of groups) {
    if (!rows.length) continue;
    const og = document.createElement('optgroup');
    og.label = label;
    for (const r of rows) {
      const o = document.createElement('option');
      o.value = r.key; o.textContent = r.label;
      o.dataset.epd = r.epd; o.dataset.color = r.color;
      og.appendChild(o);
    }
    rs.appendChild(og);
  }
  rs.value = keepRepeat;
}

async function onFilterChange(ev) {
  const changed = ev?.target?.id?.replace('f-', '');
  // Filters describe which games are in scope, so changing one while a game is open has to
  // return to the tree. Otherwise `load()` short-circuits in game mode, the games list is
  // never rebuilt, and the hidden list keeps serving stale rows.
  if (state.mode === 'game') exitGame();
  // Selecting a repeated mistake jumps the board to the position it happens in.
  if (changed === 'repeat' && ev.target.value) {
    const opt = ev.target.selectedOptions[0];
    if (opt?.dataset.epd) {
      if (state.mode === 'game') exitGame();
      state.history = [];
      state.epd = opt.dataset.epd;
      state.fen = fenFromEpd(state.epd);
      state.lastMove = undefined;
      // Show the board from the side that actually played into this problem position --
      // load()'s colour-filter check only overrides this when that filter is also set.
      if (opt.dataset.color) state.orientation = opt.dataset.color;
    }
  }
  await refreshFilters(changed);
  load();
}

$('back').onclick = () => step(-1);
$('fwd').onclick = () => step(1);
$('start').onclick = () => jump('start');
$('end').onclick = () => jump('end');
$('exit-game').onclick = exitGame;
$('analyse').onclick = startAnalysis;
$('back-to-game').onclick = () => { state.variation = null; renderGame(); };
function flipBoard() {
  state.orientation = state.orientation === 'white' ? 'black' : 'white';
  renderBoard();
}
$('flip').onclick = flipBoard;
async function resetFilters() {
  for (const f of filterIds) $(`f-${f}`).value = '';
  await refreshFilters();
  load();
}
$('reset').onclick = resetFilters;

document.addEventListener('keydown', (e) => {
  if (e.target.tagName === 'SELECT' || e.target.tagName === 'INPUT') return;
  const handlers = {
    ArrowLeft: () => step(-1), ArrowRight: () => step(1),
    Home: () => jump('start'), End: () => jump('end'),
    Escape: () => {
      if (state.mode !== 'game') return;
      if (state.variation) { state.variation = null; renderGame(); return; }
      exitGame();
    },
    f: flipBoard, F: flipBoard,
  };
  const fn = handlers[e.key];
  if (fn) { e.preventDefault(); fn(); }
});

for (const f of filterIds) $(`f-${f}`).onchange = onFilterChange;
await refreshFilters();
await load();
