"""
FleetView (TPL Trakker / GPSWOX) API client
============================================
A small, self-contained client for the FleetView platform at fleetview.trakker.com.pk, kept entirely
separate from the Wialon code path. It speaks the GPSWOX REST API: sign in once for a `user_api_hash`,
then read the fleet with `get_devices`.

Only the standard library is used (urllib), mirroring how app.wialon_call talks to Wialon, so no new
dependency is added. FleetView is plain HTTP on :8080, so there is no TLS context to manage.

Config comes from the environment (loaded from .env by supabase_client):
  FLEETVIEW_BASE_URL   default http://fleetview.trakker.com.pk:8080/api
  FLEETVIEW_EMAIL      portal login, used to fetch the hash
  FLEETVIEW_PASSWORD   portal password
  FLEETVIEW_HASH       optional: a pre-fetched user_api_hash, used instead of email/password

The hash is held only in memory here and never sent to the browser; the Flask backend proxies the
data. A hash can change if the password changes, so an auth failure clears it and signs in again.
"""

import os
import json
import time
import threading
import urllib.request
import urllib.parse
import urllib.error

DEFAULT_BASE_URL = "http://fleetview.trakker.com.pk:8080/api"
TIMEOUT_SEC = 30
HISTORY_TIMEOUT_SEC = 90     # a 30-day history for a busy vehicle is large (tens of MB); give it room
MESSAGES_PAGE_SIZE = 1000    # raw packets per get_history_messages page

_hash_lock = threading.Lock()
_CURRENT = {"hash": None, "fetched_at": 0}


def _base_url():
    return (os.environ.get("FLEETVIEW_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


def _env_hash():
    return (os.environ.get("FLEETVIEW_HASH") or "").strip()


def configured():
    """True when the client has something to authenticate with (a hash or email+password)."""
    if _env_hash():
        return True
    return bool(os.environ.get("FLEETVIEW_EMAIL") and os.environ.get("FLEETVIEW_PASSWORD"))


def _http(url, data=None, method=None, timeout=TIMEOUT_SEC):
    """One request. `data` (a dict) is form-urlencoded as a POST body. Returns parsed JSON or None."""
    body = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method=method or ("POST" if body else "GET"))
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        # A 401/4xx still carries a JSON body like {"status":0,"message":"..."}; return it so the
        # caller's auth-failure handling can see it rather than treating the error as fatal.
        raw = e.read().decode("utf-8", "replace") if e.fp else ""
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _signin():
    """POST email/password to /signin and return the user_api_hash, or None."""
    email = os.environ.get("FLEETVIEW_EMAIL", "").strip()
    password = os.environ.get("FLEETVIEW_PASSWORD", "").strip()
    if not (email and password):
        return None
    try:
        data = _http(f"{_base_url()}/signin", data={"email": email, "password": password})
    except Exception as e:
        print(f"[FleetView] signin error: {e}")
        return None
    if isinstance(data, dict) and data.get("status") == 1 and data.get("user_api_hash"):
        return data["user_api_hash"]
    msg = data.get("message") if isinstance(data, dict) else data
    print(f"[FleetView] signin failed: {msg}")
    return None


def get_hash(force=False):
    """Return a usable user_api_hash, signing in if needed. Cached in memory across calls."""
    env = _env_hash()
    if env and not force:
        return env
    with _hash_lock:
        if _CURRENT["hash"] and not force:
            return _CURRENT["hash"]
        h = env if (env and force is False) else _signin()
        # when forcing a refresh, a configured env hash cannot be re-minted, so fall back to signin
        if force and not h:
            h = _signin()
        # with only FLEETVIEW_HASH set there is nothing to sign in with; keep that hash so the caller
        # reports FleetView's own answer instead of a misleading "not configured"
        h = h or env or None
        _CURRENT["hash"] = h
        _CURRENT["fetched_at"] = int(time.time())
        return h


def _auth_failed(data):
    """GPSWOX answers an invalid hash with status 0 / a 'credentials' message. A 403 'Don't have
    permission' (e.g. a device removed from the account) is also status 0 but is not a login problem."""
    if not isinstance(data, dict):
        return False
    if str(data.get("statusCode")) == "403":
        return False
    if data.get("status") in (0, "0"):
        return True
    return "credential" in str(data.get("message", "")).lower()


def get_devices():
    """Fetch the whole fleet's current state (one GPSWOX get_devices call). Returns a list of device
    objects, or raises on a hard failure so the caller can decide whether to keep a prior snapshot."""
    for attempt in (1, 2):
        h = get_hash(force=(attempt == 2))
        if not h:
            raise RuntimeError("FleetView is not configured (set FLEETVIEW_EMAIL/PASSWORD or FLEETVIEW_HASH)")
        qs = urllib.parse.urlencode({"lang": "en", "user_api_hash": h})
        data = _http(f"{_base_url()}/get_devices?{qs}")
        if _auth_failed(data) and attempt == 1:
            continue  # hash stale (password change); force a fresh signin and retry once
        if _auth_failed(data):
            raise RuntimeError(f"FleetView get_devices auth failed: {data.get('message') or data}")
        if not isinstance(data, (list, dict)):
            # an HTML error page or empty body; raise so a good snapshot is never replaced by nothing
            raise RuntimeError("FleetView get_devices returned no JSON")
        return _extract_devices(data)
    return []


def get_history(device_id, from_date, from_time, to_date, to_time):
    """Raw get_history for one device over a window. Dates 'YYYY-MM-DD', times 'HH:MM'. Returns the dict
    FleetView sends - which embeds every GPS point, so callers should summarise and drop the points
    rather than keep or forward this whole payload."""
    for attempt in (1, 2):
        h = get_hash(force=(attempt == 2))
        if not h:
            raise RuntimeError("FleetView is not configured")
        params = {"lang": "en", "user_api_hash": h, "device_id": device_id,
                  "from_date": from_date, "from_time": from_time,
                  "to_date": to_date, "to_time": to_time}
        qs = urllib.parse.urlencode(params)
        data = _http(f"{_base_url()}/get_history?{qs}", timeout=HISTORY_TIMEOUT_SEC)
        if _auth_failed(data) and attempt == 1:
            continue
        return data if isinstance(data, dict) else {}
    return {}


def get_history_messages(device_id, from_date, from_time, to_date, to_time):
    """Every raw packet one device sent over a window - the same rows the portal's History > Messages
    view and CSV export list. Unlike get_history it keeps packets without a GPS fix and does not repeat
    points at trip/stop boundaries. Walks all pages. Returns (messages, sensors)."""
    messages, sensors, page, last_page = [], [], 1, 1
    while page <= last_page:
        data = None
        for attempt in (1, 2):
            h = get_hash(force=(attempt == 2))
            if not h:
                raise RuntimeError("FleetView is not configured")
            params = {"lang": "en", "user_api_hash": h, "device_id": device_id,
                      "from_date": from_date, "from_time": from_time,
                      "to_date": to_date, "to_time": to_time,
                      "page": page, "limit": MESSAGES_PAGE_SIZE}
            data = _http(f"{_base_url()}/get_history_messages?{urllib.parse.urlencode(params)}",
                         timeout=HISTORY_TIMEOUT_SEC)
            if not (_auth_failed(data) and attempt == 1):
                break
        block = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(block, dict):
            # a missing page would silently drop packets, so fail the whole report instead
            why = data.get("message") if isinstance(data, dict) else None
            raise RuntimeError(f"FleetView get_history_messages failed on page {page}" + (f": {why}" if why else ""))
        if page == 1:
            sensors = data.get("sensors") or []
            last_page = int(block.get("last_page") or 1)
        messages.extend(m for m in block.get("data") or [] if isinstance(m, dict))
        page += 1
    return messages, sensors


def _extract_devices(data):
    """Pull the flat device list out of get_devices.

    The live response is a list of groups/folders, each {id, title, items:[...devices]} - e.g.
    [{"id":0,"title":"Ungrouped","items":[396 devices]}, ...]. Also tolerated: a dict wrapping that
    list under "items"/"data", or an already-flat list of devices.
    """
    if isinstance(data, list):
        groups = data
    elif isinstance(data, dict):
        if isinstance(data.get("items"), list):
            groups = data["items"]
        elif isinstance(data.get("data"), list):
            groups = data["data"]
        else:
            return []
    else:
        return []

    out = []
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("items"), list):
            out.extend(g["items"])      # a group/folder of devices
        elif isinstance(g, dict):
            out.append(g)               # already a device
    return out


# --------------------------------------------------------------------------- flatten

def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ignition(device):
    """The ignition sensor's value, by tag_name/name. Falls back to engine_status, motion, and speed."""
    for s in device.get("sensors") or []:
        if not isinstance(s, dict):
            continue
        tag = str(s.get("tag_name") or "").lower()
        name = str(s.get("name") or "").lower()
        if tag == "ignition" or name == "ignition" or s.get("type") == "acc":
            val = s.get("value")
            if val not in (None, "", "-"):
                return "On" if str(val).lower() in ("1", "on", "true") else ("Off" if str(val).lower() in ("0", "off", "false") else val)
    # Fallback 1: FleetView engine_status flag
    if device.get("engine_status"):
        return "On"
    # Fallback 2: If vehicle is moving, ignition is definitely On
    speed = _num(device.get("speed"))
    if speed is not None and speed > 2.0:
        return "On"
    # Fallback 3: Parked / offline vehicle
    online = device.get("online")
    if online in ("offline", "ack") and (speed is None or speed <= 1.0):
        return "Off"
    return "Off" if (speed is not None and speed == 0) else "-"


OFFLINE_AFTER_SEC = 30 * 60   # no packet for this long counts as Offline, whatever FleetView's own flag says


def motion_status(online, ignition, speed_status, timestamp=None, now=None):
    """The Data Stream's Status column: Offline (FleetView says offline, or no packet for
    OFFLINE_AFTER_SEC), Moving (above the device's moving speed), Idle (ignition on but not moving),
    else Parked (ignition off and not moving)."""
    if online == "offline":
        return "Offline"
    try:
        ts = float(timestamp or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts > 0 and (now or time.time()) - ts > OFFLINE_AFTER_SEC:
        return "Offline"
    if speed_status == "Moving":
        return "Moving"
    if str(ignition).lower() in ("on", "1", "true"):
        return "Idle"
    if speed_status == "-":
        return "-"
    return "Parked"


def flatten_device(d):
    """One device object -> the row the FleetView Stream table and export show."""
    dd = d.get("device_data") or {}
    speed = _num(d.get("speed"))
    min_move = _num(dd.get("min_moving_speed")) or 0.0
    online = d.get("online")

    if speed is None:
        speed_status = "-"
    elif online == "offline":
        speed_status = "Parked"
    else:
        speed_status = "Moving" if speed > min_move else "Parked"

    return {
        "id": d.get("id"),
        "name": d.get("name") or dd.get("name") or "-",
        "time": d.get("time") or "-",
        "timestamp": d.get("timestamp") or 0,
        "online": online or "-",
        "ignition": _ignition(d),
        "engine_status": bool(d.get("engine_status")),
        "speed": speed if speed is not None else 0,
        "speed_unit": d.get("distance_unit_hour") or "kph",
        "speed_status": speed_status,
        "status": motion_status(online, _ignition(d), speed_status, d.get("timestamp")),
        "odometer": d.get("total_distance"),
        "odometer_unit": d.get("unit_of_distance") or "Km",
        "lat": d.get("lat"),
        "lng": d.get("lng"),
        "location": d.get("address") or "-",
        # vehicle details: TCS's own list first (tcs_vehicle_master.json), else what FleetView holds
        **vehicle_details(d.get("name") or dd.get("name"), dd),
    }


MASTER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tcs_vehicle_master.json")
_MASTER = None


def _norm_reg(reg):
    return "".join(ch for ch in str(reg or "").upper() if ch.isalnum())


def _master():
    """Reg -> {vendor, vehicle_type, city}, from TCS's Daily Dashboard Excel. These never change, so the
    file is read once per process; keys are normalised so 'KZ-2854', 'kz 2854' and 'KZ2854' all match."""
    global _MASTER
    if _MASTER is None:
        try:
            with open(MASTER_PATH, encoding="utf-8") as f:
                _MASTER = {_norm_reg(k): v for k, v in json.load(f).items()}
        except (OSError, ValueError) as e:
            print(f"[FleetView] vehicle master not loaded: {e}")
            _MASTER = {}
    return _MASTER


def vehicle_details(name, dd=None):
    """Vendor / vehicle type / city for one vehicle: the master list's values, falling back field by
    field to FleetView's own device_data (blank on this account so far)."""
    dd = dd or {}
    m = _master().get(_norm_reg(name)) or {}
    return {
        "vendor": m.get("vendor") or _first(dd, "object_owner", "corporate_name", "owner_name", "customer_name"),
        "vehicle_type": m.get("vehicle_type") or _first(dd, "type")
                        or " ".join(x for x in (_first(dd, "make"), _first(dd, "model")) if x),
        "city": m.get("city") or _first(dd, "city", "province"),
    }


def _first(dd, *keys):
    """The first of these device_data fields that holds text, stripped; '' when none does."""
    for k in keys:
        v = dd.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def flatten(devices):
    rows = [flatten_device(d) for d in devices if isinstance(d, dict)]
    rows.sort(key=lambda r: str(r["name"]).lower())
    return rows
