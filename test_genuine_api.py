"""
Tests for genuine_api.py: which violations count as genuine, the period rules, filters, paging and the
summary. The archive and the verdicts are an in-memory stand-in for ReportService, so nothing here
touches Supabase or Wialon.

  python -m unittest test_genuine_api -v      (or: pytest test_genuine_api.py)
"""

import unittest
from datetime import date, datetime

import fleet_violations as fv
import genuine_api
import reports
import tenants

TODAY = date(2026, 10, 24)


def ts(day, hh=12, mm=0, ss=0):
    return int(datetime.strptime(f"{day} {hh:02}:{mm:02}:{ss:02}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=fv.PKT).timestamp())


def vio(vid, vtype, t, id_=None, vehicle=None):
    return {"id": id_ or f"{vid}-{vtype}-{t}", "vehicle_id": vid, "vehicle": vehicle or f"V-{vid}", "type": vtype,
            "time_unix": t, "driver": "Driver", "speed_kmh": 90, "lat": 24.8, "lon": 67.0, "location": "Karachi"}


class FakeStore:
    def __init__(self, violations):
        self.violations = violations

    def load(self, first, last, types=None):
        return [v for v in self.violations if first <= reports.violation_store_day(v) <= last]


class FakeService:
    """The parts of reports.ReportService the API uses."""

    def __init__(self, violations, verdicts, archived, regions=None):
        self.store = FakeStore(violations)
        self._verdicts = verdicts
        self._archived = archived
        self._regions = regions or {}
        self.reviews_error = None
        self.archive_reads = 0

    def store_ready(self):
        return True

    def reviews(self):
        return self._verdicts

    def archived_days(self):
        return sorted(self._archived)

    def _from_archive(self, days):
        self.archive_reads += 1
        first, last = reports.day_name(days[0]), reports.day_name(days[-1])
        return self.store.load(first, last), {}

    def settle(self, violations):
        return violations, True

    def annotate(self, violations):
        for v in violations:
            v["verdict"] = self._verdicts.get((v["vehicle_id"], v["type"], v["time_unix"]))
            v["vehicle_region"] = self._regions.get(v["vehicle_id"], "Unassigned")
        return violations


def key(v):
    return (v["vehicle_id"], v["type"], v["time_unix"])


class GenuineApiTests(unittest.TestCase):
    def setUp(self):
        self.tenant = tenants.UNILEVER
        self.g1 = vio(1, "OVERSPEED", ts("2026-10-22", 9))
        self.g2 = vio(2, "FATIGUE_DRIVING", ts("2026-10-23", 15))
        self.f1 = vio(3, "OVERSPEED", ts("2026-10-23", 10))       # marked False
        self.p1 = vio(4, "NIGHT_DRIVING", ts("2026-10-23", 23))   # pending
        # Wialon's double-fired alert: two rows, one review
        self.dup = vio(1, "OVERSPEED", self.g1["time_unix"], id_="dup-row")
        self.all = [self.g1, self.g2, self.f1, self.p1, self.dup]
        self.verdicts = {key(self.g1): "GENUINE", key(self.g2): "GENUINE", key(self.f1): "FALSE"}
        self.archived = {"2026-10-22", "2026-10-23"}
        self.service = FakeService(self.all, self.verdicts, self.archived,
                                   regions={1: "Karachi", 2: "Lahore", 3: "Karachi", 4: "Karachi"})

    def payload(self, **args):
        return genuine_api.list_payload(self.service, self.tenant, args, today=TODAY)

    # ---- what counts as genuine

    def test_only_genuine_newest_first_and_duplicates_merged(self):
        out = self.payload(**{"from": "2026-10-22", "to": "2026-10-23"})
        self.assertEqual([(v["vehicle_id"], v["type"]) for v in out["violations"]],
                         [(2, "FATIGUE_DRIVING"), (1, "OVERSPEED")])
        self.assertEqual(out["total"], 2)
        self.assertTrue(all(v["verdict"] == "GENUINE" for v in out["violations"]))
        self.assertEqual(out["days_not_archived"], [])

    def test_violation_fields(self):
        v = self.payload(**{"from": "2026-10-23", "to": "2026-10-23"})["violations"][0]
        self.assertEqual(v["type_label"], "Fatigue Driving")
        self.assertEqual(v["day"], "2026-10-23")
        self.assertEqual(v["time"], "2026-10-23 15:00:00")
        self.assertEqual(v["region"], "Lahore")
        self.assertEqual(list(v), genuine_api.FIELDS)

    def test_shared_archive_is_not_written_to(self):
        self.payload(**{"from": "2026-10-22", "to": "2026-10-23"})
        self.assertNotIn("verdict", self.g1)
        self.assertNotIn("vehicle_region", self.g1)

    # ---- the period

    def test_default_period_is_last_seven_finished_days(self):
        out = self.payload()
        self.assertEqual((out["from"], out["to"]), ("2026-10-17", "2026-10-23"))
        self.assertEqual(out["days_not_archived"],
                         ["2026-10-17", "2026-10-18", "2026-10-19", "2026-10-20", "2026-10-21"])
        self.assertEqual(out["total"], 2)

    def test_days_not_archived_are_listed_not_calculated(self):
        out = self.payload(**{"from": "2026-10-21", "to": "2026-10-23"})
        self.assertEqual(out["days_not_archived"], ["2026-10-21"])
        self.assertEqual(self.service.archive_reads, 0)   # read straight from the store, whole days only
        self.assertEqual(out["total"], 2)

    def test_fully_archived_period_uses_the_cached_read(self):
        self.payload(**{"from": "2026-10-22", "to": "2026-10-23"})
        self.assertEqual(self.service.archive_reads, 1)

    def test_period_errors(self):
        for args, status in [({"from": "2026-10-23", "to": "2026-10-22"}, 400),
                             ({"to": "2026-10-24"}, 400),                      # today is not finished
                             ({"from": "23-10-2026"}, 400),
                             ({"from": "2026-07-01", "to": "2026-10-23"}, 400)]:   # longer than the archive
            with self.assertRaises(genuine_api.ApiError) as e:
                self.payload(**args)
            self.assertEqual(e.exception.status, status, args)

    # ---- filters

    def test_filters(self):
        days = {"from": "2026-10-22", "to": "2026-10-23"}
        self.assertEqual(self.payload(**days, type="overspeed")["total"], 1)
        self.assertEqual(self.payload(**days, type="OVERSPEED,FATIGUE_DRIVING")["total"], 2)
        self.assertEqual(self.payload(**days, vehicle_id="2")["violations"][0]["vehicle_id"], 2)
        self.assertEqual(self.payload(**days, region="karachi")["total"], 1)
        with self.assertRaises(genuine_api.ApiError):
            self.payload(**days, type="SPEEDING")
        with self.assertRaises(genuine_api.ApiError):
            self.payload(**days, vehicle_id="abc")

    # ---- paging

    def test_cursor_pages_without_gaps_or_repeats(self):
        many = [vio(10 + i, "OVERSPEED", ts("2026-10-23", 8, i)) for i in range(7)]
        same_second = [vio(30, "OVERSPEED", ts("2026-10-23", 7)), vio(31, "OVERSPEED", ts("2026-10-23", 7))]
        for v in many + same_second:
            self.service.store.violations.append(v)
            self.verdicts[key(v)] = "GENUINE"
        days = {"from": "2026-10-22", "to": "2026-10-23"}
        expected = [v["id"] for v in self.payload(**days, limit="500")["violations"]]
        seen, cursor = [], None
        while True:
            out = self.payload(**days, limit="3", **({"cursor": cursor} if cursor else {}))
            seen += [v["id"] for v in out["violations"]]
            cursor = out["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen, expected)
        self.assertEqual(len(seen), 11)

    def test_bad_limit_and_cursor(self):
        for args in ({"limit": "0"}, {"limit": "501"}, {"limit": "ten"}, {"cursor": "nope"}):
            with self.assertRaises(genuine_api.ApiError):
                self.payload(**{"from": "2026-10-22", "to": "2026-10-23"}, **args)

    # ---- summary and single violation

    def test_summary(self):
        out = genuine_api.summary_payload(self.service, self.tenant, {"from": "2026-10-22", "to": "2026-10-23"}, today=TODAY)
        self.assertEqual(out["total"], 2)
        self.assertEqual({e["type"]: e["count"] for e in out["by_type"]}, {"OVERSPEED": 1, "FATIGUE_DRIVING": 1})
        self.assertEqual([e["day"] for e in out["by_day"]], ["2026-10-22", "2026-10-23"])
        self.assertEqual({e["region"]: e["count"] for e in out["by_region"]}, {"Karachi": 1, "Lahore": 1})

    def test_one(self):
        v = genuine_api.one_payload(self.service, self.tenant, 2, "fatigue_driving", self.g2["time_unix"], today=TODAY)
        self.assertEqual(v["vehicle_id"], 2)
        for args in ((3, "OVERSPEED", self.f1["time_unix"]),          # marked False
                     (4, "NIGHT_DRIVING", self.p1["time_unix"]),      # pending
                     (1, "OVERSPEED", ts("2026-10-21")),              # day not archived
                     (1, "OVERSPEED", ts("2026-08-01"))):             # outside the window
            with self.assertRaises(genuine_api.ApiError) as e:
                genuine_api.one_payload(self.service, self.tenant, *args, today=TODAY)
            self.assertEqual(e.exception.status, 404, args)

    def test_unreadable_verdicts_are_an_error_not_an_empty_list(self):
        self.service.reviews_error = "permission denied"
        with self.assertRaises(genuine_api.ApiError) as e:
            self.payload(**{"from": "2026-10-22", "to": "2026-10-23"})
        self.assertEqual(e.exception.status, 503)


if __name__ == "__main__":
    unittest.main()
