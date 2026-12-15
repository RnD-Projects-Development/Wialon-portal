"""Alert engine — evaluates one (derived) reading against the AGTL signal spec + thresholds."""
from datetime import datetime

ALERT_META = {
    "temperature":   {"label": "Engine Temperature", "icon": "🌡"},
    "oil_pressure":  {"label": "Oil Pressure Lamp",  "icon": "🛢"},
    "coolant_level": {"label": "Coolant Level Lamp", "icon": "💧"},
    "fuel":          {"label": "Low Fuel",           "icon": "⛽"},
    "rpm":           {"label": "RPM Over Limit",     "icon": "⟳"},
    "battery":       {"label": "Battery / Charging", "icon": "🔋"},
    "speed":         {"label": "Overspeed",          "icon": "⚡"},
    "offline":       {"label": "No Data / Offline",  "icon": "⛔"},
}
ORDER = {"ok": 0, "warning": 1, "critical": 2}


def evaluate(r: dict, th: dict) -> list:
    out = []
    ign = bool(r.get("ignition"))
    pos = r.get("temp_pos")
    if ign and pos is not None:
        if pos >= th["temp"]["red_pos"]:
            out.append({"type": "temperature", "severity": "critical", "value": r.get("temp_v"), "message": "Temperature in RED zone (≥105 °C)"})
        elif pos >= th["temp"]["warn_pos"]:
            out.append({"type": "temperature", "severity": "warning", "value": r.get("temp_v"), "message": "Temperature approaching RED zone"})
    if ign and r.get("oil_di") is not None and not r["oil_di"]:
        out.append({"type": "oil_pressure", "severity": "critical", "value": 0, "message": "Oil pressure lamp RED (0 V input)"})
    if ign and r.get("coolant_di") is not None and not r["coolant_di"]:
        out.append({"type": "coolant_level", "severity": "critical", "value": 0, "message": "Coolant level lamp RED (0 V input)"})
    pct = r.get("fuel_pct")
    if pct is not None and pct < th["fuel"]["reserve"]:
        out.append({"type": "fuel", "severity": "warning", "value": r.get("fuel_v"), "message": "Fuel in RED zone (reserve)"})
    v = r.get("rpm")
    if ign and v is not None:
        if v >= th["rpm"]["crit"]:
            out.append({"type": "rpm", "severity": "critical", "value": v, "message": f"RPM over limit {v:.0f}"})
        elif v >= th["rpm"]["warn"]:
            out.append({"type": "rpm", "severity": "warning", "value": v, "message": f"High RPM {v:.0f}"})
    v = r.get("battery")
    if v is not None:
        if v <= th["battery"]["low_crit"]:
            out.append({"type": "battery", "severity": "critical", "value": v, "message": f"Battery critically low {v:.1f} V"})
        elif v <= th["battery"]["low_warn"]:
            out.append({"type": "battery", "severity": "warning", "value": v, "message": f"Battery low {v:.1f} V"})
        elif ign and (r.get("rpm") or 0) > 1000 and v < 13.0:
            out.append({"type": "battery", "severity": "warning", "value": v, "message": f"Not charging {v:.1f} V"})
        elif v >= th["battery"].get("high_warn", 99):
            out.append({"type": "battery", "severity": "warning", "value": v, "message": f"Charging voltage high {v:.1f} V"})
    v = r.get("speed")
    if v is not None:
        if v >= th["speed"]["crit"]:
            out.append({"type": "speed", "severity": "critical", "value": v, "message": f"Overspeed {v:.0f} km/h"})
        elif v >= th["speed"]["warn"]:
            out.append({"type": "speed", "severity": "warning", "value": v, "message": f"Speed high {v:.0f} km/h"})
    return out


def status_of(r: dict, th: dict, now: datetime, offline_after: int, offline_parked: int = None):
    """offline_after applies while the last message had ignition on (device reports every ~30 s); a parked
    tractor reports only every ~30 min, so it gets the longer offline_parked limit."""
    if not r.get("ts"):
        return "offline", [{"type": "offline", "severity": "critical", "message": "No data received"}], None
    age = (now - datetime.fromisoformat(r["ts"])).total_seconds()
    limit = offline_after if (r.get("ignition") or not offline_parked) else max(offline_after, offline_parked)
    if age > limit:
        m = int(age // 60)
        return "offline", [{"type": "offline", "severity": "critical", "message": f"No data for {m} min" if m < 180 else f"No data for {m // 60} h"}], age
    alerts = evaluate(r, th)
    level = "ok"
    for a in alerts:
        if ORDER[a["severity"]] > ORDER[level]:
            level = a["severity"]
    return level, alerts, age
