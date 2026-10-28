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
SHARED_CSS = r"""    .app-shell { min-height: 100vh; min-height: 100dvh; display: grid; grid-template-rows: auto minmax(0, 1fr); }
    .app-main { width: 100%; max-width: 120rem; margin: 0 auto; padding: 1.125rem 1.75rem 1.5rem; box-sizing: border-box; }
    .topbar { background: var(--slate); box-shadow: 0 2px 10px rgba(43, 36, 36, 0.25); }
    .logo { background: linear-gradient(135deg, var(--brand-deep), var(--brand) 55%, var(--accent)); border: 1px solid rgba(255, 255, 255, 0.15); }
    .muted { color: var(--ice); }
    .surface { background: var(--card); border: 1px solid var(--edge); box-shadow: 0 6px 18px rgba(64, 55, 55, 0.07); }
    .btn-main { color: var(--ice-lt); background: var(--brand); border: 1px solid var(--brand); box-shadow: 0 4px 12px rgba(0,0,0,0.2); }
    .btn-main:hover { background: var(--brand-deep); }
    .btn-ghost { color: var(--ice); background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.18); }
    .btn-ghost:hover { background: rgba(255,255,255,0.16); }
    .field { background: var(--card); border: 1px solid var(--edge2); color: var(--ink); border-radius: 0.6rem; padding: 0.5rem 0.75rem; font-size: 0.85rem; }
    .field:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
    table.stream { width: 100%; border-collapse: collapse; font-size: 0.82rem; }
    table.stream thead th { position: sticky; top: 0; z-index: 2; background: var(--slate); color: var(--ice-lt);
      text-align: left; font-weight: 700; font-size: 0.72rem; letter-spacing: 0.04em; text-transform: uppercase;
      padding: 0.6rem 0.8rem; cursor: pointer; white-space: nowrap; }
    table.stream thead th:hover { background: var(--slate-deep); }
    table.stream tbody td { padding: 0.55rem 0.8rem; border-bottom: 1px solid var(--edge); vertical-align: middle; white-space: nowrap; }
    table.stream tbody tr:nth-child(even) td { background: var(--hover); }
    table.stream tbody tr:hover td { background: var(--brand-soft); }
    .pill { display: inline-flex; align-items: center; gap: 0.3rem; padding: 0.15rem 0.55rem; border-radius: 999px; font-size: 0.72rem; font-weight: 700; }
    .pill-move { background: var(--warn-soft); color: var(--warn-deep); }
    .pill-park { background: var(--slate-soft); color: var(--ink2); }
    .pill-on   { background: var(--ok-soft); color: var(--ok-deep); }
    .pill-off  { background: var(--slate-soft); color: var(--ink3); }
    .pill-online  { background: var(--ok-soft); color: var(--ok-deep); }
    .pill-engine  { background: var(--info-soft); color: var(--info-deep); }
    .pill-ack     { background: var(--warn-soft); color: var(--warn-deep); }
    .pill-offline { background: var(--danger-soft); color: var(--danger-deep); }
    .pill-blocked { background: var(--slate-soft); color: var(--slate-deep); }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.78rem; }
    th.nosort { cursor: default; }
    th.nosort:hover { background: var(--slate); }
    .selbox { width: 1rem; height: 1rem; cursor: pointer; accent-color: var(--brand); vertical-align: middle; }
    /* report shortcut bar */
    .report-bar { display: flex; align-items: center; gap: 0.35rem; margin-left: auto; }
    .report-bar .bar-label { font-size: 0.72rem; font-weight: 700; color: var(--ink3); white-space: nowrap; margin-right: 0.15rem; }
    .btn-dl { color: var(--ice-lt); background: var(--brand); border: 1px solid var(--brand); border-radius: 0.5rem;
      padding: 0.35rem 0.65rem; font-size: 0.75rem; font-weight: 800; cursor: pointer; transition: all 0.15s ease;
      display: inline-flex; align-items: center; gap: 0.3rem; white-space: nowrap; }
    .btn-dl:hover:not(:disabled) { background: var(--brand-deep); transform: translateY(-1px); box-shadow: 0 3px 10px rgba(0,0,0,0.25); }
    .btn-dl:disabled { opacity: 0.4; cursor: not-allowed; transform: none; box-shadow: none; }
    .btn-dl.loading { opacity: 0.7; cursor: wait; }
    .btn-dl .spin-sm { width: 0.85rem; height: 0.85rem; border: 2px solid rgba(255,255,255,0.3); border-top-color: #fff;
      border-radius: 50%; animation: sp 0.7s linear infinite; display: none; }
    .btn-dl.loading .spin-sm { display: inline-block; }
    .toast { position: fixed; bottom: 1.5rem; left: 50%; transform: translateX(-50%) translateY(120%); background: var(--slate);
      color: var(--ice-lt); padding: 0.7rem 1.25rem; border-radius: 0.75rem; font-size: 0.82rem; font-weight: 600;
      box-shadow: 0 8px 24px rgba(0,0,0,0.35); z-index: 100; opacity: 0; visibility: hidden; pointer-events: none;
      transition: transform 0.3s ease, opacity 0.3s ease, visibility 0.3s; display: flex; align-items: center; gap: 0.5rem; }
    .toast.show { transform: translateX(-50%) translateY(0); opacity: 1; visibility: visible; }  /* hidden fully otherwise: 120% alone left its top edge peeking above the bottom */
    .toast i { color: var(--ok); }
    .toast.toast-err i { color: var(--danger); }
    .vehicle-tag { font-size: 0.72rem; font-weight: 700; color: var(--accent); white-space: nowrap; max-width: 14rem;
      overflow: hidden; text-overflow: ellipsis; }
    .spin { width: 2.2rem; height: 2.2rem; border: 0.25rem solid var(--edge); border-top-color: var(--brand);
      border-radius: 50%; animation: sp 0.9s linear infinite; }
    @keyframes sp { to { transform: rotate(360deg); } }
"""

# Tab strip under the title on both TCS pages; the active tab is marked by the page.
NAV_CSS = r"""
    .tabs { display: flex; gap: 0.25rem; margin-left: 1.25rem; }
    .tab { color: var(--ice); padding: 0.4rem 0.8rem; border-radius: 0.6rem; font-size: 0.78rem; font-weight: 700;
      text-decoration: none; display: inline-flex; align-items: center; gap: 0.4rem; }
    .tab:hover { background: rgba(255,255,255,0.1); color: var(--ice-lt); }
    .tab.active { background: rgba(255,255,255,0.16); color: var(--ice-lt); }
"""


def nav(active):
    tabs = [("/tcs", "stream", "fa-satellite-dish", "Data Stream"),
            ("/tcs/summary", "summary", "fa-table-list", "Daily Summary")]
    return '<nav class="tabs">' + "".join(
        f'<a href="{href}" class="tab{" active" if key == active else ""}"><i class="fa-solid {icon}"></i> {label}</a>'
        for href, key, icon, label in tabs) + "</nav>"

FLEETVIEW_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TCS Data Stream</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="/auth.js"></script>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
"""  + theme.FAVICON_CHART + theme.THEME_HEAD + r"""  <style>
""" + SHARED_CSS + NAV_CSS + r"""  </style>
</head>
<body>
  <div class="app-shell">
    <header class="topbar">
      <div class="flex items-center justify-between gap-4 px-7 py-3" style="max-width:120rem;margin:0 auto;">
        <div class="flex items-center gap-3">
          <div class="logo w-10 h-10 rounded-xl flex items-center justify-center shadow">
            <i class="fa-solid fa-satellite-dish text-white text-lg"></i>
          </div>
          <div>
            <h1 class="text-ice-lt font-extrabold text-lg leading-tight">TCS Data Stream</h1>
            <p class="muted text-xs" id="sub">Latest fleet snapshot</p>
          </div>
          """ + nav("stream") + r"""
        </div>
        <div class="flex items-center gap-2">
          <button id="refresh" class="btn-ghost px-3 py-2 rounded-xl text-xs font-bold flex items-center gap-2" title="Reload the stored snapshot">
            <i class="fa-solid fa-rotate"></i> Refresh
          </button>
          <button id="export" class="btn-main px-3.5 py-2 rounded-xl text-xs font-extrabold flex items-center gap-2">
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
        <div class="relative flex-1 min-w-[14rem]">
          <i class="fa-solid fa-magnifying-glass absolute left-3 top-1/2 -translate-y-1/2 text-ink3 text-sm"></i>
          <input id="q" class="field w-full" style="padding-left:2rem" placeholder="Search vehicle name / plate / location..." autocomplete="off">
        </div>
        <select id="f-move" class="field"><option value="">Motion: all</option><option value="Moving">Moving</option><option value="Parked">Parked</option></select>
        <select id="f-online" class="field"><option value="">Status: all</option><option value="online">Online</option><option value="engine">Engine</option><option value="ack">Idle</option><option value="offline">Offline</option></select>
        <select id="f-ign" class="field"><option value="">Ignition: all</option><option value="on">On</option><option value="off">Off</option></select>
        <div class="report-bar" id="reportBar">
          <i class="fa-solid fa-file-excel" style="color:var(--ink3);font-size:0.82rem"></i>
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

      <div class="surface rounded-2xl overflow-auto" style="max-height:calc(100dvh - 12rem)">
        <table class="stream">
          <thead>
            <tr>
              <th class="nosort" style="width:2.5rem" title="Select a vehicle for its report"><i class="fa-solid fa-square-check text-ice-lt/70"></i></th>
              <th data-k="name">Vehicle</th>
              <th data-k="time">Date / Time</th>
              <th data-k="ignition">Ignition</th>
              <th data-k="speed_status">Speed</th>
              <th data-k="odometer">Odometer</th>
              <th data-k="lat">Lat / Lng</th>
              <th data-k="location">Location</th>
              <th data-k="online">Status</th>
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
  <div class="toast" id="dlToast"><i class="fa-solid fa-circle-check"></i> <span id="dlToastMsg"></span></div>

<script>
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let DATA = [];
  let sortKey = 'name', sortDir = 1;
  let retries = 0;
  let selectedId = null, selectedName = null;

  function fmtOdo(r) {
    if (r.odometer === null || r.odometer === undefined || r.odometer === '-') return '-';
    const n = Number(r.odometer);
    return (isFinite(n) ? n.toLocaleString(undefined, {maximumFractionDigits: 2}) : r.odometer) + ' ' + (r.odometer_unit || '');
  }
  function fmtSpeed(r) {
    const cls = r.speed_status === 'Moving' ? 'pill-move' : 'pill-park';
    const label = r.speed_status === '-' ? '-' : r.speed_status;
    const spd = (r.speed_status === 'Moving') ? ` <span class="text-ink2">${esc(r.speed)} ${esc(r.speed_unit||'')}</span>` : '';
    return `<span class="pill ${cls}">${esc(label)}</span>${spd}`;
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
    return s==='online' ? 'pill-online' : s==='engine' ? 'pill-engine'
         : s==='ack' ? 'pill-ack' : s==='blocked' ? 'pill-blocked' : 'pill-offline';
  }
  function statusLabel(s) {
    if (s==='ack') return 'Idle';
    if (s==='engine') return 'Engine';
    if (s==='blocked') return 'Blocked';
    return s || '-';
  }
  function ignState(r) {
    const v = String(r.ignition ?? '').toLowerCase();
    if (v === 'on' || v === '1' || v === 'true' || r.engine_status) return 'on';
    if (v === 'off' || v === '0' || v === 'false') return 'off';
    return '';
  }

  function render() {
    const q = document.getElementById('q').value.trim().toLowerCase();
    const fm = document.getElementById('f-move').value;
    const fo = document.getElementById('f-online').value;
    const fi = document.getElementById('f-ign').value;

    let rows = DATA.filter(r => {
      if (fm && r.speed_status !== fm) return false;
      if (fo && String(r.online) !== fo) return false;
      if (fi && ignState(r) !== fi) return false;
      if (q) {
        const hay = (r.name + ' ' + (r.location||'') + ' ' + (r.lat||'') + ' ' + (r.lng||'')).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    rows.sort((a, b) => {
      let x = a[sortKey], y = b[sortKey];
      if (sortKey === 'odometer' || sortKey === 'lat' || sortKey === 'time') { x = Number(x)||0; y = Number(y)||0; if(sortKey==='time'){x=a.timestamp||0;y=b.timestamp||0;} }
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
          <td>${fmtSpeed(r)}</td>
          <td class="mono">${esc(fmtOdo(r))}</td>
          <td class="mono">${r.lat ?? '-'}, ${r.lng ?? '-'}</td>
          <td>${esc(r.location)}</td>
          <td><span class="pill ${statusPill(r.online)}">${esc(statusLabel(r.online))}</span></td>
        </tr>`).join('');
    }
    document.getElementById('count').textContent = `${rows.length} of ${DATA.length} vehicles`;
  }

  function updateGenBtn() {
    const on = !!selectedId;
    document.querySelectorAll('.btn-dl').forEach(b => { b.disabled = !on; });
    document.getElementById('selVehicle').textContent = on ? selectedName : '';
  }

  async function load() {
    try {
      const res = await fetch('/api/tcs/devices');
      const data = await res.json();
      DATA = data.rows || [];
      const sub = document.getElementById('sub');
      if (data.fetched_at) sub.textContent = `Snapshot taken ${fmtStamp(data.fetched_at)}`;
      else if (data.error) sub.textContent = `No snapshot yet: ${data.error}`;
      else sub.textContent = 'Waiting for first snapshot...';

      if (!DATA.length && retries < 10) { retries++; setTimeout(load, 4000); }  // first fetch still building; polls OUR cache, not FleetView
      render();
    } catch (e) {
      document.getElementById('rows').innerHTML = `<tr><td colspan="9" class="text-center text-danger py-10">${esc(e.message)}</td></tr>`;
    }
  }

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
  function showToast(msg, isErr, durationMs) {
    const t = document.getElementById('dlToast');
    document.getElementById('dlToastMsg').textContent = msg;
    t.classList.toggle('toast-err', !!isErr);
    t.querySelector('i').className = isErr ? 'fa-solid fa-circle-xmark' : 'fa-solid fa-circle-check';
    t.classList.add('show');
    setTimeout(() => t.classList.remove('show'), durationMs || (isErr ? 5000 : 3500));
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
      showToast(`${selectedName} — ${days}-day report downloaded`);
    } catch (err) {
      showToast(`Error: ${err.message}`, true);
    } finally {
      btn.classList.remove('loading');
    }
  });

  document.getElementById('q').addEventListener('input', render);
  document.getElementById('f-move').addEventListener('change', render);
  document.getElementById('f-online').addEventListener('change', render);
  document.getElementById('f-ign').addEventListener('change', render);
  document.getElementById('refresh').addEventListener('click', () => { retries = 0; load(); });
  document.getElementById('export').addEventListener('click', () => { window.location = '/api/tcs/export-xlsx'; });
  document.querySelectorAll('thead th').forEach(th => th.addEventListener('click', () => {
    const k = th.dataset.k;
    if (!k) return;   // checkbox column header is not sortable
    if (sortKey === k) sortDir = -sortDir; else { sortKey = k; sortDir = 1; }
    render();
  }));

  load();
</script>
</body>
</html>
"""
