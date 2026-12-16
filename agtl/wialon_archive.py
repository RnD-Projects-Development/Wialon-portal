"""Live + archived AGTL telemetry from the tpl_AGTL Wialon account.

One background thread keeps the Live Fleet page current AND builds the historical archive:

  - On start it back-fills AGTL_BACKFILL_DAYS (default 7) of each unit's message history.
  - Then every AGTL_REFRESH_SECONDS (default 60) it pulls only the messages newer than the last stored
    one, so the Live Fleet view updates within about a minute while every reading is also kept for the
    Historical Analytics page. No overlap, no duplicate inserts.

The Wialon session is opened once and reused across refreshes (a fresh login every minute gets the account
rate-limited); WialonSession.call re-logs in by itself if the session times out.

Each message's raw io_ parameters are mapped to the dashboard's signals BY SENSOR TYPE (the two units do
not use the same io_ parameters) and converted with each sensor's own Wialon calibration table (tbl) and
bounds, exactly as Wialon shows them: RPM, temperature (°C), fuel (litres), battery, ignition, oil pressure.
"""
import os
import time
import threading
from datetime import datetime, timezone

BASE_URL = os.environ.get("WIALON_BASE_URL", "https://hst-api.wialon.eu")
TOKEN_ENV = "AGTL_WIALON_TOKEN"
BACKFILL_DAYS = int(os.environ.get("AGTL_BACKFILL_DAYS", "7"))
REFRESH_SECONDS = int(os.environ.get("AGTL_REFRESH_SECONDS", "60"))

SENSOR_UNIT_FLAGS = 1 | 4096 | 8192   # avl_unit: base + sensors (for the param mapping) + counters (engine hours)
log_prefix = "[AGTL feed]"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


ANALOG_MIN_RAW = 300   # analog inputs read ~260 mV while their sensor is unpowered (io_3 = 0): no data, not a level

# Temperature °C -> needle position on the C..H gauge (white < 0.30 <= green < 0.80 <= red, red starts at 105 °C)
TEMP_C_TO_POS = [(40, 0.0), (70, 0.30), (105, 0.80), (120, 1.0)]


def _calib(sensor):
    """Wialon calibration of one sensor: tbl rows {x, a, b} -> value = a*raw + b, plus the sensor's bounds."""
    rows = sorted(sensor.get("tbl") or [], key=lambda t: t["x"])
    lo = hi = None
    try:
        import json
        c = json.loads(sensor.get("c") or "{}")
        lo, hi = _num(c.get("lower_bound")), _num(c.get("upper_bound"))
    except (ValueError, TypeError):
        pass
    return {"p": sensor["p"], "rows": rows, "lo": lo, "hi": hi}


def _apply(cal, raw):
    """Raw parameter -> calibrated value, as Wialon computes it (None when outside the sensor's bounds)."""
    if raw is None:
        return None
    rows = cal["rows"]
    if not rows:
        return raw
    row = rows[0]
    for t in rows:
        if raw >= t["x"]:
            row = t
    v = row["a"] * raw + row["b"]
    if (cal["lo"] is not None and v < cal["lo"]) or (cal["hi"] is not None and v > cal["hi"]):
        return None
    return v


def _tank_size(cal):
    """Full-tank litres: the upper bound, else the table's value at raw 0 / its first row."""
    if cal["hi"]:
        return cal["hi"]
    rows = cal["rows"]
    if not rows:
        return None
    return max(rows[0]["a"] * rows[0]["x"] + rows[0]["b"], rows[0]["b"])


def temp_pos_from_c(c):
    pts = TEMP_C_TO_POS
    if c <= pts[0][0]:
        return 0.0
    if c >= pts[-1][0]:
        return 1.0
    for (c1, p1), (c2, p2) in zip(pts, pts[1:]):
        if c1 <= c <= c2:
            return round(p1 + (p2 - p1) * (c - c1) / (c2 - c1), 3)
    return 1.0


def sensor_map(unit):
    """{signal -> calibrated sensor} for one unit, keyed by its sensors' types/names."""
    out = {}
    for s in (unit.get("sens") or {}).values():
        typ = (s.get("t") or "").lower()
        name = (s.get("n") or "").lower()
        if not s.get("p"):
            continue
        cal = _calib(s)
        if "engine operation" in typ or "ignition" in typ or "ignition" in name:
            out["ignition"] = cal
        elif "voltage" in typ:
            out["battery"] = cal
        elif "rpm" in typ or "revolution" in typ:
            out["rpm"] = cal
        elif "temperature" in typ:
            out["temp"] = cal
        elif "fuel" in typ:
            out["fuel"] = cal
        elif "oil" in name:
            out["oil_di"] = cal
        elif "coolant" in name:
            out["coolant_di"] = cal
    return out


def reading_from_message(unit_name, smap, msg):
    """One Wialon message -> a dashboard reading dict (every value converted with the unit's Wialon calibration)."""
    p = msg.get("p") or {}
    pos = msg.get("pos") or {}
    r = {"tractor_id": unit_name, "model": "Tractor",
         "ts": datetime.utcfromtimestamp(int(msg["t"])).isoformat(timespec="seconds")}

    def raw(sig):
        return _num(p.get(smap[sig]["p"])) if smap.get(sig) else None

    if raw("ignition") is not None:
        r["ignition"] = 1 if raw("ignition") != 0 else 0
    if raw("battery") is not None:
        r["battery"] = round(_apply(smap["battery"], raw("battery")) or raw("battery"), 2)
    if raw("rpm") is not None:
        v = _apply(smap["rpm"], raw("rpm"))
        r["rpm"] = round(v) if v is not None else None
    for sig in ("oil_di", "coolant_di"):
        if raw(sig) is not None:
            r[sig] = raw(sig)                      # signals.derive normalises 0/1 and 0/12 -> 0/1
    t_raw = raw("temp")
    # the temperature sender settles only once the engine runs: at key-on / stop it reads ~119 °C for a second
    running = (r.get("rpm") or 0) > 0 if smap.get("rpm") else bool(r.get("ignition"))
    if t_raw is not None and t_raw >= ANALOG_MIN_RAW and running:
        c = _apply(smap["temp"], t_raw)
        if c is not None:
            r["temp_c"] = round(c, 1)
            r["temp_pos"] = temp_pos_from_c(c)
            r["temp_zone"] = "red" if r["temp_pos"] >= 0.80 else "green" if r["temp_pos"] >= 0.30 else "white"
    f_raw = raw("fuel")
    if f_raw is not None and f_raw >= ANALOG_MIN_RAW:
        litres = _apply(smap["fuel"], f_raw)
        tank = _tank_size(smap["fuel"])
        if litres is not None and tank:
            litres = max(0.0, litres)
            r["fuel_l"] = round(litres, 1)
            r["fuel_pct"] = round(min(1.0, litres / tank), 3)
            r["fuel_zone"] = "red" if r["fuel_pct"] < 0.12 else "green"
    if pos:
        if pos.get("s") is not None:
            r["speed"] = round(float(pos["s"]), 1)
        r["lat"] = pos.get("y")
        r["lng"] = pos.get("x")
    if "io_16" in p and _num(p["io_16"]) is not None:
        r["odo"] = round(_num(p["io_16"]) / 1000.0, 1)
    r.setdefault("ignition", 1 if _num(p.get("io_239")) else 0)
    return r


def _load_messages(session, item_id, t_from, t_to):
    res = session.call("messages/load_interval", {
        "itemId": item_id, "timeFrom": int(t_from), "timeTo": int(t_to),
        "flags": 0, "flagsMask": 0, "loadCount": 0xffffffff,
    })
    msgs = res.get("messages", []) if isinstance(res, dict) else []
    try:
        session.call("messages/unload", {})
    except Exception:  # noqa: BLE001
        pass
    return [m for m in msgs if m.get("t")]


def _ts_to_unix(ts):
    return int(datetime.fromisoformat(ts).replace(tzinfo=timezone.utc).timestamp())


CALIB_MARK = "wialon_calibration_v1"
RECAL_COLS = ("rpm", "alt_hz", "temp_c", "temp_pos", "temp_zone", "fuel_l", "fuel_pct", "fuel_zone", "battery", "oil_di")


def recalibrate_archive(app, session, units):
    """Once: re-read every stored message from Wialon and rewrite its values with the sensors' calibration
    (rows archived before it was applied hold raw RPM and no temperature / fuel). Updates in place, deletes nothing."""
    from . import app as agtl_app
    from . import signals

    with app.app_context():
        db = agtl_app.get_db()
        db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        done = db.execute("SELECT 1 FROM meta WHERE k=?", (CALIB_MARK,)).fetchone()
        spans = {u["nm"]: db.execute("SELECT MIN(ts) a, MAX(ts) b FROM telemetry WHERE tractor_id=?",
                                     (u["nm"],)).fetchone() for u in units}
        agtl_app.close_db(None)
    if done:
        return

    fixed = 0
    for u in units:
        span = spans.get(u["nm"])
        if not span or not span["a"]:
            continue
        smap = sensor_map(u)
        msgs = _load_messages(session, u["id"], _ts_to_unix(span["a"]), _ts_to_unix(span["b"]))
        with app.app_context():
            db = agtl_app.get_db()
            for m in msgs:
                r = signals.derive(reading_from_message(u["nm"], smap, m))
                cur = db.execute(f"UPDATE telemetry SET {', '.join(c + '=?' for c in RECAL_COLS)} WHERE tractor_id=? AND ts=?",
                                 [r.get(c) for c in RECAL_COLS] + [u["nm"], r["ts"]])
                fixed += cur.rowcount
            db.commit()
            agtl_app.close_db(None)
    with app.app_context():
        db = agtl_app.get_db()
        db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (CALIB_MARK, datetime.utcnow().isoformat()))
        db.commit()
        agtl_app.close_db(None)
    print(f"{log_prefix} recalibrated {fixed} archived reading(s) with the Wialon sensor tables")


HOURS_MARK = "wialon_hour_meter_v1"


def _hours_backwards(rows, counter):
    """Hour-meter value at each reading (rows sorted by ts, each with ts and ignition), counted back from
    Wialon's engine-hours counter at the newest one: each earlier engine-on gap (capped like the dashboard's
    engine hours, config.ENGINE_GAP_MAX_SEC) is taken off in turn."""
    from . import config
    out = [0.0] * len(rows)
    h = counter
    for i in range(len(rows) - 1, -1, -1):
        out[i] = round(max(0.0, h), 4)
        if i and rows[i - 1]["ignition"]:
            gap = _ts_to_unix(rows[i]["ts"]) - _ts_to_unix(rows[i - 1]["ts"])
            h -= min(config.ENGINE_GAP_MAX_SEC, max(0, gap)) / 3600
    return out


def store_hour_meters(app, counters):
    """Keep each tractor's Wialon engine-hours counter (what the Live Fleet hour meter shows) and, once, rewrite the
    archived hour-meter column from it: rows archived before this held a dashboard estimate that restarted from 0."""
    from . import app as agtl_app

    now = datetime.utcnow().isoformat(timespec="seconds")
    with app.app_context():
        db = agtl_app.get_db()
        for nm, cneh in counters.items():
            db.execute("UPDATE tractors SET hour_meter=?, hour_meter_ts=? WHERE tractor_id=?", (cneh, now, nm))
        db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        if not db.execute("SELECT 1 FROM meta WHERE k=?", (HOURS_MARK,)).fetchone():
            fixed = 0
            for nm, cneh in counters.items():
                rows = db.execute("SELECT id, ts, ignition FROM telemetry WHERE tractor_id=? ORDER BY ts, id", (nm,)).fetchall()
                vals = _hours_backwards(rows, cneh)
                db.executemany("UPDATE telemetry SET hours=? WHERE id=?", [(v, r["id"]) for v, r in zip(vals, rows)])
                fixed += len(rows)
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (HOURS_MARK, now))
            print(f"{log_prefix} hour meter: rewrote {fixed} archived reading(s) from the Wialon engine-hours counters")
        db.commit()
        agtl_app.close_db(None)


def refresh(app, session):
    """One pull: new messages per unit since the last stored one (or BACKFILL_DAYS on a fresh table)."""
    from . import app as agtl_app

    units = session.search("avl_unit", SENSOR_UNIT_FLAGS)
    counters = {u["nm"]: _num(u.get("cneh")) for u in units if _num(u.get("cneh")) is not None}
    recalibrate_archive(app, session, units)
    with app.app_context():
        db = agtl_app.get_db()
        last = {u["nm"]: db.execute("SELECT MAX(ts) m FROM telemetry WHERE tractor_id=?",
                                    (u["nm"],)).fetchone()["m"] for u in units}
        agtl_app.close_db(None)

    now = int(time.time())
    total = 0
    for u in units:
        nm, smap = u["nm"], sensor_map(u)
        t_from = (_ts_to_unix(last[nm]) + 1) if last.get(nm) else (now - BACKFILL_DAYS * 86400)
        if t_from >= now:
            continue
        msgs = _load_messages(session, u["id"], t_from, now)
        readings = [reading_from_message(nm, smap, m) for m in msgs]
        if not readings:
            continue
        readings.sort(key=lambda r: r["ts"])   # oldest first: alerts accumulate in order
        if nm in counters:                     # hour meter = Wialon's counter, worked back to each reading's time
            for r, h in zip(readings, _hours_backwards(readings, counters[nm])):
                r["hours"] = h
        with app.app_context():
            db = agtl_app.get_db()
            if not agtl_app._open_alerts:
                agtl_app._load_open_alerts(db)
            db.execute("INSERT OR IGNORE INTO tractors(tractor_id, model, site, operator) VALUES (?,?,?,?)",
                       (nm, "Tractor", None, None))
            for r in readings:
                agtl_app.ingest(db, r)
            db.commit()
            agtl_app.close_db(None)
        total += len(readings)
    store_hour_meters(app, counters)
    return total


def _loop(app, token):
    from wialon_alerts import WialonSession
    print(f"{log_prefix} started: back-fill {BACKFILL_DAYS}d, then live refresh every {REFRESH_SECONDS}s from {BASE_URL}")
    session = None
    while True:
        try:
            if session is None:
                session = WialonSession(BASE_URL, token)   # opened once, reused (re-logs in on timeout)
            n = refresh(app, session)
            if n:
                print(f"{log_prefix} updated {n} reading(s)")
        except Exception as e:  # noqa: BLE001  a transient Wialon/network error must not kill the thread
            print(f"{log_prefix} refresh error: {e}")
            try:
                if session:
                    session.logout()
            except Exception:  # noqa: BLE001
                pass
            session = None       # force a fresh login next time
        time.sleep(REFRESH_SECONDS)


def start(app):
    """Start the feed once per process, only when the token is set."""
    if getattr(start, "_started", False):
        return
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        print(f"{log_prefix} {TOKEN_ENV} is not set in .env: AGTL data is unavailable.")
        return
    start._started = True
    threading.Thread(target=_loop, args=(app, token), daemon=True, name="agtl-feed").start()
