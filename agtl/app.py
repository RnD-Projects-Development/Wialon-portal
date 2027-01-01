"""
AGTL Tractor Telemetry Dashboard — Flask + SQLite
Run:  python app.py   ->  http://127.0.0.1:5000   (sign-in: the portal's)

Pages : Live Fleet (multi-tractor), Tractor Detail / Historical Analytics, Alert Log
APIs  : /api/live  /api/history  /api/alerts  /api/tractor/<id>  POST /api/ingest
Export: /export/live.(csv|xlsx)  /export/history.(csv|xlsx)  /export/alerts.(csv|xlsx)
"""
from __future__ import annotations

import csv
import hmac
import io
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, Response, g, jsonify, redirect, render_template, request, send_file,
                   url_for)

from . import config
from .alerts import evaluate, status_of, ALERT_META
from .simulator import Simulator
from . import exports
from . import signals
from . import auth as agtl_auth

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agtl")

app = Flask(__name__)
app.secret_key = config.SECRET_KEY

METRICS = ["rpm", "alt_hz", "temp_v", "temp_pos", "temp_zone", "fuel_v", "fuel_pct", "fuel_zone", "oil_di", "coolant_di", "battery", "ignition", "speed"]


# --------------------------------------------------------------------------- db
def connect():
    c = sqlite3.connect(config.DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db is not None:
        db.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS tractors (
    tractor_id TEXT PRIMARY KEY, model TEXT, site TEXT, operator TEXT,
    created_at TEXT DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tractor_id TEXT NOT NULL, ts TEXT NOT NULL,
    ignition INTEGER, alt_hz REAL, rpm REAL,
    temp_v REAL, temp_pos REAL, temp_zone TEXT,
    fuel_v REAL, fuel_pct REAL, fuel_zone TEXT,
    oil_di INTEGER, coolant_di INTEGER,
    battery REAL, speed REAL, lat REAL, lng REAL, odo REAL, hours REAL, temp_c REAL, fuel_l REAL);
CREATE INDEX IF NOT EXISTS ix_tel ON telemetry(tractor_id, ts);
CREATE INDEX IF NOT EXISTS ix_tel_ts ON telemetry(ts);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tractor_id TEXT NOT NULL, type TEXT NOT NULL,
    severity TEXT NOT NULL, message TEXT, value REAL, started_at TEXT NOT NULL, ended_at TEXT,
    acknowledged INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_alert ON alerts(tractor_id, started_at);
CREATE INDEX IF NOT EXISTS ix_alert_open ON alerts(ended_at);
"""


def init_db():
    c = connect()
    c.executescript(SCHEMA)
    have = {r[1] for r in c.execute("PRAGMA table_info(telemetry)")}
    for col in ("temp_c", "fuel_l"):          # calibrated Wialon values (°C, litres) on older databases
        if col not in have:
            c.execute(f"ALTER TABLE telemetry ADD COLUMN {col} REAL")
    have = {r[1] for r in c.execute("PRAGMA table_info(tractors)")}
    for col, typ in (("hour_meter", "REAL"), ("hour_meter_ts", "TEXT")):   # Wialon's own engine-hours counter
        if col not in have:
            c.execute(f"ALTER TABLE tractors ADD COLUMN {col} {typ}")
    # Demo fleet only in simulator mode; live (mounted) registers real units from the Wialon poller.
    if config.DATA_SOURCE == "mock":
        for tid, model, site, op in config.TRACTORS:
            c.execute("INSERT OR IGNORE INTO tractors(tractor_id, model, site, operator) VALUES (?,?,?,?)",
                      (tid, model, site, op))
    c.commit()
    c.close()


# --------------------------------------------------------------------------- ingest + alert engine
_open_alerts: dict[str, dict[str, int]] = {}   # tractor_id -> {alert_type: alert_row_id}
_pending_alerts: dict[str, dict[str, str]] = {}   # tractor_id -> {alert_type: ts first seen, not yet confirmed}
_lock = threading.Lock()


def _load_open_alerts(c):
    for r in c.execute("SELECT id, tractor_id, type FROM alerts WHERE ended_at IS NULL"):
        _open_alerts.setdefault(r["tractor_id"], {})[r["type"]] = r["id"]


_last: dict[str, dict] = {}   # tractor_id -> last reading (for hour-meter accumulation)


def _escalate(c, ts, alert_id, a, pending):
    """An open warning whose condition is now critical becomes a critical alert (same row, to be acknowledged again).
    It stays critical until it ends. Battery / temperature must hold critical for ALERT_CONFIRM_SEC, as when opening."""
    if a["severity"] != "critical":
        return
    row = c.execute("SELECT severity FROM alerts WHERE id=?", (alert_id,)).fetchone()
    if row is None or row["severity"] == "critical":
        return
    if a["type"] in config.ALERT_CONFIRM:
        first = pending.setdefault(a["type"] + ":critical", ts)
        if (datetime.fromisoformat(ts) - datetime.fromisoformat(first)).total_seconds() < config.ALERT_CONFIRM[a["type"]]:
            return
    c.execute("UPDATE alerts SET severity=?, message=?, value=?, acknowledged=0 WHERE id=?",
              (a["severity"], a["message"], a["value"], alert_id))


def ingest(c, r: dict, run_alerts: bool = True):
    """Insert one raw reading (derives zones / RPM / hour meter); open/close alerts on state change."""
    signals.derive(r)
    prev = _last.get(r["tractor_id"])
    if prev is None:   # seed from DB so the hour meter survives restarts
        row = c.execute("SELECT ts, ignition, alt_hz, hours FROM telemetry WHERE tractor_id=? ORDER BY ts DESC LIMIT 1", (r["tractor_id"],)).fetchone()
        prev = dict(row) if row else {}
    if r.get("hours") is None:
        h = prev.get("hours") or 0.0
        if prev.get("ts") and ((prev.get("alt_hz") or 0) > 0 or prev.get("ignition")):
            h += max(0.0, min(3600.0, (datetime.fromisoformat(r["ts"]) - datetime.fromisoformat(prev["ts"])).total_seconds()) / 3600)
        r["hours"] = round(h, 4)
    _last[r["tractor_id"]] = r
    c.execute("""INSERT INTO telemetry(tractor_id, ts, ignition, alt_hz, rpm, temp_v, temp_pos, temp_zone, fuel_v, fuel_pct, fuel_zone,
                                       oil_di, coolant_di, battery, speed, lat, lng, odo, hours, temp_c, fuel_l)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (r["tractor_id"], r["ts"], int(bool(r.get("ignition"))), r.get("alt_hz"), r.get("rpm"), r.get("temp_v"), r.get("temp_pos"),
               r.get("temp_zone"), r.get("fuel_v"), r.get("fuel_pct"), r.get("fuel_zone"), r.get("oil_di"), r.get("coolant_di"),
               r.get("battery"), r.get("speed"), r.get("lat"), r.get("lng"), r.get("odo"), r.get("hours"), r.get("temp_c"), r.get("fuel_l")))
    if not run_alerts:
        return
    active = {a["type"]: a for a in evaluate(r, config.THRESHOLDS)}
    with _lock:
        opened = _open_alerts.setdefault(r["tractor_id"], {})
        pending = _pending_alerts.setdefault(r["tractor_id"], {})
        for t, a in active.items():
            if t in opened:
                _escalate(c, r["ts"], opened[t], a, pending)
                continue
            started = r["ts"]
            if t in config.ALERT_CONFIRM:
                # must still hold for its confirm time after it was first seen: the voltage dip and the temperature
                # sender's jump while the engine cranks last only seconds and must not raise an alert
                first = pending.setdefault(t, r["ts"])
                if (datetime.fromisoformat(r["ts"]) - datetime.fromisoformat(first)).total_seconds() < config.ALERT_CONFIRM[t]:
                    continue
                started = pending.pop(t)
            cur = c.execute("INSERT INTO alerts(tractor_id, type, severity, message, value, started_at) VALUES (?,?,?,?,?,?)",
                            (r["tractor_id"], t, a["severity"], a["message"], a["value"], started))
            opened[t] = cur.lastrowid
        holding = set(active) | {t + ":critical" for t, a in active.items() if a["severity"] == "critical"}
        for t in list(pending):
            if t not in holding:
                pending.pop(t)       # cleared before it was confirmed: a passing blip, no alert
        for t in list(opened):
            if t not in active:
                c.execute("UPDATE alerts SET ended_at=? WHERE id=?", (r["ts"], opened.pop(t)))


def simulator_loop():
    c = connect()
    _load_open_alerts(c)
    sims = [Simulator(t[0], t[2], i) for i, t in enumerate(config.TRACTORS)]
    if c.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 0:
        log.info("Back-filling %d days of history for %d tractors…", config.SIM_HISTORY_DAYS, len(sims))
        step = 60
        t = datetime.utcnow() - timedelta(days=config.SIM_HISTORY_DAYS)
        now = datetime.utcnow()
        n = 0
        while t < now:
            ts = t.isoformat(timespec="seconds")
            for s in sims:
                r = s.step(step, t)
                if r is None:
                    continue
                r["ts"] = ts
                ingest(c, r, run_alerts=True)
            t += timedelta(seconds=step)
            n += 1
            if n % 720 == 0:
                c.commit()
        c.commit()
        log.info("Back-fill complete.")
    else:
        for s in sims:
            s.restore(c.execute("SELECT * FROM telemetry WHERE tractor_id=? ORDER BY ts DESC LIMIT 1", (s.tid,)).fetchone())
    tick = 0
    while True:
        ts = datetime.utcnow().isoformat(timespec="seconds")
        for s in sims:
            r = s.step(config.SIM_INTERVAL_SEC, datetime.utcnow())
            if r is None:
                continue
            r["ts"] = ts
            ingest(c, r)
        if tick % 500 == 0:
            cutoff = (datetime.utcnow() - timedelta(days=config.RETENTION_DAYS)).isoformat()
            c.execute("DELETE FROM telemetry WHERE ts < ?", (cutoff,))
        c.commit()
        tick += 1
        time.sleep(config.SIM_INTERVAL_SEC)


# --------------------------------------------------------------------------- auth (portal cookie)
def login_required(fn):
    """Gate every page / API on the portal's sign-in cookie, client "agtl" (see agtl/auth.py)."""
    @wraps(fn)
    def w(*a, **k):
        agtl_auth.load_current_user()
        if not getattr(g, "user", None):
            if request.path.startswith("/api/") or request.path.startswith("/export/"):
                return jsonify({"error": "unauthorized"}), 401
            if getattr(g, "account", None) is None:
                return redirect(agtl_auth.PORTAL_LOGIN)   # not signed in -> portal sign-in page
            return redirect(agtl_auth.PORTAL_HOME)        # another client's account -> its own portal
        return fn(*a, **k)
    return w


@app.context_processor
def inject():
    return {"brand": config.BRAND, "user": getattr(g, "user", None), "data_source": config.DATA_SOURCE,
            "thresholds": config.THRESHOLDS, "refresh_seconds": config.REFRESH_SECONDS,
            "offline_min": config.OFFLINE_AFTER_SEC // 60}


@app.route("/logout")
def logout():
    """Signing in is the portal's (/login); this just clears the portal cookie and returns there."""
    return agtl_auth.sign_out_response()


# --------------------------------------------------------------------------- pages
@app.route("/")
@login_required
def live():
    return render_template("live.html", page="live")


@app.route("/tractor/<tid>")
@login_required
def tractor_page(tid):
    t = get_db().execute("SELECT * FROM tractors WHERE tractor_id=?", (tid,)).fetchone()
    if not t:
        return redirect(url_for("live"))
    return render_template("history.html", page="history", tractor=dict(t))


@app.route("/history")
@login_required
def history_page():
    first = get_db().execute("SELECT * FROM tractors ORDER BY tractor_id LIMIT 1").fetchone()
    return render_template("history.html", page="history", tractor=dict(first) if first else None)


@app.route("/alerts")
@login_required
def alerts_page():
    return render_template("alerts.html", page="alerts")


# --------------------------------------------------------------------------- live data
def _latest_rows(db):
    rows = db.execute("""
        SELECT t.tractor_id, t.model, t.site, t.operator, t.hour_meter AS hm_counter, l.*
        FROM tractors t
        LEFT JOIN telemetry l ON l.id = (SELECT id FROM telemetry WHERE tractor_id=t.tractor_id ORDER BY ts DESC LIMIT 1)
        ORDER BY t.tractor_id""").fetchall()
    out = []
    now = datetime.utcnow()
    for r in rows:
        d = dict(r)
        hm = d.pop("hm_counter", None)
        if hm is not None:
            d["hours"] = round(hm, 2)   # Wialon's engine-hours counter: what Wialon itself shows
        if d.get("tractor_id") and d.get("fuel_pct") is None:
            # the fuel sender is unpowered with the engine off: show the last level it read (a parked tank holds it)
            f = db.execute("SELECT fuel_l, fuel_pct, fuel_zone, ts FROM telemetry WHERE tractor_id=? AND fuel_pct IS NOT NULL "
                           "ORDER BY ts DESC LIMIT 1", (d["tractor_id"],)).fetchone()
            if f:
                d.update(fuel_l=f["fuel_l"], fuel_pct=f["fuel_pct"], fuel_zone=f["fuel_zone"], fuel_ts=f["ts"])
        d["status"], d["alerts"], d["age_sec"] = status_of(d, config.THRESHOLDS, now, config.OFFLINE_AFTER_SEC, config.OFFLINE_PARKED_SEC)
        d["oil_lamp"], d["coolant_lamp"] = signals.lamp_state(d, "oil_di"), signals.lamp_state(d, "coolant_di")
        out.append(d)
    return out


def apply_filters(rows, args):
    site, model, status, q = args.get("site"), args.get("model"), args.get("status"), (args.get("q") or "").lower()
    out = []
    for r in rows:
        if site and r["site"] != site:
            continue
        if model and r["model"] != model:
            continue
        if status == "running" and not (r.get("ignition") and r["status"] != "offline"):
            continue
        if status == "stopped" and (r.get("ignition") or r["status"] == "offline"):
            continue
        if status == "alert" and r["status"] not in ("warning", "critical"):
            continue
        if status == "offline" and r["status"] != "offline":
            continue
        if q and q not in f"{r['tractor_id']} {r['model']} {r['site']} {r['operator']}".lower():
            continue
        out.append(r)
    return out


def _on_intervals(rows, t0, t1):
    """Engine-on stretches, clipped to [t0, t1]: (start, end, moving) for each pair of consecutive readings
    whose first reading has ignition on. Time-weighted, so it does not matter that the device reports every
    ~1 min while running but only every ~30 min while parked. A gap longer than ENGINE_GAP_MAX_SEC (lost
    signal) counts only up to that cap. rows: sorted by ts, each with ts, ignition and speed."""
    cap = timedelta(seconds=config.ENGINE_GAP_MAX_SEC)
    for a, b in zip(rows, rows[1:]):
        if not a["ignition"]:
            continue
        s, e = datetime.fromisoformat(a["ts"]), datetime.fromisoformat(b["ts"])
        e = min(e, s + cap)
        s, e = max(s, t0), min(e, t1)
        if e > s:
            yield s, e, (a["speed"] or 0) > 0.5


def _split_by_day(s, e):
    """(day 'YYYY-MM-DD', seconds) pieces of one interval, cut at UTC midnight."""
    while s < e:
        nxt = min(e, (s + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))
        yield s.date().isoformat(), (nxt - s).total_seconds()
        s = nxt


def _readings_for_hours(db, tid, from_, to_):
    """Readings in the window plus the last one before it (a run that started earlier counts from from_)."""
    rows = db.execute("SELECT ts, ignition, speed FROM telemetry WHERE tractor_id=? AND ts < ? ORDER BY ts DESC LIMIT 1",
                      (tid, from_)).fetchall()
    rows += db.execute("SELECT ts, ignition, speed FROM telemetry WHERE tractor_id=? AND ts BETWEEN ? AND ? ORDER BY ts",
                       (tid, from_, to_)).fetchall()
    return rows


def compute_live(args):
    db = get_db()
    all_rows = _latest_rows(db)
    rows = apply_filters(all_rows, args)
    running = [r for r in rows if r.get("ignition") and r["status"] != "offline"]
    now = datetime.utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()

    # engine hours today: actual ignition-on time since UTC midnight (time-weighted, see _on_intervals)
    t_day = datetime.fromisoformat(day_start)
    hours_today = {}
    for r in rows:
        on = _on_intervals(_readings_for_hours(db, r["tractor_id"], day_start, now.isoformat(timespec="seconds")), t_day, now)
        hours_today[r["tractor_id"]] = round(sum((e - s).total_seconds() for s, e, _ in on) / 3600, 1)
        r["engine_hours_today"] = hours_today[r["tractor_id"]]

    ids = [r["tractor_id"] for r in rows]
    open_alerts = db.execute("SELECT * FROM alerts WHERE ended_at IS NULL ORDER BY started_at DESC").fetchall()
    open_alerts = [dict(a) for a in open_alerts if a["tractor_id"] in ids]
    recent = db.execute("SELECT * FROM alerts ORDER BY started_at DESC LIMIT 200").fetchall()
    recent = [dict(a) for a in recent if a["tractor_id"] in ids][:40]
    today_list = [a for a in db.execute("SELECT tractor_id, type, severity FROM alerts WHERE started_at >= ? AND type <> 'offline'",
                                        (day_start,)).fetchall() if a["tractor_id"] in ids]
    alerts_today = {}   # per type and severity, for the tractors in view
    for a in today_list:
        alerts_today[a["type"], a["severity"]] = alerts_today.get((a["type"], a["severity"]), 0) + 1

    def avg(key, src):
        v = [x[key] for x in src if x.get(key) is not None]
        return round(sum(v) / len(v), 1) if v else 0

    rpm_bands = [0, 0, 0, 0, 0]   # <1000, 1000-1500, 1500-2000, 2000-2500, >2500
    for r in running:
        v = r.get("rpm") or 0
        rpm_bands[0 if v < 1000 else 1 if v < 1500 else 2 if v < 2000 else 3 if v < 2500 else 4] += 1

    summary = {
        "total": len(rows),
        "running": len(running),
        "stopped": sum(1 for r in rows if not r.get("ignition") and r["status"] != "offline"),
        "offline": sum(1 for r in rows if r["status"] == "offline"),
        "healthy": sum(1 for r in rows if r["status"] == "ok"),
        "warning": sum(1 for r in rows if r["status"] == "warning"),
        "critical": sum(1 for r in rows if r["status"] == "critical"),
        "health_pct": round(100 * sum(1 for r in rows if r["status"] == "ok") / len(rows), 1) if rows else 0,
        "open_alerts": len(open_alerts),
        "avg_rpm": avg("rpm", running),
        "avg_hz": avg("alt_hz", running),
        "avg_fuel_pct": round(100 * avg("fuel_pct", rows)) if rows else 0,
        "avg_batt": avg("battery", rows),
        "avg_speed": avg("speed", [r for r in running if (r.get("speed") or 0) > 0.5]),
        "max_speed": max([r.get("speed") or 0 for r in rows], default=0),
        "moving": sum(1 for r in running if (r.get("speed") or 0) > 0.5),
        "idle": sum(1 for r in running if (r.get("speed") or 0) <= 0.5),
        "temp_red": sum(1 for r in running if (r.get("temp_pos") or 0) >= config.THRESHOLDS["temp"]["red_pos"]),
        "temp_warn": sum(1 for r in running if config.THRESHOLDS["temp"]["warn_pos"] <= (r.get("temp_pos") or 0) < config.THRESHOLDS["temp"]["red_pos"]),
        "temp_zones": {z: sum(1 for r in running if r.get("temp_zone") == z) for z in ("white", "green", "red")},
        "oil_red": sum(1 for r in running if r["oil_lamp"] == "red"),
        "coolant_red": sum(1 for r in running if r["coolant_lamp"] == "red"),
        "fuel_reserve": sum(1 for r in rows if r["status"] != "offline" and r.get("fuel_pct") is not None and r["fuel_pct"] < config.THRESHOLDS["fuel"]["reserve"]),
        "low_batt": sum(1 for r in rows if any(a["type"] == "battery" for a in r["alerts"])),
        "overspeed": sum(1 for r in rows if any(a["type"] == "speed" for a in r["alerts"])),
        "high_rpm": sum(1 for r in rows if any(a["type"] == "rpm" for a in r["alerts"])),
        "engine_hours_today": round(sum(hours_today.get(i, 0) for i in ids), 1),
        "hour_meter_total": round(sum((r.get("hours") or 0) for r in rows), 1),
        "rpm_bands": rpm_bands,
        "fuel_bands": [sum(1 for r in rows if r["status"] != "offline" and r.get("fuel_pct") is not None and lo <= r["fuel_pct"] * 100 < hi) for lo, hi in ((0, 10), (10, 34), (34, 50), (50, 75), (75, 101))],
        "alerts_today": [{"type": t, "severity": sev, "n": n} for (t, sev), n in alerts_today.items()],
        # alerts raised today (open or already ended) for the tractors in view: most last only a minute or two,
        # so "Active Alerts" alone is usually 0
        "alerts_today_n": len(today_list),
        "alerts_today_crit": sum(1 for a in today_list if a["severity"] == "critical"),
        "overspeed_today": sum(1 for a in today_list if a["type"] == "speed"),
        "battery_today": sum(1 for a in today_list if a["type"] == "battery"),
        "sites": len({r["site"] for r in rows}),
    }
    options = {"site": sorted({r["site"] for r in all_rows if r["site"]}),
               "model": sorted({r["model"] for r in all_rows if r["model"]})}
    return {"generated": now.isoformat(timespec="seconds"), "summary": summary, "tractors": rows,
            "open_alerts": open_alerts, "recent_alerts": recent, "options": options,
            "thresholds": config.THRESHOLDS, "alert_meta": ALERT_META, "offline_after": config.OFFLINE_AFTER_SEC}


@app.route("/api/live")
@login_required
def api_live():
    return jsonify(compute_live(request.args))


# --------------------------------------------------------------------------- history data
class BadRequest(Exception):
    pass


@app.errorhandler(BadRequest)
def _bad_request(e):
    return jsonify({"error": str(e)}), 400


def _iso(v, name):
    try:
        return datetime.fromisoformat(v.replace("Z", "")).replace(tzinfo=None).isoformat(timespec="seconds")
    except Exception:
        raise BadRequest(f"invalid {name} datetime: {v!r} (use ISO-8601, e.g. 2026-12-08T09:00:00)")


def _range(args):
    to_ = _iso(args["to"], "to") if args.get("to") else datetime.utcnow().isoformat(timespec="seconds")
    if args.get("from"):
        from_ = _iso(args["from"], "from")
    else:
        try:
            hours = float(args.get("hours", 24))
        except ValueError:
            raise BadRequest("hours must be a number")
        hours = max(0.1, min(hours, 24 * 365))
        from_ = (datetime.fromisoformat(to_) - timedelta(hours=hours)).isoformat(timespec="seconds")
    if from_ > to_:
        from_, to_ = to_, from_
    return from_, to_


def _epoch(ts):
    return (datetime.fromisoformat(ts) - datetime(1970, 1, 1)).total_seconds()


def _lamp_red(db, tid, from_, to_):
    """Times at which the oil / coolant warning was really on, and how many. Same rules as the alerts: see
    signals.lamp_state; an oil reading counts only when it holds OIL_CONFIRM_SEC (not the first second of a start)."""
    rows = [dict(r) for r in db.execute("""SELECT ts, ignition, rpm, battery, oil_di, coolant_di FROM telemetry
                                           WHERE tractor_id=? AND ts BETWEEN ? AND ? ORDER BY ts""", (tid, from_, to_))]
    out = {}
    for key, name, hold in (("oil_di", "oil_red", config.OIL_CONFIRM_SEC), ("coolant_di", "coolant_red", 0)):
        times, run = [], []
        for r in rows + [{}]:
            if r and signals.lamp_state(r, key) == "red":
                run.append(r["ts"])
                continue
            if run and _epoch(run[-1]) - _epoch(run[0]) >= hold:
                times += run
            run = []
        out[name] = times
    return out, {k: len(v) for k, v in out.items()}


def compute_history(tid, args):
    db = get_db()
    from_, to_ = _range(args)
    span = max(1, (datetime.fromisoformat(to_) - datetime.fromisoformat(from_)).total_seconds())
    raw_rows = args.get("bucket") == "raw"      # every stored reading, whatever the period
    bucket = 0 if raw_rows else int(args.get("bucket") or 0)
    if not bucket and not raw_rows:
        bucket = 0 if span <= 6 * 3600 else 120 if span <= 24 * 3600 else 600 if span <= 3 * 86400 else 1800
    if bucket:
        rows = db.execute(f"""
            SELECT MIN(ts) ts, MAX(ignition) ignition, AVG(alt_hz) alt_hz, AVG(rpm) rpm, MAX(rpm) rpm_max,
                   AVG(temp_v) temp_v, AVG(temp_pos) temp_pos, MAX(temp_pos) temp_pos_max,
                   AVG(fuel_v) fuel_v, AVG(fuel_pct) fuel_pct, AVG(temp_c) temp_c, MAX(temp_c) temp_c_max, AVG(fuel_l) fuel_l,
                   MIN(oil_di) oil_di, MIN(coolant_di) coolant_di,
                   AVG(battery) battery, MIN(battery) battery_min, AVG(speed) speed, MAX(speed) speed_max,
                   AVG(lat) lat, AVG(lng) lng, MAX(hours) hours
            FROM telemetry WHERE tractor_id=? AND ts BETWEEN ? AND ?
            GROUP BY CAST(strftime('%s', ts) / {bucket} AS INTEGER) ORDER BY ts""", (tid, from_, to_)).fetchall()
    else:
        rows = db.execute("""SELECT ts, ignition, alt_hz, rpm, temp_v, temp_pos, temp_zone, fuel_v, fuel_pct, fuel_zone, oil_di, coolant_di,
                                    battery, speed, lat, lng, hours, temp_c, fuel_l
                             FROM telemetry WHERE tractor_id=? AND ts BETWEEN ? AND ? ORDER BY ts""", (tid, from_, to_)).fetchall()
    data = [dict(r) for r in rows]
    red_ts, red_n = _lamp_red(db, tid, from_, to_)
    for k, times in red_ts.items():
        marks = {int(_epoch(t) // bucket) for t in times} if bucket else set(times)
        for d in data:
            d[k] = (int(_epoch(d["ts"]) // bucket) if bucket else d["ts"]) in marks
    for d in data:
        for k in ("rpm", "alt_hz", "temp_v", "temp_pos", "temp_pos_max", "fuel_v", "fuel_pct", "battery", "speed", "temp_c", "temp_c_max", "fuel_l"):
            if d.get(k) is not None:
                d[k] = round(d[k], 3 if k in ("temp_pos", "temp_pos_max", "fuel_pct") else 2)

    s = dict(db.execute("""
        SELECT COUNT(*) n, SUM(ignition) on_n,
               AVG(CASE WHEN ignition=1 THEN rpm END) avg_rpm, MAX(rpm) max_rpm,
               AVG(CASE WHEN ignition=1 THEN temp_pos END) avg_temp_pos, MAX(CASE WHEN ignition=1 THEN temp_pos END) max_temp_pos,
               SUM(CASE WHEN ignition=1 AND temp_pos>=0.8 THEN 1 ELSE 0 END) red_n,
               COUNT(oil_di) oil_n, COUNT(coolant_di) coolant_n,
               MIN(fuel_pct) min_fuel, AVG(fuel_pct) avg_fuel,
               MIN(battery) min_batt, AVG(battery) avg_batt,
               MAX(speed) max_speed, AVG(CASE WHEN ignition=1 AND speed>0.5 THEN speed END) avg_speed,
               SUM(CASE WHEN ignition=1 AND speed<=0.5 THEN 1 ELSE 0 END) idle_n,
               MIN(odo) odo0, MAX(odo) odo1, MIN(hours) h0, MAX(hours) h1
        FROM telemetry WHERE tractor_id=? AND ts BETWEEN ? AND ?""", (tid, from_, to_)).fetchone())
    s["oil_red_n"], s["coolant_red_n"] = red_n["oil_red"], red_n["coolant_red"]
    # engine / idle hours: actual ignition-on time in the window (time-weighted), also split per UTC day
    t_from, t_to = datetime.fromisoformat(from_), datetime.fromisoformat(to_)
    on_sec = idle_sec = 0.0
    day_on = {}
    for a, b, moving in _on_intervals(_readings_for_hours(db, tid, from_, to_), t_from, t_to):
        sec = (b - a).total_seconds()
        on_sec += sec
        idle_sec += 0 if moving else sec
        for day, part in _split_by_day(a, b):
            day_on[day] = day_on.get(day, 0) + part
    s["engine_hours"] = round(on_sec / 3600, 2)
    s["idle_hours"] = round(idle_sec / 3600, 2)
    s["idle_pct"] = round(100 * s["idle_hours"] / s["engine_hours"], 1) if s["engine_hours"] else 0
    s["distance_km"] = round((s["odo1"] or 0) - (s["odo0"] or 0), 1)
    s["utilisation_pct"] = round(100 * s["engine_hours"] / (span / 3600), 1) if span else 0
    s["hour_meter"] = round(s["h1"] or 0, 1)
    s["hour_meter_delta"] = round((s["h1"] or 0) - (s["h0"] or 0), 2)
    s["red_pct"] = round(100 * (s["red_n"] or 0) / (s["on_n"] or 1), 1)
    s["fuel_used_pct"] = None
    for k in ("avg_rpm", "max_rpm", "avg_batt", "min_batt", "avg_speed", "max_speed"):
        if s.get(k) is not None:
            s[k] = round(s[k], 1)
    for k in ("avg_temp_pos", "max_temp_pos", "min_fuel", "avg_fuel"):
        if s.get(k) is not None:
            s[k] = round(s[k], 3)

    # engine sessions from raw ignition transitions
    raw = db.execute("""SELECT ts, ignition, rpm, temp_pos, speed, odo, fuel_pct FROM telemetry
                        WHERE tractor_id=? AND ts BETWEEN ? AND ? ORDER BY ts""", (tid, from_, to_)).fetchall()
    sessions, cur = [], None
    for r in raw:
        if r["ignition"] and cur is None:
            cur = {"start": r["ts"], "rpm": [], "temp": [], "spd": [], "odo0": r["odo"], "fuel0": r["fuel_pct"]}
        if cur is not None:
            if r["ignition"]:
                cur["rpm"].append(r["rpm"] or 0); cur["temp"].append(r["temp_pos"] or 0); cur["spd"].append(r["speed"] or 0)
                cur["last"] = r["ts"]; cur["odo1"] = r["odo"]; cur["fuel1"] = r["fuel_pct"]
            else:
                sessions.append(_close_session(cur, r["ts"])); cur = None
    if cur is not None:
        sessions.append(_close_session(cur, cur.get("last", cur["start"]), open_=True))
    sessions.reverse()

    # daily utilisation (engine hours & alerts per day)
    daily = db.execute("""SELECT substr(ts,1,10) day, COUNT(*) n, SUM(ignition) on_n, MIN(ts) t0, MAX(ts) t1,
                                 MAX(CASE WHEN ignition=1 THEN temp_pos END) max_temp, MAX(speed) max_speed, MAX(hours)-MIN(hours) hm
                          FROM telemetry WHERE tractor_id=? AND ts BETWEEN ? AND ? GROUP BY day ORDER BY day""",
                       (tid, from_, to_)).fetchall()
    daily_out = []
    for d in daily:
        daily_out.append({"day": d["day"], "engine_hours": round(day_on.get(d["day"], 0) / 3600, 2),
                          "max_temp_pos": d["max_temp"], "max_speed": d["max_speed"], "hour_meter": round(d["hm"] or 0, 2)})
    alerts = [dict(a) for a in db.execute("""SELECT * FROM alerts WHERE tractor_id=? AND started_at BETWEEN ? AND ?
                                              ORDER BY started_at DESC""", (tid, from_, to_)).fetchall()]
    for a in alerts:
        a["duration_min"] = _dur_min(a["started_at"], a["ended_at"])
    by_type = {}
    for a in alerts:
        by_type[a["type"]] = by_type.get(a["type"], 0) + 1
    trow = db.execute("SELECT * FROM tractors WHERE tractor_id=?", (tid,)).fetchone()
    tractor = dict(trow) if trow else {"tractor_id": tid, "model": None, "site": None, "operator": None, "unknown": True}
    return {"tractor": tractor, "from": from_, "to": to_, "bucket": bucket, "stats": s, "data": data,
            "sessions": sessions[:100], "daily": daily_out, "alerts": alerts, "alerts_by_type": by_type,
            "thresholds": config.THRESHOLDS, "alert_meta": ALERT_META}


def _close_session(c, end, open_=False):
    dur = (datetime.fromisoformat(end) - datetime.fromisoformat(c["start"])).total_seconds() / 60
    return {"start": c["start"], "end": None if open_ else end, "duration_min": round(dur, 1),
            "avg_rpm": round(sum(c["rpm"]) / len(c["rpm"])) if c["rpm"] else 0,
            "max_temp_pos": round(max(c["temp"]), 2) if c["temp"] else 0,
            "fuel_used_pct": round(100 * max(0, (c.get("fuel0") or 0) - (c.get("fuel1") or 0)), 1),
            "max_speed": round(max(c["spd"]), 1) if c["spd"] else 0,
            "idle_pct": round(100 * sum(1 for v in c["spd"] if v <= 0.5) / len(c["spd"])) if c["spd"] else 0,
            "distance_km": round((c.get("odo1") or 0) - (c.get("odo0") or 0), 1)}


def _dur_min(a, b):
    if not b:
        return None
    return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60, 1)


def _require_tractor():
    tid = request.args.get("tractor_id")
    if not tid:
        raise BadRequest("tractor_id required")
    if not get_db().execute("SELECT 1 FROM tractors WHERE tractor_id=?", (tid,)).fetchone():
        raise BadRequest(f"unknown tractor_id {tid!r}")
    return tid


@app.route("/api/history")
@login_required
def api_history():
    return jsonify(compute_history(_require_tractor(), request.args))


@app.route("/api/tractors")
@login_required
def api_tractors():
    return jsonify([dict(r) for r in get_db().execute("SELECT * FROM tractors ORDER BY tractor_id")])


# --------------------------------------------------------------------------- alerts
def compute_alerts(args):
    db = get_db()
    from_, to_ = _range(args)
    q, params = "SELECT a.*, t.model, t.site, t.operator FROM alerts a JOIN tractors t USING(tractor_id) WHERE started_at BETWEEN ? AND ?", [from_, to_]
    if args.get("tractor_id"):
        q += " AND a.tractor_id=?"; params.append(args["tractor_id"])
    if args.get("type"):
        q += " AND a.type=?"; params.append(args["type"])
    if args.get("severity"):
        q += " AND a.severity=?"; params.append(args["severity"])
    if args.get("open") == "1":
        q += " AND a.ended_at IS NULL"
    rows = [dict(r) for r in db.execute(q + " ORDER BY started_at DESC LIMIT 2000", params)]
    for a in rows:
        a["duration_min"] = _dur_min(a["started_at"], a["ended_at"])
    by_type, by_tractor, by_day = {}, {}, {}
    for a in rows:
        by_type[a["type"]] = by_type.get(a["type"], 0) + 1
        by_tractor[a["tractor_id"]] = by_tractor.get(a["tractor_id"], 0) + 1
        by_day[a["started_at"][:10]] = by_day.get(a["started_at"][:10], 0) + 1
    top = sorted(by_tractor.items(), key=lambda x: -x[1])[:10]
    return {"from": from_, "to": to_, "alerts": rows, "total": len(rows),
            "open": sum(1 for a in rows if not a["ended_at"]),
            "critical": sum(1 for a in rows if a["severity"] == "critical"),
            "warning": sum(1 for a in rows if a["severity"] == "warning"),
            "by_type": by_type, "by_day": dict(sorted(by_day.items())), "top_tractors": top,
            "alert_meta": ALERT_META}


@app.route("/api/alerts")
@login_required
def api_alerts():
    return jsonify(compute_alerts(request.args))


@app.route("/api/alerts/<int:aid>/ack", methods=["POST"])
@login_required
def api_ack(aid):
    db = get_db()
    db.execute("UPDATE alerts SET acknowledged=1 WHERE id=?", (aid,))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- device ingest
@app.route("/api/ingest", methods=["POST"])
def api_ingest():
    """Gateway / tracker push. JSON object or list. Header X-API-Key must equal INGEST_API_KEY; without a configured key every push is refused.
    Raw signals: ignition (0/1), alt_hz, temp_v, fuel_v, oil_di (0/1 or volts), coolant_di (0/1 or volts), battery, speed, lat, lng, odo.
    rpm / hours are derived if absent."""
    if not config.INGEST_API_KEY or not hmac.compare_digest(request.headers.get("X-API-Key", "").encode(), config.INGEST_API_KEY.encode()):
        return jsonify({"error": "bad api key"}), 403
    payload = request.get_json(force=True, silent=True)
    if payload is None:
        return jsonify({"error": "invalid JSON"}), 400
    items = payload if isinstance(payload, list) else [payload]
    db = get_db()
    if not _open_alerts:
        _load_open_alerts(db)
    n = 0
    for r in items:
        if not r.get("tractor_id"):
            continue
        r.setdefault("ts", datetime.utcnow().isoformat(timespec="seconds"))
        db.execute("INSERT OR IGNORE INTO tractors(tractor_id, model, site, operator) VALUES (?,?,?,?)",
                   (r["tractor_id"], r.get("model"), r.get("site"), r.get("operator")))
        ingest(db, r)
        n += 1
    db.commit()
    return jsonify({"inserted": n})


# --------------------------------------------------------------------------- exports
def _stamp():
    return datetime.now().strftime("%Y%m%d_%H%M")


def _csv(rows, headers, keys, name):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:
        w.writerow([r.get(k, "") for k in keys])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}_{_stamp()}.csv"})


LIVE_COLS = [("tractor_id", "Tractor ID"), ("model", "Model"), ("site", "Site"), ("operator", "Operator"), ("status", "Status"),
             ("ignition", "Ignition"), ("alt_hz", "Alternator Hz"), ("rpm", "RPM"), ("temp_c", "Temp °C"), ("temp_v", "Temp gauge V"), ("temp_zone", "Temp zone"),
             ("fuel_l", "Fuel L"), ("fuel_v", "Fuel gauge V"), ("fuel_pct", "Fuel %"), ("oil_di", "Oil pressure DI"), ("coolant_di", "Coolant level DI"),
             ("battery", "Battery V"), ("speed", "Speed km/h"), ("hours", "Hour meter"), ("engine_hours_today", "Engine hrs today"),
             ("lat", "Lat"), ("lng", "Lng"), ("ts", "Last update (UTC)")]
HIST_COLS = [("ts", "Time (UTC)"), ("ignition", "Ignition"), ("alt_hz", "Alternator Hz"), ("rpm", "RPM"), ("temp_c", "Temp °C"), ("temp_v", "Temp gauge V"),
             ("temp_pos", "Temp needle (0-1)"), ("fuel_l", "Fuel L"), ("fuel_v", "Fuel gauge V"), ("fuel_pct", "Fuel (0-1)"), ("oil_di", "Oil DI"),
             ("coolant_di", "Coolant DI"), ("battery", "Battery V"), ("speed", "Speed km/h"), ("hours", "Hour meter"), ("lat", "Lat"), ("lng", "Lng")]
ALERT_COLS = [("started_at", "Started (UTC)"), ("ended_at", "Ended (UTC)"), ("duration_min", "Duration min"), ("tractor_id", "Tractor"),
              ("site", "Site"), ("type", "Type"), ("severity", "Severity"), ("message", "Message"), ("value", "Value")]


@app.route("/export/live.csv")
@login_required
def export_live_csv():
    d = compute_live(request.args)
    for r in d["tractors"]:
        r["alerts"] = "; ".join(a["message"] for a in r["alerts"])
        r["fuel_pct"] = None if r.get("fuel_pct") is None else round(100 * r["fuel_pct"])
    return _csv(d["tractors"], [h for _, h in LIVE_COLS], [k for k, _ in LIVE_COLS], "AGTL_Live_Fleet")


@app.route("/export/live.xlsx")
@login_required
def export_live_xlsx():
    d = compute_live(request.args)
    return send_file(exports.live_workbook(d, LIVE_COLS), as_attachment=True,
                     download_name=f"AGTL_Live_Fleet_{_stamp()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/export/history.csv")
@login_required
def export_history_csv():
    d = compute_history(_require_tractor(), dict(request.args, bucket="raw"))
    return _csv(d["data"], [h for _, h in HIST_COLS], [k for k, _ in HIST_COLS], f"AGTL_{d['tractor']['tractor_id']}_History")


@app.route("/export/history.xlsx")
@login_required
def export_history_xlsx():
    d = compute_history(_require_tractor(), request.args)
    return send_file(exports.history_workbook(d, HIST_COLS), as_attachment=True,
                     download_name=f"AGTL_{d['tractor']['tractor_id']}_History_{_stamp()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/export/alerts.csv")
@login_required
def export_alerts_csv():
    d = compute_alerts(request.args)
    return _csv(d["alerts"], [h for _, h in ALERT_COLS], [k for k, _ in ALERT_COLS], "AGTL_Alert_Log")


@app.route("/export/alerts.xlsx")
@login_required
def export_alerts_xlsx():
    d = compute_alerts(request.args)
    return send_file(exports.alerts_workbook(d, ALERT_COLS), as_attachment=True,
                     download_name=f"AGTL_Alert_Log_{_stamp()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# --------------------------------------------------------------------------- mounting (see agtl/__init__.py)
URL_PREFIX = "/agtl"   # where the portal mounts this app (portal app.py, DispatcherMiddleware)


def start_background_jobs(app_):
    """Start the Wialon archive job. The portal calls this once, only in the process that serves pages."""
    from . import wialon_archive
    wialon_archive.start(app_)


def create_app(start_jobs=True):
    """Prepare the AGTL app for mounting: create the SQLite schema and (optionally) start the archive.
    The portal passes start_jobs=False at build and calls start_background_jobs itself, so the archive
    runs only in the serving process (see portal app.py)."""
    config.DATA_SOURCE = "archive"   # mounted in the portal: no simulator; archived from Wialon history
    init_db()
    if start_jobs:
        start_background_jobs(app)
    return app
