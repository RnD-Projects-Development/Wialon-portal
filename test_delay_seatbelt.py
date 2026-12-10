"""
Tests for delay_seatbelt.py: Delay Driver Seat Belt calculated from telemetry (ignition on, belt
disconnected and 20 km/h or more, together for 5 minutes).

  python -m unittest test_delay_seatbelt -v
"""

import unittest

import delay_seatbelt as ds
import fleet_violations as fv
import tenants

T0 = 1_764_525_000          # an arbitrary epoch second
OPEN, SHUT = 0, 1           # raw io_1 for a "Connected/Disconnected" sensor: 1 = fastened

BELT = fv.seatbelt_reader({7: False}, 7)          # unit 7 has a normal sensor
NO_SENSOR = fv.seatbelt_reader({}, 7)             # unit 7 has none


def row(dt, speed=40, ign=1, belt=OPEN, lat=24.86, lon=67.0):
    return (T0 + dt, speed, ign, lat, lon, 123456, belt)


def every(seconds, until, **kw):
    """A reading every `seconds` from 0 to `until` inclusive."""
    return [row(dt, **kw) for dt in range(0, until + 1, seconds)]


def fired(rows, belt=BELT):
    return [s["at"] - T0 for s in ds.stretches(rows, belt)]


class StretchTests(unittest.TestCase):
    def test_fires_once_the_five_minutes_are_reached(self):
        self.assertEqual(fired(every(30, 600)), [300])

    def test_fires_at_the_first_reading_past_five_minutes(self):
        rows = [row(0), row(100), row(200), row(290), row(350), row(400)]
        self.assertEqual(fired(rows), [350])

    def test_not_before_five_minutes(self):
        self.assertEqual(fired(every(30, 290)), [])

    def test_one_violation_per_unbroken_stretch(self):
        self.assertEqual(fired(every(30, 3600)), [300])

    def test_screenshot_case_is_not_a_violation(self):
        """The row Wialon flagged: 30 km/h 40 s into the drive, speed back under 20 straight after."""
        speeds = [(0, 11), (4, 11), (9, 18), (13, 14), (14, 11), (16, 21), (25, 30), (34, 19), (66, 20),
                  (90, 14), (150, 0), (210, 0)]       # from 22:53:00; parked at 22:55:30
        self.assertEqual(fired([row(dt, speed=s) for dt, s in speeds]), [])

    def test_one_slow_reading_does_not_restart_the_timer(self):
        rows = every(30, 240) + [row(270, speed=19)] + [row(dt) for dt in range(300, 901, 30)]
        self.assertEqual(fired(rows), [300])

    def test_a_few_seconds_slow_does_not_restart_the_timer(self):
        rows = (every(10, 120) + [row(125, speed=15), row(130, speed=8), row(140, speed=12)]
                + [row(dt) for dt in range(150, 601, 10)])      # slow from 125, back at 150: 25 s
        self.assertEqual(fired(rows), [300])

    def test_several_short_dips_do_not_restart_the_timer(self):
        rows = every(10, 600)
        rows = [row(r[0] - T0, speed=12) if (r[0] - T0) in (60, 70, 200, 210, 250) else r for r in rows]
        self.assertEqual(fired(rows), [300])

    def test_slow_for_longer_restarts_the_timer(self):
        rows = (every(10, 120) + [row(dt, speed=10) for dt in range(130, 171, 10)]   # 130-170 slow
                + [row(dt) for dt in range(180, 901, 10)])                          # 50 s > 30 s
        self.assertEqual(fired(rows), [480])      # timed again from 180

    def test_a_dip_does_not_start_a_stretch(self):
        rows = [row(0, speed=10)] + [row(dt) for dt in range(30, 700, 30)]
        self.assertEqual(fired(rows), [330])

    def test_speed_under_20_at_the_start_and_end_of_a_drive(self):
        """Pulling away and parking: slow readings outside a stretch never count toward it."""
        rows = every(10, 200, speed=10) + [row(dt) for dt in range(210, 400, 10)]
        self.assertEqual(fired(rows), [])

    def test_exactly_20_counts(self):
        self.assertEqual(fired(every(30, 600, speed=20)), [300])

    def test_belt_connected_restarts_the_timer(self):
        rows = every(30, 240) + [row(270, belt=SHUT)] + [row(dt) for dt in range(300, 901, 30)]
        self.assertEqual(fired(rows), [600])      # 300 + 5 min

    def test_ignition_off_restarts_the_timer(self):
        rows = every(30, 240) + [row(270, ign=0, speed=0)] + [row(dt) for dt in range(300, 901, 30)]
        self.assertEqual(fired(rows), [600])

    def test_two_stretches_two_violations(self):
        rows = every(30, 330) + [row(360, belt=SHUT)] + [row(dt) for dt in range(390, 1000, 30)]
        self.assertEqual(fired(rows), [300, 690])

    def test_belt_fastened_never_fires(self):
        self.assertEqual(fired(every(30, 1800, belt=SHUT)), [])

    def test_missing_belt_value_keeps_the_last_one(self):
        rows = every(30, 600)
        rows = [r if i % 2 == 0 else r[:6] + (None,) for i, r in enumerate(rows)]
        self.assertEqual(fired(rows), [300])

    def test_no_belt_value_at_all_never_fires(self):
        self.assertEqual(fired(every(30, 900, belt=None)), [])

    def test_unit_without_sensor_never_fires(self):
        self.assertEqual(fired(every(30, 900), NO_SENSOR), [])
        self.assertEqual(fired(every(30, 900), None), [])

    def test_inverted_sensor(self):
        inverted = fv.seatbelt_reader({7: True}, 7)       # "Disconnected/Connected": 1 = open
        self.assertEqual(fired(every(30, 600, belt=1), inverted), [300])
        self.assertEqual(fired(every(30, 600, belt=0), inverted), [])

    def test_a_long_gap_breaks_the_stretch(self):
        rows = [row(0), row(60), row(241)] + [row(dt) for dt in range(300, 700, 30)]   # 181 s with no reading
        self.assertEqual(fired(rows), [570])      # timed again from 241: the first reading past 541

    def test_tracker_ignition_dropout_does_not_break_the_stretch(self):
        """A 2-second ignition-off, speed-0 reading the vehicle drove straight through (moving ~40 km/h
        across it) is a tracker error, as everywhere else in the portal."""
        rows = []
        for k, dt in enumerate(range(0, 601, 30)):
            rows.append(row(dt, lat=24.86, lon=67.0 + k * 0.003))   # ~300 m per 30 s, about 36 km/h
            if dt == 150:
                rows.append(row(151, speed=0, ign=0, lat=24.86, lon=67.0 + k * 0.003 + 0.0001))
        self.assertEqual(fired(rows), [300])


class RecordTests(unittest.TestCase):
    def test_record_shape(self):
        [v] = ds.violations(7, every(30, 600), BELT, "KHI-123", "A Driver")
        self.assertEqual(v["type"], "DELAY_DRIVER_SEAT_BELT")
        self.assertEqual(v["time_unix"], T0 + 300)
        self.assertEqual(v["id"], f"DSB-7-{T0 + 300}")
        self.assertEqual(v["source"], "telemetry")
        self.assertEqual(v["speed_kmh"], 40)
        self.assertEqual((v["vehicle"], v["vehicle_id"], v["driver"]), ("KHI-123", 7, "A Driver"))
        self.assertIn("5 min 00 s", v["details"])

    def test_record_has_every_archived_column(self):
        import violation_store
        [v] = ds.violations(7, every(30, 600), BELT, "KHI-123", "A Driver")
        row = violation_store.to_row(dict(v, telemetry=None))
        self.assertEqual(row["type"], "DELAY_DRIVER_SEAT_BELT")


class WiringTests(unittest.TestCase):
    def test_wialon_delay_events_are_read_again(self):
        """Since 2026-12-03 the alert comes from Wialon and is only checked (seatbelt_conditions)."""
        self.assertEqual(fv.EVT_NAME_TO_TYPE["Delay Driver Seat Belt"], ds.TYPE)
        self.assertEqual(tenants.UNILEVER.evt_name_to_type["Delay Driver Seat Belt"], ds.TYPE)
        self.assertNotIn(ds.TYPE, fv.CALCULATED_TYPES)

    def test_enabled_for_unilever_only(self):
        u, s = tenants.UNILEVER, tenants.SOS
        self.assertTrue(ds.enabled(u.type_labels, u.seatbelt_sensor))
        self.assertFalse(ds.enabled(s.type_labels, s.seatbelt_sensor))


class ReportServiceTests(unittest.TestCase):
    """The archive's calculation (reports.ReportService._fatigue) no longer raises it from telemetry."""

    def service(self, rows_by_unit):
        import reports
        svc = reports.ReportService.__new__(reports.ReportService)   # no Wialon login
        svc.type_labels = tenants.UNILEVER.type_labels
        svc.seatbelt_sensor = tenants.UNILEVER.seatbelt_sensor
        svc.config_path = tenants.UNILEVER.config_path
        svc._telemetry = lambda unit_ids, time_from, time_to: rows_by_unit
        svc._belt = lambda uid: BELT
        return svc

    def test_not_raised_from_telemetry(self):
        svc = self.service({7: every(30, 1200)})
        got, messages = svc._fatigue([7], {7: "KHI-123"}, {7: "A Driver"}, T0, T0 + 3600)
        self.assertEqual([v for v in got if v["type"] == ds.TYPE], [])
        self.assertEqual(messages, 41)

    def test_archive_recalculates_for_the_check(self):
        import reports
        import seatbelt_conditions
        limits = reports.ReportService.current_limits(self.service({}))
        self.assertEqual(limits["seatbelt_conditions"], seatbelt_conditions.VERSION)
        self.assertNotIn("delay_seatbelt", limits)


if __name__ == "__main__":
    unittest.main()
