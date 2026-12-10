"""
Seat belt alerts from Wialon, checked against the conditions
============================================================
Delay Driver Seat Belt and Driver Seat Belt Disconnected come from Wialon's own notifications again
(the portal's owner, 2026-12-03: "isko api se hi lena hai hume sirf genuine mark kerna hai according
to the conditions ... jo bhi violation nhi fall kerti ho un conditions pe vo false mark hojayen").
Each alert is checked against the vehicle's telemetry and gets a verdict the automatic review
(auto_review.py, rules with "check": "seatbelt_conditions") stores:

  Delay Driver Seat Belt   GENUINE when the alert falls inside a stretch of ignition on, belt
                           disconnected and LIMIT_KMH or more that lasted LIMIT_SEC (5 min),
                           with delay_seatbelt's dip and gap rules. FALSE otherwise.
  Seatbelt Disconnected    Wialon's rule fires on every ignition switch-off (ignition sensor 0 for
                           120 s), so it is matched to the switch-off at the alert. GENUINE when that
                           trip had such a 5-minute stretch and the belt stayed disconnected to the
                           switch-off at rest (seatbelt_off_stop's rule). FALSE when the belt was
                           connected at the switch-off, there was no such stretch, or it went off
                           while moving.

No verdict (None) when the telemetry cannot say yet: no seat belt sensor, no readings around the
alert, or the stretch / trip still going at the last reading read. Those stay for a person (or the
next recalculation of the day).

The result is stored with the alert as telemetry["condition_check"] = {"verdict", "reason", "version"}.
Rows are fleet_violations.message_row tuples: (t, speed, ignition, lat, lon, odometer_raw, seatbelt_raw).
"""

import delay_seatbelt
import fatigue_engine
import seatbelt_off_stop

VERSION = 1                 # stored with each archived day: a new version makes the archive recalculate
CHECK = "seatbelt_conditions"
DELAY = delay_seatbelt.TYPE                 # DELAY_DRIVER_SEAT_BELT
DISCONNECTED = seatbelt_off_stop.TYPE       # SEAT_BELT_DISCONNECTED
TYPES = (DELAY, DISCONNECTED)
MATCH_SEC = 2 * 60          # Wialon's alert time and the telemetry readings may differ by this much
OFF_MATCH_SEC = 5 * 60      # a Seatbelt Disconnected alert belongs to the switch-off at most this far away
LOOKAHEAD_SEC = 6 * 3600    # telemetry read after the window, for trips that end after it


def enabled(type_labels, seatbelt_sensor):
    """Whether a tenant shows these alerts and has the seat belt readings to check them."""
    return bool(seatbelt_sensor) and any(t in (type_labels or {}) for t in TYPES)


def _hm(t):
    import fleet_violations as fv
    return fv.fmt_time(t)[11:16]


def _no_data(rows, belt, t):
    import fleet_violations as fv
    if belt is None or belt(None) == fv.NO_SENSOR:
        return "no seat belt sensor on this vehicle"
    if not rows or not any(abs(r[0] - t) <= fv.TELEMETRY_MATCH_SEC for r in rows):
        return "no telemetry around the alert"
    return None


def _state_at(rows, belt, t):
    """(seat belt, speed, ignition) at the last reading at or before t, skipping tracker dropouts."""
    ignored = fatigue_engine.false_stop_indices(rows)
    state = None
    last = None
    for i, r in enumerate(rows):
        if r[0] > t:
            break
        if i in ignored:
            continue
        read = belt(r[6])
        if read is not None:
            state = read
        last = r
    if last is None:
        return None, None, None
    return state, last[1] or 0, last[2]


def check_delay(rows, belt, t):
    """{"verdict", "reason"} for a Delay Driver Seat Belt alert at t."""
    why = _no_data(rows, belt, t)
    if why:
        return {"verdict": None, "reason": why}
    limit = f"{delay_seatbelt.LIMIT_KMH} km/h"
    for r in delay_seatbelt.runs(rows, belt):
        if r["start"] - MATCH_SEC <= t <= r["end"] + MATCH_SEC:
            if r["at"]:
                return {"verdict": "GENUINE",
                        "reason": f"belt disconnected at {limit} or more from {_hm(r['start'])} to {_hm(r['end'])} "
                                  f"({(r['end'] - r['start']) // 60} min), 5 min reached at {_hm(r['at'])}"}
            minutes, seconds = divmod(r["end"] - r["start"], 60)
            if r["open"]:
                return {"verdict": None, "reason": f"stretch still going at the last reading ({minutes} min {seconds:02d} s so far)"}
            return {"verdict": "FALSE",
                    "reason": f"belt disconnected at {limit} or more for only {minutes} min {seconds:02d} s "
                              f"({_hm(r['start'])} to {_hm(r['end'])}), under 5 min"}
    belt_state, speed, ign = _state_at(rows, belt, t)
    if ign != 1:
        found = "ignition off"
    elif belt_state != "Disconnected":
        found = f"belt {belt_state or 'not read'}"
    else:
        found = f"{speed} km/h, under {limit}"
    return {"verdict": "FALSE", "reason": f"no belt-off stretch at {limit} or more at the alert ({found})"}


def check_disconnected(rows, belt, t):
    """{"verdict", "reason"} for a Driver Seat Belt Disconnected alert at t. Wialon's rule fires when the
    ignition goes off (ignition sensor 0 for its 120 s minimum), so the alert is matched to the real
    switch-off nearest to it, and that switch-off must meet seatbelt_off_stop's rule."""
    why = _no_data(rows, belt, t)
    if why:
        return {"verdict": None, "reason": why}
    ignored = fatigue_engine.false_stop_indices(rows)
    offs = [i for i in seatbelt_off_stop.switch_offs(rows, ignored) if abs(rows[i][0] - t) <= OFF_MATCH_SEC]
    if not offs:
        if rows[-1][0] < t + seatbelt_off_stop.OFF_MIN_SEC:
            return {"verdict": None, "reason": "telemetry read ends before the switch-off can be seen"}
        return {"verdict": "FALSE", "reason": "no ignition switch-off (off for 2 min or more) at the alert"}
    off = min(offs, key=lambda i: abs(rows[i][0] - t))
    off_t = rows[off][0]
    stop = next((s for s in seatbelt_off_stop.stops(rows, belt) if s["index"] == off), None)
    if stop:
        return {"verdict": "GENUINE",
                "reason": f"belt disconnected at {delay_seatbelt.LIMIT_KMH} km/h or more for 5 min from "
                          f"{_hm(stop['since'])}, ignition switched off at rest at {_hm(off_t)} still disconnected"}
    belt_state, _speed, _ign = _state_at(rows, belt, off_t)
    if belt_state != "Disconnected":
        return {"verdict": "FALSE", "reason": f"belt {belt_state or 'not read'} when the ignition was switched off at {_hm(off_t)}"}
    if (rows[off][1] or 0) >= seatbelt_off_stop.MOVING_KMH:
        return {"verdict": "FALSE", "reason": f"ignition went off at {_hm(off_t)} while moving, not at rest"}
    return {"verdict": "FALSE",
            "reason": f"belt disconnected at the switch-off ({_hm(off_t)}) but the trip had no "
                      f"{delay_seatbelt.LIMIT_SEC // 60} min at {delay_seatbelt.LIMIT_KMH} km/h or more with it disconnected"}


def check(v, rows, belt):
    """The check for one alert (a violation record), with this module's version; None for other types."""
    if v["type"] == DELAY:
        out = check_delay(rows, belt, v["time_unix"])
    elif v["type"] == DISCONNECTED:
        out = check_disconnected(rows, belt, v["time_unix"])
    else:
        return None
    return dict(out, version=VERSION)


def result(v):
    """The stored check of a violation, or None."""
    return (v.get("telemetry") or {}).get("condition_check")
