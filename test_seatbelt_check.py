"""
Tests for seatbelt_check.py: the hour after a Seatbelt On - Ignition Off alert.

  python -m unittest test_seatbelt_check -v
"""

import unittest

import seatbelt_check as sc

AT = 1_000_000
NOW = AT + 10 * 3600   # long after the hour


def row(dt, ign="OFF", belt="Connected", speed=0):
    return {"time_unix": AT + dt, "ignition": ign, "seatbelt": belt, "speed": speed}


def parked_hour(*extra):
    """Driving up to the switch-off 5 min before the alert, then parked with 30-min heartbeats."""
    rows = [row(-1800, "ON", speed=40), row(-600, "ON", speed=20), row(-300, "ON"), row(-290),
            row(0), row(1800), row(3600), row(5400)]
    return sorted(rows + list(extra), key=lambda r: r["time_unix"])


class SeatbeltCheckTests(unittest.TestCase):
    def test_parked_hour_is_genuine(self):
        r = sc.check(parked_hour(), AT, NOW)
        self.assertEqual(r["verdict"], sc.GENUINE)
        self.assertEqual(r["last_ignition_on"], AT - 300)
        self.assertEqual(r["blips"], [])

    def test_stream_starts_at_last_ignition_on(self):
        rows, start = sc.trim(parked_hour(), AT)
        self.assertEqual(start, AT - 300)
        self.assertEqual(rows[0]["time_unix"], AT - 300)

    def test_short_still_blip_is_ignored(self):
        r = sc.check(parked_hour(row(2000, "ON"), row(2060, "ON")), AT, NOW)   # 2000 -> off again at 3600
        self.assertEqual(r["verdict"], sc.UNDECIDED)       # the run only ends at the next reading, 1600 s later
        r = sc.check(parked_hour(row(2000, "ON"), row(2060, "ON"), row(2100)), AT, NOW)
        self.assertEqual(r["verdict"], sc.GENUINE)
        self.assertEqual(r["blips"], [AT + 2000, AT + 2060])
        self.assertIn("2 short ignition-on readings ignored", r["reason"])

    def test_blip_with_movement_counts(self):
        r = sc.check(parked_hour(row(2000, "ON", speed=12), row(2100)), AT, NOW)
        self.assertEqual(r["verdict"], sc.UNDECIDED)
        self.assertIn("ignition came on", r["reason"])

    def test_ignition_back_on_is_undecided(self):
        rows = [r for r in parked_hour() if r["time_unix"] < AT + 3000] + [row(3000, "ON", speed=30), row(3600, "ON", speed=50)]
        self.assertEqual(sc.check(rows, AT, NOW)["verdict"], sc.UNDECIDED)

    def test_belt_unfastened_is_undecided(self):
        rows = [dict(r, seatbelt="Disconnected") if r["time_unix"] == AT + 1800 else r for r in parked_hour()]
        r = sc.check(rows, AT, NOW)
        self.assertEqual(r["verdict"], sc.UNDECIDED)
        self.assertIn("unfastened", r["reason"])

    def test_readings_stopping_early_is_undecided(self):
        rows = [r for r in parked_hour() if r["time_unix"] <= AT + 1800]
        self.assertIn("stop before", sc.check(rows, AT, NOW)["reason"])

    def test_quiet_tracker_covered_by_next_reading(self):
        # nothing between 30 and 60 min, but the reading at 80 min still shows it parked
        rows = [r for r in parked_hour() if r["time_unix"] not in (AT + 3600, AT + 5400)] + [row(4800)]
        self.assertEqual(sc.check(rows, AT, NOW)["verdict"], sc.GENUINE)

    def test_hour_not_over_yet(self):
        self.assertIn("not passed", sc.check(parked_hour(), AT, AT + 1800)["reason"])

    def test_alert_while_driving(self):
        rows = [row(-60, "ON", speed=50), row(0, "ON", speed=48), row(1800, "ON", speed=60), row(3600, "ON", speed=55)]
        self.assertEqual(sc.check(rows, AT, NOW)["verdict"], sc.UNDECIDED)

    def test_running_on_at_the_end_is_not_a_blip(self):
        self.assertEqual(sc.blips([row(0), row(100, "ON")]), set())


if __name__ == "__main__":
    unittest.main()
