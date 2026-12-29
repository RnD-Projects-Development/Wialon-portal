"""Read-only client for the Trakker fleetview API.

Config comes from the environment or the portal's .env (one folder up):
    FFC_TRAKKER_BASE_URL        http://fleetview.trakker.com.pk:8080 (a trailing /api is accepted)
    FFC_TRAKKER_USER_API_HASH   the FFC account's user_api_hash (not TCS's FLEETVIEW_HASH)

The hash travels in the query string, so anything that might reach a log or the
database goes through scrub() first.
"""
import os
import re
import time
import urllib.parse

import requests

ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
TIMEOUT_SEC = 120
PAGE_SIZE = 1000
MAX_PAGES = 200           # a day never comes close; stops a server bug looping forever
ATTEMPTS = 2


class TrakkerError(RuntimeError):
    pass


def load_env(path=ENV_PATH):
    """Copy .env into the environment. Values already set in the environment win."""
    try:
        with open(path, encoding="utf-8-sig") as fh:  # -sig: Notepad may start the file with a BOM, which hid the first entry
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip().strip("'\""))
    except OSError:
        pass


def _hash():
    return os.environ.get("FFC_TRAKKER_USER_API_HASH", "").strip()


def _base():
    base = os.environ.get("FFC_TRAKKER_BASE_URL", "http://fleetview.trakker.com.pk:8080").strip().rstrip("/")
    return base[:-4] if base.endswith("/api") else base


def configured():
    return bool(_hash())


def scrub(text):
    """Remove the hash, raw or URL-encoded, from a message."""
    out = str(text)
    h = _hash()
    if h:
        out = out.replace(h, "***").replace(urllib.parse.quote(h, safe=""), "***")
    return out


def _request(method, url, **kwargs):
    last = None
    for attempt in range(ATTEMPTS):
        try:
            resp = requests.request(method, url, timeout=TIMEOUT_SEC,
                                    headers={"Accept": "application/json"}, **kwargs)
            if resp.status_code in (401, 403):
                raise TrakkerError(f"HTTP {resp.status_code}: the hash was refused")
            resp.raise_for_status()
            return resp.json()
        except TrakkerError:
            raise
        except (requests.RequestException, ValueError) as exc:
            last = exc
            if attempt + 1 < ATTEMPTS:
                time.sleep(2)
    # raised without the original chained: its text holds the full URL
    raise TrakkerError(scrub(f"{type(last).__name__}: {last}")) from None


def _params(**extra):
    return {"lang": "en", "user_api_hash": _hash(), **extra}


def get_devices():
    """Every vehicle on the account, each with its group title as 'group_title'."""
    data = _request("GET", f"{_base()}/api/get_devices", params=_params())
    if not isinstance(data, list):
        raise TrakkerError("get_devices did not return a list of groups")
    devices = []
    for group in data:
        for device in (group.get("items") or []) if isinstance(group, dict) else []:
            devices.append({**device, "group_title": group.get("title") or ""})
    return devices


def get_events(day):
    """Every event on one day (YYYY-MM-DD), all vehicles, all pages."""
    rows = []
    for page in range(1, MAX_PAGES + 1):
        data = _request("GET", f"{_base()}/api/get_events", params=_params(
            date_from=f"{day} 00:00:00", date_to=f"{day} 23:59:59", limit=PAGE_SIZE, page=page))
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, dict):
            raise TrakkerError(f"get_events page {page} had no items")
        rows.extend(r for r in items.get("data") or [] if isinstance(r, dict))
        if not items.get("next_page_url"):
            return rows
    raise TrakkerError(f"get_events {day} did not finish within {MAX_PAGES} pages")


def get_history_messages(device_id, day):
    """Every raw packet one vehicle sent on one day, all pages."""
    rows, page, last = [], 1, 1
    while page <= last:
        data = _request("GET", f"{_base()}/api/get_history_messages", params=_params(
            device_id=device_id, from_date=day, from_time="00:00", to_date=day, to_time="23:59",
            limit=PAGE_SIZE, page=page))
        block = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(block, dict):
            # a missing page would silently lose packets, so fail the vehicle instead
            raise TrakkerError(f"get_history_messages page {page} had no messages")
        if page == 1:
            last = min(int(block.get("last_page") or 1), MAX_PAGES)
        rows.extend(r for r in block.get("data") or [] if isinstance(r, dict))
        page += 1
    return rows


def _number(value):
    match = re.match(r"\s*(-?[\d.]+)", str(value))
    return float(match.group(1)) if match else None


def _total(totals, key):
    value = totals.get(key) if isinstance(totals, dict) else None
    return _number(value.get("value") if isinstance(value, dict) else value)


def general_report(device_ids, day, from_time="00:00", to_time="23:59"):
    """{registration: {"distance_km", "max_speed"}} from the General information report (type 1).

    Nothing is saved on the account and no email is sent: this asks for one JSON file.
    """
    body = {"title": "dashboard archive", "type": 1, "format": "json", "devices": list(device_ids),
            "date_from": day, "date_to": day, "from_time": from_time, "to_time": to_time,
            "speed_limit": 60, "stops": 60}
    made = _request("POST", f"{_base()}/api/generate_report", params=_params(), json=body)
    url = made.get("url") if isinstance(made, dict) else None
    if not url:
        raise TrakkerError(scrub(f"generate_report gave no url: {str(made)[:200]}"))
    report = _request("GET", url)
    out = {}
    for item in report.get("items") or [] if isinstance(report, dict) else []:
        if not isinstance(item, dict):
            continue
        name = ((item.get("meta") or {}).get("device.name") or {}).get("value")
        if name:
            out[str(name).strip().upper()] = {"distance_km": _total(item.get("totals"), "distance") or 0.0,
                                              "max_speed": _total(item.get("totals"), "speed_max") or 0.0}
    return out


load_env()
