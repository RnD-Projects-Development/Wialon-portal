"""
Fleet Violations Monitor
========================
Keeps the last 24 hours of telemetry for every vehicle in memory and derives the
portal's violation types from it:

  Fatigue Driving        fatigue_engine.analyze_telemetry_stream (continuous driving
                         limit), run on every telemetry message of every vehicle
  Delay Driver Seat Belt Wialon's notifications of those names, each checked against the same
  Seatbelt Disconnected  telemetry by seatbelt_conditions (genuine or false, for the automatic review)
  Wialon alert types     violations registered by the Wialon notifications, read from
                         each unit's event history (p.evt_name)

A background thread refreshes everything every few minutes. Telemetry is fetched with
messages/get_messages filtered to the fields the engine reads (speed, lat, lon, ignition).
After each refresh the per-vehicle message count is compared with Wialon's own count for
the window, and any vehicle that differs (e.g. a tracker uploading buffered messages
late) is downloaded again, so every message is part of the calculation.
"""

import bisect
import gzip
import json
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import delay_seatbelt
import fatigue_engine
import seatbelt_off_stop
from wialon_alerts import SessionPool, load_env, speed_from_text

PKT = timezone(timedelta(hours=5), "PKT")
WINDOW_SEC = 24 * 3600
REFRESH_SEC = 5 * 60
REFETCH_OVERLAP_SEC = 15 * 60   # re-read this much recent history each cycle
BATCH_UNITS = 10                # vehicles per core/batch telemetry request
WORKERS = 4
TELEMETRY_FILTER = "pos.s,pos.x,pos.y,p.io_239,p.io_16,p.io_1"
TELEMETRY_MATCH_SEC = 10 * 60   # telemetry shown for a violation must be at most this much older
CACHE_VERSION = 3               # bump when the cached message row layout changes (3: seat belt)

# Inspecting one violation reads the span it was raised on, padded either side. Fatigue Driving fires at
# the end of a continuous drive run, so its span is the run itself; a notification alert is one instant.
# The portal's telemetryWindow() in app.py applies the same pad client-side.
TELEMETRY_PAD_SEC = 5 * 60
# Read (and analyse) this much before the displayed window: fatigue_engine accumulates dwell and rest as
# it walks the stream, so starting cold at the window edge would show those counters reset to zero.
TELEMETRY_LEAD_SEC = 30 * 60

# Display order matches the portal's violation chart. Descriptions of the Wialon types restate the
# notification rules as configured in the tpl_unilever resource; Fatigue Driving's text is built from
# compliance_config.json at request time.
VIOLATION_TYPES = [
    {"key": "FATIGUE_DRIVING", "label": "Fatigue Driving", "evt_name": None,
     "description": "Continuous driving past the limit without a long enough break"},
    {"key": "NIGHT_DRIVING", "label": "Night Driving", "evt_name": "Night Time Driving",
     "description": "Ignition on inside an Interchange Exit geofence, 22:00-05:59"},
    {"key": "OVERSPEED", "label": "Overspeed", "evt_name": "Overspeed",
     "description": "Above 85 km/h off highways and motorways"},
    {"key": "OVERSPEED_HIGHWAY", "label": "Overspeed-Highway", "evt_name": "Overspeed-Highway",
     "description": "Above 105 km/h on a highway"},
    {"key": "OVERSPEED_MOTORWAY", "label": "Overspeed-Motorway", "evt_name": "Overspeed-Motorway",
     "description": "Above 125 km/h on a motorway"},
    # Wialon's alerts, each checked against the telemetry (seatbelt_conditions.py): the description is
    # the condition that makes one genuine; one that does not meet it is marked false
    {"key": "DELAY_DRIVER_SEAT_BELT", "label": "Delay Driver Seat Belt", "evt_name": "Delay Driver Seat Belt",
     "description": delay_seatbelt.DESCRIPTION},
    {"key": "SEAT_BELT_DISCONNECTED", "label": "Seatbelt Disconnected", "evt_name": "Driver Seat Belt Disconnected",
     "description": seatbelt_off_stop.DESCRIPTION},
    {"key": "SEAT_BELT_IGNITION_OFF", "label": "Seatbelt On - Ignition Off",
     "evt_name": "Seat Belt ('Ignition Off - Seatbelt On')",
     "description": "Belt reads buckled with ignition off for 1 hour (bypass or faulty sensor)"},
]
TYPE_LABELS = {t["key"]: t["label"] for t in VIOLATION_TYPES}
# seat belt violations the portal calculates from telemetry, each module with TYPE, VERSION, enabled()
# and violations(); a tenant gets the ones its violation types list and its seat belt sensor allows.
# None since 2026-12-03: Delay Driver Seat Belt and Seatbelt Disconnected come from Wialon again and
# are only checked against the telemetry (seatbelt_conditions.py)
CALCULATED_RULES = ()
CALCULATED_TYPES = {m.TYPE for m in CALCULATED_RULES}


def calculated_rules(type_labels, seatbelt_sensor):
    return [m for m in CALCULATED_RULES if m.enabled(type_labels, seatbelt_sensor)]


def calculated_violations(rules, uid, rows, belt, vehicle, driver, type_labels):
    """Every calculated seat belt violation in one vehicle's rows, oldest first."""
    out = []
    for m in rules:
        out += m.violations(uid, rows, belt, vehicle, driver, type_labels[m.TYPE])
    return sorted(out, key=lambda v: v["time_unix"])
EVT_NAME_TO_TYPE = {t["evt_name"]: t["key"] for t in VIOLATION_TYPES if t["evt_name"]}
# Wialon rules that register no event in the unit's history: read from the Notification triggers report
# instead (reports.ReportService._report_events). "Driver Seat Belt Disconnected" has had no "register
# event" action since before 2026-12-02 (only message, mobile app and group actions).
REPORT_ONLY_EVT_NAMES = {"Driver Seat Belt Disconnected"}


def fmt_time(ts):
    """Unix time -> Pakistan time string (independent of the server's timezone)."""
    return datetime.fromtimestamp(ts, PKT).strftime("%Y-%m-%d %H:%M:%S")


def odometer_km(raw):
    """Same conversion as the portal's vehicle list: io_16 above 10,000 is metres."""
    if raw is None or float(raw) <= 0:
        return None
    raw = float(raw)
    return round(raw * 0.001, 1) if raw > 10000 else round(raw, 1)


def message_row(m, ignition_param="io_239", odometer_param="io_16", seatbelt_param=None):
    """Compact telemetry row: (t, speed, ignition, lat, lon, odometer_raw, seatbelt_raw). The parameter
    names are the tracker's (see tenants.Tenant); Unilever's trackers report io_239 / io_16 / io_1.
    seatbelt_raw is None for a tenant that reads no seatbelt."""
    pos = m.get("pos") or {}
    p = m.get("p") or {}
    return (m["t"], pos.get("s") or 0, p.get(ignition_param), pos.get("y"), pos.get("x"), p.get(odometer_param),
            p.get(seatbelt_param) if seatbelt_param else None)


# ---------------------------------------------------------------------------- seat belt
NO_SENSOR = "No sensor"


def seatbelt_sensors(units, sensor_name, param):
    """{unit id: inverted} for every unit with a digital sensor called sensor_name on param, from units
    searched with the sensors flag (0x1000). The sensor's units text says which raw value means fastened:
    "Connected/Disconnected" is 1 = connected (most of the fleet), "Disconnected/Connected" the reverse."""
    out = {}
    for u in units:
        for s in (u.get("sens") or {}).values():
            if s.get("n") == sensor_name and s.get("p") == param:
                out[u["id"]] = str(s.get("m") or "").strip().lower().startswith("disconnected")
                break
    return out


def seatbelt_reader(sensors, uid):
    """raw seatbelt value -> "Connected" | "Disconnected" | None (no reading) for one unit, "No sensor" for a
    unit without one. None (no reader at all) when sensors is None: the tenant reads no seatbelt."""
    if sensors is None:
        return None
    if uid not in sensors:
        return lambda raw: NO_SENSOR
    inverted = sensors[uid]

    def read(raw):
        if raw is None:
            return None
        fastened = (int(float(raw)) == 1) != inverted
        return "Connected" if fastened else "Disconnected"
    return read


def telemetry_at(rows, ts, seatbelt=None):
    """The telemetry message at the violation time, or the last one before it (within TELEMETRY_MATCH_SEC),
    skipping readings the vehicle drove through (tracker ignition dropouts, see fatigue_engine).
    seatbelt is the unit's seatbelt_reader; without one the record has no seatbelt field."""
    ignored = fatigue_engine.false_stop_indices(rows)
    i = bisect.bisect_right(rows, (ts, float("inf"))) - 1
    while i >= 0 and i in ignored:
        i -= 1
    if i < 0 or ts - rows[i][0] > TELEMETRY_MATCH_SEC:
        return None
    t, speed, ign, lat, lon, odo, belt = rows[i]
    out = {"time": fmt_time(t), "time_unix": t, "speed_kmh": speed, "ignition": ign, "engine_on": ign == 1,
           "odometer_km": odometer_km(odo), "lat": lat, "lon": lon}
    if seatbelt:
        out["seatbelt"] = seatbelt(belt)
    return out


def telemetry_call(uid, time_from, time_to, telemetry_filter=TELEMETRY_FILTER):
    return [
        {"svc": "messages/load_interval", "params": {"itemId": uid, "timeFrom": time_from, "timeTo": time_to,
                                                     "flags": 0x0001, "flagsMask": 0xFF01, "loadCount": 0}},
        {"svc": "messages/get_messages", "params": {"indexFrom": 0, "indexTo": 0xFFFFFFFF, "filter": telemetry_filter}},
        {"svc": "messages/unload", "params": {}},
    ]


def event_violation(units, uid, m, index, drivers, evt_name_to_type=None, type_labels=None):
    text = m.get("et") or ""
    name = units.get(uid, str(uid))
    vtype = (evt_name_to_type or EVT_NAME_TO_TYPE)[m["p"]["evt_name"]]
    near = re.search(r"near '([^']*)", text)
    return {
        "id": f"EVT-{uid}-{m['t']}-{index}",
        "type": vtype,
        "type_label": (type_labels or TYPE_LABELS)[vtype],
        "source": "wialon_notification",
        "time_unix": m["t"],
        "time": fmt_time(m["t"]),
        "vehicle": name,
        "vehicle_id": uid,
        "driver": drivers.get(uid, "Unassigned"),
        "speed_kmh": speed_from_text(text),
        "continuous_drive_minutes": None,
        "rest_minutes": None,
        "lat": m.get("y"),
        "lon": m.get("x"),
        "address": near.group(1).strip() if near else None,
        "details": text,
        # Wialon fills the plate into the text at trigger time; a different plate needs checking
        "text_names_other_unit": bool(text) and name.replace(" ", "") not in text.replace(" ", ""),
    }

def report_violation(alert, index, drivers, evt_name_to_type=None, type_labels=None):
    """A violation record from one wialon_alerts.AlertReader.report_triggers row, shaped like
    event_violation's."""
    text = alert.get("text") or ""
    uid = alert["unit_id"]
    vtype = (evt_name_to_type or EVT_NAME_TO_TYPE)[alert["rule"]]
    near = re.search(r"near '([^']*)", text)
    return {
        "id": f"RPT-{uid}-{alert['time_unix']}-{index}",
        "type": vtype,
        "type_label": (type_labels or TYPE_LABELS)[vtype],
        "source": "wialon_notification",
        "time_unix": alert["time_unix"],
        "time": fmt_time(alert["time_unix"]),
        "vehicle": alert["unit"],
        "vehicle_id": uid,
        "driver": drivers.get(uid, "Unassigned"),
        "speed_kmh": alert.get("speed_kmh"),
        "continuous_drive_minutes": None,
        "rest_minutes": None,
        "lat": alert.get("lat"),
        "lon": alert.get("lon"),
        "address": near.group(1).strip() if near else None,
        "details": text,
        "text_names_other_unit": bool(alert.get("text_names_other_unit")),
    }


def fatigue_violation(uid, v):
    lat, lon = (float(x) for x in v["location"].split(","))
    # the engine formats times in the server's local zone; go back to unix, then show PKT
    ts = int(time.mktime(time.strptime(v["time"], "%Y-%m-%d %H:%M:%S")))
    return {
        "id": v["id"],
        "type": "FATIGUE_DRIVING",
        "type_label": TYPE_LABELS["FATIGUE_DRIVING"],
        "source": "telemetry",
        "time_unix": ts,
        "time": fmt_time(ts),
        "vehicle": v["vehicle"],
        "vehicle_id": uid,
        "driver": v["driver"],
        "speed_kmh": v["speed_kmh"],
        "continuous_drive_minutes": v["continuous_drive_minutes"],
        # the stop taken after the limit was reached (0 when the driver never stopped)
        "rest_minutes": v.get("rest_taken_minutes"),
        # which limit applied at the mark: Night (22:00-06:00) is shorter than Day
        "period": v.get("period"),
        "lat": lat,
        "lon": lon,
        "address": None,
        "details": v["notes"],
        "text_names_other_unit": False,
    }


class FleetViolationMonitor:
    def __init__(self, cache_path, driver_lookup=None, tenant=None):
        """tenant (tenants.Tenant) says which Wialon account to read and how its trackers report;
        without one this is the Unilever account, as it always was."""
        env = load_env()
        self.base_url = env.get("WIALON_BASE_URL", "https://hst-api.wialon.eu")
        self.token = env[tenant.token_env if tenant else "WIALON_TOKEN"]
        self.ignition_param = tenant.ignition_param if tenant else "io_239"
        self.odometer_param = tenant.odometer_param if tenant else "io_16"
        self.telemetry_filter = tenant.telemetry_filter if tenant else TELEMETRY_FILTER
        self.evt_name_to_type = tenant.evt_name_to_type if tenant else EVT_NAME_TO_TYPE
        self.type_labels = tenant.type_labels if tenant else TYPE_LABELS
        self.config_path = tenant.config_path if tenant else None
        self.seatbelt_sensor = tenant.seatbelt_sensor if tenant else "Seat Belt"
        self.seatbelt_param = tenant.seatbelt_param if tenant else "io_1"
        self._belts, self._belts_at = None, 0.0
        self.cache_path = cache_path
        self.driver_lookup = driver_lookup or (lambda: {})
        self.sessions = SessionPool(self.base_url, token_env=tenant.token_env if tenant else "WIALON_TOKEN")

        self.units = {}        # unit id -> name
        self.messages = {}     # unit id -> [message_row] sorted by t, every message in the window
        self.violations = {}   # unit id -> [violation dict]
        self.fetched_to = 0
        self.status = {"state": "starting", "units_total": 0, "units_loaded": 0, "last_refresh": None,
                       "window_from": None, "window_to": None, "refetched_units": 0, "error": None}

        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._thread = None

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="fleet-violations", daemon=True)
            self._thread.start()

    def _run(self):
        self._load_cache()
        while True:
            started = time.time()
            try:
                self.refresh()
            except Exception as e:
                traceback.print_exc()
                self.status["error"] = str(e)
                if self.status["state"] != "ready":
                    self.status["state"] = "error"
            time.sleep(max(30, REFRESH_SEC - (time.time() - started)))

    def _session(self):
        """One Wialon session, reused (see wialon_alerts.SessionPool)."""
        return self.sessions.use()

    # ------------------------------------------------------------------ Wialon fetches
    def _fetch_telemetry(self, unit_ids, time_from, time_to, progress=False):
        """Every data message with position for the given units, in [time_from, time_to]."""
        chunks = [unit_ids[i:i + BATCH_UNITS] for i in range(0, len(unit_ids), BATCH_UNITS)]
        result = {}

        def fetch_chunk(s, chunk):
            calls = [c for uid in chunk for c in telemetry_call(uid, time_from, time_to, self.telemetry_filter)]
            res = s.call("core/batch", {"params": calls, "flags": 0})
            out = {}
            for k, uid in enumerate(chunk):
                loaded, msgs = res[3 * k], res[3 * k + 1]
                if not isinstance(loaded, dict) or "count" not in loaded:
                    raise RuntimeError(f"load_interval failed for unit {uid}: {loaded}")
                if loaded["count"] == 0:
                    out[uid] = []
                    continue
                if not isinstance(msgs, list) or len(msgs) != loaded["count"]:
                    got = len(msgs) if isinstance(msgs, list) else msgs
                    raise RuntimeError(f"unit {uid}: Wialon loaded {loaded['count']} messages but returned {got}")
                rows = sorted((self._row(m) for m in msgs), key=lambda r: r[0])
                out[uid] = rows
            return out

        def work(my_chunks):
            with self._session() as s:
                for chunk in my_chunks:
                    for attempt in range(3):
                        try:
                            result.update(fetch_chunk(s, chunk))
                            break
                        except Exception:
                            if attempt == 2:
                                raise
                            time.sleep(5)      # a timed-out session re-opens itself on the next call
                    if progress:
                        self.status["units_loaded"] += len(chunk)

        with ThreadPoolExecutor(WORKERS) as ex:
            futures = [ex.submit(work, chunks[i::WORKERS]) for i in range(WORKERS)]
            for f in futures:
                f.result()
        return result

    def _server_counts(self, s, unit_ids, time_from, time_to):
        counts = {}
        for i in range(0, len(unit_ids), 100):
            chunk = unit_ids[i:i + 100]
            calls = [{"svc": "messages/load_interval", "params": {"itemId": uid, "timeFrom": time_from, "timeTo": time_to,
                                                                   "flags": 0x0001, "flagsMask": 0xFF01, "loadCount": 0}}
                     for uid in chunk]
            for uid, r in zip(chunk, s.call("core/batch", {"params": calls, "flags": 0})):
                counts[uid] = r.get("count") if isinstance(r, dict) else None
        s.call("messages/unload", {})
        return counts

    def _fetch_events(self, s, unit_ids, time_from, time_to, drivers):
        """Violation events (flags 0x0601) registered by the Wialon notifications we display."""
        events = {}
        for i in range(0, len(unit_ids), 100):
            chunk = unit_ids[i:i + 100]
            calls = [{"svc": "messages/load_interval", "params": {"itemId": uid, "timeFrom": time_from, "timeTo": time_to,
                                                                   "flags": 0x0601, "flagsMask": 0xFF01, "loadCount": 0xFFFFFFFF}}
                     for uid in chunk]
            for uid, r in zip(chunk, s.call("core/batch", {"params": calls, "flags": 0})):
                if not isinstance(r, dict) or "messages" not in r:
                    raise RuntimeError(f"event history failed for unit {uid}: {r}")
                events[uid] = [self._event_violation(uid, m, k, drivers) for k, m in enumerate(r["messages"])
                               if (m.get("p") or {}).get("evt_name") in self.evt_name_to_type]
        s.call("messages/unload", {})
        return events

    # ------------------------------------------------------------------ records
    def _row(self, m):
        return message_row(m, self.ignition_param, self.odometer_param, self.seatbelt_param)

    def seatbelts(self):
        """{unit id: inverted} for the units with a seatbelt sensor, re-read hourly; None for a tenant
        that reads no seatbelt. A failed read keeps the last answer (or {}: every unit "No sensor")."""
        if not self.seatbelt_sensor:
            return None
        if self._belts is None or time.time() - self._belts_at >= 3600:
            try:
                with self._session() as s:
                    units = s.search("avl_unit", 0x1 | 0x1000)
                self._belts = seatbelt_sensors(units, self.seatbelt_sensor, self.seatbelt_param)
                self._belts_at = time.time()
            except Exception as e:
                print(f"[FleetViolations] could not read seatbelt sensors: {e}")
                self._belts_at = time.time() - 3600 + 60      # try again in a minute
        return self._belts if self._belts is not None else {}

    def _belt(self, uid):
        return seatbelt_reader(self.seatbelts(), uid)

    def _event_violation(self, uid, m, index, drivers):
        return event_violation(self.units, uid, m, index, drivers, self.evt_name_to_type, self.type_labels)

    def _fatigue_violation(self, uid, v):
        return fatigue_violation(uid, v)

    def _analyze(self, uid, rows, window_from, drivers):
        stream = [{"t": t, "pos": {"s": s, "y": y if y is not None else 0.0, "x": x if x is not None else 0.0},
                   "p": {"io_239": ign}, "belt": belt}
                  for (t, s, ign, y, x, _odo, belt) in rows if t >= window_from]
        result = fatigue_engine.analyze_telemetry_stream(stream, vehicle_name=self.units.get(uid, str(uid)),
                                                         driver_name=drivers.get(uid, "Unassigned"),
                                                         cfg=fatigue_engine.get_compliance_config(self.config_path))
        # one timeline row per message, newest first: show each row's time (PKT) and seat belt
        belt = self._belt(uid)
        for row, m in zip(result["timeline"], reversed(stream)):
            row["time"] = fmt_time(m["t"])
            row["time_unix"] = m["t"]
            if belt:
                row["seatbelt"] = belt(m["belt"])
        if "FATIGUE_DRIVING" not in self.type_labels:
            # this tenant has no such violation: the engine only supplied the timeline's states
            for row in result["timeline"]:
                if "BREACH" in row["status"]:
                    row["status"] = "Normal"
            return result, self._calculated(uid, rows, window_from, drivers)
        fatigue = [self._fatigue_violation(uid, v) for v in result["violations"]
                   if v.get("violation_type") == "CONTINUOUS_DRIVE_EXCEEDED"]
        return result, fatigue + self._calculated(uid, rows, window_from, drivers)

    def _calculated(self, uid, rows, window_from, drivers):
        """Calculated seat belt violations raised at or after window_from (rows before it only lead in)."""
        rules = calculated_rules(self.type_labels, self.seatbelt_sensor)
        if not rules:
            return []
        return [v for v in calculated_violations(rules, uid, rows, self._belt(uid), self.units.get(uid, str(uid)),
                                                 drivers.get(uid, "Unassigned"), self.type_labels)
                if v["time_unix"] >= window_from]

    def _with_telemetry(self, violations, rows):
        for v in violations:
            v["telemetry"] = telemetry_at(rows, v["time_unix"], self._belt(v["vehicle_id"]))
        return sorted(violations, key=lambda v: v["time_unix"], reverse=True)

    # ------------------------------------------------------------------ store
    def _merge(self, fetched, replace_from, window_from):
        with self._lock:
            for uid, rows in fetched.items():
                old = self.messages.get(uid, [])
                keep_from = bisect.bisect_left(old, (window_from,))
                cut = bisect.bisect_left(old, (replace_from,))
                self.messages[uid] = old[keep_from:max(keep_from, cut)] + rows

    def _count_in(self, uid, time_from, time_to):
        rows = self.messages.get(uid, [])
        return bisect.bisect_left(rows, (time_to + 1,)) - bisect.bisect_left(rows, (time_from,))

    def _drivers(self):
        try:
            return self.driver_lookup() or {}
        except Exception:
            return {}

    # ------------------------------------------------------------------ refresh
    def refresh(self):
        with self._refresh_lock:
            now = int(time.time())
            window_from = now - WINDOW_SEC

            with self._session() as s:
                self.units = {u["id"]: u["nm"] for u in s.search("avl_unit", 1)}
            unit_ids = list(self.units)
            self.status["units_total"] = len(unit_ids)
            drivers = self._drivers()

            warming = not self.fetched_to or self.fetched_to < window_from
            if warming:
                self.status.update(state="warming_up", units_loaded=0)
                replace_from = window_from
            else:
                replace_from = self.fetched_to - REFETCH_OVERLAP_SEC
            self._merge(self._fetch_telemetry(unit_ids, replace_from, now, progress=warming), replace_from, window_from)

            with self._session() as s:
                server = self._server_counts(s, unit_ids, window_from, now)
                with self._lock:
                    stale = [uid for uid in unit_ids
                             if server.get(uid) is not None and server[uid] != self._count_in(uid, window_from, now)]
                if stale:
                    self._merge(self._fetch_telemetry(stale, window_from, now), window_from, window_from)
                events = self._fetch_events(s, unit_ids, window_from, now, drivers)

            with self._lock:
                rows_by_unit = {uid: self.messages.get(uid, []) for uid in unit_ids}
            violations = {}
            for uid in unit_ids:
                _, fatigue = self._analyze(uid, rows_by_unit[uid], window_from, drivers)
                vios = fatigue + events.get(uid, [])
                if vios:
                    violations[uid] = self._with_telemetry(vios, rows_by_unit[uid])

            with self._lock:
                self.violations = violations
                self.fetched_to = now
            self.status.update(state="ready", units_loaded=len(unit_ids), last_refresh=fmt_time(now),
                               window_from=fmt_time(window_from), window_to=fmt_time(now),
                               refetched_units=len(stale), messages=sum(len(r) for r in rows_by_unit.values()),
                               error=None)
            self._save_cache()

    def vehicle_report(self, uid, window_from=None, window_to=None, lead_sec=0):
        """
        Re-read one vehicle's window from Wialon, recompute it, and return engine output + violations.

        With no window this is the live last 24 hours, and the result refreshes the monitor's own state.
        Given a window (inspecting the span one violation was raised on) the telemetry is read from
        lead_sec earlier so the engine's dwell/rest counters are warm, the timeline is then cut back to
        the window asked for, and the monitor's 24h state is left alone.
        """
        live = window_from is None and window_to is None
        if live:
            window_to = int(time.time())
            window_from = window_to - WINDOW_SEC
            lead_sec = 0
        fetch_from = window_from - max(0, lead_sec)

        drivers = self._drivers()
        if uid not in self.units:
            with self._session() as s:
                self.units = {u["id"]: u["nm"] for u in s.search("avl_unit", 1)}

        with self._session() as s:
            res = s.call("core/batch", {"params": telemetry_call(uid, fetch_from, window_to, self.telemetry_filter),
                                        "flags": 0})
            events = self._fetch_events(s, [uid], window_from, window_to, drivers)[uid]
        loaded, msgs = res[0], res[1]
        if not isinstance(loaded, dict) or "count" not in loaded:
            raise RuntimeError(f"load_interval failed for unit {uid}: {loaded}")
        if loaded["count"] and (not isinstance(msgs, list) or len(msgs) != loaded["count"]):
            raise RuntimeError(f"unit {uid}: Wialon loaded {loaded['count']} messages but returned a different amount")
        rows = sorted((self._row(m) for m in (msgs if loaded["count"] else [])), key=lambda r: r[0])

        result, fatigue = self._analyze(uid, rows, fetch_from, drivers)
        if not live:
            # the lead-in was read to warm the engine up, not to be shown
            result["timeline"] = [r for r in result["timeline"] if window_from <= r["time_unix"] <= window_to]
            fatigue = [v for v in fatigue if v["type"] not in CALCULATED_TYPES or v["time_unix"] >= window_from]
        vios = self._with_telemetry(fatigue + events, rows)
        if live:
            with self._lock:
                self.messages[uid] = rows
                if vios:
                    self.violations[uid] = vios
                else:
                    self.violations.pop(uid, None)
        return {"window_from": window_from, "window_to": window_to, "result": result, "violations": vios,
                "messages": len(result["timeline"])}

    def snapshot(self):
        with self._lock:
            return {"violations": {uid: list(v) for uid, v in self.violations.items()},
                    "units": dict(self.units), "status": dict(self.status)}

    # ------------------------------------------------------------------ disk cache (fast restarts)
    def _save_cache(self):
        if not self.cache_path:
            return
        with self._lock:
            data = {"version": CACHE_VERSION, "saved_at": int(time.time()), "fetched_to": self.fetched_to, "units": self.units,
                    "messages": {str(uid): rows for uid, rows in self.messages.items()}}
        tmp = self.cache_path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=1) as f:
                json.dump(data, f, separators=(",", ":"))
            os.replace(tmp, self.cache_path)
        except Exception as e:
            print(f"[FleetViolations] cache save failed: {e}")

    def _load_cache(self):
        if not self.cache_path or not os.path.exists(self.cache_path):
            return
        try:
            with gzip.open(self.cache_path, "rt", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("version") != CACHE_VERSION or data.get("fetched_to", 0) < time.time() - WINDOW_SEC:
                return
            with self._lock:
                self.units = {int(k): v for k, v in data["units"].items()}
                self.messages = {int(uid): [tuple(r) for r in rows] for uid, rows in data["messages"].items()}
                self.fetched_to = data["fetched_to"]
            print(f"[FleetViolations] loaded telemetry cache from {fmt_time(data['saved_at'])}")
        except Exception as e:
            print(f"[FleetViolations] cache load failed, doing a full load: {e}")
