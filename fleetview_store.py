"""
FleetView snapshot store
========================
The FleetView Stream page does not poll live. A scheduled job (fleetview_archive) fetches one fleet
snapshot per PKT day and stores it here; the page reads the most recent snapshot. This mirrors the
Wialon side's archive (violation_store.ViolationStore over supabase_client): Supabase when configured,
a local SQLite table in compliance.db otherwise, so the data survives route switches and restarts.

One row per PKT day:
  day           'YYYY-MM-DD' (primary key)
  status        'building' | 'done' - readers trust only 'done'
  rows          JSON array of flattened device rows (fleetview_client.flatten)
  device_count  how many devices the snapshot holds
  fetched_at    when the snapshot was pulled from FleetView (PKT ISO string)

A snapshot is written building -> replace rows -> done, so a job that dies half way leaves the day to
be refetched rather than a half-written day that looks complete. prune() holds the window at N days.
"""

import json
import sqlite3
from datetime import datetime

from supabase_client import db, SQLITE_DB_PATH

TABLE = "fleetview_snapshots"


def init_sqlite():
    """Create the local table if it is missing. Safe to call repeatedly."""
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                day TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                rows TEXT,
                device_count INTEGER DEFAULT 0,
                fetched_at TEXT,
                built_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
    init_summary_sqlite()


# Once Supabase reports the table missing (PGRST205) or permission denied (42501), stop trying it for
# the rest of the process: the data lives in SQLite anyway, and retrying on every read just spams the
# log. Flip back on only by restarting after running supabase_fleetview_schema.sql. Mirrors how the
# Wialon store (violation_store) treats absent archive tables.
_SB_OK = True
_SB_WARNED = False


def _supabase():
    if not _SB_OK:
        return None
    return db.supabase_client if getattr(db, "supabase_configured", False) else None


def _sb_failed(op, e):
    """Decide whether a Supabase error should disable Supabase for this process, and log it once."""
    global _SB_OK, _SB_WARNED
    text = str(e)
    if "PGRST205" in text or "42501" in text:
        _SB_OK = False
        if not _SB_WARNED:
            _SB_WARNED = True
            print("[FleetView] Supabase table 'fleetview_snapshots' not ready "
                  "(run supabase_fleetview_schema.sql); using local SQLite for snapshots.")
    else:
        print(f"[FleetView] Supabase {op} error: {text}")


def save_snapshot(day, rows, fetched_at=None):
    """Replace the stored snapshot for one PKT day with these rows, marking it done."""
    fetched_at = fetched_at or datetime.now().isoformat(timespec="seconds")
    payload_rows = json.dumps(rows, separators=(",", ":"), default=str)
    built_at = datetime.now().isoformat(timespec="seconds")
    count = len(rows)

    # local SQLite (always)
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} (day, status, rows, device_count, fetched_at, built_at) "
                     f"VALUES (?, 'building', ?, ?, ?, ?)", (day, payload_rows, count, fetched_at, built_at))
        conn.execute(f"UPDATE {TABLE} SET status='done' WHERE day=?", (day,))
        conn.commit()

    # Supabase (when configured) - best effort, never blocks the page
    sb = _supabase()
    if sb is not None:
        try:
            sb.table(TABLE).upsert({
                "day": day, "status": "done", "rows": payload_rows,
                "device_count": count, "fetched_at": fetched_at, "built_at": built_at,
            }, on_conflict="day").execute()
        except Exception as e:
            _sb_failed("snapshot sync", e)

    return {"day": day, "device_count": count, "fetched_at": fetched_at}


def _row_to_snapshot(r):
    rows = r.get("rows")
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except ValueError:
            rows = []
    return {
        "day": r.get("day"),
        "rows": rows or [],
        "device_count": r.get("device_count") or (len(rows) if rows else 0),
        "fetched_at": r.get("fetched_at"),
    }


def latest():
    """The most recent done snapshot, or None. Supabase first, then local SQLite."""
    sb = _supabase()
    if sb is not None:
        try:
            res = (sb.table(TABLE).select("*").eq("status", "done").gt("device_count", 0)
                   .order("day", desc=True).limit(1).execute())
            if res.data:
                return _row_to_snapshot(res.data[0])
        except Exception as e:
            _sb_failed("latest()", e)

    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(f"SELECT * FROM {TABLE} WHERE status='done' AND device_count > 0 ORDER BY day DESC LIMIT 1")
        row = cur.fetchone()
        return _row_to_snapshot(dict(row)) if row else None


def done_days():
    """Sorted list of 'YYYY-MM-DD' for stored done snapshots (local SQLite). An empty snapshot does not
    count, so start-up catch-up refetches a day that an earlier bad fetch saved with no devices."""
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        cur = conn.execute(f"SELECT day FROM {TABLE} WHERE status='done' AND device_count > 0 ORDER BY day")
        return [r[0] for r in cur.fetchall()]


def prune(cutoff_day):
    """Delete snapshots and daily summaries for days strictly before cutoff_day ('YYYY-MM-DD').
    Returns snapshot rows deleted."""
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        cur = conn.execute(f"DELETE FROM {TABLE} WHERE day < ?", (cutoff_day,))
        conn.execute(f"DELETE FROM {SUMMARY_TABLE} WHERE day < ?", (cutoff_day,))
        conn.commit()
        deleted = cur.rowcount

    sb = _supabase()
    if sb is not None:
        try:
            sb.table(TABLE).delete().lt("day", cutoff_day).execute()
        except Exception as e:
            _sb_failed("prune", e)
    sb = _summary_supabase()
    if sb is not None:
        try:
            sb.table(SUMMARY_TABLE).delete().lt("day", cutoff_day).execute()
        except Exception as e:
            _summary_sb_failed("prune", e)
    return deleted


# --------------------------------------------------------------------------- daily summaries
# One row per finished PKT day for /tcs/summary (fleetview_summary.build_day): the same day / rows /
# fetched_at shape as a snapshot, so the same Supabase-then-SQLite rules apply.

SUMMARY_TABLE = "fleetview_daily_summaries"
_SUM_SB_OK = True   # its own switch: a missing summary table must not turn off snapshot syncing


def _summary_supabase():
    return _supabase() if _SUM_SB_OK else None


def _summary_sb_failed(op, e):
    global _SUM_SB_OK
    text = str(e)
    if "PGRST205" in text or "42501" in text:
        if _SUM_SB_OK:
            print(f"[FleetView] Supabase table '{SUMMARY_TABLE}' not ready "
                  "(run supabase_fleetview_schema.sql); using local SQLite for daily summaries.")
        _SUM_SB_OK = False
    else:
        print(f"[FleetView] Supabase summary {op} error: {text}")


def init_summary_sqlite():
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {SUMMARY_TABLE} (
                day TEXT PRIMARY KEY,
                rows TEXT,
                device_count INTEGER DEFAULT 0,
                built_at TEXT
            )
        """)
        conn.commit()


def save_summary(day, rows):
    payload_rows = json.dumps(rows, separators=(",", ":"), default=str)
    built_at = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.execute(f"INSERT OR REPLACE INTO {SUMMARY_TABLE} (day, rows, device_count, built_at) "
                     f"VALUES (?, ?, ?, ?)", (day, payload_rows, len(rows), built_at))
        conn.commit()

    sb = _summary_supabase()
    if sb is not None:
        try:
            sb.table(SUMMARY_TABLE).upsert({"day": day, "rows": payload_rows, "device_count": len(rows),
                                            "built_at": built_at}, on_conflict="day").execute()
        except Exception as e:
            _summary_sb_failed("sync", e)
    return {"day": day, "device_count": len(rows), "built_at": built_at}


def get_summary(day):
    """{day, rows, device_count, built_at} for one stored day, or None. Local SQLite first (it is
    always written), then Supabase for a day built by another machine."""
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(f"SELECT * FROM {SUMMARY_TABLE} WHERE day=?", (day,)).fetchone()
    r = dict(row) if row else None
    if r is None:
        sb = _summary_supabase()
        if sb is not None:
            try:
                res = sb.table(SUMMARY_TABLE).select("*").eq("day", day).limit(1).execute()
                r = res.data[0] if res.data else None
            except Exception as e:
                _summary_sb_failed("get_summary()", e)
    if r is None:
        return None
    rows = r.get("rows")
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except ValueError:
            rows = []
    return {"day": str(r.get("day")), "rows": rows or [], "device_count": r.get("device_count") or 0,
            "built_at": r.get("built_at")}


def summary_days():
    """Sorted 'YYYY-MM-DD' list of stored summary days (local SQLite)."""
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        return [r[0] for r in conn.execute(f"SELECT day FROM {SUMMARY_TABLE} ORDER BY day").fetchall()]
