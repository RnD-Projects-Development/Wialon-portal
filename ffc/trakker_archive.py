"""Nightly archive of real Trakker data into FFC's tables in Supabase (the ffc schema).

One daemon thread keeps the last ARCHIVE_DAYS whole days complete. Just after 00:00 PKT it
re-reads the last REFRESH_DAYS days, because the platform can record an event hours after
it happened. At start-up it fills any missing day, newest first. A failed day is tried again
after RETRY_FAILED_SEC. Dashboard pages read the database only and never call Trakker.

Where each number comes from:
    vehicles        get_devices (every vehicle on the account); employee, department and the rest from the
                    vehicle master uploaded on the Vehicles page (ffc_vehicle_master.json is its copy)
    overspeed       get_events: the account's own alert rules
    fatigue         get_events: move_duration, kept only when the vehicle's own packets show the drive (verify_fatigue)
    reporting       get_devices: 'online' as it stood just after midnight; last packet of the day otherwise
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
from .classify import classify_message, normalize_event, parse_time, to_float

PKT = timezone(timedelta(hours=5), "PKT")
SOURCE = "trakker"
ARCHIVE_DAYS = 35              # a 31-day month is still whole when its report goes out
PRUNE_KEEP_DAYS = ARCHIVE_DAYS + 10
REFRESH_DAYS = 3
ARCHIVE_AFTER_MIDNIGHT_MIN = 3
RETRY_FAILED_SEC = 15 * 60
TICK_SEC = 60
WORKERS = 4
MAX_FAILED_SHARE = 0.05       # more failed vehicles than this and the day is not stored
HARSH_MERGE_SEC = 10          # the same harsh signal repeated this close together is one event
DAYTIME_FROM, DAYTIME_TO = "06:00", "21:00"   # night km = whole day minus this window
FATIGUE_MIN = 120             # a drive this long without a rest is a fatigue violation (Trakker's own alert limit)
REST_MIN = 15                 # standing still, or silent, this long ends a drive
MOVING_KPH = 5                # at or below this the vehicle is standing
IGNITION_TRUST_KPH = 30       # "ignition off" means parked only up to this speed: a parked tracker drifts at up to
                              # about 20 km/h, and three FFC trackers report ignition off on the open road
STATUS_BEFORE_HOUR = 3        # get_devices tells the status now: it stands for yesterday only this soon after midnight
DEVICES_KEEP_SEC = 300
CALC_VERSION = "9"        # bump when a stored day's numbers would change: every day is rebuilt (9: fatigue checked against packets)

SKIPPED_EVENT_TYPES = {"ignition_on", "ignition_off", "offline_duration"}   # routine, not violations
TAG_253 = {"1": "harsh_accel", "2": "harsh_braking", "3": "harsh_cornering"}
HARSH_MESSAGES = {"harsh_accel": "Harsh acceleration", "harsh_braking": "Harsh braking",
                  "harsh_cornering": "Harsh cornering"}
IGNITION_RE = re.compile(r"<ignition>(\w+)<")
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


# ---- driver fatigue ---------------------------------------------------------------------------
# Trakker's "Move duration longer than" alert counts the time between two packets as driving, however long
# the tracker was silent: BUE-032, parked all day on 2026-12-20, got one of 1064 minutes. So each alert is
# checked against the vehicle's own packets, and what is stored is the drive they show.
def moving_times(packets):
    """Sorted times at which the vehicle was driving."""
    out = []
    for packet in packets:
        when = _packet_time(packet)
        try:
            speed = float(packet.get("speed") or 0)
        except (TypeError, ValueError):
            continue
        if when is None or speed <= MOVING_KPH:
            continue
        ignition = IGNITION_RE.search(str(packet.get("other") or ""))
        if ignition and ignition.group(1).lower() == "false" and speed <= IGNITION_TRUST_KPH:
            continue
        out.append(when)
    return sorted(out)


def drives(moving):
    """[(start, end)]: runs of driving with no rest (standing or silent) of REST_MIN or more between them."""
    out = []
    for when in moving:
        if out and when - out[-1][1] < timedelta(minutes=REST_MIN):
            out[-1][1] = when
        else:
            out.append([when, when])
    return [tuple(d) for d in out]


def verify_fatigue(alerts, moving):
    """The alerts that belong to a real drive of FATIGUE_MIN or more, one per drive, for one vehicle.
    alerts: Trakker's events; moving: moving_times(). Each one kept is a copy with the drive's true length
    in its message, and 'drive_start'. Its time and place are those of the first alert after FATIGUE_MIN of
    driving, or the drive's last alert when all came sooner."""
    timed = sorted(((parse_time(a.get("time")), a) for a in alerts), key=lambda ta: ta[0])
    out = []
    for start, end in drives(moving):
        if end - start < timedelta(minutes=FATIGUE_MIN):
            continue
        mine = [(t, a) for t, a in timed if start <= t < end + timedelta(minutes=REST_MIN)]
        if not mine:
            continue
        _when, alert = next(((t, a) for t, a in mine if t - start >= timedelta(minutes=FATIGUE_MIN)), mine[-1])
        minutes = int((end - start).total_seconds() // 60)
        out.append({**alert, "message": f"Move duration longer than ({minutes} minutes)", "drive_start": start})
    return out


def is_fatigue(event):
    return classify_message(event.get("message"), event.get("type"))[0] == "fatigue"


def check_fatigue(alerts, moving, day, fetch_moving, fetch_alerts):
    """verify_fatigue for one vehicle's day, looking back past midnight when the first drive was already
    under way. fetch_moving() and fetch_alerts() give the day before; each is called only when needed.
    A drive that already counted as a violation on the day before is not counted again."""
    if not alerts:
        return []
    midnight = datetime.fromisoformat(day)
    if not moving or moving[0] - midnight >= timedelta(minutes=REST_MIN):
        return verify_fatigue(alerts, moving)
    before = fetch_moving()
    kept = []
    for alert in verify_fatigue(alerts, sorted(before + moving)):
        start = alert["drive_start"]
        if start < midnight and before and before[-1] - start >= timedelta(minutes=FATIGUE_MIN):
            if any(start <= parse_time(a.get("time")) < midnight for a in fetch_alerts()):
                continue
        kept.append(alert)
    return kept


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
            packets = api.get_history_messages(device["id"], day)
            times = [t for t in map(_packet_time, packets) if t]
            return reg_no, (analyse_packets(reg_no, packets), moving_times(packets), max(times, default=None)), None
        except Exception as exc:  # noqa: BLE001 - counted against MAX_FAILED_SHARE below
            return reg_no, None, api.scrub(exc)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(one, devices))
    failed = [(reg, err) for reg, _a, err in results if err]
    if len(failed) > len(devices) * MAX_FAILED_SHARE:
        raise api.TrakkerError(f"{len(failed)} of {len(devices)} vehicles failed, first: {failed[0][1]}")

    ids = [d["id"] for d in devices]
    read = {r: a for r, a, e in results if not e}
    events, fatigue = _collect_fatigue(day, devices, api.get_events(day), {r: a[1] for r, a in read.items()})
    return {"devices": devices, "packets": {r: a[0] for r, a in read.items()},
            "last_packet": {r: a[2] for r, a in read.items()}, "status": _status_snapshot(devices, day),
            "failed": [r for r, _ in failed], "events": events, "fatigue": fatigue,
            "stats": api.general_report(ids, day),
            "daytime": api.general_report(ids, day, DAYTIME_FROM, DAYTIME_TO)}


def _collect_fatigue(day, devices, events, moving):
    """Swap Trakker's fatigue alerts for the verified ones. moving: {device name: moving_times()}, without the
    vehicles whose packets could not be read: their alerts cannot be checked, so they are left out.
    Returns (events, counts for the day's detail)."""
    names = {d["id"]: str(d.get("name") or "").strip().upper() for d in devices}
    alerts, others = {}, []
    for event in events:
        if is_fatigue(event) and event.get("device_id") in names:
            alerts.setdefault(event["device_id"], []).append(event)
        else:
            others.append(event)
    day_before = (datetime.fromisoformat(day) - timedelta(days=1)).date().isoformat()
    earlier = []     # the day before's events: read once, and only if some drive needs them

    def alerts_before(device_id):
        if not earlier:
            earlier.append([e for e in api.get_events(day_before) if is_fatigue(e)])
        return [e for e in earlier[0] if e.get("device_id") == device_id]

    kept, unchecked = [], 0
    for device_id, mine in alerts.items():
        if names[device_id] not in moving:
            unchecked += len(mine)
            continue
        kept += check_fatigue(mine, moving[names[device_id]], day,
                              lambda: moving_times(api.get_history_messages(device_id, day_before)),
                              lambda: alerts_before(device_id))
    total = sum(map(len, alerts.values()))
    return others + kept, {"alerts": total, "kept": len(kept), "unchecked": unchecked}


def _status_snapshot(devices, day, now=None):
    """{device name: Trakker's status, last report and place} when it can stand for `day`, else {}. The API
    has no history, so only a run soon after that day's midnight can use it."""
    now = now or datetime.now(PKT)
    if now.date() - timedelta(days=1) != datetime.fromisoformat(day).date() or now.hour >= STATUS_BEFORE_HOUR:
        return {}
    out = {}
    for device in devices:
        stamp = device.get("timestamp")
        seen = datetime.fromtimestamp(stamp, PKT).replace(tzinfo=None, microsecond=0) if stamp else None
        out[str(device.get("name") or "").strip().upper()] = {
            "api_status": str(device.get("online") or "").strip().lower() or None, "last_seen": seen,
            "lat": device.get("lat"), "lng": device.get("lng")}
    return out


_contact_lock = threading.Lock()
_devices = {"at": 0.0, "list": []}      # get_devices for the pages, kept DEVICES_KEEP_SEC (an empty list after a failure too)
_day_packets = {}                       # (device id, finished day) -> its last packet, '' = none


def _devices_now():
    if not _devices["at"] or time.time() - _devices["at"] > DEVICES_KEEP_SEC:
        try:
            _devices["list"] = api.get_devices()
        except Exception as exc:  # noqa: BLE001 - the page then says Unknown
            _devices["list"] = []
            print(f"[FFC] vehicle status: {api.scrub(exc)}", file=sys.stderr)
        _devices["at"] = time.time()
    return _devices["list"]


def _last_packet_of(device_id, day):
    """The day's last packet as ISO text, '' when there was none, None when it could not be read."""
    if (device_id, day) not in _day_packets:
        try:
            times = [t for t in map(_packet_time, api.get_history_messages(device_id, day)) if t]
        except Exception:  # noqa: BLE001
            return None
        last = max(times).isoformat() if times else ""
        if day >= datetime.now(PKT).date().isoformat():
            return last
        _day_packets[(device_id, day)] = last
    return _day_packets[(device_id, day)]


def deduce_status(rows, day):
    """Settle the vehicles vehicle_day_rows left Unknown (nothing stored for the day) by asking Trakker for
    their last contact, under the same 24-hour rule. One that has been in contact since `day` ended is
    judged on that day's packets. A vehicle Trakker does not have has no contact. Nothing is stored."""
    unknown = [r for r in rows if r["reporting_status"] == dbm.STATUS_UNKNOWN]
    if not unknown or not api.configured():
        return rows
    day_end = (datetime.fromisoformat(day) + timedelta(days=1)).isoformat()

    def settle(row):
        device = devices.get(_norm_reg(row["reg_no"]))
        stamp = device.get("timestamp") if device else None
        seen = datetime.fromtimestamp(stamp, PKT).replace(tzinfo=None, microsecond=0).isoformat() if stamp else ""
        packet = ""
        if seen >= day_end:
            seen, packet = "", _last_packet_of(device["id"], day)
            if packet is None:
                return
        elif seen:
            row["last_lat"], row["last_lng"] = to_float(device.get("lat")), to_float(device.get("lng"))
        row["reporting_status"] = dbm.reporting_status(day, False, packet, seen)
        row["last_reported"] = max(row["last_reported"], (seen or packet).replace("T", " "))

    with _contact_lock:
        devices = {_norm_reg(d.get("name")): d for d in _devices_now()}
        if devices:
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                list(pool.map(settle, unknown))
    return rows


def _reporting_rows(day, aliases, data, saved):
    """(registration, day, last_packet, api_status, last_seen, lat, lng) per vehicle for daily_stats.
    last_packet is '' when the day was read and held no packet, None when it could not be read.
    saved: the rows stored before, whose status a later re-read must keep."""
    day_end = datetime.fromisoformat(day) + timedelta(days=1)
    rows = []
    for name, reg in aliases.items():
        packet = data["last_packet"].get(name)
        last_packet = packet.isoformat() if packet else ("" if name in data["last_packet"] else None)
        snap, old = data["status"].get(name), saved.get(reg)
        if old and old["api_status"]:
            status = (old["api_status"], old["last_seen"], old["last_lat"], old["last_lng"])
        elif snap:
            seen = snap["last_seen"]
            if seen and seen >= day_end:       # it has reported since midnight already
                seen = packet or seen
            status = (snap["api_status"], seen.isoformat() if seen else None, to_float(snap["lat"]), to_float(snap["lng"]))
        else:
            status = (None, None, None, None)
        rows.append((reg, day, last_packet, *status))
    return rows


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
        saved = {r["reg_no"]: r for r in db.execute(
            "SELECT reg_no, api_status, last_seen, last_lat, last_lng FROM daily_stats WHERE stat_date = ?", (day,)).fetchall()}
        db.execute("DELETE FROM daily_stats WHERE stat_date = ? AND source = ?", (day, SOURCE))
        inserted, _dup = dbm.insert_events(db, [r for r in records if r["event_date"] == day], source=SOURCE)
        dbm.upsert_daily_stats(db, [(aliases[name], day, stat["distance_km"], stat["max_speed"],
                                     night_km(stat, data["daytime"].get(name)))
                                    for name, stat in data["stats"].items() if name in aliases], source=SOURCE)
        dbm.upsert_reporting(db, _reporting_rows(day, aliases, data, saved), source=SOURCE)
        fat = data["fatigue"]
        no_device = db.execute("SELECT COUNT(*) FROM vehicles WHERE active = 1").fetchone()[0] - len(set(aliases.values()))
        detail = (f"v{CALC_VERSION}: {len(aliases)} Trakker vehicles stored ({added} new added to the master, "
                  f"{max(no_device, 0)} master vehicles with no Trakker device), "
                  f"{inserted} events, {harsh} harsh ({signals} raw signals), "
                  f"{fat['kept']} fatigue verified of {fat['alerts']} alerts ({fat['unchecked']} not checkable), {rejected} rejected, "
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
