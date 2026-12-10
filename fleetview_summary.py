"""
FleetView daily summary (/tcs/summary)
=======================================
One row per vehicle per PKT day - the shape of the TCS Daily Dashboard Excel: start/end odometer, km
travelled, max speed, travelling time, excess idle and a reporting status. The vehicle's vendor / type /
city are added when the page reads a day, from tcs_vehicle_master.json (else FleetView's details).

Built from get_history_messages (every raw packet the vehicle sent that day), one call per vehicle. A
day is built once it is over - the nightly job builds yesterday - and stored (fleetview_store), so the
page only ever reads stored days and never polls FleetView.

How each figure is derived from the packets (oldest first):
  KMs travelled    last odometer - first odometer of the day (same rule as the vehicle report)
  Max speed        highest packet speed
  Travelling time  sum of the gaps between consecutive packets in which the vehicle moved (the later
                   packet's own distance >= MOVE_KM, or either end faster than MOVING_KPH). A gap longer
                   than SPARSE_GAP_MIN counts only as long as its distance takes at SPARSE_AVG_KPH, and
                   never more than MAX_GAP_MIN, because these trackers report sparsely and a long silent
                   gap ending in a short hop is not hours of driving. An estimate, not a trip log.
  Excess idle      stretches where ignition is On and the vehicle did not move, counting only the part
                   of each stretch beyond IDLE_THRESHOLD_MIN. 0 when the unit reports no ignition.
  Status           'Reporting' when the vehicle sent at least one packet that day, else 'Not Reporting'.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import fleetview_client
import fleetview_history as fh

PKT = timezone(timedelta(hours=5), "PKT")
MOVING_KPH = fh.MOVING_KPH
MOVE_KM = 0.1                 # a packet whose own distance is at least this means the vehicle moved
MAX_GAP_MIN = 120             # a single gap counts as at most this much travelling / idling
SPARSE_GAP_MIN = 5            # a moving gap longer than this is timed from its distance instead
SPARSE_AVG_KPH = 20           # assumed average speed for timing a sparse gap from its distance
IDLE_THRESHOLD_MIN = 10       # idling beyond this in one stretch is "excess"
WORKERS = 6                   # parallel history calls while building a day

# Other features that read the same packets register here instead of calling FleetView again (the TCS
# trip report, tcs_trips/feed.py). PACKET_HOOKS: fn(device, day, msgs, sensors) after each vehicle's
# fetch; DAY_HOOKS: fn(day, rows) once the day is built. A hook's failure never affects the summary.
PACKET_HOOKS = []
DAY_HOOKS = []

STATUS_REPORTING = "Reporting"
STATUS_MISSED = "Not Reporting"


def _packet_km(msg):
    """Distance the packet itself covered since the previous one (km), or None."""
    v = fh._num(msg.get("distance"))
    return v if v is not None and v >= 0 else None


def _packet_dt(msg):
    dt = fh._local_dt(msg)
    if dt is None:
        try:
            dt = datetime.strptime(str(msg.get("device_time")), "%Y-%m-%d %H:%M:%S") + timedelta(hours=5)
        except ValueError:
            return None
    return dt


def summarize(msgs, sensors):
    """Day figures for one vehicle from its raw packets. Pure - no network."""
    ign_id = fh._sensor_id(sensors, "ignition")
    pts = []
    for m in msgs:
        dt = _packet_dt(m)
        if dt is None:
            continue
        spd = fh._num(m.get("speed")) or 0.0
        pts.append({
            "dt": dt,
            "speed": spd,
            "odo": fh._totaldistance_km(m),
            "km": _packet_km(m),
            "ign": fh._ign_label(fh._msg_sensor(m, ign_id), speed=spd, other_arr=m.get("other_arr")),
        })
    pts.sort(key=lambda p: p["dt"])

    odos = [p["odo"] for p in pts if p["odo"] is not None]
    travel_min = 0.0
    idle_excess_min = 0.0
    idle_run = 0.0
    for prev, cur in zip(pts, pts[1:]):
        gap = min((cur["dt"] - prev["dt"]).total_seconds() / 60.0, MAX_GAP_MIN)
        if gap <= 0:
            continue
        moved = ((cur["km"] or 0) >= MOVE_KM or prev["speed"] > MOVING_KPH or cur["speed"] > MOVING_KPH)
        if moved:
            if gap > SPARSE_GAP_MIN:
                gap_km = cur["km"] or 0
                gap = min(gap, max(SPARSE_GAP_MIN, gap_km / SPARSE_AVG_KPH * 60.0))
            travel_min += gap
        if not moved and prev["ign"] == "On" and cur["ign"] == "On":
            idle_run += gap
        else:
            idle_excess_min += max(0.0, idle_run - IDLE_THRESHOLD_MIN)
            idle_run = 0.0
    idle_excess_min += max(0.0, idle_run - IDLE_THRESHOLD_MIN)

    return {
        "packets": len(pts),
        "odo_start": odos[0] if odos else None,
        "odo_end": odos[-1] if odos else None,
        "km": round(odos[-1] - odos[0], 2) if len(odos) > 1 else 0.0,
        "max_speed": int(max(p["speed"] for p in pts)) if pts else 0,
        "travel_min": int(round(travel_min)),
        "idle_min": int(round(idle_excess_min)),
        "first_packet": pts[0]["dt"].strftime("%H:%M") if pts else None,
        "last_packet": pts[-1]["dt"].strftime("%H:%M") if pts else None,
        "status": STATUS_REPORTING if pts else STATUS_MISSED,
    }


def _one(device, day):
    try:
        msgs, sensors = fleetview_client.get_history_messages(device["id"], day, "00:00", day, "23:59")
        for hook in PACKET_HOOKS:
            try:
                hook(device, day, msgs, sensors)
            except Exception as e:  # noqa: BLE001
                print(f"[FleetView] packet hook failed for {device.get('name')}: {e}")
        row = summarize(msgs, sensors)
        row["error"] = None
    except Exception as e:
        row = summarize([], [])
        row["error"] = str(e)[:200]
    row["id"] = device["id"]
    row["name"] = device["name"]
    return row


def build_day(day, devices=None):
    """Summary rows for every vehicle for one PKT day ('YYYY-MM-DD'). Raises if the device list fails;
    a single vehicle's failed history call is kept as a row with its error, not dropped."""
    if devices is None:
        devices = fleetview_client.flatten(fleetview_client.get_devices())
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        rows = list(ex.map(lambda d: _one(d, day), devices))
    # one more go, one at a time, for calls that failed (usually a timeout under load)
    rows = [_one(d, day) if r["error"] else r for d, r in zip(devices, rows)]
    rows.sort(key=lambda r: str(r["name"]).lower())
    failed = sum(1 for r in rows if r["error"])
    print(f"[FleetView] summary {day}: {len(rows)} vehicles in {time.time() - t0:.0f}s ({failed} failed)")
    for hook in DAY_HOOKS:
        try:
            hook(day, rows)
        except Exception as e:  # noqa: BLE001
            print(f"[FleetView] day hook failed for {day}: {e}")
    return rows
