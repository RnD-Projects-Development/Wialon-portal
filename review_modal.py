"""
The review workbench, shared by both pages.

Verdicts are set in exactly one piece of UI, embedded by the portal (app.PORTAL_HTML) and by the
dashboard (dashboard_page.DASHBOARD_HTML), so the two cannot drift. Each page drops STYLES into its
<style>, MARKUP into its <body>, and SCRIPT into its <script>, then sets `Review.host` to an adapter
that says where the violations come from and what to do once a verdict is saved.

The host adapter:
    esc(s)                  -> HTML-escaped string
    typeLabel(key)          -> "Overspeed"
    typeBadge(key)          -> the coloured chip for a violation type
    toast(title, message)   -> show an error
    violations(ctx)         -> the rows to list; an array or a promise of one.
                               ctx is {plate, vehicleId, focusKey} when opened from a chart,
                               or {} when opened from a header button.
    period()                -> {label, from, to} for the subtitle
    onVerdict(key, verdict) -> the host updates its own copy of the records
    onOpen() / onClose()    -> optional hooks (the dashboard refetches its numbers on close)

Clicking a row opens that violation's telemetry history beside the list, in the same window: the list
narrows to the left and the history fills the right.

Overspeed alerts of one vehicle and type, each within GROUP_GAP_SEC of the one before, are one row:
Wialon raises a new alert every time the speed dips under the limit and passes it again. The row shows
how many there are and the top speed, and a verdict set on it is saved for every alert in it. The history is /api/vehicle-report over the span
the alert was raised on, the same read as the portal's Inspect view.
"""

STYLES = """
    /* Review workbench: the list where verdicts are set (review_modal.py) */
    .review-panel { width: min(96rem, 100%); height: min(52rem, 92vh); }
    #review-modal:not(.hidden) { display: flex; }
    .review-head, .rvrow {
      display: grid;
      grid-template-columns: 10.5rem 12.5rem 7.5rem 7.5rem 11rem 8rem minmax(6rem, 1fr) 9.5rem;
      gap: 0.75rem; align-items: center;
    }
    /* a fleet without seat belt sensors (.no-sb, see HAS_SEATBELT) has no Seatbelt column */
    .no-sb .review-head, .no-sb .rvrow { grid-template-columns: 10.5rem 12.5rem 7.5rem 11rem 8rem minmax(6rem, 1fr) 9.5rem; }
    .no-sb .sb { display: none; }
    /* Narrower windows drop the widest columns rather than letting the grid overflow */
    @media (max-width: 1400px) {
      .review-head, .rvrow { grid-template-columns: 10.5rem 12.5rem 7.5rem 7.5rem minmax(7rem, 1fr) 8rem 9.5rem; }
      .no-sb .review-head, .no-sb .rvrow { grid-template-columns: 10.5rem 12.5rem 7.5rem minmax(7rem, 1fr) 8rem 9.5rem; }
      .review-head .loc, .rvrow .loc { display: none; }
    }
    @media (max-width: 1100px) {
      .review-head, .rvrow { grid-template-columns: 10.5rem 11rem minmax(6rem, 1fr) 7.5rem 9.5rem; }
      .no-sb .review-head, .no-sb .rvrow { grid-template-columns: 10.5rem 11rem minmax(6rem, 1fr) 9.5rem; }
      .review-head .drv, .rvrow .drv, .review-head .reg, .rvrow .reg { display: none; }
    }
    /* The head and each row carry their own side padding (the scroll box has none), so a highlighted
       row runs edge to edge and its marker bar sits in that padding instead of over the first cell */
    .review-head { height: 2.6rem; padding: 0 1.25rem; }
    /* one fixed height, because the virtual list maps scroll position to a row index */
    .rvrow { position: relative; height: var(--rvrow-h); padding: 0 1.25rem; font-size: 13px;
             border-top: 1px solid var(--edge); transition: background-color 120ms ease; }
    .rvrow:first-child { border-top: none; }
    .rvrow:hover { background: var(--hover); }
    /* the violation arrived at from a chart: a blush band fading out to the right, a rust bar on the
       left edge, and its time picked out in rust so the eye lands on it first */
    .rvrow-focus { background: linear-gradient(90deg, var(--brand-soft) 0%, color-mix(in srgb, var(--brand-soft) 40%, var(--card)) 100%);
                   border-top-color: rgba(var(--brand-rgb), 0.22); box-shadow: inset 0 -1px 0 rgba(var(--brand-rgb), 0.22); }
    .rvrow-focus:hover { background: var(--brand-soft); }
    .rvrow-focus::before { content: ''; position: absolute; left: 0; top: 0; bottom: 0; width: 0.25rem; background: var(--brand); }
    .rvrow-focus .cell:first-child { color: var(--brand-deep); font-weight: 700; }
    .rvrow .rpt { display: block; font-size: 10.5px; line-height: 1.2; color: var(--brand-deep); font-weight: 700;
                  overflow: hidden; text-overflow: ellipsis; }
    .rvrow .cell { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    :root { --rvrow-h: 2.9rem; }

    /* Split view: a clicked row's telemetry history opens beside the list, inside this same window */
    .review-body { display: flex; flex: 1 1 auto; min-height: 0; }
    .review-list { flex: 1 1 100%; min-width: 0; display: flex; flex-direction: column;
                   transition: flex-basis 250ms ease; }
    .review-tel { flex: 0 0 0%; min-width: 0; overflow: hidden; display: flex; flex-direction: column;
                  border-left: 0 solid var(--edge); background: var(--card); opacity: 0;
                  transition: flex-basis 250ms ease, opacity 200ms ease; }
    .review-body.split .review-list { flex-basis: 45%; }
    .review-body.split .review-tel { flex-basis: 55%; opacity: 1; border-left-width: 1px; }
    /* the narrowed list keeps time, type, vehicle and the verdict buttons */
    .review-body.split .review-head, .review-body.split .rvrow { grid-template-columns: 9.5rem 10.5rem minmax(5.5rem, 1fr) 8.5rem; }
    .review-body.split .drv, .review-body.split .reg, .review-body.split .loc, .review-body.split .sb { display: none; }
    .rvrow { cursor: pointer; }
    .rvrow:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
    /* the row whose history is open: stronger than hover, and it stays while the list scrolls */
    .rvrow-selected, .rvrow-selected:hover { background: var(--accent-soft);
      box-shadow: inset 0 1px 0 rgba(var(--brand-rgb), 0.16), inset 0 -1px 0 rgba(var(--brand-rgb), 0.16); }
    .rvrow-selected::before { content: ''; position: absolute; left: 0; top: 0; bottom: 0; width: 0.25rem; background: var(--accent); }
    .rvrow-selected .cell:first-child { color: var(--accent-deep); font-weight: 700; }
    .tel-table { width: 100%; border-collapse: collapse; font-size: 12px; }
    .tel-table th { position: sticky; top: 0; z-index: 1; background: var(--rail); color: var(--ink); font-size: 10px;
                    text-transform: uppercase; letter-spacing: 0.05em; font-weight: 700; padding: 0.55rem 0.5rem; text-align: center; }
    .tel-table td { padding: 0.45rem 0.5rem; border-top: 1px solid var(--edge); text-align: center; white-space: nowrap; }
    .tel-table td.tel-loc { white-space: normal; text-align: left; min-width: 10rem; color: var(--ink2); }
    .tel-table tr.tel-mark td { background: var(--accent-soft); border-top-color: rgba(var(--brand-rgb), 0.28); }
    .tel-table tr.tel-mark td:first-child { box-shadow: inset 0.25rem 0 0 var(--accent); color: var(--accent-deep); font-weight: 700; }
    .tel-table tbody tr { cursor: pointer; }
    .tel-table tbody tr:hover td { background: var(--hover, var(--rail)); }
    .tel-table tr.tel-map-on td, .tel-table tr.tel-map-on:hover td { background: var(--brand-soft);
      box-shadow: inset 0 1px 0 var(--brand), inset 0 -1px 0 var(--brand); }
    .tel-loc-btn { display: inline-flex; align-items: flex-start; gap: 0.35rem; text-align: left; color: inherit; }
    .tel-loc-btn i { color: var(--accent-deep); font-size: 10px; margin-top: 0.2rem; }
    .tel-loc-btn:hover { color: var(--accent-deep); text-decoration: underline; }

    /* Map drawer: slides over the right of the telemetry history, so the readings stay clickable beside it */
    .review-tel { position: relative; }
    .review-map { position: absolute; top: 0; right: 0; bottom: 0; width: min(62%, 32rem); z-index: 5;
                  display: flex; flex-direction: column; background: var(--card); border-left: 1px solid var(--edge2);
                  box-shadow: -10px 0 28px rgba(0, 0, 0, 0.16); transform: translateX(100%); visibility: hidden;
                  transition: transform 250ms ease, visibility 0s linear 250ms; }
    .review-map.open { transform: none; visibility: visible; transition: transform 250ms ease; }
    .review-map-canvas { position: relative; z-index: 0; flex: 1 1 auto; min-height: 12rem; background: var(--rail); }
    /* the violation's pin, shared with the portal's inspection map drawer */
    .vmap-pin { color: var(--brand); font-size: 30.4px; line-height: 1; text-align: center;
                filter: drop-shadow(0 2px 3px rgba(0, 0, 0, 0.35)); }
    @media (max-width: 900px) { .review-map { width: 100%; } }
    /* too narrow to sit side by side: the history takes the whole area, and its close button returns */
    @media (max-width: 900px) {
      .review-body.split .review-list { display: none; }
      .review-body.split .review-tel { flex-basis: 100%; border-left-width: 0; }
    }
    @media (prefers-reduced-motion: reduce) {
      .review-list, .review-tel, .review-map { transition: none; }
    }
"""

MARKUP = """
  <!-- REVIEW WORKBENCH: the one place a verdict can be set (review_modal.py) -->
  <div id="review-backdrop" onclick="Review.close()" class="fixed inset-0 bg-slate/40 backdrop-blur-sm z-50 transition-opacity duration-200 opacity-0 pointer-events-none"></div>
  <div id="review-modal" class="fixed inset-0 z-50 hidden items-center justify-center p-5 pointer-events-none">
    <div class="review-panel bg-card rounded-2xl shadow-2xl shadow-slate/25 pointer-events-auto flex flex-col overflow-hidden">

      <div class="px-5 py-3.5 bg-rail flex flex-wrap items-center justify-between gap-3 flex-shrink-0">
        <div class="flex items-center gap-3 min-w-0">
          <span class="w-9 h-9 rounded-xl bg-brand text-ice-lt shadow-sm shadow-brand/30 flex items-center justify-center flex-shrink-0">
            <i class="fa-solid fa-gavel"></i>
          </span>
          <div class="min-w-0">
            <h2 id="review-heading" class="text-base font-bold text-ink leading-tight">Review Violations</h2>
            <p id="review-subtitle" class="text-xs text-ink2 font-mono truncate">-</p>
          </div>
        </div>
        <button onclick="Review.close()" title="Close (Esc)" class="w-9 h-9 rounded-xl bg-card hover:bg-head text-ink2 hover:text-ink border border-edge flex items-center justify-center transition flex-shrink-0">
          <i class="fa-solid fa-xmark"></i>
        </button>
      </div>

      <div class="px-5 py-3 flex flex-wrap items-center gap-2.5 border-b border-edge flex-shrink-0">
        <div class="relative flex-1 min-w-[16rem]">
          <i class="fa-solid fa-magnifying-glass absolute left-3.5 top-1/2 -translate-y-1/2 text-ink3 text-sm pointer-events-none"></i>
          <input type="text" id="review-search" autocomplete="off" oninput="Review.render()" placeholder="Search vehicle, driver, region, type or location..."
                 class="w-full bg-card border border-edge rounded-xl pl-10 pr-8 py-2 text-sm text-ink placeholder-ink3 focus:outline-none focus:border-accent focus:ring-1 focus:ring-accent/40">
          <button onclick="document.getElementById('review-search').value=''; Review.render();" title="Clear" class="absolute right-2.5 top-1/2 -translate-y-1/2 text-ink3 hover:text-ink text-xs">
            <i class="fa-solid fa-xmark"></i>
          </button>
        </div>
        <select id="review-verdict" onchange="Review.render()" class="bg-card border border-edge rounded-xl px-3 py-2 text-sm text-ink focus:outline-none focus:border-accent">
          <option value="PENDING" selected>Pending only</option>
          <option value="ALL">All verdicts</option>
          <option value="GENUINE">Genuine</option>
          <option value="FALSE">False</option>
        </select>
        <select id="review-type" onchange="Review.render()" class="bg-card border border-edge rounded-xl px-3 py-2 text-sm text-ink focus:outline-none focus:border-accent">
          <option value="ALL" selected>All violation types</option>
        </select>
        <select id="review-region" onchange="Review.render()" class="bg-card border border-edge rounded-xl px-3 py-2 text-sm text-ink focus:outline-none focus:border-accent">
          <option value="ALL" selected>All regions</option>
        </select>
      </div>

      <div id="review-body" class="review-body">
        <div class="review-list">
          <div class="review-head text-[11px] uppercase tracking-wider font-bold text-ink bg-head flex-shrink-0">
            <span>Time (PKT)</span><span>Violation</span><span>Vehicle</span><span class="sb">Seatbelt</span><span class="drv">Driver</span><span class="reg">Region</span><span class="loc">Location</span><span class="text-center">Review</span>
          </div>

          <!-- only the rows in view exist in the DOM, so a 30-day period stays smooth -->
          <div id="review-scroll" class="flex-1 min-h-0 overflow-auto">
            <div id="review-spacer" style="position: relative;"><div id="review-rows" style="position: absolute; left: 0; right: 0;"></div></div>
            <div id="review-empty" class="hidden py-14 text-center text-ink2">
              <i class="fa-solid fa-circle-check text-ok text-2xl mb-2 block"></i>
              <strong class="text-ink text-sm">Nothing matches these filters</strong>
              <p class="text-xs text-ink3 mt-1">Clear the search, or switch the verdict filter to All.</p>
            </div>
          </div>
        </div>

        <!-- the selected violation's telemetry history; zero-width until a row is clicked -->
        <aside id="review-tel" class="review-tel" aria-label="Telemetry history" aria-hidden="true">
          <div class="px-4 py-2.5 bg-head flex items-center justify-between gap-3 flex-shrink-0">
            <div class="min-w-0">
              <h3 class="text-sm font-bold text-ink leading-tight">Telemetry History</h3>
              <p id="review-tel-sub" class="text-[11px] text-ink2 font-mono truncate">-</p>
            </div>
            <div class="flex items-center gap-2 flex-shrink-0">
              <button onclick="Review.openMap(Review.telMarkIndex)" title="Show this history's track on a map, at the alert's reading" class="h-8 px-2.5 rounded-lg bg-card hover:bg-rail text-ink2 hover:text-ink border border-edge flex items-center gap-1.5 text-xs font-bold transition">
                <i class="fa-solid fa-map-location-dot text-accent-deep"></i>Map
              </button>
              <button onclick="Review.closeTelemetry()" title="Close telemetry (Esc)" class="w-8 h-8 rounded-lg bg-card hover:bg-rail text-ink2 hover:text-ink border border-edge flex items-center justify-center transition">
                <i class="fa-solid fa-xmark text-sm"></i>
              </button>
            </div>
          </div>
          <div id="review-tel-summary" class="px-4 py-2 border-b border-edge flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink2 flex-shrink-0"></div>
          <div id="review-tel-body" class="flex-1 min-h-0 overflow-auto"></div>

          <!-- a reading's position on the map, over the track of the whole history; opened from a Location cell -->
          <div id="review-map" class="review-map" aria-hidden="true">
            <div class="px-3 py-2 bg-head flex items-center justify-between gap-2 flex-shrink-0">
              <div class="min-w-0">
                <h4 class="text-xs font-bold text-ink leading-tight">Reading on the map</h4>
                <p id="review-map-sub" class="text-[11px] text-ink2 font-mono truncate">-</p>
              </div>
              <button onclick="Review.closeMap()" title="Close map (Esc)" class="w-7 h-7 rounded-lg bg-card hover:bg-rail text-ink2 hover:text-ink border border-edge flex items-center justify-center transition flex-shrink-0">
                <i class="fa-solid fa-xmark text-xs"></i>
              </button>
            </div>
            <div class="relative flex-1 min-h-0 flex flex-col">
              <div id="review-map-canvas" class="review-map-canvas"></div>
              <div id="review-map-nomap" class="hidden absolute inset-0 flex-col items-center justify-center gap-2 text-center text-ink2 text-xs p-6 bg-rail">
                <i class="fa-solid fa-location-crosshairs text-2xl text-ink3"></i>
                <span id="review-map-nomap-text">No GPS position in this reading.</span>
              </div>
            </div>
            <dl id="review-map-facts" class="px-3 py-2.5 border-t border-edge grid grid-cols-[5.5rem_minmax(0,1fr)] gap-x-2 gap-y-1.5 text-xs flex-shrink-0"></dl>
          </div>
        </aside>
      </div>

      <div class="px-5 py-2.5 bg-rail flex flex-wrap items-center justify-between gap-3 text-xs font-semibold text-ink2 flex-shrink-0">
        <span id="review-count">-</span>
        <span class="font-mono text-ink3">Verdicts save immediately · click the same verdict again to clear it</span>
      </div>
    </div>
  </div>
"""

SCRIPT = """
  // ---------------------------------------------------------------- review workbench (review_modal.py)
  // "Unassigned" is not a place: it is the fallback for a vehicle whose region is blank in Wialon,
  // so it is never offered as a filter. Those violations still appear under "All regions".
  const UNASSIGNED_REGION = 'Unassigned';

  // Whether this fleet's vehicles carry a seat belt sensor (tenants.Tenant.seatbelt_sensor). Pages for a
  // fleet without one are served with this false, and every Seatbelt column is left out.
  const HAS_SEATBELT = true;
  // Whether this fleet has Fatigue Driving; without it the drive timer and the limits it uses are left out.
  const HAS_FATIGUE = true;
  // Served true for a tenant showing today's Wialon events as they arrive (tenants.Tenant.live_only).
  const LIVE_ONLY = false;
  const LIVE_CHECK_MS = 30000;
  // A seat belt reading as a chip: "Connected" | "Disconnected" | "No sensor", or none (no reading)
  function seatbeltChip(state) {
    const cls = state === 'Connected' ? 'bg-ok-soft text-ok-deep border-ok/40'
      : state === 'Disconnected' ? 'bg-danger-soft text-danger border-danger/40'
      : 'bg-rail text-ink3 border-edge';
    const text = state || '-';
    const tip = state === 'Connected' ? 'Seat belt connected' : state === 'Disconnected' ? 'Seat belt disconnected'
      : state === 'No sensor' ? 'This vehicle has no seat belt sensor in Wialon' : 'No seat belt reading at this time';
    return `<span class="inline-block px-1.5 py-0.5 rounded border font-mono text-[11px] font-bold whitespace-nowrap ${cls}" data-tip="${tip}">${text}</span>`;
  }

  const Review = {
    host: null,
    open: false,
    all: [],          // the violations this opening is working on
    rows: [],         // the filtered subset currently listed
    focusKey: null,   // a violation arrived at from a chart, highlighted in the list
    selectedKey: null,  // the violation whose telemetry history is open beside the list
    telSeq: 0,          // bumped per request, so a slow answer for an earlier row is dropped
    telCache: {},       // key -> loaded history, so going back to a row is instant

    key(v) { return `${v.vehicle_id}|${v.type}|${v.time_unix}`; },

    el(id) { return document.getElementById(id); },

    rowHeight() {
      const root = getComputedStyle(document.documentElement);
      return parseFloat(root.getPropertyValue('--rvrow-h')) * parseFloat(root.fontSize);
    },

    GROUP_GAP_SEC: 300,
    GROUPED: ['OVERSPEED', 'OVERSPEED_HIGHWAY', 'OVERSPEED_MOTORWAY'],

    // One row per group: the group's first alert, as itself or, when others follow it within
    // GROUP_GAP_SEC, as a copy carrying them all in .members. list is oldest first. Only alerts with the
    // same verdict are grouped, so a row never hides a verdict that differs.
    group(list) {
      const last = {}, out = [];
      list.forEach(v => {
        if (!this.GROUPED.includes(v.type)) { out.push([v]); return; }
        const k = `${v.vehicle_id}|${v.type}|${v.verdict || ''}`, g = last[k];
        if (g && v.time_unix - g[g.length - 1].time_unix <= this.GROUP_GAP_SEC) g.push(v);
        else out.push(last[k] = [v]);
      });
      return out.map(g => g.length === 1 ? g[0] : { ...g[0], members: g });
    },
    members(row) { return row.members || [row]; },
    has(row, key) { return this.members(row).some(v => this.key(v) === key); },
    // distinct alerts in a row: Wialon's double-fired copies of one second count once
    alerts(row) { return new Set(this.members(row).map(v => this.key(v))).size; },
    topSpeed(row) { return Math.max(...this.members(row).map(v => v.speed_kmh || 0)); },
    repeatLine(row) {
      const n = this.alerts(row);
      if (n < 2) return '';
      const m = this.members(row), top = this.topSpeed(row), until = m[m.length - 1].time.slice(11, 16);
      const text = `${n} alerts to ${until}${top ? ` · max ${Math.round(top)}` : ''}`;
      const tip = `${n} alerts from ${m[0].time.slice(11)} to ${m[m.length - 1].time.slice(11)}${top ? `, top speed ${Math.round(top)} km/h` : ''}. A verdict here is saved for all of them.`;
      return `<span class="rpt" data-tip="${tip}">${text}</span>`;
    },

    pending() { return this.all.filter(v => !v.verdict).length; },

    // ctx: {plate, vehicleId, focusKey} from a chart, or {} from a header button
    async show(ctx) {
      const h = this.host;
      if (!h) return;
      ctx = ctx || {};
      let rows;
      try {
        rows = await Promise.resolve(h.violations(ctx));
      } catch (e) {
        h.toast('Could not open the review list', e.message);
        return;
      }
      if (!rows) return;

      this.all = rows.slice().sort((a, b) => a.time_unix - b.time_unix);
      this.focusKey = ctx.focusKey || null;
      this.open = true;
      this.el('review-modal').classList.remove('hidden');
      this.el('review-backdrop').classList.remove('opacity-0', 'pointer-events-none');
      this.el('review-heading').textContent = ctx.plate ? `Review · ${ctx.plate}` : 'Review Violations';
      this.fillFilters();
      this.el('review-search').value = '';
      // arriving from a chart shows every verdict, or an already-judged violation would be missing
      this.el('review-verdict').value = ctx.focusKey || ctx.plate ? 'ALL' : 'PENDING';
      this.el('review-scroll').scrollTop = 0;
      this.closeTelemetry({ quiet: true });
      this.telCache = {};
      this.render();
      this.scrollToFocus();
      if (!ctx.plate) this.el('review-search').focus();
      if (h.onOpen) h.onOpen();
    },

    close() {
      if (!this.open) return;
      this.open = false;
      this.focusKey = null;
      this.closeTelemetry({ quiet: true });
      this.el('review-modal').classList.add('hidden');
      this.el('review-backdrop').classList.add('opacity-0', 'pointer-events-none');
      if (this.host && this.host.onClose) this.host.onClose();
    },

    scrollToFocus() {
      if (!this.focusKey) return;
      const i = this.rows.findIndex(v => this.has(v, this.focusKey));
      if (i < 0) return;
      const scroll = this.el('review-scroll'), h = this.rowHeight();
      // centre it rather than pin it to the top edge, so its neighbours are visible too
      scroll.scrollTop = Math.max(0, (i * h) - (scroll.clientHeight / 2) + h);
      this.render({ keepRows: true });
    },

    // the type and region choices come from what this opening actually contains
    fillFilters() {
      const h = this.host;
      const typeSel = this.el('review-type'), regionSel = this.el('review-region');
      const types = [...new Set(this.all.map(v => v.type))].sort((a, b) => h.typeLabel(a).localeCompare(h.typeLabel(b)));
      const regions = [...new Set(this.all.map(v => v.vehicle_region))]
        .filter(r => r && r !== UNASSIGNED_REGION).sort();
      typeSel.innerHTML = '<option value="ALL">All violation types</option>'
        + types.map(t => `<option value="${h.esc(t)}">${h.esc(h.typeLabel(t))}</option>`).join('');
      regionSel.innerHTML = '<option value="ALL">All regions</option>'
        + regions.map(r => `<option value="${h.esc(r)}">${h.esc(r)}</option>`).join('');
      typeSel.value = 'ALL';
      regionSel.value = 'ALL';
    },

    filtered() {
      const h = this.host;
      const q = (this.el('review-search').value || '').trim().toLowerCase();
      const verdict = this.el('review-verdict').value;
      const type = this.el('review-type').value;
      const region = this.el('review-region').value;
      return this.all.filter(v => {
        if (type !== 'ALL' && v.type !== type) return false;
        if (region !== 'ALL' && (v.vehicle_region || '') !== region) return false;
        if (verdict === 'PENDING' && v.verdict) return false;
        if ((verdict === 'GENUINE' || verdict === 'FALSE') && v.verdict !== verdict) return false;
        if (!q) return true;
        return [v.vehicle, v.driver, v.vehicle_region, h.typeLabel(v.type), v.location, v.time]
          .some(f => String(f || '').toLowerCase().includes(q));
      });
    },

    buttons(v) {
      const h = this.host, key = this.key(v);
      const button = (verdict, label, onCls) => {
        const on = v.verdict === verdict;
        return `<button onclick="event.stopPropagation(); Review.setVerdict('${key}', '${verdict}')" onkeydown="event.stopPropagation()" data-tip="${on ? 'Click again to clear' : 'Mark as ' + label}"
          class="px-2 py-1 rounded-md text-[11px] font-bold border transition ${on ? onCls : 'bg-rail text-ink3 border-edge hover:text-ink hover:border-accent'}">${label}</button>`;
      };
      return `<div class="flex items-center justify-center gap-1">
        ${button('GENUINE', 'Genuine', 'bg-ok text-ice-lt border-ok')}
        ${button('FALSE', 'False', 'bg-danger text-ice-lt border-danger')}
      </div>`;
    },

    // Virtual list: the spacer is the full height, and only the visible slice is built
    render(opts) {
      if (!this.open) return;
      const h = this.host;
      if (!(opts && opts.keepRows)) {
        this.rows = this.group(this.filtered());
        // a filter that hides the open violation closes its history rather than leave it mismatched
        if (this.selectedKey && !this.rows.some(v => this.key(v) === this.selectedKey)) this.closeTelemetry({ quiet: true });
      }
      const scroll = this.el('review-scroll'), spacer = this.el('review-spacer');
      const rowsEl = this.el('review-rows'), emptyEl = this.el('review-empty');
      const rowH = this.rowHeight();
      const period = h.period() || {};

      this.el('review-subtitle').textContent =
        period.label ? `${period.label}: ${period.from} to ${period.to} PKT` : '';
      const shown = this.rows.reduce((n, v) => n + this.members(v).length, 0);
      this.el('review-count').textContent =
        `Showing ${shown.toLocaleString()} of ${this.all.length.toLocaleString()} violations${shown > this.rows.length ? ` in ${this.rows.length.toLocaleString()} rows` : ''} · ${this.pending().toLocaleString()} still pending`;

      emptyEl.classList.toggle('hidden', this.rows.length > 0);
      spacer.style.height = (this.rows.length * rowH) + 'px';
      if (!this.rows.length) { rowsEl.innerHTML = ''; return; }

      const first = Math.max(0, Math.floor(scroll.scrollTop / rowH) - 6);
      const visible = Math.ceil(scroll.clientHeight / rowH) + 12;
      const slice = this.rows.slice(first, first + visible);
      rowsEl.style.transform = `translateY(${first * rowH}px)`;
      rowsEl.innerHTML = slice.map(v => {
        const named = v.vehicle_region && v.vehicle_region !== UNASSIGNED_REGION;
        const key = this.key(v), selected = key === this.selectedKey;
        return `
        <div class="rvrow${this.focusKey && this.has(v, this.focusKey) ? ' rvrow-focus' : ''}${selected ? ' rvrow-selected' : ''}"
          role="button" tabindex="0" aria-pressed="${selected}"
          onclick="Review.select('${key}')" onkeydown="if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); Review.select('${key}'); }">
          <span class="cell font-mono text-ink">${h.esc(v.time)}${this.repeatLine(v)}</span>
          <span class="cell">${h.typeBadge(v.type)}</span>
          <span class="cell font-mono font-bold text-ink">${h.esc(v.vehicle)}</span>
          <span class="cell sb">${seatbeltChip((v.telemetry || {}).seatbelt)}</span>
          <span class="cell drv text-ink2">${h.esc(v.driver || 'Unassigned')}</span>
          <span class="cell reg ${named ? 'text-ink2' : 'text-ink3'}"
            ${named ? '' : 'data-tip="No region set in Wialon for this vehicle"'}
            >${h.esc(named ? v.vehicle_region : '—')}</span>
          <span class="cell loc text-ink2" data-tip="${h.esc(v.details || '')}">${h.esc(v.location || '-')}</span>
          <span>${this.buttons(v)}</span>
        </div>`;
      }).join('');
    },

    // Clicking the verdict a violation already has clears it back to pending. On a grouped row it is
    // saved for every alert in the group.
    async setVerdict(key, verdict) {
      const h = this.host;
      const row = this.rows.find(v => this.key(v) === key);
      if (!row || this.saving) return;
      const next = row.verdict === verdict ? null : verdict;
      const keys = [...new Set(this.members(row).map(v => this.key(v)))];
      const failed = [];
      this.saving = true;
      try {
        for (let i = 0; i < keys.length; i += 4) {
          await Promise.all(keys.slice(i, i + 4).map(async k => {
            const [vehicleId, type, timeUnix] = k.split('|');
            try {
              const res = await fetch('/api/review', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ vehicle_id: Number(vehicleId), type, time_unix: Number(timeUnix), verdict: next })
              });
              const data = await res.json();
              if (!res.ok || data.status !== 'success') throw new Error(data.message || 'Could not save the review');
              this.all.forEach(v => { if (this.key(v) === k) v.verdict = next; });
              if (h.onVerdict) h.onVerdict(k, next);
            } catch (e) { failed.push(e.message); }
          }));
        }
      } finally { this.saving = false; }
      if (failed.length) {
        // some alerts of the group may have been saved: list the rows again so each shows its own verdict
        h.toast('Review not saved', keys.length > 1 ? `${failed.length} of ${keys.length} alerts: ${failed[0]}` : failed[0]);
        this.render();
        return;
      }
      row.verdict = next;
      // keep the row in place while its verdict changes, even under the "Pending only" filter
      this.render({ keepRows: true });
    },

    // ------------------------------------------------------------ telemetry history (split view)
    TEL_PAD_SEC: 300,   // read this much either side of the alert, as the portal's Inspect view does

    // The span the alert was raised on: Fatigue Driving's whole drive run, else the trigger instant
    // Seatbelt On - Ignition Off reads 3h back so the server can start the history at the last
    // ignition-on reading, and runs 1h30 past the alert: the hour checked plus one parked heartbeat
    telWindow(v) {
      const t = Math.round(v.time_unix);
      if (v.type === 'SEAT_BELT_IGNITION_OFF') return { from: t - 3 * 3600, to: t + 90 * 60, seatbelt: true };
      const run = (v.type === 'FATIGUE_DRIVING' && v.continuous_drive_minutes) ? Math.round(v.continuous_drive_minutes * 60) : 0;
      const m = this.members(v);
      return { from: t - run - this.TEL_PAD_SEC, to: Math.round(m[m.length - 1].time_unix) + this.TEL_PAD_SEC };
    },
    telChecks: {},      // review key -> the server's seatbelt hour check, for Seatbelt On - Ignition Off

    select(key) {
      const v = this.rows.find(x => this.key(x) === key) || this.all.find(x => this.key(x) === key);
      if (!v) return;
      if (key === this.selectedKey) return;
      this.selectedKey = key;
      // an open map follows to the new violation once its history has loaded
      this.mapFollow = this.mapIndex != null;
      this.closeMap();
      this.telRows = [];
      const body = this.el('review-body');
      const opening = !body.classList.contains('split');
      body.classList.add('split');
      this.el('review-tel').setAttribute('aria-hidden', 'false');
      this.render({ keepRows: true });
      // rows are a fixed height, so once the width has settled only the visible slice needs redrawing
      if (opening) setTimeout(() => this.render({ keepRows: true }), 270);
      this.renderTelHeader(v);
      this.loadTelemetry(v);
    },

    closeTelemetry(opts) {
      this.selectedKey = null;
      this.telSeq++;                          // anything still in flight is no longer wanted
      this.mapFollow = false;
      this.closeMap();
      const body = this.el('review-body');
      if (!body || !body.classList.contains('split')) return;
      body.classList.remove('split');
      this.el('review-tel').setAttribute('aria-hidden', 'true');
      if (!(opts && opts.quiet)) {
        this.render({ keepRows: true });
        setTimeout(() => this.render({ keepRows: true }), 270);
      }
    },

    renderTelHeader(v) {
      const h = this.host;
      this.el('review-tel-sub').textContent = `${v.vehicle} · ${h.typeLabel(v.type)} · ${v.time} PKT`;
      const named = v.vehicle_region && v.vehicle_region !== UNASSIGNED_REGION;
      const item = (label, value) => `<span><span class="text-ink3">${label}</span> <span class="font-semibold text-ink">${value}</span></span>`;
      this.el('review-tel-summary').innerHTML = [
        `<span class="font-mono font-bold text-ink">${h.esc(v.vehicle)}</span>`,
        h.typeBadge(v.type),
        item('Time', `<span class="font-mono">${h.esc(v.time)}</span>`),
        item('Region', h.esc(named ? v.vehicle_region : '—')),
        item('Driver', h.esc(v.driver || 'Unassigned')),
      ].join('');
    },

    telState(icon, title, text, retry) {
      this.el('review-tel-body').innerHTML = `
        <div class="py-14 px-6 text-center text-ink2">
          <i class="fa-solid ${icon} text-2xl mb-2 block"></i>
          <strong class="text-ink text-sm">${title}</strong>
          ${text ? `<p class="text-xs text-ink3 mt-1">${text}</p>` : ''}
          ${retry ? `<button onclick="Review.retryTelemetry()" class="mt-3 px-3 py-1.5 rounded-lg text-xs font-bold bg-brand text-ice-lt hover:bg-brand-deep transition">Try again</button>` : ''}
        </div>`;
    },

    retryTelemetry() {
      const v = this.rows.find(x => this.key(x) === this.selectedKey);
      if (v) this.loadTelemetry(v);
    },

    async loadTelemetry(v) {
      const h = this.host, key = this.key(v), cacheKey = `${key}|${this.telWindow(v).to}`, seq = ++this.telSeq;
      const cached = this.telCache[cacheKey];
      if (cached) { this.renderTelemetry(v, cached); return; }
      this.telState('fa-spinner fa-spin text-ink3', 'Loading telemetry history', `Reading ${h.esc(v.vehicle)} from Wialon around ${h.esc(v.time)}`);
      const w = this.telWindow(v);
      try {
        let url = `/api/vehicle-report?vehicleId=${encodeURIComponent(v.vehicle_id)}&vehicleName=${encodeURIComponent(v.vehicle)}&from=${w.from}&to=${w.to}`;
        if (w.seatbelt) url += `&type=SEAT_BELT_IGNITION_OFF&at=${Math.round(v.time_unix)}`;
        const res = await fetch(url);
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || data.detail || `The server answered ${res.status}`);
        if (data.seatbelt_check) this.telChecks[key] = data.seatbelt_check;
        // oldest first, so the history reads forwards into the alert and out the other side
        const rows = (data.timeline || []).slice().sort((a, b) => a.time_unix - b.time_unix);
        this.telCache[cacheKey] = rows;
        if (seq === this.telSeq) this.renderTelemetry(v, rows);
      } catch (e) {
        if (seq === this.telSeq) this.telState('fa-triangle-exclamation text-danger', 'Could not load telemetry', h.esc(e.message), true);
      }
    },

    renderTelemetry(v, rows) {
      const h = this.host, box = this.el('review-tel-body');
      if (!rows.length) {
        const w = this.telWindow(v);
        this.telState('fa-satellite-dish text-ink3', 'No telemetry for this time',
          `${h.esc(v.vehicle)} sent no messages between ${this.clock(w.from)} and ${this.clock(w.to)} PKT.`);
        return;
      }
      // the message the alert was raised at: the reading nearest its time
      const mark = rows.reduce((best, r) => Math.abs(r.time_unix - v.time_unix) < Math.abs(best.time_unix - v.time_unix) ? r : best, rows[0]);
      const nearest = at => rows.reduce((best, r) => Math.abs(r.time_unix - at) < Math.abs(best.time_unix - at) ? r : best, rows[0]);
      const marks = new Set(this.members(v).map(m => nearest(m.time_unix)));
      this.telRows = rows;
      this.telMarkIndex = rows.indexOf(mark);
      const check = this.telChecks[this.key(v)];
      const hourEnd = check ? check.hour_to : null;
      const ok = check && check.verdict === 'GENUINE';
      box.innerHTML = (check ? `
        <div class="px-4 py-2 text-xs font-semibold border-b border-edge ${ok ? 'bg-ok-soft text-ok-deep' : 'bg-warn-soft text-warn-deep'}">
          <i class="fa-solid ${ok ? 'fa-circle-check' : 'fa-circle-question'} mr-1"></i>${h.esc(check.reason)}
          <span class="font-mono font-normal opacity-80">(hour checked ${this.clock(check.hour_from)}–${this.clock(check.hour_to)} PKT)</span>
        </div>` : '') + `
        <table class="tel-table">
          <thead><tr><th>Time (PKT)</th><th>Speed</th><th>Ignition</th>${HAS_SEATBELT ? '<th>Seatbelt</th>' : ''}
            ${HAS_FATIGUE ? '<th data-tip="Drive time without a reset stop, or how long the current stop has lasted">Drive / Stop</th>' : ''}
            <th>State</th><th>Location</th></tr></thead>
          <tbody>${rows.map((r, i) => {
            const isMark = marks.has(r), spd = r.speed || 0, on = r.ignition === 'ON';
            const after = hourEnd != null && r.time_unix > hourEnd;
            const tip = isMark ? `The reading this ${h.esc(h.typeLabel(v.type))} was raised at. Click a reading to see it on the map.`
              : r.blip ? 'A short ignition-on blip with no movement: counted as a tracker error'
              : after ? 'After the hour that was checked' : '';
            return `<tr data-i="${i}" onclick="Review.openMap(${i})" class="${isMark ? 'tel-mark' : ''}" style="${after ? 'opacity:.5' : ''}" ${tip ? `data-tip="${tip}"` : ''}>
              <td class="font-mono text-ink">${h.esc(r.time)}</td>
              <td><span class="px-1.5 py-0.5 rounded font-mono font-bold ${spd > 0 ? 'bg-warn-soft text-warn-deep border border-warn/40' : 'bg-rail text-ink3 border border-edge'}">${spd} km/h</span></td>
              <td><span class="px-1.5 py-0.5 rounded font-mono font-bold ${on ? 'bg-ok-soft text-ok-deep border border-ok/40' : 'bg-rail text-ink3 border border-edge'}">${on ? 'IGN ON' : 'IGN OFF'}</span>${r.blip ? ' <span class="px-1 py-0.5 rounded font-mono text-[10px] font-bold text-ink3 border border-dashed border-edge">BLIP</span>' : ''}</td>
              ${HAS_SEATBELT ? `<td>${seatbeltChip(r.seatbelt)}</td>` : ''}
              ${HAS_FATIGUE ? `<td class="font-mono font-bold text-ink">${h.esc(r.dwell_rest || '-')}</td>` : ''}
              <td class="text-ink2 font-semibold">${h.esc(r.state || '-')}</td>
              <td class="tel-loc" data-tip="${this.coords(r) ? `${r.lat}, ${r.lon} · click to show on the map` : 'No GPS position in this reading'}">
                <button type="button" class="tel-loc-btn"><i class="fa-solid ${this.coords(r) ? 'fa-map-location-dot' : 'fa-location-crosshairs'}"></i><span>${h.esc(r.location || '-')}</span></button>
              </td>
            </tr>`;
          }).join('')}</tbody>
        </table>`;
      // bring the alert's own reading into view, with some history above it
      const markEl = box.querySelector('tr.tel-mark');
      if (markEl) box.scrollTop = Math.max(0, markEl.offsetTop - box.clientHeight / 3);
      if (this.mapFollow) { this.mapFollow = false; this.openMap(this.telMarkIndex); }
    },

    // ------------------------------------------------------------ map drawer (over the telemetry history)
    telRows: [],        // the open history's readings, oldest first
    telMarkIndex: null, // which of them the alert was raised at
    mapIndex: null,     // the reading the map drawer shows; null while it is closed
    mapFollow: false,
    map: null, mapLayers: null,

    // [lat, lon], or null when a reading has no usable position (missing, or Wialon's 0,0)
    coords(r) {
      const lat = parseFloat(r.lat), lon = parseFloat(r.lon);
      return Number.isFinite(lat) && Number.isFinite(lon) && (lat || lon) ? [lat, lon] : null;
    },

    // The reading's spot, with the whole history drawn as a track and the alert's reading pinned
    openMap(index) {
      const r = this.telRows[index];
      if (!r) return;
      const h = this.host;
      this.mapIndex = index;
      const drawer = this.el('review-map');
      drawer.classList.add('open');
      drawer.setAttribute('aria-hidden', 'false');
      this.el('review-tel-body').querySelectorAll('tr[data-i]').forEach(tr => tr.classList.toggle('tel-map-on', Number(tr.dataset.i) === index));
      this.renderMapFacts(r);

      const at = this.coords(r), leaflet = typeof L !== 'undefined';
      const noMap = this.el('review-map-nomap');
      noMap.classList.toggle('hidden', !!(at && leaflet));
      noMap.classList.toggle('flex', !(at && leaflet));
      this.el('review-map-nomap-text').textContent = !at ? 'No GPS position in this reading.'
        : 'The map could not be loaded. Use the Google Maps link below.';
      if (!at || !leaflet) return;

      if (!this.map) {
        this.map = L.map(this.el('review-map-canvas'));
        L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
          maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        }).addTo(this.map);
        this.mapLayers = L.layerGroup().addTo(this.map);
      }
      this.mapLayers.clearLayers();
      const track = this.telRows.map(x => this.coords(x)).filter(Boolean);
      if (track.length > 1) L.polyline(track, { color: getComputedStyle(document.documentElement).getPropertyValue('--brand').trim() || '#C8102E', weight: 3, opacity: 0.55 }).addTo(this.mapLayers);
      const markAt = this.coords(this.telRows[this.telMarkIndex] || {});
      if (markAt) {
        L.marker(markAt, { icon: L.divIcon({ className: 'vmap-pin', html: '<i class="fa-solid fa-location-dot"></i>', iconSize: [28, 30], iconAnchor: [14, 30] }) })
          .bindTooltip('Alert reading').addTo(this.mapLayers);
      }
      if (index !== this.telMarkIndex) {
        L.circleMarker(at, { radius: 7, color: '#FFFFFF', weight: 2, fillColor: '#1F6F8B', fillOpacity: 1 })
          .bindTooltip(h.esc(r.time)).addTo(this.mapLayers);
      }
      const zoom = this.map.getZoom() || 16;
      this.map.setView(at, Math.max(zoom, 15));
      // the drawer was off screen when the map measured itself; measure again once it has slid in
      setTimeout(() => { if (this.map && this.mapIndex === index) { this.map.invalidateSize(); this.map.panTo(at); } }, 270);
    },

    renderMapFacts(r) {
      const h = this.host, at = this.coords(r);
      const isMark = this.mapIndex === this.telMarkIndex;
      this.el('review-map-sub').textContent = `${r.time} PKT${isMark ? ' · alert reading' : ''}`;
      const fact = (label, value) => `<dt class="text-ink3 font-semibold">${label}</dt><dd class="text-ink min-w-0">${value}</dd>`;
      this.el('review-map-facts').innerHTML = [
        fact('Speed', `<span class="font-mono font-bold">${r.speed || 0} km/h</span> · ${r.ignition === 'ON' ? 'IGN ON' : 'IGN OFF'}`),
        fact('State', h.esc(r.state || '-')),
        fact('Location', h.esc(r.location || '-')),
        fact('Coordinates', at
          ? `<span class="font-mono">${at[0].toFixed(5)}, ${at[1].toFixed(5)}</span>
             <a href="https://www.google.com/maps/search/?api=1&query=${at[0]},${at[1]}" target="_blank" rel="noopener"
                class="ml-1.5 text-accent-deep font-semibold hover:underline whitespace-nowrap">Google Maps <i class="fa-solid fa-arrow-up-right-from-square text-[9px]"></i></a>`
          : '<span class="text-ink3">Not recorded</span>'),
      ].join('');
    },

    closeMap() {
      if (this.mapIndex == null) return;
      this.mapIndex = null;
      const drawer = this.el('review-map');
      drawer.classList.remove('open');
      drawer.setAttribute('aria-hidden', 'true');
      this.el('review-tel-body').querySelectorAll('tr.tel-map-on').forEach(tr => tr.classList.remove('tel-map-on'));
    },

    // epoch second -> HH:MM in PKT, matching the times the backend formats
    clock(epoch) {
      const d = new Date((epoch + 5 * 3600) * 1000);
      return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`;
    },

    bind() {
      if (!HAS_SEATBELT) this.el('review-body').classList.add('no-sb');
      const scroll = this.el('review-scroll');
      if (scroll) scroll.addEventListener('scroll', () => this.render({ keepRows: true }), { passive: true });
      // Esc closes the map first, then the telemetry history, then the window
      window.addEventListener('keydown', e => {
        if (e.key !== 'Escape' || !this.open) return;
        if (this.mapIndex != null) this.closeMap();
        else if (this.selectedKey) this.closeTelemetry(); else this.close();
      });
    }
  };
"""
