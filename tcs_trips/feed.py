"""
FleetView -> trip report feed
=============================
The standalone report took positions from CSV uploads. Inside the portal it reads them from FleetView
instead, with the calls the TCS interface already makes (fleetview_client), so no API code is repeated:

  vehicles   every device in the stored FleetView snapshot (fleetview_archive.get_rows), with type and
             city from tcs_vehicle_master.json. The city picks the home pump (FUEL-<city>) and office
             (TCS-<city>). A vehicle-list upload in the report still overrides home pump / city / driver.
  positions  get_history_messages, one call per vehicle per PKT day - the call the Daily Summary makes.

How days arrive:
  - nightly: the Daily Summary job already downloads every vehicle's packets for yesterday. Its hooks
    (fleetview_summary.PACKET_HOOKS / DAY_HOOKS) hand those packets here, so yesterday costs no extra
    FleetView calls;
  - catch-up: at start-up and every TICK_SEC, any finished day in the last KEEP_DAYS that is missing is
    fetched here (newest first), then the engine re-runs;
  - today: refreshed every TODAY_REFRESH_MIN minutes (0 = off) so the operator's Fleet board is current;
  - "Sync now" on the report's Settings page runs the same thing on demand.

Packets are thinned to one per SAMPLE_SEC per vehicle (plus every ignition / moving change), which keeps
the fence rules intact (entry needs ENTRY_CONFIRM_N positions inside) and the database small.
Positions older than KEEP_DAYS are pruned. fence_engine rebuilds visits / trips / round trips from all
stored positions; ENGINE_LOCK keeps one rebuild at a time.

Settings (.env, all optional):
  TCS_TRIPS_DB                 database path (default wialon_output/tcs/tcs_trips.db)
  TCS_TRIPS_DAYS               days of positions kept and back-filled (default 30)
  TCS_TRIPS_TODAY_REFRESH_MIN  minutes between refreshes of today (default 60, 0 = off)
  TCS_TRIPS_SAMPLE_SEC         thinning interval in seconds (default 60)
"""

import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import fleetview_client
import fleetview_history as fh

from . import fence_engine

PKT = timezone(timedelta(hours=5), "PKT")
BASE = os.path.dirname(os.path.abspath(__file__))
PORTAL_DIR = os.path.dirname(BASE)
DB_PATH = os.environ.get("TCS_TRIPS_DB") or os.path.join(PORTAL_DIR, "wialon_output", "tcs", "tcs_trips.db")


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


KEEP_DAYS = _env_int("TCS_TRIPS_DAYS", 30)
TODAY_REFRESH_MIN = _env_int("TCS_TRIPS_TODAY_REFRESH_MIN", 60)
SAMPLE_SEC = _env_int("TCS_TRIPS_SAMPLE_SEC", 60)
WORKERS = 6                  # parallel history calls, as fleetview_summary
TICK_SEC = 300               # scheduler tick
RETRY_SEC = 30 * 60          # missing / failed days are tried again this often
MAX_FAILED_SHARE = 0.05      # a day with more failed vehicles than this is fetched again later
START_DELAY_SEC = 120        # let the portal's own start-up jobs go first

ENGINE_LOCK = threading.Lock()
_sync_lock = threading.Lock()
_hook_lock = threading.Lock()
_hook_buf = {}               # day -> {vehicle_id: [positions]} while the Daily Summary builds that day
_started = False
STATUS = {"running": False, "step": None, "last_sync": None, "last_error": None, "last_engine": None,
          "today_synced_at": None}


def _set(**kw):
    STATUS.update(kw)


def status():
    """For the Settings page and /api/sync: the cause of a failure is in the server log only."""
    out = dict(STATUS)
    if out["last_error"]:
        out["last_error"] = "The last sync did not finish. It will be retried."
    out.update({"configured": fleetview_client.configured(), "keep_days": KEEP_DAYS,
                "today_refresh_min": TODAY_REFRESH_MIN})
    try:
        with _con() as con:
            out["synced_days"] = [r[0] for r in con.execute("SELECT day FROM synced_days ORDER BY day DESC")]
            out["positions"] = con.execute("SELECT count(*) FROM positions").fetchone()[0]
            out["vehicles"] = con.execute("SELECT count(*) FROM vehicles").fetchone()[0]
    except sqlite3.Error:
        pass
    return out


# ---------------------------------------------------------------- database
def _con():
    con = sqlite3.connect(DB_PATH, timeout=60)
    con.row_factory = sqlite3.Row
    return con


def init_tables():
    with _con() as con:
        con.execute("PRAGMA journal_mode=WAL")   # the page reads while the feed writes
        con.execute("""CREATE TABLE IF NOT EXISTS synced_days (
                         day TEXT PRIMARY KEY, vehicles INTEGER, positions INTEGER, failed INTEGER, synced_at TEXT)""")


PENDING_ANCHOR = [None]   # a home-base switch asked for while the engine was running


def switch_anchor(val):
    """Show round trips for home base `val` (0 = home pump, 1 = designated office) without a rebuild.
    While an engine run is in progress the switch is applied right after it."""
    if not ENGINE_LOCK.acquire(timeout=1):
        # the report shows the stored other set at once (webapp._pending_view); the swap runs after the engine
        PENDING_ANCHOR[0] = val
        return {"pending": True, "shown": True}
    try:
        t0 = time.time()
        con = sqlite3.connect(DB_PATH, timeout=60)
        try:
            done = fence_engine.apply_anchor(con, val)
            con.commit()
        finally:
            con.close()
        secs = round(time.time() - t0, 2)
    finally:
        ENGINE_LOCK.release()
    if not done:                      # stored before both home bases were kept: rebuild once, in the background
        threading.Thread(target=run_engine, daemon=True, name="tcs-trips-anchor-rebuild").start()
        return {"pending": True, "rebuilding": True}
    _after_change("home base switch")
    return {"swapped": True, "seconds": secs}


def _after_change(reason):
    try:
        from . import archive
        archive.push_soon(reason, delay=1)
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import webapp
        webapp.warm_cache_async()
    except Exception:  # noqa: BLE001
        pass


def run_engine():
    """Rebuild visits / trips / round trips from the stored positions. One rebuild at a time."""
    from . import archive
    if archive.held():
        left = missing_days()
        if left:
            print(f"[TCS trips] engine waits: the report came from the Supabase archive and {len(left)} day(s) "
                  "of positions are still being fetched")
            return None
        archive.clear_hold()
    with ENGINE_LOCK:
        res = fence_engine.run(DB_PATH, verbose=False)
        want, PENDING_ANCHOR[0] = PENDING_ANCHOR[0], None
        if want is not None:              # switched while this run was going: apply it now
            con = sqlite3.connect(DB_PATH, timeout=60)
            try:
                fence_engine.apply_anchor(con, want); con.commit()
            finally:
                con.close()
    _set(last_engine=datetime.now(PKT).isoformat(timespec="seconds"))
    _after_change("engine run")
    return res


# ---------------------------------------------------------------- vehicles
def vehicle_id(device_id):
    return f"FV{device_id}"


def _home_fences(fences, city_text):
    """City (master list, e.g. 'LHE (GULBERG)') -> (home pump code, office code, city code)."""
    city = str(city_text or "").strip().upper().split(" ")[0].split("(")[0]
    if not city:
        return None, None, None
    pump = next((f["code"] for f in fences if f["type"] == "Fuel" and f["city"] == city), None)
    offices = [f for f in fences if f["type"] != "Fuel" and f["city"] == city]
    # the city's main office first (Karachi head office ops, Lahore APO, Rawalpindi Khanna), as the upload does
    office = next((f["code"] for k in ("HO-OPS", "HO", "APO", "KHANNA") for f in offices if k in f["code"]), None) \
        or (offices[0]["code"] if offices else None)
    return pump, office, city


def _devices():
    """The fleet as the TCS Data Stream holds it (stored snapshot), else a live get_devices."""
    try:
        import fleetview_archive
        rows = fleetview_archive.get_rows().get("rows") or []
        if rows:
            return rows
    except Exception as e:  # noqa: BLE001
        print(f"[TCS trips] snapshot not available: {e}")
    return fleetview_client.flatten(fleetview_client.get_devices())


def sync_vehicles(devices):
    """Upsert every FleetView device as a vehicle. Values set by a vehicle-list upload (home pump, city,
    driver, type) are kept: the feed only fills what is still empty."""
    with _con() as con:
        fences = [dict(r) for r in con.execute("SELECT code, type, city FROM fences")]
        n = 0
        for d in devices:
            if d.get("id") in (None, ""):
                continue
            plate = str(d.get("name") or d["id"]).strip()
            pump, office, city = _home_fences(fences, d.get("city"))
            try:
                con.execute("""INSERT INTO vehicles(id,plate,type,driver,home_fence,region,home_office) VALUES (?,?,?,?,?,?,?)
                               ON CONFLICT(id) DO UPDATE SET plate=excluded.plate,
                                 type=coalesce(vehicles.type, excluded.type),
                                 home_fence=coalesce(vehicles.home_fence, excluded.home_fence),
                                 region=coalesce(vehicles.region, excluded.region),
                                 home_office=coalesce(vehicles.home_office, excluded.home_office)""",
                            (vehicle_id(d["id"]), plate, d.get("vehicle_type") or None, None, pump, city, office))
                n += 1
            except sqlite3.IntegrityError:
                # two devices with the same name: the plate is unique, so keep the device id visible
                con.execute("INSERT OR IGNORE INTO vehicles(id,plate,type,home_fence,region,home_office) VALUES (?,?,?,?,?,?)",
                            (vehicle_id(d["id"]), f"{plate} ({d['id']})", d.get("vehicle_type") or None, pump, city, office))
                n += 1
    return n


# ---------------------------------------------------------------- packets -> positions
def to_positions(vid, msgs, sensors):
    """Raw FleetView packets -> thinned engine positions (vehicle_id, ts, lat, lon, speed, ignition, odometer)."""
    ign_id = fh._sensor_id(sensors, "ignition")
    pts = []
    for m in msgs:
        dt = fh._local_dt(m)
        lat, lon = fh._num(m.get("latitude")), fh._num(m.get("longitude"))
        if dt is None or lat is None or lon is None or (abs(lat) < 0.01 and abs(lon) < 0.01):
            continue
        spd = fh._num(m.get("speed")) or 0.0
        ign = fh._ign_label(fh._msg_sensor(m, ign_id), speed=spd, other_arr=m.get("other_arr"))
        pts.append((dt, lat, lon, spd, 0 if ign == "Off" else 1, fh._totaldistance_km(m)))
    pts.sort(key=lambda p: p[0])
    out, last = [], None
    for i, p in enumerate(pts):
        keep = last is None or i == len(pts) - 1 \
            or (p[0] - last[0]).total_seconds() >= SAMPLE_SEC \
            or p[4] != last[4] or (p[3] > fh.MOVING_KPH) != (last[3] > fh.MOVING_KPH)
        if keep and (last is None or p[0] != last[0]):
            out.append((vid, p[0].isoformat(timespec="seconds"), p[1], p[2], p[3], p[4], p[5]))
            last = p
    return out


def _store(day, per_vehicle):
    """Replace these vehicles' positions for one day."""
    with _con() as con:
        for vid, pos in per_vehicle.items():
            con.execute("DELETE FROM positions WHERE vehicle_id=? AND ts >= ? AND ts < ?",
                        (vid, day, (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()))
            con.executemany("INSERT INTO positions(vehicle_id,ts,lat,lon,speed_kmh,ignition,odometer) VALUES (?,?,?,?,?,?,?)", pos)
    return sum(len(p) for p in per_vehicle.values())


def _mark(day, vehicles, positions, failed):
    with _con() as con:
        con.execute("INSERT INTO synced_days(day,vehicles,positions,failed,synced_at) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(day) DO UPDATE SET vehicles=excluded.vehicles,positions=excluded.positions,"
                    "failed=excluded.failed,synced_at=excluded.synced_at",
                    (day, vehicles, positions, failed, datetime.now(PKT).isoformat(timespec="seconds")))


def _fetch_one(device, day, to_time):
    msgs, sensors = fleetview_client.get_history_messages(device["id"], day, "00:00", day, to_time)
    return to_positions(vehicle_id(device["id"]), msgs, sensors)


def sync_day(day, devices, today=False):
    """Fetch one PKT day for every device and store it. A finished day is marked synced only when
    nearly every vehicle came back; today is never marked (it is refreshed on its own clock)."""
    to_time = datetime.now(PKT).strftime("%H:%M") if today else "23:59"
    got, failed = {}, []

    def one(d):
        try:
            return d, _fetch_one(d, day, to_time), None
        except Exception as e:  # noqa: BLE001 - one vehicle's failure must not lose the day
            return d, None, e

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for d, pos, err in ex.map(one, devices):
            if err is None:
                got[vehicle_id(d["id"])] = pos
            else:
                failed.append(d)
    for d in list(failed):           # once more, one at a time (usually a timeout under load)
        try:
            got[vehicle_id(d["id"])] = _fetch_one(d, day, to_time)
            failed.remove(d)
        except Exception:  # noqa: BLE001
            pass
    n = _store(day, got)
    if not today and len(failed) <= MAX_FAILED_SHARE * max(1, len(devices)):
        _mark(day, len(got), n, len(failed))
    print(f"[TCS trips] {day}{' (today)' if today else ''}: {len(got)} vehicles, {n:,} positions "
          f"in {time.time() - t0:.0f}s ({len(failed)} failed)")
    return {"day": day, "vehicles": len(got), "positions": n, "failed": len(failed)}


def prune():
    cutoff = (datetime.now(PKT) - timedelta(days=KEEP_DAYS)).date().isoformat()
    with _con() as con:
        con.execute("DELETE FROM positions WHERE ts < ?", (cutoff,))
        con.execute("DELETE FROM synced_days WHERE day < ?", (cutoff,))


def missing_days():
    today = datetime.now(PKT).date()
    want = [(today - timedelta(days=i)).isoformat() for i in range(1, KEEP_DAYS + 1)]
    with _con() as con:
        have = {r[0] for r in con.execute("SELECT day FROM synced_days")}
    return [d for d in want if d not in have]   # newest first


def sync(include_today=True, max_days=None):
    """Vehicles, any missing finished days (newest first), today, prune, engine. Returns a summary, or
    {"busy": True} when a sync is already running."""
    if not fleetview_client.configured():
        if not STATUS["last_error"]:
            print("[TCS trips] FleetView is not configured (FLEETVIEW_EMAIL/PASSWORD or FLEETVIEW_HASH in .env)")
        _set(last_error="FleetView is not configured")
        return {"error": STATUS["last_error"]}
    if not _sync_lock.acquire(blocking=False):
        return {"busy": True, "status": status()}
    done = []
    try:
        _set(running=True, last_error=None, step="vehicles")
        devices = _devices()
        sync_vehicles(devices)
        building = None
        try:
            import fleetview_archive
            building = fleetview_archive.status().get("summary_building")
        except Exception:  # noqa: BLE001
            pass
        days = [d for d in missing_days() if d != building][:max_days]
        for i, day in enumerate(days):
            _set(step=f"day {day} ({i + 1}/{len(days)})")
            done.append(sync_day(day, devices))
            if (i + 1) % 3 == 0:           # the report fills in while a long back-fill runs
                _set(step=f"engine ({day})")
                run_engine()
        if include_today:
            today = datetime.now(PKT).date().isoformat()
            _set(step=f"today {today}")
            done.append(sync_day(today, devices, today=True))
            _set(today_synced_at=datetime.now(PKT).isoformat(timespec="seconds"))
        prune()
        _set(step="engine")
        engine = run_engine()
        _set(last_sync=datetime.now(PKT).isoformat(timespec="seconds"))
        return {"days": done, "engine": engine}
    except Exception as e:  # noqa: BLE001
        _set(last_error=str(e)[:300])
        print(f"[TCS trips] sync failed: {e}")
        return {"error": str(e)[:300], "days": done}
    finally:
        _set(running=False, step=None)
        _sync_lock.release()


def sync_async(include_today=True):
    if STATUS["running"]:
        return False
    threading.Thread(target=sync, kwargs={"include_today": include_today}, daemon=True, name="tcs-trips-sync").start()
    return True


# ---------------------------------------------------------------- Daily Summary hooks (no extra API calls)
def on_summary_packets(device, day, msgs, sensors):
    """fleetview_summary._one has just fetched one vehicle's day: keep its positions."""
    pos = to_positions(vehicle_id(device["id"]), msgs, sensors)
    with _hook_lock:
        _hook_buf.setdefault(day, {})[vehicle_id(device["id"])] = pos


def on_summary_day(day, rows):
    """fleetview_summary.build_day has finished a day: store what it fetched and rebuild the trips."""
    with _hook_lock:
        got = _hook_buf.pop(day, {})
    if not got:
        return
    try:
        failed = sum(1 for r in rows if r.get("error"))
        n = _store(day, got)
        if failed <= MAX_FAILED_SHARE * max(1, len(rows)):
            _mark(day, len(got), n, failed)
        print(f"[TCS trips] {day} from the Daily Summary run: {len(got)} vehicles, {n:,} positions")
        prune()
        run_engine()
    except Exception as e:  # noqa: BLE001 - never break the Daily Summary
        print(f"[TCS trips] storing {day} from the Daily Summary failed: {e}")


def register_hooks():
    import fleetview_summary
    if on_summary_packets not in fleetview_summary.PACKET_HOOKS:
        fleetview_summary.PACKET_HOOKS.append(on_summary_packets)
    if on_summary_day not in fleetview_summary.DAY_HOOKS:
        fleetview_summary.DAY_HOOKS.append(on_summary_day)


# ---------------------------------------------------------------- scheduler
def start_scheduler():
    """One daemon thread: catch-up at start, then every TICK_SEC fill missing days and refresh today."""
    global _started
    if _started:
        return
    _started = True
    register_hooks()

    def loop():
        try:
            from . import archive
            archive.restore_if_empty()   # a fresh server shows the archived report at once
        except Exception as e:  # noqa: BLE001
            print(f"[TCS trips] archive restore: {e}")
        try:
            from . import webapp
            webapp.warm_cache_async(delay=0)   # first page open after a start is a cache hit
        except Exception as e:  # noqa: BLE001
            print(f"[TCS trips] cache warm: {e}")
        time.sleep(START_DELAY_SEC)
        last_today, last_fill = 0.0, 0.0
        while True:
            try:
                now = time.time()
                due_today = TODAY_REFRESH_MIN > 0 and now - last_today >= TODAY_REFRESH_MIN * 60
                # a day that keeps failing is tried again every RETRY_SEC, not every tick
                due_fill = now - last_fill >= RETRY_SEC and bool(missing_days())
                if fleetview_client.configured() and (due_today or due_fill):
                    sync(include_today=due_today)
                    last_fill = now
                    if due_today:
                        last_today = now
            except Exception as e:  # noqa: BLE001
                print(f"[TCS trips] scheduler: {e}")
            time.sleep(TICK_SEC)

    threading.Thread(target=loop, daemon=True, name="tcs-trips-scheduler").start()
