/* AGTL instrument-cluster widgets — pure SVG, theme-aware via CSS variables.
   Each builder returns an SVG string; each updater mutates the DOM in place (no re-render). */
(function (w) {
  const P = (cx, cy, r, deg) => { const a = (deg - 90) * Math.PI / 180; return [cx + r * Math.cos(a), cy + r * Math.sin(a)]; };
  // arc path from angle a1 to a2 (degrees, clockwise, 0 = top)
  function arc(cx, cy, r, a1, a2) { const [x1, y1] = P(cx, cy, r, a1), [x2, y2] = P(cx, cy, r, a2); return `M${x1.toFixed(2)} ${y1.toFixed(2)} A${r} ${r} 0 ${a2 - a1 > 180 ? 1 : 0} 1 ${x2.toFixed(2)} ${y2.toFixed(2)}`; }
  const START = -135, SWEEP = 270;
  const ang = (v, min, max) => START + SWEEP * Math.max(0, Math.min(1, (v - min) / (max - min)));

  /* ---------- round dial: tachometer / speedometer / pressure ---------- */
  // cfg: {min,max,major,minor,label,unit,zones:[[from,to,'warn'|'crit']],scale (label divisor),size}
  w.dialSvg = function (cfg) {
    const cx = 60, cy = 60, R = 50, parts = [];
    parts.push(`<circle class="dial-face" cx="${cx}" cy="${cy}" r="56"/>`);
    parts.push(`<path class="dial-track" d="${arc(cx, cy, R, START, START + SWEEP)}"/>`);
    (cfg.zones || []).forEach(([a, b, cls]) => parts.push(`<path class="dial-zone ${cls}" d="${arc(cx, cy, R, ang(a, cfg.min, cfg.max), ang(b, cfg.min, cfg.max))}"/>`));
    const minor = cfg.minor || cfg.major / 2;
    for (let v = cfg.min; v <= cfg.max + 1e-9; v += minor) {
      const isMajor = Math.abs((v - cfg.min) / cfg.major - Math.round((v - cfg.min) / cfg.major)) < 1e-6;
      const a = ang(v, cfg.min, cfg.max); const [x1, y1] = P(cx, cy, isMajor ? 42 : 45, a), [x2, y2] = P(cx, cy, 49, a);
      parts.push(`<line class="dial-tick ${isMajor ? 'major' : ''}" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/>`);
      if (isMajor) { const [tx, ty] = P(cx, cy, 34, a); const lbl = cfg.scale ? (v / cfg.scale) : v; parts.push(`<text class="dial-num" x="${tx.toFixed(1)}" y="${ty.toFixed(1)}">${Number.isInteger(lbl) ? lbl : lbl.toFixed(1)}</text>`); }
    }
    parts.push(`<text class="dial-label" x="${cx}" y="${cy - 14}">${cfg.label}</text>`);
    if (cfg.sub) parts.push(`<text class="dial-sub" x="${cx}" y="${cy - 5}">${cfg.sub}</text>`);
    parts.push(`<path class="dial-arc" d="${arc(cx, cy, R, START, START + 0.01)}"/>`);
    parts.push(`<g class="needle" transform="rotate(${START} ${cx} ${cy})"><polygon points="${cx},${cy - 48} ${cx - 2.6},${cy} ${cx + 2.6},${cy}"/><polygon class="tail" points="${cx - 2.6},${cy} ${cx + 2.6},${cy} ${cx},${cy + 10}"/></g>`);
    parts.push(`<circle class="hub" cx="${cx}" cy="${cy}" r="5"/><circle class="hub2" cx="${cx}" cy="${cy}" r="2"/>`);
    parts.push(`<rect class="lcd" x="${cx - 20}" y="${cy + 13}" width="40" height="16" rx="4"/><text class="lcd-val" x="${cx}" y="${cy + 25}">—</text>`);
    parts.push(`<text class="dial-unit" x="${cx}" y="${cy + 52}">${cfg.unit}</text>`);
    return `<svg class="dial" viewBox="0 0 120 120">${parts.join('')}</svg>`;
  };
  w.dialSet = function (svg, v, cfg, level, fmtv) {
    const a = v == null ? START : ang(v, cfg.min, cfg.max);
    svg.querySelector('.needle').setAttribute('transform', `rotate(${a.toFixed(2)} 60 60)`);
    svg.querySelector('.dial-arc').setAttribute('d', arc(60, 60, 50, START, Math.max(START + 0.01, a)));
    svg.querySelector('.lcd-val').textContent = v == null ? '—' : fmtv;
    svg.setAttribute('data-level', level || 'ok');
  };

  /* ---------- zone gauge: temperature (White/Green/Red) and fuel (E–F, red reserve) — no numeric scale ---------- */
  const ZS = -60, ZSW = 120;   // 120° sweep
  const zang = f => ZS + ZSW * Math.max(0, Math.min(1, f));
  // cfg: {zones:[[from,to,'white'|'green'|'red'|'amber']], left, right, label, icon, marks:[[pos,label]]}
  w.zoneGaugeSvg = function (cfg) {
    const cx = 60, cy = 70, R = 46, p = [];
    const o1 = P(cx, cy, 56, ZS - 10), o2 = P(cx, cy, 56, ZS + ZSW + 10), i1 = P(cx, cy, 16, ZS + ZSW + 10), i2 = P(cx, cy, 16, ZS - 10);
    p.push(`<path class="dial-face" d="M${o1[0].toFixed(1)} ${o1[1].toFixed(1)} A56 56 0 0 1 ${o2[0].toFixed(1)} ${o2[1].toFixed(1)} L${i1[0].toFixed(1)} ${i1[1].toFixed(1)} A16 16 0 0 0 ${i2[0].toFixed(1)} ${i2[1].toFixed(1)} Z"/>`);
    cfg.zones.forEach(([a, b, cls]) => p.push(`<path class="zone-band ${cls}" d="${arc(cx, cy, R, zang(a), zang(b))}"/>`));
    [0, .25, .5, .75, 1].forEach((f, i) => { const a = zang(f), big = i % 2 === 0; const [x1, y1] = P(cx, cy, big ? 36 : 39, a), [x2, y2] = P(cx, cy, 41, a); p.push(`<line class="dial-tick ${big ? 'major' : ''}" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/>`); });
    (cfg.marks || []).forEach(([f, lbl]) => { const a = zang(f); const [x1, y1] = P(cx, cy, 51, a), [x2, y2] = P(cx, cy, 55, a), [tx, ty] = P(cx, cy, 60, a); p.push(`<line class="zone-mark" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/><text class="zone-mark-t" x="${tx.toFixed(1)}" y="${ty.toFixed(1)}">${lbl}</text>`); });
    const [cxL, cyL] = P(cx, cy, 29, ZS), [cxR, cyR] = P(cx, cy, 29, ZS + ZSW);
    p.push(`<text class="dial-num ch" x="${cxL.toFixed(1)}" y="${cyL.toFixed(1)}">${cfg.left}</text><text class="dial-num ch" x="${cxR.toFixed(1)}" y="${cyR.toFixed(1)}">${cfg.right}</text>`);
    p.push(`<g class="tg-icon" transform="translate(50 36) scale(.6)">${cfg.icon}</g>`);
    p.push(`<g class="needle" transform="rotate(${ZS} ${cx} ${cy})"><polygon points="${cx},${cy - 44} ${cx - 2.4},${cy} ${cx + 2.4},${cy}"/><polygon class="tail" points="${cx - 2.4},${cy} ${cx + 2.4},${cy} ${cx},${cy + 8}"/></g>`);
    p.push(`<circle class="hub" cx="${cx}" cy="${cy}" r="4.5"/><circle class="hub2" cx="${cx}" cy="${cy}" r="1.8"/>`);
    p.push(`<text class="dial-unit" x="${cx}" y="${cy + 22}">${cfg.label}</text>`);
    return `<svg class="dial zgauge" viewBox="0 0 120 100">${p.join('')}</svg>`;
  };
  w.zoneGaugeSet = function (svg, f, level) {
    svg.querySelector('.needle').setAttribute('transform', `rotate(${(f == null ? ZS : zang(f)).toFixed(2)} 60 70)`);
    svg.setAttribute('data-level', level || 'ok');
  };
  w.ICON_TEMP = '<path d="M14 3h4v9.5a5 5 0 11-4 0V3z" fill="none" stroke="currentColor" stroke-width="2.2"/><circle cx="16" cy="18" r="2" fill="currentColor"/><path d="M4 26c3-3 6-3 9 0s6 3 9 0 6-3 9 0" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>';
  w.ICON_FUEL = '<path d="M6 4h12v22H6z M6 12h12 M18 10h3l4 4v9a2 2 0 01-4 0v-6h-3" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linejoin="round"/><path d="M4 26h16" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>';

  /* ---------- hour meter (digital odometer-style) ---------- */
  w.hourMeterSvg = function () {
    return `<svg class="hmeter" viewBox="0 0 120 44"><rect class="hm-body" x="4" y="4" width="112" height="36" rx="5"/><rect class="lcd" x="10" y="9" width="86" height="26" rx="3"/><text class="hm-val" x="92" y="28">00000.0</text><text class="hm-unit" x="108" y="28">h</text></svg>`;
  };
  w.hourMeterSet = function (svg, h) { svg.querySelector('.hm-val').textContent = h == null ? '-----.-' : (Math.floor(h * 10) / 10).toFixed(1).padStart(7, '0'); };

  /* ---------- warning-lamp panel (tell-tales) ---------- */
  const ICONS = {
    oil: '<path d="M6 13h7l2-3h4l3 3h4v2l-3 6H4z" fill="currentColor"/><path d="M21 9c1.5-1 3-1 4 0" stroke="currentColor" stroke-width="1.6" fill="none" stroke-linecap="round"/><circle cx="4" cy="23" r="1.6" fill="currentColor"/><circle cx="27" cy="23" r="1.6" fill="currentColor"/>',
    coolant: '<path d="M16 3c-4 6-8 10-8 15a8 8 0 0016 0c0-5-4-9-8-15z" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linejoin="round"/><path d="M4 28c3-2 6-2 9 0s6 2 9 0 6-2 9 0" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
    battery: '<rect x="3" y="9" width="26" height="15" rx="2" fill="none" stroke="currentColor" stroke-width="2.2"/><rect x="7" y="5" width="5" height="4" fill="currentColor"/><rect x="20" y="5" width="5" height="4" fill="currentColor"/><path d="M8 16.5h6M21 16.5h4M23 14.5v4" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
    engine: '<path d="M7 11h4V8h7v3h3l3 3h4v9h-4l-3 3H11l-4-4H4v-7h3z" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linejoin="round"/>',
  };
  w.lampsSvg = function () {
    const lamp = (k, x, y, lbl) => `<g class="lamp" data-lamp="${k}" transform="translate(${x} ${y})"><circle class="lp-ring" cx="20" cy="20" r="19"/><circle class="lp-glow" cx="20" cy="20" r="19"/><g class="lp-ic" transform="translate(4 4)">${ICONS[k]}</g><text class="lp-lbl" x="20" y="50">${lbl}</text></g>`;
    return `<svg class="lamps" viewBox="0 0 150 110">${lamp('oil', 10, 2, 'OIL')}${lamp('coolant', 55, 2, 'COOLANT')}${lamp('battery', 100, 2, 'CHARGE')}${lamp('engine', 55, 58, 'ENGINE')}</svg>`;
  };
  // states: '' (dark) | 'green' | 'amber' | 'red'
  w.lampsSet = function (svg, states) { Object.entries(states).forEach(([k, st]) => { const g = svg.querySelector(`[data-lamp="${k}"]`); if (g) g.setAttribute('data-state', st || ''); }); };

  /* ---------- ignition: engine ON/OFF push-button ---------- */
  w.ignitionSvg = function () {
    return `<svg class="ignbtn" viewBox="0 0 90 90">
      <circle class="ib-outer" cx="45" cy="45" r="40"/>
      <circle class="ib-btn" cx="45" cy="45" r="31"/>
      <path class="ib-icon" d="M33 33a17 17 0 1 0 24 0"/><line class="ib-icon" x1="45" y1="24" x2="45" y2="44"/>
      <text class="ib-txt" x="45" y="70">OFF</text></svg>`;
  };
  w.ignitionSet = function (svg, on) { svg.classList.toggle('on', !!on); svg.querySelector('.ib-txt').textContent = on ? 'ON' : 'OFF'; };
})(window.W = window.W || {});

/* ---------- compact grid gadgets (fleet table) ---------- */
(function (w) {
  const P = (cx, cy, r, deg) => { const a = (deg - 90) * Math.PI / 180; return [cx + r * Math.cos(a), cy + r * Math.sin(a)]; };
  const arc = (cx, cy, r, a1, a2) => { const [x1, y1] = P(cx, cy, r, a1), [x2, y2] = P(cx, cy, r, a2); return `M${x1.toFixed(2)} ${y1.toFixed(2)} A${r} ${r} 0 ${a2 - a1 > 180 ? 1 : 0} 1 ${x2.toFixed(2)} ${y2.toFixed(2)}`; };
  const S = -120, SW = 240;   // 240° mini dial
  // mini dial: value text in the middle, warn/crit zones, needle. cfg {min,max,zones:[[a,b,cls]]}
  w.miniDial = function (v, cfg, level, text) {
    const f = v == null ? 0 : Math.max(0, Math.min(1, (v - cfg.min) / (cfg.max - cfg.min)));
    const A = x => S + SW * (x - cfg.min) / (cfg.max - cfg.min);
    const zones = (cfg.zones || []).map(([a, b, cls]) => `<path class="md-zone ${cls}" d="${arc(22, 22, 18, A(a), A(b))}"/>`).join('');
    let ticks = '';
    if (cfg.labels) {
      for (let x = cfg.min; x <= cfg.max + 1e-9; x += cfg.tick || (cfg.max - cfg.min) / 7) { const [x1, y1] = P(22, 22, 14.5, A(x)), [x2, y2] = P(22, 22, 17, A(x)); ticks += `<line class="md-tick" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/>`; }
      cfg.labels.forEach(([x, lbl]) => { const [tx, ty] = P(22, 22, 10.5, A(x)); ticks += `<text class="md-num" x="${tx.toFixed(1)}" y="${ty.toFixed(1)}">${lbl}</text>`; });
    }
    const a = A(v == null ? cfg.min : v); const [nx, ny] = P(22, 22, 15, a);
    const val = cfg.showValue === false ? '' : `<text class="md-val" x="22" y="37">${text}</text>`;
    return `<svg class="md" viewBox="0 0 44 40" data-level="${level}"><path class="md-track" d="${arc(22, 22, 18, S, S + SW)}"/>${zones}<path class="md-arc" d="${arc(22, 22, 18, S, Math.max(S + 0.01, a))}"/>${ticks}<line class="md-needle" x1="22" y1="22" x2="${nx.toFixed(1)}" y2="${ny.toFixed(1)}"/><circle class="md-hub" cx="22" cy="22" r="2.2"/>${val}</svg>`;
  };
  // horizontal zone bar with marker. zones [[from,to,cls]], f 0..1
  w.zoneBar = function (f, zones, level, left, right) {
    const W_ = 70;
    const segs = zones.map(([a, b, cls]) => `<rect class="zb-seg ${cls}" x="${(a * W_).toFixed(1)}" y="5" width="${((b - a) * W_).toFixed(1)}" height="10"/>`).join('');
    const x = f == null ? null : f * W_;
    const mark = x == null ? '' : `<rect class="zb-needle" x="${(x - 1.2).toFixed(1)}" y="2" width="2.4" height="16" rx="1.2"/><polygon class="zb-mark" points="${(x - 3.5).toFixed(1)},0 ${(x + 3.5).toFixed(1)},0 ${x.toFixed(1)},4"/>`;
    return `<svg class="zbar" viewBox="-12 0 94 20" data-level="${level}"><text class="zb-end" x="-11" y="14">${left}</text><g clip-path="inset(0 round 5px)">${segs}</g>${mark}<text class="zb-end" x="74" y="14">${right}</text></svg>`;
  };
  // tell-tale lamp dot. state '' | green | amber | red | off
  const LIC = {
    oil: '<path d="M6 13h7l2-3h4l3 3h4v2l-3 6H4z" fill="currentColor"/>',
    coolant: '<path d="M16 3c-4 6-8 10-8 15a8 8 0 0016 0c0-5-4-9-8-15z" fill="currentColor"/>',
    battery: '<rect x="3" y="9" width="26" height="15" rx="2" fill="currentColor"/><rect x="7" y="5" width="5" height="4" fill="currentColor"/><rect x="20" y="5" width="5" height="4" fill="currentColor"/>',
  };
  w.lampDot = function (kind, state, title) { return `<svg class="ld" viewBox="0 0 32 32" data-state="${state || ''}"><title>${title || ''}</title><circle class="ld-ring" cx="16" cy="16" r="14"/><g class="ld-ic" transform="translate(4 4) scale(.75)">${LIC[kind]}</g></svg>`; };
  // battery with the voltage inside the body; fill height by charge, bolt when charging
  w.miniBattery = function (v, level, charging) {
    const f = v == null ? 0 : Math.max(0, Math.min(1, (v - 11) / 3.4));
    return `<svg class="mb" viewBox="0 0 70 30" data-level="${level}"><rect class="mb-body" x="2" y="3" width="60" height="24" rx="5"/><rect class="mb-cap" x="63" y="10" width="5" height="10" rx="1.5"/><rect class="mb-fill" x="4" y="5" width="${(56 * f).toFixed(1)}" height="20" rx="3.5"/><text class="mb-txt" x="27" y="19.5">${v == null ? '—' : v.toFixed(1) + ' V'}</text>${charging ? '<polygon class="mb-bolt" points="55,6 50,15 54,15 52,24 59,13 55,13 57,6"/>' : ''}</svg>`;
  };
  w.miniLcd = function (text) { return `<span class="mlcd">${text}</span>`; };
})(window.W);
