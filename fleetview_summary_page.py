"""
TCS Daily Summary page (/tcs/summary)
=====================================
The second tab of the TCS interface: one finished day's per-vehicle summary in the shape of the TCS
Daily Dashboard Excel (vendor, plate, type, city, start/end odometer, km, status, max speed,
travelling time, excess idle), with headline tiles, a per-city breakdown and an Excel export.

The day is picked on the portal's calendar (date_picker, single-day mode), where only stored days
(/api/tcs/summary/days) can be clicked; the nightly job builds each finished day, so opening the page never calls FleetView. Search, filters and sorting run in the browser over the
one day's payload. Vendor / type / city are FleetView's own vehicle details.
"""

import date_picker
import theme
from fleetview_page import SHARED_CSS, NAV_CSS, nav

SUMMARY_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TCS Daily Summary</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="/auth.js"></script>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
"""  + theme.FAVICON_CHART + theme.THEME_HEAD + r"""  <style>
""" + SHARED_CSS + NAV_CSS + date_picker.STYLES + r"""
    .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(9.5rem, 1fr)); gap: 0.75rem; }
    .tile { padding: 0.85rem 1rem; border-radius: 1rem; cursor: default; }
    .tile.clickable { cursor: pointer; }
    .tile.clickable:hover { border-color: var(--accent); }
    .tile.selected { border-color: var(--brand); box-shadow: 0 0 0 2px var(--brand-soft); }
    .tile .lbl { font-size: 0.68rem; font-weight: 800; letter-spacing: 0.05em; text-transform: uppercase; color: var(--ink3); }
    .tile .val { font-size: 1.55rem; font-weight: 800; color: var(--ink); line-height: 1.2; margin-top: 0.2rem; font-variant-numeric: tabular-nums; }
    .tile .hint { font-size: 0.72rem; color: var(--ink2); margin-top: 0.1rem; }
    .pill-rep   { background: var(--ok-soft); color: var(--ok-deep); }
    .pill-miss  { background: var(--danger-soft); color: var(--danger-deep); }
    table.city { width: 100%; border-collapse: collapse; font-size: 0.8rem; }
    table.city th { text-align: left; font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--ink3); padding: 0.35rem 0.6rem; }
    table.city td { padding: 0.4rem 0.6rem; border-top: 1px solid var(--edge); font-variant-numeric: tabular-nums; }
    table.city tr { cursor: pointer; }
    table.city tbody tr:hover td { background: var(--brand-soft); }
    .num { text-align: right; font-variant-numeric: tabular-nums; }
    .note { font-size: 0.72rem; color: var(--ink3); }
    .empty { padding: 3rem 1rem; text-align: center; color: var(--ink2); }
  </style>
</head>
<body>
  <div class="app-shell">
    <header class="topbar">
      <div class="flex items-center justify-between gap-4 px-7 py-3" style="max-width:120rem;margin:0 auto;">
        <div class="flex items-center gap-3">
          <div class="logo w-10 h-10 rounded-xl flex items-center justify-center shadow">
            <i class="fa-solid fa-table-list text-white text-lg"></i>
          </div>
          <div>
            <h1 class="text-ice-lt font-extrabold text-lg leading-tight">TCS Daily Summary</h1>
            <p class="muted text-xs" id="sub">Per-vehicle figures for one day</p>
          </div>
          """ + nav("summary") + r"""
        </div>
        <div class="flex items-center gap-2">
          <button id="export" class="btn-main px-3.5 py-2 rounded-xl text-xs font-extrabold flex items-center gap-2" disabled>
            <i class="fa-solid fa-file-excel"></i> Export to Excel
          </button>
          <button onclick="portalSignOut()" class="btn-ghost px-3 py-2 rounded-xl text-xs font-bold flex items-center gap-2" title="Sign out">
            <i class="fa-solid fa-right-from-bracket"></i> Sign out
          </button>
        </div>
      </div>
    </header>

    <main class="app-main">
      <div class="surface rounded-2xl p-3 mb-3 flex flex-wrap items-center gap-2">
        <div id="dayPicker"></div>
        <div class="relative flex-1 min-w-[14rem]">
          <i class="fa-solid fa-magnifying-glass absolute left-3 top-1/2 -translate-y-1/2 text-ink3 text-sm"></i>
          <input id="q" class="field w-full" style="padding-left:2rem" placeholder="Search plate / type / city..." autocomplete="off">
        </div>
        <select id="f-city" class="field"><option value="">City: all</option></select>
        <select id="f-status" class="field"><option value="">Status: all</option></select>
        <span id="count" class="text-ink2 text-xs font-semibold"></span>
      </div>

      <div id="body">
        <div class="surface rounded-2xl empty"><div class="spin mx-auto mb-3"></div>Loading...</div>
      </div>
    </main>
  </div>

  <div class="toast" id="toast"><i class="fa-solid fa-circle-check"></i> <span id="toastMsg"></span></div>

<script>
""" + date_picker.SCRIPT + r"""
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmtN = (n, d=0) => Number(n || 0).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d});
  const hhmm = m => { m = Math.round(m || 0); return String(Math.floor(m/60)).padStart(2,'0') + ':' + String(m%60).padStart(2,'0'); };
  const STATUS_PILL = {'Reporting':'pill-rep','Unit Missed':'pill-miss'};
  const STATUS_ORDER = ['Reporting','Unit Missed'];

  let DATA = null, ROWS = [], DAY = null;
  let sortKey = 'name', sortDir = 1;

  function showToast(msg, isErr) {
    const t = document.getElementById('toast');
    document.getElementById('toastMsg').textContent = msg;
    t.classList.toggle('toast-err', !!isErr);
    t.querySelector('i').className = isErr ? 'fa-solid fa-circle-xmark' : 'fa-solid fa-circle-check';
    t.classList.add('show');
    setTimeout(() => t.classList.remove('show'), isErr ? 5000 : 3500);
  }
  function fmtDay(d) {
    const m = String(d).match(/^(\d{4})-(\d{2})-(\d{2})$/); if (!m) return d;
    const dt = new Date(+m[1], +m[2]-1, +m[3]);
    return dt.toLocaleDateString(undefined, {weekday:'short', day:'numeric', month:'short', year:'numeric'});
  }
  function fillSelect(id, label, values) {
    const el = document.getElementById(id), cur = el.value;
    el.innerHTML = `<option value="">${label}: all</option>` + values.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
    if (values.includes(cur)) el.value = cur;
  }

  function filtered() {
    const q = document.getElementById('q').value.trim().toLowerCase();
    const fc = document.getElementById('f-city').value, fs = document.getElementById('f-status').value;
    return ROWS.filter(r => {
      if (fc && r.city !== fc) return false;
      if (fs && r.status !== fs) return false;
      if (q && !(`${r.name} ${r.vehicle_type} ${r.vendor} ${r.city}`.toLowerCase().includes(q))) return false;
      return true;
    });
  }

  function tiles(rows) {
    const by = s => rows.filter(r => r.status === s).length;
    const rep = rows.filter(r => r.status === 'Reporting');
    const km = rows.reduce((a, r) => a + (r.km || 0), 0);
    const top = rows.reduce((a, r) => (r.max_speed || 0) > (a?.max_speed || 0) ? r : a, null);
    const fs = document.getElementById('f-status').value;
    const t = (lbl, val, hint, status) => `<div class="surface tile ${status ? 'clickable' : ''} ${status && fs === status ? 'selected' : ''}" ${status ? `data-status="${status}"` : ''}>
        <div class="lbl">${lbl}</div><div class="val">${val}</div><div class="hint">${hint || '&nbsp;'}</div></div>`;
    const pct = n => rows.length ? `${Math.round(100 * n / rows.length)}% of vehicles` : '';
    return `<div class="tiles mb-3">
      ${t('Vehicles', fmtN(rows.length), 'on FleetView')}
      ${t('Reporting', fmtN(rep.length), pct(rep.length), 'Reporting')}
      ${t('Unit Missed', fmtN(by('Unit Missed')), pct(by('Unit Missed')), 'Unit Missed')}
      ${t('Total KMs', fmtN(km), rep.length ? `avg ${fmtN(km / rep.length, 1)} km per reporting vehicle` : '')}
      ${t('Top speed', top && top.max_speed ? `${top.max_speed} <span class="text-sm text-ink2">kph</span>` : '-', top && top.max_speed ? esc(top.name) : '')}
    </div>`;
  }

  function cityTable(rows) {
    const g = {};
    rows.forEach(r => {
      const c = r.city || '(no city)';
      g[c] = g[c] || {n:0, rep:0, miss:0, km:0, travel:0};
      g[c].n++; g[c].km += r.km || 0; g[c].travel += r.travel_min || 0;
      if (r.status === 'Reporting') g[c].rep++; else if (r.status === 'Unit Missed') g[c].miss++;
    });
    const list = Object.entries(g).sort((a, b) => b[1].n - a[1].n);
    if (list.length < 2) return '';
    return `<div class="surface rounded-2xl p-3 mb-3 overflow-auto">
      <div class="text-xs font-extrabold text-ink2 uppercase tracking-wide mb-1 px-2">By city</div>
      <table class="city"><thead><tr><th>City</th><th class="num">Vehicles</th><th class="num">Reporting</th><th class="num">Unit Missed</th><th class="num">KMs</th><th class="num">Avg KMs / reporting</th><th class="num">Travelling</th></tr></thead>
      <tbody>${list.map(([c, v]) => `<tr data-city="${esc(c === '(no city)' ? '' : c)}"><td class="font-bold">${esc(c)}</td><td class="num">${v.n}</td><td class="num">${v.rep}</td><td class="num">${v.miss}</td>
        <td class="num">${fmtN(v.km)}</td><td class="num">${v.rep ? fmtN(v.km / v.rep, 1) : '-'}</td><td class="num">${hhmm(v.travel)}</td></tr>`).join('')}</tbody></table></div>`;
  }

  const COLS = [
    ['vendor','Vendor'], ['name','Vehicle Reg'], ['vehicle_type','Vehicle Type'], ['city','City'],
    ['odo_start','ODO Start','num'], ['odo_end','ODO End','num'], ['km','KMs Travelled','num'], ['status','Vehicle Status'],
    ['max_speed','Max Speed','num'], ['travel_min','Travelling Time','num'], ['idle_min','Excess Idle','num'], ['packets','Packets','num'],
  ];

  function render() {
    if (!DATA) return;
    const rows = filtered();
    const numeric = ['odo_start','odo_end','km','max_speed','travel_min','idle_min','packets'];
    rows.sort((a, b) => {
      let x = a[sortKey], y = b[sortKey];
      if (numeric.includes(sortKey)) { x = Number(x) || 0; y = Number(y) || 0; }
      else { x = String(x ?? '').toLowerCase(); y = String(y ?? '').toLowerCase(); }
      return x < y ? -sortDir : x > y ? sortDir : 0;
    });
    const odo = v => v === null || v === undefined ? '-' : fmtN(v, 2);
    const body = rows.length ? rows.map(r => `<tr>
        <td>${esc(r.vendor || '-')}</td>
        <td class="font-bold text-ink">${esc(r.name)}</td>
        <td>${esc(r.vehicle_type || '-')}</td>
        <td>${esc(r.city || '-')}</td>
        <td class="mono num">${odo(r.odo_start)}</td>
        <td class="mono num">${odo(r.odo_end)}</td>
        <td class="mono num font-bold">${fmtN(r.km, 1)}</td>
        <td><span class="pill ${STATUS_PILL[r.status] || 'pill-off'}" ${r.error ? `title="History call failed: ${esc(r.error)}"` : ''}>${esc(r.status)}${r.error ? ' <i class="fa-solid fa-triangle-exclamation"></i>' : ''}</span></td>
        <td class="mono num">${r.max_speed || 0}</td>
        <td class="mono num">${hhmm(r.travel_min)}</td>
        <td class="mono num">${hhmm(r.idle_min)}</td>
        <td class="mono num" title="${r.first_packet ? `first ${r.first_packet}, last ${r.last_packet}` : ''}">${r.packets || 0}</td>
      </tr>`).join('') : `<tr><td colspan="${COLS.length}" class="empty">No vehicles match.</td></tr>`;

    document.getElementById('body').innerHTML = tiles(rows) + cityTable(rows) + `
      <div class="surface rounded-2xl overflow-auto" style="max-height:calc(100dvh - 12rem)">
        <table class="stream"><thead><tr>${COLS.map(([k, l, c]) => `<th data-k="${k}" class="${c || ''}">${l}${sortKey === k ? (sortDir > 0 ? ' ▲' : ' ▼') : ''}</th>`).join('')}</tr></thead>
        <tbody>${body}</tbody></table>
      </div>
      <p class="note mt-2 px-1">KMs = last minus first odometer reading of the day. Travelling time and excess idle (ignition on, not moving, beyond 10 min) are estimated from the gaps between packets, so they are approximate for units that report sparsely.</p>`;
    document.getElementById('count').textContent = `${rows.length} of ${ROWS.length} vehicles`;
  }

  async function loadDay(day) {
    DAY = day;
    picker.set({from: day, to: day});
    document.getElementById('export').disabled = true;
    document.getElementById('body').innerHTML = `<div class="surface rounded-2xl empty"><div class="spin mx-auto mb-3"></div>Loading ${esc(fmtDay(day))}...</div>`;
    try {
      const res = await fetch(`/api/tcs/summary?day=${encodeURIComponent(day)}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `Server returned ${res.status}`);
      DATA = data; ROWS = data.rows || [];
      const uniq = k => [...new Set(ROWS.map(r => r[k]).filter(Boolean))].sort();
      fillSelect('f-city', 'City', uniq('city'));
      fillSelect('f-status', 'Status', STATUS_ORDER.filter(s => ROWS.some(r => r.status === s)));
      document.getElementById('sub').textContent = `${fmtDay(day)} (00:00 to 23:59 PKT)`;
      document.getElementById('export').disabled = false;
      render();
    } catch (e) {
      document.getElementById('body').innerHTML = `<div class="surface rounded-2xl empty text-danger">${esc(e.message)}</div>`;
    }
  }

  async function loadDays() {
    const res = await fetch('/api/tcs/summary/days');
    const data = await res.json();
    const days = data.days || [];
    if (!days.length) {
      const why = data.building ? `Building the summary for ${esc(fmtDay(data.building))}. This takes a couple of minutes.`
                : data.error ? `The last build failed: ${esc(data.error)}`
                : 'The first summary is built for yesterday when the server starts, then each night after midnight.';
      document.getElementById('body').innerHTML = `<div class="surface rounded-2xl empty">${data.building ? '<div class="spin mx-auto mb-3"></div>' : ''}${why}</div>`;
      if (data.building) setTimeout(loadDays, 8000);
      return;
    }
    loadDay(days.includes(DAY) ? DAY : days[days.length - 1]);
  }

  const picker = RangePicker.create(document.getElementById('dayPicker'), {
    tone: 'light', single: true, daysUrl: '/api/tcs/summary/days', placeholder: 'Pick a day',
    tip: 'Days with a calculated summary', emptyText: 'No day has been calculated yet. Each day is built just after midnight.',
    onChange: r => loadDay(r.from),
  });
  ['q'].forEach(id => document.getElementById(id).addEventListener('input', render));
  ['f-city','f-status'].forEach(id => document.getElementById(id).addEventListener('change', render));
  document.getElementById('body').addEventListener('click', e => {
    const th = e.target.closest('th[data-k]');
    if (th) { const k = th.dataset.k; if (sortKey === k) sortDir = -sortDir; else { sortKey = k; sortDir = 1; } render(); return; }
    const tile = e.target.closest('.tile[data-status]');
    if (tile) { const f = document.getElementById('f-status'); f.value = f.value === tile.dataset.status ? '' : tile.dataset.status; render(); return; }
    const tr = e.target.closest('tr[data-city]');
    if (tr) { const f = document.getElementById('f-city'); f.value = f.value === tr.dataset.city ? '' : tr.dataset.city; render(); }
  });
  document.getElementById('export').addEventListener('click', () => {
    const d = DAY;
    if (d) window.location = `/api/tcs/summary/export-xlsx?day=${encodeURIComponent(d)}`;
  });

  loadDays();
</script>
</body>
</html>
"""
