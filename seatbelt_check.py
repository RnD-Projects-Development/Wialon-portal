"""
Seatbelt On - Ignition Off: what the telemetry around the alert shows
=====================================================================
Wialon raises this alert at any point after the ignition goes off with the belt still fastened (1 to
30 minutes later in the archive, once even while the ignition was on), so the portal checks the hour
itself. Rule, as given by the portal's owner (2026-11-11):

  - The stream starts at the last reading with the ignition on before the alert (the vehicle was
    running, belt on), so the switch-off can be seen, and runs past the hour after the alert.
  - The violation is genuine when, for one hour after the alert, the ignition stays off and the belt
    stays fastened. Short ignition-on blips in that hour are tracker errors and are ignored: an "on"
    run counts as a blip when it lasts at most BLIP_MAX_SEC and the vehicle does not move.

check() answers GENUINE only. Anything else (the ignition came on, the belt was unfastened, the readings
stop before the hour is up, the hour has not passed yet) is left for a person: the owner has not said
those are false.

Rows are the portal's timeline rows: {"time_unix", "ignition": "ON"/"OFF", "speed", "seatbelt"}.
"""

TYPE = "SEAT_BELT_IGNITION_OFF"

HOUR_SEC = 3600
LOOKBACK_SEC = 3 * 3600            # how far before the alert to look for the last ignition-on reading
SHOW_AFTER_SEC = HOUR_SEC + 30 * 60  # shown after the alert: the hour, plus one parked-heartbeat (~30 min)
BLIP_MAX_SEC = 5 * 60              # an ignition-on run this short, with no movement, is a tracker error
MOVING_KMH = 5                     # at or above this the vehicle was driving, not a blip
END_SLACK_SEC = 5 * 60             # a reading this close to the hour's end is enough to cover it

GENUINE = "GENUINE"
UNDECIDED = "UNDECIDED"


def fetch_window(at):
    """The span to read from Wialon for an alert at `at` (epoch seconds)."""
    return at - LOOKBACK_SEC, at + SHOW_AFTER_SEC


def _asc(rows):
    return sorted((r for r in rows if r.get("time_unix") is not None), key=lambda r: r["time_unix"])


def _on(r):
    return r.get("ignition") == "ON"


def blips(rows):
    """time_unix of every reading inside an ignition-on blip: an on run that ends (the next reading is
    off) within BLIP_MAX_SEC of starting, without the vehicle moving. A run still on at the last
    reading is not a blip: it cannot be known to have ended."""
    rows = _asc(rows)
    out, i = set(), 0
    while i < len(rows):
        if not _on(rows[i]):
            i += 1
            continue
        j = i
        while j < len(rows) and _on(rows[j]):
            j += 1
        run = rows[i:j]
        ended = j < len(rows)
        if (ended and rows[j]["time_unix"] - run[0]["time_unix"] <= BLIP_MAX_SEC
                and max((r.get("speed") or 0) for r in run) < MOVING_KMH):
            out.update(r["time_unix"] for r in run)
        i = j
    return out


def last_ignition_on(rows, at):
    """The last real (not blip) ignition-on reading at or before the alert, or None."""
    ignored = blips(rows)
    before = [r for r in _asc(rows) if r["time_unix"] <= at and _on(r) and r["time_unix"] not in ignored]
    return before[-1] if before else None


def check(rows, at, now):
    """{"verdict": GENUINE | UNDECIDED, "reason", "hour_from", "hour_to", "blips": [time_unix],
    "last_ignition_on": time_unix | None} for an alert at `at`, given readings covering fetch_window(at)."""
    rows = _asc(rows)
    hour_to = at + HOUR_SEC
    ignored = blips(rows)
    last_on = last_ignition_on(rows, at)
    out = {"verdict": UNDECIDED, "hour_from": at, "hour_to": hour_to, "blips": sorted(ignored),
           "last_ignition_on": last_on["time_unix"] if last_on else None}

    def undecided(reason):
        out["reason"] = reason
        return out

    if now < hour_to + END_SLACK_SEC:
        return undecided("The hour after the alert has not passed yet.")
    hour = [r for r in rows if at <= r["time_unix"] <= hour_to]
    # the first reading after the hour shows the state the hour ended in, when the tracker was quiet
    after = next((r for r in rows if r["time_unix"] > hour_to), None)
    if after and after["time_unix"] - hour_to <= SHOW_AFTER_SEC - HOUR_SEC:
        hour.append(after)
    if not hour:
        return undecided("No readings in the hour after the alert.")
    if hour[-1]["time_unix"] < hour_to - END_SLACK_SEC:
        return undecided("The readings stop before the hour is up.")

    for r in hour:
        if r["time_unix"] in ignored:
            continue
        if _on(r):
            return undecided(f"The ignition came on during the hour (moving {r.get('speed') or 0} km/h)"
                             if (r.get("speed") or 0) >= MOVING_KMH else "The ignition came on during the hour.")
        if r.get("seatbelt") == "Disconnected":
            return undecided("The seat belt was unfastened during the hour.")
    if not any(r.get("seatbelt") == "Connected" for r in hour):
        return undecided("No seat belt reading in the hour.")

    out["verdict"] = GENUINE
    n = sum(1 for t in out["blips"] if at <= t <= hour_to)
    out["reason"] = ("Ignition off and seat belt fastened for the hour after the alert"
                     + (f"; {n} short ignition-on reading{'s' if n != 1 else ''} ignored as tracker error{'s' if n != 1 else ''}." if n else "."))
    return out


def trim(rows, at):
    """The rows to show: from the last real ignition-on reading before the alert (or the first reading,
    when the ignition was not on in the lookback) to the end."""
    last_on = last_ignition_on(rows, at)
    start = last_on["time_unix"] if last_on else None
    return [r for r in rows if start is None or r["time_unix"] >= start], start
