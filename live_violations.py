"""
Live violations
===============
For a tenant whose every violation is a Wialon notification event (tenants.Tenant.live_only), so nothing
has to be calculated from telemetry. A background thread reads today's events about once a minute and
holds the result in memory; pages only ever read that copy, so opening one never waits on Wialon.

Each poll reads the whole of today rather than the last few minutes: a rule can write its event long
after the time it carries, and these reads are small because they carry no telemetry.

A violation's telemetry is left out of the poll. The Inspect view reads it when someone opens a violation.
"""

import threading
import time
import traceback

import fleet_violations as fv
import reports

POLL_SEC = 60
MAX_BACKOFF_SEC = 600     # while Wialon refuses us, poll less often: repeated logins get an account pushed back
LABEL = "Live today"
WAITING = "Waiting for the first read from Wialon"
UNREACHABLE = "Could not read Wialon. Retrying."


class NotReady(RuntimeError):
    """No read to show yet. Its text is one of the messages above, so a page may show it as it is."""


class LiveFeed:
    def __init__(self, service):
        """service is the tenant's reports.ReportService, for its Wialon session and event read."""
        self.service = service
        self.after_poll = lambda: None    # other slow reads to keep off the page requests
        self._lock = threading.Lock()
        self._thread = None
        self._known = {}                  # (vehicle, type, second) -> violation, for the day in _day
        self._day = None
        self._report = None
        self._status = {"state": "starting", "version": None, "updated_at": None, "total": 0, "error": None}

    def start(self):
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, name="live-violations", daemon=True)
            self._thread.start()

    def _run(self):
        failures = 0
        while True:
            try:
                self.poll()
                failures = 0
            except Exception as e:
                traceback.print_exc()
                failures += 1
                self._failed(e)
            try:
                self.after_poll()
            except Exception as e:
                print(f"[Live] {self.service.tenant_key}: {e}")
            time.sleep(min(MAX_BACKOFF_SEC, POLL_SEC * 2 ** failures))

    def _failed(self, error):
        print(f"[Live] {self.service.tenant_key}: poll failed: {error}")
        with self._lock:
            # the last good read stays on screen, and the page says it is no longer current
            self._status.update(state="error", error=UNREACHABLE)

    def poll(self):
        now = int(time.time())
        day = reports.day_start(now)
        try:
            drivers = self.service.driver_lookup() or {}
        except Exception:
            drivers = {}
        with self.service._session() as s:
            units = {u["id"]: u["nm"] for u in s.search("avl_unit", 1)}
            events = self.service._events(s, units, list(units), day, now, drivers)

        known = self._known if self._day == day else {}
        current, new = {}, []
        for v in events:
            key = (v["vehicle_id"], v["type"], v["time_unix"])
            if key in current:
                continue                  # Wialon's double-fired alerts are one violation, as in build_report
            if key in known:
                current[key] = known[key] # already located; the driver stays the one bound when it was first read
            else:
                current[key] = v
                new.append(key)
        if new:
            for key, v in zip(new, self.service.locate([current[k] for k in new])):
                current[key] = v

        version = reports._fingerprint([reports.day_name(day), len(units), sorted(current)])
        violations = sorted(current.values(), key=lambda v: v["time_unix"], reverse=True)
        with self._lock:
            self._known, self._day = current, day
            if version != self._status["version"]:
                self._report = {
                    "id": version[:12],
                    "label": LABEL,
                    "fleet_size": len(units),
                    "from_unix": day,
                    "to_unix": now,
                    "from": fv.fmt_time(day),
                    "to": fv.fmt_time(now),
                    "generated_at": fv.fmt_time(now),
                    "days": 1,
                    # report_version() in app.py keys a "live" report by its id, so an unchanged read is a 304
                    "archive": {"source": "live", "fleet_size": len(units), "version": version},
                    "violations": violations,
                }
            self._status.update(state="ready", version=version, updated_at=fv.fmt_time(now),
                                total=len(violations), error=None)

    def ready(self):
        with self._lock:
            return self._report is not None

    def problem(self):
        with self._lock:
            return self._status["error"] or WAITING

    def status(self):
        with self._lock:
            return dict(self._status)

    def report(self):
        """The newest read. Raises before the first one: an empty page would look like a clean fleet."""
        with self._lock:
            if self._report is None:
                raise NotReady(self._status["error"] or WAITING)
            return self._report
