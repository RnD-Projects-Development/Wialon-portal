"""
Work-Rest Compliance Portal (Live Wialon Telemetry & Vehicle Drill-Down)
========================================================================
Features:
  - Live Wialon Remote API queries for 309 vehicles (with 6 Core Fields)
  - Full-page paginated vehicle overview table (Mileage, Speed, Ignition, Location, State)
  - Interactive single-vehicle drill-down with calendar date/time range selector
  - Exact LafargeHolcim Configurations section (Day/Night limits & penalty points)
  - Backend-only Supabase integration via .env (Hidden from UI)
  - Real-time Web Audio alarm chime & Desktop notifications
"""

import os
import sys
import gzip
import hashlib
import json
import time
import re
import urllib.request
import urllib.parse
import ssl
import threading
from collections import Counter
from datetime import datetime, timedelta
from flask import Flask, abort, jsonify, request, render_template_string, Response, redirect
from werkzeug.exceptions import HTTPException

# Force UTF-8 stdout
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from supabase_client import db
import notifier
import fatigue_engine
import fleet_violations
import live_violations
import reports
import regions
import review_modal
import date_picker
import theme
import dashboard_data
import dashboard_export
import dashboard_page
import violation_store
import genuine_api
import seatbelt_check
import tenants
from wialon_alerts import WialonSession

# FleetView (TPL Trakker) side, served at /tcs. Kept fully separate from the Wialon code path above:
# its own API client, its own snapshot store, its own nightly scheduler.
import fleetview_client
import fleetview_store
import fleetview_archive
import fleetview_history
import fleetview_page
import fleetview_summary_page
import auth
# FFC Fleet Safety, a separate app mounted at /fleet-safety (see the foot of this file)
import ffc
# TCS Trip Report (the standalone fence-based trip report), a mounted app at /tcs/trips fed from FleetView
import tcs_trips
# AGTL Tractor Telemetry, a separate app mounted at /agtl (see the foot of this file)
import agtl
from werkzeug.middleware.dispatcher import DispatcherMiddleware

app = Flask(__name__)
# Sign-in gates every route; an account's client decides whether it sees /unilever, /sos, /tcs or
# /fleet-safety (FFC, a mounted app of its own that reads the same sign-in). See auth.py.
auth.init_app(app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "wialon_output")

# Tokens are read from .env only (supabase_client copies it into the environment on import). Never write
# a token here: code is committed, and a token in a commit stays in the history.
WIALON_BASE_URL = os.environ.get("WIALON_BASE_URL", "https://hst-api.wialon.eu")

SSL_CTX = ssl.create_default_context()
# Coordinates -> address. Shared by every portal: it holds map addresses, not anything about a fleet.
GEOCODE_CACHE = {}

class InspectionReportCache:
    """Thread-safe in-memory LRU/TTL cache for vehicle inspection reports."""
    def __init__(self, max_size=500):
        self._cache = {}
        self._lock = threading.Lock()
        self._max_size = max_size

    def get(self, key):
        with self._lock:
            if key in self._cache:
                entry = self._cache[key]
                if time.time() < entry["expires_at"]:
                    return entry["data"]
                else:
                    del self._cache[key]
            return None

    def set(self, key, data, ttl_seconds=120):
        with self._lock:
            now = time.time()
            if len(self._cache) >= self._max_size:
                expired = [k for k, v in self._cache.items() if now >= v["expires_at"]]
                for k in expired:
                    del self._cache[k]
                if len(self._cache) >= self._max_size:
                    oldest_key = next(iter(self._cache))
                    del self._cache[oldest_key]
            self._cache[key] = {
                "data": data,
                "expires_at": now + ttl_seconds
            }

    def clear(self):
        with self._lock:
            self._cache.clear()

def user_error(e, message):
    """What a page may show for a failure. The exception itself can name tokens, settings or tables, so it
    goes to the server log and the user gets `message`; only a live feed's own wording is passed on."""
    print(f"[Error] {request.path}: {type(e).__name__}: {e}")
    return str(e) if isinstance(e, live_violations.NotReady) else message


# ---------------------------------------------------------------------------
# Wialon Live API Helpers & GIS Geocoding
# ---------------------------------------------------------------------------
# Every helper below takes the Portal (one Wialon account, see Portal and tenants.py) it works for, so
# one account's login, caches and data never serve another's.
def wialon_login(p):
    """Obtain or reuse a live Wialon session ID and GIS session for this portal's account."""
    session = p.session
    now = time.time()
    if session["sid"] and (now - session["last_login"] < 1200):
        return session["sid"]

    token = os.environ.get(p.tenant.token_env, "")
    if not token:
        print(f"[Wialon] {p.tenant.token_env} is not set in .env: live {p.tenant.label} data is unavailable.")
        return None
    url = f"{WIALON_BASE_URL}/wialon/ajax.html?svc=token/login&params=" + urllib.parse.quote(json.dumps({"token": token}))
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if "eid" in data:
                session["sid"] = data["eid"]
                session["gis_sid"] = data.get("gis_sid")
                session["gis_host"] = data.get("gis_geocode", "https://geocode-maps.wialon.com")
                session["uid"] = data.get("user", {}).get("id")
                session["last_login"] = now
                print(f"[Wialon] {p.tenant.label} logged in live! SID: {data['eid'][:10]}... GIS SID: {str(data.get('gis_sid'))[:10]}...")
                return data["eid"]
    except Exception as e:
        print(f"[Wialon] {p.tenant.label} login error: {e}")
    return None

URDU_MAP = {
    'انڈس ہائی وے': 'Indus Highway N-55',
    'ملتان روڈ': 'Multan Road',
    'لاہور': 'Lahore',
    'پنجاب': 'Punjab',
    'سندھ': 'Sindh',
    'خیبر پختونخوا': 'KPK',
    'بلوچستان': 'Balochistan',
    'اسلام آباد': 'Islamabad',
    'راولپنڈی': 'Rawalpindi',
    'فیصل آباد': 'Faisalabad',
    'گوجرانوالہ': 'Gujranwala',
    'سیالکوٹ': 'Sialkot',
    'سرگودھا': 'Sargodha',
    'ساہیوال': 'Sahiwal',
    'بہاولپور': 'Bahawalpur',
    'رحیم یار خان': 'Rahim Yar Khan',
    'حیدرآباد': 'Hyderabad',
    'کراچی': 'Karachi',
    'پشاور': 'Peshawar',
    'سکھر': 'Sukkur',
    'کوئٹہ': 'Quetta'
}

def road_names(text):
    """Wialon's Urdu names for national highways and motorways in English, with a road number only when the
    name gives one: "قومی شاہراہ 55" is "N-55 National Highway", "قومی شاہراہ" alone is "National Highway"."""
    text = re.sub(r'قومی شاہراہ\s*-?\s*(\d+)', lambda m: f'N-{int(m.group(1))} National Highway', text)
    text = re.sub(r'ایم\s*-?\s*(\d+)\s*موٹروے', lambda m: f'M-{int(m.group(1))} Motorway', text)
    return text.replace('قومی شاہراہ', 'National Highway').replace('موٹروے', 'Motorway')

def archived_road_names(text):
    """The same for a location archived before 2026-12-24, when every national highway was written
    "National Highway N-5" and every motorway "Motorway M-2", in front of or behind its real number.
    road_names() puts the number first, so its own labels are never touched here."""
    text = re.sub(r'National Highway N-5(?: (\d+))?(?![\d-])',
                  lambda m: f'N-{int(m.group(1))} National Highway' if m.group(1) else 'National Highway', text)
    return re.sub(r'(?:ایم\s*-?\s*(\d+)\s*)?Motorway M-2(?![\d-])',
                  lambda m: f'M-{int(m.group(1))} Motorway' if m.group(1) else 'Motorway', text)

def resolve_pakistan_corridor(lat, lon):
    if 31.0 <= lat <= 32.0 and 73.8 <= lon <= 74.6:
        return 'Lahore-Multan Transport Corridor, Punjab'
    if 31.8 <= lat <= 33.8 and 72.5 <= lon <= 73.5:
        return 'M-2 Motorway / Pindi Bhattian, Punjab'
    if 33.4 <= lat <= 33.8 and 72.8 <= lon <= 73.2:
        return 'GT Road / Rawalpindi-Islamabad Hub'
    if 31.3 <= lat <= 31.6 and 72.9 <= lon <= 73.3:
        return 'Faisalabad Industrial Logistics Route, Punjab'
    if 24.7 <= lat <= 25.1 and 66.8 <= lon <= 67.4:
        return 'National Highway / Port Qasim, Karachi'
    if 29.8 <= lat <= 30.4 and 71.3 <= lon <= 71.7:
        return 'Multan Bypass / N-5 Highway, Punjab'
    if 27.5 <= lat <= 28.0 and 68.6 <= lon <= 69.0:
        return 'Sukkur-Rohri N-5 Highway, Sindh'
    if 32.0 <= lat <= 32.6 and 74.0 <= lon <= 74.6:
        return 'Gujranwala-Sialkot Industrial Zone, Punjab'
    if 32.8 <= lat <= 33.2 and 72.7 <= lon <= 73.2:
        return 'Salt Range / Chakwal Route, Punjab'
    return 'National Highway Transport Route, Pakistan'

def clean_landmark_string(addr, lat, lon):
    if not addr or not isinstance(addr, str):
        return resolve_pakistan_corridor(lat, lon)
    clean = re.sub(r'^[0-9A-Z]{6,20}\s*', '', addr).strip()
    clean = road_names(clean)
    for u, e in URDU_MAP.items():
        clean = clean.replace(u, e)
    clean = clean.strip(', ')
    if not clean or re.match(r'^-?\d+\.\d+,\s*-?\d+\.\d+$', clean) or clean == "No GPS Fix":
        return resolve_pakistan_corridor(lat, lon)
    return clean

def batch_geocode_coords(p, coords_list):
    """
    Reverse geocode coordinates into actual human-readable landmarks, roads, and cities.
    Never leaves raw coordinates in the user interface.
    """
    if not coords_list:
        return []

    results = [None] * len(coords_list)
    unique_missing = {}

    for i, c in enumerate(coords_list):
        lat = float(c.get("lat") or 0.0)
        lon = float(c.get("lon") or 0.0)
        if abs(lat) < 0.001 and abs(lon) < 0.001:
            results[i] = resolve_pakistan_corridor(lat, lon)
            continue
        key = (round(lat, 3), round(lon, 3))
        if key in GEOCODE_CACHE:
            results[i] = GEOCODE_CACHE[key]
        else:
            if key not in unique_missing:
                unique_missing[key] = {"lat": lat, "lon": lon}

    if unique_missing:
        wialon_login(p)
        gis_sid = p.session.get("gis_sid")
        uid = p.session.get("uid")
        gis_host = p.session.get("gis_host", "https://geocode-maps.wialon.com")

        missing_items = list(unique_missing.items())[:50]
        CHUNK_SIZE = 25

        for chunk_idx in range(0, len(missing_items), CHUNK_SIZE):
            chunk = missing_items[chunk_idx:chunk_idx + CHUNK_SIZE]
            chunk_coords = [item[1] for item in chunk]
            chunk_keys = [item[0] for item in chunk]

            if not gis_sid:
                for k, c in zip(chunk_keys, chunk_coords):
                    GEOCODE_CACHE[k] = clean_landmark_string(None, c['lat'], c['lon'])
                continue

            try:
                coords_json = urllib.parse.quote(json.dumps(chunk_coords))
                url = f"{gis_host}/gis_geocode?coords={coords_json}&flags=1255211&uid={uid}&gis_sid={gis_sid}"
                req = urllib.request.Request(url)
                with urllib.request.urlopen(req, timeout=4, context=SSL_CTX) as resp:
                    raw_data = json.loads(resp.read().decode("utf-8"))

                if isinstance(raw_data, list):
                    for k, raw_addr, c in zip(chunk_keys, raw_data, chunk_coords):
                        GEOCODE_CACHE[k] = clean_landmark_string(raw_addr, c['lat'], c['lon'])
                else:
                    for k, c in zip(chunk_keys, chunk_coords):
                        GEOCODE_CACHE[k] = clean_landmark_string(None, c['lat'], c['lon'])
            except Exception as e:
                for k, c in zip(chunk_keys, chunk_coords):
                    GEOCODE_CACHE[k] = clean_landmark_string(None, c['lat'], c['lon'])

    # Fill in results for all coordinates in the list
    for i, c in enumerate(coords_list):
        if results[i] is None:
            lat = float(c.get("lat") or 0.0)
            lon = float(c.get("lon") or 0.0)
            key = (round(lat, 3), round(lon, 3))
            results[i] = GEOCODE_CACHE.get(key, clean_landmark_string(None, lat, lon))

    return results

def wialon_call(p, svc, params, retry=True):
    """Execute a Wialon API call with automatic session re-login on expired SID (error 1 or 4)."""
    sid = wialon_login(p)
    if not sid:
        return None

    url = f"{WIALON_BASE_URL}/wialon/ajax.html?svc={svc}&params=" + urllib.parse.quote(json.dumps(params)) + f"&sid={sid}"
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        # Detect expired or invalidated session
        if isinstance(data, dict) and data.get("error") in [1, 4]:
            if retry:
                print(f"[Wialon] Session expired (error {data.get('error')}), re-authenticating...")
                p.session["sid"] = None
                p.session["last_login"] = 0
                return wialon_call(p, svc, params, retry=False)
        return data
    except Exception as e:
        print(f"[Wialon] API error calling {svc}: {e}")
        return None

def fetch_live_drivers_from_wialon(p):
    """Every driver in this account's resource and the unit each is bound to, from the live API."""
    cache = p.drivers
    now = time.time()
    if cache["data"] and (now - cache["last_fetched"] < 600):
        return cache["data"]

    params = {
        "spec": {
            "itemsType": "avl_resource",
            "propName": "sys_name",
            "propValueMask": "*",
            "sortType": "sys_name"
        },
        "force": 1,
        "flags": 257,  # base + drivers
        "from": 0,
        "to": 0
    }
    data = wialon_call(p, "core/search_items", params)
    mapping = {}
    if isinstance(data, dict) and "items" in data and len(data["items"]) > 0:
        # a token can see other accounts' resources too (SOS's sees tpl_unilever): read our own only
        resource = next((r for r in data["items"] if r.get("nm") == p.tenant.resource_name), None)
        if resource is None:
            print(f"[Wialon] resource {p.tenant.resource_name} not visible to the {p.tenant.label} token")
            return cache["data"] or {}
        drvrs = resource.get("drvrs", {})
        for did, d in drvrs.items():
            bu = d.get("bu")
            name = d.get("n", "").replace("﻿", "").strip()
            if bu and name:
                mapping[int(bu)] = name
        cache["data"] = mapping
        cache["last_fetched"] = now
        print(f"[Wialon] {p.tenant.label}: synced {len(mapping)} live driver-to-vehicle assignments from API.")
        return mapping
    return cache["data"] or {}

def fetch_live_vehicles_from_wialon(p):
    """Fetch all vehicles live from Wialon API with the 6 core fields and driver names."""
    driver_map = fetch_live_drivers_from_wialon(p)

    params = {
        "spec": {
            "itemsType": "avl_unit",
            "propName": "sys_name",
            "propValueMask": "*",
            "sortType": "sys_name"
        },
        "force": 1,
        "flags": 285995,  # base + pos + lmsg + sensors + counters
        "from": 0,
        "to": 0
    }
    data = wialon_call(p, "core/search_items", params)
    if isinstance(data, dict) and "items" in data and len(data["items"]) > 0:
        return parse_raw_wialon_items(p, data["items"], driver_map=driver_map)

    print(f"[Wialon] {p.tenant.label}: live search returned no items or error. Using cached snapshot.")
    return load_cached_vehicles(p, driver_map=driver_map)

def load_cached_vehicles(p, driver_map=None):
    # only a tenant with an offline snapshot of its own has one to fall back to
    cache_path = p.tenant.snapshot_file
    if cache_path and os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return parse_raw_wialon_items(p, data.get("items", []), driver_map=driver_map)
    return []

def parse_raw_wialon_items(p, items, driver_map=None):
    if driver_map is None:
        driver_map = fetch_live_drivers_from_wialon(p)

    now_unix = int(time.time())
    parsed = []
    odometer_param, ignition_param = p.tenant.odometer_param, p.tenant.ignition_param

    for item in items:
        if not isinstance(item, dict):
            continue
        uid = item.get("id")
        nm = item.get("nm", "Unknown")
        pos = item.get("pos") or {}
        lmsg = item.get("lmsg") or {}
        params = (lmsg.get("p") or {}) if isinstance(lmsg, dict) else {}

        # The Core Telemetry Fields:
        speed = float(pos.get("s") or 0.0)                               # 1. Speed (km/h)
        lat = float(pos.get("y") or 0.0)                                 # 2. Location (lat)
        lon = float(pos.get("x") or 0.0)                                 # 2. Location (lon)
        # 3. Mileage (physical odometer, in metres above 10,000, with cnm fallback)
        raw_odo = params.get(odometer_param)
        cnm_val = item.get("cnm") or 0
        if raw_odo is not None and float(raw_odo) > 0:
            raw_odo = float(raw_odo)
            mileage = round(raw_odo * 0.001, 1) if raw_odo > 10000 else round(raw_odo, 1)
        elif cnm_val and float(cnm_val) > 0:
            mileage = round(float(cnm_val) / 1000.0, 1)
        else:
            mileage = 0.0
        ignition = int(params.get(ignition_param) or 0)                  # 4. Physical ignition wire
        engine_on = (ignition == 1)                                      # 5. Engine ON flag (strict physical ignition)
        t = pos.get("t") or lmsg.get("t") or now_unix                    # 6. Timestamp

        # State determination
        is_offline = (now_unix - t) > 1800 if t else True
        if is_offline:
            status = "OFFLINE"
        elif speed > 5.0 and engine_on:
            status = "DRIVING"
        elif engine_on and speed <= 5.0:
            status = "IDLING"
        else:
            status = "PARKED"

        # Driver assigned to this unit in Wialon (no guessed names: violations are attributed to this driver)
        driver = (driver_map.get(int(uid)) if (uid and driver_map) else None) or "Unassigned"

        parsed.append({
            "id": uid,
            "vehicle": nm,
            "driver": driver,
            "speed": round(speed, 1),
            "ignition": ignition,
            "engine_on": engine_on,
            "mileage": mileage,
            "latitude": round(lat, 4),
            "longitude": round(lon, 4),
            "location": f"{round(lat, 4)}, {round(lon, 4)}",
            "status": status,
            "last_heartbeat_unix": t or 0,
            "last_heartbeat": datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S") if t else "N/A"
        })

    return parsed

# ---------------------------------------------------------------------------
# Portals: one per Wialon account (tenants.py)
# ---------------------------------------------------------------------------
# Fatigue Driving emails are Unilever's only (tenants.Tenant.fatigue_alerts); the queue table is its own.
ALERTS = notifier.FatigueAlerter(lambda: db.supabase_client)


class Portal:
    """Everything the violations portal holds for one Wialon account: its live login, driver list,
    fleet monitor, archive (ReportService over the tenant's own Supabase tables) and every cache.
    Nothing here is shared with another account's Portal."""

    def __init__(self, tenant):
        self.tenant = tenant
        os.makedirs(tenant.output_dir, exist_ok=True)
        self.session = {"sid": None, "gis_sid": None, "gis_host": "https://geocode-maps.wialon.com",
                        "uid": None, "last_login": 0}
        self.drivers = {"data": {}, "last_fetched": 0}
        self.inspections = InspectionReportCache(max_size=500)
        self.limits_cache = {"at": 0, "items": []}
        self.payloads = {}
        self.payload_lock = threading.Lock()
        self.monitor = fleet_violations.FleetViolationMonitor(
            cache_path=os.path.join(tenant.output_dir, "fleet_telemetry_cache.json.gz"),
            driver_lookup=lambda: fetch_live_drivers_from_wialon(self),
            tenant=tenant,
        )
        self.reports = reports.ReportService(
            cache_dir=os.path.join(tenant.output_dir, "report_cache"),
            driver_lookup=lambda: fetch_live_drivers_from_wialon(self),
            store=violation_store.ViolationStore(db.supabase_client, prefix=tenant.table_prefix,
                                                 alerts=tenant.fatigue_alerts),
            locate=lambda violations: with_locations(self, violations),
            notify=ALERTS.enqueue if tenant.fatigue_alerts else None,
            tenant=tenant,
        )
        self.reports.after_prewarm = lambda: warm_payloads(self)
        if tenant.live_only:
            self.reports.live = live_violations.LiveFeed(self.reports)
            self.reports.live.after_poll = lambda: (self.reports.reviews(retry=True),
                                                    self.reports.vehicle_regions(refresh=True))

    def config(self):
        return fatigue_engine.get_compliance_config(self.tenant.config_path)

    def start_background_jobs(self):
        # Reports read the nightly archive, so the rolling fleet scan (monitor.start) is no longer run: it
        # re-downloaded 24 hours of telemetry for every vehicle every 5 minutes for a view the portal dropped.
        if self.reports.live:
            self.reports.live.start()     # a live-only tenant has nothing to archive
        else:
            self.reports.start_scheduler()


def _seed_config(tenant):
    """A new tenant starts from Unilever's current limits; after that the two are edited separately."""
    if tenant.config_path != tenants.UNILEVER.config_path and not os.path.exists(tenant.config_path):
        fatigue_engine.save_compliance_config(fatigue_engine.get_compliance_config(tenants.UNILEVER.config_path),
                                              tenant.config_path)


PORTALS = {}
for _tenant in tenants.TENANTS.values():
    if not os.environ.get(_tenant.token_env):
        # its pages answer 503 until the token is added to .env and the portal restarted
        print(f"[Wialon] {_tenant.token_env} is not set in .env: the {_tenant.label} portal is unavailable.")
        continue
    _seed_config(_tenant)
    PORTALS[_tenant.key] = Portal(_tenant)


def current_portal():
    """The Portal the request's path belongs to (/api/sos/... -> SOS, /api/... -> Unilever). auth.py has
    already checked that the signed-in account owns that path."""
    tenant = tenants.for_path(request.path) or tenants.UNILEVER
    p = PORTALS.get(tenant.key)
    if p is None:
        abort(503, f"The {tenant.label} portal is not configured: set {tenant.token_env} in .env and restart.")
    return p


def fatigue_violations_by_key(keys):
    """{alert key: violation record} for queued alerts, read back out of the archive so the email
    describes exactly what the portal shows. Keys carry their own timestamp, so the days to read are
    known without touching the queue table again. Alerts are Unilever's only."""
    if not keys:
        return {}
    p = PORTALS["unilever"]
    days = sorted({notifier.key_day(k) for k in keys})
    stored = p.reports.store.load(days[0], days[-1], types=[notifier.ALERT_TYPE])
    return {notifier.alert_key(v): v for v in p.reports.name_places(with_locations(p, stored))}


def start_background_jobs():
    for p in PORTALS.values():
        p.start_background_jobs()
    if "unilever" in PORTALS:
        ALERTS.start_worker(fatigue_violations_by_key)
    if TCS_TRIPS_APP is not None:
        # before the FleetView scheduler, so its first Daily Summary run already feeds the trip report
        tcs_trips.start_background_jobs()
    fleetview_archive.start_scheduler()
    if FFC_APP is not None:
        ffc.start_background_jobs(FFC_APP)
    if AGTL_APP is not None:
        agtl.start_background_jobs(AGTL_APP)


@app.before_request
def ensure_background_jobs_running():
    start_background_jobs()


def with_locations(p, violations):
    """Copies of violation records with a display location: Wialon's own address for notification
    violations, reverse geocoding for violations calculated from telemetry."""
    out = [dict(v) for v in violations]
    for v in out:
        # Wialon's address is archived too, so its label is made afresh; one with only a label keeps it
        if v.get("address"):
            v["location"] = None
        elif v.get("location"):
            v["location"] = archived_road_names(v["location"])
    todo = [v for v in out if not v.get("location")]      # other archived violations already carry one
    needs_geocode = [v for v in todo if not v.get("address")]
    if needs_geocode:
        geocoded = batch_geocode_coords(p, [{"lat": v["lat"] or 0.0, "lon": v["lon"] or 0.0} for v in needs_geocode])
        for v, loc in zip(needs_geocode, geocoded):
            v["location"] = loc
    for v in todo:
        if v.get("address"):
            v["location"] = clean_landmark_string(v["address"], v["lat"] or 0.0, v["lon"] or 0.0)
    return out


def violation_types_payload(p):
    """Types in display order with a one-line explanation; Fatigue Driving uses the saved limits."""
    cfg = p.config()
    minutes = fatigue_engine.parse_time_str_to_minutes
    fatigue_text = (f"{cfg['max_continuous_drive_day']} h of driving ({cfg['max_continuous_drive_night']} h at night) "
                    f"with no {minutes(cfg['min_reset_stop'])}-min stop, then no {minutes(cfg['min_break_day'])}-min break")
    return [{"key": t["key"], "label": t["label"],
             "description": fatigue_text if t["key"] == "FATIGUE_DRIVING" else t["description"]}
            for t in p.tenant.violation_types]


def scan_status_payload(status):
    return {key: status.get(key) for key in
            ("state", "units_total", "units_loaded", "last_refresh", "window_from", "window_to", "messages", "error")}


def api_route(path, unilever_only=False, **options):
    """Registers a view under every portal's API prefix: /api<path> for Unilever, /api/sos<path> for SOS.
    The view finds its portal with current_portal(); auth.py keeps each account to its own prefix."""
    def register(view):
        for tenant in tenants.TENANTS.values():
            if unilever_only and tenant is not tenants.UNILEVER:
                continue
            endpoint = view.__name__ if tenant is tenants.UNILEVER else f"{tenant.key}_{view.__name__}"
            app.add_url_rule(tenant.api + path, endpoint, view, **options)
        return view
    return register

# ---------------------------------------------------------------------------
# API Routes
# ---------------------------------------------------------------------------
@api_route("/summary")
def api_summary():
    """Benign endpoint for legacy / cached browser pollers."""
    return jsonify({"status": "ok", "message": "Summary KPI cards retired in favor of single paginated vehicle table."})

def vehicle_matches_query(v, query):
    """
    Robust multi-criteria search matching:
    1. Substring search on vehicle plate and driver name (case-insensitive)
    2. Normalized alphanumeric search (ignores spaces, dashes, hyphens so 'CCJ018' matches 'CCJ-018')
    3. Multi-word token matching (e.g. 'Tayyab Arshad' matches 'Tayyab Ali Arshad')
    """
    if not query:
        return True

    q_raw = query.strip().lower()
    q_norm = re.sub(r'[^a-z0-9]', '', q_raw)

    v_name = (v.get("vehicle") or "").strip().lower()
    v_norm = re.sub(r'[^a-z0-9]', '', v_name)

    d_name = (v.get("driver") or "").strip().lower()
    d_norm = re.sub(r'[^a-z0-9]', '', d_name)

    # 1. Exact / Substring match on vehicle or driver
    if q_raw in v_name or q_raw in d_name:
        return True

    # 2. Normalized alphanumeric match (handles CCJ018, LET193386, etc.)
    if q_norm and (q_norm in v_norm or q_norm in d_norm):
        return True

    # 3. Multi-word token matching (e.g. 'Musa Khan' matches 'Muhammad Musa Khan')
    tokens = [t for t in q_raw.split() if t]
    if len(tokens) > 1:
        full_haystack = f"{v_name} {d_name}"
        if all(t in full_haystack for t in tokens):
            return True

    return False

@api_route("/vehicles")
def api_vehicles():
    """
    Primary endpoint for the violations table: every vehicle with at least one violation of the
    displayed types in the last 24 hours, taken from the background fleet monitor.
    """
    p = current_portal()
    page = max(1, int(request.args.get("page", 1)))
    limit = max(1, int(request.args.get("limit", 6)))
    search = request.args.get("search", "").strip()
    type_filter = request.args.get("status", "").strip().upper()

    snap = p.monitor.snapshot()
    vehicles = fetch_live_vehicles_from_wialon(p)

    by_type = {key: 0 for key in p.tenant.type_keys}
    violating_vehicles = []
    for v in vehicles:
        vios = snap["violations"].get(v.get("id"))
        if not vios:
            continue
        counts = Counter(x["type"] for x in vios)
        for key, count in counts.items():
            by_type[key] += count
        v["violation_counts"] = dict(counts)
        v["violation_count"] = len(vios)
        v["last_violation"] = vios[0]["time"]
        v["last_violation_unix"] = vios[0]["time_unix"]
        violating_vehicles.append(v)

    filtered_vehicles = violating_vehicles
    if search:
        filtered_vehicles = [v for v in filtered_vehicles if vehicle_matches_query(v, search)]
    if type_filter in by_type:
        filtered_vehicles = [v for v in filtered_vehicles if v["violation_counts"].get(type_filter)]

    # Most violations first, then most recent violation
    filtered_vehicles.sort(key=lambda v: (-v["violation_count"], -v["last_violation_unix"]))

    total_count = len(filtered_vehicles)
    paginated_items = filtered_vehicles[(page - 1) * limit:page * limit]

    return jsonify({
        "items": paginated_items,
        "total": total_count,
        "page": page,
        "limit": limit,
        "total_pages": max(1, (total_count + limit - 1) // limit),
        "summary": {
            "total_fleet": len(vehicles),
            "violating_vehicles_count": len(violating_vehicles),
            "total_violations": sum(by_type.values()),
            "by_type": by_type,
        },
        "types": violation_types_payload(p),
        "scan": scan_status_payload(snap["status"]),
        "live_timestamp": datetime.now(fleet_violations.PKT).strftime("%Y-%m-%d %H:%M:%S")
    })

def requested_window(args):
    """
    The 'from'/'to' epoch-second pair an inspection request may carry, or (None, None) for the live
    last 24 hours. Raises ValueError with the message to show the caller.
    """
    window_from, window_to = args.get("from", "").strip(), args.get("to", "").strip()
    if bool(window_from) != bool(window_to):
        raise ValueError("from and to must be given together")
    if not window_from:
        return None, None
    if not (window_from.isdigit() and window_to.isdigit()):
        raise ValueError("from and to must be epoch seconds")
    window_from, window_to = int(window_from), int(window_to)
    if window_to <= window_from:
        raise ValueError("to must be later than from")
    # one violation never spans more than the monitor's own window; keep Wialon reads bounded
    if window_to - window_from > fleet_violations.WINDOW_SEC:
        raise ValueError("the window may not exceed 24 hours")
    return window_from, window_to


def inspection_payload(p, vehicle_id, vehicle_name, window_from, window_to, bypass_cache=False):
    """
    One vehicle's telemetry stream over the window, geocoded, with its violations. Returns
    (payload, from_cache); the cache is what makes exporting the stream you are looking at free.
    """
    cache_key = f"inspect:{vehicle_id}:{window_from}:{window_to}"
    if not bypass_cache:
        cached = p.inspections.get(cache_key)
        if cached is not None:
            return cached, True

    report = p.monitor.vehicle_report(int(vehicle_id), window_from, window_to,
                                      lead_sec=fleet_violations.TELEMETRY_LEAD_SEC)
    timeline = report["result"].get("timeline", [])

    # Geocode timeline locations, keeping the coordinates the address is about
    if timeline:
        coords_to_geo = []
        for row in timeline:
            try:
                lat_s, lon_s = row.get("location", "").split(",", 1)
                row["lat"], row["lon"] = float(lat_s.strip()), float(lon_s.strip())
            except ValueError:
                row["lat"] = row["lon"] = None
            coords_to_geo.append({"lat": row["lat"] or 0.0, "lon": row["lon"] or 0.0})
        for row, g in zip(timeline, batch_geocode_coords(p, coords_to_geo)):
            if g and g != "No GPS Fix":
                row["location"] = g
        timeline = p.reports.name_places(timeline)

    violations, _sure = p.reports.settle(p.reports.name_places(with_locations(p, report["violations"])))

    # Tag telemetry message rows with any violations that occurred at that time
    if timeline and violations:
        for v in violations:
            v_time = v.get("time_unix")
            if v_time is None:
                continue
            closest_row = min(timeline, key=lambda r: abs(r.get("time_unix", 0) - v_time))
            if abs(closest_row.get("time_unix", 0) - v_time) <= 300:
                v_type = v.get("type", "VIOLATION")
                v_label = p.tenant.type_labels.get(v_type, v_type)
                curr_status = closest_row.get("status", "")
                if not curr_status or curr_status == "Normal":
                    closest_row["status"] = f"VIOLATION ({v_label})"
                elif "VIOLATION" not in curr_status and "BREACH" not in curr_status:
                    closest_row["status"] = f"VIOLATION ({v_label})"

    driver = fetch_live_drivers_from_wialon(p).get(int(vehicle_id)) or "Unassigned"

    payload = {
        "vehicle": vehicle_name,
        "vehicle_id": int(vehicle_id),
        "driver": driver,
        "date_range": {
            "from": fleet_violations.fmt_time(report["window_from"]),
            "to": fleet_violations.fmt_time(report["window_to"]),
            "from_epoch": report["window_from"],
            "to_epoch": report["window_to"],
            "scoped": window_from is not None
        },
        "timeline": timeline,
        "violations": violations,
        "summary": {
            "total_points": len(timeline),
            "messages": report["messages"],
            "violations_count": len(violations),
            "by_type": dict(Counter(v["type"] for v in violations))
        }
    }
    p.inspections.set(cache_key, payload, ttl_seconds=120)
    return payload, False


def seatbelt_view(payload, at):
    """A copy of an inspection payload (which is cached, so never changed in place) for a Seatbelt On -
    Ignition Off alert at `at`: rows before the last ignition-on reading dropped, ignition blips marked,
    and the hour's result under "seatbelt_check"."""
    result = seatbelt_check.check(payload["timeline"], at, int(time.time()))
    ignored = set(result["blips"])
    rows, start = seatbelt_check.trim(payload["timeline"], at)
    rows = [dict(r, blip=True) if r.get("time_unix") in ignored else r for r in rows]
    out = dict(payload, timeline=rows, seatbelt_check=result)
    if start is not None:
        out["date_range"] = dict(payload["date_range"], from_epoch=start, **{"from": fleet_violations.fmt_time(start)})
    out["summary"] = dict(payload["summary"], total_points=len(rows))
    return out


@api_route("/vehicle-report")
def api_vehicle_report():
    """
    Inspect view for one vehicle: its telemetry stream re-read from Wialon, Fatigue Driving evaluated on
    every message, and its Wialon notification violations.

    Without 'from'/'to' this is the live last 24 hours. With them it is the span a single violation was
    raised on - the continuous drive run for Fatigue Driving, a few minutes either side of the trigger
    for a notification alert - so the stream shows what the vehicle was doing when the alert fired.
    """
    p = current_portal()
    vehicle_id = request.args.get("vehicleId", "").strip()
    vehicle_name = request.args.get("vehicleName", "Selected Vehicle")
    if not vehicle_id.isdigit():
        return jsonify({"error": "vehicleId is required"}), 400
    try:
        window_from, window_to = requested_window(request.args)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    bypass_cache = request.args.get("bypass_cache", "0").lower() in ["1", "true", "yes"]
    try:
        payload, from_cache = inspection_payload(p, vehicle_id, vehicle_name, window_from, window_to, bypass_cache)
    except Exception as exc:
        print(f"[Vehicle Report] Failed for {vehicle_name} ({vehicle_id}): {exc}")
        return jsonify({"error": user_error(exc, f"Could not load telemetry for {vehicle_name}. Please try again shortly.")}), 502

    # a Seatbelt On - Ignition Off alert: start the stream at the last ignition-on reading and say what
    # the hour after the alert shows (seatbelt_check.py)
    at = request.args.get("at", "").strip()
    if request.args.get("type") == seatbelt_check.TYPE and at.isdigit() and window_from is not None:
        payload = seatbelt_view(payload, int(at))

    resp = jsonify(payload)
    resp.headers["X-Cache"] = "HIT" if from_cache else "MISS"
    return resp

def build_compliance_report(p, selected_vehicle=None):
    """Compiles the report of every violating vehicle in the fleet monitor's current 24h window."""
    snap = p.monitor.snapshot()
    status = snap["status"]
    all_units = fetch_live_vehicles_from_wialon(p)
    if selected_vehicle:
        all_units = [u for u in all_units if u.get("vehicle") == selected_vehicle or str(u.get("id")) == str(selected_vehicle)]

    categories = {key: 0 for key in p.tenant.type_keys}
    violating_items = []
    all_detailed_violations = []
    for u in all_units:
        vios = snap["violations"].get(u.get("id"))
        if not vios:
            continue
        vios = with_locations(p, vios)
        for v in vios:
            categories[v["type"]] += 1
        all_detailed_violations.extend(vios)
        violating_items.append({
            "id": u.get("id"),
            "vehicle": u.get("vehicle"),
            "driver": u.get("driver", "Unassigned"),
            "violations": vios,
            "violation_count": len(vios),
            "violation_counts": dict(Counter(v["type"] for v in vios))
        })

    all_detailed_violations.sort(key=lambda v: v["time_unix"])
    violating_items.sort(key=lambda x: -x["violation_count"])

    return {
        "report_id": f"RPT-{int(time.time()*1000)}",
        "title": "Vehicle Operations & Compliance Safety Report",
        "timezone": "PKT (UTC+5)",
        "from_time": status.get("window_from"),
        "to_time": status.get("window_to"),
        "generated_at": datetime.now(fleet_violations.PKT).strftime("%Y-%m-%d %H:%M:%S"),
        "total_fleet": len(all_units),
        "total_violating_vehicles": len(violating_items),
        "total_violations": len(all_detailed_violations),
        "categories": categories,
        "category_labels": dict(p.tenant.type_labels),
        "items": violating_items,
        "detailed_violations": all_detailed_violations
    }

# Unilever only: the generated_reports table it saves to holds Unilever reports and has no tenant column
@api_route("/generate-report", unilever_only=True, methods=["POST"])
def api_generate_report():
    """
    Explicitly triggered ONLY when the user clicks 'Generate Report'.
    1. Compiles the report from the fleet monitor's violations for every vehicle.
    2. Saves the exact generated report in Supabase Cloud & SQLite.
    3. Returns the saved report to display in the frontend modal.
    """
    try:
        p = current_portal()
        data = request.get_json() or {}
        status = p.monitor.snapshot()["status"]
        if status.get("state") != "ready":
            return jsonify({"status": "error", "message": f"Fleet scan still loading ({status.get('units_loaded', 0)}/{status.get('units_total', 0)} vehicles). Try again in a minute."}), 503

        report_payload = build_compliance_report(p, selected_vehicle=data.get("vehicle"))

        # Save to Supabase (and local SQLite backup)
        save_res = db.save_generated_report(report_payload)
        report_payload["saved_to_supabase"] = save_res.get("supabase_saved", False)

        return jsonify({
            "status": "success",
            "report": report_payload
        })
    except Exception as e:
        return jsonify({"status": "error", "message": user_error(e, "The report could not be created. Please try again shortly.")}), 500

def violation_sheet(p, payload):
    """(columns, rows) of the violation exports, Excel and CSV alike: one row per violation, with the values
    the pages show for it."""
    rows = sorted((v for item in payload["vehicles"] for v in item["violations"]),
                  key=lambda v: v["time_unix"])

    # column, width, horizontal alignment, wrap, number format
    columns = [
        ("#", 6, "center", False, "0"),
        ("Vehicle", 16, "center", False, None),
        ("Driver", 26, "left", False, None),
        ("Region", 16, "center", False, None),
        ("Violation Time (PKT)", 21, "center", False, None),
        ("Violation Type", 30, "left", False, None),
        ("Review", 11, "center", False, None),
        ("Continuous Drive (min)", 15, "center", False, "0.0"),
        ("Day / Night", 11, "center", False, None),
        ("Rest Taken (min)", 13, "center", False, "0.0"),
        ("Speed (km/h)", 12, "center", False, "0"),
        ("Ignition", 11, "center", False, None),
        ("Seatbelt", 14, "center", False, None),
        ("Odometer (km)", 14, "center", False, "#,##0.0"),
        ("Location", 46, "left", True, None),
        ("Latitude", 12, "center", False, "0.000000"),
        ("Longitude", 12, "center", False, "0.000000"),
        ("Details", 80, "left", True, None),
    ]

    values = []
    for number, vio in enumerate(rows, start=1):
        tel = vio.get("telemetry") or {}
        values.append([
            number,
            vio.get("vehicle", "Unknown"),
            vio.get("driver", "Unassigned"),
            # a vehicle with no region set in Wialon is left blank, so the column filters cleanly
            None if (vio.get("vehicle_region") or regions.UNASSIGNED) == regions.UNASSIGNED
            else vio.get("vehicle_region"),
            vio.get("time", "-"),
            vio.get("type_label", vio.get("type")),
            {"GENUINE": "Genuine", "FALSE": "False"}.get(vio.get("verdict"), "Pending"),
            vio.get("continuous_drive_minutes"),
            vio.get("period"),
            vio.get("rest_minutes"),
            dashboard_data.speed_of(vio),
            ("IGN ON" if tel.get("ignition") == 1 else "IGN OFF") if tel else None,
            tel.get("seatbelt"),
            tel.get("odometer_km"),
            vio.get("location") or vio.get("address") or "",
            vio.get("lat"),
            vio.get("lon"),
            vio.get("details", ""),
        ])

    if not p.tenant.seatbelt_sensor:
        columns, values = drop_column(columns, values, "Seatbelt")
    if p.tenant.live_only:                      # its violations are not reviewed, on the pages either
        columns, values = drop_column(columns, values, "Review")
    return columns, values


@api_route("/export-csv", methods=["GET"])
def api_export_csv():
    """Flat CSV of every violation in the report being viewed: one row per violation."""
    try:
        import io, csv
        p = current_portal()
        rep = p.reports.report(request.args.get("report_id", "").strip())
        if not rep:
            return jsonify({"status": "error", "message": "Build a report first, then export it."}), 404
        payload = report_payload(p, rep)

        columns, values = violation_sheet(p, payload)
        output = io.StringIO()
        output.write("\ufeff")  # UTF-8 BOM for Microsoft Excel
        writer = csv.writer(output)
        writer.writerow([c[0] for c in columns])
        writer.writerows(values)

        period = payload["label"].replace(" ", "_")
        filename = f"Violations_{period}_{datetime.now(fleet_violations.PKT):%Y%m%d_%H%M}.csv"
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": attachment(filename),
                                 "Content-Type": "text/csv; charset=utf-8"})
    except Exception as e:
        return jsonify({"status": "error", "message": user_error(e, "The file could not be created. Please try again shortly.")}), 500


def wialon_alert_limits(p):
    """The thresholds behind the portal's Wialon alert types, read from the notifications themselves."""
    cache = p.limits_cache
    if time.time() - cache["at"] < 600 and cache["items"]:
        return cache["items"]

    env = fleet_violations.load_env()
    session = WialonSession(env.get("WIALON_BASE_URL", "https://hst-api.wialon.eu"), env[p.tenant.token_env],
                            p.tenant.token_env)
    try:
        resource = next((r for r in session.search("avl_resource", 1 | 0x400) if r["nm"] == p.tenant.resource_name), None)
        if resource is None:
            raise RuntimeError(f"Wialon resource {p.tenant.resource_name} is not visible to this token")
        by_name = {n["n"]: n for n in (resource.get("unf") or {}).values()}
        wanted = {t["evt_name"]: t for t in p.tenant.violation_types if t["evt_name"]}
        ids = [int(by_name[name]["id"]) for name in wanted if name in by_name]
        details = session.call("resource/get_notification_data", {"itemId": resource["id"], "col": ids}) if ids else []
    finally:
        session.logout()

    def hhmm(minutes):
        return f"{int(minutes) // 60:02d}:{int(minutes) % 60:02d}"

    items = []
    for n in details:
        rule = wanted.get(n["n"])
        if not rule:
            continue
        params = (n.get("trg") or {}).get("p") or {}
        value, note = "-", ""
        if params.get("max_speed"):
            value = f"{params['max_speed']} km/h"
            note = "speed limit"
        if n.get("mast"):
            duration = f"{int(n['mast']) // 60} min"
            value = duration if value == "-" else f"{value} for {duration}"
            note = (note + ", held for" if note else "condition held for").strip()
        schedule = n.get("sch") or {}
        if schedule.get("f1") or schedule.get("t2"):
            value = f"{hhmm(schedule.get('f1', 0))} - {hhmm(schedule.get('t2', 0))}"
            note = "active only during these hours"
        items.append({"key": rule["key"], "label": rule["label"], "value": value,
                      "note": note or "set in Wialon", "disabled": bool(n.get("fl", 0) & 0x2),
                      "wialon_rule": n["n"]})

    order = p.tenant.type_keys
    items.sort(key=lambda x: order.index(x["key"]) if x["key"] in order else 99)
    cache.update(at=time.time(), items=items)
    return items


@api_route("/wialon-limits")
def api_wialon_limits():
    try:
        return jsonify({"limits": wialon_alert_limits(current_portal())})
    except HTTPException:
        raise
    except Exception as e:
        return jsonify({"limits": [], "error": user_error(e, "Could not read the limits. Please try again shortly.")}), 502


def write_styled_sheet(ws, columns, rows, start_row=1):
    """
    The portal's one Excel look, shared by every xlsx export: deep purple header, banded rows, thin
    borders, autofilter, frozen header row, landscape A4 fitted one page wide with the header repeated.

    columns is a list of (title, width, horizontal alignment, wrap, number format); rows is a list of
    value lists in the same order. Rows whose wrapping columns overflow are given extra height.
    start_row puts the header lower down, leaving the rows above it free for a summary block.
    """
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill("solid", fgColor="4C1D95")       # deep purple, matches the portal
    band_fill = PatternFill("solid", fgColor="F3F0FA")
    thin = Side(style="thin", color="D4D4D8")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for index, (title, width, _align, _wrap, _fmt) in enumerate(columns, 1):
        cell = ws.cell(row=start_row, column=index, value=title)
        cell.font = Font(name="Arial", size=11, bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.row_dimensions[start_row].height = 30

    for row_number, values in enumerate(rows, start=start_row + 1):
        banded = ((row_number - start_row) % 2 == 1)
        for index, (value, (_title, _width, align, wrap, fmt)) in enumerate(zip(values, columns), 1):
            cell = ws.cell(row=row_number, column=index, value=value)
            cell.font = Font(name="Arial", size=10)
            cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
            cell.border = border
            if fmt and isinstance(value, (int, float)):
                cell.number_format = fmt
            if banded:
                cell.fill = band_fill
        # taller rows where a wrapping column runs onto more lines
        lines = max([len(str(v)) / float(c[1] - 2) for v, c in zip(values, columns) if c[3]] + [1.0])
        ws.row_dimensions[row_number].height = 16 * min(int(lines) + (1 if lines % 1 else 0), 4)

    last_row = start_row + max(len(rows), 1)
    ws.auto_filter.ref = f"A{start_row}:{get_column_letter(len(columns))}{last_row}"
    ws.freeze_panes = f"A{start_row + 1}"

    # printing: landscape, one page wide, header repeated on every page
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = f"{start_row}:{start_row}"
    ws.print_options.horizontalCentered = True
    ws.page_margins.left = ws.page_margins.right = 0.3
    ws.page_margins.top = ws.page_margins.bottom = 0.5
    ws.sheet_view.showGridLines = False


def drop_column(columns, values, title):
    """columns and rows without the column called title (a column this fleet has no data for)."""
    i = next(k for k, c in enumerate(columns) if c[0] == title)
    return columns[:i] + columns[i + 1:], [row[:i] + row[i + 1:] for row in values]


def attachment(filename):
    """Content-Disposition for a download. Header values must be Latin-1 or waitress fails the response
    after the view has returned, and period labels carry an en dash ('23–24 Oct 2026'): so filename gets
    an ASCII copy and filename* the real name."""
    plain = filename.replace("–", "-").encode("ascii", "ignore").decode()
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(filename)}"


def xlsx_response(wb, filename):
    import io
    stream = io.BytesIO()
    wb.save(stream)
    return Response(stream.getvalue(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": attachment(filename)})


@api_route("/export-xlsx", methods=["GET"])
def api_export_xlsx():
    """Formatted Excel workbook: one row per violation in the report being viewed."""
    try:
        from openpyxl import Workbook

        p = current_portal()
        preset = request.args.get("preset", "").upper()
        if preset:
            try:
                window = period_window(p, preset)
            except ValueError as e:
                return jsonify({"status": "error", "message": str(e)}), 400
            rep = p.reports.build_report(*window)
        else:
            rep = p.reports.report(request.args.get("report_id", "").strip())
        if not rep:
            return jsonify({"status": "error", "message": "Build a report first, then export it."}), 404
        payload = report_payload(p, rep)
        columns, values = violation_sheet(p, payload)
        wb = Workbook()
        ws = wb.active
        ws.title = "Violations"
        write_styled_sheet(ws, columns, values)

        period = payload["label"].replace(" ", "_")
        return xlsx_response(wb, f"Violations_{period}_{datetime.now(fleet_violations.PKT):%Y%m%d_%H%M}.xlsx")
    except HTTPException:
        raise
    except Exception as e:
        return jsonify({"status": "error", "message": user_error(e, "The file could not be created. Please try again shortly.")}), 500


def stream_status(p, row, raised=None):
    """The Status the inspection view shows for a telemetry row: the violation's name, or Normal. raised is
    the type of the alert the stream was opened for, on the row it was raised at."""
    status = row.get("status") or ""
    if raised:
        return p.tenant.type_labels.get(raised, raised)
    named = re.search(r"VIOLATION \((.+)\)", status)
    if named:
        return named.group(1)
    if "BREACH" in status or "EXCEEDED" in status:
        return p.tenant.type_labels.get("FATIGUE_DRIVING", "Violation")
    return "Violation" if "VIOLATION" in status else "Normal"


@api_route("/export-telemetry-xlsx", methods=["GET"])
def api_export_telemetry_xlsx():
    """
    The inspection view's telemetry stream as an Excel workbook, in the same look as the violations
    export: one row per Wialon message over the window the alert was raised on.

    Takes the same vehicleId/from/to as /api/vehicle-report, so it serves the stream already on screen
    straight out of the inspection cache. 'order' follows the table's Oldest/Newest first toggle;
    'runFrom'/'runTo' bracket the continuous drive run, which fills the In Run column. 'at' and 'type' are
    the alert the stream was opened for, named in the Status column on the row it was raised at.
    """
    try:
        from openpyxl import Workbook

        p = current_portal()
        vehicle_id = request.args.get("vehicleId", "").strip()
        vehicle_name = request.args.get("vehicleName", "Selected Vehicle").strip() or "Selected Vehicle"
        if not vehicle_id.isdigit():
            return jsonify({"status": "error", "message": "vehicleId is required"}), 400
        try:
            window_from, window_to = requested_window(request.args)
        except ValueError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400

        run_from, run_to = request.args.get("runFrom", "").strip(), request.args.get("runTo", "").strip()
        run_from = int(run_from) if run_from.isdigit() else None
        run_to = int(run_to) if run_to.isdigit() else None
        newest_first = request.args.get("order", "asc").lower() == "desc"

        at, alert_type = request.args.get("at", "").strip(), request.args.get("type", "").strip()
        at = int(at) if at.isdigit() and alert_type in p.tenant.type_keys else None

        payload, _ = inspection_payload(p, vehicle_id, vehicle_name, window_from, window_to)
        if at is not None and alert_type == seatbelt_check.TYPE and window_from is not None:
            payload = seatbelt_view(payload, at)            # trimmed and its blips marked, as on screen
        raised_row = (min(payload["timeline"], key=lambda r: abs(r.get("time_unix", 0) - at))
                      if at is not None and payload["timeline"] else None)
        # the engine returns the stream newest first; the sheet follows the table's toggle
        timeline = payload["timeline"] if newest_first else list(reversed(payload["timeline"]))

        columns = [
            ("#", 6, "center", False, "0"),
            ("Message Time (PKT)", 21, "center", False, None),
            ("Speed (km/h)", 12, "center", False, "0.0"),
            ("Ignition", 15, "center", False, None),
            ("Seatbelt", 14, "center", False, None),
            ("Drive / Stop Timer", 16, "center", False, None),
            ("State", 22, "left", False, None),
            ("In Run", 9, "center", False, None),
            ("Location", 46, "left", True, None),
            ("Latitude", 12, "center", False, "0.000000"),
            ("Longitude", 12, "center", False, "0.000000"),
            ("Status", 40, "left", True, None),
        ]

        values = []
        for number, row in enumerate(timeline, start=1):
            t = row.get("time_unix")
            if run_from is None or run_to is None or t is None:
                in_run = "-"                    # no continuous drive run to be inside of
            else:
                in_run = "Yes" if run_from <= t <= run_to else "No"
            values.append([
                number,
                row.get("time", "-"),
                row.get("speed"),
                ("IGN ON" if row.get("ignition") == "ON" else "IGN OFF") + (" (blip)" if row.get("blip") else ""),
                row.get("seatbelt"),
                row.get("dwell_rest"),
                row.get("state"),
                in_run,
                row.get("location", ""),
                row.get("lat"),
                row.get("lon"),
                stream_status(p, row, alert_type if row is raised_row else None),
            ])

        if not p.tenant.seatbelt_sensor:
            columns, values = drop_column(columns, values, "Seatbelt")
        if "FATIGUE_DRIVING" not in p.tenant.type_keys:
            columns, values = drop_column(columns, values, "Drive / Stop Timer")
            columns, values = drop_column(columns, values, "In Run")
        wb = Workbook()
        ws = wb.active
        # Excel sheet names cannot hold []:*?/\ and stop at 31 characters
        ws.title = re.sub(r"[\[\]:*?/\\]", "-", f"Telemetry {vehicle_name}")[:31]
        write_styled_sheet(ws, columns, values)

        plate = re.sub(r"[^A-Za-z0-9_-]+", "-", vehicle_name).strip("-") or "vehicle"
        if window_from:
            stamp = (f"{datetime.fromtimestamp(window_from, fleet_violations.PKT):%Y%m%d_%H%M}"
                     f"-{datetime.fromtimestamp(window_to, fleet_violations.PKT):%H%M}")
        else:
            stamp = f"last24h_{datetime.now(fleet_violations.PKT):%Y%m%d_%H%M}"
        return xlsx_response(wb, f"Telemetry_{plate}_{stamp}.xlsx")
    except HTTPException:
        raise
    except Exception as e:
        return jsonify({"status": "error", "message": user_error(e, "The file could not be created. Please try again shortly.")}), 500


@api_route("/export-dashboard-xlsx", methods=["GET"])
def api_export_dashboard_xlsx():
    """Management dashboard workbook: KPI cards, four charts, the data behind them, live formulas."""
    try:
        p = current_portal()
        preset = request.args.get("preset", "").upper()
        if preset:
            try:
                window = period_window(p, preset)
            except ValueError as e:
                return jsonify({"status": "error", "message": str(e)}), 400
            rep = p.reports.build_report(*window)
        else:
            rep = p.reports.report(request.args.get("report_id", "").strip())
        if not rep:
            return jsonify({"status": "error", "message": "Build a report first, then export it."}), 404
        payload = report_payload(p, rep)
        if p.tenant.live_only:
            # SOS: its own fleet dashboard, with the reporting and not-reporting vehicles on their own sheets
            try:
                fleet = fleet_status_payload(p)
            except Exception as e:
                return jsonify({"status": "error", "message": user_error(e, "Could not read the fleet. Please try again shortly.")}), 502
            blob = dashboard_export.build_fleet_workbook(payload, p.tenant.violation_types, fleet, p.tenant.label,
                                                         p.tenant.max_plausible_kmh,
                                                         seatbelt=bool(p.tenant.seatbelt_sensor))
            name = "Fleet_Dashboard"
        else:
            blob = dashboard_export.build_workbook(payload, p.tenant.type_labels, p.tenant.label,
                                                   seatbelt=bool(p.tenant.seatbelt_sensor))
            name = "Violation_Dashboard"
        period = payload["label"].replace(" ", "_")
        filename = f"{name}_{period}_{datetime.now(fleet_violations.PKT):%Y%m%d_%H%M}.xlsx"
        return Response(blob,
                        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": attachment(filename)})
    except HTTPException:
        raise
    except Exception as e:
        return jsonify({"status": "error", "message": user_error(e, "The file could not be created. Please try again shortly.")}), 500

PERIOD_PRESETS = {"1D": 1, "7D": 7, "15D": 15, "30D": 30}


def preset_window(preset):
    """(from, to, label) for a shortcut: whole days ending yesterday. Today is never included, so every
    day in it is already archived."""
    days = PERIOD_PRESETS[preset]
    time_to = reports.day_start(int(time.time()))
    return time_to - days * 86400, time_to, ("Yesterday" if days == 1 else f"Last {days} days")


# A custom period travels wherever a shortcut does, as its first and last day: "2026-10-12~2026-10-18".
# It may only be made of days the nightly archive holds complete, so it never starts a Wialon calculation.
CUSTOM_PERIOD = re.compile(r"^(\d{4}-\d{2}-\d{2})~(\d{4}-\d{2}-\d{2})$")


def custom_label(first, last):
    """'14 Oct 2026', '12–18 Oct 2026' or '28 Sep – 4 Oct 2026'."""
    a, b = datetime.strptime(first, "%Y-%m-%d"), datetime.strptime(last, "%Y-%m-%d")
    if a == b:
        return f"{a.day} {a:%b %Y}"
    if (a.year, a.month) == (b.year, b.month):
        return f"{a.day}–{b.day} {b:%b %Y}"
    first_year = f" {a.year}" if a.year != b.year else ""
    return f"{a.day} {a:%b}{first_year} – {b.day} {b:%b %Y}"


def period_window(p, key):
    """(from, to, label) for a period key: a shortcut ('7D') or a custom range of archived days. Raises
    ValueError, with a reason the page can show, for anything else. A live-only tenant has one period,
    today, whatever an old link asks for."""
    if p.tenant.live_only:
        now = int(time.time())
        return reports.day_start(now), now, live_violations.LABEL
    key = str(key or "").strip().upper()
    if key in PERIOD_PRESETS:
        return preset_window(key)
    m = CUSTOM_PERIOD.match(key)
    if not m:
        raise ValueError("period must be 1D, 7D, 15D, 30D or a range of archived days")
    first, last = m.groups()
    try:
        time_from = int(datetime.strptime(first, "%Y-%m-%d").replace(tzinfo=fleet_violations.PKT).timestamp())
        time_to = int(datetime.strptime(last, "%Y-%m-%d").replace(tzinfo=fleet_violations.PKT).timestamp()) + 86400
    except ValueError:
        raise ValueError(f"{first} to {last} is not a real date range")
    if time_to <= time_from:
        raise ValueError("The range ends before it starts")
    archived = set(p.reports.archived_days())
    missing = [d for d in (reports.day_name(t) for t in range(time_from, time_to, 86400)) if d not in archived]
    if missing:
        shown = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
        raise ValueError(f"Not in the archive: {shown}. Pick days the archive holds.")
    return time_from, time_to, custom_label(first, last)


def period_key(time_from, time_to):
    """The custom period key for whole days [time_from, time_to)."""
    return f"{reports.day_name(time_from)}~{reports.day_name(time_to - 86400)}"


@api_route("/archive/days")
def api_archive_days():
    """The days a custom period may be picked from, and today in PKT (the calendar's 'now')."""
    p = current_portal()
    days = p.reports.archived_days()
    return jsonify({"days": days, "today": reports.day_name(int(time.time())),
                    "oldest": days[0] if days else None, "newest": days[-1] if days else None})


def report_payload(p, rep, verdicts=True):
    """Report grouped by vehicle, with a display location on every violation. Each violation keeps the
    driver bound to the vehicle when its day was calculated, so a view makes no Wialon call."""
    violations = p.reports.annotate(with_locations(p, rep["violations"]), verdicts=verdicts)
    violations.sort(key=lambda v: v["time_unix"])   # every list built from this reads oldest first
    for v in violations:
        v["driver"] = v.get("driver") or "Unassigned"
    by_vehicle = {}
    for v in violations:
        item = by_vehicle.setdefault(v["vehicle_id"], {
            "id": v["vehicle_id"], "vehicle": v["vehicle"], "driver": v["driver"],
            "violations": [], "violation_counts": {}})
        item["violations"].append(v)
        item["violation_counts"][v["type"]] = item["violation_counts"].get(v["type"], 0) + 1
    vehicles = sorted(by_vehicle.values(), key=lambda x: (-len(x["violations"]), -x["violations"][-1]["time_unix"]))
    for item in vehicles:
        item["violation_count"] = len(item["violations"])

    by_type = {key: 0 for key in p.tenant.type_keys}
    for v in violations:
        by_type[v["type"]] = by_type.get(v["type"], 0) + 1

    return {
        **{k: rep[k] for k in ("id", "label", "from", "to", "from_unix", "to_unix", "generated_at", "days")},
        "summary": {
            "total_fleet": rep.get("fleet_size") or p.monitor.snapshot()["status"].get("units_total", 0),
            "violating_vehicles_count": len(vehicles),
            "total_violations": len(violations),
            "by_type": by_type,
        },
        "types": violation_types_payload(p),
        "archive": rep.get("archive") or {},
        "reviews_problem": p.reports.reviews_error,
        "vehicles": vehicles,
    }


@api_route("/report/start", methods=["POST"])
def api_report_start():
    """Start building a frozen report; returns a job id to poll."""
    p = current_portal()
    data = request.get_json() or {}
    now = int(time.time())
    preset = str(data.get("preset", "")).upper()
    try:
        if preset:
            time_from, time_to, label = period_window(p, preset)
        else:
            time_from, time_to = int(data["from_unix"]), int(data["to_unix"])
            if time_from != reports.day_start(time_from) or time_to != reports.day_start(time_to):
                raise ValueError("A custom period is whole days, 00:00 to 00:00 PKT")
            time_from, time_to, label = period_window(p, period_key(time_from, time_to))
    except (KeyError, TypeError):
        return jsonify({"error": "Send preset (1D/7D/15D/30D or a range of archived days) or from_unix and to_unix"}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    job_id = p.reports.start(time_from, time_to, label)
    # An archived period is ready in well under a second: answer with it rather than make the page poll
    deadline = time.time() + 3
    job = p.reports.job(job_id)
    while job.get("state") == "running" and time.time() < deadline:
        time.sleep(0.05)
        job = p.reports.job(job_id)
    return jsonify({"job_id": job_id, "label": label, **job})


@api_route("/report/job/<job_id>")
def api_report_job(job_id):
    job = current_portal().reports.job(job_id)
    if not job:
        return jsonify({"error": "Unknown report job"}), 404
    return jsonify(job)


# A shortcut's report only changes when the archive does (after midnight, or new limits), so it is
# serialized and compressed once and handed to the browser with an ETag. The browser keeps it and asks
# "still this version?" on the next request; the answer is a 304 with no body until the archive changes.
# Each portal keeps its own (Portal.payloads).


def report_version(rep):
    """What a shortcut report depends on: its days and when they were last calculated."""
    a = rep.get("archive") or {}
    if a.get("source") != "archive":
        return ("live", rep["id"])              # calculated on the spot: never reused
    return ("archive", rep["from"], rep["to"], a.get("archived_at"), tuple(a.get("stale_days") or ()),
            bool(a.get("roads_unchecked")))


# Bump when what a cached payload carries changes without the archive changing, so browsers holding the
# old body by its ETag fetch the new one (2: seat belt state on each violation, 3: road names,
# 4 and 5: overspeed only under its own road's rule, 6: locations name only the road the vehicle was on).
PAYLOAD_FORMAT = 6


CUSTOM_PAYLOADS_KEPT = 40


def cached_json(p, kind, preset, version, build):
    """Serialized, gzipped JSON for (kind, preset), built again only when version changes."""
    with p.payload_lock:
        hit = p.payloads.get((kind, preset))
    if hit and hit["version"] == version:
        return hit
    # the tenant is part of the ETag, so a browser can never reuse one portal's body for another's
    etag = hashlib.sha1(repr((p.tenant.key, kind, version, PAYLOAD_FORMAT)).encode("utf-8")).hexdigest()[:24]
    data = build()
    data["version"] = etag
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    entry = {"version": version, "etag": etag, "gz": gzip.compress(body, 5), "size": len(body)}
    with p.payload_lock:
        p.payloads[(kind, preset)] = entry
        # custom periods are one-offs: keep only the most recent few, not every range ever picked
        custom = [k for k in p.payloads if k[1] not in PERIOD_PRESETS]
        for k in custom[:-CUSTOM_PAYLOADS_KEPT]:
            del p.payloads[k]
    return entry


def send_cached(entry):
    """The cached body with its ETag; a browser already holding this version gets an empty 304."""
    wants_gzip = "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
    resp = Response(entry["gz"] if wants_gzip else gzip.decompress(entry["gz"]), mimetype="application/json")
    if wants_gzip:
        resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Vary"] = "Accept-Encoding"
    resp.headers["Cache-Control"] = "private, no-cache"     # keep it, but check the version every time
    resp.set_etag(entry["etag"] + ("-gz" if wants_gzip else ""))
    return resp.make_conditional(request)


def preset_payload(p, preset):
    time_from, time_to, label = period_window(p, preset)
    rep = p.reports.build_report(time_from, time_to, label)

    def build():
        p.reports.pin(rep)
        return report_payload(p, rep, verdicts=False)
    return cached_json(p, "report", preset, report_version(rep), build)


DASHBOARD_DATA_VERSION = "v3_plausible_speed"

def dashboard_payload(p, preset):
    time_from, time_to, label = period_window(p, preset)
    rep = p.reports.build_report(time_from, time_to, label)
    version = (report_version(rep), p.reports.reviews_fingerprint(), p.reports.regions_version(), DASHBOARD_DATA_VERSION)

    def build():
        payload = report_payload(p, rep)
        violations = [v for item in payload["vehicles"] for v in item["violations"]]
        data = dashboard_data.build(violations, p.tenant.violation_types, p.tenant.max_plausible_kmh)
        data.update(preset=preset, fleet_size=payload["summary"]["total_fleet"], archive=payload["archive"],
                    reviews_problem=payload["reviews_problem"],
                    period={"label": label, "from": payload["from"], "to": payload["to"]})
        return data
    return cached_json(p, "dashboard", preset, version, build)


def warm_payloads(p):
    """Once the archive job holds the shortcuts in memory, package them too, so a first click sends at once."""
    for preset in PERIOD_PRESETS:
        try:
            if p.reports.window_ready(*preset_window(preset)[:2]):
                preset_payload(p, preset)
                dashboard_payload(p, preset)
        except Exception as e:
            print(f"[Payloads] {p.tenant.label} {preset}: {e}")
    print(f"[Payloads] {p.tenant.label} shortcuts packaged")


@api_route("/report/preset/<preset>")
def api_report_preset(preset):
    """A shortcut's report. Review verdicts are not in it (they change with every click, and would make
    the browser download the whole report again); the page reads them from /api/reviews."""
    p = current_portal()
    preset = preset.upper()
    try:
        time_from, time_to, label = period_window(p, preset)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if p.reports.live and not p.reports.live.ready():
        return jsonify({"error": p.reports.live.problem()}), 503
    if not p.reports.window_ready(time_from, time_to):
        # days still to calculate: build it in the background and let the page follow the job
        job_id = p.reports.start(time_from, time_to, label)
        return jsonify({"job_id": job_id, "label": label, **p.reports.job(job_id)}), 202
    return send_cached(preset_payload(p, preset))


@api_route("/live-status")
def api_live_status():
    """Where a live-only tenant's feed stands. The pages ask this often and fetch a report only when its
    version changes, so a quiet fleet costs a few bytes."""
    live = current_portal().reports.live
    if not live:
        return jsonify({"error": "This portal is not live"}), 404
    return jsonify(live.status())


@api_route("/reviews")
def api_reviews():
    """Review verdicts in a time window: [vehicle_id, type, time_unix, verdict] each."""
    p = current_portal()
    try:
        time_from, time_to = int(request.args["from_unix"]), int(request.args["to_unix"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Send from_unix and to_unix"}), 400
    items = [[k[0], k[1], k[2], verdict] for k, verdict in p.reports.reviews().items() if time_from <= k[2] < time_to]
    return jsonify({"reviews": items, "problem": p.reports.reviews_error})


@api_route("/dashboard")
def api_dashboard():
    """Cards and chart data for one shortcut period, added up on the server."""
    p = current_portal()
    preset = request.args.get("preset", "7D").upper()
    try:
        period_window(p, preset)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    try:
        entry = dashboard_payload(p, preset)
    except Exception as e:
        return jsonify({"error": user_error(e, "Could not load the dashboard. Please try again shortly.")}), 500
    return send_cached(entry)


# Which vehicles are reporting right now, for the SOS dashboard's fleet cards and its Reporting Fleet by
# Region chart. Reporting means the last message is at most 30 minutes old: the same line the vehicles
# table draws between OFFLINE and the other states (parse_raw_wialon_items). Read live from Wialon, so it
# sits outside the cached dashboard payload, and kept for a minute since the page asks every 30 s.
REPORTING_WINDOW_SEC = 1800
FLEET_STATUS_TTL_SEC = 60
_FLEET_STATUS = {}                 # tenant key -> (read at, payload)
_FLEET_STATUS_LOCK = threading.Lock()


def fleet_status_payload(p):
    with _FLEET_STATUS_LOCK:
        held = _FLEET_STATUS.get(p.tenant.key)
        if held and time.time() - held[0] < FLEET_STATUS_TTL_SEC:
            return held[1]
        data = wialon_call(p, "core/search_items", {
            "spec": {"itemsType": "avl_unit", "propName": "sys_name", "propValueMask": "*", "sortType": "sys_name"},
            "force": 1, "flags": 1 | 1024, "from": 0, "to": 0})      # base + last message
        if not isinstance(data, dict) or "items" not in data:
            if held:
                return held[1]       # a failed read keeps the last good one rather than blank the cards
            raise RuntimeError(f"Wialon did not answer the fleet read: {data}")
        now = int(time.time())
        where = p.reports.vehicle_regions()
        try:
            drivers = fetch_live_drivers_from_wialon(p) or {}
        except Exception:
            drivers = {}
        by_region = {}
        reporting = 0
        for item in data["items"]:
            lmsg = item.get("lmsg") if isinstance(item.get("lmsg"), dict) else {}
            t = (lmsg.get("pos") or {}).get("t") or lmsg.get("t") or 0
            ok = bool(t) and now - t <= REPORTING_WINDOW_SEC
            reporting += ok
            region = (where.get(item.get("id")) or {}).get("region") or regions.UNASSIGNED
            row = by_region.setdefault(region, {"region": region, "total": 0, "reporting": 0, "not_reporting": 0,
                                                "vehicles": []})
            row["total"] += 1
            row["reporting" if ok else "not_reporting"] += 1
            uid = item.get("id")
            row["vehicles"].append({
                "vehicle_id": uid, "vehicle": item.get("nm") or f"Vehicle {uid}",
                "driver": drivers.get(int(uid)) if uid else None,
                "reporting": ok, "last_unix": t or None,
                "last": datetime.fromtimestamp(t, fleet_violations.PKT).strftime("%Y-%m-%d %H:%M:%S") if t else None,
            })
        for row in by_region.values():
            # not reporting first, the longest silent at the top; then reporting, the most recent first
            row["vehicles"].sort(key=lambda v: (v["reporting"],
                                                -(v["last_unix"] or 0) if v["reporting"] else (v["last_unix"] or 0),
                                                v["vehicle"]))
        total = len(data["items"])
        payload = {
            "total": total, "reporting": reporting, "not_reporting": total - reporting,
            "window_min": REPORTING_WINDOW_SEC // 60,
            "read_at": datetime.fromtimestamp(now, fleet_violations.PKT).strftime("%Y-%m-%d %H:%M:%S"),
            "by_region": sorted(by_region.values(),
                                key=lambda r: (r["region"] == regions.UNASSIGNED, -r["total"], r["region"])),
        }
        _FLEET_STATUS[p.tenant.key] = (time.time(), payload)
        return payload


@api_route("/fleet-status")
def api_fleet_status():
    """Total fleet, reporting and not reporting vehicles, overall and by depot region."""
    try:
        return jsonify(fleet_status_payload(current_portal()))
    except Exception as e:
        return jsonify({"error": user_error(e, "Could not read the fleet. Please try again shortly.")}), 502


# The dashboard's charts are counts; this is the one view that needs the violations behind a count, so
# it is fetched only when someone opens a type rather than shipped with every dashboard load.
TYPE_VIOLATIONS_MAX = 1000


def type_violations_payload(p, preset, vtype):
    time_from, time_to, label = period_window(p, preset)
    rep = p.reports.build_report(time_from, time_to, label)
    # verdicts are shown per row, so the review fingerprint has to be part of the cache version
    version = (report_version(rep), p.reports.reviews_fingerprint(), vtype, TYPE_VIOLATIONS_MAX)

    def build():
        payload = report_payload(p, rep)
        rows = [v for item in payload["vehicles"] for v in item["violations"] if v["type"] == vtype]
        rows.sort(key=lambda v: v["time_unix"])
        shown = rows[-TYPE_VIOLATIONS_MAX:]   # the newest ones when capped, still oldest first
        return {
            "type": vtype,
            "type_label": p.tenant.type_labels.get(vtype, vtype),
            "preset": preset,
            "period": {"label": label, "from": payload["from"], "to": payload["to"]},
            "total": len(rows),
            "shown": len(shown),
            "truncated": len(rows) > len(shown),
            # only what the list draws, so a busy type stays a small response
            "violations": [{
                "time": v.get("time"),
                "time_unix": v.get("time_unix"),
                "vehicle": v.get("vehicle"),
                "vehicle_id": v.get("vehicle_id"),
                "driver": v.get("driver") or "Unassigned",
                "verdict": v.get("verdict"),
                "location": v.get("location") or v.get("address") or "",
                "speed_kmh": v.get("speed_kmh"),
                "continuous_drive_minutes": v.get("continuous_drive_minutes"),
                "seatbelt": (v.get("telemetry") or {}).get("seatbelt"),
            } for v in shown],
        }
    return cached_json(p, f"type-violations:{vtype}", preset, version, build)


def vehicle_violations_payload(p, preset, vehicle_id):
    time_from, time_to, label = period_window(p, preset)
    rep = p.reports.build_report(time_from, time_to, label)
    version = (report_version(rep), p.reports.reviews_fingerprint(), vehicle_id)

    def build():
        payload = report_payload(p, rep)
        item = next((i for i in payload["vehicles"] if int(i["id"]) == vehicle_id), None)
        rows = sorted(item["violations"] if item else [], key=lambda v: v["time_unix"])
        return {
            "vehicle_id": vehicle_id,
            "vehicle": (item or {}).get("vehicle"),
            "preset": preset,
            "period": {"label": label, "from": payload["from"], "to": payload["to"]},
            "total": len(rows),
            "violations": rows,
        }
    return cached_json(p, f"vehicle-violations:{vehicle_id}", preset, version, build)


@api_route("/dashboard/vehicle-violations")
def api_dashboard_vehicle_violations():
    """One vehicle's violations for a period, for the review workbench opened from a dashboard chart."""
    p = current_portal()
    preset = request.args.get("preset", "7D").upper()
    vehicle_id = request.args.get("vehicleId", "").strip()
    try:
        period_window(p, preset)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not vehicle_id.isdigit():
        return jsonify({"error": "vehicleId is required"}), 400
    try:
        entry = vehicle_violations_payload(p, preset, int(vehicle_id))
    except Exception as e:
        return jsonify({"error": user_error(e, "Could not load violations for this vehicle. Please try again shortly.")}), 500
    return send_cached(entry)


@api_route("/dashboard/type-violations")
def api_dashboard_type_violations():
    """The individual violations behind one bar of the dashboard's Genuine vs False chart."""
    p = current_portal()
    preset = request.args.get("preset", "7D").upper()
    vtype = request.args.get("type", "").strip().upper()
    try:
        period_window(p, preset)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if vtype not in p.tenant.type_keys:
        return jsonify({"error": f"Unknown violation type {vtype}"}), 400
    try:
        entry = type_violations_payload(p, preset, vtype)
    except Exception as e:
        return jsonify({"error": user_error(e, "Could not load these violations. Please try again shortly.")}), 500
    return send_cached(entry)


@api_route("/review", methods=["POST"])
def api_review():
    """Mark one violation Genuine or False (verdict null clears it back to pending)."""
    p = current_portal()
    data = request.get_json() or {}
    try:
        key = (int(data["vehicle_id"]), str(data["type"]), int(data["time_unix"]))
    except (KeyError, TypeError, ValueError):
        return jsonify({"status": "error", "message": "Send vehicle_id, type and time_unix"}), 400
    if key[1] not in p.tenant.type_keys:
        return jsonify({"status": "error", "message": f"Unknown violation type {key[1]}"}), 400
    verdict = data.get("verdict")
    verdict = str(verdict).upper() if verdict else None
    if verdict not in (None,) + violation_store.VERDICTS:
        return jsonify({"status": "error", "message": "verdict must be GENUINE, FALSE or null"}), 400
    try:
        p.reports.set_review(key, verdict)
    except Exception as e:
        problem = p.reports.store.reviews_problem() if p.reports.store else None
        print(f"[Review] {problem or 'the reviews table answers'}")
        return jsonify({"status": "error", "message": user_error(e, "The review could not be saved. Please try again shortly.")}), 502
    return jsonify({"status": "success", "verdict": verdict})


# --------------------------------------------------------------------------- genuine violations API
# Every violation marked Genuine, for systems outside the portal (genuine_api.py). Unilever only for now.

def _genuine_api(build):
    p = current_portal()
    try:
        return jsonify(build(p))
    except genuine_api.ApiError as e:
        return jsonify({"error": e.message}), e.status
    except Exception as e:
        print(f"[Genuine API] {request.path}: {e}")
        return jsonify({"error": "Could not read genuine violations"}), 500


@api_route("/v1/genuine-violations", unilever_only=True)
def api_v1_genuine_violations():
    return _genuine_api(lambda p: genuine_api.list_payload(p.reports, p.tenant, request.args))


@api_route("/v1/genuine-violations/summary", unilever_only=True)
def api_v1_genuine_summary():
    return _genuine_api(lambda p: genuine_api.summary_payload(p.reports, p.tenant, request.args))


@api_route("/v1/genuine-violations/<int:vehicle_id>/<vtype>/<int:time_unix>", unilever_only=True)
def api_v1_genuine_violation(vehicle_id, vtype, time_unix):
    return _genuine_api(lambda p: genuine_api.one_payload(p.reports, p.tenant, vehicle_id, vtype, time_unix))


@api_route("/archive/status")
def api_archive_status():
    """Where the nightly archive stands: tables found, days stored, and any calculation running."""
    status = current_portal().reports.archive_status()
    for key in ("problems", "read_error", "last_error"):      # they name tables and settings: log only
        if status.get(key):
            print(f"[Archive] {key}: {status[key]}")
            status[key] = "See the server log."
    return jsonify(status)


@api_route("/report/<report_id>")
def api_report(report_id):
    p = current_portal()
    rep = p.reports.report(report_id)
    if not rep:
        return jsonify({"error": "That report is no longer in memory. Build it again."}), 404
    return jsonify(report_payload(p, rep))


@api_route("/vehicles-list")
def api_vehicles_list():
    """Returns sorted list of all fleet units for the selector dropdown."""
    vehicles = fetch_live_vehicles_from_wialon(current_portal())
    units = [{"id": v["id"], "name": v["vehicle"], "driver": v["driver"]} for v in vehicles]
    units.sort(key=lambda u: u["name"])
    return jsonify({"units": units, "total": len(units)})

@api_route("/config", methods=["GET", "POST"])
def api_config():
    p = current_portal()
    if request.method == "POST":
        if "FATIGUE_DRIVING" not in p.tenant.type_keys:
            return jsonify({"status": "error", "message": f"{p.tenant.label} has no fatigue limits to change"}), 400
        payload = request.json or {}
        invalid = [k for k in fatigue_engine.DEFAULT_CONFIG if k in payload and isinstance(fatigue_engine.DEFAULT_CONFIG[k], str)
                   and not fatigue_engine.is_valid_hhmm(payload[k])]
        if invalid:
            return jsonify({"status": "error", "message": f"Use HH:MM (for example 02:30) for: {', '.join(invalid)}"}), 400
        fatigue_engine.save_compliance_config({**p.config(), **payload}, p.tenant.config_path)
        p.inspections.clear()
        p.reports.clear_cache()      # locally cached days were calculated with the old limits
        p.reports.limits_changed()   # recalculate the archived days with the new ones, in the background
        return jsonify({"status": "success", "config": payload})

    return jsonify(p.config())


# --------------------------------------------------------------------------- pages
# Every Wialon portal is the same page. Unilever's is served as written; another tenant's is the same
# page pointed at its own routes (/api/sos/..., /sos/dashboard) and naming its own fleet.
_PAGE_CACHE = {}


def tenant_page(name, html, tenant):
    """html with its URLs and fleet name moved over to tenant. Raises if a Unilever /api URL survives, so
    a page can never quietly call another tenant's routes."""
    key = (name, tenant.key)
    if tenant is tenants.UNILEVER:
        if key not in _PAGE_CACHE:
            _PAGE_CACHE[key] = theme.for_client(html, unilever=True)
        return _PAGE_CACHE[key]
    if key not in _PAGE_CACHE:
        out = theme.for_client(html, unilever=False)
        for quote in ("`", "'", '"'):
            out = out.replace(quote + "/api/", quote + tenant.api + "/")
            out = out.replace(quote + "/dashboard?", quote + tenant.dashboard + "?")
            out = out.replace(quote + "/?preset=", quote + tenant.home + "?preset=")
        out = out.replace("Unilever fleet", f"{tenant.label} fleet")
        if not tenant.seatbelt_sensor:
            # no seat belt sensors in this fleet: every Seatbelt column is left out (review_modal.py)
            flag = "const HAS_SEATBELT = true;"
            if flag not in out:
                raise RuntimeError(f"{name}: no HAS_SEATBELT flag to switch off for {tenant.label}")
            out = out.replace(flag, "const HAS_SEATBELT = false;")
        if "FATIGUE_DRIVING" not in tenant.type_keys:
            flag = "const HAS_FATIGUE = true;"
            if flag not in out:
                raise RuntimeError(f"{name}: no HAS_FATIGUE flag to switch off for {tenant.label}")
            out = out.replace(flag, "const HAS_FATIGUE = false;")
        if tenant.live_only:
            flag = "const LIVE_ONLY = false;"
            if flag not in out:
                raise RuntimeError(f"{name}: no LIVE_ONLY flag to switch on for {tenant.label}")
            out = out.replace(flag, "const LIVE_ONLY = true;")
        leftover = re.findall(r"""[`'"]/api/(?!%s/)""" % re.escape(tenant.api[len("/api/"):]), out)
        if leftover:
            raise RuntimeError(f"{name}: {len(leftover)} URL(s) still point at /api/ for {tenant.label}")
        _PAGE_CACHE[key] = out
    return _PAGE_CACHE[key]

PORTAL_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Vehicle Operations & Compliance Portal</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="/auth.js"></script>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
  <!-- Leaflet: the violation map drawer -->
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
  <script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
""" + theme.FAVICON_SHIELD + theme.THEME_HEAD + theme.skin() + """  <style>
    /* Page layout, as on FFC: navbar on top, then KPI row, filter row and the table panel; the whole page
       scrolls (no inner scrollbars) and the table headers stick just under the navbar */
    .app-shell { min-height: 100vh; min-height: 100dvh; }
    .app-main { display: grid; gap: 1rem; padding: 1.125rem 1.75rem 1.75rem; width: 100%; max-width: 120rem; margin: 0 auto; box-sizing: border-box; }
    .panel { position: relative; scroll-margin-top: calc(var(--nav-h, 0px) + 1rem); }
    .view { grid-template-rows: auto auto auto; }

    /* Inspection sub-tabs: the active one is a solid rust pill with white text, the idle one charcoal
       on the card. The label is one span, so the flex gap only separates icon, label and count. */
    .subtab { display: inline-flex; align-items: center; gap: 0.5rem; padding: 0.375rem 0.75rem; border-radius: 0.5rem;
              font-size: 14px; font-weight: 700; color: var(--ink2); border: 1px solid transparent; transition: all 150ms ease; }
    .subtab:hover { color: var(--ink); background: var(--rail); }
    .subtab.on { color: #FFFFFF; background: var(--brand); border-color: var(--brand-deep); box-shadow: 0 2px 8px rgba(var(--brand-rgb), 0.30); }
    .subtab .scope { font-family: ui-monospace, monospace; font-weight: 600; opacity: 0.8; }
    .subtab .count { font-family: ui-monospace, monospace; font-size: 12px; font-weight: 700; line-height: 1;
                     padding: 0.2rem 0.45rem; border-radius: 999px; background: var(--rail); color: var(--ink2); border: 1px solid var(--edge); }
    .subtab.on .count { background: rgba(255, 255, 255, 0.18); color: #FFFFFF; border-color: rgba(255, 255, 255, 0.30); }

    /* Footer strip under the inspection tables: what the stream or list is showing, as small chips */
    .window-chip { display: inline-flex; align-items: center; gap: 0.35rem; padding: 0.15rem 0.55rem; border-radius: 999px;
                   background: var(--card); border: 1px solid var(--edge); color: var(--ink2); font-family: ui-monospace, monospace;
                   font-size: 12px; font-weight: 600; white-space: nowrap; }
    .window-chip i { font-size: 10px; color: var(--accent); }


    /* Violation map drawer: slides in from the right and leaves the inspection table usable beside it */
    #map-drawer.open { transform: none; }
    #map-drawer-map { position: relative; z-index: 0; min-height: 14rem; background: var(--rail); }
    .loc-link { display: inline-flex; align-items: center; gap: 0.35rem; max-width: 100%; padding: 0.2rem 0.5rem;
                border-radius: 0.5rem; border: 1px solid transparent; color: var(--ink); font-weight: 500; transition: all 150ms ease; }
    .loc-link:hover, .loc-link.on { border-color: var(--accent); background: var(--card); color: var(--accent-deep); }
    .loc-link i { color: var(--accent-deep); font-size: 11px; }
    .verdict-btn { flex: 1; display: inline-flex; align-items: center; justify-content: center; gap: 0.5rem; padding: 0.6rem 0.75rem;
                   border-radius: 0.75rem; border: 1px solid var(--edge2); background: var(--card); color: var(--ink2);
                   font-size: 14px; font-weight: 700; transition: all 150ms ease; }
    .verdict-btn:disabled { opacity: 0.6; cursor: wait; }
    .verdict-btn.genuine:hover, .verdict-btn.genuine.on { border-color: var(--ok); background: var(--ok-soft); color: var(--ok-deep); }
    .verdict-btn.false:hover, .verdict-btn.false.on { border-color: var(--danger); background: var(--danger-soft); color: var(--danger); }
    .verdict-btn.on { box-shadow: inset 0 0 0 1px currentColor; }
""" + review_modal.STYLES + date_picker.STYLES + """  </style>
</head>
<body class="text-ink">
""" + review_modal.MARKUP + """

  <!-- VIOLATION MAP DRAWER (opened from a Violation Location cell in the inspection table) -->
  <aside id="map-drawer" aria-hidden="true" class="fixed inset-y-0 right-0 z-50 w-full sm:w-[30rem] bg-card border-l border-edge shadow-2xl transform translate-x-full transition-transform duration-300 ease-in-out grid grid-rows-[auto_minmax(0,1fr)_auto]">
    <div class="p-4 border-b border-edge flex items-center justify-between gap-3 bg-rail">
      <div class="flex items-center gap-2.5 min-w-0">
        <div class="w-8 h-8 shrink-0 rounded-lg bg-rail border border-accent/40 flex items-center justify-center text-accent-deep">
          <i class="fa-solid fa-map-location-dot text-sm"></i>
        </div>
        <div class="min-w-0">
          <h2 class="text-sm font-bold text-ink">Violation Location</h2>
          <p id="map-drawer-sub" class="text-[11px] text-ink2 truncate"></p>
        </div>
      </div>
      <button onclick="closeMapDrawer()" title="Close (Esc)" class="w-8 h-8 shrink-0 rounded-lg text-ink2 hover:text-ink hover:bg-head transition flex items-center justify-center">
        <i class="fa-solid fa-xmark"></i>
      </button>
    </div>
    <div class="relative min-h-0 grid">
      <div id="map-drawer-map"></div>
      <div id="map-drawer-nomap" class="hidden absolute inset-0 flex-col items-center justify-center gap-2 text-center text-ink2 text-sm p-6 bg-rail">
        <i class="fa-solid fa-location-crosshairs text-2xl text-ink3"></i>
        <span id="map-drawer-nomap-text">No GPS position was recorded with this violation.</span>
      </div>
    </div>
    <div class="border-t border-edge overflow-auto max-h-[55vh]">
      <dl id="map-drawer-facts" class="px-4 py-3 grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-2 text-sm"></dl>
""" + theme.client_block("""      <div class="px-4 pb-4 pt-1">
        <div class="flex items-center justify-between mb-2">
          <span class="text-xs font-bold uppercase tracking-wider text-ink2">Review</span>
          <span id="map-drawer-verdict"></span>
        </div>
        <div class="flex gap-2">
          <button id="map-drawer-genuine" onclick="setDrawerVerdict('GENUINE')" class="verdict-btn genuine"><i class="fa-solid fa-circle-check"></i>Genuine</button>
          <button id="map-drawer-false" onclick="setDrawerVerdict('FALSE')" class="verdict-btn false"><i class="fa-solid fa-circle-xmark"></i>False</button>
        </div>
        <p class="text-[11px] text-ink3 mt-2">Click the verdict it already has to put it back to pending.</p>
      </div>
""") + """    </div>
  </aside>

  <!-- COLLAPSIBLE LEFT DRAWER (CONFIGURATIONS) -->
  <div id="config-backdrop" onclick="toggleConfigDrawer(false)" class="fixed inset-0 bg-slate/40 backdrop-blur-sm z-50 transition-opacity duration-300 opacity-0 pointer-events-none"></div>

  <aside id="config-drawer" class="fixed inset-y-0 left-0 z-50 w-80 sm:w-96 bg-card border-r border-edge shadow-2xl transform -translate-x-full transition-transform duration-300 ease-in-out flex flex-col">
    <div class="p-4 border-b border-edge flex items-center justify-between bg-rail">
      <div class="flex items-center gap-2.5">
        <div class="w-8 h-8 rounded-lg bg-rail border border-accent/40 flex items-center justify-center text-accent-deep">
          <i class="fa-solid fa-sliders text-sm"></i>
        </div>
        <div>
          <h2 class="text-sm font-bold text-ink">Compliance Standards</h2>
          <p class="text-[11px] text-ink2">Configurable Work-Rest Rules</p>
        </div>
      </div>
      <button onclick="toggleConfigDrawer(false)" class="w-8 h-8 rounded-lg bg-rail hover:bg-head text-ink2 hover:text-ink flex items-center justify-center transition border border-edge" title="Close">
        <i class="fa-solid fa-xmark text-sm"></i>
      </button>
    </div>

    <div class="p-5 flex-1 overflow-y-auto space-y-4 text-xs">
      <div class="ft-config bg-rail border border-edge rounded-xl p-3.5 text-ink2 leading-relaxed text-[11px] flex items-start gap-2">
        <i class="fa-solid fa-circle-info text-accent-deep mt-0.5 flex-shrink-0"></i>
        <span>All durations are HH:MM. Fatigue Driving is recalculated for the whole fleet as soon as you save.</span>
      </div>

      <form id="lafarge-config-form" onsubmit="saveLafargeConfig(event)" class="ft-config space-y-3.5">
        <div class="text-[11px] uppercase tracking-wider text-accent-deep font-bold pt-1">Fatigue Driving</div>
        <div class="space-y-1">
          <div class="flex items-center justify-between gap-3">
            <span class="text-ink2 font-medium">Max Continuous Drive (Day):</span>
            <input type="text" id="cfg-max-drive-day" value="02:30" placeholder="02:30" class="w-24 bg-rail border border-edge rounded-lg px-2.5 py-1 text-center font-mono font-bold text-ink focus:outline-none focus:border-accent focus:ring-1 focus:ring-accent/50">
          </div>
          <span class="text-[11px] text-ink2 block leading-snug">Driving time without a reset stop that triggers the break requirement (06:00-22:00 PKT)</span>
        </div>
        <div class="space-y-1">
          <div class="flex items-center justify-between gap-3">
            <span class="text-ink2 font-medium">Max Continuous Drive (Night):</span>
            <input type="text" id="cfg-max-drive-night" value="02:00" placeholder="02:00" class="w-24 bg-rail border border-edge rounded-lg px-2.5 py-1 text-center font-mono font-bold text-ink focus:outline-none focus:border-accent focus:ring-1 focus:ring-accent/50">
          </div>
          <span class="text-[11px] text-ink2 block leading-snug">Same limit between 22:00 and 06:00 PKT</span>
        </div>
        <div class="space-y-1">
          <div class="flex items-center justify-between gap-3">
            <span class="text-ink2 font-medium">Stop That Resets Driving Timer:</span>
            <input type="text" id="cfg-min-reset-stop" value="00:05" placeholder="00:05" class="w-24 bg-rail border border-edge rounded-lg px-2.5 py-1 text-center font-mono font-bold text-ink focus:outline-none focus:border-accent focus:ring-1 focus:ring-accent/50">
          </div>
          <span class="text-[11px] text-ink2 block leading-snug">A stop (under 5 km/h or ignition off) at least this long sets the driving timer back to zero. Shorter stops do not.</span>
        </div>
        <div class="space-y-1">
          <div class="flex items-center justify-between gap-3">
            <span class="text-ink2 font-medium">Required Break After Limit (Day):</span>
            <input type="text" id="cfg-min-break-day" value="00:15" placeholder="00:15" class="w-24 bg-rail border border-edge rounded-lg px-2.5 py-1 text-center font-mono font-bold text-ink focus:outline-none focus:border-accent focus:ring-1 focus:ring-accent/50">
          </div>
          <span class="text-[11px] text-ink2 block leading-snug">Once the limit is reached the driver must stop this long; driving on sooner is a violation</span>
        </div>
        <div class="space-y-1">
          <div class="flex items-center justify-between gap-3">
            <span class="text-ink2 font-medium">Required Break After Limit (Night):</span>
            <input type="text" id="cfg-min-break-night" value="00:15" placeholder="00:15" class="w-24 bg-rail border border-edge rounded-lg px-2.5 py-1 text-center font-mono font-bold text-ink focus:outline-none focus:border-accent focus:ring-1 focus:ring-accent/50">
          </div>
          <span class="text-[11px] text-ink2 block leading-snug">Same break requirement between 22:00 and 06:00 PKT</span>
        </div>
        <div class="pt-4">
          <button type="submit" class="w-full py-2.5 px-4 rounded-xl text-xs font-extrabold bg-brand hover:bg-brand-deep text-ice shadow-md shadow-brand/30 border border-brand-deep transition flex items-center justify-center gap-2">
            <i class="fa-solid fa-floppy-disk"></i>
            <span>Save Configuration</span>
          </button>
        </div>
      </form>
      <div class="pt-2">
        <div class="text-[11px] uppercase tracking-wider text-ink2 font-bold pb-2">""" + theme.client_block("Wialon alert limits", "Alert limits") + """</div>
        <div id="wialon-limits" class="space-y-2 text-xs text-ink2">Loading...</div>
        """ + theme.client_block('<p class="text-[11px] text-ink2 leading-snug pt-2">These six alerts are recorded by Wialon itself, so their limits live in the Wialon notifications. The portal reads them here but cannot change them.</p>') + """
      </div>
    </div>
  </aside>


  <div class="app-shell side-shell">

    <!-- SIDE MENU (theme.side_menu): pages, the report's actions, Sign out -->
    """ + theme.side_menu(theme.client_block(theme.UNILEVER_BRAND, theme.nav_brand("Unilever fleet")), """
      <div class="side-label">Pages</div>
      <span class="ffc-link active" title="Violation reports · all times PKT (UTC+5)"><i class="fa-solid fa-table-list"></i><span class="side-text">Violations</span></span>
      <button onclick="openDashboard()" title="Dashboard: charts and headline figures for this period" class="ffc-link"><i class="fa-solid fa-chart-column"></i><span class="side-text">Dashboard</span></button>
      <button onclick="toggleConfigDrawer(true)" title="Configurations" class="ffc-link"><i class="fa-solid fa-sliders"></i><span class="side-text">Configurations</span></button>
      <div class="side-label">Actions</div>
      <button onclick="exportFleetToExcel()" title="Export: formatted Excel workbook of every violation in this report" class="ffc-link"><i class="fa-solid fa-file-excel"></i><span class="side-text">Export</span></button>
      """ + theme.client_block("""<button onclick="openReviewModal()" title="Review: mark violations Genuine or False across the whole fleet" class="ffc-btn">
        <i class="fa-solid fa-gavel"></i><span class="side-text">Review</span>
        <span id="review-pending-badge" class="hidden ml-auto px-1.5 py-0.5 rounded-full bg-card text-brand-deep text-[10px] font-extrabold font-mono">0</span>
      </button>"""), """<button onclick="portalSignOut()" title="Sign out" class="ffc-btn dark"><i class="fa-solid fa-right-from-bracket"></i><span class="side-text">Sign out</span></button>""") + theme.SIDE_RAIL + """

    <div class="app-body">
    <main class="app-main">

      <!-- KPI SUMMARY STRIP -->
      <!-- Each tile is one solid colour chosen for what it counts - steel blue for the fleet, amber for
           units at fault, red for violations, charcoal for the period - with a deeper shade of the same
           colour behind the icon so the two halves read as one block -->
      <div class="kpi-strip grid grid-cols-2 md:grid-cols-4 gap-4">
        <div class="bg-info rounded-2xl px-6 py-5 shadow-lg shadow-info/25 flex items-center justify-between gap-3">
          <div class="min-w-0">
            <span class="text-xs uppercase tracking-wider text-ice block font-semibold">Total Fleet</span>
            <strong id="kpi-total-fleet" class="text-4xl font-extrabold text-white font-mono mt-1.5 block leading-none">0</strong>
          </div>
          <div class="w-14 h-14 rounded-2xl bg-info-deep text-ice flex items-center justify-center flex-shrink-0">
            <i class="fa-solid fa-truck text-xl"></i>
          </div>
        </div>
        <div class="bg-warn rounded-2xl px-6 py-5 shadow-lg shadow-warn/25 flex items-center justify-between gap-3">
          <div class="min-w-0">
            <span class="text-xs uppercase tracking-wider text-ice-lt block font-semibold">Violating Units</span>
            <strong id="kpi-violating-vehicles" class="text-4xl font-extrabold text-white font-mono mt-1.5 block leading-none">0</strong>
          </div>
          <div class="w-14 h-14 rounded-2xl bg-warn-deep text-ice-lt flex items-center justify-center flex-shrink-0">
            <i class="fa-solid fa-triangle-exclamation text-xl"></i>
          </div>
        </div>
        <div class="bg-danger rounded-2xl px-6 py-5 shadow-lg shadow-danger/25 flex items-center justify-between gap-3">
          <div class="min-w-0">
            <span class="text-xs uppercase tracking-wider text-ice block font-semibold">Total Violations</span>
            <strong id="kpi-total-violations" class="text-4xl font-extrabold text-white font-mono mt-1.5 block leading-none">0</strong>
          </div>
          <div class="w-14 h-14 rounded-2xl bg-danger-deep text-ice flex items-center justify-center flex-shrink-0">
            <i class="fa-solid fa-list-check text-xl"></i>
          </div>
        </div>
        <div class="bg-slate rounded-2xl px-6 py-5 shadow-lg shadow-slate/25 flex items-center justify-between gap-3">
          <div class="min-w-0">
            <span id="kpi-scan-title" class="text-xs uppercase tracking-wider text-ice block font-semibold">Report Period (Last 24h)</span>
            <strong id="kpi-scan-status" class="text-lg font-extrabold text-white mt-1.5 block truncate leading-tight font-mono">Starting...</strong>
            <span id="kpi-scan-detail" class="text-xs text-ice font-mono block truncate mt-1">-</span>
          </div>
          <div class="w-14 h-14 rounded-2xl bg-slate-deep text-ice flex items-center justify-center flex-shrink-0">
            <i class="fa-solid fa-satellite-dish text-xl"></i>
          </div>
        </div>
      </div>

      <!-- VIOLATION TYPE BREAKDOWN (click a card to filter the table) -->
      <div id="type-cards" class="flex flex-wrap items-center gap-2"></div>

      <!-- TABLE PANEL (fills the remaining height) -->
      <section class="panel ffc-card">

        <div id="table-loading-bar" class="absolute top-0 inset-x-0 h-1 z-30 hidden overflow-hidden">
          <div class="h-full bg-gradient-to-r from-brand-soft via-brand to-accent animate-pulse w-full"></div>
        </div>

        <!-- VIEW A: VIOLATING VEHICLES -->
        <div id="view-primary" class="view grid">
          <div class="px-5 py-3 bg-rail flex flex-wrap items-center justify-between gap-3">
            <div class="flex flex-wrap items-center gap-2.5 flex-1 min-w-[15rem]">
              <div class="relative flex-1 min-w-[12rem] max-w-sm">
                <i class="fa-solid fa-magnifying-glass absolute left-3.5 top-1/2 -translate-y-1/2 text-ink3 text-sm pointer-events-none"></i>
                <input type="text" id="search-input" autocomplete="off" oninput="handleSearchInput(event)" onkeydown="handleSearchKeyDown(event)" placeholder="Search vehicle plate or driver..." class="w-full bg-card border border-edge rounded-xl pl-10 pr-8 py-2.5 text-sm text-ink placeholder-ink3 focus:outline-none focus:border-accent focus:ring-1 focus:ring-accent/50">
                <button id="search-clear-btn" onclick="clearSearchInput()" class="absolute right-2.5 top-1/2 -translate-y-1/2 text-ink3 hover:text-ink text-xs hidden w-4 h-4 flex items-center justify-center rounded-full" title="Clear">
                  <i class="fa-solid fa-xmark"></i>
                </button>
              </div>
              <div id="period-buttons" class="inline-flex p-0.5 bg-card border border-edge rounded-xl" title="Whole days ending yesterday; today is never included">
                <button data-preset="1D" onclick="loadReport('1D')" class="px-3.5 py-1.5 rounded-lg text-sm font-bold transition">1D</button>
                <button data-preset="7D" onclick="loadReport('7D')" class="px-3.5 py-1.5 rounded-lg text-sm font-bold transition">7D</button>
                <button data-preset="15D" onclick="loadReport('15D')" class="px-3.5 py-1.5 rounded-lg text-sm font-bold transition">15D</button>
                <button data-preset="30D" onclick="loadReport('30D')" class="px-3.5 py-1.5 rounded-lg text-sm font-bold transition">30D</button>
              </div>
              <div id="range-picker" class="shrink-0"></div>
              <select id="status-filter" onchange="changeFilter()" class="bg-card border border-edge rounded-xl px-3 py-2.5 text-sm text-ink focus:outline-none focus:border-accent">
                <option value="ALL" selected>All Violation Types</option>
              </select>
            </div>
            <span id="vehicles-count-label" class="text-sm font-semibold text-ink2">Loading violations...</span>
          </div>

          <div id="table-scroll" class="ffc-fit">
            <table class="ffc-table w-full text-left text-sm table-fixed">
              <thead>
                <tr>
                  <th class="w-[16%] px-4 py-3.5 text-center">Vehicle</th>
                  <th class="w-[22%] px-3 py-3.5 text-center">Driver</th>
                  <th id="violations-heading" class="w-[50%] px-3 py-3.5 text-center">Violations (Last 24h)</th>
                  <th class="w-[12%] px-3 py-3.5 text-center">Action</th>
                </tr>
              </thead>
              <tbody id="vehicles-table-body">
                <tr><td colspan="4" class="p-0 text-center"><div class="glow-loader-wrapper"><div class="glow-loader-container"></div></div></td></tr>
              </tbody>
            </table>
          </div>

          <div class="bg-rail px-5 py-3 flex flex-wrap items-center justify-between gap-3 text-sm font-semibold text-ink2">
            <div class="flex items-center gap-2">
              <span>Rows per page:</span>
              <select id="limit-select" onchange="changeLimit()" class="bg-card border border-edge rounded-lg px-2.5 py-1.5 text-ink text-sm focus:outline-none focus:border-accent">
                <option value="10">10</option>
                <option value="25" selected>25</option>
                <option value="50">50</option>
              </select>
            </div>
            <div class="flex items-center gap-1.5" id="pagination-controls"></div>
          </div>
        </div>

        <!-- VIEW B: VEHICLE INSPECTION -->
        <div id="view-detail" class="view grid hidden bg-card">
          <div class="px-5 py-3.5 bg-rail flex flex-wrap items-center justify-between gap-3">
            <div class="flex items-center gap-3">
              <button onclick="slideBackToPrimary()" class="flex items-center gap-2 px-4 py-2 rounded-xl text-sm font-bold bg-rail hover:bg-head text-ink border border-edge shadow-md transition">
                <i class="fa-solid fa-arrow-left"></i> Back to Violations
              </button>
              <div class="h-4 w-px bg-edge"></div>
              <h2 id="drilldown-title" class="text-base font-bold text-ink flex items-center gap-2"><span>Vehicle Inspection:</span></h2>
            </div>
            <div class="flex items-center gap-2">
              <div class="inline-flex p-0.5 bg-card border border-edge rounded-xl">
                <button id="btn-sub-violations" onclick="setDetailSubView('violations')" class="subtab on">
                  <i class="fa-solid fa-triangle-exclamation"></i><span>Violations</span><span id="detail-violations-count" class="count">0</span>
                </button>
                <button id="btn-sub-timeline" onclick="setDetailSubView('timeline')" class="subtab">
                  <i class="fa-solid fa-chart-line"></i><span>Telemetry Stream <span id="detail-timeline-scope" class="scope">· last 24h</span></span><span id="detail-packets-count" class="count">0</span>
                </button>
              </div>
              <button id="btn-timeline-order" onclick="toggleTimelineOrder()" class="hidden px-3 py-1.5 rounded-xl text-sm font-bold bg-rail border border-edge text-ink2 hover:text-ink hover:border-accent transition items-center gap-1.5"
                data-tip="Switch the stream between oldest first (the drive run read forwards) and newest first">
                <i id="btn-timeline-order-icon" class="fa-solid fa-arrow-down-short-wide text-[10px]"></i>
                <span id="btn-timeline-order-label">Oldest first</span>
              </button>
              <button id="btn-timeline-excel" onclick="exportTelemetryToExcel()" class="hidden px-3 py-1.5 rounded-xl text-sm font-bold bg-rail border border-edge text-ink2 hover:text-ink hover:border-accent transition items-center gap-1.5"
                data-tip="Formatted Excel workbook of this telemetry stream, in the order shown">
                <i class="fa-solid fa-file-excel text-[10px]"></i>
                <span>Export</span>
              </button>
              <button onclick="fetchTelemetryStream(true)" title="Reload the telemetry stream from Wialon" class="px-3 py-1.5 rounded-xl text-sm font-bold bg-rail border border-edge text-ink2 hover:text-ink hover:border-accent transition flex items-center gap-1">
                <i id="btn-inspect-refresh-icon" class="fa-solid fa-arrows-rotate text-[10px]"></i>
                <span>Refresh</span>
              </button>
            </div>
          </div>

          <div>
            <div id="drilldown-violations-section" class="ffc-fit">
              <table class="ffc-table w-full text-left text-sm table-fixed">
                <thead>
                  <tr>
                    <th class="w-[11%] px-3 py-3.5 text-center">Violation Time (PKT)</th>
                    <th class="w-[14%] px-3 py-3.5 text-center">Violation Type</th>
                    <th class="w-[8%] px-2 py-3.5 text-center">Speed</th>
                    <th class="w-[8%] px-2 py-3.5 text-center">Ignition</th>
                    <th class="sb-col w-[9%] px-2 py-3.5 text-center" data-tip="Seat belt state at the violation">Seatbelt</th>
                    <th class="w-[9%] px-2 py-3.5 text-center">Driving Hours</th>
                    <th class="w-[15%] px-3 py-3.5 text-center">Violation Location</th>
                    <th class="w-[13%] px-3 py-3.5 text-center">Details</th>
                    """ + theme.client_block('<th class="w-[13%] px-2 py-3.5 text-center" data-tip="Set from the map drawer (click the Violation Location) or in the Review workbench">Review</th>') + """
                  </tr>
                </thead>
                <tbody id="drilldown-violations-body"></tbody>
              </table>
            </div>

            <div id="drilldown-timeline-section" class="ffc-fit hidden">
              <table class="ffc-table w-full text-left text-sm table-fixed">
                <thead>
                  <tr>
                    <th class="w-[16%] px-3 py-3.5 text-center">Message Time (PKT)</th>
                    <th class="w-[20%] px-2 py-3.5 text-center">Telemetry (Speed / Ign)</th>
                    <th class="sb-col w-[11%] px-2 py-3.5 text-center" data-tip="Seat belt state in this message">Seatbelt</th>
                    <th class="ft-col w-[13%] px-2 py-3.5 text-center" data-tip="The timer that decides Fatigue Driving. On a driving row it is how long the vehicle has driven without a 00:05 reset stop - this is what trips the 02:30 day / 02:00 night limit. On a stopped row it is how long the current stop has lasted, which is what has to reach 00:05 to clear the drive timer.">Drive / Stop Timer</th>
                    <th class="w-[13%] px-2 py-3.5 text-center">State</th>
                    <th class="w-[14%] px-3 py-3.5 text-center">Location</th>
                    <th class="w-[13%] px-2 py-3.5 text-center">Status</th>
                  </tr>
                </thead>
                <tbody id="timeline-table-body" class="font-mono"></tbody>
              </table>
            </div>
          </div>

          <div class="bg-rail px-4 py-2 flex items-center justify-end text-xs font-semibold text-ink2">
            <span id="drilldown-window-tag" class="flex flex-wrap items-center justify-end gap-1.5">24-Hour Evaluation Window</span>
          </div>
        </div>

      </section>
    </main>
    """ + theme.client_block(theme.UNILEVER_FOOTER) + """
    </div>
  </div>

  <script>
    // The page shows one frozen report at a time. Nothing reloads by itself.
    let currentReport = null;
    let currentPreset = '1D';
    let reportJobTimer = null;
    let building = false;
    let currentPage = 1;
    let limitMode = '25';
    let currentLimit = 25;
    let currentSearch = '';
    let currentStatus = 'ALL';
    let detailType = null;           // type the inspected vehicle's list is filtered to (null = all)
    let selectedVehicleId = null;
    let selectedVehicleName = null;
    let isDetailView = false;
    let refitDone = false;
    let selectedViolation = null;    // the violation the telemetry stream is scoped to (null = live last 24h)
    let detailViolations = [];       // the rows currently rendered in the inspection violations table
    let timelineRows = [];           // the stream as fetched, newest first (the engine's own order)
    let timelineOrder = 'asc';       // 'asc' reads the drive run forwards, from its start down to the alert
    let timelineLoadedFor = null;    // window key already in the timeline table, so re-opening it is free

    let VIOLATION_TYPES = [];
    // Each type's hue says what kind of violation it is: reds and amber for speed, plum for fatigue,
    // steel blue for night, and teal / brown / charcoal for the three seat-belt rules. SOS has no
    // seat-belt rules, so its door, vault and panic alarms reuse teal and brown, with rust for panic.
    const TYPE_META = {
      FATIGUE_DRIVING:        { icon: 'fa-hourglass-half', cls: 'bg-plum-soft text-plum border-plum/30',            on: 'bg-plum text-ice border-plum',               ic: 'text-plum' },
      NIGHT_DRIVING:          { icon: 'fa-moon',           cls: 'bg-info-soft text-info border-info/30',            on: 'bg-info text-ice border-info',               ic: 'text-info' },
      OVERSPEED_HIGHWAY:      { icon: 'fa-road',           cls: 'bg-warn-soft text-warn-deep border-warn/35',       on: 'bg-warn text-ice-lt border-warn',            ic: 'text-warn' },
      OVERSPEED_MOTORWAY:     { icon: 'fa-road',           cls: 'bg-danger-soft text-danger-deep border-danger/40', on: 'bg-danger-deep text-ice border-danger-deep', ic: 'text-danger-deep' },
      SEAT_BELT_IGNITION_OFF: { icon: 'fa-user-shield',    cls: 'bg-slate-soft text-slate border-slate/30',         on: 'bg-slate text-ice border-slate',             ic: 'text-slate' },
      SEAT_BELT_DISCONNECTED: { icon: 'fa-user-slash',     cls: 'bg-teal-soft text-teal border-teal/30',            on: 'bg-teal text-ice-lt border-teal',            ic: 'text-teal' },
      DELAY_DRIVER_SEAT_BELT: { icon: 'fa-user-clock',     cls: 'bg-coffee-soft text-coffee border-coffee/30',      on: 'bg-coffee text-ice-lt border-coffee',        ic: 'text-coffee' },
      OVERSPEED:              { icon: 'fa-gauge-high',     cls: 'bg-danger-soft text-danger border-danger/35',      on: 'bg-danger text-ice border-danger',           ic: 'text-danger' },
      DRIVER_DOOR:            { icon: 'fa-door-open',      cls: 'bg-teal-soft text-teal border-teal/30',            on: 'bg-teal text-ice-lt border-teal',            ic: 'text-teal' },
      VAULT_DOOR:             { icon: 'fa-vault',          cls: 'bg-coffee-soft text-coffee border-coffee/30',      on: 'bg-coffee text-ice-lt border-coffee',        ic: 'text-coffee' },
      PANIC:                  { icon: 'fa-bell',           cls: 'bg-brand-soft text-brand border-brand/30',         on: 'bg-brand text-ice border-brand',             ic: 'text-brand' }
    };
    const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    const PRESET_LABELS = { '1D': 'Yesterday', '7D': 'Last 7 days', '15D': 'Last 15 days', '30D': 'Last 30 days', 'LIVE': 'Live today' };
    // currentPreset is a shortcut ('7D') or a custom range of archived days ('2026-10-12~2026-10-18')
    const periodLabel = key => PRESET_LABELS[key] || RangePicker.label(key);
    let rangePicker = null;
    const LOADER_ROW = (cols, text) => `<tr><td colspan="${cols}" class="p-0 text-center"><div class="glow-loader-wrapper"><div class="glow-loader-container"></div></div>${text ? `<p class="text-sm text-ink2 pb-6">${esc(text)}</p>` : ''}</td></tr>`;

    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    // "2026-09-16 23:02:47" -> "16 Sep 23:02"
    function stamp(text, withDate = true) {
      const v = String(text || '');
      const mon = Number(v.slice(5, 7)), day = Number(v.slice(8, 10)), hhmm = v.slice(11, 16);
      if (!mon || !day || hhmm.length !== 5) return text || '-';
      return withDate ? `${day} ${MONTHS[mon - 1]} ${hhmm}` : hhmm;
    }

    function periodText(from, to) {
      const sameDay = String(from || '').slice(0, 10) === String(to || '').slice(0, 10);
      return `${stamp(from)} - ${stamp(to, !sameDay)}`;
    }

    // 150 -> "2h 30m": the continuous drive behind a fatigue violation, read as hours
    function driveHours(mins) {
      const whole = Math.floor(mins / 60), rest = Math.round(mins % 60);
      return whole + 'h ' + String(rest).padStart(2, '0') + 'm';
    }

    function typeLabel(key) {
      const t = VIOLATION_TYPES.find(t => t.key === key);
      return t ? t.label : key;
    }

    // "Night" or "Day": which continuous-drive limit applied when the violation was stamped
    function periodTag(period) {
      if (period !== 'Night' && period !== 'Day') return '';
      const night = period === 'Night';
      const cls = night ? 'bg-info-soft text-info border-info/35' : 'bg-warn-soft text-warn-deep border-warn/40';
      const icon = night ? 'fa-moon' : 'fa-sun';
      return `<span class="ml-1.5 px-1.5 py-0.5 rounded border text-[10px] font-bold align-middle ${cls}"><i class="fa-solid ${icon} mr-1 text-[9px]"></i>${period}</span>`;
    }

    function typeBadge(key, count) {
      const meta = TYPE_META[key] || { icon: 'fa-triangle-exclamation', cls: 'bg-slate-soft text-slate border-slate/30' };
      const suffix = count > 1 ? ` ×${count}` : '';
      return `<span class="px-2.5 py-1 rounded-full text-xs font-bold border ${meta.cls} inline-flex items-center gap-1.5 max-w-full" data-tip="${esc(typeLabel(key))}"><i class="fa-solid ${meta.icon} text-[11px]"></i><span class="truncate">${esc(typeLabel(key))}${suffix}</span></span>`;
    }

    // A small reading: tinted in its own hue when it is "on" (moving, ignition on), plain grey when not
    const CHIP_TONES = { warn: 'bg-warn-soft text-warn-deep border border-warn/40', ok: 'bg-ok-soft text-ok-deep border border-ok/40' };
    const chip = (on, text, tone) => `<span class="inline-flex items-center px-2 py-0.5 rounded font-mono font-semibold text-xs ${on ? CHIP_TONES[tone] : 'bg-rail text-ink3 border border-edge'}">${text}</span>`;

    // The violation's own speed (what Wialon recorded with the alert, or the speed at the fatigue mark),
    // else the telemetry message recorded at the violation: the same speed the dashboard uses
    function speedCell(v) {
      const tel = v.telemetry;
      const speed = v.speed_kmh != null ? v.speed_kmh : (tel ? tel.speed_kmh : null);
      if (speed == null) return '<span class="text-ink3">-</span>';
      const source = v.speed_kmh != null ? 'Speed recorded with the violation' : `Telemetry message at ${tel.time} PKT`;
      return `<span data-tip="${esc(source)}">${chip(speed > 0, `<i class="fa-solid fa-gauge-high text-[9px] mr-1"></i>${speed} km/h`, 'warn')}</span>`;
    }

    // Ignition from the telemetry message recorded at the violation
    function ignitionCell(v) {
      const tel = v.telemetry;
      if (!tel || tel.ignition == null) {
        return '<span class="text-ink3 text-xs" data-tip="No telemetry message within 10 minutes before this violation">-</span>';
      }
      const on = tel.ignition === 1;
      return `<span data-tip="Telemetry message at ${esc(tel.time)} PKT">${chip(on, on ? 'ON' : 'OFF', 'ok')}</span>`;
    }

    // One styled tooltip for anything carrying data-tip
    const tipEl = document.createElement('div');
    tipEl.className = 'tip';
    let tipTarget = null;

    function positionTip(e) {
      const pad = 16;
      const box = tipEl.getBoundingClientRect();
      let x = e.clientX + pad;
      let y = e.clientY + pad;
      if (x + box.width > window.innerWidth - 8) x = Math.max(8, e.clientX - box.width - pad);
      if (y + box.height > window.innerHeight - 8) y = Math.max(8, e.clientY - box.height - pad);
      tipEl.style.left = `${x}px`;
      tipEl.style.top = `${y}px`;
    }

    function setupTooltips() {
      document.body.appendChild(tipEl);
      document.addEventListener('mouseover', e => {
        const el = e.target.closest('[data-tip]');
        if (!el || !el.dataset.tip) return;
        tipTarget = el;
        tipEl.textContent = el.dataset.tip;
        tipEl.classList.add('show');
        positionTip(e);
      });
      document.addEventListener('mousemove', e => { if (tipTarget) positionTip(e); });
      document.addEventListener('mouseout', e => {
        if (tipTarget && !tipTarget.contains(e.relatedTarget)) {
          tipTarget = null;
          tipEl.classList.remove('show');
        }
      });
      document.addEventListener('scroll', () => { tipTarget = null; tipEl.classList.remove('show'); }, true);
    }

    function detailsText(v) {
      const text = String(v.details || '').trimStart();
      const plate = String(v.vehicle || '');
      if (!plate || v.text_names_other_unit || !text.toLowerCase().startsWith(plate.toLowerCase())) return text;
      let rest = text.slice(plate.length);
      while (rest.length && (rest[0] === ' ' || rest[0] === '-' || rest[0] === ':')) rest = rest.slice(1);
      return rest || text;
    }

    // Messages use FFC's notifications (theme.py notify): type is success, info or critical (an error)
    function showToast(title, msg, type = "info") {
      window.notify(type, title, msg);
    }

    function toggleConfigDrawer(open) {
      const drawer = document.getElementById('config-drawer');
      const backdrop = document.getElementById('config-backdrop');
      if (!drawer || !backdrop) return;
      const shouldOpen = (open !== undefined) ? open : drawer.classList.contains('-translate-x-full');
      if (shouldOpen) {
        drawer.classList.remove('-translate-x-full');
        backdrop.classList.remove('opacity-0', 'pointer-events-none');
        backdrop.classList.add('opacity-100');
        loadLafargeConfig();
        loadWialonLimits();
      } else {
        drawer.classList.add('-translate-x-full');
        backdrop.classList.add('opacity-0', 'pointer-events-none');
        backdrop.classList.remove('opacity-100');
      }
    }

    // ---------------------------------------------------------------- building a report
    function setPeriodButtons() {
      document.querySelectorAll('[data-preset]').forEach(btn => {
        const active = btn.dataset.preset === currentPreset;
        btn.className = `px-3.5 py-1.5 rounded-lg text-sm font-bold transition ${active ? 'bg-brand text-ice shadow-sm border border-brand' : 'text-ink2 hover:text-ink'}`;
      });
      if (rangePicker) rangePicker.set(RangePicker.parse(currentPreset));
    }

    function showBuilding(step) {
      const statusEl = document.getElementById('kpi-scan-status');
      const detailEl = document.getElementById('kpi-scan-detail');
      const titleEl = document.getElementById('kpi-scan-title');
      if (titleEl) titleEl.innerText = `Loading ${periodLabel(currentPreset) || 'report'}`;
      if (statusEl) { statusEl.innerText = 'Working...'; statusEl.dataset.tip = ''; }
      if (detailEl) detailEl.innerText = step || '';
      const tbody = document.getElementById('vehicles-table-body');
      if (tbody && !isDetailView) tbody.innerHTML = LOADER_ROW(4, step || 'Building report...');
      const label = document.getElementById('vehicles-count-label');
      if (label) label.innerText = 'Building report...';
    }

    // Reports are frozen for the day, so each shortcut is fetched once and kept: in this page's memory,
    // and in the browser's cache across pages (the server answers "unchanged" rather than resending it).
    const reportCache = {};          // preset -> report
    let VERDICTS = null;             // "vehicle|type|second" -> 'GENUINE' | 'FALSE'
    let reportRequest = 0;

    async function loadVerdicts() {
      if (VERDICTS) return;
      const now = Math.floor(Date.now() / 1000);
      try {
        const data = await fetch(`/api/reviews?from_unix=${now - 95 * 86400}&to_unix=${now}`).then(r => r.json());
        VERDICTS = {};
        (data.reviews || []).forEach(([vehicleId, type, timeUnix, verdict]) => { VERDICTS[`${vehicleId}|${type}|${timeUnix}`] = verdict; });
      } catch (e) {
        VERDICTS = {};
      }
    }

    function applyVerdicts(rep) {
      rep.vehicles.forEach(item => item.violations.forEach(v => { v.verdict = VERDICTS[reviewKey(v)] || null; }));
    }

    function showReport(rep) {
      building = false;
      currentReport = rep;
      VIOLATION_TYPES = rep.types || VIOLATION_TYPES;
      currentPage = 1;
      refitDone = false;
      populateTypeFilter();
      renderReport();
      updatePendingBadge();
      if (pendingDeepLink) {
        const link = pendingDeepLink;
        pendingDeepLink = null;
        Review.show({ plate: link.plate, focusKey: link.focus });
        return;
      }
      if (Review.open) Review.show({});   // a period switch re-stocks the open workbench
    }

    async function loadReport(preset) {
      if (preset) { currentPreset = preset; setPeriodButtons(); }
      const wanted = currentPreset;
      const request = ++reportRequest;
      clearTimeout(reportJobTimer);
      const kept = reportCache[wanted];
      if (kept) showReport(kept);                 // opened before today: shown at once
      else { building = true; showBuilding('Loading'); }
      try {
        // The browser sends the version it holds; until the archive changes the server says "unchanged".
        // Verdicts are fetched alongside, not before, so they never hold the report up.
        const [res] = await Promise.all([fetch(`/api/report/preset/${wanted}`), loadVerdicts()]);
        if (request !== reportRequest) return;    // a later click took over
        const etag = res.headers.get('ETag');
        if (kept && res.status === 200 && etag && etag === kept.etag) return;   // unchanged: nothing to read
        const data = await res.json();
        if (request !== reportRequest) return;
        if (res.status === 202) return pollReportJob(data.job_id, data);
        if (!res.ok) throw new Error(data.error || 'Could not load the report');
        data.etag = etag;
        applyVerdicts(data);
        reportCache[wanted] = data;
        if (wanted === currentPreset && !isDetailView) showReport(data);
        else if (wanted === currentPreset) currentReport = data;
        if (!kept) showToast('Report ready', `${data.label}: ${data.summary.total_violations} violations across ${data.summary.violating_vehicles_count} vehicles`, 'success');
      } catch (e) {
        if (request !== reportRequest) return;
        building = false;
        if (!kept) {
          if (!LIVE_ONLY) showToast('Report failed', e.message, 'critical');   // live: the next check retries
          showBuilding(e.message);
        }
      }
    }

    // ---------------------------------------------------------------- live feed (LIVE_ONLY tenants)
    let liveStatus = null;

    // Fetches the report only when the feed says it has changed; the view stays where the reader left it
    async function checkLive() {
      if (document.hidden) return;
      try {
        liveStatus = await fetch('/api/live-status').then(r => r.json());
        const held = currentReport && (currentReport.archive || {}).version;
        if (liveStatus.state === 'ready' && liveStatus.version !== held) await refreshLiveReport();
        else if (currentReport) document.getElementById('kpi-scan-detail').innerText = archiveNote(currentReport);
        else if (liveStatus.error) showBuilding(liveStatus.error);
      } catch (e) {
        console.error('Live check failed:', e);
      }
    }

    async function refreshLiveReport() {
      const res = await fetch('/api/report/preset/LIVE');
      if (!res.ok) return;
      const data = await res.json();
      VERDICTS = null;                   // verdicts saved since the last read, by anyone
      await loadVerdicts();
      applyVerdicts(data);
      data.etag = res.headers.get('ETag');
      reportCache.LIVE = data;
      building = false;
      currentReport = data;
      VIOLATION_TYPES = data.types || VIOLATION_TYPES;
      populateTypeFilter();
      renderReport();
      updatePendingBadge();
    }

    // An archived period usually comes back finished with the start call itself (first): no polling
    function pollReportJob(jobId, first) {
      const tick = async (known) => {
        try {
          let job = known;
          if (!job) {
            const res = await fetch(`/api/report/job/${jobId}`);
            job = await res.json();
            if (!res.ok) throw new Error(job.error || 'Report job lost');
          }
          if (job.state === 'running') {
            showBuilding(job.step);
            reportJobTimer = setTimeout(() => tick(null), 2000);
            return;
          }
          if (job.state === 'error') throw new Error(job.error || 'Report failed');
          building = false;
          loadReport(currentPreset);
        } catch (e) {
          building = false;
          showToast('Report failed', e.message, 'critical');
          showBuilding(e.message);
        }
      };
      tick(first && first.state ? first : null);
    }

    // ---------------------------------------------------------------- rendering
    function populateTypeFilter() {
      const sel = document.getElementById('status-filter');
      if (!sel || sel.options.length > 1) return;
      VIOLATION_TYPES.forEach(t => {
        const opt = document.createElement('option');
        opt.value = t.key;
        opt.textContent = t.label;
        sel.appendChild(opt);
      });
      sel.value = currentStatus;
    }

    // The cards follow the view: the fleet's counts filtering the vehicles table, or, while a vehicle is
    // being inspected, that vehicle's counts filtering its own violations list
    function renderTypeCards() {
      const container = document.getElementById('type-cards');
      if (!container) return;
      const inspected = isDetailView ? reportVehicle(selectedVehicleId) : null;
      const byType = isDetailView ? ((inspected || {}).violation_counts || {}) : (currentReport ? currentReport.summary.by_type : {});
      const hint = isDetailView ? `click to show only these for ${selectedVehicleName || 'this vehicle'}` : 'click to filter the table';
      container.innerHTML = VIOLATION_TYPES.map(t => {
        const meta = TYPE_META[t.key] || { icon: 'fa-triangle-exclamation', cls: 'bg-slate-soft text-slate border-slate/30', on: 'bg-slate text-ice border-slate', ic: 'text-slate' };
        const count = (byType || {})[t.key] || 0;
        const active = isDetailView ? detailType === t.key : currentStatus === t.key;
        return `
          <button onclick="toggleTypeFilter('${t.key}')" data-tip="${esc(t.label)} - ${esc(t.description || '')} (${hint})"
            class="inline-flex items-center gap-1.5 pl-2 pr-2.5 py-1.5 rounded-full border text-xs font-bold transition min-w-0 shadow-sm
                   ${active ? meta.on + ' shadow' : 'bg-card border-edge text-ink hover:bg-hover hover:border-edge2'}">
            <span class="w-5 h-5 rounded-full flex items-center justify-center flex-shrink-0 ${active ? 'bg-white/20' : meta.cls.split(' ')[0]}">
              <i class="fa-solid ${meta.icon} text-[10px] ${active ? '' : meta.ic}"></i>
            </span>
            <span class="truncate">${esc(t.label)}</span>
            <span class="font-mono font-extrabold ${active ? '' : (count > 0 ? 'text-danger' : 'text-ink3')}">${count}</span>
          </button>
        `;
      }).join('');
    }

    function toggleTypeFilter(key) {
      if (isDetailView) {
        detailType = detailType === key ? null : key;
        setDetailSubView('violations');
        renderTypeCards();
        renderVehicleViolations();
        return;
      }
      const sel = document.getElementById('status-filter');
      if (sel) sel.value = (currentStatus === key) ? 'ALL' : key;
      changeFilter();
    }

    function matchesSearch(v, query) {
      if (!query) return true;
      const q = query.trim().toLowerCase();
      const qn = q.replace(/[^a-z0-9]/g, '');
      const name = String(v.vehicle || '').toLowerCase();
      const driver = String(v.driver || '').toLowerCase();
      if (name.includes(q) || driver.includes(q)) return true;
      if (qn && (name.replace(/[^a-z0-9]/g, '').includes(qn) || driver.replace(/[^a-z0-9]/g, '').includes(qn))) return true;
      const words = q.split(' ').filter(Boolean);
      return words.length > 1 && words.every(w => `${name} ${driver}`.includes(w));
    }

    function filteredVehicles() {
      if (!currentReport) return [];
      return currentReport.vehicles.filter(v =>
        matchesSearch(v, currentSearch) && (currentStatus === 'ALL' || (v.violation_counts || {})[currentStatus]));
    }

    function computeLimit() {
      if (limitMode !== 'fit') return parseInt(limitMode, 10) || 10;
      const area = document.getElementById('table-scroll');
      if (!area || area.clientHeight === 0) return 10;
      const head = area.querySelector('thead');
      const rootPx = parseFloat(getComputedStyle(document.documentElement).fontSize) || 14;
      const sample = document.querySelector('#vehicles-table-body tr.data-row');
      const rowHeight = sample ? sample.getBoundingClientRect().height : rootPx * 3.1;
      const available = area.clientHeight - (head ? head.getBoundingClientRect().height : 0);
      return Math.max(3, Math.floor(available / rowHeight));
    }

    // Where the numbers came from: the nightly archive, or calculated just now
    function archiveNote(rep) {
      const a = rep.archive || {};
      const base = `${rep.summary.total_fleet} vehicles`;
      if (LIVE_ONLY) {
        const read = liveStatus && liveStatus.updated_at ? liveStatus.updated_at : rep.generated_at;
        return liveStatus && liveStatus.state === 'error'
          ? `${base} · ${liveStatus.error} Last read ${stamp(read, false)} PKT`
          : `${base} · live, read ${stamp(read, false)} PKT`;
      }
      if (a.source !== 'archive') return `${base} · calculated ${stamp(rep.generated_at, false)} PKT`;
      const stale = (a.stale_days || []).length;
      if (stale) return `${base} · ${stale} day(s) still on the previous limits, recalculating`;
      return `${base} · from the nightly archive`;
    }

    function renderReport() {
      if (!currentReport) return;
      const rep = currentReport;
      const s = rep.summary;
      document.getElementById('kpi-total-fleet').innerText = s.total_fleet || 0;
      document.getElementById('kpi-violating-vehicles').innerText = s.violating_vehicles_count || 0;
      document.getElementById('kpi-total-violations').innerText = s.total_violations || 0;
      document.getElementById('kpi-scan-title').innerText = `Report Period (${rep.label})`;
      const statusEl = document.getElementById('kpi-scan-status');
      statusEl.innerText = periodText(rep.from, rep.to);
      statusEl.dataset.tip = `${rep.label}: ${rep.from} to ${rep.to} PKT`;
      document.getElementById('kpi-scan-detail').innerText = archiveNote(rep);
      renderTypeCards();
      if (isDetailView) renderVehicleViolations();
      renderTable();
    }

    function renderTable() {
      const tbody = document.getElementById('vehicles-table-body');
      const label = document.getElementById('vehicles-count-label');
      if (!tbody || !currentReport) return;

      currentLimit = computeLimit();
      const all = filteredVehicles();
      const totalPages = Math.max(1, Math.ceil(all.length / currentLimit));
      if (currentPage > totalPages) currentPage = totalPages;
      const items = all.slice((currentPage - 1) * currentLimit, currentPage * currentLimit);

      if (label) label.innerText = `Showing ${items.length} of ${all.length} violating vehicles`;

      tbody.innerHTML = '';
      if (items.length === 0) {
        tbody.innerHTML = `
          <tr>
            <td colspan="4" class="px-6 py-12 text-center text-ink2">
              <i class="fa-solid fa-circle-check text-ok text-2xl mb-2 block"></i>
              <strong class="text-ink text-sm">No violations in this report</strong>
              <p class="text-xs text-ink2 mt-1">Nothing matches the selected type or search in ${esc(currentReport.label.toLowerCase())}.</p>
            </td>
          </tr>`;
      } else {
        items.forEach(v => {
          const tr = document.createElement('tr');
          tr.className = 'data-row hover:bg-hover cursor-pointer transition';
          tr.dataset.id = v.id;
          tr.dataset.name = v.vehicle;
          tr.onclick = () => slideToDetail(v.id, v.vehicle);
          const counts = v.violation_counts || {};
          const badges = VIOLATION_TYPES
            .filter(t => counts[t.key] && (currentStatus === 'ALL' || t.key === currentStatus))
            .map(t => typeBadge(t.key, counts[t.key])).join('');
          tr.innerHTML = `
            <td class="px-4 py-3 font-bold text-ink font-mono truncate text-center text-base">
              <span class="inline-block w-2 h-2 rounded-full mr-1.5 bg-brand ring-2 ring-brand-soft"></span>${esc(v.vehicle)}
            </td>
            <td class="px-3 py-3 truncate text-center text-ink font-semibold" data-tip="Driver assigned in Wialon: ${esc(v.driver || 'Unassigned')}">
              <i class="fa-solid fa-id-badge text-ink2 text-sm mr-1.5"></i>${esc(v.driver || 'Unassigned')}
            </td>
            <td class="px-3 py-3 text-center">
              <div class="flex flex-wrap items-center justify-center gap-1.5">${badges}</div>
            </td>
            <td class="px-3 py-3 text-center">
              <button onclick="event.stopPropagation(); const r = this.closest('tr'); slideToDetail(r.dataset.id, r.dataset.name)" class="px-4 py-1.5 bg-brand hover:bg-brand-deep text-ice rounded-lg text-sm font-semibold shadow-sm border border-brand transition">Inspect</button>
            </td>`;
          tbody.appendChild(tr);
        });
      }
      renderPagination(currentPage, totalPages);

      if (limitMode === 'fit' && !refitDone && items.length > 0) {
        refitDone = true;
        if (computeLimit() !== currentLimit) renderTable();
      }
    }

    // The table is part of the page: after a page change or a view switch, scroll its top back into view
    // when it has gone above the window (the navbar stays on top, see .panel's scroll-margin-top)
    function revealPanel() {
      const panel = document.querySelector('.panel');
      if (panel && panel.getBoundingClientRect().top < 0) panel.scrollIntoView({ block: 'start' });
    }

    function changePaginationPage(newPage) {
      currentPage = Math.max(1, newPage);
      renderTable();
      revealPanel();
    }

    function renderPagination(page, totalPages) {
      const c = document.getElementById('pagination-controls');
      if (!c) return;
      const btn = (target, text, disabled) => disabled
        ? `<button disabled class="opacity-40 cursor-not-allowed px-3 py-1.5 bg-card rounded-lg text-sm text-ink3">${text}</button>`
        : `<button onclick="changePaginationPage(${target})" class="px-3 py-1.5 bg-card border border-edge rounded-lg hover:bg-rail transition text-sm text-ink">${text}</button>`;
      c.innerHTML = `
        ${btn(1, '« First', page <= 1)}
        ${btn(page - 1, '‹ Prev', page <= 1)}
        <span class="px-2 text-sm font-medium">Page <strong class="text-ink">${page}</strong> of ${totalPages}</span>
        ${btn(page + 1, 'Next ›', page >= totalPages)}
        ${btn(totalPages, 'Last »', page >= totalPages)}`;
    }

    function handleSearchInput(e) {
      const clearBtn = document.getElementById('search-clear-btn');
      if (clearBtn) clearBtn.classList.toggle('hidden', !e.target.value.trim());
      currentSearch = e.target.value.trim();
      currentPage = 1;
      renderTable();
    }

    function handleSearchKeyDown(e) {
      if (e.key === 'Escape') clearSearchInput();
    }

    function clearSearchInput() {
      const input = document.getElementById('search-input');
      if (input) input.value = '';
      const clearBtn = document.getElementById('search-clear-btn');
      if (clearBtn) clearBtn.classList.add('hidden');
      currentSearch = '';
      currentPage = 1;
      renderTable();
    }

    function changeFilter() {
      const sel = document.getElementById('status-filter');
      currentStatus = sel ? sel.value : 'ALL';
      currentPage = 1;
      renderTypeCards();
      renderTable();
    }

    function changeLimit() {
      const sel = document.getElementById('limit-select');
      limitMode = sel ? sel.value : '25';
      currentPage = 1;
      renderTable();
    }

    // ---------------------------------------------------------------- vehicle inspection
    function reportVehicle(vehicleId) {
      if (!currentReport) return null;
      return currentReport.vehicles.find(v => String(v.id) === String(vehicleId)) || null;
    }

    // The telemetry span a violation was raised on, padded either side (TELEMETRY_PAD_SEC in
    // fleet_violations.py). Fatigue Driving fires at the END of the continuous drive run, so the run's
    // start is derived from it; a Wialon notification alert is a single instant.
    const TELEMETRY_PAD_SEC = 300;
    // Seatbelt On - Ignition Off (seatbelt_check.py): read 3h back so the server can find the last
    // ignition-on reading and start the stream there, and show 1h30 after the alert (the hour checked,
    // plus one parked heartbeat). Once loaded, the stream's real start replaces the 3h guess.
    const SEATBELT_OFF = 'SEAT_BELT_IGNITION_OFF';
    const SB_LOOKBACK_SEC = 3 * 3600, SB_SHOW_AFTER_SEC = 90 * 60;
    const seatbeltStreamFrom = {};    // review key -> where the server started the stream
    let seatbeltCheck = null;         // the hour's result for the stream on screen, with its key
    function telemetryWindow(v) {
      const t = Math.round(v.time_unix);
      if (v.type === SEATBELT_OFF) {
        return { from: seatbeltStreamFrom[reviewKey(v)] || t - SB_LOOKBACK_SEC, readFrom: t - SB_LOOKBACK_SEC,
                 to: t + SB_SHOW_AFTER_SEC, run: 0, seatbelt: true };
      }
      const run = (v.type === 'FATIGUE_DRIVING' && v.continuous_drive_minutes)
        ? Math.round(v.continuous_drive_minutes * 60) : 0;
      return { from: Math.round(v.time_unix) - run - TELEMETRY_PAD_SEC,
               to: Math.round(v.time_unix) + TELEMETRY_PAD_SEC, run };
    }

    // The clock time of an epoch second in PKT, matching the times the backend formats
    function pktClock(epoch) {
      const d = new Date((epoch + 5 * 3600) * 1000);
      return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`;
    }

    function slideToDetail(vehicleId, vehicleName) {
      selectedVehicleId = vehicleId;
      selectedVehicleName = vehicleName;
      isDetailView = true;
      selectedViolation = null;
      timelineRows = [];
      timelineLoadedFor = null;
      detailType = currentStatus === 'ALL' ? null : currentStatus;

      const title = document.getElementById('drilldown-title');
      if (title) title.innerHTML = `<span>Vehicle Inspection:</span> <span class="font-mono text-accent-deep font-bold">${esc(vehicleName)}</span>`;
      document.getElementById('view-primary').classList.add('hidden');
      document.getElementById('view-detail').classList.remove('hidden');
      revealPanel();
      setDetailSubView('violations');
      renderTypeCards();
      renderVehicleViolations();
    }

    function slideBackToPrimary() {
      closeMapDrawer();
      isDetailView = false;
      selectedVehicleId = null;
      selectedVehicleName = null;
      selectedViolation = null;
      document.getElementById('view-detail').classList.add('hidden');
      document.getElementById('view-primary').classList.remove('hidden');
      revealPanel();
      if ((detailType || 'ALL') !== currentStatus) {
        currentStatus = detailType || 'ALL';
        const sel = document.getElementById('status-filter');
        if (sel) sel.value = currentStatus;
        currentPage = 1;
      }
      detailType = null;
      renderTypeCards();
      renderTable();   // the report is frozen: the same list comes back unchanged
    }

    // ---------------------------------------------------------------- reviews
    // A verdict belongs to vehicle + type + second: the key that survives the nightly recalculation
    function reviewKey(v) { return `${v.vehicle_id}|${v.type}|${v.time_unix}`; }

    // Setting a verdict happens only in the review workbench; everywhere else just shows the result
    // SOS no longer reviews violations on the portal: no Review column, drawer section or sidebar tab
    const HAS_REVIEW = """ + theme.client_block("true", "false") + """;

    function verdictChip(v) {
      const meta = v.verdict === 'GENUINE' ? ['Genuine', 'bg-ok-soft text-ok-deep border-ok']
                 : v.verdict === 'FALSE'   ? ['False', 'bg-danger-soft text-danger border-danger']
                 : ['Pending', 'bg-rail text-ink3 border-edge2'];
      return `<span class="inline-flex px-2 py-0.5 rounded-full text-[11px] font-bold border ${meta[1]}"
        data-tip="Set from the map drawer (click the Violation Location) or in the Review workbench">${meta[0]}</span>`;
    }

""" + review_modal.SCRIPT + date_picker.SCRIPT + """
    // ---------------------------------------------------------------- review workbench
    // The modal itself lives in review_modal.py, shared with the dashboard. This is the portal's
    // adapter: its violations come from the report already in the browser, so opening is instant.
    let pendingDeepLink = null;    // ?review=/?focus= held until the report it needs has loaded

    function allReportViolations() {
      if (!currentReport) return [];
      const out = [];
      currentReport.vehicles.forEach(item => item.violations.forEach(v => out.push(v)));
      return out;
    }

    function pendingCount() {
      return allReportViolations().filter(v => !v.verdict).length;
    }

    function updatePendingBadge() {
      const badge = document.getElementById('review-pending-badge');
      if (!badge) return;
      const n = pendingCount();
      badge.textContent = n > 999 ? '999+' : n;
      badge.classList.toggle('hidden', !currentReport || n === 0);
    }

    Review.host = {
      esc,
      typeLabel,
      typeBadge: key => typeBadge(key, 1),
      toast: (title, message) => showToast(title, message, 'critical'),
      violations: ctx => ctx.plate
        ? allReportViolations().filter(v => v.vehicle === ctx.plate)
        : allReportViolations(),
      period: () => currentReport
        ? { label: currentReport.label, from: currentReport.from, to: currentReport.to } : {},
      // the verdict is already on the shared record, so the rest of the page only needs redrawing. VERDICTS
      // is kept in step too, since a period loaded later takes its verdicts from it.
      onVerdict: (key, verdict) => {
        if (VERDICTS) { if (verdict) VERDICTS[key] = verdict; else delete VERDICTS[key]; }
        renderVehicleViolations(); updatePendingBadge(); renderMapDrawer();
      },
    };

    function openReviewModal() {
      if (!currentReport) { showToast('No report loaded', 'Build or load a report first.', 'info'); return; }
      Review.show({});
    }


    function renderVehicleViolations() {
      const vBody = document.getElementById('drilldown-violations-body');
      const vehicle = reportVehicle(selectedVehicleId);
      const all = vehicle ? vehicle.violations : [];
      const violations = detailType ? all.filter(v => v.type === detailType) : all;
      document.getElementById('detail-violations-count').innerText =
        detailType ? `${violations.length} of ${all.length} · ${typeLabel(detailType)}` : all.length;
      showReportWindow();
      if (!vBody) return;
      if (violations.length === 0) {
        vBody.innerHTML = `<tr><td colspan="${(HAS_SEATBELT ? 9 : 8) - (HAS_REVIEW ? 0 : 1)}" class="px-6 py-12 text-center text-ink2">
            <i class="fa-solid fa-circle-check text-ok text-2xl mb-2 block"></i>
            <strong class="text-ink text-sm">${detailType ? `No ${esc(typeLabel(detailType))} violations` : 'No Violations Recorded'}</strong>
            <p class="text-xs text-ink2 mt-1">${detailType ? 'Click the highlighted card again to show every type.' : 'This vehicle has no violations of the monitored types in this period.'}</p>
          </td></tr>`;
        return;
      }
      detailViolations = violations;
      vBody.innerHTML = violations.map((v, i) => {
        const mins = v.continuous_drive_minutes;
        // Night runs on a shorter limit than day, so the duration alone does not say whether it broke it

        const warn = v.text_names_other_unit
          ? '<i class="fa-solid fa-triangle-exclamation text-danger mr-1" data-tip="The Wialon text for this alert names a different vehicle"></i>'
          : '';
        const on = selectedViolation && reviewKey(selectedViolation) === reviewKey(v);
        const w = telemetryWindow(v);
        return `
          <tr onclick="openViolationTelemetry(${i})" class="cursor-pointer transition ${on ? 'row-sel' : 'hover:bg-hover'}">
            <td class="px-3 py-3 font-mono text-sm text-ink text-center" data-tip="Click to read the telemetry this alert fired on: ${pktClock(w.from)} to ${pktClock(w.to)} PKT">${esc(v.time)}</td>
            <td class="px-3 py-3 text-center">${typeBadge(v.type, 1)}</td>
            <td class="px-2 py-3 text-center">${speedCell(v)}</td>
            <td class="px-2 py-3 text-center">${ignitionCell(v)}</td>
            ${HAS_SEATBELT ? `<td class="px-2 py-3 text-center">${seatbeltChip((v.telemetry || {}).seatbelt)}</td>` : ''}
            <td class="px-2 py-3 text-center font-mono font-bold text-ink" data-tip="${v.period === 'Night' ? 'Night limit, 22:00-06:00 PKT' : (v.period === 'Day' ? 'Day limit, 06:00-22:00 PKT' : '')}">${mins ? driveHours(mins) + periodTag(v.period) : '-'}</td>
            <td class="px-2 py-3 text-sm text-center" onclick="event.stopPropagation()">
              <button type="button" onclick="openViolationMap(${i})" class="loc-link ${mapDrawerViolation === v ? 'on' : ''}"
                data-tip="${coordsOf(v) ? `Show on the map${HAS_REVIEW ? ' and review' : ''}: ${esc(v.location)} (${v.lat}, ${v.lon})` : `No GPS position recorded.${HAS_REVIEW ? ' Click to review.' : ''}`}">
                <i class="fa-solid ${coordsOf(v) ? 'fa-map-location-dot' : 'fa-location-crosshairs'}"></i><span class="truncate">${esc(v.location || 'Unknown')}</span>
              </button>
            </td>
            <td class="px-3 py-3 text-ink2 text-xs truncate" data-tip="${esc(v.details)}">${warn}${esc(detailsText(v))}</td>
            ${HAS_REVIEW ? `<td class="px-2 py-3 text-center">${verdictChip(v)}</td>` : ''}
          </tr>`;
      }).join('');
    }

    // A violation row opens the stream for the span that alert was raised on
    function openViolationTelemetry(index) {
      const v = detailViolations[index];
      if (!v) return;
      selectedViolation = v;
      renderVehicleViolations();     // move the selected-row marker
      setDetailSubView('timeline');
    }

    // ---------------------------------------------------------------- violation map drawer
    // A Violation Location cell opens a side drawer with the spot on a map and the Genuine / False
    // buttons, so a violation can be judged where it happened without leaving the inspection table.
    let mapDrawerViolation = null;
    let violationMap = null, violationMarker = null;

    // [lat, lon], or null when the violation carries no usable position (missing, or Wialon's 0,0)
    function coordsOf(v) {
      const lat = parseFloat(v.lat), lon = parseFloat(v.lon);
      return Number.isFinite(lat) && Number.isFinite(lon) && (lat || lon) ? [lat, lon] : null;
    }

    function openViolationMap(index) {
      const v = detailViolations[index];
      if (!v) return;
      mapDrawerViolation = v;
      renderVehicleViolations();     // mark the open row's location cell
      renderMapDrawer();
      const drawer = document.getElementById('map-drawer');
      drawer.classList.add('open');
      drawer.setAttribute('aria-hidden', 'false');

      const at = coordsOf(v);
      const leaflet = typeof L !== 'undefined';
      const noMap = document.getElementById('map-drawer-nomap');
      noMap.classList.toggle('hidden', !!(at && leaflet));
      noMap.classList.toggle('flex', !(at && leaflet));
      document.getElementById('map-drawer-nomap-text').innerText = !at
        ? 'No GPS position was recorded with this violation.'
        : 'The map could not be loaded. Use the Google Maps link below.';
      if (!at || !leaflet) return;

      if (!violationMap) {
        violationMap = L.map('map-drawer-map');
        L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
          maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        }).addTo(violationMap);
      }
      violationMap.setView(at, 16);
      const icon = L.divIcon({ className: 'vmap-pin', html: '<i class="fa-solid fa-location-dot"></i>', iconSize: [28, 30], iconAnchor: [14, 30] });
      if (violationMarker) violationMarker.setLatLng(at);
      else violationMarker = L.marker(at, { icon }).addTo(violationMap);
      // the drawer was off screen when the map measured itself; measure again once it has slid in
      setTimeout(() => { violationMap.invalidateSize(); violationMap.setView(at, 16); }, 320);
    }

    function closeMapDrawer() {
      const drawer = document.getElementById('map-drawer');
      if (!drawer || !mapDrawerViolation) return;
      drawer.classList.remove('open');
      drawer.setAttribute('aria-hidden', 'true');
      mapDrawerViolation = null;
      if (isDetailView) renderVehicleViolations();
    }

    function renderMapDrawer() {
      const v = mapDrawerViolation;
      if (!v) return;
      const at = coordsOf(v);
      document.getElementById('map-drawer-sub').innerText = `${v.vehicle} · ${v.time} PKT`;
      const fact = (label, value) => `<dt class="text-ink2 font-semibold">${label}</dt><dd class="text-ink min-w-0">${value}</dd>`;
      const gmaps = at ? `https://www.google.com/maps/search/?api=1&query=${at[0]},${at[1]}` : null;
      document.getElementById('map-drawer-facts').innerHTML = [
        fact('Type', typeBadge(v.type, 1)),
        fact('Time (PKT)', `<span class="font-mono">${esc(v.time)}</span>`),
        fact('Driver', esc(v.driver || 'Unassigned')),
        fact('Speed', speedCell(v)),
        v.continuous_drive_minutes ? fact('Driving hours', `<span class="font-mono font-bold">${driveHours(v.continuous_drive_minutes)}</span>${periodTag(v.period)}`) : '',
        fact('Location', esc(v.location || v.address || 'Unknown')),
        fact('Coordinates', at
          ? `<span class="font-mono">${at[0].toFixed(5)}, ${at[1].toFixed(5)}</span>
             <a href="${gmaps}" target="_blank" rel="noopener" class="ml-2 text-accent-deep font-semibold hover:underline whitespace-nowrap">Google Maps <i class="fa-solid fa-arrow-up-right-from-square text-[10px]"></i></a>`
          : '<span class="text-ink3">Not recorded</span>'),
        v.details ? fact('Details', `<span class="text-ink2 text-xs">${esc(detailsText(v))}</span>`) : '',
      ].join('');
      if (HAS_REVIEW) {
        document.getElementById('map-drawer-verdict').innerHTML = verdictChip(v);
        document.getElementById('map-drawer-genuine').classList.toggle('on', v.verdict === 'GENUINE');
        document.getElementById('map-drawer-false').classList.toggle('on', v.verdict === 'FALSE');
      }
    }

    // Clicking the verdict the violation already has clears it back to pending, as in the workbench
    async function setDrawerVerdict(verdict) {
      const v = mapDrawerViolation;
      if (!v) return;
      const key = reviewKey(v);
      const next = v.verdict === verdict ? null : verdict;
      const buttons = ['map-drawer-genuine', 'map-drawer-false'].map(id => document.getElementById(id));
      buttons.forEach(b => { b.disabled = true; });
      try {
        const res = await fetch('/api/review', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ vehicle_id: Number(v.vehicle_id), type: v.type, time_unix: Number(v.time_unix), verdict: next })
        });
        const data = await res.json();
        if (!res.ok || data.status !== 'success') throw new Error(data.message || 'Could not save the review');
        // Wialon's double-fired alerts share one review, so every copy takes the verdict
        allReportViolations().filter(x => reviewKey(x) === key).forEach(x => { x.verdict = next; });
        v.verdict = next;
        Review.host.onVerdict(key, next);
      } catch (e) {
        showToast('Review not saved', e.message, 'critical');
      } finally {
        buttons.forEach(b => { b.disabled = false; });
      }
    }

    document.addEventListener('keydown', e => { if (e.key === 'Escape') closeMapDrawer(); });

    function setDetailSubView(view) {
      const btnVio = document.getElementById('btn-sub-violations');
      const btnTime = document.getElementById('btn-sub-timeline');
      const secVio = document.getElementById('drilldown-violations-section');
      const secTime = document.getElementById('drilldown-timeline-section');
      btnVio.classList.toggle('on', view === 'violations');
      btnTime.classList.toggle('on', view !== 'violations');
      if (view === 'violations') {
        secVio.classList.remove('hidden');
        secTime.classList.add('hidden');
        ['btn-timeline-order', 'btn-timeline-excel'].forEach(id => {
          const b = document.getElementById(id);
          if (b) { b.classList.add('hidden'); b.classList.remove('flex'); }
        });
        showReportWindow();
      } else {
        secVio.classList.add('hidden');
        secTime.classList.remove('hidden');
        // opened from the tab rather than a row: show the newest violation's span (the list reads oldest first)
        if (!selectedViolation && detailViolations.length) selectedViolation = detailViolations[detailViolations.length - 1];
        setTimelineLabels();
        if (timelineLoadedFor !== timelineKey()) fetchTelemetryStream();
      }
    }

    function timelineKey() {
      const w = selectedViolation ? telemetryWindow(selectedViolation) : null;
      return `${selectedVehicleId}|${w ? w.from : 'live'}|${w ? w.to : 'live'}`;
    }

    const windowChip = (icon, text, tip) =>
      `<span class="window-chip"${tip ? ` data-tip="${esc(tip)}"` : ''}><i class="fa-solid ${icon}"></i>${esc(text)}</span>`;

    // The footer strip while the violations list is showing: the report it belongs to
    function showReportWindow() {
      const tag = document.getElementById('drilldown-window-tag');
      if (!tag || !currentReport) return;
      tag.innerHTML = windowChip('fa-calendar-days', `${currentReport.label}: ${currentReport.from} to ${currentReport.to} PKT`);
    }

    // What the stream is showing, in the tab label and the footer strip
    function setTimelineLabels() {
      const v = selectedViolation;
      const w = v ? telemetryWindow(v) : null;
      const scopeTag = document.getElementById('detail-timeline-scope');
      const windowTag = document.getElementById('drilldown-window-tag');
      if (scopeTag) scopeTag.innerText = w ? `· ${pktClock(w.from)}–${pktClock(w.to)}` : '· last 24h';
      if (!windowTag) return;
      windowTag.innerHTML = w
        ? typeBadge(v.type, 1) +
          windowChip('fa-bolt', `at ${v.time.slice(11)}`, 'When the alert was raised') +
          (w.run ? windowChip('fa-hourglass-half', `${driveHours(v.continuous_drive_minutes)} drive run`, 'The continuous drive the alert was raised on') : '') +
          seatbeltCheckChip(v) +
          windowChip('fa-clock', `${pktClock(w.from)} → ${pktClock(w.to)} PKT`, 'The telemetry shown in the stream')
        : windowChip('fa-satellite-dish', 'Live telemetry: the last 24 hours');
    }

    // What the hour after a Seatbelt On - Ignition Off alert shows: green when the ignition stayed off with
    // the belt fastened, otherwise the reason it is left for a person
    function seatbeltCheckChip(v) {
      const c = seatbeltCheck;
      if (!c || c.key !== reviewKey(v)) return '';
      const ok = c.verdict === 'GENUINE';
      return `<span class="window-chip ${ok ? 'text-ok-deep' : 'text-warn-deep'}" data-tip="${esc(c.reason)} Checked ${pktClock(c.hour_from)} to ${pktClock(c.hour_to)} PKT.">
        <i class="fa-solid ${ok ? 'fa-circle-check' : 'fa-circle-question'}"></i>${ok ? '1h ignition off, belt on' : esc(c.reason)}</span>`;
    }

    // The stream covers the span the selected violation fired on; with no violation to scope it to
    // (a vehicle with a clean sheet) it falls back to the vehicle's live last 24 hours.
    async function fetchTelemetryStream(forceRefresh = false) {
      if (!selectedVehicleId) return;
      const tBody = document.getElementById('timeline-table-body');
      const refIcon = document.getElementById('btn-inspect-refresh-icon');
      const v = selectedViolation;
      const w = v ? telemetryWindow(v) : null;
      const key = timelineKey();
      const span = w ? `${pktClock(w.from)} to ${pktClock(w.to)} PKT` : 'the last 24 hours';

      if (refIcon) refIcon.classList.add('fa-spin');
      setTimelineLabels();
      if (tBody) tBody.innerHTML = LOADER_ROW(HAS_SEATBELT ? 7 : 6, `Reading ${span} of telemetry from Wialon...`);
      try {
        let url = `/api/vehicle-report?vehicleId=${encodeURIComponent(selectedVehicleId)}&vehicleName=${encodeURIComponent(selectedVehicleName)}&bypass_cache=${forceRefresh ? 1 : 0}`;
        if (w) url += `&from=${w.readFrom || w.from}&to=${w.to}`;
        if (w && w.seatbelt) url += `&type=${SEATBELT_OFF}&at=${Math.round(v.time_unix)}`;
        const res = await fetch(url);
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Could not load telemetry');
        if (key !== timelineKey()) return;        // another violation was picked while this one loaded
        timelineRows = data.timeline || [];      // as the engine returns them: newest first
        seatbeltCheck = null;
        if (w && w.seatbelt) {
          seatbeltStreamFrom[reviewKey(v)] = (data.date_range || {}).from_epoch;
          seatbeltCheck = data.seatbelt_check ? Object.assign({ key: reviewKey(v) }, data.seatbelt_check) : null;
          setTimelineLabels();
        }
        timelineLoadedFor = timelineKey();
        document.getElementById('detail-packets-count').innerText = timelineRows.length;
        renderTimeline();
      } catch (e) {
        timelineRows = [];
        if (tBody) tBody.innerHTML = `<tr><td colspan="${5 + (HAS_SEATBELT ? 1 : 0) + (HAS_FATIGUE ? 1 : 0)}" class="px-5 py-8 text-center text-danger">${esc(e.message)}</td></tr>`;
      } finally {
        if (refIcon) refIcon.classList.remove('fa-spin');
      }
    }

    // Same workbook as the fleet export, with the stream on screen as its rows
    function telemetryExportUrl() {
      if (!selectedVehicleId || !timelineRows.length) return null;
      const v = selectedViolation;
      const w = v ? telemetryWindow(v) : null;
      let url = `/api/export-telemetry-xlsx?vehicleId=${encodeURIComponent(selectedVehicleId)}` +
                `&vehicleName=${encodeURIComponent(selectedVehicleName)}&order=${timelineOrder}`;
      if (w) {
        url += `&from=${w.readFrom || w.from}&to=${w.to}&at=${Math.round(v.time_unix)}&type=${encodeURIComponent(v.type)}`;
        // the drive run the alert was raised on, so the sheet can flag what is context either side
        if (w.run) url += `&runFrom=${Math.round(v.time_unix) - w.run}&runTo=${Math.round(v.time_unix)}`;
      }
      return url;
    }

    function exportTelemetryToExcel() {
      const url = telemetryExportUrl();
      if (url) window.location.href = url;
    }

    function toggleTimelineOrder() {
      timelineOrder = timelineOrder === 'asc' ? 'desc' : 'asc';
      renderTimeline();
    }

    function renderTimeline() {
      const tBody = document.getElementById('timeline-table-body');
      const btn = document.getElementById('btn-timeline-order');
      const v = selectedViolation;
      const w = v ? telemetryWindow(v) : null;
      const span = w ? `${pktClock(w.from)} to ${pktClock(w.to)} PKT` : 'the last 24 hours';

      const xls = document.getElementById('btn-timeline-excel');
      if (xls) {
        xls.classList.toggle('hidden', !timelineRows.length);
        xls.classList.toggle('flex', !!timelineRows.length);
      }
      if (btn) {
        btn.classList.toggle('hidden', !timelineRows.length);
        btn.classList.toggle('flex', !!timelineRows.length);
        document.getElementById('btn-timeline-order-label').innerText =
          timelineOrder === 'asc' ? 'Oldest first' : 'Newest first';
        document.getElementById('btn-timeline-order-icon').className =
          `fa-solid ${timelineOrder === 'asc' ? 'fa-arrow-down-short-wide' : 'fa-arrow-up-short-wide'} text-[10px]`;
      }
      if (!tBody) return;
      if (!timelineRows.length) {
        tBody.innerHTML = `<tr><td colspan="${5 + (HAS_SEATBELT ? 1 : 0) + (HAS_FATIGUE ? 1 : 0)}" class="px-5 py-8 text-center text-ink2 font-sans">No telemetry messages in ${esc(span)}.</td></tr>`;
        return;
      }

      // The message the alert was raised at, so the trigger row stands out in the stream. One row, not
      // one second: a tracker can log two messages in the same second (an ignition change is recorded
      // alongside the regular reading), and both would otherwise be labelled VIOLATION. Ties go to the
      // first one met in this newest-first list, i.e. the latest reading in that second.
      const markRow = v ? timelineRows.reduce((best, r) =>
        (best === null || Math.abs(r.time_unix - v.time_unix) < Math.abs(best.time_unix - v.time_unix)) ? r : best, null) : null;
      // the run the alert was raised on: everything outside it is the context either side
      const runFrom = w && w.run ? Math.round(v.time_unix) - w.run : null;

      const rows = timelineOrder === 'asc' ? [...timelineRows].reverse() : timelineRows;
      tBody.innerHTML = rows.map(row => {
        const mark = row === markRow;
        const isVio = (mark && v) || (row.status && (row.status.includes('BREACH') || row.status.includes('VIOLATION') || row.status.includes('EXCEEDED')));
        // Name the violation rather than a bare VIOLATION: the alert's own type on the trigger row, else
        // the label the server tagged the row with ("VIOLATION (Overspeed)") or the fatigue engine's breach
        const vioName = !isVio ? '' : (mark && v) ? typeLabel(v.type)
          : ((row.status.match(/VIOLATION [(](.+)[)]/) || [])[1]
             || (row.status.includes('BREACH') || row.status.includes('EXCEEDED') ? typeLabel('FATIGUE_DRIVING') : 'Violation'));
        const spd = row.speed || 0;
        const ign = row.ignition || 'OFF';
        // a Seatbelt On - Ignition Off stream: readings past the checked hour are context
        const afterHour = w && w.seatbelt && !mark && row.time_unix > Math.round(v.time_unix) + 3600;
        const outside = w && !mark && (runFrom !== null
          ? (row.time_unix < runFrom || row.time_unix > v.time_unix)
          : afterHour);
        const driving = (row.state || '').startsWith('WORK');
        const rowTip = mark ? `The message this ${esc(typeLabel(v.type))} alert was raised at`
          : row.blip ? 'A short ignition-on blip with no movement: counted as a tracker error, not as the ignition coming on'
          : afterHour ? 'After the hour that was checked'
          : (outside ? 'Context either side of the drive run, not part of it' : '');
        return `
          <tr class="transition ${mark ? 'row-mark' : 'hover:bg-hover'} ${outside ? 'opacity-50' : ''}"
            ${rowTip ? `data-tip="${rowTip}"` : ''}>
            <td class="px-3 py-2.5 text-center text-ink font-mono text-sm">${esc(row.time)}</td>
            <td class="px-2 py-1.5 text-center">
              <div class="flex items-center justify-center gap-1 font-mono text-xs">
                <span class="px-1.5 py-0.5 rounded font-bold ${spd > 0 ? 'bg-warn-soft text-warn-deep border border-warn/40' : 'bg-rail text-ink3 border border-edge'}">${spd} km/h</span>
                <span class="px-1.5 py-0.5 rounded font-bold ${ign === 'ON' ? 'bg-ok-soft text-ok-deep border border-ok/40' : 'bg-rail text-ink3 border border-edge'}">${ign === 'ON' ? 'IGN ON' : 'IGN OFF'}</span>
                ${row.blip ? '<span class="px-1.5 py-0.5 rounded font-bold bg-rail text-ink3 border border-dashed border-edge">BLIP</span>' : ''}
              </div>
            </td>
            ${HAS_SEATBELT ? `<td class="px-2 py-1.5 text-center">${seatbeltChip(row.seatbelt)}</td>` : ''}
            ${HAS_FATIGUE ? `<td class="px-2 py-1.5 text-center font-mono font-bold text-ink"
              data-tip="${driving ? 'Driven this long without a 00:05 reset stop' : 'This stop has lasted this long; 00:05 clears the drive timer'}">${esc(row.dwell_rest)}</td>` : ''}
            <td class="px-2 py-1.5 text-center text-xs font-semibold text-ink2">${esc(row.state)}</td>
            <td class="px-3 py-1.5 text-ink font-medium text-xs truncate text-center" data-tip="${esc(row.location)}">${esc(row.location)}</td>
            <td class="px-2 py-1.5 text-center text-xs">
              <span class="inline-block max-w-full px-2 py-0.5 rounded text-[10px] font-bold leading-tight ${isVio ? 'bg-danger text-ice border border-danger' : 'bg-rail text-ink2 border border-edge'}"
                ${isVio ? `data-tip="${esc(vioName)}"` : ''}>${isVio ? esc(vioName) : 'Normal'}</span>
            </td>
          </tr>`;
      }).join('');
    }

    // ---------------------------------------------------------------- export
    function openDashboard() {
      window.location.href = `/dashboard?preset=${encodeURIComponent(currentPreset)}`;
    }

    function exportFleetToExcel() {
      if (!currentReport) return showToast('No report', 'Build a report first.', 'critical');
      showToast('Generating Excel', 'Every violation in this report, formatted for review and printing.');
      window.location.href = `/api/export-xlsx?preset=${encodeURIComponent(currentPreset)}`;
    }


    // ---------------------------------------------------------------- configuration drawer
    async function loadWialonLimits() {
      const box = document.getElementById('wialon-limits');
      if (!box) return;
      try {
        const data = await fetch('/api/wialon-limits').then(r => r.json());
        const limits = data.limits || [];
        box.innerHTML = limits.length === 0
          ? '<span class="text-danger">Could not read the limits from Wialon.</span>'
          : limits.map(l => `
            <div class="flex items-center justify-between gap-3 bg-page border border-edge rounded-lg px-2.5 py-1.5" data-tip="${esc(l.wialon_rule)} - ${esc(l.note)}">
              <span class="truncate ${l.disabled ? 'text-ink3 line-through' : 'text-ink'}">${esc(l.label)}</span>
              <span class="font-mono font-bold ${l.disabled ? 'text-ink3' : 'text-accent-deep'} whitespace-nowrap">${esc(l.value)}</span>
            </div>`).join('');
      } catch (e) {
        box.innerHTML = '<span class="text-danger">Could not read the limits from Wialon.</span>';
      }
    }

    async function loadLafargeConfig() {
      if (!HAS_FATIGUE) return;
      try {
        const cfg = await fetch('/api/config').then(r => r.json());
        document.getElementById('cfg-max-drive-day').value = cfg.max_continuous_drive_day || "02:30";
        document.getElementById('cfg-max-drive-night').value = cfg.max_continuous_drive_night || "02:00";
        document.getElementById('cfg-min-break-day').value = cfg.min_break_day || "00:15";
        document.getElementById('cfg-min-break-night').value = cfg.min_break_night || "00:15";
        document.getElementById('cfg-min-reset-stop').value = cfg.min_reset_stop || "00:05";
      } catch (e) {
        console.error("Failed to load config:", e);
      }
    }

    async function saveLafargeConfig(e) {
      e.preventDefault();
      const payload = {
        max_continuous_drive_day: document.getElementById('cfg-max-drive-day').value,
        max_continuous_drive_night: document.getElementById('cfg-max-drive-night').value,
        min_break_day: document.getElementById('cfg-min-break-day').value,
        min_break_night: document.getElementById('cfg-min-break-night').value,
        min_reset_stop: document.getElementById('cfg-min-reset-stop').value
      };
      try {
        const res = await fetch('/api/config', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.message || 'Failed to save configuration.');
        toggleConfigDrawer(false);
        showToast('Configuration saved', 'Rebuilding the report with the new limits.', 'success');
        loadReport();
      } catch (err) {
        showToast('Error', err.message, 'critical');
      }
    }

    window.addEventListener('DOMContentLoaded', () => {
      setupTooltips();
      if (!HAS_SEATBELT) document.querySelectorAll('.sb-col').forEach(el => el.remove());
      if (!HAS_FATIGUE) document.querySelectorAll('.ft-col, .ft-config').forEach(el => el.remove());
      Review.bind();
      const params = new URLSearchParams(window.location.search);
      const askedPreset = (params.get('preset') || '').toUpperCase();
      currentPreset = LIVE_ONLY ? 'LIVE' : (periodLabel(askedPreset) ? askedPreset : '1D');
      if (LIVE_ONLY) {
        ['period-buttons', 'range-picker'].forEach(id => document.getElementById(id).remove());
        document.getElementById('violations-heading').innerText = 'Violations (Today)';
        setInterval(checkLive, LIVE_CHECK_MS);
        document.addEventListener('visibilitychange', checkLive);
      } else {
        rangePicker = RangePicker.create(document.getElementById('range-picker'), {
          tone: 'light',
          onChange: range => loadReport(RangePicker.keyOf(range)),
        });
      }
      // a link in from the dashboard; held until showReport() has the period it refers to
      if (params.get('review')) {
        pendingDeepLink = { plate: params.get('review'), focus: params.get('focus') || null };
        history.replaceState(null, '', `/?preset=${currentPreset}`);
      }
      setPeriodButtons();
      loadReport(currentPreset).then(() => { if (LIVE_ONLY) checkLive(); });

      let resizeTimer = null;
      window.addEventListener('resize', () => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
          if (limitMode === 'fit' && !isDetailView && currentReport) {
            refitDone = false;
            renderTable();
          }
        }, 250);
      });
    });
  </script>
</body>
</html>
"""

@app.route("/")
def index():
    # /unilever is the default interface; / is a convenience redirect to it.
    query = request.query_string.decode("utf-8")
    return redirect("/unilever" + (f"?{query}" if query else ""), code=302)


@app.route("/unilever")
@app.route("/sos")
def portal_page():
    # The Wialon fatigue/compliance portal: /unilever with /dashboard and /api/*, /sos with /sos/dashboard
    # and /api/sos/*. auth.py lets each account open only its own.
    p = current_portal()
    return render_template_string(tenant_page("portal", PORTAL_HTML, p.tenant))


@app.route("/dashboard")
@app.route("/sos/dashboard")
def dashboard():
    p = current_portal()
    return Response(tenant_page("dashboard", dashboard_page.DASHBOARD_HTML, p.tenant), mimetype="text/html")


# --------------------------------------------------------------------------- FleetView (/tcs)

@app.route("/tcs")
def tcs():
    return Response(fleetview_page.FLEETVIEW_HTML, mimetype="text/html")


@app.route("/api/tcs/devices")
def api_tcs_devices():
    """Latest stored FleetView snapshot (rows + meta). Reads the warm cache / store only - never calls
    FleetView on a page hit - and never exposes the user_api_hash."""
    out = fleetview_archive.get_rows(viewer=True)
    for key in ("error", "live_error"):                       # already in the server log
        if out.get(key):
            out[key] = "The latest update did not arrive. Retrying."
    return jsonify(out)


# Columns for the FleetView Stream table and its Excel export, in one place.
TCS_COLUMNS = [
    ("Vehicle",            22, "left",   False, None),
    ("Date / Time",        22, "left",   False, None),
    ("Ignition",           12, "center", False, None),
    ("Speed (kph)",        12, "right",  False, None),
    ("Odometer",           16, "right",  False, None),
    ("Latitude",           13, "right",  False, "0.000000"),
    ("Longitude",          13, "right",  False, "0.000000"),
    ("Location",           40, "left",   True,  None),
    ("Status",             10, "center", False, None),
]


def _tcs_export_row(r):
    odo = r.get("odometer")
    odo_txt = "-" if odo in (None, "-", "") else f"{odo} {r.get('odometer_unit', '')}".strip()
    spd = r.get("speed")
    spd = "-" if r.get("speed_status") == "-" or spd in (None, "") else spd
    lat = r.get("lat")
    lng = r.get("lng")
    return [
        r.get("name", "-"),
        r.get("time", "-"),
        str(r.get("ignition", "-")),
        spd,
        odo_txt,
        float(lat) if isinstance(lat, (int, float)) else (lat if lat not in (None, "") else "-"),
        float(lng) if isinstance(lng, (int, float)) else (lng if lng not in (None, "") else "-"),
        r.get("location", "-"),
        r.get("status") or "-",
    ]


@app.route("/api/tcs/export-xlsx", methods=["GET"])
def api_tcs_export_xlsx():
    from openpyxl import Workbook
    snap = fleetview_archive.get_rows()
    rows = [_tcs_export_row(r) for r in snap.get("rows", [])]
    wb = Workbook()
    ws = wb.active
    ws.title = "FleetView Stream"
    write_styled_sheet(ws, TCS_COLUMNS, rows)
    stamp = (snap.get("day") or datetime.now().strftime("%Y-%m-%d"))
    return xlsx_response(wb, f"fleetview_stream_{stamp}.xlsx")


def _tcs_report(device_id, name, days):
    days = max(1, min(int(days or 30), 90))
    return fleetview_history.get_report(device_id, name=name, days=days)


@app.route("/api/tcs/history")
def api_tcs_history():
    """Report for one vehicle: every raw packet over the shortcut window plus window totals. Fetched
    server-side from get_history_messages and cached briefly."""
    device_id = request.args.get("device_id", "").strip()
    if not device_id:
        return jsonify({"error": "device_id required"}), 400
    try:
        return jsonify(_tcs_report(device_id, request.args.get("name"), request.args.get("days", 30)))
    except Exception as e:
        return jsonify({"error": user_error(e, "Could not load this vehicle's history. Please try again shortly.")}), 502


# History report columns for the Excel export.
TCS_REPORT_DAY_COLUMNS = [
    ("Date / Time",   22, "left",   False, None),
    ("Ignition",      11, "center", False, None),
    ("Speed",         18, "left",   False, None),
    ("Odometer",      15, "right",  False, "#,##0.00"),
    ("Latitude",      13, "right",  False, "0.000000"),
    ("Longitude",     13, "right",  False, "0.000000"),
    ("Location",      44, "left",   True,  None),
]


def _tcs_report_row(d):
    spd = d.get("speed")
    status = d.get("speed_status")
    if not status:
        try:
            status = "Moving" if (spd is not None and float(spd) > 2.0) else "Parked"
        except (TypeError, ValueError):
            status = "Parked"

    if status == "Moving":
        spd_txt = f"Moving ({spd} {d.get('speed_unit','kph')})".strip()
    else:
        spd_txt = "Parked"

    odo = d.get("odometer")
    odo_val = odo if isinstance(odo, (int, float)) else (odo if odo not in (None, "") else "-")
    lat, lng = d.get("lat"), d.get("lng")
    return [
        d.get("time", "-"),
        d.get("ignition", "-"),
        spd_txt,
        odo_val,
        float(lat) if isinstance(lat, (int, float)) else (lat if lat not in (None, "") else "-"),
        float(lng) if isinstance(lng, (int, float)) else (lng if lng not in (None, "") else "-"),
        d.get("location", "-"),
    ]


@app.route("/api/tcs/history/export-xlsx")
def api_tcs_history_export():
    from openpyxl import Workbook
    device_id = request.args.get("device_id", "").strip()
    if not device_id:
        return jsonify({"error": "device_id required"}), 400
    try:
        rep = _tcs_report(device_id, request.args.get("name"), request.args.get("days", 30))
    except Exception as e:
        return jsonify({"error": user_error(e, "Could not load this vehicle's history. Please try again shortly.")}), 502

    from openpyxl.styles import Font
    w = rep["window"]
    t = rep.get("totals") or {}
    wb = Workbook()
    ws = wb.active
    ws.title = f"{str(rep['name'])[:24]} {w['days']}d"

    # summary block above the table: window totals computed from the packets
    summary = [
        ("Vehicle", rep["name"]),
        ("Period", f"{w['from']} to {w['to']} PKT ({w['days']}d shortcut)"),
        ("Packets", rep.get("total_points", len(rep["rows"]))),
        ("Distance", t.get("distance_sum") or "-"),
        ("Top speed", t.get("top_speed") or "-"),
    ]
    for r, (label, value) in enumerate(summary, start=1):
        ws.cell(row=r, column=1, value=label).font = Font(name="Arial", size=10, bold=True)
        ws.cell(row=r, column=2, value=value).font = Font(name="Arial", size=10)
    write_styled_sheet(ws, TCS_REPORT_DAY_COLUMNS, [_tcs_report_row(d) for d in rep["rows"]],
                       start_row=len(summary) + 2)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(rep["name"]))
    return xlsx_response(wb, f"tcs_report_{safe}_{w['days']}d.xlsx")


# --------------------------------------------------------------------------- TCS daily summary (/tcs/summary)

@app.route("/tcs/summary")
def tcs_summary():
    return Response(fleetview_summary_page.SUMMARY_HTML, mimetype="text/html")


def _tcs_summary_rows(day):
    """Stored summary for one day, with each vehicle's vendor / type / city taken from TCS's vehicle
    master list, else FleetView's own vehicle details (latest snapshot). None when the day is not stored."""
    snap = fleetview_store.get_summary(day)
    if snap is None:
        return None
    fv = {str(d.get("id")): d for d in fleetview_archive.get_rows().get("rows", [])}
    out = []
    for r in snap["rows"]:
        d = fv.get(str(r.get("id"))) or {}
        # read the master here too, so days stored before it existed still show the details
        fixed = fleetview_client.vehicle_details(r.get("name"))
        out.append({**r, **{k: fixed[k] or d.get(k, "") for k in ("vendor", "vehicle_type", "city")}})
        if out[-1].get("status") == "Unit Missed":   # days stored before the rename
            out[-1]["status"] = "Not Reporting"
    out.sort(key=lambda r: str(r["name"]).lower())
    return {"day": snap["day"], "built_at": snap["built_at"], "rows": out}


_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _tcs_summary_window():
    """(from, to) from ?from=&to= (a range) or ?day= (one day); None when malformed."""
    day = request.args.get("day", "").strip()
    f = request.args.get("from", "").strip() or day
    t = request.args.get("to", "").strip() or f
    if not (_DAY_RE.fullmatch(f) and _DAY_RE.fullmatch(t)):
        return None
    return (f, t) if f <= t else (t, f)


def _tcs_summary_range(f, t):
    """Per-vehicle figures over the stored days from f to t (inclusive). One day is that day's rows as
    stored; several days are summed per vehicle: KMs, travelling time, excess idle and packets add up,
    max speed is the highest, ODO start is the first day's and ODO end the last day's, and a vehicle is
    Reporting when it reported on any of the days. Days not stored in the range are skipped (the
    calendar never offers a range across a gap). None when no day in the range is stored."""
    days = [d for d in fleetview_store.summary_days() if f <= d <= t]
    if f == t or len(days) <= 1:
        data = _tcs_summary_rows(days[0] if days else f)
        if data is not None:
            data.update({"from": data["day"], "to": data["day"], "days": [data["day"]]})
            for r in data["rows"]:
                r["days_reporting"] = 1 if r.get("status") == "Reporting" else 0
                if r.get("error"):
                    r["error"] = "no data received"
        return data
    per_day = [x for x in (_tcs_summary_rows(d) for d in days) if x is not None]
    if not per_day:
        return None
    agg = {}
    for x in per_day:                                   # oldest day first
        for r in x["rows"]:
            k = str(r.get("id"))
            a = agg.get(k)
            rep = r.get("status") == "Reporting"
            if a is None:
                a = agg[k] = {**r, "km": 0.0, "travel_min": 0, "idle_min": 0, "packets": 0, "max_speed": 0,
                              "odo_start": None, "odo_end": None, "first_packet": None, "last_packet": None,
                              "days_reporting": 0, "error": None}
            a.update({kk: r.get(kk) or a.get(kk) for kk in ("name", "vendor", "vehicle_type", "city")})
            a["km"] += r.get("km") or 0
            a["travel_min"] += r.get("travel_min") or 0
            a["idle_min"] += r.get("idle_min") or 0
            a["packets"] += r.get("packets") or 0
            a["max_speed"] = max(a["max_speed"], r.get("max_speed") or 0)
            if a["odo_start"] is None and r.get("odo_start") is not None:
                a["odo_start"] = r["odo_start"]
            if r.get("odo_end") is not None:
                a["odo_end"] = r["odo_end"]
            if rep:
                a["days_reporting"] += 1
                if a["first_packet"] is None:
                    a["first_packet"] = f"{x['day']} {r.get('first_packet') or ''}".strip()
                a["last_packet"] = f"{x['day']} {r.get('last_packet') or ''}".strip()
            if r.get("error"):
                a["error"] = f"{x['day']}: no data received"
    rows = list(agg.values())
    for r in rows:
        r["km"] = round(r["km"], 2)
        r["status"] = "Reporting" if r["days_reporting"] else "Not Reporting"
    rows.sort(key=lambda r: str(r["name"]).lower())
    got = [x["day"] for x in per_day]
    return {"day": got[-1], "from": got[0], "to": got[-1], "days": got,
            "built_at": max(x["built_at"] or "" for x in per_day), "rows": rows}


@app.route("/api/tcs/summary/days")
def api_tcs_summary_days():
    """Stored summary days (oldest first) - the only days the page's calendar can pick - plus today
    (PKT, never pickable: it is built after midnight) and the job's state."""
    st = fleetview_archive.status()
    return jsonify({"days": fleetview_store.summary_days(),
                    "today": datetime.now(fleetview_archive.PKT).strftime("%Y-%m-%d"),
                    "building": st.get("summary_building"), "error": "Retrying automatically." if st.get("summary_error") else None})


@app.route("/api/tcs/summary")
def api_tcs_summary():
    w = _tcs_summary_window()
    if w is None:
        return jsonify({"error": "from=YYYY-MM-DD&to=YYYY-MM-DD (or day=YYYY-MM-DD) required"}), 400
    data = _tcs_summary_range(*w)
    if data is None:
        return jsonify({"error": f"No summary stored for {w[0]} to {w[1]}" if w[0] != w[1] else f"No summary stored for {w[0]}"}), 404
    return jsonify(data)


def _hhmm(minutes):
    m = int(minutes or 0)
    return f"{m // 60:02d}:{m % 60:02d}"


# Columns of the daily summary table and its Excel export, matching the TCS Daily Dashboard sheet.
TCS_SUMMARY_COLUMNS = [
    ("Vendor",          14, "left",   False, None),
    ("Vehicle Reg",     14, "left",   False, None),
    ("Vehicle Type",    24, "left",   False, None),
    ("City",            12, "left",   False, None),
    ("Trip ODO Start",  15, "right",  False, "#,##0.00"),
    ("Trip ODO End",    15, "right",  False, "#,##0.00"),
    ("KMs Travelled",   13, "right",  False, "#,##0.0"),
    ("Vehicle Status",  18, "center", False, None),
    ("Max Speed",       11, "right",  False, None),
    ("Travelling Time", 14, "center", False, None),
    ("Excess Idle",     12, "center", False, None),
]


@app.route("/api/tcs/summary/export-xlsx")
def api_tcs_summary_export():
    from openpyxl import Workbook
    w = _tcs_summary_window()
    data = _tcs_summary_range(*w) if w else None
    if data is None:
        return jsonify({"error": f"No summary stored for {'(no day)' if not w else w[0] if w[0] == w[1] else w[0] + ' to ' + w[1]}"}), 404
    day = data["from"] if data["from"] == data["to"] else f"{data['from']}_to_{data['to']}"
    rows = [[r["vendor"] or "-", r["name"], r["vehicle_type"] or "-", r["city"] or "-",
             r["odo_start"] if r["odo_start"] is not None else "-",
             r["odo_end"] if r["odo_end"] is not None else "-",
             r["km"] or 0, r["status"], r["max_speed"] or 0,
             _hhmm(r["travel_min"]), _hhmm(r["idle_min"])] for r in data["rows"]]
    wb = Workbook()
    ws = wb.active
    ws.title = f"TCS {day}"
    write_styled_sheet(ws, TCS_SUMMARY_COLUMNS, rows)
    return xlsx_response(wb, f"tcs_daily_summary_{day}.xlsx")


# The archive starts with the process, not with the first page load. Under waitress there may be no
# request for hours, and the whole point is that the shortcuts and the alert queue are already warm
# by the time someone opens the portal: each portal's prewarm() fills its reports._built,
# warm_payloads() fills its payloads, and the alert worker drains whatever the archive queued. Every
# call spawns one daemon thread and is idempotent, so the before_request hook above is only a fallback.
#
# Keep this a single process. _day_lock is a threading lock and drain() has no cross-process claim, so
# two processes would race on archiving a day and could send an alert twice; both caches are in memory
# as well, so a second process would serve cold. Waitress is threaded, not forking, which suits this.
#
# Werkzeug's reloader imports this module in the parent as well; only the serving child runs the job.
# --------------------------------------------------------------------------- FFC Fleet Safety (/fleet-safety)
# A Flask app of its own (ffc/), mounted here so it runs in this process and this one service. Requests
# under /fleet-safety go to it and never reach this app; it signs in with this portal's accounts (client
# "ffc") and keeps its data in Supabase's ffc schema. Without SUPABASE_DB_URL it is left off, like a
# Wialon portal without its token, and /fleet-safety answers 503 (below).
FFC_APP = None
if ffc.db.configured():
    try:
        FFC_APP = ffc.create_app(start_jobs=False)   # its archive and mail threads start with the others
        app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {ffc.URL_PREFIX: FFC_APP})
    except Exception as e:  # noqa: BLE001 - the Wialon portals still serve when FFC cannot start
        print(f"[FFC] not started: {e}")
else:
    print("[FFC] SUPABASE_DB_URL is not set in .env: the FFC Fleet Safety portal is unavailable.")


# --------------------------------------------------------------------------- TCS Trip Report (/tcs/trips)
# The standalone TCS fence-based trip report (tcs_trips/), mounted like FFC: its own Flask app and SQLite
# (wialon_output/tcs/tcs_trips.db), behind this portal's sign-in for "tcs" accounts. Its positions come
# from FleetView through fleetview_client; the Daily Summary's nightly run hands it yesterday's packets.
TCS_TRIPS_APP = None
try:
    TCS_TRIPS_APP = tcs_trips.create_app(start_jobs=False)   # its feed starts with the other jobs
    app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {tcs_trips.URL_PREFIX: TCS_TRIPS_APP})
except Exception as e:  # noqa: BLE001 - the rest of the portal still serves when it cannot start
    print(f"[TCS trips] not started: {e}")


# --------------------------------------------------------------------------- AGTL Tractor Telemetry (/agtl)
# The AGTL tractor dashboard (agtl/), mounted like FFC: its own Flask app and SQLite (agtl/telemetry.db),
# behind this portal's sign-in for "agtl" accounts. Its live data comes from the tpl_AGTL Wialon account
# through a background poller (agtl/wialon_poller.py); without AGTL_WIALON_TOKEN the poller stays off.
AGTL_APP = None
try:
    AGTL_APP = agtl.create_app(start_jobs=False)   # its poller starts with the other background jobs
    app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {agtl.URL_PREFIX: AGTL_APP})
except Exception as e:  # noqa: BLE001 - the rest of the portal still serves when it cannot start
    print(f"[AGTL] not started: {e}")


# Last, outside every mounted app, so all of them send the security headers (auth.py)
app.wsgi_app = auth.security_headers(app.wsgi_app)


@app.route(agtl.URL_PREFIX, defaults={"rest": ""})
@app.route(agtl.URL_PREFIX + "/<path:rest>")
def agtl_unavailable(rest):
    """Reached only when AGTL is not mounted: its own app answers these paths otherwise."""
    abort(503, "The AGTL Tractor Telemetry portal could not start: see the server log.")


@app.route(tcs_trips.URL_PREFIX, defaults={"rest": ""})
@app.route(tcs_trips.URL_PREFIX + "/<path:rest>")
def tcs_trips_unavailable(rest):
    """Reached only when the trip report is not mounted: its own app answers these paths otherwise."""
    abort(503, "The TCS Trip Report could not start: see the server log.")


@app.route(ffc.URL_PREFIX, defaults={"rest": ""})
@app.route(ffc.URL_PREFIX + "/<path:rest>")
def ffc_unavailable(rest):
    """Reached only when FFC is not mounted: FFC's own app answers these paths otherwise."""
    abort(503, "The FFC Fleet Safety portal is not running: set SUPABASE_DB_URL in .env and restart.")


_RELOADER_PARENT = __name__ == "__main__" and os.environ.get("WERKZEUG_RUN_MAIN") != "true"
if not _RELOADER_PARENT:
    start_background_jobs()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("\n" + "=" * 70)
    print("  Vehicle Operations & Compliance Portal (development server)")
    print(f"  Local URL: http://localhost:{port}")
    print("  Deployment: waitress-serve --host=127.0.0.1 --port=5000 --threads=8 app:app")
    print("=" * 70 + "\n")
    # Bound to localhost, not 0.0.0.0: debug=True serves the Werkzeug console, which executes Python on
    # this machine for anyone who can reach a traceback. Anything outside this box (a tunnel included)
    # should go through waitress, which has no such console.
    #
    # "stat" checks only the source files the app has loaded. The default watchdog reloader watches whole
    # folders (Python's own included) and on Windows restarts whenever any Python process writes a cache
    # file there, which killed the archive job mid-day and left the portal unreachable while it wound down.
    app.run(host="127.0.0.1", port=port, debug=True, reloader_type="stat")
