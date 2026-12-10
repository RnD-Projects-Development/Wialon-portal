"""
Seatbelt Disconnected, calculated from telemetry
================================================
Wialon's own "Driver Seat Belt Disconnected" notification (belt went fastened -> open) is no longer
used. The portal works the violation out itself from each vehicle's telemetry. Rule, as given by the
portal's owner (2026-12-02): "agar koi gaari chal rhi hai 20 ya 20 se uper ki speed se continuously
seatbelt disconnect kerke for 5 mins until the latest ign off to vo violation hai".

  1. The vehicle drives with the belt disconnected at 20 km/h or more for 5 minutes in a row: the
     Delay Driver Seat Belt stretch (delay_seatbelt.stretches, same dips and gaps rules).
  2. The belt then stays disconnected (a Connected reading cancels it).
  3. The ignition is switched off with the vehicle at rest (under MOVING_KMH): a real switch-off,
     the ignition staying off for at least OFF_MIN_SEC. The violation is raised at that reading.
  - One violation per trip: further 5-minute stretches before the same switch-off add nothing.
  - These trackers report the ignition off for 1-3 s while standing (up to ~130 times an hour, seen
    on CCD-462, 2026-12-01): an off run shorter than OFF_MIN_SEC is a blip, ignored both as a
    switch-off and as a break in the trip. The version before this one counted every blip (2,037 on
    2026-12-01; CCD-462 alone 63, none a real switch-off).
  - An off run still off at the last reading read counts: nothing says it came back on.
  - A reading with no seat belt value keeps the last one read.
  - A vehicle without a seat belt sensor never raises it.

Rows are fleet_violations.message_row tuples: (t, speed, ignition, lat, lon, odometer_raw, seatbelt_raw).
"""

import delay_seatbelt
import fatigue_engine

TYPE = "SEAT_BELT_DISCONNECTED"
VERSION = 3             # stored with each archived day: a new version makes the archive recalculate
MOVING_KMH = 5          # the portal's driving threshold (fatigue_engine, seatbelt_check); under it: at rest
OFF_MIN_SEC = 2 * 60    # the ignition must stay off this long to be a switch-off, not a tracker blip
DISCONNECTED = "Disconnected"
CONNECTED = "Connected"
MIN_TRIP_SEC = delay_seatbelt.LIMIT_SEC  # reports' Wialon trips shortlist: no shorter trip can hold one

DESCRIPTION = (f"Driver seat belt disconnected for {delay_seatbelt.LIMIT_SEC // 60} min at "
               f"{delay_seatbelt.LIMIT_KMH} km/h or more and still disconnected when the ignition was "
               f"switched off at rest")


def enabled(type_labels, seatbelt_sensor):
    """Whether a tenant shows this violation and has the seat belt readings to calculate it."""
    return TYPE in (type_labels or {}) and bool(seatbelt_sensor)


def switch_offs(rows, ignored=()):
    """Indices of real switch-offs: the first off reading of an ignition-off run that lasts at least
    OFF_MIN_SEC (to the next on reading) or is still off at the last reading. Readings in `ignored`
    are skipped."""
    out = []
    keep = [i for i in range(len(rows)) if i not in ignored]
    k = 0
    while k < len(keep):
        i = keep[k]
        if rows[i][2] != 0:
            k += 1
            continue
        j = k
        while j < len(keep) and rows[keep[j]][2] != 1:
            j += 1
        if j == len(keep) or rows[keep[j]][0] - rows[i][0] >= OFF_MIN_SEC:
            out.append(i)
        k = j
    return out


def stops(rows, belt):
    """Every switch-off that raises it: [{"at", "index", "since", "reached"}], where at is the switch-off
    reading, index its position in rows, since the start of the first qualifying 5-minute stretch of
    the trip and reached the reading where that stretch reached 5 minutes."""
    import fleet_violations as fv       # here, not at the top: fleet_violations imports this module
    if belt is None or not rows or belt(None) == fv.NO_SENSOR:
        return []
    ignored = fatigue_engine.false_stop_indices(rows)
    reached = {s["index"]: s for s in delay_seatbelt.stretches(rows, belt)}
    offs = set(switch_offs(rows, ignored))
    out = []
    state = None
    pending = None               # the 5-minute stretch of this trip, while the belt stays disconnected
    for i, r in enumerate(rows):
        if i in ignored:
            continue
        t, speed, read = r[0], r[1] or 0, belt(r[6])
        if read is not None:
            state = read
        if state == CONNECTED:
            pending = None
        if i in reached and pending is None and state == DISCONNECTED:
            pending = reached[i]
        if i in offs:
            if pending is not None and state == DISCONNECTED and speed < MOVING_KMH:
                out.append({"at": t, "index": i, "since": pending["start"], "reached": pending["at"]})
            pending = None       # a real switch-off ends the trip either way
    return out


def violations(uid, rows, belt, vehicle, driver, type_label="Seatbelt Disconnected"):
    """The violation records for one vehicle's rows, in the shape every other violation has."""
    import fleet_violations as fv
    out = []
    for s in stops(rows, belt):
        t, speed, _ign, lat, lon = rows[s["index"]][:5]
        out.append({
            "id": f"SBD-{uid}-{t}",
            "type": TYPE,
            "type_label": type_label,
            "source": "telemetry",
            "time_unix": t,
            "time": fv.fmt_time(t),
            "vehicle": vehicle,
            "vehicle_id": uid,
            "driver": driver,
            "speed_kmh": speed,
            "continuous_drive_minutes": None,
            "rest_minutes": None,
            "lat": lat,
            "lon": lon,
            "address": None,
            "details": (f"Ignition switched off at rest with the driver seat belt still disconnected; it was "
                        f"disconnected at {delay_seatbelt.LIMIT_KMH} km/h or more for {delay_seatbelt.LIMIT_SEC // 60} "
                        f"min from {fv.fmt_time(s['since'])[11:]} PKT"),
            "text_names_other_unit": False,
        })
    return out
