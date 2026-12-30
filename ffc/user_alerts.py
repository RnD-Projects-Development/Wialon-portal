"""Alert e-mails to vehicle users: serious violations, a few minutes after they happen.

Every CHECK_SEC one thread reads today's events from Trakker and mails each vehicle's user (the vehicle
master's e-mail column) about new highway and motorway overspeeding, tampering, and driver fatigue that the
vehicle's own packets confirm (trakker_archive.check_fatigue). One e-mail per vehicle per check. City
overspeeding is left out: a vehicle can have dozens a day.

Off until an admin switches it on (Users tab), and nothing from before that moment is mailed. alert_log holds
what went out, so an alert is never sent twice, also after a restart. An alert that could not be sent, or that
Trakker received late, is still sent within LOOKBACK_HOURS. Nothing is stored on the dashboard from here: that
stays with the nightly archive.
"""
import threading
import time
from datetime import datetime, timedelta

from flask import render_template

from . import db as dbm
from . import emailer
from . import trakker_archive as archive
from . import trakker_client as api
from .classify import normalize_event

CHECK_SEC = 15 * 60
LOOKBACK_HOURS = 3
LOG_KEEP_DAYS = 45
SERIOUS = ("sv_highway", "sv_motorway", "tampering", "fatigue")
CLAIM_KEY = "USER_ALERTS_CLAIM"
_started = False
_status = {"last_check": None, "last_error": None}


def already_sent(known, record):
    """known: {(reg_no, event_type): {logged times}}. A fatigue alert is logged under the start of its drive.
    Packets that arrive late can move that start back, so any logged start within the drive counts."""
    times = known.get((record["reg_no"], record["event_type"]), ())
    if record["event_type"] == "fatigue":
        return any(record["log_time"] <= t <= record["event_time"] for t in times)
    return record["log_time"] in times


def _record(event, reg_no):
    record = normalize_event(event)
    start = event.get("drive_start")
    return {**record, "reg_no": reg_no, "log_time": start.isoformat() if start else record["event_time"]}


def new_alerts(events, owners, since, known, verify):
    """{reg_no: [records, oldest first]} to mail now.
    events: Trakker's; owners: {normalised registration: master registration} of vehicles with an address;
    since: ISO time; verify(device_id, alerts) -> the fatigue alerts that are real."""
    found, fatigue = {}, {}
    for event in events:
        reg = owners.get(archive._norm_reg(event.get("device_name") or event.get("name")))
        if not reg or event.get("type") in archive.SKIPPED_EVENT_TYPES:
            continue
        if archive.is_fatigue(event):
            fatigue.setdefault((reg, event.get("device_id")), []).append(event)
            continue
        try:
            record = _record(event, reg)
        except (ValueError, AttributeError):
            continue
        found.setdefault(reg, []).append(record)
    for (reg, device_id), alerts in fatigue.items():
        if any(_record(a, reg)["event_time"] >= since for a in alerts):     # only then are packets worth reading
            found.setdefault(reg, []).extend(_record(a, reg) for a in verify(device_id, alerts))
    out = {}
    for reg, records in found.items():
        seen, keep = set(), []
        for r in sorted(records, key=lambda r: r["event_time"]):
            key = (r["event_type"], r["log_time"])
            if r["event_type"] in SERIOUS and r["event_time"] >= since and key not in seen and not already_sent(known, r):
                seen.add(key)
                keep.append(r)
        if keep:
            out[reg] = keep
    return out


def _verifier(day):
    before = (datetime.fromisoformat(day) - timedelta(days=1)).date().isoformat()

    def verify(device_id, alerts):
        moving = archive.moving_times(api.get_history_messages(device_id, day))
        return archive.check_fatigue(
            alerts, moving, day, lambda: archive.moving_times(api.get_history_messages(device_id, before)),
            lambda: [e for e in api.get_events(before) if archive.is_fatigue(e) and e.get("device_id") == device_id])
    return verify


def build_mail(customer, vehicle, records):
    rows = []
    for r in records:
        lat, lng = r["latitude"], r["longitude"]
        rows.append([r["event_time"].replace("T", " "), dbm.EVENT_LABELS[r["event_type"]], r["raw_message"],
                     f"{r['speed']:.0f} km/h" if r["speed"] is not None else "",
                     {"href": f"https://maps.google.com/maps?q={lat},{lng}", "text": "View Location"}
                     if lat is not None and lng is not None else ""])
    n = len(records)
    what = f"{n} violation{'s' if n > 1 else ''}"
    html = render_template("email_notice.html", customer=customer, heading=f"Violation alert: {vehicle['reg_no']}",
                           intro=f"{what} recorded for {vehicle['reg_no']}"
                                 + (f" ({vehicle['employee_name']})" if vehicle["employee_name"] else "") + ". Times are Pakistan time.",
                           headers=["Time", "Violation", "Message", "Speed", "Location"], table=rows, note="")
    return f"{customer} – Violation alert – {vehicle['reg_no']} – {what}", html


def check(db, customer, now=None):
    """One pass. Returns the number of e-mails sent."""
    if not emailer.user_mail_on(db, "alerts"):
        return 0
    problem = emailer.config_problem(need_recipients=False)
    if problem:
        raise RuntimeError(problem)
    emailer.follow_test_address(db)
    now = now or datetime.now(archive.PKT).replace(tzinfo=None, microsecond=0)
    vehicles = {v["reg_no"]: v for v in dbm.list_vehicles(db) if emailer.valid_addresses(v["email"])}
    if not vehicles or not emailer._claim(db, CLAIM_KEY):
        return 0
    sent = 0
    try:
        since = max(dbm.get_setting(db, emailer.ALERTS_SINCE_KEY, ""), (now - timedelta(hours=LOOKBACK_HOURS)).isoformat())
        known = {}
        for r in db.execute("SELECT reg_no, event_type, event_time FROM alert_log WHERE sent_at >= ?",
                            ((datetime.now() - timedelta(days=3)).isoformat(),)).fetchall():
            known.setdefault((r["reg_no"], r["event_type"]), set()).add(r["event_time"])
        db.commit()     # the Trakker calls below need no database
        owners = {archive._norm_reg(reg): reg for reg in vehicles}
        days = [now.date()] + ([now.date() - timedelta(days=1)] if now.hour < LOOKBACK_HOURS else [])
        pending = {}
        for day in sorted(d.isoformat() for d in days):
            for reg, records in new_alerts(api.get_events(day), owners, since, known, _verifier(day)).items():
                pending.setdefault(reg, []).extend(records)
        for reg, records in pending.items():
            subject, html = build_mail(customer, vehicles[reg], records)
            to, prefix, who = emailer.user_target(emailer.valid_addresses(vehicles[reg]["email"]))
            results = emailer.send_email(to, [], prefix + subject, html)     # raises when the server is unreachable
            refused = [e for e in results.values() if e]
            if len(refused) == len(results):
                _status["last_error"] = f"{reg}: {refused[0]}"
                continue
            db.executemany("INSERT INTO alert_log (reg_no, event_type, event_time, recipients, sent_at) VALUES (?,?,?,?,?) "
                           "ON CONFLICT DO NOTHING", [(reg, r["event_type"], r["log_time"], who, dbm.now_iso()) for r in records])
            db.commit()
            sent += 1
        db.execute("DELETE FROM alert_log WHERE sent_at < ?", ((datetime.now() - timedelta(days=LOG_KEEP_DAYS)).isoformat(),))
        db.commit()
    finally:
        db.rollback()
        emailer._release(db, CLAIM_KEY)
    return sent


def status():
    return dict(_status)


def start_worker(app):
    """Start the one alert thread. Safe to call more than once in a process."""
    global _started
    if _started:
        return
    _started = True

    def run():
        time.sleep(60)       # let the portal finish starting
        while True:
            try:
                with app.app_context():
                    _status["last_error"] = None
                    sent = check(dbm.get_db(), app.config.get("CUSTOMER_NAME", "FFC"))
                    _status["last_check"] = dbm.now_iso()
                    if sent:
                        app.logger.info("User alerts: %s e-mail(s) sent", sent)
            except Exception as exc:  # noqa: BLE001 - the thread must outlive any one bad pass
                _status["last_error"] = api.scrub(exc)[:300]
                app.logger.warning("User alerts: %s", _status["last_error"])
            time.sleep(CHECK_SEC)

    threading.Thread(target=run, name="user-alerts-mail", daemon=True).start()
