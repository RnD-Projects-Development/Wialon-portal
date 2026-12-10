"""
TCS Fence-Based Trip Report (/tcs/trips) — Flask + SQLite
==========================================================
The standalone TCS trip report, mounted inside the portal as the third tab of the TCS interface
(app.py mounts it with DispatcherMiddleware, like FFC at /fleet-safety). It signs in with the portal's
own session cookie and opens only for "tcs" accounts.

Positions no longer come from CSV uploads: feed.py pulls every vehicle's raw packets from FleetView
(the same get_history_messages call the Daily Summary uses) and re-runs fence_engine. Uploads of the
vehicle list (home pump / city overrides) and fuel transactions still work as before.
"""
import os
import sqlite3
from datetime import datetime
from functools import wraps

from flask import Flask, g, jsonify, render_template, request, redirect, url_for, abort, send_from_directory
from werkzeug.utils import secure_filename
from urllib.parse import urlparse

import auth as portal_auth   # the portal's auth.py: the portal folder is on sys.path

from . import fence_engine, feed

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = feed.DB_PATH          # wialon_output/tcs/tcs_trips.db unless TCS_TRIPS_DB is set
CLIENT = "tcs"   # the portal account client that may open this report
LOGO_DIR = os.path.join(BASE, "static", "logos")
ALLOWED = {"png", "jpg", "jpeg", "svg", "webp"}

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 12 * 3600   # Leaflet, logos: the browser keeps them 12 h instead of re-asking on every tab switch      # pick up template edits without restarting
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0      # no static caching during POC
os.makedirs(LOGO_DIR, exist_ok=True)
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)


def init_db():
    """First start: schema, engine parameters, branding and the 103 TCS platform fences. No sample data:
    vehicles and positions come from FleetView (feed.py)."""
    if os.path.exists(DB_PATH):
        return
    from . import import_fences
    con = sqlite3.connect(DB_PATH)
    try:
        con.executescript(open(os.path.join(BASE, "schema.sql"), encoding="utf-8").read())
        con.executemany("INSERT INTO params(key,value,unit,description) VALUES (?,?,?,?)",
                        [(k, v[0], v[1], v[2]) for k, v in fence_engine.DEFAULT_PARAMS.items()])
        con.executemany("INSERT INTO settings(key,value) VALUES (?,?)", [
            ("customer_name", "TCS (Pvt.) Ltd"), ("customer_unit", "Line-Haul Operations"),
            ("customer_logo", "logos/customer.png"), ("report_title", "Fence-Based Trip Report"), ("sample_data", "0")])
        fences = import_fences.load(os.path.join(BASE, "tcs_geofences.gexp"))
        con.executemany("INSERT INTO fences(code,name,city,type,lat,lon,radius_m,geojson) VALUES (:code,:name,:city,:type,:lat,:lon,:radius_m,:geojson)", fences)
        con.commit()
        print(f"[TCS trips] created {DB_PATH} with {len(fences)} fences")
    finally:
        con.close()


init_db()
feed.init_tables()


# ---------------------------------------------------------------- schema migration (safe to run every start)
NEW_COLUMNS = [("vehicles", "region", "TEXT"), ("vehicles", "home_office", "TEXT"), ("positions", "odometer", "REAL"),
               ("trips", "start_odo", "REAL"), ("trips", "end_odo", "REAL"), ("round_trips", "start_odo", "REAL"), ("round_trips", "end_odo", "REAL"),
               ("trips", "round_trip_id", "TEXT"), ("trips", "leg_no", "INTEGER"), ("trips", "start_fuel", "TEXT"),
               ("trip_stops", "kind", "TEXT NOT NULL DEFAULT 'Unauthorized'"), ("trip_stops", "fence_code", "TEXT"),
               ("fences", "geojson", "TEXT")]


def migrate():
    """Create any missing tables/columns so an older tcs_trips.db keeps working after an update."""
    if not os.path.exists(DB_PATH):
        return
    con = sqlite3.connect(DB_PATH)
    try:
        con.executescript(open(os.path.join(BASE, "schema.sql"), encoding="utf-8").read())   # CREATE TABLE IF NOT EXISTS …
        for table, col, decl in NEW_COLUMNS:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
            if cols and col not in cols:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        existing = {r[0] for r in con.execute("SELECT key FROM params")}
        con.executemany("INSERT INTO params(key,value,unit,description) VALUES (?,?,?,?)",
                        [(k, v[0], v[1], v[2]) for k, v in fence_engine.DEFAULT_PARAMS.items() if k not in existing])
        con.commit()
    finally:
        con.close()


migrate()


# ---------------------------------------------------------------- db helpers
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=30)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d is not None:
        d.close()


# ---------------------------------------------------------------- sign-in: the portal's own
@app.before_request
def gate():
    """Requests under /tcs/trips never reach the portal's own gate (auth._gate), so the same rules are
    applied here: a cross-origin write is refused, no session goes to /login, and only a TCS account
    gets in (any other is sent to its own portal home)."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and origin != "null" and urlparse(origin).netloc != request.host:
            return jsonify({"detail": "Cross-origin request refused"}), 403
    is_api = request.path.startswith("/api/")
    account = portal_auth.account_from_token(portal_auth._request_token())
    if not account:
        return (jsonify({"detail": "Not authenticated"}), 401) if is_api else redirect("/login")
    if account.get("client") != CLIENT:
        return (jsonify({"detail": "Not available for this account"}), 403) if is_api \
            else redirect(portal_auth.CLIENTS.get(account.get("client"), "/login"))
    g.current_account = account
    return None


def rows(sql, args=()):
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = db().execute(sql, args).fetchone()
    return dict(r) if r else None


def settings():
    s = {r["key"]: r["value"] for r in db().execute("SELECT key, value FROM settings")}
    s.setdefault("customer_name", "Customer")
    s.setdefault("customer_unit", "")
    s.setdefault("customer_logo", "")
    s.setdefault("report_title", "Fence-Based Trip Report")
    s.setdefault("sample_data", "0")
    s["base"] = request.script_root   # "/tcs/trips" when mounted
    s["tpl_logo"] = next((f"logos/{f}" for f in ("tpl_trakker.svg", "tpl_trakker.png") if os.path.exists(os.path.join(LOGO_DIR, f))), "")
    return s


def period():
    r = one("SELECT substr(min(start_ts),1,10) AS f, substr(max(start_ts),1,10) AS t FROM trips")
    if not r or not r["f"]:
        r = one("SELECT substr(min(ts),1,10) AS f, substr(max(ts),1,10) AS t FROM positions") or {"f": None, "t": None}
    return {"from": r["f"] or datetime.now().date().isoformat(), "to": r["t"] or datetime.now().date().isoformat()}


def date_window():
    p = period()
    return request.args.get("from", p["from"]), request.args.get("to", p["to"])


# ---------------------------------------------------------------- shaping
def shape_trip(t, stops, excs, veh):
    v = veh.get(t["vehicle_id"], {})
    return {
        "id": t["id"], "vehicle": t["vehicle_id"], "plate": v.get("plate"), "driver": v.get("driver"), "vtype": v.get("type"),
        "origin": t["origin"], "dest": t["dest"], "start": t["start_ts"], "end": t["end_ts"],
        "planKm": t["plan_km"], "km": t["actual_km"], "sla": t["sla_hours"], "tat": t["tat_hours"], "avgSpeed": t["avg_speed_kmh"],
        "status": t["status"], "origDwell": t["orig_dwell_hours"], "night": bool(t["night_departure"]),
        "via": t["via"].split(",") if t["via"] else [], "rt": t.get("round_trip_id"), "leg": t.get("leg_no"), "startFuel": t.get("start_fuel"),
        "startOdo": t.get("start_odo"), "endOdo": t.get("end_odo"),
        "stops": [{"at": s["ts"], "mins": s["minutes"], "lat": s["lat"], "lon": s["lon"], "km": round(s["km_from_origin"] or 0), "kind": s.get("kind", "Unauthorized"), "fence": s.get("fence_code")} for s in stops],
        "exceptions": [{"type": e["type"], "sev": e["severity"], "detail": e["detail"], "at": e["ts"]} for e in excs],
    }


def trip_filter_sql():
    """Build WHERE clause from query params shared by several endpoints."""
    f, t = date_window()
    where, args = ["substr(t.start_ts,1,10) BETWEEN ? AND ?"], [f, t]
    for key, col in (("origin", "t.origin"), ("dest", "t.dest"), ("vehicle", "t.vehicle_id"), ("status", "t.status")):
        if request.args.get(key):
            where.append(f"{col} = ?"); args.append(request.args[key])
    ex = request.args.get("ex")
    if ex == "__any":
        where.append("EXISTS (SELECT 1 FROM exceptions e2 WHERE e2.trip_id = t.id)")
    elif ex == "__none":
        where.append("NOT EXISTS (SELECT 1 FROM exceptions e2 WHERE e2.trip_id = t.id)")
    elif ex == "__fuel":
        where.append("(t.origin IN (SELECT code FROM fences WHERE type='Fuel') OR t.dest IN (SELECT code FROM fences WHERE type='Fuel'))")
    fuel = request.args.get("fuel")
    if fuel == "__any":
        where.append("(t.origin IN (SELECT code FROM fences WHERE type='Fuel') OR t.dest IN (SELECT code FROM fences WHERE type='Fuel'))")
    elif fuel == "__none":
        where.append("NOT (t.origin IN (SELECT code FROM fences WHERE type='Fuel') OR t.dest IN (SELECT code FROM fences WHERE type='Fuel'))")
    elif fuel:
        where.append("(t.origin = ? OR t.dest = ?)"); args.extend([fuel, fuel])
    elif ex:
        where.append("EXISTS (SELECT 1 FROM exceptions e2 WHERE e2.trip_id = t.id AND e2.type = ?)"); args.append(ex)
    return " AND ".join(where), args


# ---------------------------------------------------------------- date range picker (the portal's date_picker.py)
@app.context_processor
def _date_picker_assets():
    """The same two-month range calendar as the TCS Daily Summary (date_picker.RangePicker)."""
    try:
        import date_picker
        return {"dp_styles": date_picker.STYLES, "dp_script": date_picker.SCRIPT}
    except Exception:  # noqa: BLE001 - the page falls back to plain date inputs
        return {"dp_styles": "", "dp_script": ""}


@app.get("/api/days")
def api_days():
    """Days the report has data for (the calendar can pick only these): synced days and trip days."""
    days = {r["day"] for r in rows("SELECT day FROM synced_days")} if one(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='synced_days'") else set()
    days |= {r["d"] for r in rows("SELECT DISTINCT substr(start_ts,1,10) AS d FROM trips") if r["d"]}
    return jsonify({"days": sorted(days), "today": datetime.now().date().isoformat()})


# ---------------------------------------------------------------- pages
@app.route("/")
def index():
    return render_template("index.html", s=settings())


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    if request.method == "POST":
        d = db()
        for key in ("customer_name", "customer_unit", "report_title"):
            d.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, request.form.get(key, "").strip()))
        d.execute("INSERT INTO settings(key,value) VALUES ('sample_data',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  ("1" if request.form.get("sample_data") else "0",))
        f = request.files.get("customer_logo")
        if f and f.filename and f.filename.rsplit(".", 1)[-1].lower() in ALLOWED:
            name = "customer." + f.filename.rsplit(".", 1)[-1].lower()
            f.save(os.path.join(LOGO_DIR, name))
            d.execute("INSERT INTO settings(key,value) VALUES ('customer_logo',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (f"logos/{name}",))
        if request.form.get("remove_logo"):
            d.execute("UPDATE settings SET value='' WHERE key='customer_logo'")
        d.commit()
        return redirect(url_for("settings_page", saved=1))
    return render_template("settings.html", s=settings(), saved=request.args.get("saved"),
                           params=rows("SELECT * FROM params ORDER BY key"), sync=feed.status(), last_run=one("SELECT * FROM engine_runs ORDER BY id DESC LIMIT 1"))


@app.route("/settings/params", methods=["POST"])
def save_params():
    d = db()
    for k, v in request.form.items():
        if k.startswith("p_"):
            try:
                d.execute("UPDATE params SET value=? WHERE key=?", (float(v), k[2:]))
            except ValueError:
                pass
    d.commit()
    if request.form.get("rerun"):
        feed.run_engine()
    else:
        # RT_ANCHOR changed here: show the other home base's round trips (already built), no rebuild
        p = one("SELECT value FROM params WHERE key='RT_ANCHOR'")
        feed.switch_anchor(1 if p and p["value"] == 1 else 0)
    return redirect(url_for("settings_page", saved=1))


# ---------------------------------------------------------------- API
@app.get("/api/settings")
def api_settings():
    return jsonify(settings())


@app.get("/api/meta")
def api_meta():
    return jsonify({"period": period(), "hubs": rows("SELECT code,name,city,type,lat,lon,radius_m AS radius,geojson FROM fences ORDER BY code"),
                    "lanes": rows("SELECT origin,dest,distance_km AS km,sla_hours AS sla FROM lanes"),
                    "vehicles": rows("SELECT id,plate,type,driver,home_fence FROM vehicles ORDER BY id"),
                    "params": rows("SELECT key,value,unit,description FROM params ORDER BY key"),
                    "last_run": one("SELECT * FROM engine_runs ORDER BY id DESC LIMIT 1")})


# ---------------------------------------------------------------- /api/data cache
# Building /api/data takes ~2 s and ~3 MB (every trip with its stops and exceptions), and the page asks for it
# on every visit, so switching tabs rebuilt it each time. The built response is kept in memory per date window
# and reused until the data can have changed: a new engine run (the feed's sync ends with one; it writes in one
# transaction) or any write through this app (settings, uploads, acks). The browser revalidates with an ETag,
# so an unchanged report costs a 304, and the body is sent gzipped.
import gzip as _gzip
import hashlib as _hashlib
import threading as _threading

_DATA_CACHE = {}            # (from, to, engine run id, write gen) -> (etag, raw bytes, gzip bytes)
_DATA_LOCK = _threading.Lock()
_WRITE_GEN = [0]
_BOOT = str(os.getpid()) + str(id(_DATA_CACHE))   # a restart never reuses an old ETag


@app.after_request
def _invalidate_on_write(resp):
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and resp.status_code < 400 and not g.get("tcs_cache_ready"):
        with _DATA_LOCK:
            _WRITE_GEN[0] += 1
            _DATA_CACHE.clear()
        try:
            from . import archive
            archive.push_soon(f"{request.method} {request.path}")
        except Exception:  # noqa: BLE001 - never fail a page over the archive
            pass
    return resp


def _anchor():
    return 1 if (one("SELECT value FROM params WHERE key='RT_ANCHOR'") or {"value": 0})["value"] == 1 else 0


def _alt_ready(anchor):
    """True when the stored 'other' round-trip set is the one for `anchor`."""
    r = one("SELECT value FROM settings WHERE key='rt_alt_anchor'")
    return bool(r) and r["value"] == str(anchor) and bool(one("SELECT name FROM sqlite_master WHERE name='rt_alt'"))


def _data_key(anchor=None):
    # the home base is part of the key: switching it does not clear the cache, both variants stay ready
    f, t = date_window()
    run = one("SELECT max(id) AS id FROM engine_runs") or {"id": None}
    return (f, t, run["id"], _WRITE_GEN[0], _anchor() if anchor is None else anchor)


def _cache_put(key, resp):
    raw = resp.get_data()
    hit = ('"' + _hashlib.sha1((_BOOT + repr(key)).encode()).hexdigest()[:20] + '"', raw, _gzip.compress(raw, 5))
    with _DATA_LOCK:
        if key[3] == _WRITE_GEN[0]:          # not invalidated while building
            if len(_DATA_CACHE) >= 8:
                _DATA_CACHE.clear()
            _DATA_CACHE[key] = hit
    return hit


@app.get("/api/data")
def api_data():
    key = _data_key()
    hit = _DATA_CACHE.get(key)
    if hit is None:
        hit = _cache_put(key, _build_api_data())
    etag, raw, gz = hit
    if etag in (request.headers.get("If-None-Match") or ""):
        r = app.response_class(status=304)
    elif "gzip" in (request.headers.get("Accept-Encoding") or ""):
        r = app.response_class(gz, mimetype="application/json")
        r.headers["Content-Encoding"] = "gzip"
    else:
        r = app.response_class(raw, mimetype="application/json")
    r.headers["ETag"] = etag
    r.headers["Cache-Control"] = "private, no-cache"
    r.headers["Vary"] = "Accept-Encoding, Cookie"
    return r


_WARMER = [False]


def _warm_now():
    """Build /api/data for the window the page asks for (its default) into the cache, if not there yet."""
    with app.test_request_context("/api/data"):
        if _data_key() not in _DATA_CACHE:
            api_data()
        other = 1 - _anchor()                # and the other home base, so the toggle is a cache hit too
        k = _data_key(other)
        if k not in _DATA_CACHE and _alt_ready(other):
            _cache_put(k, _build_api_data(alt=True))


def warm_cache_async(delay=1.5):
    """Pre-build the report payload in the background after a rebuild / switch / start-up, so the next page
    open is a cache hit. Only the default window is built (the page always asks for that one; the 7d/14d/30d
    shortcuts and the calendar filter it in the browser), and the cache holds at most 8 entries."""
    def go():
        import time
        time.sleep(delay)
        try:
            _warm_now()
        except Exception as e:  # noqa: BLE001
            print(f"[TCS trips] cache warm failed: {e}")
    _threading.Thread(target=go, daemon=True, name="tcs-trips-cache-warm-now").start()


@app.before_request
def _start_warmer():
    """After each engine run, rebuild the default report window in the background, so the first visitor
    after a refresh does not wait for it either. Started by the first request (only the serving process)."""
    if _WARMER[0]:
        return
    _WARMER[0] = True

    def loop():
        import time
        while True:
            try:
                with app.test_request_context("/api/data"):
                    if _data_key() not in _DATA_CACHE:
                        api_data()
            except Exception as e:  # noqa: BLE001
                print(f"[TCS trips] cache warm failed: {e}")
            time.sleep(30)
    _threading.Thread(target=loop, daemon=True, name="tcs-trips-cache-warm").start()


# Round trips with no completed leg yet (left home base, nothing reached) are kept in the database (fuel
# matching and later legs need them) but not shown or counted anywhere on the page or in the exports.
RT_SHOWN = "coalesce(legs,0) > 0"


def _build_api_data(alt=False):
    """Everything the dashboard needs in one call (optionally bounded by ?from=&to=).
    alt=True builds it for the home base NOT selected, from rt_alt / trip_rt_alt, exactly as it will look after
    switching (fence_engine.apply_anchor), without changing the database."""
    f, t = date_window()
    rt_tab = "rt_alt" if alt else "round_trips"
    veh = {v["id"]: v for v in rows("SELECT * FROM vehicles")}
    trips = rows("SELECT * FROM trips t WHERE substr(t.start_ts,1,10) BETWEEN ? AND ? ORDER BY start_ts", (f, t))
    if alt:
        legs = {r["trip_id"]: r for r in rows("SELECT trip_id, round_trip_id, leg_no FROM trip_rt_alt")}
        for x in trips:
            lg = legs.get(x["id"])
            x["round_trip_id"], x["leg_no"] = (lg["round_trip_id"], lg["leg_no"]) if lg else (None, None)
    ids = [x["id"] for x in trips]
    stops, excs = {}, {}
    if ids:
        q = ",".join("?" * len(ids))
        for s in rows(f"SELECT * FROM trip_stops WHERE trip_id IN ({q}) ORDER BY ts", ids):
            stops.setdefault(s["trip_id"], []).append(s)
        for e in rows(f"SELECT * FROM exceptions WHERE trip_id IN ({q}) ORDER BY ts", ids):
            excs.setdefault(e["trip_id"], []).append(e)
    dwells = rows("""SELECT vehicle_id AS vehicle, fence_code AS fence, entry_ts AS entry, exit_ts AS "exit", dwell_hours AS hours, pass_through
                     FROM fence_visits WHERE exit_ts IS NOT NULL AND substr(entry_ts,1,10) BETWEEN ? AND ?""", (f, t))
    rt_cols = ", ".join(fence_engine.RT_COLS)
    rtrips = rows(f"SELECT {rt_cols} FROM {rt_tab} WHERE substr(start_ts,1,10) BETWEEN ? AND ? AND {RT_SHOWN} ORDER BY start_ts", (f, t))
    open_visits = rows("SELECT vehicle_id AS vehicle, fence_code AS fence, entry_ts AS entry FROM fence_visits WHERE exit_ts IS NULL")
    last_pos = rows("""SELECT p.vehicle_id AS vehicle, p.ts, p.lat, p.lon, p.speed_kmh AS speed, p.odometer FROM vehicles v
                       CROSS JOIN positions p ON p.vehicle_id=v.id AND p.ts=(SELECT max(ts) FROM positions WHERE vehicle_id=v.id)""")
    # (CROSS JOIN keeps SQLite on the (vehicle_id, ts) index: ~40 ms instead of 5-12 s over 7.5 M positions)
    open_trips = rows(f"SELECT {rt_cols} FROM {rt_tab} WHERE status='Open' AND {RT_SHOWN}")
    fuel = rows("""SELECT ft.*, v.plate FROM fuel_transactions ft JOIN vehicles v ON v.id=ft.vehicle_id
                   WHERE substr(ft.ts,1,10) BETWEEN ? AND ? ORDER BY ft.ts""", (f, t))
    anchor = _anchor()
    st, params = settings(), rows("SELECT key,value,unit,description FROM params ORDER BY key")
    if alt:
        anchor = 1 - anchor
        if fuel:   # fuel matched to the other set of round trips, as apply_anchor would
            m = fence_engine.fuel_matches([tuple(r.values()) for r in rows("SELECT id, vehicle_id, start_ts, end_ts FROM rt_alt")],
                                          [(x["id"], x["vehicle_id"], x["ts"]) for x in fuel], fence_engine.load_params(db()))
            for x in fuel:
                x["round_trip_id"], x["match_note"] = m.get(x["id"], (None, None))
        st = dict(st, rt_active_anchor=str(anchor), rt_alt_anchor=str(1 - anchor))
        params = [dict(p, value=float(anchor)) if p["key"] == "RT_ANCHOR" else p for p in params]
    return jsonify({"period": {"from": f, "to": t}, "fullPeriod": period(), "settings": st, "roundTrips": rtrips, "fuel": fuel, "openVisits": open_visits, "lastPos": last_pos, "openRoundTrips": open_trips, "acks": rows("SELECT key, acked_at FROM alert_acks"), "anchor": "office" if anchor == 1 else "pump",
                    "hubs": rows("SELECT code,name,city,type,lat,lon,radius_m AS radius,geojson FROM fences ORDER BY code"),
                    "lanes": rows("SELECT origin,dest,distance_km AS km,sla_hours AS sla FROM lanes"),
                    "vehicles": rows("SELECT id,plate,type,driver,home_fence,region,home_office FROM vehicles ORDER BY id"),
                    "trips": [shape_trip(x, stops.get(x["id"], []), excs.get(x["id"], []), veh) for x in trips],
                    "dwells": dwells, "params": params,
                    "last_run": one("SELECT * FROM engine_runs ORDER BY id DESC LIMIT 1")})


@app.get("/api/trips")
def api_trips():
    where, args = trip_filter_sql()
    veh = {v["id"]: v for v in rows("SELECT * FROM vehicles")}
    limit = min(int(request.args.get("limit", 500)), 5000); offset = int(request.args.get("offset", 0))
    total = one(f"SELECT count(*) AS n FROM trips t WHERE {where}", args)["n"]
    trips = rows(f"SELECT * FROM trips t WHERE {where} ORDER BY start_ts DESC LIMIT ? OFFSET ?", args + [limit, offset])
    out = []
    for x in trips:
        out.append(shape_trip(x, rows("SELECT * FROM trip_stops WHERE trip_id=? ORDER BY ts", (x["id"],)),
                              rows("SELECT * FROM exceptions WHERE trip_id=? ORDER BY ts", (x["id"],)), veh))
    return jsonify({"total": total, "limit": limit, "offset": offset, "trips": out})


@app.get("/api/trips/<tid>")
def api_trip(tid):
    x = one("SELECT * FROM trips WHERE id=?", (tid,))
    if not x:
        abort(404)
    veh = {v["id"]: v for v in rows("SELECT * FROM vehicles WHERE id=?", (x["vehicle_id"],))}
    t = shape_trip(x, rows("SELECT * FROM trip_stops WHERE trip_id=? ORDER BY ts", (tid,)),
                   rows("SELECT * FROM exceptions WHERE trip_id=? ORDER BY ts", (tid,)), veh)
    t["originVisit"] = one("SELECT * FROM fence_visits WHERE vehicle_id=? AND fence_code=? AND exit_ts=?", (x["vehicle_id"], x["origin"], x["start_ts"]))
    t["track"] = rows("SELECT ts,lat,lon,speed_kmh FROM positions WHERE vehicle_id=? AND ts BETWEEN ? AND ? ORDER BY ts",
                      (x["vehicle_id"], x["start_ts"], x["end_ts"] or x["start_ts"]))
    return jsonify(t)


@app.get("/api/lanes/summary")
def api_lanes_summary():
    where, args = trip_filter_sql()
    return jsonify(rows(f"""
        SELECT t.origin, t.dest, t.origin||'→'||t.dest AS lane, count(*) AS trips, l.distance_km AS plan_km, l.sla_hours AS sla,
               round(avg(t.tat_hours),2) AS avg_tat, round(max(t.tat_hours),2) AS max_tat,
               round(100.0*sum(t.status='On Time')/nullif(sum(t.status<>'Open / Outside Fence'),0),1) AS on_time_pct,
               sum(t.status='SLA Breach') AS breaches, round(avg(t.avg_speed_kmh),1) AS avg_speed,
               (SELECT count(*) FROM exceptions e JOIN trips x ON x.id=e.trip_id WHERE x.origin=t.origin AND x.dest=t.dest) AS exceptions
        FROM trips t LEFT JOIN lanes l ON l.origin=t.origin AND l.dest=t.dest
        WHERE {where} AND t.dest IS NOT NULL GROUP BY t.origin, t.dest ORDER BY trips DESC""", args))


@app.get("/api/hubs/dwell")
def api_hubs_dwell():
    f, t = date_window()
    turn = one("SELECT value FROM params WHERE key='TURNAROUND_H'")["value"]
    return jsonify(rows("""
        SELECT v.fence_code AS code, f.name, f.type, count(*) AS visits, count(DISTINCT v.vehicle_id) AS vehicles,
               round(avg(v.dwell_hours),2) AS avg_dwell, round(max(v.dwell_hours),2) AS max_dwell,
               sum(v.dwell_hours > ?) AS over_plan, sum(v.pass_through) AS pass_throughs
        FROM fence_visits v JOIN fences f ON f.code=v.fence_code
        WHERE v.exit_ts IS NOT NULL AND substr(v.entry_ts,1,10) BETWEEN ? AND ? GROUP BY v.fence_code ORDER BY visits DESC""", (turn, f, t)))


@app.get("/api/exceptions")
def api_exceptions():
    where, args = trip_filter_sql()
    if request.args.get("type"):
        where += " AND e.type = ?"; args.append(request.args["type"])
    limit = min(int(request.args.get("limit", 500)), 5000)
    return jsonify(rows(f"""SELECT e.*, t.origin||'→'||coalesce(t.dest,'?') AS lane, v.plate, v.driver
                            FROM exceptions e JOIN trips t ON t.id=e.trip_id JOIN vehicles v ON v.id=e.vehicle_id
                            WHERE {where} ORDER BY e.ts DESC LIMIT ?""", args + [limit]))


@app.post("/api/positions")
def api_positions():
    """Bulk ingest raw positions: JSON list of {vehicle_id, ts, lat, lon, speed_kmh, ignition}."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, list):
        return jsonify({"error": "expected a JSON array"}), 400
    db().executemany("INSERT INTO positions(vehicle_id,ts,lat,lon,speed_kmh,ignition,odometer) VALUES (?,?,?,?,?,?,?)",
                     [(p["vehicle_id"], p["ts"], p["lat"], p["lon"], p.get("speed_kmh", 0), p.get("ignition", 1), p.get("odometer")) for p in data])
    db().commit()
    return jsonify({"inserted": len(data)})


@app.post("/api/vehicles")
def api_vehicles():
    """Upsert vehicles: JSON list of {id, plate, type, driver, home_fence}."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, list):
        return jsonify({"error": "expected a JSON array"}), 400
    db().executemany("""INSERT INTO vehicles(id,plate,type,driver,home_fence) VALUES (:id,:plate,:type,:driver,:home_fence)
                        ON CONFLICT(id) DO UPDATE SET plate=excluded.plate,type=excluded.type,driver=excluded.driver,home_fence=excluded.home_fence""",
                     [{"id": v["id"], "plate": v["plate"], "type": v.get("type"), "driver": v.get("driver"), "home_fence": v.get("home_fence")} for v in data])
    db().commit()
    return jsonify({"upserted": len(data), "vehicles": one("SELECT count(*) AS n FROM vehicles")["n"]})


@app.get("/api/vehicles")
def api_vehicles_get():
    return jsonify(rows("SELECT * FROM vehicles ORDER BY id"))


# ---------------------------------------------------------------- vehicle list upload (vehicle-wise city / home pump)
CITY_ALIASES = {"KHI": ["karachi", "khi", "kar"], "HDD": ["hyderabad", "hdd", "hyd"], "SKZ": ["sukkur", "skz", "suk"],
                "RWP": ["rawalpindi", "islamabad", "rwp", "isb", "pindi"], "LHE": ["lahore", "lhe", "lhr"], "FSD": ["faisalabad", "fsd", "lyallpur"],
                "MUX": ["multan", "mux", "mul"], "PEW": ["peshawar", "pew", "psh"], "GUJ": ["gujranwala", "guj"], "RYK": ["rahim yar khan", "ryk"],
                "QTA": ["quetta", "qta"], "DGK": ["dera ghazi khan", "dgk", "dg khan"], "SWL": ["sahiwal", "swl"], "BHV": ["bahawalpur", "bhv", "bwp"]}
VEH_COLS = {"plate": ["plate", "vehicle", "vehicle no", "vehicle number", "reg", "registration", "reg no", "vehicle_id", "id"],
            "driver": ["driver", "driver name"], "type": ["type", "vehicle type", "model", "make"],
            "region": ["city", "region", "home city", "base", "station", "home station", "home"],
            "home_pump": ["home pump", "pump", "fuel station", "fuel fence", "home fuel", "home_fence"]}


def resolve_home_pump(region_text, pump_text=None):
    """Map a city/region (or explicit pump name/code) to a Fuel fence code and the office in that city."""
    fences = rows("SELECT code, name, type, city FROM fences")
    pumps = [f for f in fences if f["type"] == "Fuel"]
    offices = [f for f in fences if f["type"] != "Fuel"]
    pump, office = None, None
    if pump_text:
        pt = str(pump_text).strip().upper()
        pump = next((f for f in pumps if f["code"].upper() == pt or f["name"].upper() == pt), None) or \
               next((f for f in pumps if pt in f["name"].upper() or pt in f["code"].upper()), None)
    city = None
    if region_text:
        rt = str(region_text).strip().lower()
        city = next((c for c, al in CITY_ALIASES.items() if rt in al or any(a in rt for a in al)), None)
        if not city and rt.upper() in {f["city"] for f in fences}:
            city = rt.upper()
    if city:
        if not pump:
            pump = next((f for f in pumps if f["city"] == city), None)
        office = next((f for f in offices if f["city"] == city and ("HO" in f["code"] or "APO" in f["code"] or "KHANNA" in f["code"])), None) or \
                 next((f for f in offices if f["city"] == city), None)
    return (pump["code"] if pump else None), (office["code"] if office else None), city


@app.post("/vehicles/upload")
def vehicles_upload():
    """Upload the vehicle list (xlsx/csv): Plate, Driver, Type, City/Region, [Home pump]. Upsert by plate."""
    import csv, io, re as _re
    from openpyxl import load_workbook
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "no file"}), 400
    name = f.filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        ws = load_workbook(f, data_only=True, read_only=True).active
        data = [list(r) for r in ws.iter_rows(values_only=True)]
    elif name.endswith(".csv"):
        data = list(csv.reader(io.StringIO(f.read().decode("utf-8-sig"))))
    else:
        return jsonify({"error": "upload an .xlsx or .csv file"}), 400
    data = [r for r in data if r and any(c not in (None, "") for c in r)]

    def col(hdr, key):
        hl = [str(h or "").strip().lower() for h in hdr]
        for c in VEH_COLS[key]:
            if c in hl:
                return hl.index(c)
        for i, h in enumerate(hl):
            if any(c in h for c in VEH_COLS[key]):
                return i
        return None
    hi = next((i for i, r in enumerate(data[:10]) if col(r, "plate") is not None and col(r, "region") is not None), None)
    if hi is None:
        return jsonify({"error": "could not find a header row with Plate/Vehicle and City/Region columns"}), 400
    hdr = data[hi]; ci = {k: col(hdr, k) for k in VEH_COLS}
    existing = {v["plate"].upper().replace(" ", "").replace("-", ""): v for v in rows("SELECT * FROM vehicles")}
    n_ids = one("SELECT count(*) AS n FROM vehicles")["n"]
    ups, nopump, errors = 0, [], []
    for r in data[hi + 1:]:
        try:
            plate = str(r[ci["plate"]] or "").strip()
            if not plate:
                continue
            key = plate.upper().replace(" ", "").replace("-", "")
            region = r[ci["region"]] if ci["region"] is not None else None
            pump_text = r[ci["home_pump"]] if ci["home_pump"] is not None else None
            pump, office, city = resolve_home_pump(region, pump_text)
            if not pump:
                nopump.append(f"{plate} ({region})")
            cur = existing.get(key)
            vid = cur["id"] if cur else f"V{n_ids + 1:02d}"
            if not cur:
                n_ids += 1
            db().execute("""INSERT INTO vehicles(id,plate,type,driver,home_fence,region,home_office) VALUES (?,?,?,?,?,?,?)
                            ON CONFLICT(id) DO UPDATE SET plate=excluded.plate,type=coalesce(excluded.type,vehicles.type),driver=coalesce(excluded.driver,vehicles.driver),
                            home_fence=excluded.home_fence,region=excluded.region,home_office=excluded.home_office""",
                         (vid, plate, (str(r[ci["type"]]).strip() if ci["type"] is not None and r[ci["type"]] not in (None, "") else None),
                          (str(r[ci["driver"]]).strip() if ci["driver"] is not None and r[ci["driver"]] not in (None, "") else None),
                          pump, (str(region).strip() if region not in (None, "") else None), office))
            ups += 1
        except Exception as ex:
            errors.append(f"row {data.index(r)+1}: {ex}")
    db().commit()
    rerun = bool(request.form.get("rerun"))
    if rerun:
        feed.run_engine()
    return jsonify({"upserted": ups, "no_home_pump": nopump[:30], "errors": errors[:20], "engine_rerun": rerun})


@app.get("/vehicles/template.xlsx")
def vehicles_template():
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from flask import send_file
    wb = Workbook(); ws = wb.active; ws.title = "Vehicles"
    ws.append(["Plate", "Driver", "Vehicle Type", "City / Region", "Home Pump (optional)"])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="E8343A")
    ws.append(["JU-4471", "M. Ashraf", "Prime Mover 40ft", "Karachi", "TOTAL PARCO KHI APO"])
    ws.append(["LES-8821", "Rashid Ali", "Mazda 20ft", "Lahore", ""])
    ws.append(["SKR-1198", "Jameel Abbasi", "Hino 24ft", "Sukkur", "FUEL-SKZ-1"])
    ws2 = wb.create_sheet("Fuel fences"); ws2.append(["Code", "Name", "City"])
    for p in rows("SELECT code, name, city FROM fences WHERE type='Fuel' ORDER BY code"):
        ws2.append([p["code"], p["name"], p["city"]])
    for col, w in zip("ABCDE", (14, 18, 18, 16, 26)):
        ws.column_dimensions[col].width = w
    buf = BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="vehicle_list_template.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/lanes")
def api_lanes():
    """Upsert lanes: JSON list of {origin, dest, distance_km, sla_hours}. Add 'both_ways': true to insert the reverse lane too."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, list):
        return jsonify({"error": "expected a JSON array"}), 400
    n = 0
    for l in data:
        pairs = [(l["origin"], l["dest"])] + ([(l["dest"], l["origin"])] if l.get("both_ways") else [])
        for o, d in pairs:
            db().execute("""INSERT INTO lanes(origin,dest,distance_km,sla_hours) VALUES (?,?,?,?)
                            ON CONFLICT(origin,dest) DO UPDATE SET distance_km=excluded.distance_km,sla_hours=excluded.sla_hours""", (o, d, l["distance_km"], l["sla_hours"]))
            n += 1
    db().commit()
    return jsonify({"upserted": n})


@app.get("/api/fences")
def api_fences_get():
    return jsonify(rows("SELECT code,name,city,type,lat,lon,radius_m,geojson FROM fences ORDER BY code"))


@app.post("/api/fences/import")
def api_fences_import():
    """Import a platform geofence export (.gexp JSON body). Existing codes are updated, new ones added."""
    import json as _json, tempfile
    body = request.get_data(as_text=True)
    with tempfile.NamedTemporaryFile("w", suffix=".gexp", delete=False, encoding="utf-8") as f:
        f.write(body); path = f.name
    try:
        from . import import_fences
        fences = import_fences.load(path)
    finally:
        os.remove(path)
    db().executemany("""INSERT INTO fences(code,name,city,type,lat,lon,radius_m,geojson) VALUES (:code,:name,:city,:type,:lat,:lon,:radius_m,:geojson)
                        ON CONFLICT(code) DO UPDATE SET name=excluded.name,city=excluded.city,type=excluded.type,lat=excluded.lat,lon=excluded.lon,radius_m=excluded.radius_m,geojson=excluded.geojson""", fences)
    db().commit()
    return jsonify({"imported": len(fences), "codes": [f["code"] for f in fences]})


@app.get("/api/roundtrips")
def api_roundtrips():
    f, t = date_window()
    where, args = ["substr(r.start_ts,1,10) BETWEEN ? AND ?", "coalesce(r.legs,0) > 0"], [f, t]
    if request.args.get("vehicle"):
        where.append("r.vehicle_id = ?"); args.append(request.args["vehicle"])
    if request.args.get("status"):
        where.append("r.status = ?"); args.append(request.args["status"])
    out = rows(f"""SELECT r.*, v.plate, v.driver,
                          (SELECT sum(liters) FROM fuel_transactions ft WHERE ft.round_trip_id=r.id) AS liters,
                          (SELECT sum(amount) FROM fuel_transactions ft WHERE ft.round_trip_id=r.id) AS amount
                   FROM round_trips r JOIN vehicles v ON v.id=r.vehicle_id WHERE {' AND '.join(where)} ORDER BY r.start_ts DESC""", args)
    veh = {v["id"]: v for v in rows("SELECT * FROM vehicles")}
    for r in out:
        legs = rows("SELECT * FROM trips WHERE round_trip_id=? ORDER BY start_ts", (r["id"],))
        r["legs_detail"] = [shape_trip(x, rows("SELECT * FROM trip_stops WHERE trip_id=? ORDER BY ts", (x["id"],)),
                                       rows("SELECT * FROM exceptions WHERE trip_id=? ORDER BY ts", (x["id"],)), veh) for x in legs]
    return jsonify(out)


# ---------------------------------------------------------------- fuel transactions (Excel / CSV upload)
FUEL_COLS = {"vehicle": ["vehicle_id", "vehicle", "plate", "reg", "registration", "reg no", "vehicle no", "vehicle number"],
             "ts": ["ts", "datetime", "date time", "date", "timestamp", "time", "transaction date", "fuel date"],
             "time": ["time", "transaction time"],
             "station": ["station", "fuel station", "pump", "site", "location", "filling station"],
             "liters": ["liters", "litres", "ltr", "ltrs", "qty", "quantity", "volume", "fuel qty", "fuel (ltr)"],
             "amount": ["amount", "amount (pkr)", "pkr", "rs", "cost", "value", "total", "fuel amount"]}


def _col(headers, key):
    hl = [str(h or "").strip().lower() for h in headers]
    for cand in FUEL_COLS[key]:
        if cand in hl:
            return hl.index(cand)
    for i, h in enumerate(hl):
        if any(c in h for c in FUEL_COLS[key]):
            return i
    return None


def _parse_ts(v, tv=None):
    from datetime import datetime as _dt, date as _d, time as _t
    if isinstance(v, _dt):
        d = v
    elif isinstance(v, _d):
        d = _dt(v.year, v.month, v.day)
    else:
        s = str(v).strip().replace("/", "-")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y %H:%M", "%d-%b-%Y"):
            try:
                d = _dt.strptime(s, fmt); break
            except ValueError:
                continue
        else:
            raise ValueError(f"unrecognised date: {v}")
    if tv is not None and d.hour == 0 and d.minute == 0:
        if isinstance(tv, _t):
            d = d.replace(hour=tv.hour, minute=tv.minute)
        elif isinstance(tv, _dt):
            d = d.replace(hour=tv.hour, minute=tv.minute)
        else:
            try:
                hh, mm = str(tv).strip().split(":")[:2]; d = d.replace(hour=int(hh), minute=int(mm))
            except Exception:
                pass
    return d.isoformat(timespec="minutes")


@app.post("/fuel/upload")
def fuel_upload():
    """Upload vehicle-wise fuel transactions (xlsx/csv). Columns (any order, flexible names):
    vehicle/plate, date[/time], liters, amount, [station]. Rows for unknown vehicles are reported, not inserted."""
    import csv, io
    from openpyxl import load_workbook
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "no file"}), 400
    name = f.filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        wb = load_workbook(f, data_only=True, read_only=True); ws = wb.active
        data = [list(r) for r in ws.iter_rows(values_only=True)]
    elif name.endswith(".csv"):
        data = list(csv.reader(io.StringIO(f.read().decode("utf-8-sig"))))
    else:
        return jsonify({"error": "upload an .xlsx or .csv file"}), 400
    data = [r for r in data if r and any(c not in (None, "") for c in r)]
    if not data:
        return jsonify({"error": "empty file"}), 400
    # header row = first row that has a vehicle and a litres column
    hi = next((i for i, r in enumerate(data[:10]) if _col(r, "vehicle") is not None and _col(r, "liters") is not None), None)
    if hi is None:
        return jsonify({"error": "could not find header row — need columns like Vehicle/Plate, Date, Liters, Amount"}), 400
    hdr = data[hi]; ci = {k: _col(hdr, k) for k in FUEL_COLS}
    if ci["ts"] is None or ci["amount"] is None:
        return jsonify({"error": f"missing Date or Amount column; headers seen: {[str(h) for h in hdr]}"}), 400
    vehicles = {v["id"]: v["id"] for v in rows("SELECT id FROM vehicles")}
    plates = {v["plate"].upper().replace(" ", "").replace("-", ""): v["id"] for v in rows("SELECT id, plate FROM vehicles")}
    ins, skipped, errors = [], [], []
    for r in data[hi + 1:]:
        try:
            vraw = str(r[ci["vehicle"]] or "").strip(); key = vraw.upper().replace(" ", "").replace("-", "")
            vid = vehicles.get(vraw) or plates.get(key)
            if not vid:
                skipped.append(vraw); continue
            tsv = _parse_ts(r[ci["ts"]], r[ci["time"]] if ci["time"] is not None and ci["time"] != ci["ts"] else None)
            liters = float(str(r[ci["liters"]]).replace(",", "")); amount = float(str(r[ci["amount"]]).replace(",", ""))
            station = str(r[ci["station"]]).strip() if ci["station"] is not None and r[ci["station"]] not in (None, "") else None
            ins.append((vid, tsv, station, liters, amount, f.filename))
        except Exception as ex:
            errors.append(f"row {data.index(r)+1}: {ex}")
    if request.form.get("replace"):
        db().execute("DELETE FROM fuel_transactions")
    db().executemany("INSERT INTO fuel_transactions(vehicle_id,ts,station,liters,amount,source_file) VALUES (?,?,?,?,?,?)", ins)
    db().commit()
    fence_engine.match_fuel_transactions(db(), fence_engine.load_params(db())); db().commit()
    matched = one("SELECT count(*) AS n FROM fuel_transactions WHERE round_trip_id IS NOT NULL")["n"]
    total = one("SELECT count(*) AS n FROM fuel_transactions")["n"]
    return jsonify({"inserted": len(ins), "skipped_unknown_vehicle": sorted(set(skipped)), "errors": errors[:20],
                    "total": total, "matched": matched})


@app.get("/fuel/template.xlsx")
def fuel_template():
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from flask import send_file
    wb = Workbook(); ws = wb.active; ws.title = "Fuel"
    ws.append(["Vehicle (plate or id)", "Date", "Time", "Station", "Liters", "Amount (PKR)"])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="E8343A")
    for v in rows("SELECT plate FROM vehicles ORDER BY id LIMIT 3"):
        ws.append([v["plate"], "2026-11-01", "08:30", "TOTAL PARCO KHI APO", 180, 48600])
    for col, w in zip("ABCDEF", (22, 14, 10, 30, 10, 14)):
        ws.column_dimensions[col].width = w
    buf = BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="fuel_upload_template.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/fuel")
def api_fuel():
    f, t = date_window()
    return jsonify(rows("""SELECT ft.*, v.plate, v.driver FROM fuel_transactions ft JOIN vehicles v ON v.id=ft.vehicle_id
                           WHERE substr(ft.ts,1,10) BETWEEN ? AND ? ORDER BY ft.ts DESC""", (f, t)))


@app.delete("/api/fuel")
def api_fuel_delete():
    db().execute("DELETE FROM fuel_transactions"); db().commit()
    return jsonify({"deleted": True})


@app.get("/api/settings/anchor")
def api_anchor_get():
    return jsonify({"anchor": "office" if (one("SELECT value FROM params WHERE key='RT_ANCHOR'") or {"value": 0})["value"] == 1 else "pump"})


@app.post("/api/settings/anchor")
def api_anchor_set():
    """Select where round trips start/end: 'pump' (vehicle's home fuel pump) or 'office' (designated office). Re-runs the engine."""
    d = request.get_json(force=True, silent=True) or {}
    val = 1 if d.get("anchor") == "office" else 0
    # The engine builds the round trips for both home bases in every run, so switching only swaps the
    # stored sets (well under a second). Only data built before that change needs one engine run.
    res = feed.switch_anchor(val)
    if res.get("swapped"):
        # nothing else changed: both home bases' reports stay cached (the home base is part of the key)
        _warm_now()
        g.tcs_cache_ready = True
        try:
            from . import archive
            archive.push_soon("home base switch")
        except Exception:  # noqa: BLE001
            pass
    return jsonify({"anchor": "office" if val else "pump", **res})


@app.get("/api/alerts/acks")
def api_acks():
    return jsonify(rows("SELECT * FROM alert_acks"))


@app.post("/api/alerts/ack")
def api_ack():
    d = request.get_json(force=True, silent=True) or {}
    if not d.get("key"):
        return jsonify({"error": "key required"}), 400
    if d.get("undo"):
        db().execute("DELETE FROM alert_acks WHERE key=?", (d["key"],))
    else:
        db().execute("INSERT INTO alert_acks(key,acked_at,note) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET acked_at=excluded.acked_at,note=excluded.note",
                     (d["key"], datetime.now().isoformat(timespec="minutes"), d.get("note")))
    db().commit()
    return jsonify(rows("SELECT * FROM alert_acks"))


@app.post("/api/engine/run")
def api_engine_run():
    return jsonify(feed.run_engine())


@app.get("/api/sync/status")
def api_sync_status():
    """FleetView feed: running?, last sync, synced days, position / vehicle counts."""
    return jsonify(feed.status())


@app.post("/api/sync")
def api_sync():
    """Sync now: vehicles, missing days, today, then the engine. Runs in the background."""
    started = feed.sync_async(include_today=True)
    return jsonify({"started": started, "status": feed.status()}), (202 if started else 409)


@app.get("/api/params")
def api_params():
    return jsonify(rows("SELECT * FROM params ORDER BY key"))


@app.put("/api/params")
def api_params_put():
    d = request.get_json(force=True, silent=True) or {}
    for k, v in d.items():
        db().execute("UPDATE params SET value=? WHERE key=?", (float(v), k))
    db().commit()
    return jsonify(rows("SELECT * FROM params ORDER BY key"))


# ---------------------------------------------------------------- Excel export
@app.get("/export/xlsx")
def export_xlsx():
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    from flask import send_file

    where, args = trip_filter_sql()
    f, t = date_window()
    s = settings()
    wb = Workbook()
    hdr_fill, hdr_font = PatternFill("solid", fgColor="E8343A"), Font(bold=True, color="FFFFFF")

    def sheet(title, columns, data, first=False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title[:31]
        ws.append([f"{s['customer_name']} — {s['report_title']}  |  {f} to {t}  |  TPL Trakker"])
        ws["A1"].font = Font(bold=True, size=12)
        ws.append([])
        ws.append(columns)
        for c in ws[3]:
            c.fill, c.font, c.alignment = hdr_fill, hdr_font, Alignment(vertical="center")
        for row in data:
            ws.append(row)
        ws.freeze_panes = "A4"
        ws.auto_filter.ref = f"A3:{get_column_letter(len(columns))}{max(3, 3 + len(data))}"
        for i, col in enumerate(columns, 1):
            width = max([len(str(col))] + [len(str(r[i - 1])) for r in data[:500] if r[i - 1] is not None]) + 2
            ws.column_dimensions[get_column_letter(i)].width = min(max(width, 8), 60)
        return ws

    trips = rows(f"""SELECT t.id, t.round_trip_id, t.leg_no, t.start_fuel, t.start_odo, t.end_odo, t.start_ts, t.end_ts, t.origin, t.dest, v.plate, v.driver, v.type AS vtype, t.plan_km, t.actual_km, t.sla_hours, t.tat_hours,
                            t.avg_speed_kmh, t.orig_dwell_hours, t.status, t.night_departure, t.via,
                            (SELECT count(*) FROM exceptions e WHERE e.trip_id=t.id) AS exc,
                            (SELECT count(*) FROM trip_stops s WHERE s.trip_id=t.id AND s.kind='Unauthorized') AS stops,
                            (SELECT group_concat(code, '; ') FROM fences WHERE type='Fuel' AND code IN (t.origin, t.dest)) AS fuel_stops
                     FROM trips t JOIN vehicles v ON v.id=t.vehicle_id WHERE {where} ORDER BY t.start_ts""", args)
    sheet("Trips", ["Vehicle", "Driver", "Start (fence exit)", "End (fence entry)", "Origin", "Destination", "Leg #", "Start ODO", "End ODO", "Vehicle type", "Planned km", "Actual km",
                    "SLA h", "TAT h", "Avg km/h", "Origin dwell h", "Status", "Night departure", "Via", "Touches pump", "Pump fence", "Exceptions", "Unauthorized stops", "System ref (leg)", "System ref (round trip)"],
          [[x["plate"], x["driver"], x["start_ts"], x["end_ts"], x["origin"], x["dest"], x["leg_no"], x["start_odo"], x["end_odo"], x["vtype"], x["plan_km"], x["actual_km"], x["sla_hours"], x["tat_hours"],
            x["avg_speed_kmh"], x["orig_dwell_hours"], x["status"], "Yes" if x["night_departure"] else "No", x["via"], "Yes" if x["fuel_stops"] else "No", x["fuel_stops"], x["exc"], x["stops"], x["id"], x["round_trip_id"]] for x in trips], first=True)

    rts = rows("""SELECT r.*, v.plate, v.driver, (SELECT sum(liters) FROM fuel_transactions ft WHERE ft.round_trip_id=r.id) AS liters,
                         (SELECT sum(amount) FROM fuel_transactions ft WHERE ft.round_trip_id=r.id) AS amount
                  FROM round_trips r JOIN vehicles v ON v.id=r.vehicle_id WHERE substr(r.start_ts,1,10) BETWEEN ? AND ? AND coalesce(r.legs,0) > 0 ORDER BY r.start_ts""", (f, t))
    sheet("Round Trips", ["Vehicle", "Driver", "Home office", "Home base (start)", "Start", "Home base (end)", "End", "Start ODO", "End ODO", "Hours", "Legs", "km", "On-time legs", "SLA breach legs", "Exceptions", "Liters", "Amount (PKR)", "km / L", "PKR / km", "Status", "System ref"],
          [[x["plate"], x["driver"], x["home_fence"], x["start_fence"], x["start_ts"], x["end_fence"], x["end_ts"], x["start_odo"], x["end_odo"], x["hours"], x["legs"], x["km"], x["on_time_legs"], x["breach_legs"], x["exceptions"],
            x["liters"], x["amount"], round(x["km"] / x["liters"], 2) if x["liters"] else None, round(x["amount"] / x["km"], 1) if x["amount"] and x["km"] else None, x["status"], x["id"]] for x in rts])
    fuel = rows("""SELECT ft.*, v.plate, v.driver FROM fuel_transactions ft JOIN vehicles v ON v.id=ft.vehicle_id WHERE substr(ft.ts,1,10) BETWEEN ? AND ? ORDER BY ft.ts""", (f, t))
    rt_start = {r["id"]: r["start_ts"] for r in rows("SELECT id, start_ts FROM round_trips")}
    sheet("Fuel Transactions", ["When", "Vehicle", "Driver", "Station", "Liters", "Amount (PKR)", "Round trip started", "Match", "System ref"],
          [[x["ts"], x["plate"], x["driver"], x["station"], x["liters"], x["amount"], rt_start.get(x["round_trip_id"]), x["match_note"], x["round_trip_id"]] for x in fuel])
    vf = rows("""SELECT v.id, v.plate, v.driver, v.region, v.home_fence, count(r.id) AS rts, round(coalesce(sum(r.km),0),1) AS km,
                        (SELECT sum(liters) FROM fuel_transactions ft WHERE ft.vehicle_id=v.id AND substr(ft.ts,1,10) BETWEEN ? AND ?) AS liters,
                        (SELECT sum(amount) FROM fuel_transactions ft WHERE ft.vehicle_id=v.id AND substr(ft.ts,1,10) BETWEEN ? AND ?) AS amount
                 FROM vehicles v LEFT JOIN round_trips r ON r.vehicle_id=v.id AND substr(r.start_ts,1,10) BETWEEN ? AND ? AND coalesce(r.legs,0) > 0 GROUP BY v.id ORDER BY v.id""", (f, t, f, t, f, t))
    sheet("Vehicle Fuel Summary", ["Vehicle", "Driver", "City / Region", "Home pump", "Round trips", "km", "Liters", "Amount (PKR)", "km / L", "PKR / km"],
          [[x["plate"], x["driver"], x["region"], x["home_fence"], x["rts"], x["km"], x["liters"], x["amount"], round(x["km"] / x["liters"], 2) if x["liters"] and x["km"] else None, round(x["amount"] / x["km"], 1) if x["amount"] and x["km"] else None] for x in vf])

    lanes = rows(f"""SELECT t.origin||'→'||t.dest AS lane, fo.city||' → '||fd.city AS corridor, l.distance_km, count(*) AS n, l.sla_hours,
                            round(avg(t.tat_hours),2) AS avg_tat, round(max(t.tat_hours),2) AS max_tat,
                            round(100.0*sum(t.status='On Time')/nullif(sum(t.status<>'Open / Outside Fence'),0),1) AS on_time,
                            sum(t.status='SLA Breach') AS breaches, round(avg(t.avg_speed_kmh),1) AS spd
                     FROM trips t LEFT JOIN lanes l ON l.origin=t.origin AND l.dest=t.dest JOIN fences fo ON fo.code=t.origin JOIN fences fd ON fd.code=t.dest
                     WHERE {where} AND t.dest IS NOT NULL GROUP BY t.origin, t.dest ORDER BY n DESC""", args)
    sheet("Lanes & SLA", ["Lane", "Corridor", "Planned km", "Trips", "SLA h", "Avg TAT h", "Max TAT h", "On-time %", "SLA breaches", "Avg km/h"],
          [[x["lane"], x["corridor"], x["distance_km"], x["n"], x["sla_hours"], x["avg_tat"], x["max_tat"], x["on_time"], x["breaches"], x["spd"]] for x in lanes])

    turn = one("SELECT value FROM params WHERE key='TURNAROUND_H'")["value"]
    hubs = rows("""SELECT v.fence_code, fc.name, fc.type, count(*) AS n, count(DISTINCT v.vehicle_id) AS veh, round(avg(v.dwell_hours),2) AS avg_d,
                          round(max(v.dwell_hours),2) AS max_d, sum(v.dwell_hours > ?) AS over
                   FROM fence_visits v JOIN fences fc ON fc.code=v.fence_code
                   WHERE v.exit_ts IS NOT NULL AND substr(v.entry_ts,1,10) BETWEEN ? AND ? GROUP BY v.fence_code ORDER BY n DESC""", (turn, f, t))
    sheet("Hub Dwell", ["Fence", "Name", "Type", "Visits", "Vehicles", "Avg dwell h", "Max dwell h", f"Visits over {turn:g} h", "Turnaround compliance %"],
          [[x["fence_code"], x["name"], x["type"], x["n"], x["veh"], x["avg_d"], x["max_d"], x["over"], round(100 - 100.0 * x["over"] / x["n"], 1)] for x in hubs])

    excs = rows(f"""SELECT e.ts, e.trip_id, v.plate, v.driver, t.origin||'→'||coalesce(t.dest,'?') AS lane, e.type, e.severity, e.detail
                    FROM exceptions e JOIN trips t ON t.id=e.trip_id JOIN vehicles v ON v.id=e.vehicle_id WHERE {where} ORDER BY e.ts""", args)
    sheet("Exceptions", ["When", "Trip", "Vehicle", "Driver", "Lane", "Type", "Severity", "Detail"],
          [[x["ts"], x["trip_id"], x["plate"], x["driver"], x["lane"], x["type"], x["severity"], x["detail"]] for x in excs])

    visits = rows("""SELECT v.vehicle_id, ve.plate, v.fence_code, v.entry_ts, v.exit_ts, v.dwell_hours, v.pass_through FROM fence_visits v JOIN vehicles ve ON ve.id=v.vehicle_id
                     WHERE substr(v.entry_ts,1,10) BETWEEN ? AND ? ORDER BY v.vehicle_id, v.entry_ts""", (f, t))
    sheet("Fence Events", ["Vehicle", "Plate", "Fence", "Entry", "Exit", "Dwell h", "Pass-through"],
          [[x["vehicle_id"], x["plate"], x["fence_code"], x["entry_ts"], x["exit_ts"], x["dwell_hours"], "Yes" if x["pass_through"] else "No"] for x in visits])

    buf = BytesIO(); wb.save(buf); buf.seek(0)
    name = f"{s['customer_name'].split()[0]}_fence_trip_report_{f}_{t}.xlsx".replace("/", "-")
    return send_file(buf, as_attachment=True, download_name=name, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


