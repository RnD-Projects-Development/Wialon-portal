"""
Export a whole month (or any run of past days) of a tenant's violations to Excel
================================================================================
The portal's custom period only covers the days its archive still holds (reports.ARCHIVE_DAYS), so
older days cannot be exported from the page. This rebuilds them the way the nightly archive does and
writes the same two workbooks the portal's export buttons give:

  Violations_<period>.xlsx            the violations table (/api/export-xlsx)
  Violation_Dashboard_<period>.xlsx   the management dashboard workbook (/api/export-dashboard-xlsx)

Days still in Supabase are read from it as they are. Other days are recalculated from Wialon with the
same code and the current limits, and kept only in a local cache (export_cache/<tenant>/), never
written to Supabase: no archive rows change, no automatic reviews are saved and no alert emails go out.
Stored verdicts (Genuine / False) are read from the reviews table, which is never pruned.

  python export_month.py                                  October 2026, Unilever
  python export_month.py --first 2026-10-01 --last 2026-10-31 --tenant unilever

A rerun reuses the days already recalculated, so it can be stopped and started again.
"""

import argparse
import gzip
import json
import os
import sys
import time
import types
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)
sys.path.insert(0, BASE_DIR)


def load_app():
    """app.py as a module, without the background jobs it starts on import (the archive scheduler, alert
    emails, FleetView archive): this script must only read."""
    path = os.path.join(BASE_DIR, "app.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    start = "if not _RELOADER_PARENT:\n    start_background_jobs()"
    if start not in src:
        sys.exit("app.py no longer starts its jobs the way this script expects; not loading it.")
    src = src.replace(start, "pass  # background jobs left off by export_month.py")
    mod = types.ModuleType("app")
    mod.__file__ = path
    sys.modules["app"] = mod
    exec(compile(src, path, "exec"), mod.__dict__)
    mod.start_background_jobs = lambda: None      # in case anything reaches before_request
    return mod


def main():
    ap = argparse.ArgumentParser(description="Export past days of violations to the portal's Excel format.")
    ap.add_argument("--first", default="2026-10-01")
    ap.add_argument("--last", default="2026-10-31")
    ap.add_argument("--tenant", default="unilever")
    ap.add_argument("--out", default=os.path.join(BASE_DIR, "exports"))
    a = ap.parse_args()

    app = load_app()
    reports, fv = app.reports, app.fleet_violations
    if a.tenant not in app.PORTALS:
        sys.exit(f"The {a.tenant} portal is not configured in .env.")
    p = app.PORTALS[a.tenant]
    svc = p.reports
    if not svc.store_ready():
        sys.exit("Supabase archive tables are not reachable.")

    def unix(day):
        return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=fv.PKT).timestamp())

    time_from, time_to = unix(a.first), unix(a.last) + reports.DAY_SEC
    if time_to > reports.day_start(int(time.time())):
        sys.exit("Only whole past days can be exported.")
    days = list(range(time_from, time_to, reports.DAY_SEC))

    cache_dir = os.path.join(BASE_DIR, "export_cache", a.tenant)
    os.makedirs(cache_dir, exist_ok=True)
    stored = svc.store.done_days(a.first, a.last)
    print(f"{p.tenant.label}: {a.first} to {a.last}, {len(days)} days. "
          f"{len(stored)} still in Supabase, {len(days) - len(stored)} to recalculate from Wialon.")

    violations, sources = [], {}
    for i, day in enumerate(days, 1):
        name = reports.day_name(day)
        started = time.time()
        if name in stored:
            got = svc.store.load(name, name)
            sources[name] = "archive"
        else:
            path = os.path.join(cache_dir, f"day_{name}.json.gz")
            got = None
            if os.path.exists(path):
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    got = json.load(f)["violations"]
            if got is None:
                built = svc.build_window(day, day + reports.DAY_SEC,
                                         lambda step: print(f"    {name}: {step}", flush=True))
                got = app.with_locations(p, built["violations"])
                with gzip.open(path, "wt", encoding="utf-8") as f:
                    json.dump({"day": name, "built_at": int(time.time()), "violations": got}, f)
            sources[name] = "recalculated"
        violations += got
        print(f"  [{i}/{len(days)}] {name}: {len(got)} violations ({sources[name]}, "
              f"{round(time.time() - started)} s)", flush=True)

    violations, sure = svc.settle(violations)
    if not sure:
        sys.exit("Wialon's geofences could not be read, so overspeed alerts cannot be sorted by road. Try again.")

    # the same de-duplication build_report() does
    seen, unique = set(), []
    for v in sorted(violations, key=lambda v: v["time_unix"], reverse=True):
        key = (v["vehicle_id"], v["type"], v["time_unix"])
        if key not in seen and time_from <= v["time_unix"] < time_to:
            seen.add(key)
            unique.append(v)

    # verdicts for the whole period (the portal only holds the last 95 days in memory); where nothing is
    # stored, what the automatic review rules would say, kept in memory only
    known = svc.store.load_reviews(time_from)
    import auto_review
    import violation_store
    ruled = 0
    for key, (verdict, _rule) in auto_review.decide(auto_review.rules(svc.tenant_key), unique, svc.roads).items():
        if key not in known:
            known[key] = verdict
            ruled += 1
    svc._reviews, svc._reviews_loaded, svc._reviews_at = known, True, time.time()
    reviewed = sum(1 for v in unique if violation_store.review_key(v) in known)
    print(f"{len(unique)} violations; {reviewed} with a verdict ({ruled} from the automatic rules only).")

    label = app.custom_label(a.first, a.last)
    rep = {
        "id": "export" + a.first.replace("-", ""),
        "label": label,
        "fleet_size": svc.fleet_count(),
        "from_unix": time_from,
        "to_unix": time_to,
        "from": fv.fmt_time(time_from),
        "to": fv.fmt_time(time_to - 1),
        "generated_at": fv.fmt_time(int(time.time())),
        "days": len(days),
        "archive": {"source": "archive"},
        "violations": unique,
    }
    svc.reports[rep["id"]] = rep

    os.makedirs(a.out, exist_ok=True)
    api = p.tenant.api
    for route, view in (("/export-xlsx", app.api_export_xlsx),
                        ("/export-dashboard-xlsx", app.api_export_dashboard_xlsx)):
        with app.app.test_request_context(f"{api}{route}?report_id={rep['id']}"):
            resp = app.app.make_response(view())
        if resp.status_code != 200:
            sys.exit(f"{route} failed: {resp.get_data(as_text=True)[:500]}")
        disposition = resp.headers.get("Content-Disposition", "")
        filename = disposition.split('filename="', 1)[1].split('"', 1)[0]
        target = os.path.join(a.out, filename)
        with open(target, "wb") as f:
            f.write(resp.get_data())
        print(f"Wrote {target}")

    recalculated = sorted(d for d, s in sources.items() if s == "recalculated")
    if recalculated:
        print(f"Recalculated from Wialon with today's limits and driver list: {recalculated[0]} to {recalculated[-1]}"
              f" ({len(recalculated)} days).")


if __name__ == "__main__":
    main()
