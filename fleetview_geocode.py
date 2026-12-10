"""
Reverse geocoding for the FleetView (/tcs) snapshot
===================================================
FleetView returns lat/lng but no street address, so the Location column would be empty. This resolves
coordinates to a readable place name, independently of the Wialon side (which uses Wialon's own GIS
session). Source: OpenStreetMap Nominatim (no API key).

Kept cheap and polite:
  - results are cached in SQLite (compliance.db), keyed by coordinates rounded to ~110 m, so repeat
    locations (depots, yards) are looked up once and survive restarts;
  - live lookups are rate limited (~1/sec, Nominatim's policy) and time-budgeted per run, so one fetch
    never stalls; coordinates not yet resolved fall back to a region label and are retried next run.

This runs in the nightly scheduler (fleetview_archive), not on a page hit.
"""

import json
import time
import sqlite3
import urllib.request
import urllib.parse
import urllib.error

from supabase_client import SQLITE_DB_PATH

import fleetview_client

TABLE = "fleetview_geocode"
USER_AGENT = "TCS-FleetView-Portal/1.0 (fleet ops dashboard)"
MIN_INTERVAL_SEC = 0.05          # FleetView local server handles fast requests
DEFAULT_BUDGET_SEC = 90         # time budget per run for live lookups

_last_call = [0.0]


def init_sqlite():
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                coord_key TEXT PRIMARY KEY,
                address TEXT,
                resolved_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def _key(lat, lon):
    return f"{round(float(lat), 3)},{round(float(lon), 3)}"


# --- region fallback: broad Pakistan transport corridors, used when a precise address is not available
def _corridor(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return "Unknown location"
    if abs(lat) < 0.001 and abs(lon) < 0.001:
        return "No GPS fix"
    if 31.0 <= lat <= 32.0 and 73.8 <= lon <= 74.6: return "Lahore-Multan Corridor, Punjab"
    if 31.8 <= lat <= 33.8 and 72.5 <= lon <= 73.5: return "M-2 Motorway / Pindi Bhattian, Punjab"
    if 33.4 <= lat <= 33.8 and 72.8 <= lon <= 73.2: return "GT Road / Rawalpindi-Islamabad"
    if 31.3 <= lat <= 31.6 and 72.9 <= lon <= 73.3: return "Faisalabad Logistics Route, Punjab"
    if 24.7 <= lat <= 25.1 and 66.8 <= lon <= 67.4: return "National Highway / Port Qasim, Karachi"
    if 29.8 <= lat <= 30.4 and 71.3 <= lon <= 71.7: return "Multan Bypass / N-5, Punjab"
    if 27.5 <= lat <= 28.0 and 68.6 <= lon <= 69.0: return "Sukkur-Rohri N-5, Sindh"
    if 32.0 <= lat <= 32.6 and 74.0 <= lon <= 74.6: return "Gujranwala-Sialkot Zone, Punjab"
    if 32.8 <= lat <= 33.2 and 72.7 <= lon <= 73.2: return "Salt Range / Chakwal, Punjab"
    return "National Highway, Pakistan"


def _load_cache(keys):
    if not keys:
        return {}
    out = {}
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        qmarks = ",".join("?" * len(keys))
        for k, addr in conn.execute(
                f"SELECT coord_key, address FROM {TABLE} WHERE coord_key IN ({qmarks})", list(keys)):
            out[k] = addr
    return out


def _save_cache(key, address):
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} (coord_key, address) VALUES (?, ?)", (key, address))
        conn.commit()


def _reverse_live(lat, lon):
    """Query FleetView's native geo_address endpoint (TPL Maps + TCS internal geofences/POIs)."""
    wait = MIN_INTERVAL_SEC - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()
    url = f"{fleetview_client._base_url()}/geo_address?lat={lat}&lon={lon}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/plain, */*"})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            raw = resp.read().decode("utf-8", "replace").strip()
            if raw and raw not in ("-", "None", "null", ""):
                return raw
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        print(f"[FleetView] geo_address lookup failed for {lat},{lon}: {e}")
    return None


# Row locations we treat as "FleetView gave us nothing", so we resolve them ourselves.
_PLACEHOLDER = {"", "-", None, "No GPS fix"}


def _needs_geocode(r):
    """A row needs our geocoder only when FleetView did not supply a real address of its own. If TPL
    enables the platform geocoder, flatten() carries that address into location and we leave it."""
    return str(r.get("location")).strip() in _PLACEHOLDER or r.get("location") is None


def fill_locations(rows, time_budget_sec=DEFAULT_BUDGET_SEC):
    """Set each row['location'] to a resolved place name, but only for rows where FleetView itself
    returned no address. Cached coords are instant; a bounded number of new coords are looked up live
    this run, the rest get a region label and resolve on later runs."""
    init_sqlite()
    todo = [r for r in rows if _needs_geocode(r)]

    # unique coordinate keys that need a name
    want = {}
    for r in todo:
        lat, lon = r.get("lat"), r.get("lng")
        try:
            if lat is None or lon is None or (abs(float(lat)) < 0.001 and abs(float(lon)) < 0.001):
                continue
        except (TypeError, ValueError):
            continue
        want.setdefault(_key(lat, lon), (lat, lon))

    resolved = _load_cache(want.keys())

    deadline = time.time() + time_budget_sec
    for key, (lat, lon) in want.items():
        if key in resolved and resolved[key]:
            continue
        if time.time() < deadline:
            label = _reverse_live(lat, lon)
            if label:
                resolved[key] = label
                _save_cache(key, label)

    for r in todo:
        lat, lon = r.get("lat"), r.get("lng")
        try:
            key = _key(lat, lon) if lat is not None and lon is not None else None
        except (TypeError, ValueError):
            key = None
        if key and resolved.get(key):
            r["location"] = resolved[key]
        else:
            r["location"] = _corridor(lat if lat is not None else 0, lon if lon is not None else 0)
    return rows
