"""
Tests for live_violations.py: what one poll holds, that an unchanged read keeps its version, and what the
pages get when Wialon cannot be read. Wialon is an in-memory stand-in.

  python -m unittest test_live_violations -v      (or: pytest test_live_violations.py)
"""

import contextlib
import time
import unittest
from unittest import mock

import fleet_violations as fv
import live_violations
import reports
import tenants


class FakeSession:
    def __init__(self, service):
        self.service = service

    def search(self, items_type, flags):
        return [{"id": uid, "nm": name} for uid, name in self.service.units.items()]


class FakeService:
    """A ReportService as far as the feed uses it."""
    tenant_key = "sos"

    def __init__(self):
        self.units = {1: "AAA-1", 2: "BBB-2"}
        self.events = []
        self.fail = None
        self.located = []
        self.driver_lookup = lambda: {1: "Driver One"}

    @contextlib.contextmanager
    def _session(self):
        if self.fail:
            raise self.fail
        yield FakeSession(self)

    def _events(self, s, units, unit_ids, time_from, time_to, drivers):
        self.window = (time_from, time_to)
        return [dict(e) for e in self.events]

    def locate(self, violations):
        self.located.append(len(violations))
        return [{**v, "location": f"place {v['time_unix']}"} for v in violations]


def event(uid, vtype, t):
    return {"vehicle_id": uid, "type": vtype, "time_unix": t, "driver": "Driver One"}


class LiveFeedTest(unittest.TestCase):
    def setUp(self):
        self.service = FakeService()
        self.feed = live_violations.LiveFeed(self.service)
        self.t = reports.day_start(int(time.time())) + 60

    def test_no_report_before_the_first_read(self):
        # an empty page would read as a fleet with no violations
        self.assertFalse(self.feed.ready())
        with self.assertRaises(RuntimeError):
            self.feed.report()

    def test_a_poll_reads_today_and_holds_it(self):
        self.service.events = [event(1, "PANIC", self.t), event(2, "DRIVER_DOOR", self.t + 5)]
        self.feed.poll()
        rep = self.feed.report()
        self.assertEqual(self.service.window[0], reports.day_start(int(time.time())))
        self.assertEqual([v["time_unix"] for v in rep["violations"]], [self.t + 5, self.t])
        self.assertEqual(rep["fleet_size"], 2)
        self.assertEqual(rep["archive"]["source"], "live")
        self.assertEqual(self.feed.status()["state"], "ready")
        self.assertEqual(self.feed.status()["total"], 2)

    def test_double_fired_alert_counts_once(self):
        self.service.events = [event(1, "PANIC", self.t), event(1, "PANIC", self.t)]
        self.feed.poll()
        self.assertEqual(len(self.feed.report()["violations"]), 1)

    def test_unchanged_read_keeps_the_same_report(self):
        self.service.events = [event(1, "PANIC", self.t)]
        self.feed.poll()
        first, version = self.feed.report(), self.feed.status()["version"]
        self.feed.poll()
        self.assertIs(self.feed.report(), first)
        self.assertEqual(self.feed.status()["version"], version)

    def test_new_violation_changes_the_version_and_only_it_is_located(self):
        self.service.events = [event(1, "PANIC", self.t)]
        self.feed.poll()
        version = self.feed.status()["version"]
        self.service.events.append(event(2, "VAULT_DOOR", self.t + 9))
        self.feed.poll()
        self.assertNotEqual(self.feed.status()["version"], version)
        self.assertEqual(self.service.located, [1, 1])
        self.assertTrue(all(v["location"] for v in self.feed.report()["violations"]))

    def test_new_day_starts_empty(self):
        self.service.events = [event(1, "PANIC", self.t)]
        self.feed.poll()
        yesterday = self.feed.status()["version"]
        self.service.events = []
        with mock.patch.object(live_violations.reports, "day_start", return_value=self.t + 86400):
            self.feed.poll()
        self.assertEqual(self.feed.report()["violations"], [])
        self.assertNotEqual(self.feed.status()["version"], yesterday)

    def test_failed_read_keeps_the_last_report_and_says_so(self):
        self.service.events = [event(1, "PANIC", self.t)]
        self.feed.poll()
        self.service.fail = RuntimeError("secret detail about the token")
        with self.assertRaises(RuntimeError):
            self.feed.poll()
        self.feed._failed(self.service.fail)
        self.assertEqual(len(self.feed.report()["violations"]), 1)
        status = self.feed.status()
        self.assertEqual(status["state"], "error")
        # the page says Wialon could not be read; the reason is for the server's log
        self.assertNotIn("token", status["error"])

    def test_failure_before_any_read_gives_no_report(self):
        self.feed._failed(RuntimeError("refused"))
        self.assertFalse(self.feed.ready())
        self.assertEqual(self.feed.problem(), live_violations.UNREACHABLE)


class SosTenantTest(unittest.TestCase):
    def test_sos_is_live_only_without_fatigue(self):
        self.assertTrue(tenants.SOS.live_only)
        self.assertNotIn("FATIGUE_DRIVING", tenants.SOS.type_keys)

    def test_sos_shows_only_the_alerts_asked_for(self):
        self.assertEqual(tenants.SOS.type_keys, ["NIGHT_DRIVING", "OVERSPEED", "OVERSPEED_HIGHWAY", "OVERSPEED_MOTORWAY",
                                                 "DRIVER_DOOR", "VAULT_DOOR", "PANIC"])

    def test_unilever_is_unchanged(self):
        self.assertFalse(tenants.UNILEVER.live_only)
        self.assertIn("FATIGUE_DRIVING", tenants.UNILEVER.type_keys)
        self.assertEqual(tenants.UNILEVER.type_keys, [t["key"] for t in fv.VIOLATION_TYPES])


if __name__ == "__main__":
    unittest.main()
