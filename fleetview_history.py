"""
FleetView vehicle report (every raw packet)
===========================================
Builds the report for ONE vehicle on demand (when the user ticks a vehicle on the /tcs page and picks a
1d/3d/7d/15d/30d shortcut). One row per raw packet, from get_history_messages - the same rows the
FleetView portal's History CSV export lists - with the live stream table's columns: Date/Time, Ignition,
Speed, Odometer, Lat/Lng, Location.

The window matches the portal's shortcuts: it starts at 00:00 PKT `days` days before today and runs to
now, so a 3d report on the 16th covers the 13th 00:00 to now.

get_history is deliberately not used: it drops packets without a GPS fix and repeats points where one
trip/stop segment ends and the next begins, so its rows never line up with the portal's export. The
window totals (distance, top speed, moving/stopped time) are therefore computed from the packets here.

The result is cached per (vehicle, days) briefly, so viewing then exporting does not fetch twice.
"""

import re
import time
import threading
from datetime import datetime, timedelta, timezone

import fleetview_client
import fleetview_geocode

PKT = timezone(timedelta(hours=5), "PKT")
CACHE_TTL_SEC = 300          # short: the window runs to "now", so a long cache would hide new packets
DEFAULT_DAYS = 30
MOVING_KPH = 2.0

_lock = threading.Lock()
_cache = {}   # (device_id, days) -> (expiry_ts, report)


def _sensor_id(sensors, needle):
    for s in sensors or []:
        if isinstance(s, dict) and needle in str(s.get("name", "")).lower():
            return s.get("id")
    return None


def _msg_sensor(msg, sid):
    """A sensor's display value on one raw message ('-' when the packet did not carry it)."""
    if sid is None:
        return None
    v = (msg.get("sensors_value") or {}).get(str(sid))
    return None if v in (None, "", "-") else v


def _totaldistance_km(msg):
    """Odometer: totaldistance (metres) from the packet's other_arr -> km."""
    for kv in msg.get("other_arr") or []:
        m = re.match(r"\s*totaldistance:\s*([\d.]+)", str(kv))
        if m:
            return round(float(m.group(1)) / 1000.0, 2)
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ign_label(v, speed=0, other_arr=None):
    # Rule 1: If vehicle is traveling > 2 km/h, ignition is physically On
    try:
        if speed is not None and float(speed) > MOVING_KPH:
            return "On"
    except (TypeError, ValueError):
        pass

    # Rule 2: Explicit sensor reading
    s = str(v).strip().lower()
    if s in ("1", "on", "true"):
        return "On"
    if s in ("0", "off", "false"):
        return "Off"

    # Rule 3: Packet attributes in other_arr
    if other_arr:
        for item in other_arr:
            item_str = str(item).strip().lower()
            if item_str in ("ignition: true", "ignition: 1", "motion: true"):
                return "On"
            if item_str in ("ignition: false", "ignition: 0"):
                return "Off"

    if speed is not None and _num(speed) == 0.0:
        return "Off"
    return "-"


def _local_dt(msg):
    """Packet time as shown on the portal ('16-10-2026 08:36:49 AM', PKT), parsed; None if unreadable."""
    try:
        return datetime.strptime(str(msg.get("time")), "%d-%m-%Y %I:%M:%S %p")
    except ValueError:
        return None


def _totals(msgs, unit):
    """Window totals from the packets (oldest first): distance is the odometer's rise from the first
    packet to the last, top speed the highest packet speed. Moving/stopped time is not derived - these
    trackers report sparsely while driving, so the gaps between packets cannot be classified reliably."""
    odos = [o for o in (_totaldistance_km(m) for m in msgs) if o is not None]
    speeds = [s for s in (_num(m.get("speed")) for m in msgs) if s is not None]
    return {
        "distance_sum": f"{odos[-1] - odos[0]:.2f} {unit}" if len(odos) > 1 else "-",
        "top_speed": f"{int(max(speeds))} kph" if speeds else "-",
    }


def _build(device_id, name, msgs, sensors, frm, to, days):
    ign_id = _sensor_id(sensors, "ignition")
    odo_id = _sensor_id(sensors, "odometer")
    unit = "Km"

    # every packet, oldest first - for the totals and for the report rows
    msgs = sorted(msgs, key=lambda m: (str(m.get("device_time") or ""), m.get("id") or 0))

    rows = []
    for m in msgs:
        odo = _totaldistance_km(m)
        if odo is None:
            raw = _msg_sensor(m, odo_id)
            hit = re.match(r"\s*([\d.]+)", str(raw or ""))
            odo = round(float(hit.group(1)), 2) if hit else None

        spd = _num(m.get("speed"))
        spd = 0 if spd is None else (int(spd) if spd.is_integer() else spd)
        other_arr = m.get("other_arr") or []
        dt = _local_dt(m)

        rows.append({
            "date": dt.strftime("%Y-%m-%d") if dt else str(m.get("device_time", ""))[:10],
            "time": m.get("time") or m.get("device_time") or "-",
            "ignition": _ign_label(_msg_sensor(m, ign_id), speed=spd, other_arr=other_arr),
            "speed": spd,
            "speed_unit": "kph",
            "speed_status": "Moving" if spd > MOVING_KPH else "Parked",
            "odometer": odo,
            "odometer_unit": unit,
            "lat": m.get("latitude"),
            "lng": m.get("longitude"),
            "gps_valid": m.get("valid") in (1, "1", True),
            "location": "-",
        })

    # Resolve locations: cached SQLite addresses are instant, fallback to regional transport corridors
    try:
        fleetview_geocode.fill_locations(rows, time_budget_sec=60)
    except Exception as e:
        print(f"[FleetView] report geocoding failed (keeping coords): {e}")

    return {
        "device_id": device_id,
        "name": name or str(device_id),
        "window": {"from": frm.strftime("%Y-%m-%d %H:%M"), "to": to.strftime("%Y-%m-%d %H:%M"), "days": days},
        "total_points": len(rows),
        "totals": _totals(msgs, unit),
        "rows": rows,
        "generated_at": datetime.now(PKT).isoformat(timespec="seconds"),
    }


def report_window(days, now=None):
    """Portal-style shortcut window: 00:00 PKT `days` days before today, up to now."""
    to = now or datetime.now(PKT)
    frm = to.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days)
    return frm, to


def get_report(device_id, name=None, days=DEFAULT_DAYS, force=False):
    """Every raw packet for one device over the shortcut window. Cached per (device, days) briefly."""
    key = (str(device_id), int(days))
    now = time.time()
    if not force:
        with _lock:
            hit = _cache.get(key)
            if hit and hit[0] > now:
                return hit[1]

    frm, to = report_window(int(days))
    # ask up to the end of today like the portal does, so packets from the current minute are not cut off
    msgs, sensors = fleetview_client.get_history_messages(
        device_id, frm.strftime("%Y-%m-%d"), frm.strftime("%H:%M"),
        to.strftime("%Y-%m-%d"), "23:59")
    report = _build(device_id, name, msgs, sensors, frm, to, days)

    with _lock:
        _cache[key] = (now + CACHE_TTL_SEC, report)
    return report
