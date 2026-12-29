"""
Genuine violations API
======================
Every violation a reviewer has marked Genuine, for systems outside the portal. Read-only.

  GET /api/v1/genuine-violations                                 the list, newest first, a page at a time
  GET /api/v1/genuine-violations/summary                         counts by type, vehicle, region and day
  GET /api/v1/genuine-violations/<vehicle_id>/<type>/<time_unix>  one violation

A violation is genuine when portal_violation_reviews holds GENUINE for its vehicle, type and second (the
key the review is attached to; see violation_store.review_key). Its details come from portal_violations,
the archive the portal's own reports read, so the API and the portal always agree.

Only whole archived days are served: the archive keeps the last reports.ARCHIVE_DAYS days, and a day not
calculated yet is listed in "days_not_archived" rather than calculated on the spot, so a request never
waits on Wialon. Unilever only for now (app.py registers the routes with unilever_only=True).

The routes are thin wrappers in app.py; everything here takes the tenant's ReportService and the query
arguments, so it can be tested without the portal running.
"""

from datetime import datetime, timedelta

import fleet_violations as fv
import reports
import violation_store

DEFAULT_DAYS = 7        # period when no from/to is given: the last week of finished days
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

# what each violation is returned with, in this order
FIELDS = ["id", "type", "type_label", "time_unix", "time", "day", "vehicle_id", "vehicle", "driver", "region",
          "speed_kmh", "continuous_drive_minutes", "rest_minutes", "period", "lat", "lon", "location",
          "address", "details", "telemetry", "verdict"]


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------------- arguments

def _parse_day(value, name):
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ApiError(400, f"{name} must be a date like 2026-10-21")


def period(args, today=None):
    """(first day, last day) as dates, from ?from= and ?to= (PKT calendar days, both included). Without
    them: the last DEFAULT_DAYS finished days. Today is never included, since it is not archived yet."""
    today = today or datetime.now(fv.PKT).date()
    yesterday = today - timedelta(days=1)
    last = _parse_day(args["to"], "to") if args.get("to") else yesterday
    first = _parse_day(args["from"], "from") if args.get("from") else last - timedelta(days=DEFAULT_DAYS - 1)
    if first > last:
        raise ApiError(400, "from must be on or before to")
    if last > yesterday:
        raise ApiError(400, f"to must be {yesterday} or earlier: a day is archived once it has finished")
    if (last - first).days + 1 > reports.ARCHIVE_DAYS:
        raise ApiError(400, f"A request may cover at most {reports.ARCHIVE_DAYS} days")
    return first, last


def _limit(args):
    try:
        limit = int(args.get("limit") or DEFAULT_LIMIT)
    except ValueError:
        raise ApiError(400, "limit must be a whole number")
    if not 1 <= limit <= MAX_LIMIT:
        raise ApiError(400, f"limit must be between 1 and {MAX_LIMIT}")
    return limit


def _filters(args, type_keys):
    types = [t.strip().upper() for t in (args.get("type") or "").split(",") if t.strip()]
    unknown = [t for t in types if t not in type_keys]
    if unknown:
        raise ApiError(400, f"Unknown violation type {', '.join(unknown)}. Known: {', '.join(type_keys)}")
    vehicle_id = args.get("vehicle_id")
    if vehicle_id:
        try:
            vehicle_id = int(vehicle_id)
        except ValueError:
            raise ApiError(400, "vehicle_id must be a number")
    region = (args.get("region") or "").strip().lower() or None
    return set(types), vehicle_id, region


# --------------------------------------------------------------------------- reading

def _days(first, last):
    return [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]


def _day_ts(name):
    return int(datetime.strptime(name, "%Y-%m-%d").replace(tzinfo=fv.PKT).timestamp())


def genuine(service, first, last):
    """(genuine violations newest first, days in the period the archive does not hold yet)."""
    if service.store is None or not service.store_ready():
        raise ApiError(503, "The violations archive is not available right now")
    verdicts = service.reviews()
    if service.reviews_error:
        raise ApiError(503, f"Verdicts could not be read: {service.reviews_error}")

    days = _days(first, last)
    done = set(service.archived_days())
    missing = [d for d in days if d not in done]
    if len(missing) == len(days):
        return [], missing
    if not missing:
        # the same read the portal's reports use, cached until a stored day changes
        violations, _meta = service._from_archive([_day_ts(d) for d in days])
    else:
        # a day still being calculated may be half written, so only whole days are kept
        violations = [v for v in service.store.load(days[0], days[-1]) if reports.violation_store_day(v) in done]
        violations, _sure = service.settle(violations)

    # copies, so the cached archive the portal shares is never written to
    picked = [dict(v) for v in violations if verdicts.get(violation_store.review_key(v)) == "GENUINE"]
    service.annotate(picked)
    out, seen = [], set()
    for v in sorted(picked, key=lambda v: (-v["time_unix"], str(v["id"]))):
        key = violation_store.review_key(v)
        if key in seen:      # Wialon fires some alerts twice; one review covers both
            continue
        seen.add(key)
        out.append(v)
    return out, missing


def _keep(v, types, vehicle_id, region):
    return ((not types or v["type"] in types)
            and (vehicle_id is None or v["vehicle_id"] == vehicle_id)
            and (region is None or (v.get("vehicle_region") or "").lower() == region))


def serialize(v, type_labels):
    out = {k: v.get(k) for k in FIELDS}
    out["type_label"] = v.get("type_label") or type_labels.get(v["type"], v["type"])
    out["time"] = fv.fmt_time(v["time_unix"])
    out["day"] = reports.violation_store_day(v)
    out["region"] = v.get("vehicle_region")
    return out


# --------------------------------------------------------------------------- paging

def _cursor(v):
    return f"{v['time_unix']}:{v['id']}"


def _after(items, cursor):
    """The items after the one the cursor names (the list is newest first, then by id)."""
    try:
        t, vid = cursor.split(":", 1)
        t = int(t)
    except ValueError:
        raise ApiError(400, "cursor is not valid: pass back next_cursor exactly as it was returned")
    return [v for v in items if v["time_unix"] < t or (v["time_unix"] == t and str(v["id"]) > vid)]


# --------------------------------------------------------------------------- payloads

def _envelope(tenant, first, last, missing):
    return {"tenant": tenant.key, "from": first.isoformat(), "to": last.isoformat(),
            "days_not_archived": missing}


def list_payload(service, tenant, args, today=None):
    first, last = period(args, today)
    limit = _limit(args)
    types, vehicle_id, region = _filters(args, tenant.type_keys)
    items, missing = genuine(service, first, last)
    items = [v for v in items if _keep(v, types, vehicle_id, region)]
    total = len(items)
    if args.get("cursor"):
        items = _after(items, args["cursor"])
    page = items[:limit]
    return {**_envelope(tenant, first, last, missing),
            "total": total,
            "count": len(page),
            "next_cursor": _cursor(page[-1]) if len(items) > limit else None,
            "violations": [serialize(v, tenant.type_labels) for v in page]}


def summary_payload(service, tenant, args, today=None):
    first, last = period(args, today)
    types, vehicle_id, region = _filters(args, tenant.type_keys)
    items, missing = genuine(service, first, last)
    items = [v for v in items if _keep(v, types, vehicle_id, region)]

    def count(key, label=None):
        tally = {}
        for v in items:
            k = key(v)
            entry = tally.setdefault(k, {**(label(v) if label else {}), "count": 0})
            entry["count"] += 1
        return sorted(tally.values(), key=lambda e: -e["count"])

    return {**_envelope(tenant, first, last, missing),
            "total": len(items),
            "by_type": count(lambda v: v["type"], lambda v: {"type": v["type"],
                                                               "type_label": tenant.type_labels.get(v["type"], v["type"])}),
            "by_vehicle": count(lambda v: v["vehicle_id"], lambda v: {"vehicle_id": v["vehicle_id"], "vehicle": v["vehicle"]}),
            "by_region": count(lambda v: v.get("vehicle_region"), lambda v: {"region": v.get("vehicle_region")}),
            "by_day": sorted(count(lambda v: reports.violation_store_day(v),
                                   lambda v: {"day": reports.violation_store_day(v)}), key=lambda e: e["day"])}


def one_payload(service, tenant, vehicle_id, vtype, time_unix, today=None):
    vtype = vtype.upper()
    if vtype not in tenant.type_keys:
        raise ApiError(400, f"Unknown violation type {vtype}")
    day = _parse_day(reports.day_name(time_unix), "time_unix")
    today = today or datetime.now(fv.PKT).date()
    if not (today - timedelta(days=reports.ARCHIVE_DAYS) <= day < today):
        raise ApiError(404, "That violation is outside the archive window")
    items, missing = genuine(service, day, day)
    if missing:
        raise ApiError(404, f"{day} is not archived yet")
    key = (int(vehicle_id), vtype, int(time_unix))
    hit = next((v for v in items if violation_store.review_key(v) == key), None)
    if not hit:
        raise ApiError(404, "No genuine violation with that vehicle, type and time")
    return serialize(hit, tenant.type_labels)
