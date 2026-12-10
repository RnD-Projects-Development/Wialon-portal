"""
Supabase archive for the TCS Trip Report
========================================
The report itself runs on local SQLite (wialon_output/tcs/tcs_trips.db): the fence engine needs the
raw GPS positions (millions of rows), and those stay local. Everything the report SHOWS is copied to
Supabase, into the public.tcs_trip_* tables (supabase_tcs_trips_schema.sql):

  fences, vehicles, lanes, params, settings, engine_runs, fence_visits, trips, trip_stops,
  exceptions, round_trips, alert_acks, fuel_transactions   (mirrored and restored)
  synced_days                                               (mirrored only, see below)

push()      after every engine run and after every change made on the report's pages (settings, acks,
            fuel uploads...), the local tables are read in one SQLite read transaction and written to
            Supabase in one Postgres transaction (TRUNCATE + COPY), so Supabase never holds half a run.
restore()   on start-up, when the local file has no trips and no engine runs (a fresh server, a new
            deploy) and Supabase has them, the report is loaded from Supabase at once. synced_days is not
            restored: the positions behind those days are not here, so the feed fetches them again.
hold        after a restore (or a start with an empty local file) the engine waits until the feed has
            all KEEP_DAYS days of positions back, so a rebuild from a few days never replaces the full
            report, here or in Supabase. The hold ends by itself after HOLD_MAX_HOURS.

Off without SUPABASE_DB_URL in .env, and off (with one message) until the SQL file has been run.
"""
import os
import sqlite3
import threading
import time
from datetime import datetime

PREFIX = "tcs_trip_"
HOLD_MAX_HOURS = 12
PUSH_DELAY_SEC = 5          # changes made on the pages within this window go up in one push

# local table -> columns, in the order of supabase_tcs_trips_schema.sql
TABLES = {
    "fences": ["code", "name", "city", "type", "lat", "lon", "radius_m", "geojson"],
    "vehicles": ["id", "plate", "type", "driver", "home_fence", "region", "home_office"],
    "lanes": ["origin", "dest", "distance_km", "sla_hours"],
    "params": ["key", "value", "unit", "description"],
    "settings": ["key", "value"],
    "synced_days": ["day", "vehicles", "positions", "failed", "synced_at"],
    "engine_runs": ["id", "ran_at", "positions", "trips", "exceptions", "seconds"],
    "fence_visits": ["id", "vehicle_id", "fence_code", "entry_ts", "exit_ts", "dwell_hours", "pass_through"],
    "trips": ["id", "vehicle_id", "origin", "dest", "start_ts", "end_ts", "plan_km", "actual_km", "sla_hours",
              "tat_hours", "avg_speed_kmh", "status", "orig_dwell_hours", "night_departure", "via",
              "round_trip_id", "leg_no", "start_fuel", "start_odo", "end_odo"],
    "trip_stops": ["id", "trip_id", "ts", "minutes", "lat", "lon", "km_from_origin", "kind", "fence_code"],
    "exceptions": ["id", "trip_id", "vehicle_id", "type", "severity", "detail", "ts"],
    "round_trips": ["id", "vehicle_id", "home_fence", "start_fence", "start_ts", "end_fence", "end_ts", "hours",
                    "legs", "km", "on_time_legs", "breach_legs", "exceptions", "status", "start_odo", "end_odo"],
    "alert_acks": ["key", "acked_at", "note"],
    "fuel_transactions": ["id", "vehicle_id", "ts", "station", "liters", "amount", "source_file",
                          "round_trip_id", "match_note"],
    # round trips for the home base not selected (built in the same engine run; the toggle swaps them in)
    "rt_alt": ["id", "vehicle_id", "home_fence", "start_fence", "start_ts", "end_fence", "end_ts", "hours", "legs", "km",
               "on_time_legs", "breach_legs", "exceptions", "status", "start_odo", "end_odo", "anchor"],
    "trip_rt_alt": ["trip_id", "round_trip_id", "leg_no", "anchor"],
}
NOT_RESTORED = {"synced_days"}
# added after the first SQL file: until it is re-run these are skipped, the rest of the archive keeps working
OPTIONAL = {"rt_alt", "trip_rt_alt"}

_push_lock = threading.Lock()
_timer_lock = threading.Lock()
_timer = None
_state = {"enabled": None, "last_push": None, "last_error": None, "restored": None, "skip": set()}


def _url():
    return (os.environ.get("SUPABASE_DB_URL") or "").strip()


def configured():
    return bool(_url())


def status():
    return dict(_state, configured=configured(), held=held())


def _pg():
    import psycopg
    con = psycopg.connect(_url(), connect_timeout=20, prepare_threshold=None, autocommit=False)
    con.execute("SET extra_float_digits = 3")   # floats come back exactly as they went in
    con.commit()                                # (committed, so a later rollback keeps it)
    return con


def _db_path():
    from .feed import DB_PATH
    return DB_PATH


def _local(path=None):
    con = sqlite3.connect(path or _db_path(), timeout=60)
    con.row_factory = sqlite3.Row
    return con


def _local_cols(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def enabled(pg=None):
    """True once SUPABASE_DB_URL is set and the tables exist. Checked once, then remembered."""
    if _state["enabled"] is not None:
        return _state["enabled"]
    if not configured():
        _state["enabled"] = False
        return False
    try:
        own = pg is None
        pg = pg or _pg()
        try:
            missing = [t for t in TABLES if pg.execute("SELECT to_regclass(%s)", (f"public.{PREFIX}{t}",)).fetchone()[0] is None]
            pg.rollback()
        finally:
            if own:
                pg.close()
    except Exception as e:  # noqa: BLE001 - no network: try again next time
        _state["last_error"] = f"connect: {e}"
        print(f"[TCS trips] Supabase archive: cannot connect ({e}); will retry.")
        return False
    _state["skip"] = {t for t in missing if t in OPTIONAL}
    if _state["skip"]:
        print("[TCS trips] Supabase archive: re-run supabase_tcs_trips_schema.sql to also keep "
              f"{', '.join(PREFIX + t for t in sorted(_state['skip']))} (the other home base's round trips).")
    missing = [t for t in missing if t not in OPTIONAL]
    _state["enabled"] = not missing
    if missing:
        print("[TCS trips] Supabase archive is off: run supabase_tcs_trips_schema.sql in the Supabase SQL editor "
              f"(missing: {', '.join(PREFIX + t for t in missing)}), then restart the portal.")
    return _state["enabled"]


# ---------------------------------------------------------------- hold (local only, never mirrored)
def _hold_table(con):
    con.execute("CREATE TABLE IF NOT EXISTS archive_state (key TEXT PRIMARY KEY, value TEXT)")


def set_hold(reason):
    with _local() as con:
        _hold_table(con)
        con.execute("INSERT OR REPLACE INTO archive_state VALUES ('hold_since', ?)", (datetime.now().isoformat(timespec="seconds"),))
        con.execute("INSERT OR REPLACE INTO archive_state VALUES ('hold_reason', ?)", (reason,))


def clear_hold():
    with _local() as con:
        _hold_table(con)
        con.execute("DELETE FROM archive_state WHERE key IN ('hold_since', 'hold_reason')")


def held():
    """The engine waits while this is True (see feed.run_engine)."""
    try:
        with _local() as con:
            _hold_table(con)
            r = con.execute("SELECT value FROM archive_state WHERE key = 'hold_since'").fetchone()
    except sqlite3.Error:
        return False
    if not r:
        return False
    try:
        age_h = (datetime.now() - datetime.fromisoformat(r[0])).total_seconds() / 3600
    except ValueError:
        age_h = HOLD_MAX_HOURS
    if age_h >= HOLD_MAX_HOURS:
        clear_hold()
        print(f"[TCS trips] archive hold ended after {HOLD_MAX_HOURS} h; the engine runs on what it has.")
        return False
    return True


# ---------------------------------------------------------------- push
def _snapshot(path=None):
    """Every mirrored table, read in one SQLite transaction so the copy is consistent."""
    con = _local(path)
    try:
        con.execute("BEGIN")
        out = {}
        for t, cols in TABLES.items():
            have = set(_local_cols(con, t))
            if not have:
                out[t] = []
                continue
            sel = ", ".join(c if c in have else f"NULL AS {c}" for c in cols)
            out[t] = [tuple(r) for r in con.execute(f"SELECT {sel} FROM {t}")]
        con.execute("COMMIT")
        return out
    finally:
        con.close()


def write_snapshot(pg, snap, prefix=PREFIX, schema="public"):
    """TRUNCATE + COPY every table in the caller's transaction (it commits)."""
    tables = [t for t in TABLES if t not in _state["skip"]]
    names = ", ".join(f"{schema}.{prefix}{t}" if schema else f"{prefix}{t}" for t in tables)
    pg.execute(f"TRUNCATE {names}")
    for t in tables:
        cols = TABLES[t]
        rows = snap.get(t) or []
        if not rows:
            continue
        name = f"{schema}.{prefix}{t}" if schema else f"{prefix}{t}"
        with pg.cursor().copy(f"COPY {name} ({', '.join(cols)}) FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)


def push(reason=""):
    """Copy the local report to Supabase. Skipped while the local file is still being rebuilt (hold) or
    is empty, so a half-filled server never replaces a full archive."""
    if not configured():
        return False
    with _push_lock:
        snap = _snapshot()
        if not snap.get("engine_runs") or held():
            return False
        t0 = time.time()
        try:
            pg = _pg()
            try:
                if not enabled(pg):
                    return False
                write_snapshot(pg, snap)
                pg.commit()
            finally:
                pg.close()
        except Exception as e:  # noqa: BLE001 - the report keeps working locally
            _state["last_error"] = f"push: {e}"
            print(f"[TCS trips] Supabase archive push failed: {e}")
            return False
        n = sum(len(v) for v in snap.values())
        _state.update(last_push=datetime.now().isoformat(timespec="seconds"), last_error=None)
        print(f"[TCS trips] Supabase archive updated{' (' + reason + ')' if reason else ''}: "
              f"{len(snap['trips']):,} trips, {n:,} rows in {time.time() - t0:.1f}s")
        return True


def push_soon(reason="", delay=PUSH_DELAY_SEC):
    """Debounced push on a background thread; several changes in a row go up once."""
    global _timer
    if not configured() or _state["enabled"] is False:
        return
    with _timer_lock:
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, push, kwargs={"reason": reason})
        _timer.daemon = True
        _timer.name = "tcs-trips-archive-push"
        _timer.start()


# ---------------------------------------------------------------- restore
def _local_empty(con):
    def count(t):
        try:
            return con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        except sqlite3.Error:
            return 0
    return count("trips") == 0 and count("engine_runs") == 0


def read_snapshot(pg, prefix=PREFIX, schema="public"):
    out = {}
    for t, cols in TABLES.items():
        if t in NOT_RESTORED or t in _state["skip"]:
            continue
        name = f"{schema}.{prefix}{t}" if schema else f"{prefix}{t}"
        out[t] = pg.execute(f"SELECT {', '.join(cols)} FROM {name}").fetchall()
    return out


def load_snapshot(snap, path=None):
    """Replace the local tables with the archive's rows, in one SQLite transaction."""
    con = _local(path)
    try:
        con.execute("PRAGMA foreign_keys = OFF")
        from .fence_engine import ensure_alt_tables
        ensure_alt_tables(con)
        con.commit()
        con.execute("BEGIN")
        for t, rows in snap.items():
            cols = TABLES[t]
            have = set(_local_cols(con, t))
            if not have:
                continue
            keep = [i for i, c in enumerate(cols) if c in have]
            con.execute(f"DELETE FROM {t}")
            if rows:
                con.executemany(f"INSERT INTO {t} ({', '.join(cols[i] for i in keep)}) "
                                f"VALUES ({', '.join('?' * len(keep))})",
                                [tuple(r[i] for i in keep) for r in rows])
        if "rt_alt" not in snap:          # archive without the other set: the next engine run rebuilds it
            con.execute("DELETE FROM rt_alt"); con.execute("DELETE FROM trip_rt_alt")
            con.execute("DELETE FROM settings WHERE key='rt_alt_anchor'")
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def restore_if_empty():
    """Start-up: an empty local report is loaded from Supabase, then the engine waits for the backfill."""
    if not configured():
        return False
    with _local() as con:
        empty = _local_empty(con)
    if not empty:
        return False
    # empty here: hold the engine either way, so a few days of positions never overwrite the archive
    set_hold("empty local report at start-up")
    try:
        pg = _pg()
        try:
            if not enabled(pg):
                if _state["enabled"] is False:
                    clear_hold()      # archive not set up: build locally as before
                return False
            if not pg.execute(f"SELECT count(*) FROM public.{PREFIX}engine_runs").fetchone()[0]:
                pg.rollback()
                clear_hold()          # nothing archived yet: a first install builds normally
                return False
            snap = read_snapshot(pg)
            pg.rollback()
        finally:
            pg.close()
        with _push_lock:
            load_snapshot(snap)
    except Exception as e:  # noqa: BLE001
        _state["last_error"] = f"restore: {e}"
        print(f"[TCS trips] Supabase archive restore failed: {e}")
        return False
    _state["restored"] = datetime.now().isoformat(timespec="seconds")
    print(f"[TCS trips] loaded from the Supabase archive: {len(snap.get('trips', [])):,} trips, "
          f"{len(snap.get('round_trips', [])):,} round trips. Trips are rebuilt once the positions are back.")
    return True
