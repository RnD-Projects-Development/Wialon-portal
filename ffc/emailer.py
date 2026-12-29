"""Daily report e-mails: two a night, one per fleet group (Management, then Staff / Pool).

Everything comes from the portal's .env (re-read at every send, so a corrected password needs no restart; .env wins
over the process environment), nothing from the database:
    SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_EMAIL (sender address),
    SMTP_FROM_NAME, SMTP_USE_TLS (STARTTLS, default true), SMTP_SSL (implicit TLS, default false),
    SMTP_CA_FILE (the Exchange server's self-signed certificate), SMTP_TLS_INSECURE (skip cert check)
    FFC_REPORT_TO     - comma-separated: the report's To line
    FFC_REPORT_CC     - comma-separated: its CC line (optional)
    FFC_BASE_URL      - public URL of the dashboard, used for links in the mail

Each group's report is ONE e-mail: To + CC as above, that group's summary in the body and its Excel file
attached, so two messages a night. (Until 2026-11-16 every address got its own copy of each group's report,
eight messages a night, which ran into the Exchange server's per-minute sending limit; 2026-11-16 to
2026-11-19 both groups went out together as one e-mail.)

A worker thread of its own (start_worker) mails yesterday's report once the nightly Trakker archive has
stored that day, just after 00:00 PKT. It is separate from the archive thread so a slow or unreachable
mail server never holds the archive up. Each e-mail is one report_log row, under its group's name; a group
that failed is retried on its own, without re-sending the one that went out. A day that could not be sent
(mail server unreachable, PC off) is retried every RETRY_SEC and caught up later, as long as it is within
the last CATCHUP_DAYS. The dashboard's Send button logs as a manual send, which never counts as the
nightly one.
"""
import os
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from datetime import date, datetime, timedelta

from flask import render_template

from . import db as dbm
from .report import build_daily_report_xlsx

# the portal's .env, one folder up: the SMTP settings are shared with it
ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
DAILY_GROUPS = ("management", "staff")
NIGHTLY = "daily"                    # report_log.fleet_group of the combined nightly e-mail (2026-11-16 to 11-19);
                                     # nightly rows are now the group's name, manual ones "manual:<group>"
SENT_KEY = "DAILY_REPORT_SENT_FOR"   # settings row: last day whose daily e-mail went out
START_KEY = "DAILY_REPORT_START"     # settings row: first day the automatic send is responsible for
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


def _section(db, customer, group, d_from, d_to):
    """One fleet group's part of the e-mail, and its Excel attachment."""
    group = dbm.normalize_group(group)
    label = dbm.FLEET_GROUPS[group]["label"]
    rows = dbm.vehicle_day_rows(db, d_from, d_to, group=group)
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
    events = db.execute(
        """SELECT e.reg_no, e.event_time, e.raw_message, e.event_type, e.speed, e.latitude, e.longitude FROM events e
           LEFT JOIN vehicles v ON v.reg_no = e.reg_no
           WHERE e.event_date BETWEEN ? AND ? AND e.event_type != 'other' AND """ + clause
        + " ORDER BY e.reg_no, e.event_time", (d_from, d_to, *params)).fetchall()
    vehicles = [dict(v) for v in db.execute("SELECT * FROM vehicles ORDER BY id").fetchall()]
    xlsx = build_daily_report_xlsx(customer, d_from, d_to, rows, summary, [dict(e) for e in events],
                                   title_suffix=XLSX_SCOPE.get(group, label), vehicles=vehicles)
    slug = {"management": "Management", "staff": "Staff", "all": "All"}[group]
    fname = f"FFC_Fleet_Safety_{slug}_{d_from}" + (f"_to_{d_to}" if d_to != d_from else "") + ".xlsx"
    return {"group": group, "group_label": label, "summary": summary,
            "top": [r for r in rows if r["total_violations"] > 0][:10], "depts": depts,
            "xlsx": xlsx.getvalue(), "filename": fname}


def build_report(db, customer, groups, d_from, d_to):
    """Everything one e-mail needs: subject, html body, and one Excel attachment per group.
    groups: one group name, or several (the nightly e-mail: Management and Staff / Pool)."""
    groups = [groups] if isinstance(groups, str) else list(groups)
    sections = [_section(db, customer, g, d_from, d_to) for g in groups]
    unregistered = [r["reg_no"] for r in dbm.vehicle_day_rows(db, d_from, d_to, group="all") if r["unregistered"]]
    period = _fmt(d_from) if d_from == d_to else f"{_fmt(d_from)} to {_fmt(d_to)}"
    title = " & ".join(s["group_label"] for s in sections)
    html = render_template("email_report.html", customer=customer, sections=sections, title_label=title,
                           period=period, unregistered=unregistered, base_url=smtp_config()["base_url"],
                           d_from=d_from, d_to=d_to, event_labels=dbm.EVENT_LABELS)
    total = {"total_violations": sum(s["summary"]["total_violations"] for s in sections),
             "total_vehicles": sum(s["summary"]["total_vehicles"] for s in sections)}
    return {"subject": f"{customer} – Fleet Safety Report ({title}) – {period}", "html": html,
            "attachments": [(s["xlsx"], s["filename"]) for s in sections], "sections": sections,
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


def send_report(db, customer, groups, d_from, d_to, to, cc=(), kind=NIGHTLY):
    """Build the report for `groups` and mail it as one e-mail (To + CC). One report_log row, under
    kind (NIGHTLY, or "manual:..." for the Send button). Returns (ok, detail); ok when the mail server took
    it for at least the To line."""
    to, cc = list(to), [e for e in (cc or []) if e.lower() not in {t.lower() for t in to}]
    who = "To: " + ", ".join(to) + (" · CC: " + ", ".join(cc) if cc else "")
    if not to:
        return False, "No To address: set FFC_REPORT_TO in .env."
    rep = build_report(db, customer, groups, d_from, d_to)
    try:
        results = send_email(to, cc, rep["subject"], rep["html"], rep["attachments"])
    except Exception as exc:  # noqa: BLE001
        detail = f"Not sent: could not reach the mail server ({exc})"[:2000]
        dbm.log_report(db, kind, d_from, d_to, [who], "failed", detail)
        db.commit()
        return False, detail
    failed = {a: e for a, e in results.items() if e}
    delivered = [a for a in to if a not in failed]
    note = f"{rep['summary']['total_violations']} violations, {rep['summary']['total_vehicles']} vehicles"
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
        return "Nightly report (both groups)"
    if kind in DAILY_GROUPS:
        return "Nightly · " + dbm.FLEET_GROUPS[kind]["label"]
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
    """The groups whose nightly report for `day` went out: each group's own e-mail, or (2026-11-16 to 11-19)
    the one e-mail that carried both. Manual sends never count."""
    rows = {r["fleet_group"] for r in db.execute(
        "SELECT DISTINCT fleet_group FROM report_log WHERE date_from = ? AND date_to = ? AND status = 'sent'",
        (day, day)).fetchall()}
    return set(DAILY_GROUPS) if NIGHTLY in rows else {g for g in DAILY_GROUPS if g in rows}


def _sent_already(db, day):
    """Whether both of `day`'s nightly e-mails went out."""
    return _groups_sent(db, day) == set(DAILY_GROUPS)


def send_daily_if_due(db, customer, day):
    """Mail `day`'s two reports, Management then Staff / Pool, each its own e-mail, skipping one that went
    out already. Returns None when nothing was tried, else (ok, detail)."""
    if time.time() - _last_attempt.get(day, 0) < RETRY_SEC:
        return None
    _last_attempt[day] = time.time()
    problem = config_problem()
    if problem:
        return False, problem
    key = f"DAILY_REPORT_CLAIM_{NIGHTLY}_{day}"
    if not _claim(db, key):
        return True, "being sent by another process"
    results = []
    try:
        done = _groups_sent(db, day)   # read after taking the lock, so a send that just finished is seen
        for group in DAILY_GROUPS:
            if group in done:
                continue
            ok, detail = send_report(db, customer, group, day, day, report_to(), report_cc(), kind=group)
            results.append((ok, f"{dbm.FLEET_GROUPS[group]['short']}: {detail}"))
    finally:
        _release(db, key)
    if not results:
        return True, "already sent"
    if _sent_already(db, day) and day > dbm.get_setting(db, SENT_KEY, ""):
        dbm.set_setting(db, SENT_KEY, day)
        db.commit()
    return all(ok for ok, _ in results), " · ".join(d for _, d in results)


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


def tick(app, db):
    """One worker pass: send every due day's report, oldest first."""
    _status["last_check"] = dbm.now_iso()
    for day in _due_days(db):
        result = send_daily_if_due(db, app.config.get("CUSTOMER_NAME", "FFC"), day)
        if result is None:
            continue
        ok, detail = result
        (app.logger.info if ok else app.logger.warning)("Daily report %s: %s", day, detail)
        _status["last_error"] = None if ok else f"{day}: {detail}"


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
                                       "FROM report_log ORDER BY id DESC LIMIT 12").fetchall()]
    for r in log:
        r["label"] = log_label(r["fleet_group"])
    verify = "off (SMTP_TLS_INSECURE)" if cfg["insecure"] else ("pinned certificate" if cfg["ca_file"] else "system CAs")
    return {"problem": config_problem(cfg), "host": cfg["host"], "port": cfg["port"], "sender": cfg["sender"],
            "to": report_to(), "cc": report_cc(), "recipients": recipients(), "verify": verify,
            "last_day": dbm.get_setting(db, SENT_KEY, ""), "log": log,
            "worker": _status["worker"], "last_check": _status["last_check"], "last_error": _status["last_error"]}
