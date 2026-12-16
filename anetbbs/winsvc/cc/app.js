// ANetBBS Control Center window. Talks only to the tray process that
// served it (same origin); see anetbbs/winsvc/tray.py.
'use strict';

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
};
let state = null;
let busy = false;
let page = 'live';

const LINKS = {
  users: ['Users', 'Add, edit and ban callers, reset passwords and set security levels and time limits.'],
  doors: ['Doors', 'Install and set up door games: native Windows doors, DOS doors through DOSBox-X, and the built-in games.'],
  messages: ['Messages', 'Message boards, their order, moderators and who may read and post in each.'],
  files: ['Files', 'File areas and categories, the upload queue and file bulletins.'],
  networks: ['Networks', 'Echomail and netmail: FTN networks, BinkP links, areas and the hub.'],
  backups: ['Backups', 'Make a backup now, download one, or restore the board from one.'],
  settings: ['Settings', "The board's name, new-user rules, login screens and every other setting."],
};

// ── preferences ──
function applyPrefs() {
  const mode = localStorage.getItem('mode') || 'dark';
  const theme = localStorage.getItem('theme') || 'Phosphor';
  document.body.dataset.mode = mode;
  document.body.dataset.theme = theme;
  $('theme').value = theme;
  $('mode').textContent = mode === 'dark' ? 'Light mode' : 'Dark mode';
  // The call clock reads its colors once when drawn: redraw it now.
  if (state) renderClock(state.live);
}
$('theme').addEventListener('change', (e) => { localStorage.setItem('theme', e.target.value); applyPrefs(); });
$('mode').addEventListener('click', () => {
  localStorage.setItem('mode', document.body.dataset.mode === 'dark' ? 'light' : 'dark');
  applyPrefs();
});

// ── server calls ──
async function getJSON(url) {
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}
async function post(url, body) {
  const r = await fetch(url, {
    method: 'POST', cache: 'no-store',
    headers: { 'Content-Type': 'application/json', 'X-Control-Center': '1' },
    body: JSON.stringify(body || {}),
  });
  return r.json();
}
let toastTimer = null;
function toast(msg, bad) {
  const t = $('toast');
  t.textContent = msg;
  t.className = bad ? 'toast bad' : 'toast';
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 6000);
}
async function act(action, program, label) {
  if (busy) return;
  busy = true;
  render();
  toast(label || 'Working…');
  try {
    const r = await post('/api/action', { action, program });
    toast(r.message || (r.ok ? 'Done' : 'That did not work'), !r.ok);
  } catch (e) {
    toast(`The Control Center lost its connection: ${e.message}`, true);
  }
  busy = false;
  refresh();
}
function openWeb(pageName, suffix) {
  post('/api/open-web', { page: pageName, suffix: suffix || '' });
}

// ── formatting ──
function ago(iso) {
  if (!iso) return '';
  const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  return dur(s);
}
function dur(s) {
  s = Math.floor(s);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}
function clockTime(iso) {
  if (!iso) return '';
  return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

// ── rendering ──
function render() {
  const st = state || {};
  const svc = st.service;
  const progs = st.programs || [];
  const live = st.live;
  const running = svc === 'RUNNING';
  const pending = svc === 'START_PENDING' || svc === 'STOP_PENDING';
  const fatal = progs.filter((p) => p.state === 'FATAL');

  if (st.board) {
    $('bbs-name').textContent = st.board.name;
    document.title = `${st.board.name} · ANetBBS Control Center`;
  }
  $('version').textContent = live ? `v${String(live.version).replace(/^v/, '')}` : '';

  let cls, status, headline, lede;
  if (!state) {
    cls = 'st-off'; status = 'Checking'; headline = 'Looking for your BBS…'; lede = '';
  } else if (svc === null || svc === undefined) {
    cls = 'st-bad'; status = 'Not installed'; headline = 'The ANetBBS service is missing.';
    lede = 'Run the ANetBBS installer again to put the service back. Your board data is kept.';
  } else if (pending || busy) {
    cls = 'st-busy'; status = svc === 'STOP_PENDING' ? 'Shutting down' : 'Starting';
    headline = svc === 'STOP_PENDING' ? 'Shutting the BBS down…' : 'Bringing the BBS up…';
    lede = 'This takes a few seconds.';
  } else if (!running) {
    cls = 'st-off'; status = 'Shut down'; headline = 'Your BBS is off the air.';
    lede = 'Nobody can call in. Press Start BBS to bring it back.';
  } else if (fatal.length) {
    cls = 'st-bad'; status = 'Online · needs attention';
    headline = 'Your BBS is on the air, with a problem.';
    lede = `${fatal.map((p) => p.description).join(', ')} keeps failing to start. Open Services to read its log.`;
  } else {
    cls = 'st-on'; status = 'Online · accepting calls'; headline = 'Your BBS is on the air.';
    const up = progs.filter((p) => p.state === 'RUNNING').length;
    const nodes = live ? live.nodes.length : 0;
    lede = `${up} service${up === 1 ? '' : 's'} running, ${nodes} caller${nodes === 1 ? '' : 's'} on a terminal node right now.`;
  }
  const hero = document.querySelector('[data-view="live"]');
  hero.classList.remove('st-on', 'st-off', 'st-busy', 'st-bad');
  hero.classList.add(cls);
  $('status-text').textContent = status;
  $('headline').textContent = headline;
  $('lede').textContent = lede;

  const installed = svc !== null && svc !== undefined;
  $('btn-start').disabled = busy || pending || running || !installed;
  $('btn-start').title = running ? 'The BBS is already running' : '';
  $('btn-restart').disabled = busy || pending || !running;
  $('btn-services').disabled = busy || pending || !running;
  $('btn-stop').disabled = busy || pending || !running;

  renderFirewall(st.firewall);
  renderStats(live);
  renderClock(live);
  renderNodes(live, running);
  renderPatch(live, st.board);
  renderCallers(live);
  renderServices(progs, running);
}

function renderFirewall(fw) {
  const alert = $('fw-alert');
  const status = $('fw-status');
  if (!fw) {
    alert.hidden = true;
    status.textContent = '';
    return;
  }
  const where = fw.reach === 'internet' ? 'the whole internet' : 'your local network';
  if (fw.ok) {
    alert.hidden = true;
    status.className = 'fw-ok';
    status.textContent = `The firewall matches the services you run: open to ${where}.`;
    return;
  }
  const parts = [];
  if (fw.missing.length) parts.push(`not open yet: ${fw.missing.join(', ')}`);
  if (fw.extra.length) parts.push(`no longer needed: ${fw.extra.join(', ')}`);
  const text = `The Windows Firewall doesn't match the services you run (${parts.join('; ')}). Callers can't reach a service until its port is open.`;
  alert.hidden = false;
  $('fw-alert-text').textContent = text;
  status.className = 'fw-bad';
  status.textContent = text;
}
$('fw-fix').addEventListener('click', async () => {
  const r = await post('/api/firewall', {});
  toast(r.message, !r.ok);
});

function renderStats(live) {
  const box = $('stats');
  box.replaceChildren();
  const t = live ? live.totals : null;
  const calls = live ? live.calls_by_hour.reduce((a, b) => a + b, 0) : null;
  const items = [
    [t ? t.terminal_online : '–', 'on terminal nodes'],
    [t ? t.web_online : '–', 'on the web'],
    [calls === null ? '–' : calls, 'calls, last 24 h'],
    [t ? t.new_posts_24h : '–', 'new posts, last 24 h'],
    [t ? t.users : '–', 'users'],
  ];
  for (const [v, k] of items) {
    const d = el('div');
    d.append(el('b', '', String(v)), el('span', '', k));
    box.append(d);
  }
}

function renderClock(live) {
  const svg = $('clock');
  const NS = 'http://www.w3.org/2000/svg';
  const hours = live ? live.calls_by_hour : new Array(24).fill(0);
  const max = Math.max(1, ...hours);
  const total = hours.reduce((a, b) => a + b, 0);
  const style = getComputedStyle(document.body);
  const accent = style.getPropertyValue('--accent').trim();
  const line = style.getPropertyValue('--line').trim();
  const muted = style.getPropertyValue('--muted').trim();
  const head = style.getPropertyValue('--head').trim();
  svg.replaceChildren();
  const add = (tag, attrs, text) => {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    if (text !== undefined) n.textContent = text;
    svg.append(n);
    return n;
  };
  add('circle', { cx: 120, cy: 120, r: 54, fill: 'none', stroke: line });
  add('circle', { cx: 120, cy: 120, r: 108, fill: 'none', stroke: line, 'stroke-opacity': 0.5 });
  hours.forEach((n, h) => {
    const a = (h / 24) * Math.PI * 2 - Math.PI / 2;
    const r2 = 62 + (n / max) * 34;   // stays inside the 00/06/12/18 labels
    add('line', {
      x1: 120 + Math.cos(a) * 60, y1: 120 + Math.sin(a) * 60,
      x2: 120 + Math.cos(a) * Math.max(r2, 63), y2: 120 + Math.sin(a) * Math.max(r2, 63),
      stroke: n ? accent : line, 'stroke-width': 7, 'stroke-linecap': 'round',
    }).append(Object.assign(document.createElementNS(NS, 'title'), { textContent: `${String(h).padStart(2, '0')}:00 · ${n} call${n === 1 ? '' : 's'}` }));
  });
  add('text', { x: 120, y: 118, 'text-anchor': 'middle', fill: head, 'font-size': 30, 'font-weight': 700 }, String(total));
  add('text', { x: 120, y: 138, 'text-anchor': 'middle', fill: muted, 'font-size': 11 }, 'calls');
  for (const [x, y, anchor, label] of [[120, 9, 'middle', '00'], [236, 123, 'end', '06'], [120, 238, 'middle', '12'], [4, 123, 'start', '18']]) {
    add('text', { x, y, 'text-anchor': anchor, fill: muted, 'font-size': 9 }, label);
  }
  if (!live) { $('clock-note').textContent = 'Shown while the BBS is running'; return; }
  const peak = hours.indexOf(Math.max(...hours));
  $('clock-note').textContent = total
    ? `Busiest ${String(peak).padStart(2, '0')}:00–${String((peak + 1) % 24).padStart(2, '0')}:00 · ${hours[peak]} call${hours[peak] === 1 ? '' : 's'}`
    : 'No calls in the last 24 hours';
}

function renderNodes(live, running) {
  const box = $('nodes');
  box.replaceChildren();
  if (!live || !live.nodes.length) {
    box.append(el('div', 'empty-note', running
      ? 'No one is on a terminal node right now. Callers show up here the moment they connect.'
      : 'Nodes show up here while the BBS is running.'));
    return;
  }
  for (const n of live.nodes) {
    const card = el('article', 'node');
    const top = el('div', 'top');
    const who = el('div', 'who');
    who.append(el('b', '', n.username), el('span', '', [n.page, n.action].filter(Boolean).join(' · ') || 'Logging in'));
    top.append(el('span', 'ini', (n.username || '?').slice(0, 1).toUpperCase()), who, el('span', 'slot', `Node ${n.slot}`));
    const screen = el('div', 'screen');
    if (n.html) {
      // Rendered by the BBS's own screen mirror, the same HTML the web
      // admin's node spy shows. This page's CSP blocks any script in it.
      screen.innerHTML = n.html;
      requestAnimationFrame(() => { screen.scrollTop = screen.scrollHeight; });
    } else {
      screen.classList.add('empty');
      screen.textContent = 'No screen yet';
    }
    const foot = el('div', 'foot');
    const bank = el('div', 'bank');
    const track = el('div', 'track');
    const fill = el('div', 'fill');
    const b = n.bank || { unlimited: true };
    let label;
    if (b.unlimited) {
      fill.style.width = '100%';
      label = `On for ${ago(n.started_at)} · no time limit`;
    } else {
      const left = Math.max(0, b.limit - b.used) + (b.bank || 0);
      fill.style.width = `${Math.min(100, (left / Math.max(1, b.limit)) * 100)}%`;
      label = `On for ${ago(n.started_at)} · ${left} min left today`;
    }
    track.append(fill);
    bank.append(track, el('span', '', label));
    const watch = el('a', '', 'Watch');
    watch.href = '#';
    watch.addEventListener('click', (e) => { e.preventDefault(); openWeb('nodespy', String(n.slot)); });
    foot.append(bank, el('span', 'proto', n.protocol || '?'), watch);
    card.append(top, screen, foot);
    box.append(card);
  }
}

function renderPatch(live, board) {
  const box = $('patch');
  box.replaceChildren();
  const reach = $('reach');
  reach.textContent = '';
  if (!live) {
    box.append(el('span', 'muted', 'Listeners are checked while the BBS is running.'));
    return;
  }
  for (const s of live.services) {
    for (const p of s.ports || []) {
      const j = el('div', `jack${p.up ? ' up' : ''}`);
      const d = el('div');
      d.append(el('b', '', p.name), el('span', '', `${p.proto} ${p.port}`));
      j.append(el('i'), d);
      j.title = `${s.label}: ${p.up ? 'listening' : 'not listening'}`;
      box.append(j);
    }
  }
  if (board) reach.textContent = `Web admin on port ${board.web_port}`;
}

function renderCallers(live) {
  const box = $('callers');
  box.replaceChildren();
  if (!live || !live.recent_callers.length) {
    box.append(el('span', 'muted', live ? 'No calls yet.' : 'Shown while the BBS is running.'));
    return;
  }
  for (const c of live.recent_callers) {
    const l = el('div', 'line');
    // Not class "t": that's the table class, whose width: 100% made the
    // time column eat whatever space the name left and staggered the rows.
    l.append(el('span', 'when', clockTime(c.started_at)), el('span', 'p', c.protocol || ''),
      el('span', 'who', `${c.username}${c.duration_seconds ? ` · ${dur(c.duration_seconds)}` : ''}`));
    box.append(l);
  }
}

function renderServices(progs, running) {
  const body = $('svc-rows');
  body.replaceChildren();
  if (!running) {
    const tr = el('tr');
    const td = el('td', 'muted', 'The services run inside the BBS. Start the BBS to see and change them.');
    td.colSpan = 5;
    tr.append(td);
    body.append(tr);
  }
  const logSel = $('log-name');
  const keep = logSel.value;
  logSel.replaceChildren();
  for (const p of progs) {
    const tr = el('tr');
    const name = el('td');
    name.append(el('b', '', p.description), el('span', 'desc', p.name));
    const stTd = el('td');
    stTd.append(el('span', `pill ${p.state}`, p.state.toLowerCase()));
    const enTd = el('td');
    const box = el('input');
    box.type = 'checkbox';
    box.checked = !!p.enabled;
    box.disabled = busy || p.name === 'web';
    box.title = p.name === 'web' ? 'The web server always runs: the BBS needs it' : '';
    box.addEventListener('change', () => act(box.checked ? 'program_enable' : 'program_disable', p.name,
      `${box.checked ? 'Turning on' : 'Turning off'} ${p.description}…`));
    enTd.append(box);
    const btns = el('td');
    const mk = (label, action, disabled) => {
      const b = el('button', 'small', label);
      b.type = 'button';
      b.disabled = busy || disabled;
      b.addEventListener('click', () => act(action, p.name, `${label}: ${p.description}…`));
      btns.append(b);
    };
    const on = p.state === 'RUNNING' || p.state === 'STARTING' || p.state === 'BACKOFF';
    mk('Start', 'program_start', on);
    mk('Restart', 'program_restart', !on);
    mk('Stop', 'program_stop', !on || p.name === 'web');
    tr.append(name, stTd, el('td', '', p.state === 'RUNNING' ? dur(p.uptime) : ''), enTd, btns);
    body.append(tr);
    const o = el('option', '', p.description);
    o.value = p.name;
    logSel.append(o);
  }
  if (keep) logSel.value = keep;
}

async function loadLog() {
  const name = $('log-name').value;
  if (!name) { $('log').textContent = 'Start the BBS to read its logs.'; return; }
  const r = await getJSON(`/api/log?name=${encodeURIComponent(name)}&lines=400`);
  const pre = $('log');
  pre.textContent = r.text || '(empty)';
  pre.scrollTop = pre.scrollHeight;
}

// ── navigation ──
function show(name) {
  page = name;
  for (const b of document.querySelectorAll('#rail button')) b.classList.toggle('on', b.dataset.page === name);
  const view = LINKS[name] ? 'link' : name;
  for (const s of document.querySelectorAll('main > section')) s.hidden = s.dataset.view !== view;
  if (LINKS[name]) {
    const [title, text] = LINKS[name];
    $('link-title').textContent = title;
    $('link-text').textContent = text;
    const running = state && state.service === 'RUNNING';
    $('link-open').disabled = !running;
    $('link-note').textContent = running
      ? 'Opens in your web browser, signed in as a sysop account.'
      : 'The web admin is part of the BBS: start the BBS first.';
  }
  if (name === 'services') loadLog().catch(() => {});
}
for (const b of document.querySelectorAll('#rail button')) b.addEventListener('click', () => show(b.dataset.page));
$('link-open').addEventListener('click', () => openWeb(page));
for (const a of document.querySelectorAll('[data-web]')) {
  a.addEventListener('click', (e) => { e.preventDefault(); openWeb(a.dataset.web, a.dataset.suffix); });
}
$('btn-start').addEventListener('click', () => act('start', null, 'Starting the BBS…'));
$('btn-restart').addEventListener('click', () => act('restart', null, 'Restarting the BBS…'));
$('btn-services').addEventListener('click', () => act('restart_services', null, 'Restarting every service…'));
$('btn-stop').addEventListener('click', () => {
  const n = state && state.live ? state.live.nodes.length : 0;
  const warn = n ? `\n\n${n} caller${n === 1 ? ' is' : 's are'} online and will be disconnected.` : '';
  if (window.confirm(`Shut down the BBS? Nobody will be able to call in until you start it again.${warn}`)) {
    act('stop', null, 'Shutting the BBS down…');
  }
});
$('log-refresh').addEventListener('click', () => loadLog().catch(() => {}));
$('log-name').addEventListener('change', () => loadLog().catch(() => {}));
for (const b of document.querySelectorAll('[data-reach]')) {
  b.addEventListener('click', async () => {
    const r = await post('/api/firewall', { reach: b.dataset.reach });
    toast(r.message, !r.ok);
  });
}

// ── updates ──
$('upd-check').addEventListener('click', async () => {
  $('upd-check').disabled = true;
  $('upd-text').textContent = 'Checking…';
  try {
    const r = await post('/api/update/check');
    if (!r.ok) {
      $('upd-text').textContent = r.message;
    } else {
      $('upd-current').textContent = `Installed: ${r.current}`;
      if (r.newer && r.has_installer) {
        const from = r.source ? ` (from ${r.source})` : '';
        $('upd-text').textContent = `ANetBBS ${r.latest} is available${from}. Installing it restarts the BBS; callers online are disconnected. Windows asks you to confirm.`;
        $('upd-install').hidden = false;
      } else if (r.newer) {
        $('upd-text').textContent = `ANetBBS ${r.latest} is out, but its Windows installer is not on the update server yet.`;
      } else {
        $('upd-text').textContent = `You have the newest release (${r.current}).`;
      }
    }
  } catch (e) {
    $('upd-text').textContent = `Could not check: ${e.message}`;
  }
  $('upd-check').disabled = false;
});
$('upd-install').addEventListener('click', async () => {
  $('upd-install').disabled = true;
  $('upd-text').textContent = 'Downloading and checking the update…';
  let r;
  try {
    r = await post('/api/update/install');
  } catch (e) {
    r = { ok: false, message: `Could not start the update: ${e.message}` };
  }
  $('upd-text').textContent = r.message;
  if (r.ok) {
    // Setup closes the tray app that serves this window, so it can't
    // update itself from here on: say so, and let the tray Setup starts
    // when it is done close it and open a new one.
    updating = true;
    showGone('Updating ANetBBS',
      `${r.message}. The Control Center opens again by itself when the update is done; ` +
      'this window closes then. It usually takes a minute or two, longer when Setup has ' +
      'to install a new Python.');
  } else {
    toast(r.message, true);
    $('upd-install').disabled = false;
  }
});

// The tray app behind this window has gone (closed from its menu, or by
// an update); it can't come back on this address, so the window is done.
let updating = false;
let failures = 0;
function showGone(title, text) {
  $('gone-title').textContent = title;
  $('gone-text').textContent = text;
  $('gone').hidden = false;
  $('gone-close').focus();
}
$('gone-close').addEventListener('click', () => {
  window.close();
  // A browser tab the page didn't open itself may refuse to close.
  setTimeout(() => { $('gone-text').textContent = 'Close this tab or window yourself.'; }, 500);
});

// ── polling ──
let timer = null;
async function refresh() {
  clearTimeout(timer);
  try {
    state = await getJSON('/api/state');
    failures = 0;
    if (!updating) $('gone').hidden = true;   // it was only a hiccup
  } catch (e) {
    failures += 1;
    if (!updating && failures >= 2) {
      showGone('The Control Center has closed',
        'The ANetBBS tray app behind this window is no longer running, so this window ' +
        "can't show or change anything. Open the Control Center again from the Start menu " +
        'or the tray icon.');
    }
  }
  if (updating || failures >= 2) {
    timer = setTimeout(refresh, 15000);
    return;
  }
  if (state && LINKS[page]) show(page);
  render();
  timer = setTimeout(refresh, document.hidden ? 15000 : 3000);
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });

applyPrefs();
render();
refresh();
