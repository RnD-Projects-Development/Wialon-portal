"""
Delay Driver Seat Belt, calculated from telemetry
=================================================
Wialon's own "Delay Driver Seat Belt" notification is no longer used: it fired on rows the portal's
owner does not count (30 km/h, 40 s into a drive). The portal works the violation out itself from each
vehicle's telemetry instead. Rule, as given by the portal's owner (2026-12-02):

  The ignition is on, the driver's seat belt reads Disconnected, and the speed is LIMIT_KMH or more,
  all three together and without a break. Once that has lasted LIMIT_SEC (5 minutes), the violation
  is raised, at the first reading that reaches the 5 minutes.

  - A short dip under LIMIT_KMH does not matter (the owner, 2026-12-02: "dont restart the timer if
    the speed goes below for a few secs or just once ... keep the timer going"). A dip is short when it
    is a single reading, or when the vehicle is back at LIMIT_KMH or more within DIP_MAX_SEC of the first
    slow reading; the timer runs on through it. A longer dip ends the stretch.
  - The belt reading Connected or the ignition going off ends the stretch at once. The next stretch
    starts its 5 minutes from zero.
  - One unbroken stretch raises one violation, however long it goes on.
  - Readings the vehicle drove through during a tracker ignition dropout (fatigue_engine
    .false_stop_indices, the same readings the rest of the portal ignores) do not break a stretch.
  - A reading with no seat belt value keeps the last one read: the tracker left the field out, the
    belt did not change.
  - A gap of more than MAX_GAP_SEC between readings ends the stretch: nothing says what happened in it.
  - A vehicle without a seat belt sensor never raises it.

Rows are fleet_violations.message_row tuples: (t, speed, ignition, lat, lon, odometer_raw, seatbelt_raw).
"""

import fatigue_engine

TYPE = "DELAY_DRIVER_SEAT_BELT"
VERSION = 2             # stored with each archived day: a new version makes the archive recalculate
LIMIT_SEC = 5 * 60      # the belt must stay off this long while driving
LIMIT_KMH = 20          # ...at this speed or more
MAX_GAP_SEC = 3 * 60    # readings further apart than this break the stretch
DIP_MAX_SEC = 30        # slower than LIMIT_KMH for at most this long (or one reading) does not break it
DISCONNECTED = "Disconnected"
MIN_TRIP_SEC = LIMIT_SEC  # reports' Wialon trips shortlist: no shorter trip can hold a violation

DESCRIPTION = (f"Ignition on, driver seat belt disconnected and {LIMIT_KMH} km/h or more, "
               f"all together for {LIMIT_SEC // 60} minutes (a dip under {LIMIT_KMH} km/h of up to "
               f"{DIP_MAX_SEC} s is ignored)")


def enabled(type_labels, seatbelt_sensor):
    """Whether a tenant shows this violation and has the seat belt readings to calculate it."""
    return TYPE in (type_labels or {}) and bool(seatbelt_sensor)


def stretches(rows, belt):
    """Every stretch that reached the limit: [{"start", "at", "index"}], where start is the first
    reading of the stretch, at the reading that reached LIMIT_SEC and index that reading's position in
    rows. belt is the unit's fleet_violations.seatbelt_reader (raw value -> "Connected" /
    "Disconnected" / None / "No sensor"); None or a unit without a sensor gives nothing."""
    return [{"start": r["start"], "at": r["at"], "index": r["index"]} for r in runs(rows, belt) if r["at"]]


def runs(rows, belt):
    """Every stretch, whether or not it reached the limit: [{"start", "end", "at", "index", "open"}].
    end is its last reading at LIMIT_KMH or more (or in a short dip), at/index the reading that reached
    LIMIT_SEC (None if it never did), and open is True for a stretch still going at the last reading.
    Same rules as stretches(); belt None or a unit without a sensor gives nothing."""
    import fleet_violations as fv       # here, not at the top: fleet_violations imports this module
    if belt is None or not rows or belt(None) == fv.NO_SENSOR:
        return []
    ignored = fatigue_engine.false_stop_indices(rows)
    out = []
    cur = None                          # the stretch in progress
    last_t = dip_from = None            # dip_from: first slow reading of the dip in progress
    dip_readings = 0
    state = None

    def close():
        nonlocal cur
        if cur is not None:
            out.append(cur)
        cur = None

    for i, r in enumerate(rows):
        if i in ignored:
            continue
        t, speed, ign, belt_raw = r[0], r[1] or 0, r[2], r[6]
        read = belt(belt_raw)
        if read is not None:
            state = read
        if cur is not None and t - last_t > MAX_GAP_SEC:
            close()
        last_t = t
        if not (ign == 1 and state == DISCONNECTED):
            close()
            continue
        if speed < LIMIT_KMH:
            if cur is not None:
                if dip_from is None:
                    dip_from, dip_readings = t, 0
                dip_readings += 1
                if dip_readings > 1 and t - dip_from > DIP_MAX_SEC:
                    close()                     # slow for too long: a real slowdown, not a dip
            continue
        if cur is not None and dip_from is not None and dip_readings > 1 and t - dip_from > DIP_MAX_SEC:
            close()                             # back up to speed, but the dip lasted too long
        dip_from = None
        if cur is None:
            cur = {"start": t, "end": t, "at": None, "index": None, "open": False}
        cur["end"] = t
        if cur["at"] is None and t - cur["start"] >= LIMIT_SEC:
            cur["at"], cur["index"] = t, i
    if cur is not None:
        cur["open"] = True
        out.append(cur)
    return out


def violations(uid, rows, belt, vehicle, driver, type_label="Delay Driver Seat Belt"):
    """The violation records for one vehicle's rows, in the shape every other violation has."""
    import fleet_violations as fv
    out = []
    for s in stretches(rows, belt):
        t, speed, _ign, lat, lon = rows[s["index"]][:5]
        minutes, seconds = divmod(s["at"] - s["start"], 60)
        out.append({
            "id": f"DSB-{uid}-{t}",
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
            "details": (f"Driver seat belt disconnected with ignition on at {LIMIT_KMH} km/h or more since "
                        f"{fv.fmt_time(s['start'])[11:]} PKT ({minutes} min {seconds:02d} s)"),
            "text_names_other_unit": False,
        })
    return out
