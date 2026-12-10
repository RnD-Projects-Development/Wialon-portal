"""
Tests for seatbelt_conditions.py: Wialon's seat belt alerts checked against the telemetry.

  python -m unittest test_seatbelt_conditions -v
"""

import unittest

import fleet_violations as fv
import seatbelt_conditions as sc
import tenants

T0 = 1_764_525_000
OPEN, SHUT = 0, 1           # raw io_1 for a "Connected/Disconnected" sensor: 1 = fastened

BELT = fv.seatbelt_reader({7: False}, 7)
NO_SENSOR = fv.seatbelt_reader({}, 7)


def row(dt, speed=40, ign=1, belt=OPEN):
    return (T0 + dt, speed, ign, 24.86, 67.0, 123456, belt)


def drive(start, until, step=10, **kw):
    return [row(dt, **kw) for dt in range(start, until + 1, step)]


def park(at, belt=OPEN):
    """Pull up and switch off at `at` for good."""
    return [row(at - 10, speed=0, belt=belt), row(at, speed=0, ign=0, belt=belt),
            row(at + 300, speed=0, ign=0, belt=belt), row(at + 600, speed=0, ign=0, belt=belt)]


def delay(rows, at, belt=BELT):
    return sc.check({"type": sc.DELAY, "time_unix": T0 + at}, sorted(rows), belt)


def disconnected(rows, at, belt=BELT):
    return sc.check({"type": sc.DISCONNECTED, "time_unix": T0 + at}, sorted(rows), belt)


class DelayTests(unittest.TestCase):
    def test_genuine_inside_a_five_minute_stretch(self):
        rows = drive(0, 600) + park(620)
        self.assertEqual(delay(rows, 40)["verdict"], "GENUINE")      # Wialon fires early in the stretch
        self.assertEqual(delay(rows, 400)["verdict"], "GENUINE")

    def test_false_when_the_stretch_is_short(self):
        rows = drive(0, 200) + drive(210, 600, belt=SHUT) + park(620, belt=SHUT)
        got = delay(rows, 40)
        self.assertEqual(got["verdict"], "FALSE")
        self.assertIn("under 5 min", got["reason"])

    def test_false_when_too_slow(self):
        rows = drive(0, 600, speed=15) + park(620)
        got = delay(rows, 100)
        self.assertEqual(got["verdict"], "FALSE")
        self.assertIn("under 20 km/h", got["reason"])

    def test_false_when_belt_connected(self):
        rows = drive(0, 600, belt=SHUT) + park(620, belt=SHUT)
        self.assertEqual(delay(rows, 100)["verdict"], "FALSE")

    def test_undecided_while_the_stretch_is_still_going(self):
        self.assertIsNone(delay(drive(0, 200), 40)["verdict"])

    def test_undecided_without_sensor_or_telemetry(self):
        self.assertIsNone(delay(drive(0, 600), 40, NO_SENSOR)["verdict"])
        self.assertIsNone(delay(drive(0, 600), 40, None)["verdict"])
        self.assertIsNone(delay(drive(0, 600), 5000)["verdict"])     # nothing near the alert

    def test_result_carries_the_version(self):
        self.assertEqual(delay(drive(0, 600) + park(620), 40)["version"], sc.VERSION)


class DisconnectedTests(unittest.TestCase):
    """Wialon's rule fires at the ignition switch-off, so the alerts here are at the switch-off."""

    def test_genuine_when_the_trip_meets_the_rule(self):
        rows = drive(0, 300, belt=SHUT) + drive(310, 800) + park(820)
        got = disconnected(rows, 830)                # Wialon's alert a few seconds after the switch-off
        self.assertEqual(got["verdict"], "GENUINE")
        self.assertIn("switched off at rest", got["reason"])

    def test_alert_belongs_to_its_own_switch_off_not_the_next(self):
        rows = drive(0, 120) + park(140) + drive(1000, 1600) + park(1620)
        self.assertEqual(disconnected(rows, 150)["verdict"], "FALSE")     # short first trip
        self.assertEqual(disconnected(rows, 1630)["verdict"], "GENUINE")

    def test_false_when_belt_connected_at_the_switch_off(self):
        rows = drive(0, 600) + drive(610, 800, belt=SHUT) + park(820, belt=SHUT)
        got = disconnected(rows, 830)
        self.assertEqual(got["verdict"], "FALSE")
        self.assertIn("belt Connected", got["reason"])

    def test_false_when_switched_off_without_the_drive(self):
        rows = drive(0, 120) + park(140)
        got = disconnected(rows, 140)
        self.assertEqual(got["verdict"], "FALSE")
        self.assertIn("no 5 min", got["reason"])

    def test_false_when_no_switch_off_at_the_alert(self):
        got = disconnected(drive(0, 1800), 900)
        self.assertEqual(got["verdict"], "FALSE")
        self.assertIn("no ignition switch-off", got["reason"])

    def test_undecided_when_the_telemetry_ends_at_the_alert(self):
        self.assertIsNone(disconnected(drive(0, 900), 900)["verdict"])

    def test_other_types_are_not_checked(self):
        self.assertIsNone(sc.check({"type": "OVERSPEED", "time_unix": T0}, drive(0, 600), BELT))


class ArchiveTests(unittest.TestCase):
    """reports.ReportService checks the alerts it read from Wialon and stores the result."""

    def service(self, rows_by_unit):
        import reports
        svc = reports.ReportService.__new__(reports.ReportService)
        svc.type_labels = tenants.UNILEVER.type_labels
        svc.seatbelt_sensor = tenants.UNILEVER.seatbelt_sensor
        svc.config_path = tenants.UNILEVER.config_path
        svc._telemetry = lambda unit_ids, time_from, time_to: rows_by_unit
        svc._belt = lambda uid: BELT
        return svc

    def test_alerts_get_their_check(self):
        svc = self.service({7: sorted(drive(0, 600) + park(620))})
        alerts = [{"type": sc.DELAY, "vehicle_id": 7, "time_unix": T0 + 40},
                  {"type": sc.DISCONNECTED, "vehicle_id": 7, "time_unix": T0 + 625}]
        svc._fatigue([7], {7: "KHI-123"}, {}, T0, T0 + 3600, alerts)
        self.assertEqual(sc.result(alerts[0])["verdict"], "GENUINE")
        self.assertEqual(sc.result(alerts[1])["verdict"], "GENUINE")
        self.assertEqual(alerts[0]["telemetry"]["seatbelt"], "Disconnected")

    def test_on_for_unilever_only(self):
        u, s = tenants.UNILEVER, tenants.SOS
        self.assertTrue(sc.enabled(u.type_labels, u.seatbelt_sensor))
        self.assertFalse(sc.enabled(s.type_labels, s.seatbelt_sensor))


if __name__ == "__main__":
    unittest.main()
