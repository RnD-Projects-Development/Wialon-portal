"""
Tests for auto_review.py: reading the rules, which violations they cover, and that a rule never
replaces a verdict already stored. Supabase is an in-memory stand-in.

  python -m unittest test_auto_review -v      (or: pytest test_auto_review.py)
"""

import json
import os
import tempfile
import threading
import unittest

import auto_review
import reports


def vio(vid, vtype, t, id_=None):
    return {"id": id_ or f"{vid}-{vtype}-{t}", "vehicle_id": vid, "type": vtype, "time_unix": t}


class FakeStore:
    """The reviews table: a dict, with add_auto_reviews skipping keys it already holds, as the
    insert-or-ignore in violation_store does."""

    def __init__(self, stored=None):
        self.stored = dict(stored or {})
        self.writes = 0

    def add_auto_reviews(self, decided):
        self.writes += 1
        for key, (verdict, _rule) in decided.items():
            self.stored.setdefault(key, verdict)


class FakeService:
    def __init__(self, store, memory, loaded=True):
        self.tenant_key = "unilever"
        self.store = store
        self._reviews = dict(memory)
        self._reviews_loaded = loaded
        self._reviews_lock = threading.Lock()
        self.reviews_version = 0

    note_auto_reviews = reports.ReportService.note_auto_reviews


class AutoReviewTests(unittest.TestCase):
    def setUp(self):
        self.fatigue = vio(1, "FATIGUE_DRIVING", 1000)
        self.fatigue_dup = vio(1, "FATIGUE_DRIVING", 1000, id_="dup")
        self.reviewed_false = vio(2, "FATIGUE_DRIVING", 2000)
        self.overspeed = vio(3, "OVERSPEED", 3000)
        self.batch = [self.fatigue, self.fatigue_dup, self.reviewed_false, self.overspeed]

    # ---- the rules as configured

    def test_configured_rules(self):
        rule_list = auto_review.rules("unilever")
        self.assertEqual([(r["type"], r.get("verdict") or r.get("check")) for r in rule_list],
                         [("FATIGUE_DRIVING", "GENUINE"), ("NIGHT_DRIVING", "GENUINE"), ("OVERSPEED_MOTORWAY", "GENUINE"), ("OVERSPEED", "road_limit"),
                          ("OVERSPEED_HIGHWAY", "road_limit"),
                          ("DELAY_DRIVER_SEAT_BELT", "seatbelt_conditions"),
                          ("SEAT_BELT_DISCONNECTED", "seatbelt_conditions")])
        self.assertEqual(auto_review.rules("sos"), [])

    def test_bad_rules_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rules.json")
            for rule in ({"name": "x", "type": "OVERSPEED", "verdict": "MAYBE"}, {"type": "OVERSPEED", "verdict": "FALSE"},
                         {"name": "x", "type": "OVERSPEED"}, {"name": "x", "type": "OVERSPEED", "check": "guess"}):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({"unilever": [rule]}, f)
                with self.assertRaises(ValueError):
                    auto_review.rules("unilever", path)
            self.assertEqual(auto_review.rules("unilever", os.path.join(d, "missing.json")), [])

    # ---- deciding

    def test_only_ruled_types_are_covered_and_duplicates_merge(self):
        night, motorway = vio(5, "NIGHT_DRIVING", 5000), vio(6, "OVERSPEED_MOTORWAY", 6000)
        highway = vio(7, "OVERSPEED_HIGHWAY", 7000)
        decided = auto_review.decide(auto_review.rules("unilever"), self.batch + [night, motorway, highway])
        self.assertEqual(decided, {
            (1, "FATIGUE_DRIVING", 1000): ("GENUINE", "fatigue-calculated-on-server"),
            (2, "FATIGUE_DRIVING", 2000): ("GENUINE", "fatigue-calculated-on-server"),
            (5, "NIGHT_DRIVING", 5000): ("GENUINE", "night-driving-genuine"),
            (6, "OVERSPEED_MOTORWAY", 6000): ("GENUINE", "overspeed-motorway-genuine"),
        })

    def test_seat_belt_alerts_take_the_check_verdict(self):
        def checked(vid, vtype, t, verdict):
            return dict(vio(vid, vtype, t), telemetry={"condition_check": {"verdict": verdict, "reason": "x"}})
        batch = [checked(8, "DELAY_DRIVER_SEAT_BELT", 8000, "GENUINE"),
                 checked(9, "DELAY_DRIVER_SEAT_BELT", 9000, "FALSE"),
                 checked(10, "SEAT_BELT_DISCONNECTED", 10000, "FALSE"),
                 checked(11, "SEAT_BELT_DISCONNECTED", 11000, None),          # undecided: left for a person
                 vio(12, "DELAY_DRIVER_SEAT_BELT", 12000)]                    # never checked
        decided = auto_review.decide(auto_review.rules("unilever"), batch)
        self.assertEqual(decided, {
            (8, "DELAY_DRIVER_SEAT_BELT", 8000): ("GENUINE", "delay-seatbelt-conditions"),
            (9, "DELAY_DRIVER_SEAT_BELT", 9000): ("FALSE", "delay-seatbelt-conditions"),
            (10, "SEAT_BELT_DISCONNECTED", 10000): ("FALSE", "seatbelt-disconnected-conditions"),
        })

    def test_first_matching_rule_wins(self):
        rule_list = [{"name": "a", "type": "OVERSPEED", "verdict": "FALSE"},
                     {"name": "b", "type": "OVERSPEED", "verdict": "GENUINE"}]
        self.assertEqual(auto_review.decide(rule_list, [self.overspeed]), {(3, "OVERSPEED", 3000): ("FALSE", "a")})

    # ---- applying

    def test_a_stored_verdict_is_never_replaced(self):
        person = {(2, "FATIGUE_DRIVING", 2000): "FALSE"}
        service = FakeService(FakeStore(person), person)
        covered = auto_review.apply(service, self.batch)
        self.assertEqual(covered, 2)
        self.assertEqual(service.store.stored, {(1, "FATIGUE_DRIVING", 1000): "GENUINE", (2, "FATIGUE_DRIVING", 2000): "FALSE"})
        self.assertEqual(service._reviews, service.store.stored)       # memory matches the table
        self.assertEqual(service.reviews_version, 1)

    def test_rebuilding_a_day_changes_nothing(self):
        service = FakeService(FakeStore(), {})
        auto_review.apply(service, self.batch)
        # a person changes the rule's verdict, then the nightly job rebuilds the day
        service.store.stored[(1, "FATIGUE_DRIVING", 1000)] = "FALSE"
        service._reviews[(1, "FATIGUE_DRIVING", 1000)] = "FALSE"
        version = service.reviews_version
        auto_review.apply(service, self.batch)
        self.assertEqual(service.store.stored[(1, "FATIGUE_DRIVING", 1000)], "FALSE")
        self.assertEqual(service._reviews[(1, "FATIGUE_DRIVING", 1000)], "FALSE")
        self.assertEqual(service.reviews_version, version)

    def test_memory_untouched_before_stored_verdicts_are_read(self):
        service = FakeService(FakeStore({(1, "FATIGUE_DRIVING", 1000): "FALSE"}), {}, loaded=False)
        auto_review.apply(service, self.batch)
        self.assertEqual(service._reviews, {})
        self.assertEqual(service.store.stored[(1, "FATIGUE_DRIVING", 1000)], "FALSE")

    def test_nothing_covered_writes_nothing(self):
        service = FakeService(FakeStore(), {})
        self.assertEqual(auto_review.apply(service, [self.overspeed]), 0)
        self.assertEqual(service.store.writes, 0)


if __name__ == "__main__":
    unittest.main()
