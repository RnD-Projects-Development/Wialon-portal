"""Live + archived AGTL telemetry from the tpl_AGTL Wialon account.

One background thread keeps the Live Fleet page current AND builds the historical archive:

  - On start it back-fills AGTL_BACKFILL_DAYS (default 7) of each unit's message history.
  - Then every AGTL_REFRESH_SECONDS (default 60) it pulls only the messages newer than the last stored
    one, so the Live Fleet view updates within about a minute while every reading is also kept for the
    Historical Analytics page. No overlap, no duplicate inserts.

The Wialon session is opened once and reused across refreshes (a fresh login every minute gets the account
rate-limited); WialonSession.call re-logs in by itself if the session times out.

Each message's raw io_ parameters are mapped to the dashboard's signals BY SENSOR TYPE (the two units do
not use the same io_ parameters). Temperature and fuel are left unset until the Wialon sensors carry a
calibration table.
"""
import os
import time
import threading
from datetime import datetime, timezone

BASE_URL = os.environ.get("WIALON_BASE_URL", "https://hst-api.wialon.eu")
TOKEN_ENV = "AGTL_WIALON_TOKEN"
BACKFILL_DAYS = int(os.environ.get("AGTL_BACKFILL_DAYS", "7"))
REFRESH_SECONDS = int(os.environ.get("AGTL_REFRESH_SECONDS", "60"))

SENSOR_UNIT_FLAGS = 1 | 4096          # avl_unit: base + sensors (for the param mapping)
log_prefix = "[AGTL feed]"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def sensor_map(unit):
    """{signal -> io_ parameter} for one unit, keyed by its sensors' types/names."""
    out = {}
    for s in (unit.get("sens") or {}).values():
        typ = (s.get("t") or "").lower()
        name = (s.get("n") or "").lower()
        pr = s.get("p")
        if not pr:
            continue
        if "engine operation" in typ or "ignition" in typ or "ignition" in name:
            out["ignition"] = pr
        elif "voltage" in typ:
            out["battery"] = pr
        elif "rpm" in typ or "revolution" in typ:
            out["rpm"] = pr
        elif typ == "digital" and "oil" in name:
            out["oil_di"] = pr
    return out


def reading_from_message(unit_name, smap, msg):
    """One Wialon message -> a dashboard reading dict."""
    p = msg.get("p") or {}
    pos = msg.get("pos") or {}
    r = {"tractor_id": unit_name, "model": "Tractor",
         "ts": datetime.utcfromtimestamp(int(msg["t"])).isoformat(timespec="seconds")}
    if smap.get("ignition") and _num(p.get(smap["ignition"])) is not None:
        r["ignition"] = 1 if _num(p[smap["ignition"]]) != 0 else 0
    if smap.get("battery") and _num(p.get(smap["battery"])) is not None:
        r["battery"] = round(_num(p[smap["battery"]]), 2)
    if smap.get("rpm") and _num(p.get(smap["rpm"])) is not None:
        r["rpm"] = round(_num(p[smap["rpm"]]))
    if smap.get("oil_di") and _num(p.get(smap["oil_di"])) is not None:
        r["oil_di"] = _num(p[smap["oil_di"]])        # signals.derive normalises 0/12 -> 0/1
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


def refresh(app, session):
    """One pull: new messages per unit since the last stored one (or BACKFILL_DAYS on a fresh table)."""
    from . import app as agtl_app

    units = session.search("avl_unit", SENSOR_UNIT_FLAGS)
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
        readings.sort(key=lambda r: r["ts"])   # oldest first: hour-meter and alerts accumulate in order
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
