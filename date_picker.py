"""
The custom date range picker, shared by both pages.

A plain-JS port of the two-month range calendar in date-range-picker/ (written for React), embedded by
the portal (app.PORTAL_HTML) and by the dashboard (dashboard_page.DASHBOARD_HTML). Each page drops
STYLES into its <style> and SCRIPT into its <script>, then calls RangePicker.create(host, options).

Only days the nightly archive holds complete can be picked: the page reads them from /api/archive/days,
and every day outside that list, today included, is greyed out. While the end of a range is being
picked, the range also stops at the first day the archive is missing, so a range never spans a gap. The
server checks the same thing again (app.period_window), so a hand-made URL cannot get past it.

A picked range travels as a period key, "2026-10-12~2026-10-18", wherever a shortcut ("7D") does.

    RangePicker.create(host, {tone, onChange, single, daysUrl, placeholder, tip})
        host: element the trigger goes in
        tone         'light' (on a card toolbar) or 'dark' (on the dashboard's header)
        onChange     ({from, to}) once both ends are picked, as 'YYYY-MM-DD'
        single       pick one day instead of a range; onChange then gets from === to
        daysUrl      where the pickable days come from ({days: [...] oldest first, today}); default
                     /api/archive/days. The TCS daily summary passes /api/tcs/summary/days.
        placeholder  trigger text while nothing is picked; default "Custom range"
        tip          the trigger's tooltip
        emptyText    shown in the calendar while no day can be picked yet
      -> {set(range or null)}    null shows "Custom range", for when a shortcut is the period
    RangePicker.parse(key)   -> {from, to} for a custom period key, else null
    RangePicker.keyOf(range) -> "from~to"
    RangePicker.label(key)   -> "12 Oct - 18 Oct 2026" for a custom period key, else null
"""

# The page strings are Jinja templates (render_template_string), so nothing below may contain a
# double brace or a brace followed by % or #.

STYLES = r"""
    /* Date range picker (date_picker.py). The calendar is a dark panel over either page. */
    .drp-trigger {
      display: inline-flex; align-items: center; gap: 0.5rem; height: 2.375rem; padding: 0 0.8rem;
      border-radius: 0.75rem; font-size: 14px; font-weight: 700; font-family: inherit;
      cursor: pointer; white-space: nowrap; transition: border-color 0.15s, background 0.15s, color 0.15s;
    }
    .drp-trigger-icon { font-size: 12.8px; flex-shrink: 0; }
    .drp-trigger-text { overflow: hidden; text-overflow: ellipsis; }
    .drp-trigger-badge {
      flex-shrink: 0; padding: 0.05rem 0.45rem; border-radius: 999px;
      font-size: 11px; font-weight: 800; font-family: ui-monospace, monospace;
    }
    .drp-light { background: var(--card); border: 1px solid var(--edge); color: var(--ink2); }
    .drp-light:hover { color: var(--ink); border-color: var(--accent); }
    .drp-light .drp-trigger-icon { color: var(--accent-deep); }
    .drp-dark { background: var(--slate-deep); border: 1px solid var(--slate-deep); color: var(--ice); }
    .drp-dark:hover { color: #FFFFFF; background: var(--slate-hi); }
    .drp-trigger.on { background: var(--brand); border-color: var(--brand); color: var(--ice-lt); box-shadow: 0 2px 8px rgba(0, 0, 0, 0.18); }
    .drp-trigger.on .drp-trigger-icon { color: var(--ice-lt); }
    .drp-trigger.on .drp-trigger-badge { background: rgba(255, 255, 255, 0.2); }
    .drp-trigger.open:not(.on) { border-color: var(--brand); }

    .drp-pop {
      position: fixed; z-index: 9990; visibility: hidden;
      background: var(--slate); border: 1px solid rgba(255, 255, 255, 0.12); border-radius: 0.75rem;
      box-shadow: 0 1.25rem 3rem rgba(0, 0, 0, 0.45); padding: 0.875rem;
      width: max-content; max-width: calc(100vw - 1rem); font-size: 16px; color: #FFFFFF;
    }
    .drp-pop-head { display: flex; align-items: center; justify-content: space-between; gap: 0.75em; margin-bottom: 0.625em; }
    .drp-hint { flex: 1; text-align: center; font-size: 0.6875em; font-weight: 600; letter-spacing: 0.02em; color: rgba(255, 255, 255, 0.55); }
    .drp-nav {
      display: inline-flex; align-items: center; justify-content: center; width: 1.75em; height: 1.75em;
      flex-shrink: 0; border-radius: 0.4375em; background: transparent; font-size: 0.8em;
      border: 1px solid rgba(255, 255, 255, 0.10); color: rgba(255, 255, 255, 0.65); cursor: pointer;
    }
    .drp-nav:hover:not(:disabled) { background: rgba(255, 255, 255, 0.07); border-color: rgba(255, 255, 255, 0.24); color: #FFFFFF; }
    .drp-nav:disabled { opacity: 0.25; cursor: default; }
    .drp-months { display: grid; grid-template-columns: 1fr 1fr; gap: 1.25em; min-width: 32em; }
    .drp-month-label { text-align: center; font-size: 0.8125em; font-weight: 700; margin-bottom: 0.625em; }
    .drp-weekdays, .drp-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 0.125em; }
    .drp-weekdays span { text-align: center; font-size: 0.6875em; font-weight: 600; color: rgba(255, 255, 255, 0.35); padding-bottom: 0.375em; }
    .drp-day {
      aspect-ratio: 1; min-height: 2em; display: flex; align-items: center; justify-content: center;
      border: none; background: transparent; border-radius: 0.4375em; color: rgba(255, 255, 255, 0.85);
      font-size: 0.8125em; font-weight: 500; font-family: inherit; cursor: pointer; transition: background 0.12s, color 0.12s;
    }
    .drp-day:hover:not(:disabled):not(.endpoint) { background: rgba(255, 255, 255, 0.09); color: #FFFFFF; }
    .drp-day:disabled { color: rgba(255, 255, 255, 0.16); cursor: not-allowed; }
    .drp-day.blank { visibility: hidden; }
    .drp-day.today:disabled { box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.14); }
    .drp-day.in-range { background: rgba(var(--brand-rgb), 0.42); color: #FFFFFF; border-radius: 0; }
    .drp-day.endpoint { background: #FFFFFF; color: #111111; font-weight: 700; }
    .drp-pop-foot {
      display: flex; align-items: center; justify-content: space-between; gap: 0.75em; flex-wrap: wrap;
      margin-top: 0.875em; padding-top: 0.75em; border-top: 1px solid rgba(255, 255, 255, 0.07);
    }
    .drp-foot-note { font-size: 0.6875em; font-weight: 600; color: rgba(255, 255, 255, 0.45); }
    .drp-preset {
      padding: 0.25em 0.625em; border-radius: 0.375em; background: rgba(255, 255, 255, 0.05);
      border: 1px solid rgba(255, 255, 255, 0.10); color: rgba(255, 255, 255, 0.75);
      font-size: 0.6875em; font-weight: 700; font-family: inherit; cursor: pointer;
    }
    .drp-preset:hover { background: rgba(var(--brand-rgb), 0.3); border-color: rgba(var(--brand-rgb), 0.6); color: #FFFFFF; }
    .drp-msg { min-width: 32em; padding: 2.5em 0; text-align: center; font-size: 0.8125em; color: rgba(255, 255, 255, 0.6); }
    @media (max-width: 40rem) {
      .drp-months { grid-template-columns: 1fr; min-width: 16em; }
      .drp-msg { min-width: 16em; }
    }
"""

SCRIPT = r"""
    // ---------------------------------------------------------------- date range picker (date_picker.py)
    const RangePicker = (() => {
      const MONTH_NAMES = ['January', 'February', 'March', 'April', 'May', 'June',
        'July', 'August', 'September', 'October', 'November', 'December'];
      const WEEKDAYS = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'];
      const KEY = /^(\d{4}-\d{2}-\d{2})~(\d{4}-\d{2}-\d{2})$/;
      const pad = n => String(n).padStart(2, '0');

      // Days are 'YYYY-MM-DD' and all date sums run in UTC, so the browser's own time zone can never
      // move a day: the archive's days are PKT days, and the server names them.
      const fromDay = k => { const [y, m, d] = k.split('-').map(Number); return new Date(Date.UTC(y, m - 1, d)); };
      const toDay = d => `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
      const addDays = (k, n) => { const d = fromDay(k); d.setUTCDate(d.getUTCDate() + n); return toDay(d); };
      const addMonths = (ym, n) => { const [y, m] = ym.split('-').map(Number); return toDay(new Date(Date.UTC(y, m - 1 + n, 1))).slice(0, 7); };
      const span = (a, b) => Math.round((fromDay(b) - fromDay(a)) / 86400000) + 1;
      const short = (k, year) => { const d = fromDay(k); return `${d.getUTCDate()} ${MONTH_NAMES[d.getUTCMonth()].slice(0, 3)}${year ? ' ' + d.getUTCFullYear() : ''}`; };
      const rangeText = (a, b) => a === b ? short(a, true) : `${short(a, a.slice(0, 4) !== b.slice(0, 4))} – ${short(b, true)}`;
      const h = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

      // The pickable days per source URL, shared by every picker on the page and read again each time
      // one opens: {days: Set, list: [...] oldest first, today}
      const reading = {};
      function readArchive(url) {
        if (!reading[url]) {
          reading[url] = fetch(url)
            .then(r => r.json().then(d => { if (!r.ok) throw new Error(d.error || 'Could not read the archive'); return d; }))
            .then(d => ({ days: new Set(d.days || []), list: d.days || [], today: d.today }))
            .finally(() => { delete reading[url]; });
        }
        return reading[url];
      }

      function create(host, opts) {
        const tone = opts.tone === 'dark' ? 'drp-dark' : 'drp-light';
        const single = !!opts.single;
        const daysUrl = opts.daysUrl || '/api/archive/days';
        const placeholder = opts.placeholder || 'Custom range';
        let archive = null;
        host.innerHTML = `
          <button type="button" class="drp-trigger ${tone}" data-tip="${h(opts.tip || 'Any whole days the nightly archive holds')}">
            <i class="fa-regular fa-calendar drp-trigger-icon"></i>
            <span class="drp-trigger-text">${h(placeholder)}</span>
            <span class="drp-trigger-badge" hidden></span>
          </button>`;
        const trigger = host.querySelector('.drp-trigger');
        let value = null;            // {from, to} on show, or null while a shortcut is the period
        let pop = null;
        let left = null;             // 'YYYY-MM' of the left-hand month
        let draft = null;            // first day, while the end is being picked
        let reach = null;            // last day the draft can stretch to before the archive has a gap
        let hovered = null;
        let problem = null;

        function set(next) {
          value = next && next.from && next.to ? { from: next.from, to: next.to } : null;
          trigger.classList.toggle('on', !!value);
          trigger.querySelector('.drp-trigger-text').textContent = value ? rangeText(value.from, value.to) : placeholder;
          const badge = trigger.querySelector('.drp-trigger-badge');
          badge.hidden = !value || single;
          badge.textContent = value ? `${span(value.from, value.to)}d` : '';
        }

        // The months the arrows can reach: from the oldest archived day's month to the newest one's
        function bounds() {
          const list = archive ? archive.list : [];
          const newest = (list[list.length - 1] || (archive && archive.today) || toDay(new Date())).slice(0, 7);
          const oldest = (list[0] || newest).slice(0, 7);
          const lastLeft = addMonths(newest, -1);
          return { first: oldest < lastLeft ? oldest : lastLeft, last: lastLeft };
        }

        function allowed(k) {
          if (!archive || !archive.days.has(k)) return false;
          return !draft || (k >= draft && k <= reach);
        }

        function monthHtml(ym) {
          const [y, m] = ym.split('-').map(Number);
          const first = new Date(Date.UTC(y, m - 1, 1));
          const count = new Date(Date.UTC(y, m, 0)).getUTCDate();
          const cells = [];
          for (let i = 0; i < first.getUTCDay(); i++) cells.push('<span class="drp-day blank"></span>');
          for (let d = 1; d <= count; d++) {
            const k = `${ym}-${pad(d)}`;
            const ok = allowed(k);
            const today = archive && k === archive.today;
            const why = ok ? '' : (archive && k >= archive.today ? 'Archived after midnight'
              : (draft && archive && archive.days.has(k) ? 'Outside the range you can make from the first day' : 'Not in the archive'));
            cells.push(`<button type="button" class="drp-day${today ? ' today' : ''}" data-day="${k}"${ok ? '' : ` disabled title="${why}"`}>${d}</button>`);
          }
          return `
            <div class="drp-month">
              <div class="drp-month-label">${MONTH_NAMES[m - 1]} ${y}</div>
              <div class="drp-weekdays">${WEEKDAYS.map(w => `<span>${w}</span>`).join('')}</div>
              <div class="drp-grid">${cells.join('')}</div>
            </div>`;
        }

        function render() {
          if (!pop) return;
          const b = bounds();
          const list = archive ? archive.list : [];
          let body;
          if (problem && !archive) body = `<div class="drp-msg">${h(problem)}</div>`;
          else if (!archive) body = '<div class="drp-msg">Reading the archive...</div>';
          else if (!list.length) body = `<div class="drp-msg">${h(opts.emptyText || 'No day is archived yet. Use the shortcuts until the nightly archive has run.')}</div>`;
          else body = `<div class="drp-months">${monthHtml(left)}${monthHtml(addMonths(left, 1))}</div>`;
          const hint = single ? 'Pick a day' : draft
            ? (reach === draft ? 'Only this day can be picked: click it again' : `Pick the last day, up to ${short(reach, true)}`)
            : 'Pick the first day';
          const note = list.length
            ? `${list.length} archived day${list.length === 1 ? '' : 's'} · ${rangeText(list[0], list[list.length - 1])}`
            : 'Whole days, PKT';
          pop.innerHTML = `
            <div class="drp-pop-head">
              <button type="button" class="drp-nav" data-nav="-1" aria-label="Previous month"${left > b.first ? '' : ' disabled'}><i class="fa-solid fa-chevron-left"></i></button>
              <span class="drp-hint">${hint}</span>
              <button type="button" class="drp-nav" data-nav="1" aria-label="Next month"${left < b.last ? '' : ' disabled'}><i class="fa-solid fa-chevron-right"></i></button>
            </div>
            ${body}
            <div class="drp-pop-foot">
              <span class="drp-foot-note">${note}</span>
              ${draft ? '<button type="button" class="drp-preset" data-restart="1">Start again</button>' : ''}
            </div>`;
          paint();
          place();
        }

        // Range colouring only, so hovering does not rebuild the calendar under the pointer
        function paint() {
          const from = draft || (value && value.from);
          const end = draft ? (hovered && hovered >= draft && hovered <= reach ? hovered : draft) : (value && value.to);
          pop.querySelectorAll('[data-day]').forEach(el => {
            const k = el.dataset.day;
            el.classList.toggle('endpoint', !!from && (k === from || k === end));
            el.classList.toggle('in-range', !!from && !!end && k > from && k < end);
          });
        }

        function place() {
          const a = trigger.getBoundingClientRect();
          const w = pop.offsetWidth, ht = pop.offsetHeight, gap = 6, margin = 8;
          let top = a.bottom + gap;
          if (top + ht > window.innerHeight - margin) {
            const above = a.top - gap - ht;
            top = above >= margin ? above : Math.max(margin, window.innerHeight - ht - margin);
          }
          let x = opts.align === 'right' ? a.right - w : a.left;
          x = Math.min(Math.max(margin, x), Math.max(margin, window.innerWidth - w - margin));
          pop.style.top = `${top}px`;
          pop.style.left = `${x}px`;
          pop.style.visibility = 'visible';
        }

        function pick(k) {
          if (single) {
            close();
            set({ from: k, to: k });
            if (opts.onChange) opts.onChange({ from: k, to: k });
            return;
          }
          if (!draft) {
            draft = k;
            reach = k;
            while (archive.days.has(addDays(reach, 1))) reach = addDays(reach, 1);
            hovered = null;
            return render();
          }
          const range = { from: draft, to: k < draft ? draft : k };
          close();
          set(range);
          if (opts.onChange) opts.onChange(range);
        }

        function onDown(e) {
          if (pop && !pop.contains(e.target) && !trigger.contains(e.target)) close();
        }
        function onKey(e) {
          if (e.key !== 'Escape' || !pop) return;
          e.stopPropagation();       // the page's own Escape handling waits until the calendar is shut
          if (draft) { draft = null; render(); } else close();
        }
        const onMove = () => { if (pop) place(); };

        function open() {
          draft = null; hovered = null; problem = null;
          pop = document.createElement('div');
          pop.className = 'drp-pop';
          document.body.appendChild(pop);
          trigger.classList.add('open');
          const aim = () => {
            const b = bounds();
            const want = addMonths((value ? value.to : (archive && archive.list[archive.list.length - 1]) || b.last).slice(0, 7), -1);
            left = want < b.first ? b.first : (want > b.last ? b.last : want);
          };
          aim();
          render();
          readArchive(daysUrl).then(a => { archive = a; if (pop && !draft) { aim(); render(); } })
            .catch(e => { problem = e.message; render(); });
          pop.addEventListener('click', e => {
            const nav = e.target.closest('[data-nav]');
            if (nav && !nav.disabled) { left = addMonths(left, Number(nav.dataset.nav)); return render(); }
            if (e.target.closest('[data-restart]')) { draft = null; return render(); }
            const day = e.target.closest('[data-day]');
            if (day && !day.disabled) pick(day.dataset.day);
          });
          pop.addEventListener('mouseover', e => {
            const day = e.target.closest('[data-day]');
            if (draft && day && !day.disabled && day.dataset.day !== hovered) { hovered = day.dataset.day; paint(); }
          });
          document.addEventListener('mousedown', onDown, true);
          document.addEventListener('keydown', onKey, true);
          window.addEventListener('resize', onMove);
          window.addEventListener('scroll', onMove, true);
        }

        function close() {
          if (!pop) return;
          pop.remove();
          pop = null; draft = null; hovered = null;
          trigger.classList.remove('open');
          document.removeEventListener('mousedown', onDown, true);
          document.removeEventListener('keydown', onKey, true);
          window.removeEventListener('resize', onMove);
          window.removeEventListener('scroll', onMove, true);
        }

        trigger.addEventListener('click', () => (pop ? close() : open()));
        set(null);
        return { set };
      }

      function parse(key) {
        const m = KEY.exec(String(key || ''));
        return m && m[1] <= m[2] ? { from: m[1], to: m[2] } : null;
      }

      return {
        create,
        parse,
        keyOf: r => `${r.from}~${r.to}`,
        label: key => { const r = parse(key); return r ? rangeText(r.from, r.to) : null; },
      };
    })();
"""
