"""
FleetView Stream page (/tcs)
============================
A deliberately minimal interface for the FleetView (TPL Trakker) fleet: one searchable, filterable
table of the latest row per vehicle, plus an Excel export. Served as a plain response like the portal
and dashboard, sharing theme.py so the look matches.

All data comes from /api/tcs/devices, which reads the stored snapshot (no live polling). Search,
filters and sorting run entirely in the browser over that one payload, so narrowing the table makes no
network request.
"""

import theme

# Styles shared with the daily summary page (fleetview_summary_page), so both tabs look the same.
SHARED_CSS = r"""    .app-shell { min-height: 100vh; min-height: 100dvh; display: grid; grid-template-rows: auto minmax(0, 1fr); grid-template-columns: minmax(0, 1fr); }
    .app-main { width: 100%; max-width: 120rem; margin: 0 auto; padding: 1.125rem 1.75rem 1.5rem; box-sizing: border-box; }
    .surface { background: var(--card); border: 1px solid var(--edge); box-shadow: 0 6px 18px rgba(26, 26, 25, 0.07); }
    .field { background: var(--card); border: 1px solid var(--edge2); color: var(--ink); border-radius: 0.6rem; padding: 0.5rem 0.75rem; font-size: 13.6px; }
    .field:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
    /* the look (header, stripes, hover) is FFC's .ffc-table in theme.py; this is only the TCS layout */
    table.stream { width: 100%; border-collapse: collapse; font-size: 13.1px; }
    table.stream thead th { text-align: left; padding: 0.75rem 0.8rem 0.65rem; cursor: pointer; white-space: nowrap; }
    table.stream thead th:hover { color: #FFD6DC; }
    table.stream tbody td { padding: 0.55rem 0.8rem; vertical-align: middle; white-space: nowrap; }
    /* the long Location text wraps, so the table fits the window instead of widening the page */
    table.stream tbody td.loc { white-space: normal; min-width: 14rem; overflow-wrap: anywhere; }
    .pill { display: inline-flex; align-items: center; gap: 0.3rem; padding: 0.15rem 0.55rem; border-radius: 999px; font-size: 11.5px; font-weight: 700; }
    .pill-move { background: var(--warn-soft); color: var(--warn-deep); }
    .pill-park { background: var(--slate-soft); color: var(--ink2); }
    .pill-on   { background: var(--ok-soft); color: var(--ok-deep); }
    .pill-off  { background: var(--slate-soft); color: var(--ink3); }
    .pill-online  { background: var(--ok-soft); color: var(--ok-deep); }
    .pill-engine  { background: var(--info-soft); color: var(--info-deep); }
    .pill-ack     { background: var(--warn-soft); color: var(--warn-deep); }
    .pill-offline { background: var(--danger-soft); color: var(--danger-deep); }
    .pill-st-moving  { background: var(--ok-soft); color: var(--ok-deep); }
    .pill-st-idle    { background: var(--warn-soft); color: var(--warn-deep); }
    .pill-st-parked  { background: var(--slate-soft); color: var(--ink2); }
    .pill-st-offline { background: var(--danger-soft); color: var(--danger-deep); }
    td.num { text-align: right; font-variant-numeric: tabular-nums; }
    .live-dot { display:inline-block; width:7px; height:7px; border-radius:50%; background: var(--ok-deep);
                margin-right:5px; vertical-align:middle; animation: livepulse 2s ease-in-out infinite; }
    .live-dot.stale { background: var(--danger-deep); animation: none; }
    @keyframes livepulse { 0%,100% { opacity: 1; } 50% { opacity: .35; } }
    .pill-blocked { background: var(--slate-soft); color: var(--slate-deep); }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }
    th.nosort { cursor: default; }
    /* TCS tabs: keep the whole navbar on one line on a desktop screen */
    @media (min-width: 1100px) { .ffc-nav-inner { flex-wrap: nowrap; } }
    th.nosort:hover { color: #FFFFFF; }
    .selbox { width: 1rem; height: 1rem; cursor: pointer; accent-color: var(--brand); vertical-align: middle; }
    /* report shortcut bar */
    .report-bar { display: flex; align-items: center; gap: 0.35rem; margin-left: auto; }
    .report-bar .bar-label { font-size: 11.5px; font-weight: 700; color: var(--ink3); white-space: nowrap; margin-right: 0.15rem; }
    .btn-dl { color: var(--ice-lt); background: var(--brand); border: 1px solid var(--brand); border-radius: 0.5rem;
      padding: 0.35rem 0.65rem; font-size: 12px; font-weight: 800; cursor: pointer; transition: all 0.15s ease;
      display: inline-flex; align-items: center; gap: 0.3rem; white-space: nowrap; }
    .btn-dl:hover:not(:disabled) { background: var(--brand-deep); transform: translateY(-1px); box-shadow: 0 3px 10px rgba(0,0,0,0.25); }
    .btn-dl:disabled { opacity: 0.4; cursor: not-allowed; transform: none; box-shadow: none; }
    .btn-dl.loading { opacity: 0.7; cursor: wait; }
    .btn-dl .spin-sm { width: 0.85rem; height: 0.85rem; border: 2px solid rgba(255,255,255,0.3); border-top-color: #fff;
      border-radius: 50%; animation: sp 0.7s linear infinite; display: none; }
    .btn-dl.loading .spin-sm { display: inline-block; }
    .vehicle-tag { font-size: 11.5px; font-weight: 700; color: var(--accent); white-space: nowrap; max-width: 14rem;
      overflow: hidden; text-overflow: ellipsis; }
    .spin { width: 2.2rem; height: 2.2rem; border: 0.25rem solid var(--edge); border-top-color: var(--brand);
      border-radius: 50%; animation: sp 0.9s linear infinite; }
    @keyframes sp { to { transform: rotate(360deg); } }
"""

# Tab strip under the title on both TCS pages; the active tab is marked by the page.
# The tabs are FFC's navbar links (theme.py .ffc-link). On the TCS pages the bar stays on one line:
# nothing wraps onto a second row.
NAV_CSS = """
    .ffc-nav-inner { flex-wrap: nowrap; }
    .ffc-nav-left, .ffc-nav-right { flex-wrap: nowrap; }
    .ffc-nav-left { flex: 1 1 auto; overflow-x: auto; scrollbar-width: none; }   /* narrow window: tabs scroll, never overlap */
    .ffc-nav-left::-webkit-scrollbar { display: none; }
    .ffc-nav .ffc-brand { flex-shrink: 0; }
    .ffc-nav-right { flex: 0 0 auto; }
    .ffc-nav .ffc-link, .ffc-nav .ffc-btn { white-space: nowrap; flex-shrink: 0; }
"""


def nav(active):
    tabs = [("/tcs", "stream", "fa-satellite-dish", "Data Stream"),
            ("/tcs/summary", "summary", "fa-table-list", "Daily Summary"),
            ("/tcs/trips/", "trips", "fa-route", "Trip Report"),
            ("/tcs/trips/settings", "trip-settings", "fa-gear", "Trip Settings")]
    return theme.nav_brand("TCS", logo="/static/img/tcs-logo.png") + "".join(
        f'<a href="{href}" class="ffc-link{" active" if key == active else ""}"><i class="fa-solid {icon}"></i>{label}</a>'
        for href, key, icon, label in tabs)

FLEETVIEW_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TCS Data Stream</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="/auth.js"></script>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
"""  + theme.FAVICON_TCS + theme.THEME_HEAD + r"""  <style>
""" + SHARED_CSS + NAV_CSS + r"""  </style>
</head>
<body>
  <div class="app-shell">
    <!-- TOP NAVBAR: FFC's (theme.py .ffc-nav) -->
    <header class="ffc-nav">
      <div class="ffc-nav-inner">
        <div class="ffc-nav-left">
          """ + nav("stream") + r"""
        </div>
        <div class="ffc-nav-right">
          <span class="ffc-nav-note" id="sub" hidden>Latest fleet snapshot</span>
          <button id="export" class="ffc-btn"><i class="fa-solid fa-file-excel"></i><span>Export to Excel</span></button>
          <button onclick="portalSignOut()" class="ffc-btn dark" title="Sign out"><i class="fa-solid fa-right-from-bracket"></i><span>Sign out</span></button>
        </div>
      </div>
    </header>

    <main class="app-main">
      <div class="surface rounded-2xl p-3 mb-3 flex flex-wrap items-center gap-2">
        <div class="relative flex-1 min-w-[14rem]">
          <i class="fa-solid fa-magnifying-glass absolute left-3 top-1/2 -translate-y-1/2 text-ink3 text-sm"></i>
          <input id="q" class="field w-full" style="padding-left:2rem" placeholder="Search vehicle name / plate / location..." autocomplete="off">
        </div>
        <select id="f-status" class="field" title="Offline vehicles are hidden unless chosen here"><option value="">Status: reporting</option><option value="all">Status: all (incl. offline)</option><option value="Moving">Moving</option><option value="Idle">Idle</option><option value="Parked">Parked</option><option value="Offline">Offline</option></select>
        <select id="f-ign" class="field"><option value="">Ignition: all</option><option value="on">On</option><option value="off">Off</option></select>
        <div class="report-bar" id="reportBar">
          <i class="fa-solid fa-file-excel" style="color:var(--ink3);font-size:13.1px"></i>
          <span class="bar-label">Report:</span>
          <span class="vehicle-tag" id="selVehicle"></span>
          <button class="btn-dl" data-days="1" disabled><span class="spin-sm"></span>1d</button>
          <button class="btn-dl" data-days="3" disabled><span class="spin-sm"></span>3d</button>
          <button class="btn-dl" data-days="7" disabled><span class="spin-sm"></span>7d</button>
          <button class="btn-dl" data-days="15" disabled><span class="spin-sm"></span>15d</button>
          <button class="btn-dl" data-days="30" disabled><span class="spin-sm"></span>30d</button>
        </div>
        <span id="count" class="text-ink2 text-xs font-semibold"></span>
      </div>

      <div class="ffc-card ffc-fit">
        <table class="stream ffc-table">
          <thead>
            <tr>
              <th class="nosort" style="width:2.5rem" title="Select a vehicle for its report"><i class="fa-solid fa-square-check text-ice-lt/70"></i></th>
              <th data-k="name">Vehicle</th>
              <th data-k="time">Date / Time</th>
              <th data-k="ignition">Ignition</th>
              <th data-k="speed" style="text-align:right">Speed (kph)</th>
              <th data-k="odometer">Odometer</th>
              <th data-k="lat">Lat / Lng</th>
              <th data-k="location">Location</th>
              <th data-k="status">Status</th>
            </tr>
          </thead>
          <tbody id="rows">
            <tr><td colspan="9" class="text-center text-ink2 py-10">Loading snapshot...</td></tr>
          </tbody>
        </table>
      </div>
    </main>
  </div>

  <!-- download toast -->

<script>
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let DATA = [];
  let sortKey = 'status', sortDir = 1;   // default: Moving, Idle, Parked, Offline; newest packet first in each
  const STATUS_RANK = {Moving: 0, Idle: 1, Parked: 2, Offline: 3};
  let retries = 0;
  let selectedId = null, selectedName = null;

  function fmtOdo(r) {
    if (r.odometer === null || r.odometer === undefined || r.odometer === '-') return '-';
    const n = Number(r.odometer);
    return (isFinite(n) ? n.toLocaleString(undefined, {maximumFractionDigits: 2}) : r.odometer) + ' ' + (r.odometer_unit || '');
  }
  function fmtSpeed(r) {
    if (r.speed_status === '-' || r.speed === null || r.speed === undefined || r.speed === '') return '-';
    const n = Number(r.speed);
    return isFinite(n) ? n.toLocaleString(undefined, {maximumFractionDigits: 1}) : esc(r.speed);
  }
  function fmtIgn(r) {
    const v = String(r.ignition ?? '-').toLowerCase();
    if (v === 'on' || v === '1' || v === 'true') return `<span class="pill pill-on">On</span>`;
    if (v === 'off' || v === '0' || v === 'false') return `<span class="pill pill-off">Off</span>`;
    return `<span class="pill pill-off">${esc(r.ignition)}</span>`;
  }
  function fmtStamp(iso) {
    const m = String(iso || '').match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
    if (!m) return iso || '';
    const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    const Y = m[1], Mo = +m[2], D = +m[3]; let H = +m[4]; const Mi = m[5];
    const ap = H < 12 ? 'AM' : 'PM'; let h = H % 12; if (h === 0) h = 12;
    return `${D} ${months[Mo-1]} ${Y}, ${h}:${Mi} ${ap} PKT`;
  }
  function statusPill(s) {
    return {Moving: 'pill-st-moving', Idle: 'pill-st-idle', Parked: 'pill-st-parked', Offline: 'pill-st-offline'}[s] || 'pill-park';
  }
  function ignState(r) {
    const v = String(r.ignition ?? '').toLowerCase();
    if (v === 'on' || v === '1' || v === 'true' || r.engine_status) return 'on';
    if (v === 'off' || v === '0' || v === 'false') return 'off';
    return '';
  }

  function render() {
    const q = document.getElementById('q').value.trim().toLowerCase();
    const fs = document.getElementById('f-status').value;
    const fi = document.getElementById('f-ign').value;

    let rows = DATA.filter(r => {
      if (!fs) { if (r.status === 'Offline') return false; }   // default: only vehicles reporting now
      else if (fs !== 'all' && r.status !== fs) return false;
      if (fi && ignState(r) !== fi) return false;
      if (q) {
        const hay = (r.name + ' ' + (r.location||'') + ' ' + (r.lat||'') + ' ' + (r.lng||'')).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    rows.sort((a, b) => {
      let x = a[sortKey], y = b[sortKey];
      if (sortKey === 'status') { x = STATUS_RANK[a.status] ?? 9; y = STATUS_RANK[b.status] ?? 9;
        if (x === y) return ((b.timestamp||0) - (a.timestamp||0)) || String(a.name ?? '').localeCompare(String(b.name ?? ''), undefined, {numeric: true}); }
      else if (sortKey === 'odometer' || sortKey === 'speed' || sortKey === 'lat' || sortKey === 'time') { x = Number(x)||0; y = Number(y)||0; if(sortKey==='time'){x=a.timestamp||0;y=b.timestamp||0;} }
      else { x = String(x ?? '').toLowerCase(); y = String(y ?? '').toLowerCase(); }
      return x < y ? -sortDir : x > y ? sortDir : 0;
    });

    const tb = document.getElementById('rows');
    if (!rows.length) {
      tb.innerHTML = `<tr><td colspan="9" class="text-center text-ink2 py-10">No vehicles match.</td></tr>`;
    } else {
      tb.innerHTML = rows.map(r => `
        <tr>
          <td><input type="checkbox" class="selbox" data-id="${esc(r.id)}" data-name="${esc(r.name)}" ${String(r.id)===String(selectedId)?'checked':''}></td>
          <td class="font-bold text-ink">${esc(r.name)}</td>
          <td class="mono">${esc(r.time)}</td>
          <td>${fmtIgn(r)}</td>
          <td class="mono num">${fmtSpeed(r)}</td>
          <td class="mono">${esc(fmtOdo(r))}</td>
          <td class="mono">${r.lat ?? '-'}, ${r.lng ?? '-'}</td>
          <td class="loc">${esc(r.location)}</td>
          <td><span class="pill ${statusPill(r.status)}">${esc(r.status || '-')}</span></td>
        </tr>`).join('');
    }
    const off = DATA.filter(r => r.status === 'Offline').length;
    document.getElementById('count').innerHTML =
      `<span style="color:var(--ok-deep)">${DATA.length - off} live</span>, `
      + `<span style="color:var(--danger-deep)">${off} offline</span>`
      + ` <span class="text-ink3">showing ${rows.length}</span>`;
  }

  function updateGenBtn() {
    const on = !!selectedId;
    document.querySelectorAll('.btn-dl').forEach(b => { b.disabled = !on; });
    document.getElementById('selVehicle').textContent = on ? selectedName : '';
  }

  // Live: the page polls our server's warm cache; while it does, the server keeps that cache fresh from
  // FleetView every live_sec seconds (fleetview_archive.live_refresh). Paused while the tab is hidden.
  let liveSec = 30, liveTimer = null;
  function fmtClock(iso) {
    const m = String(iso || '').match(/T(\d{2}):(\d{2}):(\d{2})/);
    if (!m) return '';
    let h = +m[1] % 12; if (h === 0) h = 12;
    return `${h}:${m[2]}:${m[3]} ${+m[1] < 12 ? 'AM' : 'PM'}`;
  }
  function scheduleLive() {
    clearTimeout(liveTimer);
    if (!document.hidden) liveTimer = setTimeout(() => load(true), Math.max(5, Math.min(liveSec, 30)) * 1000);
  }
  async function load(quiet) {
    try {
      const res = await fetch('/api/tcs/devices');
      const data = await res.json();
      DATA = data.rows || [];
      if (data.live_sec) liveSec = data.live_sec;
      const sub = document.getElementById('sub');
      if (data.live_at) {
        const stale = !!data.live_error;
        sub.innerHTML = `<span class="live-dot${stale ? ' stale' : ''}"></span>Live, updated ${esc(fmtClock(data.live_at))}`
          + (stale ? `, FleetView not answering, retrying` : '');
        sub.title = stale ? data.live_error : `Refreshes every ${liveSec}s`;
      } else if (data.fetched_at) sub.textContent = `Snapshot taken ${fmtStamp(data.fetched_at)}, going live...`;
      else if (data.error) sub.textContent = `No snapshot yet: ${data.error}`;
      else sub.textContent = 'Waiting for first snapshot...';
      sub.hidden = false;

      // no live data yet: ask again soon (the server is fetching it now)
      if (!data.live_at && retries < 10) { retries++; clearTimeout(liveTimer); liveTimer = setTimeout(() => load(true), 4000); }
      else scheduleLive();
      render();
    } catch (e) {
      if (quiet && DATA.length) { scheduleLive(); return; }   // keep the last rows on a blip
      document.getElementById('rows').innerHTML = `<tr><td colspan="9" class="text-center text-danger py-10">${esc(e.message)}</td></tr>`;
      scheduleLive();
    }
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(true); else clearTimeout(liveTimer); });

  // ---- single-vehicle selection + shortcut report ----
  document.getElementById('rows').addEventListener('change', e => {
    const cb = e.target.closest('.selbox');
    if (!cb) return;
    if (cb.checked) {
      document.querySelectorAll('.selbox').forEach(x => { if (x !== cb) x.checked = false; });
      selectedId = cb.dataset.id; selectedName = cb.dataset.name;
    } else { selectedId = null; selectedName = null; }
    updateGenBtn();
  });

  // ---- direct Excel download via shortcut buttons ----
  // Messages use FFC's notifications (theme.py notify)
  function showToast(msg, isErr) {
    window.notify(isErr ? 'error' : 'success', msg);
  }

  document.getElementById('reportBar').addEventListener('click', async e => {
    const btn = e.target.closest('.btn-dl');
    if (!btn || btn.disabled || btn.classList.contains('loading')) return;
    const days = btn.dataset.days;
    if (!selectedId) return;

    btn.classList.add('loading');
    try {
      const url = `/api/tcs/history/export-xlsx?device_id=${encodeURIComponent(selectedId)}&name=${encodeURIComponent(selectedName)}&days=${days}`;
      const res = await fetch(url);
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.error || `Server returned ${res.status}`);
      }
      const blob = await res.blob();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      const cd = res.headers.get('Content-Disposition') || '';
      const fnMatch = cd.match(/filename="?([^"\n;]+)"?/);
      a.download = fnMatch ? fnMatch[1] : `tcs_report_${selectedName}_${days}d.xlsx`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(a.href);
      showToast(`${selectedName}: ${days}-day report downloaded`);
    } catch (err) {
      showToast(`Error: ${err.message}`, true);
    } finally {
      btn.classList.remove('loading');
    }
  });

  document.getElementById('q').addEventListener('input', render);
  document.getElementById('f-status').addEventListener('change', render);
  document.getElementById('f-ign').addEventListener('change', render);
  document.getElementById('export').addEventListener('click', () => { window.location = '/api/tcs/export-xlsx'; });
  document.querySelectorAll('thead th').forEach(th => th.addEventListener('click', () => {
    const k = th.dataset.k;
    if (!k) return;   // checkbox column header is not sortable
    if (sortKey === k) sortDir = -sortDir; else { sortKey = k; sortDir = k === 'time' ? -1 : 1; }   // time: newest first
    render();
  }));

  load();
</script>
</body>
</html>
"""
