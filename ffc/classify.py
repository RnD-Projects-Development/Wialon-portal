"""Normalise raw tracking-platform events into dashboard violation categories.

Incoming payloads (API, CSV, or the audit-log export) carry a free-text message
such as ``Overspeed (60 kph)`` or ``Move duration longer than (337 minutes)``.
This module maps them onto the categories the management dashboard reports on.
"""
import re
from datetime import datetime

OVERSPEED_RE = re.compile(r"over\s*speed.*?\(?\s*(\d+)\s*(?:kph|km/?h)?", re.I)
NUM_RE = re.compile(r"(\d+)")

# Speed-limit thresholds that map an overspeed alert onto a road class.
CITY_LIMIT = 60
HIGHWAY_LIMIT = 100
MOTORWAY_LIMIT = 120

ACCEPTED_TIME_FORMATS = (
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
    "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %I:%M:%S %p", "%d-%b-%Y %H:%M:%S", "%Y-%m-%d",
)


def parse_time(value):
    """Return a naive datetime from a str/datetime/epoch. Raises ValueError."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None, microsecond=0)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value).replace(microsecond=0)
    s = str(value).strip()
    if not s:
        raise ValueError("empty time")
    s = s.replace("Z", "").replace("+05:00", "")
    try:
        return datetime.fromisoformat(s).replace(tzinfo=None, microsecond=0)
    except ValueError:
        pass
    for fmt in ACCEPTED_TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"unrecognised time: {value!r}")


def classify_message(message, explicit_type=None):
    """Return (event_type, limit_kph) for a raw message."""
    if explicit_type:
        t = str(explicit_type).strip().lower().replace(" ", "_")
        aliases = {
            "overspeed": None, "speed": None,
            "sv_city": "sv_city", "city": "sv_city",
            "sv_highway": "sv_highway", "highway": "sv_highway",
            "sv_motorway": "sv_motorway", "motorway": "sv_motorway",
            "harsh_braking": "harsh_braking", "harsh_brake": "harsh_braking", "braking": "harsh_braking",
            "harsh_accel": "harsh_accel", "harsh_acceleration": "harsh_accel", "acceleration": "harsh_accel",
            "tampering": "tampering", "tamper": "tampering", "power_cut": "tampering",
            "fatigue": "fatigue", "driver_fatigue": "fatigue", "move_duration": "fatigue",
            "other": "other",
        }
        if t in aliases and aliases[t]:
            return aliases[t], None
    m = (message or "").lower()
    if "overspeed" in m or "over speed" in m or "speeding" in m:
        mt = OVERSPEED_RE.search(m) or NUM_RE.search(m)
        limit = int(mt.group(1)) if mt else CITY_LIMIT
        if limit <= CITY_LIMIT:
            return "sv_city", limit
        if limit <= HIGHWAY_LIMIT:
            return "sv_highway", limit
        return "sv_motorway", limit
    if "brak" in m:
        return "harsh_braking", None
    if "accel" in m:
        return "harsh_accel", None
    if any(k in m for k in ("tamper", "power cut", "power off", "antenna", "gps jam", "jamming", "unplug", "disconnect")):
        return "tampering", None
    if any(k in m for k in ("move duration", "fatigue", "continuous driving", "driving time")):
        return "fatigue", None
    return "other", None


def to_float(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def normalize_event(raw):
    """Map one incoming record (dict with flexible keys) onto the events schema.

    Accepted keys (first match wins):
      reg_no | device_name | vehicle | registration
      time | event_time | timestamp
      message | event | alert | description
      type | event_type           (optional explicit category)
      speed, latitude | lat, longitude | lon | lng
    """
    def pick(*keys):
        for k in keys:
            if k in raw and raw[k] not in (None, ""):
                return raw[k]
        return None

    reg = pick("reg_no", "device_name", "vehicle", "registration", "plate")
    if not reg:
        raise ValueError("missing reg_no / device_name")
    t = parse_time(pick("time", "event_time", "timestamp", "datetime"))
    message = str(pick("message", "event", "alert", "description") or "").strip()
    etype, limit = classify_message(message, pick("type", "event_type"))
    if not message:
        message = etype
    return {
        "reg_no": str(reg).strip().upper(),
        "event_time": t.isoformat(),
        "event_date": t.date().isoformat(),
        "raw_message": message,
        "event_type": etype,
        "limit_kph": limit,
        "speed": to_float(pick("speed", "speed_kph")),
        "latitude": to_float(pick("latitude", "lat")),
        "longitude": to_float(pick("longitude", "lon", "lng")),
    }
