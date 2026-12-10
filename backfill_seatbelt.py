"""
Backfill the seat belt state into archived violations
=====================================================
Violations archived before the portal read the seat belt sensor have no "seatbelt" in their telemetry.
This fills it in without recalculating anything: for each archived violation it re-reads the few minutes
of telemetry around it (the same read reports.ReportService._attach_telemetry makes when a day is built),
takes the seat belt state at the violation, and writes the row back with every other field untouched.
A vehicle without a seat belt sensor is marked "No sensor" with no Wialon read at all.

Each day's built_at is moved to now once its rows are written, so cached reports (in the portal and in
browsers, which key them on it) are rebuilt with the new column.

  python backfill_seatbelt.py                 # every archived day of the Unilever portal
  python backfill_seatbelt.py --dry-run       # read and count only, write nothing
  python backfill_seatbelt.py --day 2026-10-19

Safe to run twice: rows that already carry a seat belt state are skipped.
"""

import argparse
import copy
import os
import sys
import time
from datetime import datetime, timedelta

import fleet_violations as fv
import reports
import tenants
import violation_store
from supabase_client import db

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def backfill_day(service, store, day, dry_run):
    rows = store.load(day, day)
    todo = [v for v in rows if v.get("telemetry") and "seatbelt" not in v["telemetry"]]
    if not todo:
        return len(rows), 0, {}
    sensors = service.seatbelts()
    reads = [v for v in todo if v["vehicle_id"] in sensors]
    # a fresh copy with no telemetry, so _attach_telemetry reads it again; only its seat belt is kept
    fresh = [dict(copy.deepcopy(v), telemetry=None) for v in reads]
    service._attach_telemetry(fresh)
    state = {(v["vehicle_id"], v["type"], v["time_unix"], v["id"]): (v.get("telemetry") or {}).get("seatbelt")
             for v in fresh}
    counts = {}
    for v in todo:
        if v["vehicle_id"] in sensors:
            belt = state.get((v["vehicle_id"], v["type"], v["time_unix"], v["id"]))
        else:
            belt = fv.NO_SENSOR
        v["telemetry"]["seatbelt"] = belt
        counts[belt] = counts.get(belt, 0) + 1
    if not dry_run:
        out = [violation_store.to_row(v) for v in todo]
        for i in range(0, len(out), violation_store.INSERT_CHUNK):
            store.client.table(store.violations_table).upsert(
                out[i:i + violation_store.INSERT_CHUNK], on_conflict="id").execute()
        store.client.table(store.days_table).update(
            {"built_at": datetime.now(fv.PKT).isoformat()}).eq("day", day).execute()
    return len(rows), len(todo), counts


def main():
    a = argparse.ArgumentParser(description="Fill the seat belt state into archived violations.")
    a.add_argument("--tenant", default="unilever", choices=sorted(tenants.TENANTS))
    a.add_argument("--day", help="one day, YYYY-MM-DD (default: every archived day)")
    a.add_argument("--dry-run", action="store_true", help="read and count only, write nothing")
    args = a.parse_args()

    tenant = tenants.TENANTS[args.tenant]
    if not tenant.seatbelt_sensor:
        sys.exit(f"{tenant.label} has no seat belt sensor: nothing to backfill.")
    store = violation_store.ViolationStore(db.supabase_client, prefix=tenant.table_prefix,
                                           alerts=tenant.fatigue_alerts)
    # read-only use of the service: no driver lookup or locator, so it could never archive a day
    service = reports.ReportService(cache_dir=os.path.join(tenant.output_dir, "report_cache"), store=store,
                                    tenant=tenant)
    if args.day:
        days = [args.day]
    else:
        today = datetime.now(fv.PKT).date()
        first = (today - timedelta(days=reports.PRUNE_KEEP_DAYS)).isoformat()
        days = sorted(store.done_days(first, (today - timedelta(days=1)).isoformat()))
    print(f"{tenant.label}: {len(days)} archived day(s){' (dry run)' if args.dry_run else ''}")
    total = filled = 0
    started = time.time()
    for day in days:
        n, done, counts = backfill_day(service, store, day, args.dry_run)
        total += n
        filled += done
        print(f"  {day}: {n} violations, {done} filled {counts}", flush=True)
    print(f"Done: {filled} of {total} violations filled in {round(time.time() - started)} s")


if __name__ == "__main__":
    main()
