"""
Tests for FFC (ffc/): fatigue verified against packets, reporting status, report periods, the Excel file, and
the vehicle users' reports and alerts. No network and no database.

  python -m unittest test_ffc -v
"""

import io
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import openpyxl

from ffc import db as dbm
from ffc import emailer, report, user_alerts
from ffc import trakker_archive as ta

DAY = "2026-12-20"
T = datetime.fromisoformat


def packet(when, speed=60, ignition="true"):
    return {"time": when.strftime(ta.PACKET_TIME_FORMAT), "speed": str(speed),
            "other": f"<info><ignition>{ignition}</ignition></info>"}


def drive(start, minutes, step=1, **kw):
    start = T(start)
    return [packet(start + timedelta(minutes=m), **kw) for m in range(0, minutes + 1, step)]


def alert(when, minutes=121, device=1, name="AAA-1"):
    return {"device_id": device, "device_name": name, "type": "move_duration", "time": T(when).strftime("%d-%m-%Y %I:%M:%S %p"),
            "message": f"Move duration longer than ({minutes} minutes)", "speed": 60, "latitude": 30.0, "longitude": 70.0}


def never():
    raise AssertionError("the day before was read for nothing")


def check(alerts, packets, before=(), alerts_before=(), day=DAY):
    return ta.check_fatigue(alerts, ta.moving_times(packets), day, lambda: ta.moving_times(before), lambda: list(alerts_before))


class Fatigue(unittest.TestCase):
    def test_a_silent_gap_is_not_driving(self):
        packets = drive("2026-12-20T02:00", 5) + drive("2026-12-20T15:00", 20)
        self.assertEqual(ta.check_fatigue([alert("2026-12-20T15:10", 790)], ta.moving_times(packets), DAY, never, never), [])

    def test_parked_with_gps_drift(self):
        self.assertEqual(check([alert("2026-12-20T20:00", 780)], drive("2026-12-20T10:00", 600, speed=16, ignition="false")), [])

    def test_a_real_drive_counts_once_with_its_true_length(self):
        kept = check([alert("2026-12-20T11:01"), alert("2026-12-20T11:20", 140), alert("2026-12-20T11:40", 160)], drive("2026-12-20T09:00", 170))
        self.assertEqual([k["message"] for k in kept], ["Move duration longer than (170 minutes)"])
        self.assertEqual(ta.parse_time(kept[0]["time"]), T("2026-12-20T11:01"))
        self.assertTrue(ta.is_fatigue(kept[0]))

    def test_under_two_hours_or_with_a_rest(self):
        self.assertEqual(check([alert("2026-12-20T10:55")], drive("2026-12-20T09:00", 119)), [])
        rested = drive("2026-12-20T09:00", 80) + drive("2026-12-20T10:36", 80)
        self.assertEqual(check([alert("2026-12-20T11:30")], rested), [])

    def test_a_short_stop_does_not_end_the_drive(self):
        packets = drive("2026-12-20T09:00", 80) + drive("2026-12-20T10:21", 12, speed=0) + drive("2026-12-20T10:34", 60)
        self.assertEqual(len(check([alert("2026-12-20T11:05")], packets)), 1)

    def test_two_drives_are_two_violations(self):
        packets = drive("2026-12-20T06:00", 130) + drive("2026-12-20T12:00", 130)
        self.assertEqual(len(check([alert("2026-12-20T08:01"), alert("2026-12-20T14:01")], packets)), 2)

    def test_ignition_off_at_road_speed_is_a_faulty_reading(self):
        self.assertEqual(len(check([alert("2026-12-20T11:05")], drive("2026-12-20T09:00", 130, ignition="false"))), 1)

    def test_across_midnight(self):
        before, packets = drive("2026-12-19T23:00", 59), drive("2026-12-20T00:00", 90)
        kept = check([alert("2026-12-20T01:02")], packets, before)
        self.assertEqual([k["drive_start"] for k in kept], [T("2026-12-19T23:00")])

    def test_a_drive_counted_yesterday_is_not_counted_again(self):
        before, packets = drive("2026-12-19T21:00", 179), drive("2026-12-20T00:00", 60)
        again = [alert("2026-12-20T00:30", 210)]
        self.assertEqual(check(again, packets, before, [alert("2026-12-19T23:01")]), [])
        self.assertEqual(len(check(again, packets, before, [])), 1)     # no alert yesterday: it counts today

    def test_collect_leaves_out_what_cannot_be_checked(self):
        devices = [{"id": 1, "name": "aaa-1"}, {"id": 2, "name": "BBB-2"}]
        speeding = {"device_id": 1, "type": "overspeed", "message": "Overspeed (60 kph)"}
        events = [alert("2026-12-20T11:01"), alert("2026-12-20T11:01", device=2), speeding]
        out, counts = ta._collect_fatigue(DAY, devices, events, {"AAA-1": ta.moving_times(drive("2026-12-20T09:00", 130))})
        self.assertEqual([e["device_id"] for e in out], [1, 1])
        self.assertEqual(counts, {"alerts": 2, "kept": 1, "unchecked": 1})


class Reporting(unittest.TestCase):
    def test_24_hour_rule(self):
        cases = [((True, None, None), "Reporting"), ((False, "2026-12-20T01:00:00", None), "Reporting"),
                 ((False, "", "2026-12-20T00:00:00"), "Reporting"), ((False, "", "2026-12-19T23:59:59"), "Not reporting"),
                 ((False, "", None), "Not reporting"), ((False, None, None), "Unknown")]
        for args, status in cases:
            self.assertEqual(dbm.reporting_status(DAY, *args, now=T("2026-12-30T12:00")), status, args)

    def test_today_counts_back_from_now(self):
        self.assertEqual([dbm.reporting_status(DAY, False, None, s, now=T("2026-12-20T12:00")) for s in
                          ("2026-12-19T13:00:00", "2026-12-19T11:00:00")], ["Reporting", "Not reporting"])

    def deduce(self, seen, packets=(), devices=None):
        stamp = T(seen).replace(tzinfo=ta.PKT).timestamp()
        row = {"reg_no": "AAA-1", "reporting_status": "Unknown", "last_reported": "", "last_lat": None, "last_lng": None}
        history = packets if isinstance(packets, Exception) else None
        with mock.patch.dict(ta._devices, at=0.0, list=[]), mock.patch.dict(ta._day_packets, clear=True), \
                mock.patch.object(ta.api, "configured", return_value=True), \
                mock.patch.object(ta.api, "get_devices", return_value=[{"id": 1, "name": "aaa 1", "timestamp": stamp}] if devices is None else devices), \
                mock.patch.object(ta.api, "get_history_messages", side_effect=history, return_value=list(packets) if not history else None):
            ta.deduce_status([row], DAY)
        return row["reporting_status"], row["last_reported"]

    def test_a_day_with_nothing_stored_is_deduced_from_trakker(self):
        self.assertEqual(self.deduce("2026-12-20T12:51"), ("Reporting", "2026-12-20 12:51:00"))
        self.assertEqual(self.deduce("2026-12-18T10:00"), ("Not reporting", "2026-12-18 10:00:00"))
        # in contact since: that day's own packets decide
        self.assertEqual(self.deduce("2026-12-29T10:00", [{"time": "20-12-2026 06:00:00 PM"}]), ("Reporting", "2026-12-20 18:00:00"))
        self.assertEqual(self.deduce("2026-12-29T10:00"), ("Not reporting", ""))
        self.assertEqual(self.deduce("2026-12-29T10:00", OSError("down")), ("Unknown", ""))
        self.assertEqual(self.deduce("2026-12-20T12:51", devices=[]), ("Unknown", ""))
        self.assertEqual(self.deduce("2026-12-20T12:51", devices=[{"id": 2, "name": "ZZZ-9"}]), ("Not reporting", ""))

    def test_snapshot_only_stands_for_the_day_just_ended(self):
        devices, at = [{"name": "aaa-1", "online": "ack", "timestamp": 1798529111, "lat": 30, "lng": 72}], lambda s: T(s).replace(tzinfo=ta.PKT)
        self.assertEqual(ta._status_snapshot(devices, DAY, at("2026-12-21T00:05"))["AAA-1"]["api_status"], "ack")
        self.assertEqual(ta._status_snapshot(devices, DAY, at("2026-12-21T09:00")), {})
        self.assertEqual(ta._status_snapshot(devices, DAY, at("2026-12-22T00:05")), {})

    def rows(self, status, saved):
        data = {"last_packet": {"AAA-1": T("2026-12-20T18:00")}, "status": status}
        return ta._reporting_rows(DAY, {"AAA-1": "AAA-1", "BBB-2": "BBB-2"}, data, saved)

    def test_a_re_read_keeps_the_saved_status(self):
        saved = {"AAA-1": {"api_status": "offline", "last_seen": "2026-12-19T10:00:00", "last_lat": 1.0, "last_lng": 2.0}}
        self.assertEqual(self.rows({}, saved)[0], ("AAA-1", DAY, "2026-12-20T18:00:00", "offline", "2026-12-19T10:00:00", 1.0, 2.0))

    def test_last_seen_stays_within_the_day_and_unread_is_unknown(self):
        snap = {"AAA-1": {"api_status": "online", "last_seen": T("2026-12-21T00:03"), "lat": "30.5", "lng": "72.5"}}
        rows = self.rows(snap, {})
        self.assertEqual(rows[0][3:], ("online", "2026-12-20T18:00:00", 30.5, 72.5))
        self.assertIsNone(rows[1][2])


class Figures(unittest.TestCase):
    def test_per_100_km(self):
        self.assertEqual(dbm.per_100km(3, 150), 2.0)
        self.assertEqual(dbm.per_100km(0, 150), 0.0)
        self.assertIsNone(dbm.per_100km(2, 0.3))
        self.assertIsNone(dbm.per_100km(2, None))

    def test_total_and_row_agree(self):
        row = vehicle_row("A", distance_km=59.4, total_violations=10, per_100km=dbm.per_100km(10, 59.4))
        self.assertEqual(dbm.summarize([row])["violations_per_100km"], row["per_100km"])

    def test_the_fleet_split_adds_up_to_the_fleet(self):
        rows = [vehicle_row("A"), vehicle_row("B", distance_km=0, total_violations=0),
                vehicle_row("C", distance_km=0, total_violations=0, reporting_status="Not reporting"),
                vehicle_row("D", reporting_status="Not reporting")]        # drove earlier in the period, silent at its end
        self.assertEqual(dbm.fleet_note(rows).replace("\u00a0", " "), "1 active · 1 parked · 2 not reporting")

    def test_unknown_status_is_not_counted_as_zero_not_reporting(self):
        self.assertEqual(dbm.reporting_note(113, 0, 113), "Reporting status not recorded")
        self.assertEqual(dbm.reporting_note(113, 8, 0), "8 not reporting")
        self.assertEqual(dbm.reporting_note(113, 8, 3), "8 not reporting, 3 unknown")

    def test_small_distances_are_not_zero(self):
        self.assertEqual([report.km_value(v) for v in (0.34, 0, None, 1.4, 96.9)], [0.3, 0, 0, 1, 97])

    def test_no_score_until_the_client_gives_the_formula(self):
        self.assertFalse(dbm.SAFETY_SCORE_ENABLED)
        self.assertNotIn("Safety Score", [c[0] for c in report.COLUMNS])

    def test_periods(self):
        ends = lambda s: emailer.periods_ending(date.fromisoformat(s))
        self.assertEqual(ends("2026-12-15"), [("fortnight", "2026-12-01", "2026-12-15")])
        self.assertEqual(ends("2027-02-28"), [("fortnight", "2027-02-16", "2027-02-28"), ("monthly", "2027-02-01", "2027-02-28")])
        self.assertEqual(ends("2028-02-28"), [])
        self.assertEqual(ends("2026-12-31")[1], ("monthly", "2026-12-01", "2026-12-31"))
        self.assertEqual(ends("2026-12-30"), [])

    def test_period_names(self):
        for a, b, name in (("2026-12-20", "2026-12-20", "Daily"), ("2026-12-01", "2026-12-15", "Fortnightly"),
                           ("2027-02-16", "2027-02-28", "Fortnightly"), ("2026-12-01", "2026-12-31", "Monthly"), ("2026-12-02", "2026-12-09", "")):
            self.assertEqual(emailer.period_name(a, b), name)


def vehicle_row(reg, **kw):
    row = {"reg_no": reg, "employee_name": "A", "designation": "B", "department": "C", "base_location": "D", "make": "E", "model": "2024",
           "p_no": "1", "distance_km": 100.0, "max_speed": 90, "night_km": 0, "total_sv": 0, **{t: 0 for t in dbm.EVENT_TYPES},
           "total_violations": 1, "per_100km": 1.0, "safety_score": None, "reporting_status": "Reporting", "last_reported": "2026-12-20 18:00:00",
           "unregistered": False}
    return {**row, **kw}


class Workbook(unittest.TestCase):
    def test_columns_links_legend_and_disclaimer(self):
        rows = [vehicle_row("AAA-1", harsh_braking=1), vehicle_row("BBB-2", distance_km=0.3, per_100km=None, total_violations=0, reporting_status="Not reporting")]
        events = [{"reg_no": "AAA-1", "event_time": "2026-12-20T10:00:00", "raw_message": "Harsh braking", "speed": 50, "latitude": 30.0, "longitude": 70.0}]
        wb = openpyxl.load_workbook(report.build_daily_report_xlsx("FFC", DAY, DAY, rows, dbm.summarize(rows), events))
        self.assertEqual(wb.sheetnames, ["Dashboard", "Audit_Logs", "Legend"])
        ws = wb["Dashboard"]
        col = {c.value: c.column for c in ws[10]}
        self.assertEqual([ws.cell(12, col[h]).value for h in ("Distance Covered (KM)", "Violations per 100 KM", "Reporting Status")], [0.3, "N/A", "Not reporting"])
        self.assertEqual(ws["A11"].hyperlink.location, "'Audit_Logs'!A4")
        self.assertIsNone(ws["A12"].hyperlink)
        self.assertEqual(wb["Audit_Logs"]["A4"].hyperlink.location, "'Dashboard'!A11")
        self.assertEqual(ws["A15"].value, "This is a system-generated report and may contain some errors. In case you observe any ambiguity, "
                                          "kindly coordinate with TPL Key Account Manager at abdul.wahab@tpltrakker.com.")


class Switches(unittest.TestCase):
    """Nothing new may be mailed until an admin says so."""

    def test_scheduled_and_user_mails_are_off_by_default(self):
        with mock.patch.object(dbm, "get_setting", side_effect=lambda _db, _key, default="": default):
            self.assertEqual(emailer.due_scheduled(None, date(2026, 12, 31)), [])
            self.assertEqual(emailer.due_user_reports(None, date(2026, 12, 31)), [])
            self.assertEqual(user_alerts.check(None, "FFC"), 0)

    def test_scheduled_once_on(self):
        stored = {emailer.SCHEDULED_KEY: "1", emailer.SCHEDULED_START_KEY: "2026-12-31"}
        with mock.patch.object(dbm, "get_setting", side_effect=lambda _db, key, default="": stored.get(key, default)), \
                mock.patch.object(emailer, "_log_count", return_value=0), mock.patch.object(emailer, "_archived", return_value=True):
            due = emailer.due_scheduled(None, date(2026, 12, 31))
            mid = emailer.due_scheduled(None, date(2027, 1, 15))
        self.assertEqual(due, [("monthly", "2026-12-01", "2026-12-31")])          # one e-mail, the fortnight inside it
        self.assertEqual(mid, [("fortnight", "2027-01-01", "2027-01-15")])

    def nightly(self, done, on="1"):
        """What send_daily_if_due hands to send_report when the groups in `done` have gone out."""
        emailer._last_attempt.clear()
        with mock.patch.object(dbm, "get_setting", return_value=on), mock.patch.object(dbm, "set_setting"), \
                mock.patch.object(emailer, "config_problem", return_value=None), mock.patch.object(emailer, "_claim", return_value=True), \
                mock.patch.object(emailer, "_release"), mock.patch.object(emailer, "_groups_sent", return_value=set(done)), \
                mock.patch.object(emailer, "send_report", return_value=(True, "Sent")) as send:
            emailer.send_daily_if_due(mock.Mock(), "FFC", DAY)
        emailer._last_attempt.clear()
        return [(c.args[2], c.kwargs["kind"], c.kwargs["non_reporting"]) for c in send.call_args_list]

    def test_the_night_is_one_mail(self):
        self.assertEqual(self.nightly([]), [(["management", "staff"], "daily", True)])
        self.assertEqual(self.nightly([], on="0"), [(["management", "staff"], "daily", False)])
        self.assertEqual(self.nightly(["management"]), [(["staff"], "staff", True)])
        self.assertEqual(self.nightly(["management", "staff"]), [])

    def test_the_months_mail_carries_its_last_fortnight(self):
        emailer._last_attempt.clear()
        with mock.patch.object(emailer, "config_problem", return_value=None), mock.patch.object(emailer, "_claim", return_value=True), \
                mock.patch.object(emailer, "_release"), mock.patch.object(emailer, "_log_count", return_value=0), \
                mock.patch.object(emailer, "send_report", return_value=(True, "Sent")) as send:
            emailer.send_scheduled(None, "FFC", "monthly", "2026-12-01", "2026-12-31")
            emailer.send_scheduled(None, "FFC", "fortnight", "2027-01-01", "2027-01-15")
        emailer._last_attempt.clear()
        self.assertEqual([c.kwargs["also"] for c in send.call_args_list], [[("2026-12-16", "2026-12-31")], []])

    def test_no_jobs_in_a_development_run(self):
        import ffc
        for env, runs in (({"WERKZEUG_RUN_MAIN": "true"}, False), ({}, True), ({"FFC_BACKGROUND_JOBS": "false"}, False),
                          ({"WERKZEUG_RUN_MAIN": "true", "FFC_BACKGROUND_JOBS": "true"}, True)):
            with mock.patch.dict("os.environ", env), mock.patch.object(ta, "start_scheduler") as archive, \
                    mock.patch.object(emailer, "start_worker") as mail, mock.patch.object(user_alerts, "start_worker") as alerts:
                for key in {"WERKZEUG_RUN_MAIN", "FFC_BACKGROUND_JOBS"} - set(env):
                    __import__("os").environ.pop(key, None)
                ffc.start_background_jobs(None)
                self.assertEqual([m.called for m in (archive, mail, alerts)], [runs] * 3, env)


class Users(unittest.TestCase):
    def test_one_mail_per_address(self):
        vehicles = [{"reg_no": "A", "email": "X@f.com"}, {"reg_no": "B", "email": "x@f.com, y@f.com"}, {"reg_no": "C", "email": ""}, {"reg_no": "D", "email": "wrong"}]
        self.assertEqual(emailer.user_vehicles(vehicles), {"x@f.com": ["A", "B"], "y@f.com": ["B"]})
        self.assertEqual(emailer.bad_addresses("a@b.com, wrong"), ["wrong"])

    def test_no_vehicles_means_no_rows_not_all_rows(self):
        self.assertEqual(dbm.reg_clause([], "r.reg_no"), ("1=0", []))
        self.assertEqual(dbm.reg_clause(["A", "B"], "r.reg_no"), ("r.reg_no IN (?,?)", ["A", "B"]))

    def test_a_users_report_asks_only_for_their_vehicles(self):
        asked = []

        class Db:
            def execute(self, sql, params=None):
                asked.append((sql, params))
                return mock.Mock(fetchall=lambda: [])
        with mock.patch.object(dbm, "vehicle_day_rows", return_value=[vehicle_row("A")]) as rows, \
                mock.patch.object(emailer, "render_template", return_value="") as page:
            rep = emailer.build_report(Db(), "FFC", "all", DAY, DAY, regs=["A"])
        self.assertEqual([c.kwargs["regs"] for c in rows.call_args_list], [["A"]])      # no fleet-wide query at all
        events = next((s, p) for s, p in asked if "FROM events" in s)
        self.assertIn("e.reg_no IN (?)", events[0])
        self.assertEqual(events[1][-1], "A")
        self.assertEqual((page.call_args.kwargs["unregistered"], page.call_args.kwargs["sections"][0]["depts"]), ([], []))
        self.assertIn("My_Vehicles", rep["filename"])

    def target(self, test_to):
        with mock.patch.dict("os.environ", FFC_USER_MAIL_TEST_TO=test_to):
            return emailer.user_target(["x@f.com"])

    def test_test_address_replaces_the_user(self):
        self.assertEqual(self.target("me@t.com"), (["me@t.com"], "[TEST for x@f.com] ", "To: me@t.com (test, for x@f.com)"))
        self.assertEqual(self.target(""), (["x@f.com"], "", "To: x@f.com"))

    def test_going_live_starts_from_now(self):
        stored = {emailer.TEST_TO_KEY: "me@t.com", emailer.USER_MAIL_KEYS["reports"]: "1", emailer.REPORTS_START_KEY: "2026-12-01"}
        with mock.patch.dict("os.environ", FFC_USER_MAIL_TEST_TO=""), \
                mock.patch.object(dbm, "get_setting", side_effect=lambda _db, key, default="": stored.get(key, default)), \
                mock.patch.object(dbm, "set_setting", side_effect=lambda _db, key, value: stored.update({key: value})):
            emailer.follow_test_address(mock.Mock())
            self.assertEqual((stored[emailer.REPORTS_START_KEY], stored[emailer.TEST_TO_KEY], stored[emailer.USER_MAIL_KEYS["reports"]]),
                             (ta.today_pkt().isoformat(), "", "1"))
            stored[emailer.REPORTS_START_KEY] = "kept"
            emailer.follow_test_address(mock.Mock())
            self.assertEqual(stored[emailer.REPORTS_START_KEY], "kept")


def speeding(when, limit, name="AAA-1"):
    return {**alert(when, name=name), "type": "overspeed", "message": f"Overspeed ({limit} kph)"}


class Alerts(unittest.TestCase):
    SINCE = "2026-12-20T10:00:00"

    def new(self, events, known=None, verify=lambda d, a: a):
        return user_alerts.new_alerts(events, {"AAA1": "AAA-1"}, self.SINCE, known or {}, verify)

    def test_serious_new_and_owned_only(self):
        events = [speeding("2026-12-20T10:05", 60), speeding("2026-12-20T10:06", 100), speeding("2026-12-20T09:59", 120),
                  speeding("2026-12-20T10:07", 120, name="BBB-2"), speeding("2026-12-20T10:08", 120)]
        self.assertEqual([r["event_type"] for r in self.new(events)["AAA-1"]], ["sv_highway", "sv_motorway"])

    def test_not_repeated(self):
        event = speeding("2026-12-20T10:06", 100)
        known = {("AAA-1", "sv_highway"): {"2026-12-20T10:06:00"}}
        self.assertEqual(self.new([event], known), {})
        self.assertEqual(len(self.new([event, event])["AAA-1"]), 1)

    def test_fatigue_must_be_verified_and_is_sent_once_per_drive(self):
        event = alert("2026-12-20T10:30")
        self.assertEqual(self.new([event], verify=lambda d, a: []), {})
        real = lambda d, a: [{**a[0], "drive_start": T("2026-12-20T08:10")}]
        self.assertEqual(self.new([event], verify=real)["AAA-1"][0]["log_time"], "2026-12-20T08:10:00")
        # logged with a later start, before late packets moved it back
        self.assertEqual(self.new([event], {("AAA-1", "fatigue"): {"2026-12-20T08:15:00"}}, real), {})

    def test_packets_are_not_read_for_old_fatigue(self):
        self.assertEqual(self.new([alert("2026-12-20T08:00")], verify=lambda d, a: never()), {})


if __name__ == "__main__":
    unittest.main()
