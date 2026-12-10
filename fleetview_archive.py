"""
FleetView snapshot scheduler + warm cache
==========================================
Models the Wialon archive job (reports.ReportArchive.start_scheduler): one daemon thread that checks
the clock each minute, fetches a fresh fleet snapshot just after 00:00 PKT, stores it (fleetview_store)
and prunes to a 30-day window. On start-up it fills today's snapshot if missing (catch-up).

A module-level warm cache holds the latest rows so /api/tcs/devices serves from memory and never calls
FleetView on a page hit - switching between /unilever and /tcs triggers no re-poll. The warm cache is
seeded from the store at start-up, so a restart serves the stored snapshot immediately.

Note: FleetView get_devices returns only the current snapshot (unlike Wialon get_history, which can
backfill), so the 30-day window accumulates forward from first run.

The same thread also builds the daily summary (/tcs/summary) for each finished day, right after the
nightly snapshot. History can be read back, so at start-up any missing day among the last
SUMMARY_BACKFILL_DAYS is built as well.
"""

import time
import threading
from datetime import datetime, timedelta, timezone

import fleetview_client
import fleetview_store
import fleetview_geocode
import fleetview_summary

PKT = timezone(timedelta(hours=5), "PKT")
DAY_SEC = 24 * 3600
ARCHIVE_DAYS = 30            # snapshots kept; matches the Wialon archive window
ARCHIVE_DELAY_SEC = 180      # the nightly fetch starts this long after 00:00 PKT
TICK_SEC = 60               # scheduler tick; clock is polled, not slept-until, so a slept machine still runs it
RETRY_FAILED_SEC = 15 * 60  # after a failed fetch, try again this soon
SUMMARY_BACKFILL_DAYS = ARCHIVE_DAYS  # finished days the start-up catch-up fills in for /tcs/summary
MIN_FLEET_SHARE = 0.5      # a snapshot with fewer devices than this share of the last one is a bad fetch
MAX_FAILED_SHARE = 0.05    # a summary day with more failed history calls than this share is not stored

_lock = threading.Lock()
_started = False
_WARM = {
    "rows": [], "day": None, "fetched_at": None, "device_count": 0,
    "error": None, "running": False, "next_run": None, "updated_at": None,
    "summary_building": None, "summary_error": None,
}


def _day_name(ts):
    return datetime.fromtimestamp(ts, PKT).strftime("%Y-%m-%d")


def _day_start(ts):
    d = datetime.fromtimestamp(ts, PKT).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def _set_warm(**fields):
    with _lock:
        _WARM.update(fields)


def status():
    with _lock:
        return dict(_WARM)


def get_rows():
    """Latest rows for the page. Reads warm cache, then the store - never calls FleetView here, so a
    page hit (or a route switch) causes no live poll. The scheduler is what refreshes the data."""
    with _lock:
        if _WARM["rows"]:
            return {"rows": list(_WARM["rows"]), "day": _WARM["day"],
                    "fetched_at": _WARM["fetched_at"], "device_count": _WARM["device_count"],
                    "error": _WARM["error"]}
    snap = fleetview_store.latest()
    if snap:
        _set_warm(rows=snap["rows"], day=snap["day"], fetched_at=snap["fetched_at"],
                  device_count=snap["device_count"])
        return {"rows": snap["rows"], "day": snap["day"], "fetched_at": snap["fetched_at"],
                "device_count": snap["device_count"], "error": status()["error"]}
    return {"rows": [], "day": None, "fetched_at": None, "device_count": 0, "error": status()["error"]}


def fetch_now():
    """Pull a fresh snapshot from FleetView, store it, refresh the warm cache, prune the window.
    Returns a meta dict. Keeps the previous snapshot on failure."""
    _set_warm(running=True)
    try:
        devices = fleetview_client.get_devices()
        rows = fleetview_client.flatten(devices)
        if not rows:
            # the fleet is never empty; treat it as a failed fetch so the old snapshot stays and it retries
            raise RuntimeError("FleetView returned 0 devices")
        prev = status()["device_count"] or (fleetview_store.latest() or {}).get("device_count") or 0
        if len(rows) < prev * MIN_FLEET_SHARE:
            # a half-answered get_devices (some groups missing) must not replace a whole fleet either
            raise RuntimeError(f"FleetView returned only {len(rows)} devices (last snapshot had {prev})")
        now_ts = int(time.time())
        day = _day_name(now_ts)
        fetched_at = datetime.now(PKT).isoformat(timespec="seconds")

        # Save at once so the page has data immediately (locations still FleetView's "-"), then resolve
        # addresses and save again. Geocoding is cached, so after the first days it is nearly free.
        meta = fleetview_store.save_snapshot(day, rows, fetched_at=fetched_at)
        _set_warm(rows=rows, day=day, fetched_at=fetched_at, device_count=len(rows),
                  error=None, updated_at=fetched_at)
        print(f"[FleetView] snapshot {day}: {len(rows)} devices")

        try:
            fleetview_geocode.fill_locations(rows)
            fleetview_store.save_snapshot(day, rows, fetched_at=fetched_at)
            _set_warm(rows=rows)
        except Exception as e:
            print(f"[FleetView] geocoding pass failed (keeping coords): {e}")

        # prune to the window
        cutoff = _day_name(now_ts - ARCHIVE_DAYS * DAY_SEC)
        fleetview_store.prune(cutoff)
        return meta
    except Exception as e:
        _set_warm(error=str(e))
        print(f"[FleetView] fetch failed: {e}")
        return {"error": str(e)}
    finally:
        _set_warm(running=False)


def build_summary(day):
    """Build and store one finished day's summary. Returns the save meta, or {"error"}."""
    _set_warm(summary_building=day)
    try:
        rows = fleetview_summary.build_day(day)
        failed = sum(1 for r in rows if r.get("error"))
        if failed > max(5, len(rows) * MAX_FAILED_SHARE):
            # FleetView was down or throttling: storing this would mark those vehicles 'Not Reporting'
            # for good, so leave the day unbuilt and let the retry / next catch-up build it again
            raise RuntimeError(f"{failed} of {len(rows)} history calls failed; day not stored")
        meta = fleetview_store.save_summary(day, rows)
        _set_warm(summary_error=None)
        return meta
    except Exception as e:
        _set_warm(summary_error=f"{day}: {e}")
        print(f"[FleetView] summary {day} failed: {e}")
        return {"error": str(e)}
    finally:
        _set_warm(summary_building=None)


def summary_backfill():
    """Build every missing finished day among the last SUMMARY_BACKFILL_DAYS, newest first."""
    have = set(fleetview_store.summary_days())
    now_ts = int(time.time())
    failed = []
    for n in range(1, SUMMARY_BACKFILL_DAYS + 1):
        day = _day_name(now_ts - n * DAY_SEC)
        if day not in have and "error" in build_summary(day):
            failed.append(day)
    if failed:   # a later day's success must not hide an earlier failure from the retry
        _set_warm(summary_error=f"not built: {', '.join(failed)}")


def _seed_from_store():
    snap = fleetview_store.latest()
    if snap:
        _set_warm(rows=snap["rows"], day=snap["day"], fetched_at=snap["fetched_at"],
                  device_count=snap["device_count"])


def start_scheduler():
    """Start the one daemon thread. Idempotent."""
    global _started
    with _lock:
        if _started:
            return
        _started = True

    fleetview_store.init_sqlite()

    def next_run():
        return _day_start(int(time.time())) + DAY_SEC + ARCHIVE_DELAY_SEC

    def run():
        _seed_from_store()
        if not fleetview_client.configured():
            print("[FleetView] not configured (FLEETVIEW_EMAIL/PASSWORD or FLEETVIEW_HASH); scheduler idle.")
            return

        # catch-up: make sure today's snapshot exists at start-up
        today = _day_name(int(time.time()))
        try:
            if today not in set(fleetview_store.done_days()):
                fetch_now()
        except Exception as e:
            print(f"[FleetView] start-up catch-up failed: {e}")
        try:
            summary_backfill()
        except Exception as e:
            print(f"[FleetView] summary catch-up failed: {e}")

        due = next_run()
        _set_warm(next_run=_day_name(due))
        last_error_at = 0
        last_summary_retry_at = time.time()
        while True:
            try:
                now = time.time()
                if now >= due:
                    due = next_run()
                    _set_warm(next_run=datetime.fromtimestamp(due, PKT).isoformat(timespec="minutes"))
                    fetch_now()
                    summary_backfill()   # yesterday is now finished
                elif status()["error"] and now - last_error_at >= RETRY_FAILED_SEC:
                    last_error_at = now
                    fetch_now()
                elif status()["summary_error"] and now - last_summary_retry_at >= RETRY_FAILED_SEC:
                    last_summary_retry_at = now
                    _set_warm(summary_error=None)
                    summary_backfill()   # builds only the days still missing
            except Exception as e:
                print(f"[FleetView] scheduler: {e}")
            time.sleep(TICK_SEC)

    threading.Thread(target=run, name="fleetview-archive", daemon=True).start()
