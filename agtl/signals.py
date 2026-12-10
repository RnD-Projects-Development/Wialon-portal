"""
AGTL sender-unit signal mapping (from the AGTL calibration sheet).

1. Temperature gauge  — analog voltage → zone (White / Green / Red). Separate curves engine OFF / ON.
2. Fuel gauge         — analog voltage → zone (Red reserve / Green) and level %.
3. Engine RPM         — alternator frequency (Hz) × 4.1. Same signal drives the hour meter (ON state).
4. Engine oil pressure — digital input: 12 V → GREEN (ok), 0 V → RED.
5. Coolant level      — digital input: 12 V → GREEN (ok), 0 V → RED.
"""
HZ_TO_RPM = 4.1

# (V engine OFF, V engine ON, needle position 0..1)
TEMP_CURVE = [
    (5.60, 6.60, 0.00),   # White start
    (4.75, 5.55, 0.30),   # White end / Green start
    (4.50, 5.20, 0.55),   # Green middle
    (4.00, 4.60, 0.80),   # Green end / Red start (105 °C)
    (0.90, 1.00, 1.00),   # Red end
]
TEMP_ZONES = [(0.30, "white"), (0.80, "green"), (1.01, "red")]
TEMP_RED_START = 0.80          # 105 °C mark
TEMP_WARN_POS = 0.70           # approaching red → warning

FUEL_CURVE = [
    (5.20, 6.60, 0.00),   # Red start (empty)
    (4.80, 5.70, 0.12),   # Red end / Green start
    (4.40, 5.00, 0.50),   # half level
    (2.90, 3.00, 1.00),   # full level
    (0.50, 1.00, 1.00),   # Green end
]
FUEL_RESERVE = 0.12


def _interp(curve, v, engine_on):
    """Piecewise-linear voltage → position. Voltage decreases as position increases."""
    col = 1 if engine_on else 0
    pts = [(p[col], p[2]) for p in curve]
    if v >= pts[0][0]:
        return pts[0][1]
    if v <= pts[-1][0]:
        return pts[-1][1]
    for (v1, p1), (v2, p2) in zip(pts, pts[1:]):
        if v2 <= v <= v1:
            if v1 == v2:
                return p2
            return p1 + (p2 - p1) * (v1 - v) / (v1 - v2)
    return pts[-1][1]


def _inverse(curve, pos, engine_on):
    """Position → voltage (used by the simulator)."""
    col = 1 if engine_on else 0
    pts = [(p[2], p[col]) for p in curve]
    pos = max(0.0, min(1.0, pos))
    for (p1, v1), (p2, v2) in zip(pts, pts[1:]):
        if p1 <= pos <= p2:
            if p2 == p1:
                return v1
            return v1 + (v2 - v1) * (pos - p1) / (p2 - p1)
    return pts[-1][1]


def temp_from_v(v, engine_on):
    pos = _interp(TEMP_CURVE, v, engine_on)
    zone = next(z for lim, z in TEMP_ZONES if pos < lim)
    return round(pos, 3), zone


def fuel_from_v(v, engine_on):
    pct = _interp(FUEL_CURVE, v, engine_on)
    return round(pct, 3), ("red" if pct < FUEL_RESERVE else "green")


def temp_to_v(pos, engine_on):
    return round(_inverse(TEMP_CURVE, pos, engine_on), 2)


def fuel_to_v(pct, engine_on):
    return round(_inverse(FUEL_CURVE, pct, engine_on), 2)


def rpm_from_hz(hz):
    return round((hz or 0) * HZ_TO_RPM)


def derive(r: dict) -> dict:
    """Fill derived fields on a raw reading dict (in place). Raw: ignition, alt_hz, temp_v, fuel_v, oil_di, coolant_di."""
    on = bool(r.get("ignition"))
    if r.get("alt_hz") is not None and r.get("rpm") is None:
        r["rpm"] = rpm_from_hz(r["alt_hz"])
    if r.get("rpm") is not None and r.get("alt_hz") is None:
        r["alt_hz"] = round(r["rpm"] / HZ_TO_RPM, 1)
    if r.get("temp_v") is not None:
        r["temp_pos"], r["temp_zone"] = temp_from_v(float(r["temp_v"]), on)
    if r.get("fuel_v") is not None:
        r["fuel_pct"], r["fuel_zone"] = fuel_from_v(float(r["fuel_v"]), on)
    for k in ("oil_di", "coolant_di"):
        if k in r and r[k] is not None:
            r[k] = 1 if (r[k] in (1, True, "1", "12", "12V", "high", "HIGH") or (isinstance(r[k], (int, float)) and r[k] >= 6)) else 0
    return r
