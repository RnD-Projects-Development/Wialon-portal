"""Nightly archive of real Trakker data into FFC's tables in Supabase (the ffc schema).

One daemon thread keeps the last ARCHIVE_DAYS whole days complete. Just after 00:00 PKT it
re-reads the last REFRESH_DAYS days, because the platform can record an event hours after
it happened. At start-up it fills any missing day, newest first. A failed day is tried again
after RETRY_FAILED_SEC. Dashboard pages read the database only and never call Trakker.

Where each number comes from:
    vehicles        get_devices (every vehicle on the account); employee, department and the rest from the
                    vehicle master uploaded on the Vehicles page (ffc_vehicle_master.json is its copy)
    overspeed       get_events: the account's own alert rules
    fatigue         get_events: move_duration
    distance, max   generate_report type 1
    harsh driving   get_history_messages: tag io253 (Teltonika), <alarm> (GT06)
    night km        generate_report type 1: whole-day distance minus the 06:00-21:00 distance

Run one day by hand, from the portal folder:  python -m ffc.trakker_archive 2026-11-04
"""
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import db as dbm
from . import trakker_client as api
from .classify import normalize_event

PKT = timezone(timedelta(hours=5), "PKT")
SOURCE = "trakker"
ARCHIVE_DAYS = 30
PRUNE_KEEP_DAYS = ARCHIVE_DAYS + 5
REFRESH_DAYS = 3
ARCHIVE_AFTER_MIDNIGHT_MIN = 3
RETRY_FAILED_SEC = 15 * 60
TICK_SEC = 60
WORKERS = 4
MAX_FAILED_SHARE = 0.05       # more failed vehicles than this and the day is not stored
HARSH_MERGE_SEC = 10          # the same harsh signal repeated this close together is one event
DAYTIME_FROM, DAYTIME_TO = "06:00", "21:00"   # night km = whole day minus this window
CALC_VERSION = "8"        # bump when a stored day's numbers would change: every day is rebuilt (8: every Trakker vehicle, master from uploads)

SKIPPED_EVENT_TYPES = {"ignition_on", "ignition_off", "offline_duration"}   # routine, not violations
TAG_253 = {"1": "harsh_accel", "2": "harsh_braking", "3": "harsh_cornering"}
HARSH_MESSAGES = {"harsh_accel": "Harsh acceleration", "harsh_braking": "Harsh braking",
                  "harsh_cornering": "Harsh cornering"}
IO253_RE = re.compile(r"<io253>([^<]*)<")
ALARM_RE = re.compile(r"<alarm>([^<]*)<")
PACKET_TIME_FORMAT = "%d-%m-%Y %I:%M:%S %p"

MASTER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffc_vehicle_master.json")

_started = False
_status ={"running_day": None, "last_error": None}


def today_pkt():
    return datetime.now(PKT).date()


def _packet_time(packet):
    try:
        return datetime.strptime(str(packet.get("time")), PACKET_TIME_FORMAT)
    except ValueError:
        return None


def _harsh_kind(packet):
    other = str(packet.get("other") or "")
    match = IO253_RE.search(other)
    if match and match.group(1) in TAG_253:
        return TAG_253[match.group(1)]
    match = ALARM_RE.search(other)
    if match:
        alarm = match.group(1).lower()
        if "accel" in alarm:
            return "harsh_accel"
        if "brak" in alarm:
            return "harsh_braking"
        if "corner" in alarm or "turn" in alarm:
            return "harsh_cornering"
    return None


def night_km(full_day, daytime):
    """Whole-day km minus 06:00-21:00 km. The two reports are rounded separately, so never below 0."""
    full = (full_day or {}).get("distance_km") or 0.0
    day = (daytime or {}).get("distance_km") or 0.0
    return round(max(full - day, 0.0), 2)


def analyse_packets(reg_no, packets):
    """Return (harsh event records, raw harsh signals) for one vehicle's day."""
    timed = sorted(((t, p) for p in packets for t in [_packet_time(p)] if t), key=lambda tp: tp[0])
    events, last_seen, signals = [], {}, 0
    for when, packet in timed:
        kind = _harsh_kind(packet)
        if not kind:
            continue
        signals += 1
        previous, last_seen[kind] = last_seen.get(kind), when
        if previous and (when - previous).total_seconds() <= HARSH_MERGE_SEC:
            continue
        events.append({"reg_no": reg_no, "time": when, "message": HARSH_MESSAGES[kind],
                       "type": "other" if kind == "harsh_cornering" else kind,
                       "speed": packet.get("speed"), "latitude": packet.get("latitude"),
                       "longitude": packet.get("longitude")})
    return events, signals


def fleet_category(group_title):
    return "Management Cars" if "management" in str(group_title).lower() else "Pool Vehicles"


def _norm_reg(reg):
    return "".join(ch for ch in str(reg or "").upper() if ch.isalnum())


# ---- vehicle master ---------------------------------------------------------------------------
# The vehicles table, filled from the Vehicles page (Excel/CSV upload, add, edit), is the master.
# ffc_vehicle_master.json is read only to fill an empty database. It is no longer rewritten on every change:
# the master lives in Supabase, and the json in the deployed folder would be replaced by every folder copy.
MASTER_FIELDS = ["employee_name", "designation", "department", "base_location", "make", "model", "p_no", "category"]
REMOVED_KEY = "VEHICLES_REMOVED"   # settings row: registrations deleted on the Vehicles page (JSON list)


def seed_vehicles_from_json(db):
    """Fill an empty vehicles table from ffc_vehicle_master.json. Never touches an existing master."""
    if db.execute("SELECT 1 FROM vehicles LIMIT 1").fetchone():
        return 0
    try:
        with open(MASTER_PATH, encoding="utf-8") as fh:
            sheet = json.load(fh)
    except (OSError, ValueError):
        return 0
    dbm.upsert_vehicles(db, [{**fields, "reg_no": reg} for reg, fields in sheet.items()])
    db.commit()
    return len(sheet)


def export_vehicle_master(db):
    """Rewrite ffc_vehicle_master.json from the active vehicles, in the order they were added.
    Written to a temporary file first, so a crash never leaves half a file."""
    rows = db.execute("SELECT * FROM vehicles WHERE active = 1 ORDER BY id").fetchall()
    sheet = {r["reg_no"]: {f: r[f] or "" for f in MASTER_FIELDS} for r in rows}
    tmp = MASTER_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(sheet, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, MASTER_PATH)
    return len(sheet)


def removed_vehicles(db):
    try:
        return set(json.loads(dbm.get_setting(db, REMOVED_KEY, "[]") or "[]"))
    except ValueError:
        return set()


def set_removed(db, reg_no, removed):
    """Remember (or forget) that a registration was deleted, so the archive does not add it back."""
    set_removed_many(db, deleted=[reg_no] if removed else [], restored=[] if removed else [reg_no])


def set_removed_many(db, restored=(), deleted=()):
    """set_removed for many registrations: one read and at most one write."""
    keys = removed_vehicles(db)
    before = set(keys)
    keys.difference_update(_norm_reg(r) for r in restored)
    keys.update(_norm_reg(r) for r in deleted)
    if keys != before:
        dbm.set_setting(db, REMOVED_KEY, json.dumps(sorted(keys)))


def collect_day(day):
    """All network work for one day. Holds no database lock, so pages stay responsive."""
    devices = api.get_devices()
    if not devices:
        raise api.TrakkerError("get_devices returned no vehicles")

    def one(device):
        reg_no = str(device.get("name") or "").strip().upper()
        try:
            return reg_no, analyse_packets(reg_no, api.get_history_messages(device["id"], day)), None
        except Exception as exc:  # noqa: BLE001 - counted against MAX_FAILED_SHARE below
            return reg_no, None, api.scrub(exc)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(one, devices))
    failed = [(reg, err) for reg, _a, err in results if err]
    if len(failed) > len(devices) * MAX_FAILED_SHARE:
        raise api.TrakkerError(f"{len(failed)} of {len(devices)} vehicles failed, first: {failed[0][1]}")

    ids = [d["id"] for d in devices]
    return {"devices": devices, "packets": {r: a for r, a, e in results if not e},
            "failed": [r for r, _ in failed], "events": api.get_events(day),
            "stats": api.general_report(ids, day),
            "daytime": api.general_report(ids, day, DAYTIME_FROM, DAYTIME_TO)}


def _sync_devices(db, devices):
    """Match Trakker devices to the vehicle master. A device the master does not have yet is added,
    with make / model from Trakker and a category from its Trakker group; its other details stay blank
    ("Not Available") until the vehicle sheet is uploaded. Master details are never overwritten, a
    deleted registration is not added back, and a vehicle switched off on the Vehicles page stays off.
    Returns ({device name: master registration} for active vehicles, number added)."""
    master = {}
    for row in db.execute("SELECT reg_no, active FROM vehicles").fetchall():
        master.setdefault(_norm_reg(row["reg_no"]), row)
    removed = removed_vehicles(db)
    aliases, added, new_rows, fills = {}, 0, [], []
    for device in devices:
        name = dbm.clean_str(device.get("name")).upper()
        key = _norm_reg(name)
        if not key or key in removed:
            continue
        info = device.get("device_data") or {}
        row = master.get(key)
        if row is None:
            new_rows.append({"reg_no": name, "make": info.get("make"), "model": info.get("model"),
                             "category": fleet_category(device.get("group_title"))})
            master[key] = {"reg_no": name, "active": 1}
            added += 1
            aliases[name] = name
            continue
        # fill only what the master leaves empty; uploaded values always win
        fills.append((dbm.clean_str(info.get("make")), dbm.clean_str(info.get("model")), row["reg_no"]))
        if row["active"]:
            aliases[name] = row["reg_no"]
    dbm.upsert_vehicles(db, new_rows)     # both in one batch each, not one round trip per vehicle
    db.executemany("UPDATE vehicles SET make = CASE WHEN COALESCE(make,'') = '' THEN ? ELSE make END, "
                   "model = CASE WHEN COALESCE(model,'') = '' THEN ? ELSE model END WHERE reg_no = ?", fills)
    return aliases, added


def store_day(db, day, data):
    """Replace this day's Trakker rows in one transaction. Uploaded rows are left alone.

    Every vehicle on the Trakker account is shown (new ones are added to the master), unless it was
    deleted or switched off on the Vehicles page. Data is stored under the master's spelling of the
    registration, so 'BM 0861' on Trakker and 'BM-0861' in the sheet are one vehicle.
    """
    try:
        aliases, added = _sync_devices(db, data["devices"])
        shown_ids = {d.get("id") for d in data["devices"] if dbm.clean_str(d.get("name")).upper() in aliases}
        records, rejected, left_out = [], 0, 0
        for raw in data["events"]:
            if raw.get("type") in SKIPPED_EVENT_TYPES:
                continue
            if raw.get("device_id") not in shown_ids:
                left_out += 1      # switched off / deleted on the Vehicles page, or gone from the account
                continue
            try:
                rec = normalize_event(raw)
            except (ValueError, AttributeError):
                rejected += 1
                continue
            rec["reg_no"] = aliases.get(rec["reg_no"], rec["reg_no"])
            records.append(rec)
        harsh = signals = 0
        for name, (events, count) in data["packets"].items():
            if name not in aliases:
                continue
            signals += count
            for event in events:
                rec = normalize_event(event)
                rec["reg_no"] = aliases[name]
                records.append(rec)
                harsh += 1
        db.execute("DELETE FROM events WHERE event_date = ? AND source = ?", (day, SOURCE))
        db.execute("DELETE FROM daily_stats WHERE stat_date = ? AND source = ?", (day, SOURCE))
        inserted, _dup = dbm.insert_events(db, [r for r in records if r["event_date"] == day], source=SOURCE)
        dbm.upsert_daily_stats(db, [(aliases[name], day, stat["distance_km"], stat["max_speed"],
                                     night_km(stat, data["daytime"].get(name)))
                                    for name, stat in data["stats"].items() if name in aliases], source=SOURCE)
        no_device = db.execute("SELECT COUNT(*) FROM vehicles WHERE active = 1").fetchone()[0] - len(set(aliases.values()))
        detail = (f"v{CALC_VERSION}: {len(aliases)} Trakker vehicles stored ({added} new added to the master, "
                  f"{max(no_device, 0)} master vehicles with no Trakker device), "
                  f"{inserted} events, {harsh} harsh ({signals} raw signals), {rejected} rejected, "
                  f"{left_out} events from vehicles switched off, failed vehicles: {data['failed'] or 'none'}")
        mark_day(db, day, "ok", detail)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return detail


def mark_day(db, day, status, detail):
    db.execute("""INSERT INTO trakker_days (day, status, detail, attempted_at) VALUES (?,?,?,?)
                  ON CONFLICT(day) DO UPDATE SET status = excluded.status, detail = excluded.detail,
                  attempted_at = excluded.attempted_at""", (day, status, detail[:2000], dbm.now_iso()))


def archive_day(db, day):
    """Fetch and store one whole day. Returns (ok, detail). A failure keeps what was stored before."""
    _status["running_day"] = day
    db.commit()   # end the read transaction: collecting a day takes minutes and needs no database
    try:
        return True, store_day(db, day, collect_day(day))
    except Exception as exc:  # noqa: BLE001 - stored on the day and retried by the scheduler
        detail = api.scrub(f"{type(exc).__name__}: {exc}")
        _status["last_error"] = f"{day}: {detail}"
        print(f"[FFC] archive {day} failed: {detail}")
        previous = db.execute("SELECT status FROM trakker_days WHERE day = ?", (day,)).fetchone()
        # a refresh that fails must not hide a day that is already stored complete
        if not (previous and previous["status"] == "ok"):
            mark_day(db, day, "failed", detail)
            db.commit()
        return False, detail
    finally:
        _status["running_day"] = None


def prune(db):
    cutoff = (today_pkt() - timedelta(days=PRUNE_KEEP_DAYS)).isoformat()
    db.execute("DELETE FROM events WHERE event_date < ? AND source = ?", (cutoff, SOURCE))
    db.execute("DELETE FROM daily_stats WHERE stat_date < ? AND source = ?", (cutoff, SOURCE))
    db.execute("DELETE FROM trakker_days WHERE day < ?", (cutoff,))
    db.commit()


def apply_calc_version(db):
    """When the calculation has changed, forget which days are done so the job rebuilds them.
    Stored rows stay on the dashboard until each day's new numbers replace them."""
    if dbm.get_setting(db, "TRAKKER_CALC_VERSION", "") != CALC_VERSION:
        db.execute("DELETE FROM trakker_days")
        dbm.set_setting(db, "TRAKKER_CALC_VERSION", CALC_VERSION)
        db.commit()


def _current(row):
    """A stored day counts as done only if this calculation wrote it. During a restart the old process
    can still finish the day it was on, with the old code, after the new one has started."""
    return str(row["detail"] or "").startswith(f"v{CALC_VERSION}:")


def next_day_to_run(db, now=None):
    """The day the job should work on now, or None. Refresh first, then missing, then failed."""
    now = now or datetime.now(PKT)
    today = now.date()
    if now.hour * 60 + now.minute >= ARCHIVE_AFTER_MIDNIGHT_MIN:
        for n in range(1, REFRESH_DAYS + 1):
            day = (today - timedelta(days=n)).isoformat()
            row = db.execute("SELECT status, detail, attempted_at FROM trakker_days WHERE day = ?",
                             (day,)).fetchone()
            # attempted_at is local time; a server not on PKT only shifts this by hours
            if row is None or (row["status"] == "ok" and (not _current(row)
                                                          or row["attempted_at"][:10] < today.isoformat())):
                return day
    rows = {r["day"]: r for r in db.execute("SELECT day, status, detail, attempted_at FROM trakker_days")}
    for n in range(1, ARCHIVE_DAYS + 1):
        day = (today - timedelta(days=n)).isoformat()
        if day not in rows or (rows[day]["status"] == "ok" and not _current(rows[day])):
            return day
    for n in range(1, ARCHIVE_DAYS + 1):
        day = (today - timedelta(days=n)).isoformat()
        row = rows.get(day)
        if row and row["status"] == "failed":
            age = (datetime.now() - datetime.fromisoformat(row["attempted_at"])).total_seconds()
            if age >= RETRY_FAILED_SEC:
                return day
    return None


def status(db):
    rows = [dict(r) for r in db.execute("SELECT * FROM trakker_days ORDER BY day DESC").fetchall()]
    return {"configured": api.configured(), "running_day": _status["running_day"],
            "last_error": _status["last_error"], "archive_days": ARCHIVE_DAYS,
            "days_ok": sum(1 for r in rows if r["status"] == "ok"),
            "days_failed": [r["day"] for r in rows if r["status"] == "failed"], "days": rows}


def start_scheduler(app):
    """Start the one archive thread. Safe to call more than once in a process."""
    global _started
    if _started:
        return
    _started = True

    def loop():
        try:
            with app.app_context():
                seed_vehicles_from_json(dbm.get_db())   # only when the vehicles table is empty
                dbm.close_db()
        except Exception as exc:  # noqa: BLE001 - the archive still runs without the details
            app.logger.warning("Vehicle master not seeded: %s", exc)
        if not api.configured():
            app.logger.warning("Trakker archive idle: FFC_TRAKKER_USER_API_HASH is not set")
            return
        with app.app_context():
            apply_calc_version(dbm.get_db())
            dbm.close_db()
        while True:
            worked = False
            try:
                with app.app_context():
                    db = dbm.get_db()
                    day = next_day_to_run(db)
                    if day:
                        ok, detail = archive_day(db, day)
                        app.logger.info("Trakker archive %s: %s", day, detail)
                        worked = ok
                        prune(db)
                    dbm.close_db()
            except Exception as exc:  # noqa: BLE001 - the thread must outlive any one bad tick
                app.logger.warning("Trakker archive tick failed: %s", api.scrub(exc))
            if not worked:
                time.sleep(TICK_SEC)

    threading.Thread(target=loop, name="trakker-archive", daemon=True).start()


def _main(argv):
    from . import create_app

    if len(argv) != 2:
        print(__doc__)
        return 2
    app = create_app(start_jobs=False)
    with app.app_context():
        ok, detail = archive_day(dbm.get_db(), argv[1])
    print(("ok: " if ok else "failed: ") + detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
