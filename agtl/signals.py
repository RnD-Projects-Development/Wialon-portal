"""
AGTL sender-unit signal mapping (from the AGTL calibration sheet).

1. Temperature gauge  — analog voltage → zone (White / Green / Red). Separate curves engine OFF / ON.
2. Fuel gauge         — analog voltage → zone (Red reserve / Green) and level %.
3. Engine RPM         — alternator frequency (Hz) × 4.1. Same signal drives the hour meter (ON state).
4. Engine oil pressure — digital input: 12 V → GREEN (ok), 0 V → RED.
5. Coolant level      — digital input: 12 V → GREEN (ok), 0 V → RED.
"""
import math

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

# Fuel sender (float rheostat), AGTL calibration: the same level read with the engine OFF (12.4 V battery) and ON (14.4 V)
FUEL_OFF_ON = [
    (5.32, 6.70),   # empty, float at the bottom
    (5.20, 6.60),   # Red start, 5 L (reserve)
    (4.80, 5.70),   # Red end / Green start, ~17 L
    (4.40, 5.00),   # half level, 25 L
    (2.90, 3.00),   # "F" mark, ~40 L
    (0.50, 1.00),   # Green end, 50 L (brim)
]
FUEL_VS_OFF, FUEL_K0, FUEL_K_PER_L = 6.82, 3.556, 0.0695   # litres = (K0 - k) / K_PER_L, k = x / (1 - x), x = V_off / VS_OFF
FUEL_TANK_L = 50.0
FUEL_RESERVE = 0.10     # Red start: low-fuel alert
FUEL_RED_END = 0.34     # Red end / Green start: end of the gauge's red band


# Temperature sender (NTC) voltage -> °C, AGTL calibration formula. The gauge supply rail is 5.70 V at a 12.4 V
# battery and scales with it, so each reading's own battery voltage gives its rail (engine off, on or cranking).
TEMP_RAIL_V, TEMP_RAIL_BATTERY = 5.70, 12.4
TEMP_K25, TEMP_BETA = 56.0, 4467.0       # sender / series resistance ratio at 25 °C, NTC beta (K)
TEMP_MIN_C, TEMP_MAX_C = 25.0, 150.0     # gauge start; above the maximum the sender is shorted (sheet: "Red end")
TEMP_OPEN_RATIO = 1.05                   # clearly above the rail: sender not connected
# °C -> needle position, from the sheet's zones: white < 82 <= green < 105 <= red
TEMP_C_TO_POS = [(25, 0.0), (82, 0.30), (90, 0.55), (105, 0.80), (120, 1.0)]


def temp_c_from_v(v, battery=None):
    """Sender voltage -> °C, or None on a sender fault (shorted / not connected). 25 °C also means "25 or colder"."""
    rail = TEMP_RAIL_V * ((battery or TEMP_RAIL_BATTERY) / TEMP_RAIL_BATTERY)
    x = v / rail
    if x <= 0 or x > TEMP_OPEN_RATIO:
        return None
    if x >= TEMP_K25 / (1 + TEMP_K25):
        return TEMP_MIN_C
    c = 1 / (1 / 298.15 + math.log(x / (1 - x) / TEMP_K25) / TEMP_BETA) - 273.15
    return round(c, 1) if c <= TEMP_MAX_C else None


def temp_pos_from_c(c):
    pts = TEMP_C_TO_POS
    if c <= pts[0][0]:
        return pts[0][1]
    for (c1, p1), (c2, p2) in zip(pts, pts[1:]):
        if c <= c2:
            return round(p1 + (p2 - p1) * (c - c1) / (c2 - c1), 3)
    return pts[-1][1]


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


def _fuel_curve(battery):
    """(V at this battery voltage, V engine-off) pairs: the sheet's OFF and ON columns blended between 12.4 and 14.4 V."""
    share = max(0.0, min(1.0, (battery - 12.4) / 2.0))
    return [(off + (on - off) * share, off) for off, on in FUEL_OFF_ON]


def fuel_from_v(v, battery):
    """Fuel sender voltage -> (level 0..1 of the tank, zone): engine-off equivalent voltage, then the sheet's formula."""
    v_off = _interp([(p, p, off) for p, off in _fuel_curve(battery)], v, True)
    x = v_off / FUEL_VS_OFF
    litres = (FUEL_K0 - x / (1 - x)) / FUEL_K_PER_L
    pct = max(0.0, min(1.0, litres / FUEL_TANK_L))
    return round(pct, 3), ("red" if pct < FUEL_RED_END else "green")


def temp_to_v(pos, engine_on):
    return round(_inverse(TEMP_CURVE, pos, engine_on), 2)


def fuel_to_v(pct, engine_on):
    k = FUEL_K0 - FUEL_K_PER_L * max(0.0, min(1.0, pct)) * FUEL_TANK_L
    v_off = FUEL_VS_OFF * k / (1 + k)
    pts = sorted((off, on if engine_on else off) for off, on in FUEL_OFF_ON)
    for (o1, v1), (o2, v2) in zip(pts, pts[1:]):
        if v_off <= o2:
            return round(v1 + (v2 - v1) * max(0.0, v_off - o1) / (o2 - o1), 2)
    return pts[-1][1]


def rpm_from_hz(hz):
    return round((hz or 0) * HZ_TO_RPM)


CHARGING_V = 13.5   # battery at or above this = the alternator is charging, so the engine runs


def lamp_state(r: dict, key: str) -> str:
    """Warning lamp for "oil_di" / "coolant_di": "red", "green" or "" (ignition off, or the tractor sends no such signal).
    Oil pressure is always 0 with the key on and the engine stopped, so oil is red only when the engine runs
    (RPM above 0, or the battery is charging in case the RPM sensor fails)."""
    v = r.get(key)
    if not r.get("ignition") or v is None:
        return ""
    if v:
        return "green"
    if key == "oil_di" and not ((r.get("rpm") or 0) > 0 or (r.get("battery") or 0) >= CHARGING_V):
        return ""
    return "red"


def derive(r: dict) -> dict:
    """Fill derived fields on a raw reading dict (in place). Raw: ignition, alt_hz, temp_v, fuel_v, oil_di, coolant_di."""
    on = bool(r.get("ignition"))
    if r.get("alt_hz") is not None and r.get("rpm") is None:
        r["rpm"] = rpm_from_hz(r["alt_hz"])
    if r.get("rpm") is not None and r.get("alt_hz") is None:
        r["alt_hz"] = round(r["rpm"] / HZ_TO_RPM, 1)
    if r.get("temp_v") is not None and "temp_c" not in r:   # temp_c given: already converted with the live rail
        r["temp_pos"], r["temp_zone"] = temp_from_v(float(r["temp_v"]), on)
    if r.get("fuel_v") is not None and "fuel_l" not in r:
        r["fuel_pct"], r["fuel_zone"] = fuel_from_v(float(r["fuel_v"]), r.get("battery") or (14.4 if on else 12.4))
    for k in ("oil_di", "coolant_di"):
        if k in r and r[k] is not None:
            r[k] = 1 if (r[k] in (1, True, "1", "12", "12V", "high", "HIGH") or (isinstance(r[k], (int, float)) and r[k] >= 6)) else 0
    return r
