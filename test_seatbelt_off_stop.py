"""
Tests for seatbelt_off_stop.py: Seatbelt Disconnected calculated from telemetry (drove with the belt
disconnected at 20 km/h or more for 5 minutes, then a real ignition switch-off at rest with it still
disconnected).

  python -m unittest test_seatbelt_off_stop -v
"""

import unittest

import fleet_violations as fv
import seatbelt_off_stop as so
import tenants

T0 = 1_764_525_000
OPEN, SHUT = 0, 1           # raw io_1 for a "Connected/Disconnected" sensor: 1 = fastened

BELT = fv.seatbelt_reader({7: False}, 7)
NO_SENSOR = fv.seatbelt_reader({}, 7)


def row(dt, speed=40, ign=1, belt=OPEN, lat=24.86, lon=67.0):
    return (T0 + dt, speed, ign, lat, lon, 123456, belt)


def drive(until, step=10, **kw):
    return [row(dt, **kw) for dt in range(0, until + 1, step)]


def park(at, belt=OPEN):
    """Pull up (speed 0, ignition on) and switch off at `at` for good (off readings for 10 minutes)."""
    return [row(at - 10, speed=0, belt=belt), row(at, speed=0, ign=0, belt=belt),
            row(at + 300, speed=0, ign=0, belt=belt), row(at + 600, speed=0, ign=0, belt=belt)]


def blip(at, speed=0):
    """A 2-second ignition-off blip while standing: off at `at`, on again at `at + 2`."""
    return [row(at, speed=speed, ign=0), row(at + 2, speed=speed)]


def fired(rows, belt=BELT):
    return [s["at"] - T0 for s in so.stops(sorted(rows), belt)]


class StopTests(unittest.TestCase):
    def test_five_minutes_unbelted_then_switched_off(self):
        self.assertEqual(fired(drive(400) + park(420)), [420])

    def test_needs_the_five_minutes_at_20_or_more(self):
        self.assertEqual(fired(drive(240) + park(260)), [])            # 4 minutes
        self.assertEqual(fired(drive(600, speed=15) + park(620)), [])  # slow all the way

    def test_belt_fastened_after_the_five_minutes_cancels_it(self):
        rows = drive(400) + [row(410, belt=SHUT), row(420, belt=SHUT)] + park(440, belt=SHUT)
        self.assertEqual(fired(rows), [])

    def test_fastened_and_unfastened_again_needs_a_new_five_minutes(self):
        rows = drive(400) + [row(410, belt=SHUT)] + [row(dt) for dt in range(420, 500, 10)] + park(520)
        self.assertEqual(fired(rows), [])

    def test_one_per_trip(self):
        self.assertEqual(fired(drive(1800) + park(1820)), [1820])

    def test_each_trip_on_its_own(self):
        second = [row(dt) for dt in range(2000, 2401, 10)] + park(2420)
        self.assertEqual(fired(drive(400) + park(420) + second), [420, 2420])

    def test_short_trip_after_a_long_one_does_not_inherit_it(self):
        second = [row(dt) for dt in range(2000, 2061, 10)] + park(2080)
        self.assertEqual(fired(drive(400) + park(420) + second), [420])

    def test_ignition_blips_while_standing_are_not_switch_offs(self):
        """CCD-462 on 2026-12-01: 1-3 s ignition-off readings while standing, then on again."""
        rows = drive(400) + [row(410, speed=0)] + blip(420) + blip(440) + [row(dt) for dt in range(450, 600, 10)]
        self.assertEqual(fired(rows), [])                           # never really switched off
        self.assertEqual(fired(rows + park(620)), [620])            # ...until the real one

    def test_blips_before_the_five_minutes_do_not_raise_it(self):
        rows = drive(120) + [row(125, speed=0)] + blip(130) + [row(dt) for dt in range(140, 260, 10)] + park(280)
        self.assertEqual(fired(rows), [])

    def test_off_for_under_two_minutes_is_a_blip(self):
        rows = drive(400) + [row(410, speed=0), row(420, speed=0, ign=0), row(530, speed=0)]
        self.assertEqual(fired(rows), [])

    def test_off_for_two_minutes_is_a_switch_off(self):
        rows = drive(400) + [row(410, speed=0), row(420, speed=0, ign=0), row(540, speed=0, ign=0), row(560, speed=0)]
        self.assertEqual(fired(rows), [420])

    def test_still_off_at_the_last_reading_counts(self):
        self.assertEqual(fired(drive(400) + [row(410, speed=0), row(420, speed=0, ign=0)]), [420])

    def test_switched_off_while_moving_is_not_at_rest(self):
        rows = drive(400) + [row(410, speed=30, ign=0), row(900, speed=0, ign=0)]
        self.assertEqual(fired(rows), [])

    def test_dropout_while_driving_is_not_a_switch_off(self):
        rows = []
        for k, dt in enumerate(range(0, 401, 30)):
            rows.append(row(dt, lat=24.86, lon=67.0 + k * 0.003))   # about 36 km/h
            if dt == 150:
                rows.append(row(151, speed=0, ign=0, lat=24.86, lon=67.0 + k * 0.003 + 0.0001))
        self.assertEqual(fired(rows + park(430)), [430])

    def test_missing_belt_value_keeps_the_last_one(self):
        rows = drive(400) + park(420)
        rows = [r[:6] + (None,) if i % 3 else r for i, r in enumerate(rows)]
        self.assertEqual(fired(rows), [420])

    def test_unit_without_sensor_never_fires(self):
        self.assertEqual(fired(drive(400) + park(420), NO_SENSOR), [])
        self.assertEqual(fired(drive(400) + park(420), None), [])


class SwitchOffTests(unittest.TestCase):
    def test_blips_and_real_offs(self):
        rows = [row(0), row(10, ign=0), row(12), row(20, ign=0), row(200, ign=0), row(260)]
        self.assertEqual(so.switch_offs(rows), [3])


class RecordTests(unittest.TestCase):
    def test_record_shape(self):
        [v] = so.violations(7, drive(400) + park(420), BELT, "KHI-123", "A Driver")
        self.assertEqual(v["type"], "SEAT_BELT_DISCONNECTED")
        self.assertEqual((v["time_unix"], v["id"]), (T0 + 420, f"SBD-7-{T0 + 420}"))
        self.assertEqual(v["source"], "telemetry")
        self.assertIn("for 5 min from", v["details"])


class WiringTests(unittest.TestCase):
    def test_wialon_disconnected_events_are_read_again(self):
        """Since 2026-12-03 the alert comes from Wialon and is only checked (seatbelt_conditions)."""
        self.assertEqual(tenants.UNILEVER.evt_name_to_type["Driver Seat Belt Disconnected"], so.TYPE)
        self.assertIn(so.TYPE, tenants.UNILEVER.type_keys)

    def test_nothing_calculated_from_telemetry(self):
        u, s = tenants.UNILEVER, tenants.SOS
        self.assertEqual(fv.calculated_rules(u.type_labels, u.seatbelt_sensor), [])
        self.assertEqual(fv.calculated_rules(s.type_labels, s.seatbelt_sensor), [])


if __name__ == "__main__":
    unittest.main()
