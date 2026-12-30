"""
Tests for dashboard_export.py: the Excel dashboard must say what the portal dashboard says
(dashboard_data.py). Nothing here touches the network.

  python -m unittest test_exports -v
"""

import io
import unittest

from openpyxl import load_workbook

import dashboard_data
import dashboard_export

LABELS = {"FATIGUE_DRIVING": "Fatigue Driving", "OVERSPEED": "Overspeed", "OVERSPEED_HIGHWAY": "Overspeed-Highway",
          "OVERSPEED_MOTORWAY": "Overspeed-Motorway", "SEAT_BELT_DISCONNECTED": "Seat Belt Disconnected"}


def vio(vid, vtype, speed, region, verdict=None, t=0):
    return {"vehicle_id": vid, "vehicle": f"V-{vid}", "driver": "D", "type": vtype, "type_label": LABELS[vtype],
            "speed_kmh": speed, "telemetry": {"speed_kmh": 1}, "time_unix": t, "time": f"2026-12-28 10:00:{t:02d}",
            "verdict": verdict, "vehicle_region": region, "vehicle_region_raw": "" if region == "Unassigned" else region,
            "location": "2 km from Losran, Sindh, Pakistan", "details": "", "lat": 30.0, "lon": 70.0}


ROWS = [vio(1, "OVERSPEED", 90, "Lahore", "GENUINE", 1), vio(1, "OVERSPEED_HIGHWAY", 110, "Lahore", "FALSE", 2),
        vio(2, "SEAT_BELT_DISCONNECTED", 10, "Karachi", None, 3), vio(3, "OVERSPEED", 88, "Unassigned", None, 4),
        vio(3, "OVERSPEED", 87, "Unassigned", None, 5), vio(3, "OVERSPEED", 86, "Unassigned", None, 6)]


def workbook(rows):
    payload = {"vehicles": [{"violations": rows}], "from": "a", "to": "b", "label": "Yesterday", "generated_at": "c"}
    return load_workbook(io.BytesIO(dashboard_export.build_workbook(payload, LABELS, seatbelt=True)))


def column(ws, col, start=3):
    out = []
    while ws.cell(row=start + len(out), column=col).value is not None:
        out.append(ws.cell(row=start + len(out), column=col).value)
    return out


class DashboardWorkbookTests(unittest.TestCase):
    def test_regions_in_the_pages_order_and_no_region_last(self):
        wb = workbook(ROWS)
        page = dashboard_data.build(ROWS, [{"key": k, "label": v} for k, v in LABELS.items()])
        want = [r["region"].replace("Unassigned", "No region set") for r in page["by_region"]]
        self.assertEqual(column(wb["Summary"], 1), want)
        self.assertEqual(want[-1], "No region set")

    def test_only_types_that_occurred(self):
        self.assertEqual(column(workbook(ROWS)["Summary"], 6),
                         ["Overspeed", "Overspeed-Highway", "Seat Belt Disconnected"])

    def test_speed_is_the_alerts_own(self):
        data = workbook(ROWS)["Violation Data"]
        self.assertEqual([data.cell(row=r, column=12).value for r in range(2, 8)], [90, 110, 10, 88, 87, 86])

    def test_average_is_over_overspeed_alerts_only(self):
        formula = workbook(ROWS)["Dashboard"].cell(row=6, column=17).value
        self.assertIn('{"Overspeed","Overspeed-Highway","Overspeed-Motorway"}', formula)

    def test_charts_leave_out_vehicles_with_no_region(self):
        charts = workbook(ROWS)["Dashboard"]._charts
        self.assertEqual(len(charts), 4)
        self.assertTrue(charts[0].series[0].cat.numRef.f.endswith("$A$4") if charts[0].series[0].cat.numRef
                        else charts[0].series[0].cat.strRef.f.endswith("$A$4"))   # two named regions: rows 3-4
        self.assertFalse(any(c.x_axis.delete or c.y_axis.delete for c in charts))

    def test_fleet_workbook(self):
        fleet = {"total": 2, "reporting": 1, "not_reporting": 1, "read_at": "x", "window_min": 60, "by_region": [
            {"region": "Lahore", "reporting": 1, "not_reporting": 1, "total": 2, "vehicles": [
                {"vehicle_id": 1, "vehicle": "V-1", "reporting": True, "last_unix": 1, "last": "x"},
                {"vehicle_id": 2, "vehicle": "V-2", "reporting": False, "last_unix": None}]}]}
        payload = {"vehicles": [{"violations": ROWS}], "from": "a", "to": "b", "label": "Live", "generated_at": "c"}
        types = [{"key": k, "label": v} for k, v in LABELS.items()]
        wb = load_workbook(io.BytesIO(dashboard_export.build_fleet_workbook(payload, types, fleet, "SOS", 150)))
        self.assertEqual(len(wb["Dashboard"]._charts), 2)
        self.assertEqual(wb["Violation Data"].cell(row=5, column=9).value, "No region set")

    def test_no_violations(self):
        self.assertEqual(workbook([])["Summary"].cell(row=3, column=1).value, "No region set")


if __name__ == "__main__":
    unittest.main()
