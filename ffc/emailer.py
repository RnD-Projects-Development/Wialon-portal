"""Report e-mails. Every night ONE e-mail: the daily report, Management then Staff / Pool, and the list of
non-reporting vehicles. On the 16th and the 1st one more: the fortnight just ended, and on the 1st the month
with it. The list and that second e-mail wait for an admin to switch them on (Users tab), as does each vehicle
user's own daily and monthly report (see "vehicle users" below).

Everything comes from the portal's .env (re-read at every send, so a corrected password needs no restart; .env wins
over the process environment), nothing from the database:
    SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_EMAIL (sender address),
    SMTP_FROM_NAME, SMTP_USE_TLS (STARTTLS, default true), SMTP_SSL (implicit TLS, default false),
    SMTP_CA_FILE (the Exchange server's self-signed certificate), SMTP_TLS_INSECURE (skip cert check)
    FFC_REPORT_TO     - comma-separated: the report's To line
    FFC_REPORT_CC     - comma-separated: its CC line (optional)
    FFC_BASE_URL      - public URL of the dashboard, used for links in the mail

Each e-mail goes to To + CC as above, with every part's summary in the body and an Excel file per part. (Until
2026-11-16 every address got its own copy of each group's report, eight messages a night, which ran into the
Exchange server's per-minute sending limit; 2026-11-20 to 2026-12-30 every report was an e-mail of its own.)

A worker thread of its own (start_worker) mails yesterday's report once the nightly Trakker archive has
stored that day, just after 00:00 PKT. It is separate from the archive thread so a slow or unreachable
mail server never holds the archive up. Each e-mail is one report_log row. A day that could not be sent
(mail server unreachable, PC off) is retried every RETRY_SEC and caught up later, as long as it is within
the last CATCHUP_DAYS. The dashboard's Send button logs as a manual send, which never counts as the
nightly one.
"""
import calendar
import os
import re
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from datetime import date, datetime, timedelta, timezone

from flask import render_template

from . import db as dbm
from . import trakker_archive
from .report import build_daily_report_xlsx, build_list_xlsx, period_name

# the portal's .env, one folder up: the SMTP settings are shared with it
ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
DAILY_GROUPS = ("management", "staff")
NIGHTLY = "daily"                    # report_log.fleet_group of the nightly e-mail; a group's name when it carried
                                     # that group alone (2026-11-20 to 12-30), "manual:<groups>" when sent by hand
SENT_KEY = "DAILY_REPORT_SENT_FOR"   # settings row: last day whose daily e-mail went out
START_KEY = "DAILY_REPORT_START"     # settings row: first day the automatic send is responsible for
PERIOD_CATCHUP_DAYS = 7              # the same for a fortnight or a month
NON_REPORTING = "nonreporting"       # report_log kind of the list while it was an e-mail of its own (until 2026-12-30).
                                     # The others: "fortnight", "monthly" (month and fortnight), "user:daily", "user:monthly"
SCHEDULED_KEY = "SCHEDULED_REPORTS_ENABLED"      # settings row: "1" once an admin switches them on (Users tab)
SCHEDULED_START_KEY = "SCHEDULED_REPORT_START"   # settings row: first day those are responsible for
CATCHUP_DAYS = 3                     # a missed day is still sent if it is one of the last 3 days
RETRY_SEC = 15 * 60
POLL_SEC = 60
SEND_TIMEOUT = 30
XLSX_SCOPE = {"management": "Management", "staff": "Staff / Pool", "all": "All Vehicles"}   # Excel title suffix
XLSX_TYPE = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")
_last_attempt = {}   # day -> time of the last try in this process
_status = {"worker": False, "last_check": None, "last_error": None}
_worker_started = False


# --------------------------------------------------------------------------- configuration
def _dotenv():
    """The .env file as a dict, read fresh each time."""
    values = {}
    try:
        with open(ENV_PATH, encoding="utf-8-sig") as fh:  # -sig: Notepad may start the file with a BOM, which hid the first entry
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip().strip("'\"")
    except OSError:
        pass
    return values


def _getter():
    env = _dotenv()
    return lambda key, default="": (env.get(key) or os.environ.get(key) or default).strip()


def smtp_config(db=None):  # noqa: ARG001 - db kept so old callers still work
    get = _getter()

    def flag(key, default):
        return get(key, default).lower() in ("1", "true", "yes", "on")

    try:
        port = int(get("SMTP_PORT", "587") or 587)
    except ValueError:
        port = 587
    ca = get("SMTP_CA_FILE")
    if ca and not os.path.isabs(ca):
        ca = os.path.join(os.path.dirname(ENV_PATH), ca)
    return {
        "host": get("SMTP_HOST"),
        "port": port,
        "user": get("SMTP_USER"),
        "password": get("SMTP_PASSWORD") or get("SMTP_PASS"),
        "sender": get("SMTP_EMAIL") or get("SMTP_FROM"),
        "sender_name": get("SMTP_FROM_NAME"),
        "tls": flag("SMTP_USE_TLS", "true"),
        "ssl": flag("SMTP_SSL", "false"),
        "ca_file": ca,
        "insecure": flag("SMTP_TLS_INSECURE", "false"),
        "base_url": get("FFC_BASE_URL").rstrip("/"),
    }


def _addresses(raw):
    out = []
    for e in raw.replace(";", ",").replace("\n", ",").split(","):
        e = e.strip()
        if e and e.lower() not in {x.lower() for x in out}:
            out.append(e)
    return out


def report_to():
    return _addresses(_getter()("FFC_REPORT_TO"))


def report_cc():
    """CC, minus anyone already on the To line."""
    to = {e.lower() for e in report_to()}
    return [e for e in _addresses(_getter()("FFC_REPORT_CC")) if e.lower() not in to]


def recipients():
    """Everyone the nightly report goes to (To then CC)."""
    return report_to() + report_cc()


def config_problem(cfg=None, need_recipients=True):
    """Why mail cannot go out, in words an admin can act on, or None."""
    cfg = cfg or smtp_config()
    missing = [name for name, ok in (("SMTP_HOST", cfg["host"]), ("SMTP_EMAIL", cfg["sender"]),
                                     ("SMTP_PASSWORD", cfg["password"] or not cfg["user"])) if not ok]
    if need_recipients and not report_to():
        missing.append("FFC_REPORT_TO")
    if missing:
        return "Missing in .env: " + ", ".join(missing)
    if cfg["ca_file"] and not cfg["insecure"] and not os.path.isfile(cfg["ca_file"]):
        return f"SMTP_CA_FILE not found: {os.path.basename(cfg['ca_file'])}"
    return None


def _tls_context(cfg):
    if cfg["insecure"]:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if cfg["ca_file"] and not os.path.isfile(cfg["ca_file"]):
        raise RuntimeError(f"SMTP_CA_FILE not found: {cfg['ca_file']}")
    return ssl.create_default_context(cafile=cfg["ca_file"] or None)


# --------------------------------------------------------------------------- the report
def _fmt(d):
    return datetime.strptime(d, "%Y-%m-%d").strftime("%d-%b-%Y")


def _section(db, customer, group, d_from, d_to, regs=None):
    """One fleet group's part of the e-mail, and its Excel attachment. regs: only these vehicles (a user's own)."""
    group = dbm.normalize_group(group)
    label = "Your vehicles" if regs is not None else dbm.FLEET_GROUPS[group]["label"]
    rows = trakker_archive.deduce_status(dbm.vehicle_day_rows(db, d_from, d_to, group=group, regs=regs), d_to)
    rows.sort(key=lambda r: (-r["total_violations"], -r["distance_km"], r["reg_no"]))
    summary = dbm.summarize(rows)
    by_dept = {}
    for r in rows:
        d = by_dept.setdefault(r["department"], {"department": r["department"], "vehicles": 0, "distance_km": 0, "total_violations": 0})
        d["vehicles"] += 1
        d["distance_km"] += r["distance_km"]
        d["total_violations"] += r["total_violations"]
    depts = sorted(by_dept.values(), key=lambda d: -d["total_violations"])[:8]
    for d in depts:
        d["distance_km"] = round(d["distance_km"])
    # Audit_Logs lists the violation events only, so its row count matches Total Violations
    clause, params = dbm.group_clause(group)
    rclause, rparams = dbm.reg_clause(regs, "e.reg_no")
    events = db.execute(
        """SELECT e.reg_no, e.event_time, e.raw_message, e.event_type, e.speed, e.latitude, e.longitude FROM events e
           LEFT JOIN vehicles v ON v.reg_no = e.reg_no
           WHERE e.event_date BETWEEN ? AND ? AND e.event_type != 'other' AND """ + clause + " AND " + rclause
        + " ORDER BY e.reg_no, e.event_time", (d_from, d_to, *params, *rparams)).fetchall()
    vehicles = [dict(v) for v in db.execute("SELECT * FROM vehicles ORDER BY id").fetchall()]
    xlsx = build_daily_report_xlsx(customer, d_from, d_to, rows, summary, [dict(e) for e in events],
                                   title_suffix=label if regs is not None else XLSX_SCOPE.get(group, label), vehicles=vehicles)
    slug = "My_Vehicles" if regs is not None else {"management": "Management", "staff": "Staff", "all": "All"}[group]
    fname = f"FFC_Fleet_Safety_{slug}_{d_from}" + (f"_to_{d_to}" if d_to != d_from else "") + ".xlsx"
    return {"group": group, "group_label": label, "summary": summary,
            "top": rows if regs is not None else [r for r in rows if r["total_violations"] > 0][:10],
            "depts": [] if regs is not None else depts,
            "xlsx": xlsx.getvalue(), "filename": fname}


def build_report(db, customer, groups, d_from, d_to, regs=None, also=(), non_reporting=False):
    """Everything one e-mail needs: subject, html body, and one Excel attachment per part.
    groups: one group name, or several (the nightly e-mail: Management and Staff / Pool).
    also: more periods, [(first day, last day)] inside this one, reported after it (the month's last fortnight).
    non_reporting: add the list of vehicles out of contact at the end of the last day.
    regs: a vehicle user's own registrations. That report must hold nothing about any other vehicle."""
    groups = [groups] if isinstance(groups, str) else list(groups)
    sections = []
    for a, b in [(d_from, d_to), *also]:
        for g in groups:
            s = _section(db, customer, g, a, b, regs)
            s["title"] = f"{period_name(a, b)} · {s['group_label']} · {_fmt(a)} to {_fmt(b)}" if also else s["group_label"]
            sections.append(s)
    main = sections[:len(groups)]            # the totals are the first period's: the others lie inside it
    silent = build_non_reporting(db, customer, d_to) if non_reporting else None
    attachments = [(s["xlsx"], s["filename"]) for s in sections] + (silent["attachments"] if silent else [])
    unregistered = [] if regs is not None else [r["reg_no"] for r in dbm.vehicle_day_rows(db, d_from, d_to, group="all") if r["unregistered"]]
    period = _fmt(d_from) if d_from == d_to else f"{_fmt(d_from)} to {_fmt(d_to)}"
    title = " & ".join(s["group_label"] for s in main)
    names = [period_name(a, b) for a, b in [(d_from, d_to), *also]]
    heading = f"{' and '.join(n for n in names if n)} Fleet Safety Report".strip()
    html = render_template("email_report.html", customer=customer, heading=heading, for_user=regs is not None, sections=sections, title_label=title,
                           period=period, unregistered=unregistered, base_url=smtp_config()["base_url"],
                           d_from=d_from, d_to=d_to, event_labels=dbm.EVENT_LABELS,
                           silent=silent, files=len(attachments))
    total = {"total_violations": sum(s["summary"]["total_violations"] for s in main),
             "total_vehicles": sum(s["summary"]["total_vehicles"] for s in main)}
    return {"subject": f"{customer} – {heading} ({title}) – {period}", "html": html,
            "attachments": attachments, "sections": sections, "silent": silent,
            "summary": sections[0]["summary"] if len(sections) == 1 else total,
            # single-group callers (the dashboard's Excel download) still get these two directly
            "xlsx": sections[0]["xlsx"], "filename": sections[0]["filename"], "label": title}


# --------------------------------------------------------------------------- sending
# Exchange (TPL-PRI-EXCH01) accepts only a few messages a minute from one sender. Past that it answers
# "421 4.4.2 Message submission rate for this client has exceeded the configured limit" and drops the
# connection. With one message a night that is unlikely now, but a send refused that way still waits
# RATE_WAIT_SEC and is tried again on a new connection, up to RATE_RETRIES times.
RATE_WAIT_SEC = 65
RATE_RETRIES = 3
_send_lock = threading.Lock()   # one send at a time (nightly worker, the Send button), so they never add up


def _rate_limited(exc):
    text = str(exc).lower()
    return getattr(exc, "smtp_code", None) == 421 or "4.4.2" in text or "rate" in text and "exceed" in text


def _connect(cfg):
    if cfg["ssl"]:
        server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=SEND_TIMEOUT, context=_tls_context(cfg))
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=SEND_TIMEOUT)
    server.ehlo()
    if cfg["tls"] and not cfg["ssl"]:
        server.starttls(context=_tls_context(cfg))
        server.ehlo()
    if cfg["user"]:
        server.login(cfg["user"], cfg["password"])
    return server


def _close(server):
    # A failing QUIT must not throw the result away: the message really did go out.
    try:
        server.quit()
    except Exception:  # noqa: BLE001
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass


def _failure(exc, waits):
    """The mail server's real reason, in plain words, for the e-mail log."""
    waited = f" (still refused after {waits} one-minute wait{'s' if waits > 1 else ''})" if waits else ""
    if _rate_limited(exc):
        return f"Refused by the mail server: too many e-mails per minute (421 4.4.2 sending limit){waited}"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return f"Every address was rejected by the mail server: {exc}"[:300]
    if isinstance(exc, (smtplib.SMTPServerDisconnected, ConnectionError, TimeoutError)):
        return f"Mail server connection dropped while sending: {exc}"[:300]
    return f"Mail server refused the e-mail: {exc}"[:300]


def send_email(to, cc, subject, html, attachments=(), cfg=None, sleep=time.sleep):
    """Send ONE message to `to` with `cc` on copy. attachments: (bytes, filename) pairs of .xlsx files.
    Returns {address: None if delivered to the mail server, else why not}: the server can accept the
    message for some addresses and reject others. A refusal for sending too fast waits RATE_WAIT_SEC and
    tries again. A connection or login failure raises, since then nobody got it."""
    cfg = cfg or smtp_config()
    problem = config_problem(cfg, need_recipients=False)
    if problem:
        raise RuntimeError(problem)
    if not to:
        raise RuntimeError("No To address")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg["sender_name"], cfg["sender"])) if cfg["sender_name"] else cfg["sender"]
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["sender"].rsplit("@", 1)[-1] or None)
    msg["Auto-Submitted"] = "auto-generated"   # keeps out-of-office replies away from the noreply box
    msg.set_content("This report requires an HTML-capable mail client. The Excel reports are attached.")
    msg.add_alternative(html, subtype="html")
    for data, filename in attachments:
        msg.add_attachment(data, maintype=XLSX_TYPE[0], subtype=XLSX_TYPE[1], filename=filename)
    everyone = list(to) + list(cc or [])
    waits = 0
    with _send_lock:
        while True:
            server = _connect(cfg)    # raises: nobody got it, the caller logs why
            try:
                refused = server.send_message(msg, to_addrs=everyone) or {}
                return {a: (f"Address rejected by the mail server: {refused[a]}"[:300] if a in refused else None)
                        for a in everyone}
            except Exception as exc:  # noqa: BLE001
                if _rate_limited(exc) and waits < RATE_RETRIES:
                    waits += 1
                else:
                    reason = _failure(exc, waits)
                    return {a: reason for a in everyone}
            finally:
                _close(server)
            sleep(RATE_WAIT_SEC)       # the limit is per minute: wait it out, then try again


def send_report(db, customer, groups, d_from, d_to, to, cc=(), kind=NIGHTLY, also=(), non_reporting=False):
    """Build the report for `groups` and mail it as one e-mail (To + CC). One report_log row, under
    kind (NIGHTLY, or "manual:..." for the Send button). Returns (ok, detail); ok when the mail server took
    it for at least the To line."""
    cc = [e for e in (cc or []) if e.lower() not in {t.lower() for t in to}]
    to = list(to)
    who = "To: " + ", ".join(to) + (" · CC: " + ", ".join(cc) if cc else "")
    if not to:
        return False, "No To address: set FFC_REPORT_TO in .env."
    rep = build_report(db, customer, groups, d_from, d_to, also=also, non_reporting=non_reporting)
    note = f"{rep['summary']['total_violations']} violations, {rep['summary']['total_vehicles']} vehicles"
    if rep["silent"]:
        note += f" · {rep['silent']['count']} not reporting"
    return _deliver(db, kind, d_from, d_to, to, cc, who, rep["subject"], rep["html"], rep["attachments"], note)


def _deliver(db, kind, d_from, d_to, to, cc, who, subject, html, attachments, note):
    """Send one built e-mail and write its report_log row. Returns (ok, detail)."""
    try:
        results = send_email(to, cc, subject, html, attachments)
    except Exception as exc:  # noqa: BLE001
        detail = f"Not sent: could not reach the mail server ({exc})"[:2000]
        dbm.log_report(db, kind, d_from, d_to, [who], "failed", detail)
        db.commit()
        return False, detail
    failed = {a: e for a, e in results.items() if e}
    delivered = [a for a in to if a not in failed]
    if not delivered:
        detail = next(iter(failed.values()))
        dbm.log_report(db, kind, d_from, d_to, [who], "failed", detail)
        db.commit()
        return False, detail
    if failed:
        note += " · not delivered to " + "; ".join(f"{a}: {e}" for a, e in failed.items())
    dbm.log_report(db, kind, d_from, d_to, [who], "sent", note)
    db.commit()
    return not failed, ("Sent: " if not failed else "Sent, with problems: ") + note


def log_label(kind):
    """How a report_log row's kind reads on the Users tab."""
    if kind == NIGHTLY:
        return "Nightly report"
    if kind in DAILY_GROUPS:
        return "Nightly · " + dbm.FLEET_GROUPS[kind]["label"]
    if kind == NON_REPORTING:
        return "Non-reporting vehicles"
    if kind in ("fortnight", "monthly"):
        return "Fortnightly report" if kind == "fortnight" else "Monthly and fortnightly report"
    if kind.startswith("manual:"):
        return "Sent by hand · " + " & ".join(dbm.FLEET_GROUPS.get(g, {"short": g})["short"] for g in kind[7:].split("+"))
    return dbm.FLEET_GROUPS[kind]["label"] if kind in dbm.FLEET_GROUPS else kind


# --------------------------------------------------------------------------- the nightly send
def _claim(db, key):
    """Take a lock row in the settings table so two processes (e.g. the dev reloader's parent and child) never mail
    the same report at the same time. Released as soon as the send is over; a claim older than
    RETRY_SEC (left by a crashed process) is stale and can be taken over."""
    now = time.time()
    cur = db.execute("INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE "
                     "SET value = excluded.value, updated_at = excluded.updated_at "
                     "WHERE CAST(settings.value AS DOUBLE PRECISION) < ?", (key, str(now), dbm.now_iso(), now - RETRY_SEC))
    db.commit()
    return cur.rowcount == 1


def _release(db, key):
    db.execute("UPDATE settings SET value = '0' WHERE key = ?", (key,))
    db.commit()


def _groups_sent(db, day):
    """The groups whose nightly report for `day` went out: in the one e-mail that carries both, or (2026-11-20 to
    12-30) in an e-mail of the group's own. Manual sends never count."""
    rows = {r["fleet_group"] for r in db.execute(
        "SELECT DISTINCT fleet_group FROM report_log WHERE date_from = ? AND date_to = ? AND status = 'sent'",
        (day, day)).fetchall()}
    return set(DAILY_GROUPS) if NIGHTLY in rows else {g for g in DAILY_GROUPS if g in rows}


def _sent_already(db, day):
    """Whether `day`'s nightly report went out, for both groups."""
    return _groups_sent(db, day) == set(DAILY_GROUPS)


def send_daily_if_due(db, customer, day):
    """Mail `day`'s report as one e-mail: Management, Staff / Pool and the non-reporting vehicles (when switched
    on), leaving out a group that went out already. Returns None when nothing was tried, else (ok, detail)."""
    if time.time() - _last_attempt.get(day, 0) < RETRY_SEC:
        return None
    _last_attempt[day] = time.time()
    problem = config_problem()
    if problem:
        return False, problem
    key = f"DAILY_REPORT_CLAIM_{NIGHTLY}_{day}"
    if not _claim(db, key):
        return True, "being sent by another process"
    try:
        done = _groups_sent(db, day)   # read after taking the lock, so a send that just finished is seen
        groups = [g for g in DAILY_GROUPS if g not in done]
        if not groups:
            return True, "already sent"
        ok, detail = send_report(db, customer, groups, day, day, report_to(), report_cc(),
                                 kind=NIGHTLY if not done else groups[0], non_reporting=scheduled_on(db))
    finally:
        _release(db, key)
    if _sent_already(db, day) and day > dbm.get_setting(db, SENT_KEY, ""):
        dbm.set_setting(db, SENT_KEY, day)
        db.commit()
    return ok, detail


def _due_days(db):
    """Days (oldest first) whose report should go out now: archived with the current calculation,
    not sent yet, within the last CATCHUP_DAYS, and not before the automatic send started (so a fresh
    install never mails old reports)."""
    from . import trakker_archive as ta   # imported here so this module loads without the archive's client

    yesterday = ta.today_pkt() - timedelta(days=1)
    start = dbm.get_setting(db, START_KEY, "")
    if not start:
        sent = dbm.get_setting(db, SENT_KEY, "")
        start = (date.fromisoformat(sent) + timedelta(days=1)).isoformat() if sent else yesterday.isoformat()
        start = min(start, yesterday.isoformat())
        dbm.set_setting(db, START_KEY, start)
        db.commit()
    days = []
    for back in range(CATCHUP_DAYS - 1, -1, -1):
        day = (yesterday - timedelta(days=back)).isoformat()
        if day < start:
            continue
        row = db.execute("SELECT status, detail FROM trakker_days WHERE day = ?", (day,)).fetchone()
        if row and row["status"] == "ok" and ta._current(row) and not _sent_already(db, day):
            days.append(day)
    return days


# --------------------------------------------------------------------------- the other scheduled mails
def periods_ending(day):
    """[(kind, first day, last day)] of the fortnight and the month whose last day is `day` (a date)."""
    last = calendar.monthrange(day.year, day.month)[1]
    out = []
    if day.day == 15:
        out.append(("fortnight", day.replace(day=1), day))
    if day.day == last:
        out += [("fortnight", day.replace(day=16), day), ("monthly", day.replace(day=1), day)]
    return [(k, a.isoformat(), b.isoformat()) for k, a, b in out]


def _recent(yesterday, days, start):
    """The last `days` days up to yesterday, oldest first, none before `start`."""
    return [d for d in (yesterday - timedelta(days=n) for n in range(days - 1, -1, -1)) if d.isoformat() >= start]


def _archived(db, d_from, d_to):
    """Whether every day of the range is stored with the current calculation."""
    from . import trakker_archive as ta
    rows = db.execute("SELECT status, detail FROM trakker_days WHERE day BETWEEN ? AND ?", (d_from, d_to)).fetchall()
    need = (date.fromisoformat(d_to) - date.fromisoformat(d_from)).days + 1
    return sum(1 for r in rows if r["status"] == "ok" and ta._current(r)) == need


def _log_count(db, kind, d_from, d_to, status, who=None):
    sql, params = "SELECT COUNT(*) FROM report_log WHERE fleet_group = ? AND date_from = ? AND date_to = ? AND status = ?", [kind, d_from, d_to, status]
    if who is not None:
        sql, params = sql + " AND recipients = ?", params + [who]
    if status == "failed":       # an outage says nothing about the address
        sql, params = sql + " AND detail NOT LIKE ?", params + ["Not sent:%"]
    return db.execute(sql, params).fetchone()[0]


def build_non_reporting(db, customer, day):
    """The list of vehicles out of contact for 24 hours at the end of `day`: a part of the nightly e-mail."""
    end = datetime.fromisoformat(day) + timedelta(days=1)
    rows = trakker_archive.deduce_status(dbm.vehicle_day_rows(db, day, day), day)
    silent = sorted((r for r in rows if r["reporting_status"] == dbm.NOT_REPORTING), key=lambda r: (r["last_reported"], r["reg_no"]))
    unknown = [r["reg_no"] for r in rows if r["reporting_status"] == dbm.STATUS_UNKNOWN]
    headers = ["Vehicle", "Employee", "Department", "Base location", "Last reported", "Days silent", "Last location"]
    mail, sheet = [], []
    for r in silent:
        seen = datetime.fromisoformat(r["last_reported"]) if r["last_reported"] else None
        days = (end - seen).days if seen else "Not Available"
        link = f"https://maps.google.com/maps?q={r['last_lat']},{r['last_lng']}" if r["last_lat"] and r["last_lng"] else None
        who = [r["reg_no"], r["employee_name"], r["department"], r["base_location"]]
        mail.append(who + [r["last_reported"][:16] or "Not Available", days, {"href": link, "text": "View Location"} if link else ""])
        sheet.append(who + [seen or "Not Available", days, (link, "View Location") if link else ""])
    n = len(silent)
    intro = (f"{n} of {len(rows)} vehicles were not reporting at the end of {_fmt(day)}: their trackers had been out of contact for 24 hours or more."
             if n else f"All vehicles with a known status were reporting at the end of {_fmt(day)}.")
    note = "Status not known (Trakker could not be reached): " + ", ".join(unknown) + "." if unknown else ""
    files = [(build_list_xlsx("Non-reporting", f"{customer} - Non-reporting vehicles", f"Report Date: {_fmt(day)}", headers, sheet,
                              (18, 32, 26, 24, 20, 13, 16)), f"FFC_Non_Reporting_Vehicles_{day}.xlsx")] if n else []
    return {"count": n, "intro": intro, "headers": headers, "table": mail, "note": note, "attachments": files}


def scheduled_on(db):
    return dbm.get_setting(db, SCHEDULED_KEY, "0") == "1"


def save_scheduled(db, on):
    """The Users tab's switch for the non-reporting list, fortnightly and monthly mails. They start with the
    day that is under way, so switching them on never mails the past."""
    if on and not scheduled_on(db):
        today = datetime.now(timezone(timedelta(hours=5))).date()
        dbm.set_setting(db, SCHEDULED_START_KEY, today.isoformat())
    dbm.set_setting(db, SCHEDULED_KEY, "1" if on else "0")
    db.commit()


def due_scheduled(db, yesterday):
    """[(kind, first day, last day)] of the fortnightly and monthly reports to send now: one e-mail for each day a
    period ends. The month's carries its last fortnight too, so that one is not due by itself."""
    if not scheduled_on(db):
        return []
    start = dbm.get_setting(db, SCHEDULED_START_KEY, "") or yesterday.isoformat()
    wanted = [periods_ending(d)[-1] for d in _recent(yesterday, PERIOD_CATCHUP_DAYS, start) if periods_ending(d)]
    return [w for w in wanted if not _log_count(db, *w, "sent") and _archived(db, w[1], w[2])]


def send_scheduled(db, customer, kind, d_from, d_to):
    """Send one of due_scheduled's mails. Returns None when it was tried less than RETRY_SEC ago."""
    attempt = (kind, d_from, d_to)
    if time.time() - _last_attempt.get(attempt, 0) < RETRY_SEC:
        return None
    _last_attempt[attempt] = time.time()
    problem = config_problem()
    if problem:
        return False, problem
    key = f"SCHEDULED_CLAIM_{kind}_{d_to}"
    if not _claim(db, key):
        return True, "being sent by another process"
    try:
        if _log_count(db, kind, d_from, d_to, "sent"):
            return True, "already sent"
        also = [(a, b) for k, a, b in periods_ending(date.fromisoformat(d_to)) if k != kind]
        return send_report(db, customer, DAILY_GROUPS, d_from, d_to, report_to(), report_cc(), kind=kind, also=also)
    finally:
        _release(db, key)


# --------------------------------------------------------------------------- vehicle users
# Each address in the vehicle master's e-mail column gets its own mails, about its own vehicles only. Both kinds
# are off until an admin switches them on (Users tab). For a trial, FFC_USER_MAIL_TEST_TO in .env
# sends everything to that address instead, marked with who it was meant for, and only for the first TEST_USERS people.
USER_MAIL_KEYS = {"reports": "USER_REPORTS_ENABLED", "alerts": "USER_ALERTS_ENABLED"}
TEST_TO_KEY = "USER_MAIL_TEST_TO"           # the test address the switches were last started under
REPORTS_START_KEY = "USER_REPORTS_START"    # first day the user reports are responsible for
ALERTS_SINCE_KEY = "USER_ALERTS_SINCE"      # nothing that happened before this moment is alerted
USER_PACE_SEC = 20       # between two users' reports: the mail server takes only a few messages a minute
USER_TRIES = 3           # an address the server keeps refusing is left alone after this many failures
TEST_USERS = 5
ADDRESS_RE = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")


def valid_addresses(raw):
    return [a for a in _addresses(str(raw or "")) if ADDRESS_RE.fullmatch(a)]


def bad_addresses(raw):
    return [a for a in _addresses(str(raw or "")) if not ADDRESS_RE.fullmatch(a)]


def user_mail_on(db, what):
    return dbm.get_setting(db, USER_MAIL_KEYS[what], "0") == "1"


def test_address():
    return os.environ.get("FFC_USER_MAIL_TEST_TO", "").strip()


def follow_test_address(db):
    """The jobs call this before mailing: a test address added to or taken out of .env starts what is on afresh,
    so going live never sends the users what built up during the trial."""
    if test_address() != dbm.get_setting(db, TEST_TO_KEY, ""):
        save_user_mail(db, user_mail_on(db, "reports"), user_mail_on(db, "alerts"))


def save_user_mail(db, reports, alerts):
    """The Users tab's switches. Switching something on, or going from test to live, starts it from now, so
    nothing old is mailed. In test, yesterday's report is sent at once, to have something to look at."""
    test_to = test_address()
    changed = test_to != dbm.get_setting(db, TEST_TO_KEY, "")
    now = datetime.now(timezone(timedelta(hours=5))).replace(tzinfo=None, microsecond=0)
    if reports and (changed or not user_mail_on(db, "reports")):
        dbm.set_setting(db, REPORTS_START_KEY, (now.date() - timedelta(days=1 if test_to else 0)).isoformat())
    if alerts and (changed or not user_mail_on(db, "alerts")):
        dbm.set_setting(db, ALERTS_SINCE_KEY, now.isoformat())
    dbm.set_setting(db, TEST_TO_KEY, test_to)
    dbm.set_setting(db, USER_MAIL_KEYS["reports"], "1" if reports else "0")
    dbm.set_setting(db, USER_MAIL_KEYS["alerts"], "1" if alerts else "0")
    for attempt in [a for a in _last_attempt if str(a[0]).startswith("user:")]:
        del _last_attempt[attempt]
    db.commit()


def user_target(addresses):
    """(To line, subject prefix, report_log recipients) for a user's mail, honouring the test address."""
    test_to = test_address()
    if test_to:
        return [test_to], f"[TEST for {', '.join(addresses)}] ", f"To: {test_to} (test, for {', '.join(addresses)})"
    return list(addresses), "", "To: " + ", ".join(addresses)


def user_vehicles(vehicles):
    """{address: [registrations]} from the active vehicles; an address on several vehicles gets one mail for all."""
    out = {}
    for v in vehicles:
        for address in valid_addresses(v.get("email")):
            out.setdefault(address.lower(), []).append(v["reg_no"])
    return out


def send_user_reports(db, customer, kind, d_from, d_to, sleep=time.sleep):
    """One period's report to every vehicle user who has not had it. Returns None when nothing was tried."""
    attempt = (kind, d_from, d_to)
    if time.time() - _last_attempt.get(attempt, 0) < RETRY_SEC:
        return None
    _last_attempt[attempt] = time.time()
    users = sorted(user_vehicles(dbm.list_vehicles(db)).items())
    if test_address():
        users = users[:TEST_USERS]
    sent, problems = 0, []
    for address, regs in users:
        if not user_mail_on(db, "reports"):      # switched off half way
            break
        to, prefix, who = user_target([address])
        if _log_count(db, kind, d_from, d_to, "sent", who) or _log_count(db, kind, d_from, d_to, "failed", who) >= USER_TRIES:
            continue
        key = f"USER_REPORT_CLAIM_{kind}"
        if not _claim(db, key):
            break                                # another process is on it
        try:
            if _log_count(db, kind, d_from, d_to, "sent", who):
                continue
            rep = build_report(db, customer, "all", d_from, d_to, regs=regs)
            ok, detail = _deliver(db, kind, d_from, d_to, to, [], who, prefix + rep["subject"], rep["html"], rep["attachments"],
                                  ", ".join(regs))
        finally:
            _release(db, key)
        if ok:
            sent += 1
        else:
            problems.append(f"{address}: {detail}")
            if detail.startswith("Not sent"):    # the server is unreachable: the rest would fail the same way
                break
        db.commit()
        sleep(USER_PACE_SEC)
    if not sent and not problems:
        return None
    return not problems, f"{sent} sent" + (", " + "; ".join(problems[:3]) if problems else "")


def due_user_reports(db, yesterday):
    if not user_mail_on(db, "reports") or config_problem(need_recipients=False):
        return []
    follow_test_address(db)
    start = dbm.get_setting(db, REPORTS_START_KEY, "") or yesterday.isoformat()
    due = [("user:daily", d.isoformat(), d.isoformat()) for d in _recent(yesterday, CATCHUP_DAYS, start)]
    for d in _recent(yesterday, PERIOD_CATCHUP_DAYS, start):
        due += [("user:monthly", a, b) for kind, a, b in periods_ending(d) if kind == "monthly"]
    return [w for w in due if _archived(db, w[1], w[2])]


def tick(app, db):
    """One worker pass: every due day's report, oldest first, then the other scheduled mails, then the users'."""
    from . import trakker_archive as ta

    _status["last_check"] = dbm.now_iso()
    for day in _due_days(db):
        result = send_daily_if_due(db, app.config.get("CUSTOMER_NAME", "FFC"), day)
        if result is None:
            continue
        ok, detail = result
        (app.logger.info if ok else app.logger.warning)("Daily report %s: %s", day, detail)
        _status["last_error"] = None if ok else f"{day}: {detail}"
    customer, yesterday = app.config.get("CUSTOMER_NAME", "FFC"), ta.today_pkt() - timedelta(days=1)
    for due, send in ((due_scheduled, send_scheduled), (due_user_reports, send_user_reports)):
        for kind, d_from, d_to in due(db, yesterday):
            result = send(db, customer, kind, d_from, d_to)
            if result is None:
                continue
            ok, detail = result
            (app.logger.info if ok else app.logger.warning)("%s report %s to %s: %s", kind, d_from, d_to, detail)
            _status["last_error"] = None if ok else f"{kind} {d_to}: {detail}"


def start_worker(app):
    """Start the one mail thread. Safe to call more than once in a process."""
    global _worker_started
    if _worker_started:
        return
    _worker_started = True
    _status["worker"] = True

    def run():
        while True:
            try:
                with app.app_context():
                    tick(app, dbm.get_db())
                    dbm.close_db()
            except Exception as exc:  # noqa: BLE001 - the thread must outlive any one bad pass
                _status["last_error"] = str(exc)[:300]
                app.logger.warning("Daily report worker: %s", exc)
            time.sleep(POLL_SEC)

    threading.Thread(target=run, name="daily-report-mail", daemon=True).start()


def status(db):
    """What the Admin page shows about the daily e-mail."""
    cfg = smtp_config()
    log = [dict(r) for r in db.execute("SELECT fleet_group, date_from, date_to, recipients, status, detail, sent_at "
                                       "FROM report_log WHERE fleet_group NOT LIKE 'user:%' ORDER BY id DESC LIMIT 12").fetchall()]
    for r in log:
        r["label"] = log_label(r["fleet_group"])
    verify = "off (SMTP_TLS_INSECURE)" if cfg["insecure"] else ("pinned certificate" if cfg["ca_file"] else "system CAs")
    user_log = [dict(r) for r in db.execute(
        "SELECT fleet_group, date_from, date_to, SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed, MAX(sent_at) AS at FROM report_log "
        "WHERE fleet_group LIKE 'user:%' GROUP BY 1, 2, 3 ORDER BY at DESC LIMIT 6").fetchall()]
    vehicles = dbm.list_vehicles(db)
    users = {"scheduled": scheduled_on(db), "reports": user_mail_on(db, "reports"), "alerts": user_mail_on(db, "alerts"), "log": user_log,
             "test_to": test_address(), "people": len(user_vehicles(vehicles)),
             "without": sum(1 for v in vehicles if not valid_addresses(v["email"])), "vehicles": len(vehicles),
             "last_alert": db.execute("SELECT MAX(sent_at) FROM alert_log").fetchone()[0]}
    return {"users": users, "problem": config_problem(cfg), "host": cfg["host"], "port": cfg["port"], "sender": cfg["sender"],
            "to": report_to(), "cc": report_cc(), "recipients": recipients(), "verify": verify,
            "last_day": dbm.get_setting(db, SENT_KEY, ""), "log": log,
            "worker": _status["worker"], "last_check": _status["last_check"], "last_error": _status["last_error"]}
