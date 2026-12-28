"""
The portal's light theme, in one place.

Both pages (app.PORTAL_HTML and dashboard_page.DASHBOARD_HTML) drop THEME_HEAD into their <head>, so
the palette cannot drift between them.

Two layers of colour:
  - the chrome - surfaces, text, buttons, tabs, focus rings - is FFC Fleet Safety's palette (ffc/static/css/
    app.css), so every portal looks like one product: TPL red (C8102E, darker 9C0C24) for accents, a pale
    red (FBE4E7) for selection, near-black (1A1A19) for text and the header, and FFC's warm greys
    FCFCFB / F4F4F1 / E9E8E3 / E1E0D9 for every surface and edge (until 2026-11-16 this was the rust
    8F3B3B / charcoal 403737 palette from UI_REDESIGN_AND_FEEDBACK.md);
  - type is FFC's too: Gudea for text, Josefin Sans for headings, served from static/fonts;
  - the data - KPI tiles, violation-type badges, verdicts, telemetry chips - keeps its own semantic
    hues, chosen for what they say: red for speed and alarms, amber for warnings and pending work,
    green for cleared, blue for fleet and night, so the numbers stay legible and distinct.

Text rules: charcoal (ink) on light surfaces; near-white (ice) on solid coloured containers. Every
pairing used here clears WCAG AA.
"""

import os

# Single source of truth. The Tailwind config and the CSS variables below are both generated from it,
# so a colour is written once and reaches utility classes and plain CSS alike.
TOKENS = {
    # surfaces, light to dark: the palette's greys
    "card":        "#FCFCFB",
    "hover":       "#F7F6F2",
    "page":        "#F4F4F1",
    "rail":        "#E9E8E3",
    "head":        "#E1E0D9",
    "edge":        "#E1E0D9",
    "edge2":       "#B9B8B1",

    # text on light surfaces: FFC's exactly (ffc/static/css/app.css --ink, --ink-2, --ink-muted)
    "ink":         "#0B0B0B",
    "ink2":        "#52514E",
    "ink3":        "#898781",

    # text on solid coloured containers
    "ice":         "#F4F4F1",
    "ice-lt":      "#FFFFFF",

    # --- the palette: chrome accents
    # rust: primary buttons, active tabs, the selected row's bar
    "brand":       "#C8102E",
    "brand-deep":  "#9C0C24",
    "brand-soft":  "#FBE4E7",
    # crimson: icons, focus rings, hover borders
    "accent":      "#9C0C24",
    "accent-deep": "#7A0A1C",
    "accent-soft": "#FDEEF0",
    # charcoal: the header bar, tooltips, neutral tiles
    "slate":       "#1A1A19",
    "slate-deep":  "#0B0B0B",
    "slate-soft":  "#ECEBE6",

    # --- semantic hues for data, deliberately outside the palette
    # alarm red: speed, violation counts, a False verdict, errors
    "danger":      "#B42318",
    "danger-deep": "#8A1C14",
    "danger-soft": "#FDE8E6",
    # amber: warnings, pending work, a moving vehicle, daytime
    "warn":        "#B45309",
    "warn-deep":   "#8A3F07",
    "warn-soft":   "#FDF0DC",
    # green: a Genuine verdict, ignition on, nothing to report
    "ok":          "#1F7A4D",
    "ok-deep":     "#155C39",
    "ok-soft":     "#E2F3EA",
    # steel blue: the fleet itself, night time
    "info":        "#1E4E79",
    "info-deep":   "#143A5C",
    "info-soft":   "#E3EDF7",
    # violation-type marks that need their own hue
    "plum":        "#6B3D8F",
    "plum-soft":   "#F1E9F7",
    "teal":        "#0F6E6E",
    "teal-soft":   "#DFF1F0",
    "coffee":      "#7F5436",
    "coffee-soft": "#F4ECE5",
    "amber":       "#B45309",
}


def _nest(tokens):
    """{'brand-deep': v} -> {'brand': {'DEFAULT': ..., 'deep': v}} so Tailwind gives bg-brand-deep."""
    out = {}
    for name, value in tokens.items():
        base, _, suffix = name.partition("-")
        if suffix:
            out.setdefault(base, {})[suffix] = value
        else:
            out.setdefault(base, {})["DEFAULT"] = value
    # a token with only a DEFAULT is better off flat, so bg-card stays bg-card
    return {k: (v["DEFAULT"] if list(v) == ["DEFAULT"] else v) for k, v in out.items()}


def _json(obj, indent=10):
    import json
    return json.dumps(obj, indent=2).replace("\n", "\n" + " " * indent)


def _css_vars(tokens):
    return "\n".join(f"      --{name}: {value};" for name, value in tokens.items())


def _favicon(glyph):
    """
    A browser-tab icon drawn from the theme's own colours: the rounded tile of the page's logo mark,
    in the same brand gradient, with one white glyph on it. Inlined as a data URI because the app
    serves no static files, so there is nothing to keep in sync and nothing extra to fetch.
    """
    from urllib.parse import quote
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
        "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
        f"<stop offset='0' stop-color='{TOKENS['brand-deep']}'/>"
        f"<stop offset='.55' stop-color='{TOKENS['brand']}'/>"
        f"<stop offset='1' stop-color='{TOKENS['accent']}'/>"
        "</linearGradient></defs>"
        "<rect width='32' height='32' rx='7' fill='url(#g)'/>"
        f"<path d='{glyph}' fill='#FFFFFF'/>"
        "</svg>"
    )
    return f'  <link rel="icon" href="data:image/svg+xml,{quote(svg, safe="")}">\n'


def _favicon_file(path):
    """A browser-tab icon from an SVG file, inlined as a data URI so it shows before sign-in too (/static is
    behind the sign-in)."""
    from urllib.parse import quote
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), path), encoding="utf-8") as f:
        svg = f.read().strip()
    return f'  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,{quote(svg, safe="")}">\n'


# Every portal page's tab shows the TPL Trakker logo, as FFC's pages do (the shield and chart marks drawn by
# _favicon were used until 2026-12-03)
FAVICON_TPL = _favicon_file("static/img/tpl-logo.svg")
FAVICON_SHIELD = FAVICON_CHART = FAVICON_TPL


def _favicon_png(path):
    """A PNG browser-tab icon, inlined as a data URI for the same reason as _favicon_file."""
    import base64
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), path), "rb") as f:
        data = base64.b64encode(f.read()).decode("ascii")
    return f'  <link rel="icon" type="image/png" href="data:image/png;base64,{data}">\n'


# The TCS pages' tab shows TCS's own mark (static/img/tcs-icon.png, cut from tcs_trips' customer logo)
FAVICON_TCS = _favicon_png("static/img/tcs-icon.png")


THEME_HEAD = f"""  <script>
    // Semantic colour names for the utility classes; see theme.py for what each one is for.
    // Text sizes are fixed pixels, as on FFC (Bootstrap at 16px): the same on every screen. Layout and
    // spacing are not touched and still follow the window (the html rule below).
    tailwind.config = {{ theme: {{ extend: {{ colors: {_json(_nest(TOKENS))},
      fontSize: {{ xs: ['12px', '16px'], sm: ['14px', '20px'], base: ['15px', '22.5px'], lg: ['18px', '28px'],
                  xl: ['20px', '28px'], '2xl': ['24px', '32px'], '3xl': ['30px', '36px'], '4xl': ['36px', '40px'] }} }} }} }};
  </script>
  <style>
    /* FFC's fonts (Gudea for text, Josefin Sans for headings), served locally from static/fonts */
    @font-face {{ font-family: "Josefin Sans"; font-style: normal; font-weight: 100 700; font-display: swap; src: url(/static/fonts/josefin-sans-latin.woff2) format("woff2"); }}
    @font-face {{ font-family: "Gudea"; font-style: normal; font-weight: 400; font-display: swap; src: url(/static/fonts/gudea-400-latin.woff2) format("woff2"); }}
    @font-face {{ font-family: "Gudea"; font-style: normal; font-weight: 700; font-display: swap; src: url(/static/fonts/gudea-700-latin.woff2) format("woff2"); }}
    /* Light theme: FFC's palette for chrome, semantic hues for data; see theme.py. */
    :root {{
{_css_vars(TOKENS)}
      /* the same chrome colours where CSS needs channels or a shade the tokens do not have; a client skin
         (UNILEVER_SKIN below) overrides these together with the tokens */
      --brand-rgb: 200, 16, 46;
      --shadow-rgb: 26, 26, 25;
      --slate-hi: #2C2C2A;
      --slate-hi2: #3D3D3A;
      --row-sel-hover: #F8D3DA;
      --thead: linear-gradient(180deg, #4B4B48 0%, #343432 48%, #262624 52%, #1F1F1D 100%);
    }}
    /* FFC's base: a fixed 16px root (Bootstrap's) and 15px body text, so the navbar, spacing and text are the
       same size as on FFC on every screen. (The Unilever/SOS dashboard keeps its own window-scaled root,
       set in dashboard_page.py, because its charts are laid out to fit the window; its text stays fixed.) */
    html {{ font-size: 16px; }}
    body {{
      font-family: 'Gudea', system-ui, 'Segoe UI', sans-serif;
      font-size: 15px; line-height: 1.5;
      margin: 0;
      color: var(--ink);
      background-color: var(--page);
      /* FFC's warm off-white page, with the faintest red wash at the top */
      background:
        radial-gradient(ellipse 65% 50% at 50% -10%, rgba(var(--brand-rgb), 0.04), transparent 70%),
        linear-gradient(180deg, var(--card) 0%, var(--page) 45%, #EFEFEA 100%);
      background-attachment: fixed;
    }}
    h1, h2, h3, h4, h5, h6 {{ font-family: 'Josefin Sans', system-ui, 'Segoe UI', sans-serif; }}
    ::-webkit-scrollbar {{ width: 6px; height: 6px; }}
    ::-webkit-scrollbar-track {{ background: var(--rail); }}
    ::-webkit-scrollbar-thumb {{ background: var(--edge2); border-radius: 4px; }}
    ::-webkit-scrollbar-thumb:hover {{ background: var(--ink3); }}

    /* Tooltip: a dark chip, so it reads as an overlay rather than another card */
    .tip {{
      position: fixed; z-index: 60; max-width: 34rem; pointer-events: none;
      background: var(--slate); color: var(--ice-lt); border: 1px solid var(--slate-deep);
      border-radius: 0.625rem; padding: 0.55rem 0.75rem; font-size: 12.8px; line-height: 1.4;
      box-shadow: 0 0.75rem 2rem rgba(var(--shadow-rgb), 0.28); opacity: 0; transition: opacity 120ms ease;
      white-space: pre-wrap; overflow-wrap: anywhere;
    }}
    .tip.show {{ opacity: 1; }}

    .glow-loader-wrapper {{ position: relative; width: 100%; min-height: 10rem; display: flex; align-items: center; justify-content: center; }}
    .glow-loader-wrapper::before {{ content: ''; position: absolute; width: 3.5rem; height: 3.5rem; border-radius: 50%; border: 0.3rem solid var(--edge); box-sizing: border-box; }}
    .glow-loader-container {{
      position: relative; border-radius: 50%; height: 3.5rem; width: 3.5rem;
      animation: rotate_3922 1.1s linear infinite;
      background: conic-gradient(from 0deg, transparent 15%, var(--brand-soft) 45%, var(--brand) 75%, var(--accent) 100%);
      -webkit-mask: radial-gradient(farthest-side, transparent calc(100% - 0.3rem), #fff calc(100% - 0.25rem));
      mask: radial-gradient(farthest-side, transparent calc(100% - 0.3rem), #fff calc(100% - 0.25rem));
    }}
    /* A selected table row: pale red tint, with the red bar drawn inside its first cell, so it sits in
       the cell's padding (never over the text) and no table border or overflow can clip it */
    tr.row-sel > td {{ background: var(--brand-soft); border-top: 1px solid rgba(var(--brand-rgb), 0.20); border-bottom: 1px solid rgba(var(--brand-rgb), 0.20); }}
    tr.row-sel > td:first-child {{ box-shadow: inset 0.25rem 0 0 var(--brand); color: var(--brand-deep); font-weight: 700; }}
    tr.row-sel:hover > td {{ background: var(--row-sel-hover); }}
    /* The telemetry message an alert was raised at: the same shape in alarm red */
    tr.row-mark > td {{ background: var(--danger-soft); }}
    tr.row-mark > td:first-child {{ box-shadow: inset 0.25rem 0 0 var(--danger); color: var(--danger-deep); font-weight: 700; }}

    @keyframes rotate_3922 {{ from {{ transform: rotate(0deg); }} to {{ transform: rotate(360deg); }} }}

    /* ---- FFC's navbar (ffc/templates/base.html + app.css), shared by every portal page ----
       near-black bar with a red underline, TPL logo + "Trakker | name" in Josefin Sans, page links with a
       red-tinted active pill, one solid red action, and the sign-out pill. It stays at the top while the
       page scrolls; --nav-h (set below) lets table headers stick just under it. */
    .ffc-nav {{ position: sticky; top: 0; z-index: 40; background: var(--slate); border-bottom: 3px solid var(--brand); }}
    .ffc-nav-inner {{ max-width: 120rem; margin: 0 auto; padding: 0.6rem 1.75rem; display: flex; align-items: center;
      justify-content: space-between; gap: 0.75rem 1rem; flex-wrap: wrap; }}
    .ffc-nav-left, .ffc-nav-right {{ display: flex; align-items: center; gap: 0.25rem; flex-wrap: wrap; min-width: 0; }}
    .ffc-nav-right {{ gap: 0.5rem; }}
    .ffc-brand {{ display: flex; align-items: center; gap: 0.5rem; margin-right: 1.25rem; padding: 0.3125rem 0; color: #FFFFFF; text-decoration: none; }}
    .ffc-brand img {{ height: 30px; width: 30px; flex: none; }}
    .ffc-brand-text {{ font-family: 'Josefin Sans', system-ui, sans-serif; font-weight: 600; letter-spacing: 0.03em;
      font-size: 18.4px; padding-top: 3px; white-space: nowrap; color: #FFFFFF; }}
    .ffc-brand-text img.ffc-brand-client {{ height: 22px; width: auto; flex: none; margin-left: 0.35rem; margin-top: -3px; }}
    .ffc-brand-text:has(img.ffc-brand-client) {{ display: inline-flex; align-items: center; }}
    .ffc-brand-text .sep {{ color: var(--brand); margin: 0 0.15rem; }}
    .ffc-link {{ font-family: 'Josefin Sans', system-ui, sans-serif; font-size: 15px; color: rgba(255, 255, 255, 0.55);
      padding: 0.5rem 0.85rem; margin: 0 0.1rem; border-radius: 0.4rem; border: 0; background: transparent; cursor: pointer;
      display: inline-flex; align-items: center; gap: 0.45rem; text-decoration: none; white-space: nowrap;
      transition: background-color 0.15s, color 0.15s; }}
    .ffc-link:hover {{ background: rgba(255, 255, 255, 0.08); color: #FFFFFF; }}
    .ffc-link.active {{ color: #FFFFFF; background: rgba(var(--brand-rgb), 0.22); box-shadow: inset 0 -2px 0 var(--brand); }}
    .ffc-btn {{ display: inline-flex; align-items: center; gap: 0.45rem; padding: 0.45rem 0.85rem; border: 0; border-radius: 0.45rem;
      font-weight: 700; font-size: 14px; cursor: pointer; white-space: nowrap; color: #FFFFFF; background: var(--brand);
      transition: background-color 0.15s, box-shadow 0.15s, transform 0.15s; }}
    .ffc-btn:hover {{ background: var(--brand-deep); transform: translateY(-1px); box-shadow: 0 4px 12px rgba(0, 0, 0, 0.25); }}
    .ffc-btn:disabled {{ opacity: 0.5; cursor: not-allowed; transform: none; box-shadow: none; }}
    .ffc-btn.dark {{ background: var(--slate-hi); }}
    .ffc-btn.dark:hover {{ background: var(--slate-hi2); }}
    .ffc-nav .presets {{ background: var(--slate-hi); border: 0; border-radius: 0.55rem; padding: 3px; }}
    .ffc-nav-note {{ font-size: 13px; color: rgba(255, 255, 255, 0.5); white-space: nowrap; margin-right: 0.5rem; }}

    /* ---- FFC's tables (ffc/static/css/app.css: .table-card, .sheet-table) ----
       .ffc-card: rounded, lifted white card that clips its corners without becoming a scroll box;
       .ffc-table: glossy dark header with the red underline (FFC's sheet style: normal case, 11.2px) that sticks under the navbar while the page
       scrolls, soft zebra rows, a pale red hover with a red bar on the hovered row's first cell.
       Row rules sit inside :where() so a page's own row states (selected, alarm) still win. */
    .ffc-card {{ background: var(--card); border-radius: 14px; overflow: clip;
      box-shadow: 0 1px 2px rgba(var(--shadow-rgb), 0.06), 0 10px 28px rgba(var(--shadow-rgb), 0.10); transition: box-shadow 0.2s; }}
    .ffc-card:hover {{ box-shadow: 0 1px 2px rgba(var(--shadow-rgb), 0.06), 0 14px 36px rgba(var(--shadow-rgb), 0.14); }}
    .ffc-table thead th {{ position: sticky; top: var(--nav-h, 0px); z-index: 5;
      background: var(--thead); color: #FFFFFF;
      font-family: 'Josefin Sans', system-ui, sans-serif; font-weight: 600; font-size: 11.2px; line-height: 1.25;
      text-transform: none; letter-spacing: 0; border: 0; padding-top: 0.75rem; padding-bottom: 0.65rem; text-shadow: 0 1px 1px rgba(0, 0, 0, 0.35);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.14), inset 0 -2px 0 var(--brand); }}
    .ffc-table :where(tbody > tr) > td {{ border-bottom: 1px solid #ECEBE6; transition: background-color 0.12s; }}
    /* FFC's cell text (12.5px); :where() keeps it below any size a page sets on a cell itself */
    :where(.ffc-table tbody td) {{ font-size: 12.5px; }}
    .ffc-table :where(tbody > tr:nth-of-type(even)) > td {{ background: #F8F8F5; }}
    .ffc-table :where(tbody > tr:hover) > td {{ background: rgba(var(--brand-rgb), 0.06); }}
    .ffc-table :where(tbody > tr:hover) > td:first-child {{ box-shadow: inset 3px 0 0 var(--brand); }}
    .ffc-table :where(tbody > tr:last-child) > td {{ border-bottom: 0; }}
    /* a table's wrapper: no scroll box, so the header can stick under the navbar; only when a screen is too
       narrow for the columns does it scroll sideways (the script below adds .scroll-x) */
    .ffc-fit {{ max-width: 100%; min-width: 0; }}   /* a wide table never makes the page wider than the window */
    .ffc-fit.scroll-x {{ overflow-x: auto; scrollbar-width: thin; scrollbar-color: #8B8C8E transparent; }}
  </style>
  <script>
    // The navbar's height, for the table headers that stick under it (FFC's base.html does the same)
    (function () {{
      function setNavH() {{
        var n = document.querySelector('.ffc-nav');
        if (n) document.documentElement.style.setProperty('--nav-h', n.offsetHeight + 'px');
      }}
      document.addEventListener('DOMContentLoaded', setNavH);
      window.addEventListener('load', setNavH);
      window.addEventListener('resize', setNavH);
      if (document.fonts) document.fonts.ready.then(setNavH);
    }})();
    // Sideways scroll for a table only while it is wider than its wrapper (tables are filled in by script,
    // so each one is watched for size changes)
    // (a page that builds its table later is picked up too: any new .ffc-fit is watched when it appears)
    document.addEventListener('DOMContentLoaded', function () {{
      function fit(wrap) {{
        var t = wrap.querySelector('table');
        var need = !!t && t.scrollWidth > wrap.clientWidth + 1;
        // only when it changes: rewriting the class on every redraw is what made a page flicker
        if (wrap.classList.contains('scroll-x') !== need) wrap.classList.toggle('scroll-x', need);
      }}
      var watch = window.ResizeObserver ? new ResizeObserver(function (entries) {{
        entries.forEach(function (e) {{ var w = e.target.closest('.ffc-fit'); if (w) fit(w); }});
      }}) : null;
      function scan() {{
        document.querySelectorAll('.ffc-fit').forEach(function (wrap) {{
          var t = wrap.querySelector('table');
          if (wrap._ffcTable !== t) {{
            wrap._ffcTable = t;
            if (watch) {{ watch.observe(wrap); if (t) watch.observe(t); }}
          }}
          fit(wrap);   // rows filled in or replaced can change the table's width without resizing its box
        }});
      }}
      var queued = false;
      function later() {{   // once, shortly after a burst of changes, however many rows a page writes at once
        if (queued) return;
        queued = true;
        setTimeout(function () {{ queued = false; scan(); }}, 30);
      }}
      scan();
      new MutationObserver(later).observe(document.body, {{ childList: true, subtree: true }});
    }});
  </script>
"""

# FFC's notifications (ffc/templates/base.html + ffc/static/css/app.css: Ant Design's notification look), the
# same on every portal page: a stack at the top right, a white card per message with a coloured icon, a title
# and a description, a close button, closing by itself (success / info 4.5 s, warning / error 8 s, paused
# while the pointer is on it). Pages call notify(type, title, description); type is success, info, warning
# or error ("critical" and "danger" count as error). Icons are Font Awesome here (FFC uses Bootstrap Icons).
THEME_HEAD += r"""  <style>
    .ant-notify-stack { position: fixed; top: 24px; right: 24px; z-index: 1080; width: 384px; max-width: calc(100vw - 32px);
      display: flex; flex-direction: column; gap: 16px; pointer-events: none; }
    .ant-notify { position: relative; display: flex; gap: 12px; padding: 20px 24px; background: #fff; border-radius: 8px;
      box-shadow: 0 6px 16px 0 rgba(0,0,0,.08), 0 3px 6px -4px rgba(0,0,0,.12), 0 9px 28px 8px rgba(0,0,0,.05);
      font-family: -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; color: rgba(0,0,0,.88);
      pointer-events: auto; overflow: hidden; transform-origin: top right;
      animation: ant-notify-in .24s cubic-bezier(.08,.82,.17,1) both; }
    .ant-notify.leaving { animation: ant-notify-out .2s cubic-bezier(.78,.14,.15,.86) both; }
    @keyframes ant-notify-in { from { opacity: 0; transform: translateX(64px); } to { opacity: 1; transform: none; } }
    @keyframes ant-notify-out { from { opacity: 1; max-height: 240px; } to { opacity: 0; max-height: 0; padding-top: 0; padding-bottom: 0; margin-bottom: -16px; } }
    .ant-notify-icon { flex: 0 0 auto; font-size: 24px; line-height: 1; margin-top: 1px; }
    .ant-notify.success .ant-notify-icon { color: #52c41a; }
    .ant-notify.info .ant-notify-icon { color: #1677ff; }
    .ant-notify.warning .ant-notify-icon { color: #faad14; }
    .ant-notify.error .ant-notify-icon { color: #ff4d4f; }
    .ant-notify-body { flex: 1 1 auto; min-width: 0; padding-right: 20px; }
    .ant-notify-title { font-size: 16px; line-height: 24px; font-weight: 600; margin-bottom: 8px; overflow-wrap: anywhere; }
    .ant-notify-desc { font-size: 14px; line-height: 22px; color: rgba(0,0,0,.88); overflow-wrap: anywhere; }
    .ant-notify-desc:empty { display: none; }
    .ant-notify-title:has(+ .ant-notify-desc:empty) { margin-bottom: 0; }
    .ant-notify-close { position: absolute; top: 18px; right: 18px; width: 22px; height: 22px; display: grid; place-items: center;
      border: 0; border-radius: 4px; background: transparent; color: rgba(0,0,0,.45); font-size: 14px; cursor: pointer;
      transition: background-color .2s, color .2s; }
    .ant-notify-close:hover { background: rgba(0,0,0,.06); color: rgba(0,0,0,.88); }
    .ant-notify-close:focus-visible { outline: 2px solid #91caff; outline-offset: 1px; }
    @media (prefers-reduced-motion: reduce) { .ant-notify, .ant-notify.leaving { animation-duration: .01s; } }
  </style>
  <script>
    (function () {
      var KIND = { success: "success", danger: "error", error: "error", critical: "error", warning: "warning", info: "info" };
      var TITLE = { success: "Success", error: "Error", warning: "Warning", info: "Info" };
      var ICON = { success: "fa-circle-check", error: "fa-circle-xmark", warning: "fa-circle-exclamation", info: "fa-circle-info" };
      var STAY_MS = { success: 4500, info: 4500, warning: 8000, error: 8000 };
      // "Report ready: 5 violations" -> title "Report ready", the rest below it (when no description is given)
      function split(text, kind) {
        var i = text.indexOf(": ");
        if (i > 0 && i <= 48 && text.slice(0, i).indexOf(".") < 0) return [text.slice(0, i), text.slice(i + 2)];
        return [TITLE[kind], text];
      }
      function stack() {
        var s = document.getElementById("notifyStack");
        if (!s) {
          s = document.createElement("div");
          s.className = "ant-notify-stack"; s.id = "notifyStack"; s.setAttribute("aria-live", "polite");
          document.body.appendChild(s);
        }
        return s;
      }
      window.notify = function (type, message, description) {
        var kind = KIND[type] || "info";
        var parts = description === undefined || description === null ? split(String(message), kind)
                                                                     : [String(message), String(description)];
        var el = document.createElement("div");
        el.className = "ant-notify " + kind;
        el.setAttribute("role", kind === "error" ? "alert" : "status");
        el.innerHTML = '<i class="fa-solid ant-notify-icon"></i><div class="ant-notify-body"><div class="ant-notify-title"></div>' +
                       '<div class="ant-notify-desc"></div></div><button type="button" class="ant-notify-close" aria-label="Close">' +
                       '<i class="fa-solid fa-xmark"></i></button>';
        el.querySelector(".ant-notify-icon").classList.add(ICON[kind]);
        el.querySelector(".ant-notify-title").textContent = parts[0];
        el.querySelector(".ant-notify-desc").textContent = parts[1] || "";
        var timer, closed = false;
        function close() {
          if (closed) return; closed = true; clearTimeout(timer);
          el.classList.add("leaving");
          setTimeout(function () { el.remove(); }, 200);
        }
        function start() { timer = setTimeout(close, STAY_MS[kind]); }
        el.querySelector(".ant-notify-close").addEventListener("click", close);
        el.addEventListener("mouseenter", function () { clearTimeout(timer); });
        el.addEventListener("mouseleave", start);
        stack().appendChild(el);
        start();
        return close;
      };
    })();
  </script>
"""

# The side menu of the Wialon portal pages (violations, dashboard), in place of the top navbar since
# 2026-12-03: the brand, the pages, the page's own controls, and Sign out at the bottom. The round button on
# its edge folds it to a rail of icons: the width eases and the words fade and slide away together, so
# nothing jumps. The choice is kept in the browser (localStorage "side-collapsed"); a narrow window starts
# folded. Glassy: a deep translucent gradient with two soft glows behind frosted items.
SIDE_CSS = r"""  <style>
    .side-shell { display: flex; align-items: stretch; min-height: 100vh; min-height: 100dvh; }
    .side-shell > .app-body { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; }
    .side-shell > .app-body > main { flex: 1 1 auto; }
    .side-wrap { position: sticky; top: 0; align-self: flex-start; height: 100vh; height: 100dvh; flex: none; z-index: 40; }
    .side {
      --ease: cubic-bezier(0.22, 1, 0.36, 1); --dur: 0.42s;
      position: relative; height: 100%; width: 15.5rem; box-sizing: border-box; display: flex; flex-direction: column;
      padding: 1rem 0.7rem 0.9rem; color: #FFFFFF; overflow-x: hidden; overflow-y: auto; scrollbar-width: none;
      background:
        radial-gradient(120% 45% at 0% 0%, color-mix(in srgb, var(--brand) 38%, transparent) 0%, transparent 60%),
        radial-gradient(90% 40% at 100% 100%, color-mix(in srgb, var(--brand) 22%, transparent) 0%, transparent 65%),
        linear-gradient(165deg, color-mix(in srgb, var(--slate) 82%, #FFFFFF) 0%, var(--slate) 42%, var(--slate-deep) 100%);
      box-shadow: inset -1px 0 0 rgba(255, 255, 255, 0.10), 6px 0 28px rgba(var(--shadow-rgb), 0.18);
      transition: width var(--dur) var(--ease), padding var(--dur) var(--ease); }
    .side::-webkit-scrollbar { display: none; }
    /* a sheet of frosted light across the top, like the edge of a glass pane */
    .side::before { content: ''; position: absolute; inset: 0 0 auto 0; height: 9rem; pointer-events: none;
      background: linear-gradient(180deg, rgba(255, 255, 255, 0.10), rgba(255, 255, 255, 0)); }
    .side-top { position: relative; display: flex; align-items: center; min-height: 3.6rem;
      padding: 0.15rem 0.25rem 0.9rem; margin-bottom: 0.35rem; border-bottom: 1px solid rgba(255, 255, 255, 0.12);
      transition: padding var(--dur) var(--ease); }
    .side-top .ffc-brand, .side-top .ul-brand { margin: 0; min-width: 0; }
    .side-top .ffc-brand-text { white-space: normal; font-size: 15px; line-height: 1.25; }

    /* the fold button: a glass circle floating on the menu's edge */
    .side-toggle { position: absolute; top: 1.55rem; right: -0.95rem; z-index: 2; width: 1.9rem; height: 1.9rem;
      border-radius: 999px; cursor: pointer; display: grid; place-items: center; font-size: 12px;
      color: var(--slate); background: rgba(255, 255, 255, 0.86); border: 1px solid rgba(255, 255, 255, 0.9);
      -webkit-backdrop-filter: blur(10px); backdrop-filter: blur(10px);
      box-shadow: 0 4px 14px rgba(var(--shadow-rgb), 0.28), inset 0 1px 0 #FFFFFF;
      transition: transform 0.2s ease, box-shadow 0.2s ease, background-color 0.2s ease; }
    .side-toggle:hover { transform: scale(1.08); background: #FFFFFF; box-shadow: 0 6px 18px rgba(var(--shadow-rgb), 0.34); }
    .side-toggle i { transition: transform var(--dur, 0.42s) cubic-bezier(0.22, 1, 0.36, 1); }
    .side.collapsed + .side-toggle i { transform: rotate(180deg); }

    .side-label { padding: 0.95rem 0.75rem 0.4rem; max-height: 2.6rem; overflow: hidden; box-sizing: border-box;
      font-size: 10.5px; font-weight: 700; letter-spacing: 0.1em; text-transform: uppercase; color: rgba(255, 255, 255, 0.45);
      white-space: nowrap; transition: opacity 0.25s ease, max-height var(--dur) var(--ease), padding var(--dur) var(--ease); }

    /* items: frosted on hover, a glass pill when active; the icon stays put and the word slides beside it */
    .side .ffc-link, .side .ffc-btn { width: 100%; box-sizing: border-box; justify-content: flex-start; gap: 0;
      margin: 0.1rem 0; position: relative; overflow: hidden; white-space: nowrap;
      transition: background-color 0.2s ease, color 0.2s ease, box-shadow 0.2s ease, transform 0.2s ease,
                  padding var(--dur) var(--ease); }
    .side .ffc-link { padding: 0.62rem 0.8rem; border-radius: 0.8rem; color: rgba(255, 255, 255, 0.74); }
    .side .ffc-link:hover { background: rgba(255, 255, 255, 0.09); color: #FFFFFF; transform: translateX(2px);
      box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.08); }
    .side .ffc-link.active { color: #FFFFFF; transform: none;
      background: linear-gradient(135deg, rgba(255, 255, 255, 0.22), rgba(255, 255, 255, 0.08));
      box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.30), 0 6px 18px rgba(0, 0, 0, 0.18);
      -webkit-backdrop-filter: blur(8px); backdrop-filter: blur(8px); }
    .side .ffc-link.active::before { content: ''; position: absolute; left: 0; top: 22%; bottom: 22%; width: 3px;
      border-radius: 0 3px 3px 0; background: var(--brand); box-shadow: 0 0 10px var(--brand); }
    .side .ffc-link i, .side .ffc-btn i { width: 1.1rem; text-align: center; flex: none; }
    .side .ffc-btn { padding: 0.65rem 0.85rem; margin-top: 0.35rem; border-radius: 0.8rem; }
    .side .ffc-btn:not(.dark) { box-shadow: 0 8px 20px rgba(0, 0, 0, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.5); }
    .side .ffc-btn.dark { background: rgba(255, 255, 255, 0.08); color: #FFFFFF;
      box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.18); -webkit-backdrop-filter: blur(8px); backdrop-filter: blur(8px); }
    .side .ffc-btn.dark:hover { background: rgba(255, 255, 255, 0.16); }
    .side-text { display: inline-block; overflow: hidden; text-overflow: clip; white-space: nowrap; vertical-align: middle;
      margin-left: 0.7rem; max-width: 11rem; opacity: 1; transform: none;
      transition: opacity 0.22s ease 0.12s, max-width var(--dur) var(--ease), margin var(--dur) var(--ease), transform var(--dur) var(--ease); }

    .side .presets { display: grid !important; grid-template-columns: repeat(4, minmax(0, 1fr)); width: 100%; box-sizing: border-box;
      max-height: 3rem; overflow: hidden; background: rgba(255, 255, 255, 0.08) !important; border: 1px solid rgba(255, 255, 255, 0.12) !important;
      border-radius: 0.8rem !important; transition: opacity 0.25s ease, max-height var(--dur) var(--ease), padding var(--dur) var(--ease); }
    .side .presets button { padding-left: 0; padding-right: 0; border-radius: 0.6rem; }
    .side .side-range { margin-top: 0.45rem; transition: margin var(--dur) var(--ease); }
    .side .side-range .drp-trigger { width: 100%; justify-content: flex-start; gap: 0; border-radius: 0.8rem;
      background: rgba(255, 255, 255, 0.08); border-color: rgba(255, 255, 255, 0.12);
      transition: padding var(--dur) var(--ease), background-color 0.2s ease; }
    .side .side-range .drp-trigger:hover { background: rgba(255, 255, 255, 0.15); }
    .side .drp-trigger-text { display: inline-block; margin-left: 0.55rem; max-width: 10rem; opacity: 1;
      transition: opacity 0.22s ease 0.12s, max-width var(--dur) var(--ease), margin var(--dur) var(--ease); }
    .side-foot { margin-top: auto; padding-top: 0.75rem; border-top: 1px solid rgba(255, 255, 255, 0.12); }

    /* folded: the same items, narrowed; words fade out first, then the width follows */
    .side.collapsed { width: 4.6rem; padding-left: 0.55rem; padding-right: 0.55rem; }
    .side.collapsed .side-text, .side.collapsed .drp-trigger-text { opacity: 0; max-width: 0; margin-left: 0;
      transform: translateX(-0.4rem); transition-delay: 0s; }
    .side.collapsed .side-label { opacity: 0; max-height: 0.7rem; padding-top: 0.35rem; padding-bottom: 0; }
    .side.collapsed .ffc-link, .side.collapsed .ffc-btn { padding-left: 1.2rem; padding-right: 0; }
    .side.collapsed .ffc-link:hover { transform: none; }
    .side.collapsed .presets { opacity: 0; max-height: 0; padding: 0 !important; border-width: 0 !important; }
    .side.collapsed .side-range { margin-top: 0; }
    .side.collapsed .side-range .drp-trigger { padding-left: 1.2rem; padding-right: 0; }
    .side.collapsed .drp-trigger-badge { display: none !important; }
    .side.collapsed #review-pending-badge { position: absolute; top: 0.2rem; right: 0.2rem; }
    .side.collapsed .side-top { padding-left: 0.6rem; padding-right: 0; }
    .side .ffc-brand-text { transition: opacity 0.22s ease 0.12s; }
    .side.collapsed .ffc-brand-text { opacity: 0; transition-delay: 0s; }
    @media (prefers-reduced-motion: reduce) { .side, .side * { transition-duration: 0.01s !important; transition-delay: 0s !important; } }
  </style>
  <script>
    window.toggleSide = function () {
      var side = document.getElementById('side');
      var folded = side.classList.toggle('collapsed');
      try { localStorage.setItem('side-collapsed', folded ? '1' : '0'); } catch (e) {}
      // charts and tables refit the width they gained or lost, while it eases and once it has settled
      var t0 = performance.now();
      (function tick(now) {
        window.dispatchEvent(new Event('resize'));
        if (now - t0 < 460) requestAnimationFrame(tick);
      })(t0);
    };
  </script>
"""
THEME_HEAD += SIDE_CSS


def side_menu(brand_html, body_html, foot_html):
    """The side menu: the brand on top, the page's sections, and foot_html (Sign out) at the bottom, with the
    fold button on its edge. Folded at once when the browser remembers it so, or the window is narrow, so it
    never jumps (and without the animation on first paint)."""
    return ('<div class="side-wrap"><aside id="side" class="side">'
            f'<div class="side-top">{brand_html}</div>'
            f'{body_html}<div class="side-foot">{foot_html}</div></aside>'
            '<button type="button" class="side-toggle" onclick="toggleSide()" title="Fold or unfold the menu">'
            '<i class="fa-solid fa-chevron-left"></i></button></div>'
            "<script>(function () { var s = document.getElementById('side'), f = null;"
            " try { f = localStorage.getItem('side-collapsed'); } catch (e) {}"
            " if (f === '1' || (f === null && window.innerWidth < 1100)) {"
            " s.style.transition = 'none'; s.classList.add('collapsed');"
            " requestAnimationFrame(function () { requestAnimationFrame(function () { s.style.transition = ''; }); }); } })();</script>")


# The side menu as AGTL's (agtl/templates/base.html): a rail of icons that opens while the pointer is on
# it, with this menu's own colours and hovers. It is part of the page, not laid over it: opening it widens
# the rail and the page beside it shrinks to make room. Every icon stays exactly where it is while the
# words fade in after the width has started to grow. Placed right after side_menu(); it drops the fold
# button and any remembered fold.
SIDE_RAIL = (r"""<style>
    /* open: the pointer is on it, or its date picker is open (the calendar pops up outside the menu) */
    .side-wrap { width: 4.6rem; transition: width 0.3s ease; }
    OPEN { width: max(15.5rem, 236px); }
    .side-wrap .side { position: relative; height: 100%; width: 100%;
      padding: 1rem 0.55rem 0.9rem; transition: none; }
    .side-wrap .side-toggle { display: none; }
    .side-wrap .side-top { padding: 0.15rem 0 0.9rem 0.6rem; transition: none; }
    .side-wrap .side-top .ffc-brand-text { white-space: nowrap; font-size: 14px;
      opacity: 0; transform: translateX(-6px); transition: opacity 120ms ease, transform 120ms ease; }
    OPEN .side-top .ffc-brand-text { opacity: 1; transform: none;
      transition: opacity 220ms ease 120ms, transform 220ms ease 120ms; }
    /* Unilever's brand: the U mark on the closed rail, the wordmark and Powered by once open */
    CLOSED .ul-brand .ul-logo, CLOSED .ul-brand .ul-name { opacity: 0; transition-delay: 0s; }
    CLOSED .ul-brand .ul-mark { opacity: 1; transform: translateY(-50%) scale(1); transition-delay: 0.12s; }
    .side-wrap .side-label { max-height: 0.7rem; padding: 0.35rem 0.75rem 0; opacity: 0; transform: translateX(-6px);
      transition: max-height 150ms ease, padding 150ms ease, opacity 100ms ease, transform 100ms ease; }
    OPEN .side-label { max-height: 2.6rem; padding: 0.95rem 0.75rem 0.4rem; opacity: 1; transform: none;
      transition: max-height 200ms ease 80ms, padding 200ms ease 80ms, opacity 200ms ease 130ms, transform 200ms ease 130ms; }
    /* the icon keeps one place, open or closed */
    .side-wrap .side .ffc-link, .side-wrap .side .ffc-btn, .side-wrap .side-range .drp-trigger {
      padding-left: 1.2rem; padding-right: 0.8rem;
      transition: background-color 0.2s ease, color 0.2s ease, box-shadow 0.2s ease, transform 0.2s ease; }
    .side-wrap .side .side-text, .side-wrap .drp-trigger-text { opacity: 0; transform: translateX(-6px);
      transition: opacity 100ms ease, transform 100ms ease; }
    OPEN .side .side-text, OPEN .drp-trigger-text { opacity: 1; transform: none;
      transition: opacity 220ms ease 150ms, transform 220ms ease 150ms; }
    /* the period presets (Unilever's dashboard) need the full width: shown only while open */
    .side-wrap .presets { opacity: 0; max-height: 0; padding: 0 !important; border-width: 0 !important;
      transition: opacity 100ms ease, max-height 150ms ease; }
    OPEN .presets { opacity: 1; max-height: 3rem; padding: 0.125rem !important; border-width: 1px !important;
      transition: opacity 200ms ease 130ms, max-height 200ms ease 80ms; }
    CLOSED .drp-trigger-badge { display: none !important; }
    /* the Review count: a corner badge on the icon while closed, beside the word when open */
    .side-wrap:not(:hover) #review-pending-badge { position: absolute; top: 0.2rem; right: 0.2rem; }
    @media (prefers-reduced-motion: reduce) { .side-wrap, .side-wrap .side, .side-wrap .side * { transition: none !important; } }
  </style>
  <script>document.getElementById('side').classList.remove('collapsed');</script>
""").replace("CLOSED", ".side-wrap:not(:hover):not(:has(.drp-trigger.open))").replace("OPEN", ".side-wrap:is(:hover, :has(.drp-trigger.open))")


# FFC's navbar brand: the TPL logo and "TPL Trakker | name", as on FFC's own pages
def nav_brand(name, logo=None):
    """The navbar brand: TPL Trakker | <client>. With logo, the client is shown as its logo image."""
    client = (f'<img class="ffc-brand-client" src="{logo}" alt="{name}">' if logo else name)
    return ('<a class="ffc-brand" href="/"><img src="/static/img/tpl-logo.svg" alt="TPL Trakker">'
            f'<span class="ffc-brand-text">TPL Trakker <span class="sep">|</span> {client}</span></a>')


def _rules(css, *prefixes):
    """The flat rules of css whose selector starts with one of prefixes (no nesting: the nav item rules)."""
    return "".join(f"    {sel.strip()} {{{body}}}\n" for sel, body in _re.findall(r"([^{}]+)\{([^{}]*)\}", css)
                   if sel.strip().startswith(prefixes))


def rail_kit():
    """The styles of the portal's side menu for a page that does not load THEME_HEAD (FFC, the TCS trip
    report): the fonts, colours and item styles it needs, scoped to the menu, and SIDE_CSS. Then
    side_menu(...) + SIDE_RAIL in the <body>, anywhere: the rail is fixed on the left and the body's left
    padding follows its width, so the page shrinks while it is open exactly as beside the sticky rail."""
    base = _rules(THEME_HEAD.split(SIDE_CSS)[0], ".ffc-brand", ".ffc-link", ".ffc-btn")
    return ('<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">\n'
            "  <style>\n"
            '    @font-face { font-family: "Josefin Sans"; font-style: normal; font-weight: 100 700; font-display: swap; src: url(/static/fonts/josefin-sans-latin.woff2) format("woff2"); }\n'
            '    @font-face { font-family: "Gudea"; font-style: normal; font-weight: 400; font-display: swap; src: url(/static/fonts/gudea-400-latin.woff2) format("woff2"); }\n'
            '    @font-face { font-family: "Gudea"; font-style: normal; font-weight: 700; font-display: swap; src: url(/static/fonts/gudea-700-latin.woff2) format("woff2"); }\n'
            "    .side-wrap { --brand: %s; --brand-deep: %s; --brand-rgb: 200, 16, 46; --slate: %s; --slate-deep: %s;\n"
            "      --slate-hi: #2C2C2A; --slate-hi2: #3D3D3A; --shadow-rgb: 26, 26, 25;\n"
            "      font-family: 'Gudea', system-ui, 'Segoe UI', sans-serif; font-size: 15px; line-height: 1.5; }\n"
            "    .side-wrap *, .side-wrap *::before, .side-wrap *::after { box-sizing: border-box; }\n"
            "    .side-wrap a { text-decoration: none; }\n"
            % (TOKENS["brand"], TOKENS["brand-deep"], TOKENS["slate"], TOKENS["slate-deep"])
            + base.replace("    .ffc-", "    .side-wrap .ffc-") + "  </style>\n" + SIDE_CSS + """  <style>
    .side-wrap { position: fixed; left: 0; top: 0; bottom: 0; height: 100vh; height: 100dvh; z-index: 1035; }
    body { padding-left: 4.6rem; transition: padding-left 0.3s ease; }
    body:has(.side-wrap:is(:hover, :has(.drp-trigger.open))) { padding-left: max(15.5rem, 236px); }
    @media print { .side-wrap { display: none; } body { padding-left: 0; } }
    @media (prefers-reduced-motion: reduce) { body { transition: none; } }
  </style>
""")


# ---------------------------------------------------------------------------------------------- clients
# A page can carry parts for one client only. The Unilever pages (app.PORTAL_HTML, dashboard_page) are
# also served to SOS, so their Unilever look sits in client blocks, and app.tenant_page keeps the part for
# the tenant it serves:
#     <!--client:unilever--> Unilever only <!--client:other--> everyone else <!--client:end-->
import re as _re

_CLIENT_BLOCK = _re.compile(r"<!--client:unilever-->(.*?)<!--client:other-->(.*?)<!--client:end-->", _re.S)


def client_block(unilever, other=""):
    return f"<!--client:unilever-->{unilever}<!--client:other-->{other}<!--client:end-->"


def for_client(html, unilever):
    """html with each client block reduced to the Unilever part or the other part."""
    return _CLIENT_BLOCK.sub(lambda m: m.group(1 if unilever else 2), html)


# Unilever's palette, from unilever.pk (2026-12-03): Night 133062 for the header, Sky 0066CC and Sky dark
# 004D99 for actions, Earth F6F7F0 and Pebble DEDED7 for surfaces, Stone 4D4B46 for text, Water 23E7FF as
# the bright accent. Data hues (danger, warn, ok, ...) stay as they are: they say what a number means.
UNILEVER_TOKENS = dict(TOKENS, **{
    "card": "#FFFFFF", "hover": "#F9FAF5", "page": "#F6F7F0", "rail": "#ECEDE6", "head": "#DEDED7",
    "edge": "#E2E3DB", "edge2": "#BDBDB4",
    "ink": "#14213D", "ink2": "#4D4B46", "ink3": "#86847D",
    "ice": "#F6F7F0",
    "brand": "#0066CC", "brand-deep": "#004D99", "brand-soft": "#E3F0FD",
    "accent": "#004D99", "accent-deep": "#133062", "accent-soft": "#EEF5FD",
    "slate": "#133062", "slate-deep": "#0C2147", "slate-soft": "#E7EBF2",
    "info": "#2B59A8", "info-deep": "#1D3F7A", "info-soft": "#E4ECF8",
})

UNILEVER_SKIN = f"""  <script>
    // Unilever's palette for the utility classes (theme.UNILEVER_TOKENS)
    tailwind.config.theme.extend.colors = {_json(_nest(UNILEVER_TOKENS))};
  </script>
  <style>
    :root {{
{_css_vars(UNILEVER_TOKENS)}
      --brand-rgb: 0, 102, 204;
      --shadow-rgb: 19, 48, 98;
      --slate-hi: rgba(255, 255, 255, 0.10);
      --slate-hi2: rgba(255, 255, 255, 0.18);
      --row-sel-hover: #D3E7FC;
      --thead: linear-gradient(180deg, #1D4282 0%, #173A74 50%, #133062 100%);
      --ul-water: #23E7FF;
      --ul-font: 'Century Gothic', CenturyGothic, 'Josefin Sans', system-ui, 'Segoe UI', sans-serif;
    }}
    body {{
      background:
        radial-gradient(ellipse 70% 55% at 85% -10%, rgba(0, 102, 204, 0.07), transparent 70%),
        radial-gradient(ellipse 50% 40% at 0% 0%, rgba(35, 231, 255, 0.05), transparent 70%),
        linear-gradient(180deg, #FBFBF7 0%, var(--page) 40%, #F1F2EA 100%);
      background-attachment: fixed;
    }}
    h1, h2, h3, h4, h5, h6, .ffc-link, .ffc-btn, .ffc-table thead th {{ font-family: var(--ul-font); }}
    h1, h2, h3 {{ letter-spacing: -0.01em; }}

    /* the header: Unilever's night blue, a thin sky-to-water line under it */
    .ffc-nav {{ background: var(--slate); border-bottom: 0; box-shadow: 0 2px 0 0 transparent, 0 6px 20px rgba(19, 48, 98, 0.18); }}
    .ffc-nav::after {{ content: ''; position: absolute; left: 0; right: 0; bottom: 0; height: 3px;
      background: linear-gradient(90deg, #0066CC 0%, #47A3FF 55%, var(--ul-water) 100%); }}
    .ffc-nav-inner {{ padding-top: 0.55rem; padding-bottom: 0.7rem; }}
    .ffc-link {{ color: rgba(255, 255, 255, 0.72); border-radius: 999px; }}
    .ffc-link:hover {{ background: rgba(255, 255, 255, 0.10); color: #FFFFFF; }}
    .ffc-link.active {{ color: var(--slate); background: #FFFFFF; box-shadow: none; font-weight: 700; }}
    .ffc-link.active i {{ color: var(--brand); }}
    /* Unilever's buttons: white pills with sky-dark text on the night header */
    .ffc-btn {{ border-radius: 999px; padding: 0.45rem 1rem; background: #FFFFFF; color: var(--brand-deep); }}
    .ffc-btn:hover {{ background: #E3F0FD; color: var(--slate); box-shadow: 0 4px 14px rgba(0, 0, 0, 0.25); }}
    .ffc-btn.dark {{ background: rgba(255, 255, 255, 0.10); color: #FFFFFF; box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.22); }}
    .ffc-btn.dark:hover {{ background: rgba(255, 255, 255, 0.18); color: #FFFFFF; }}
    .ffc-btn #review-pending-badge {{ background: var(--brand); color: #FFFFFF; }}
    .ffc-nav .presets {{ background: rgba(255, 255, 255, 0.10); border-radius: 999px; }}
    .ffc-nav .presets button {{ border-radius: 999px; }}

    /* the brand: Unilever's logo, then the portal's name and who runs it */
    .ul-brand {{ display: flex; align-items: center; gap: 0.85rem; margin-right: 1.25rem; padding: 0.15rem 0;
      color: #FFFFFF; text-decoration: none; }}
    .ul-brand .ul-logo {{ height: 34px; width: auto; flex: none; display: block; }}
    .ul-brand .ul-rule {{ width: 1px; align-self: stretch; margin: 0.2rem 0; background: rgba(255, 255, 255, 0.28); }}
    .ul-brand .ul-name {{ display: flex; flex-direction: column; line-height: 1.1; white-space: nowrap; }}
    .ul-brand .ul-name b {{ font-family: var(--ul-font); font-size: 16.5px; font-weight: 700; letter-spacing: 0.01em; }}
    .ul-brand .ul-name small {{ display: inline-flex; align-items: center; gap: 0.3rem;
      font-size: 12px; color: rgba(255, 255, 255, 0.68); letter-spacing: 0.02em; }}
    .ul-brand .ul-name small img {{ height: 12px; width: 12px; }}
    .ul-brand .ul-name small strong {{ color: #FFFFFF; font-weight: 700; }}

    /* the side menu in Unilever's colours: the sky glow, a water-blue line down its edge, the brand stacked;
       the logo and the U cross-fade when it folds */
    .side {{ background:
        radial-gradient(120% 45% at 0% 0%, rgba(0, 102, 204, 0.55) 0%, transparent 60%),
        radial-gradient(90% 40% at 100% 100%, rgba(35, 231, 255, 0.16) 0%, transparent 65%),
        linear-gradient(165deg, #1D4282 0%, #133062 45%, #0C2147 100%); }}
    .side::after {{ content: ''; position: absolute; top: 0; right: 0; bottom: 0; width: 2px; pointer-events: none;
      background: linear-gradient(180deg, rgba(71, 163, 255, 0.9) 0%, rgba(35, 231, 255, 0.7) 60%, rgba(35, 231, 255, 0.15) 100%); }}
    .side .ffc-link.active::before {{ background: var(--ul-water); box-shadow: 0 0 12px var(--ul-water); }}
    .side .ffc-link.active, .side .ffc-link.active i {{ color: #FFFFFF; }}
    .side .ffc-btn:not(.dark) {{ background: linear-gradient(180deg, #FFFFFF, #E9F3FE); color: var(--brand-deep); }}
    .side .presets button.on {{ background: linear-gradient(180deg, #1A7FE6, #0066CC); border-color: rgba(255, 255, 255, 0.25);
      box-shadow: 0 4px 12px rgba(0, 102, 204, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.3); }}
    .side-toggle {{ color: var(--brand-deep); }}
    .side .ul-brand {{ position: relative; flex-direction: column; align-items: flex-start; gap: 0.45rem; }}
    .side .ul-brand .ul-rule {{ display: none; }}
    .side .ul-brand .ul-logo, .side .ul-brand .ul-name {{ height: auto; max-height: 2rem; opacity: 1;
      transition: opacity 0.22s ease 0.12s, max-height var(--dur) var(--ease); }}
    .side .ul-brand .ul-logo {{ max-height: 30px; height: 30px; }}
    .ul-brand .ul-mark {{ display: none; }}
    .side .ul-brand .ul-mark {{ display: block; position: absolute; left: 0; top: 50%; height: 34px; width: auto;
      opacity: 0; transform: translateY(-50%) scale(0.7); transition: opacity 0.25s ease, transform var(--dur) var(--ease); }}
    .side.collapsed .ul-brand .ul-logo, .side.collapsed .ul-brand .ul-name {{ opacity: 0; transition-delay: 0s; }}
    .side.collapsed .ul-brand .ul-mark {{ opacity: 1; transform: translateY(-50%) scale(1); transition-delay: 0.12s; }}

    /* glass on the page: the table card, the type chips and the filter row */
    .ffc-card {{ background: rgba(255, 255, 255, 0.78); -webkit-backdrop-filter: blur(14px) saturate(140%);
      backdrop-filter: blur(14px) saturate(140%); border: 1px solid rgba(255, 255, 255, 0.85); }}
    #type-cards > * {{ background-color: rgba(255, 255, 255, 0.72); -webkit-backdrop-filter: blur(10px); backdrop-filter: blur(10px);
      border-color: rgba(19, 48, 98, 0.10); box-shadow: 0 2px 10px rgba(19, 48, 98, 0.06), inset 0 1px 0 #FFFFFF;
      transition: transform 0.15s ease, box-shadow 0.15s ease; }}
    #type-cards > *:hover {{ transform: translateY(-1px); box-shadow: 0 6px 16px rgba(19, 48, 98, 0.12), inset 0 1px 0 #FFFFFF; }}
    /* the solid KPI tiles keep their colours, with a glossy sheen across the top */
    .kpi.surface, .kpi-strip > div {{ position: relative; overflow: hidden; }}
    .kpi.surface::after, .kpi-strip > div::after {{ content: ''; position: absolute; inset: 0 0 45% 0; pointer-events: none;
      background: linear-gradient(180deg, rgba(255, 255, 255, 0.16), rgba(255, 255, 255, 0)); }}

    /* cards: softer and rounder, with a navy-tinted shadow */
    .ffc-card {{ border-radius: 18px; box-shadow: 0 1px 2px rgba(19, 48, 98, 0.06), 0 10px 30px rgba(19, 48, 98, 0.08); }}
    .ffc-card:hover {{ box-shadow: 0 1px 2px rgba(19, 48, 98, 0.06), 0 14px 38px rgba(19, 48, 98, 0.12); }}
    .ffc-table thead th {{ box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.10), inset 0 -2px 0 var(--ul-water); }}
    .ffc-table :where(tbody > tr:nth-of-type(even)) > td {{ background: #F9FAF6; }}


    /* the footer: who the portal is for, and who runs it */
    .ul-foot {{ display: flex; align-items: center; justify-content: space-between; gap: 0.5rem 1.5rem; flex-wrap: wrap;
      width: 100%; max-width: 120rem; margin: 0 auto; box-sizing: border-box; padding: 0.6rem 1.75rem 0.9rem;
      font-size: 12.5px; color: var(--ink3); }}
    .ul-foot .ul-foot-mark {{ display: inline-flex; align-items: center; gap: 0.5rem; }}
    .ul-foot .ul-foot-mark img {{ height: 18px; width: auto; }}
    .ul-foot .ul-powered {{ display: inline-flex; align-items: center; gap: 0.4rem; }}
    .ul-foot .ul-powered img {{ height: 14px; width: 14px; }}
    .ul-foot .ul-powered strong {{ color: var(--ink2); }}
  </style>
"""

# The Unilever header brand: the logo where the fleet's name was, and Powered by TPL Trakker beside it
UNILEVER_BRAND = ('<a class="ul-brand" href="/" title="Unilever · Powered by TPL Trakker">'
                  '<img class="ul-logo" src="/static/img/unilever-wordmark-white.png" alt="Unilever" width="156" height="34">'
                  '<img class="ul-mark" src="/static/img/unilever-mark-white.png" alt="Unilever" width="34" height="35">'
                  '<span class="ul-rule"></span>'
                  '<span class="ul-name">'
                  '<small>Powered by <img src="/static/img/tpl-logo.svg" alt=""><strong>TPL Trakker</strong></small></span></a>')

UNILEVER_FOOTER = ('<footer class="ul-foot">'
                   '<span class="ul-foot-mark"><img src="/static/img/unilever-logo-blue.png" alt="Unilever" width="16" height="18">'
                   'Unilever Pakistan</span>'
                   '<span class="ul-powered">Powered by <img src="/static/img/tpl-logo.svg" alt=""><strong>TPL Trakker</strong>'
                   ' · all times PKT (UTC+5)</span></footer>')


def brand(name):
    """The header brand of a Wialon portal page: Unilever's logo on Unilever's page, TPL Trakker's on another
    tenant's (app.tenant_page keeps one; name is the page, as nav_brand takes it)."""
    return client_block(UNILEVER_BRAND, nav_brand(name))


def skin():
    """Unilever's look, for a page's <head>, after THEME_HEAD; nothing for another tenant."""
    return client_block(UNILEVER_SKIN)
