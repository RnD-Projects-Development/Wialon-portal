"""TPL Trakker-branded Excel exports (openpyxl)."""
from __future__ import annotations

import io
from pathlib import Path

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

RED, DARK = "B4202A", "1C1C1C"
BORDER = Side(style="thin", color="D9D9D6")
HDR_FILL, HDR_FONT = PatternFill("solid", fgColor=RED), Font(bold=True, color="FFFFFF")
TITLE_FONT, SUB_FONT = Font(bold=True, size=16, color=DARK), Font(size=10, color="6B6B68")
KPI_LABEL, KPI_VALUE = Font(size=10, color="4F4F4D"), Font(bold=True, size=18, color=RED)
CRIT_FILL, WARN_FILL = PatternFill("solid", fgColor="FBE3E4"), PatternFill("solid", fgColor="FFF1DB")
LOGO = Path(__file__).with_name("static") / "logos" / "tpl_trakker.png"


def _header(ws, title, subtitle, width_cols=8):
    if LOGO.exists():
        img = XLImage(str(LOGO)); img.height, img.width = 44, int(44 * 738 / 216); ws.add_image(img, "A1")
    ws.row_dimensions[1].height = ws.row_dimensions[2].height = 22
    ws["D1"], ws["D2"] = title, subtitle
    ws["D1"].font, ws["D2"].font = TITLE_FONT, SUB_FONT
    for c in range(1, width_cols + 1):
        ws.cell(row=4, column=c).fill = PatternFill("solid", fgColor=RED)
    ws.row_dimensions[4].height = 4
    return 6


def _kpis(ws, row, items, per_row=6):
    for i, (label, value) in enumerate(items):
        r, c = row + (i // per_row) * 3, 1 + (i % per_row) * 2
        ws.cell(row=r, column=c, value=label).font = KPI_LABEL
        ws.cell(row=r + 1, column=c, value=value).font = KPI_VALUE
    return row + ((len(items) - 1) // per_row + 1) * 3 + 1


def _table(ws, start, headers, rows, widths=None, sev_col=None):
    for j, h in enumerate(headers, 1):
        c = ws.cell(row=start, column=j, value=h)
        c.fill, c.font, c.alignment, c.border = HDR_FILL, HDR_FONT, Alignment(vertical="center", wrap_text=True), Border(bottom=BORDER)
    ws.row_dimensions[start].height = 20
    for i, r in enumerate(rows, 1):
        sev = r[sev_col] if sev_col is not None and sev_col < len(r) else None
        for j, v in enumerate(r, 1):
            c = ws.cell(row=start + i, column=j, value=v)
            c.border = Border(bottom=BORDER)
            if sev == "critical":
                c.fill = CRIT_FILL
            elif sev == "warning":
                c.fill = WARN_FILL
            elif i % 2 == 0:
                c.fill = PatternFill("solid", fgColor="F7F7F5")
    for j in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(j)].width = (widths[j - 1] if widths and j - 1 < len(widths) else 16)
    ws.freeze_panes = ws.cell(row=start + 1, column=1)
    return start + len(rows) + 2


def _bytes(wb):
    buf = io.BytesIO(); wb.save(buf); buf.seek(0); return buf


# --------------------------------------------------------------------------- live fleet
def live_workbook(d, cols):
    wb = Workbook(); ws = wb.active; ws.title = "Summary"
    s = d["summary"]
    row = _header(ws, "AGTL — Live Fleet Snapshot", f"Generated {d['generated']} UTC · {s['total']} tractors", 12)
    row = _kpis(ws, row, [("Tractors", s["total"]), ("Engine running", s["running"]), ("Stopped", s["stopped"]),
                          ("Offline", s["offline"]), ("Fleet health %", s["health_pct"]), ("Open alerts", s["open_alerts"]),
                          ("Avg RPM (running)", s["avg_rpm"]), ("Temp in RED zone", s["temp_red"]), ("Oil lamp RED", s["oil_red"]),
                          ("Coolant lamp RED", s["coolant_red"]), ("Fuel on reserve", s["fuel_reserve"]), ("Avg fuel %", s["avg_fuel_pct"]),
                          ("Avg battery V", s["avg_batt"]), ("Engine hrs today", s["engine_hours_today"]), ("Overspeed now", s["overspeed"])])
    ws2 = wb.create_sheet("Fleet")
    r2 = _header(ws2, "Live telemetry — all tractors", f"Generated {d['generated']} UTC", len(cols))
    rows = []
    for t in d["tractors"]:
        row = []
        for k, _ in cols:
            v = t.get(k)
            if k == "ignition": v = "ON" if v else "OFF"
            elif k == "status": v = (v or "").upper()
            elif k in ("oil_di", "coolant_di"): v = None if v is None else "GREEN (12 V)" if v else "RED (0 V)" if t[k[:-2] + "lamp"] == "red" else "0 V (engine not running)"
            elif k == "fuel_pct": v = None if v is None else round(100 * v)
            elif k == "temp_zone": v = (v or "").upper()
            row.append(v)
        rows.append(row)
    _table(ws2, r2, [h for _, h in cols], rows, widths=[12, 16, 24, 14, 11, 9, 11, 8, 12, 10, 12, 8, 14, 14, 10, 11, 11, 14, 10, 10, 20])
    ws3 = wb.create_sheet("Open alerts")
    r3 = _header(ws3, "Open alerts", "Active at time of export", 6)
    _table(ws3, r3, ["Started (UTC)", "Tractor", "Type", "Severity", "Message", "Value"],
           [[a["started_at"], a["tractor_id"], a["type"], a["severity"], a["message"], a["value"]] for a in d["open_alerts"]],
           widths=[20, 12, 14, 11, 36, 10], sev_col=3)
    ws4 = wb.create_sheet("RPM bands")
    r4 = _header(ws4, "RPM distribution (running tractors)", "", 4)
    bands = ["< 1000", "1000–1500", "1500–2000", "2000–2500", "> 2500"]
    end = _table(ws4, r4, ["Band", "Tractors"], list(zip(bands, s["rpm_bands"])), widths=[14, 12])
    ch = BarChart(); ch.title = "RPM bands"; ch.add_data(Reference(ws4, min_col=2, min_row=r4, max_row=r4 + 5), titles_from_data=True)
    ch.set_categories(Reference(ws4, min_col=1, min_row=r4 + 1, max_row=r4 + 5)); ch.legend = None; ch.height, ch.width = 7, 14
    ws4.add_chart(ch, f"D{r4}")
    return _bytes(wb)


# --------------------------------------------------------------------------- history
def history_workbook(d, cols):
    wb = Workbook(); ws = wb.active; ws.title = "Summary"
    t, s = d["tractor"], d["stats"]
    row = _header(ws, f"{t['tractor_id']} — Historical Report", f"{t.get('model','')} · {t.get('site','')} · {d['from']} → {d['to']} UTC", 12)
    row = _kpis(ws, row, [("Engine hours", s["engine_hours"]), ("Hour meter", s["hour_meter"]), ("Idle %", s["idle_pct"]),
                          ("Utilisation %", s["utilisation_pct"]), ("Distance km", s["distance_km"]), ("Alerts", len(d["alerts"])),
                          ("Avg RPM", s["avg_rpm"]), ("Max RPM", s["max_rpm"]), ("Time in RED temp %", s["red_pct"]), ("Oil lamp RED samples", s["oil_red_n"]),
                          ("Min fuel %", round(100 * (s["min_fuel"] or 0))), ("Min battery V", s["min_batt"])])
    ws.cell(row=row, column=1, value="Daily utilisation").font = Font(bold=True, size=12)
    end = _table(ws, row + 1, ["Day", "Engine hours", "Hour meter Δ", "Max temp needle (0-1)", "Max speed km/h"],
                 [[x["day"], x["engine_hours"], x["hour_meter"], x["max_temp_pos"], x["max_speed"]] for x in d["daily"]], widths=[14, 14, 14, 20, 16])
    if d["daily"]:
        ch = BarChart(); ch.title = "Engine hours per day"; ch.legend = None; ch.height, ch.width = 7, 16
        ch.add_data(Reference(ws, min_col=2, min_row=row + 1, max_row=row + 1 + len(d["daily"])), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=1, min_row=row + 2, max_row=row + 1 + len(d["daily"]))); ws.add_chart(ch, f"F{row + 1}")

    ws2 = wb.create_sheet("Telemetry")
    r2 = _header(ws2, "Telemetry samples", f"{'Averaged per %d s' % d['bucket'] if d['bucket'] else 'Raw samples'} · {len(d['data'])} rows", len(cols))
    rows = [[("ON" if x.get("ignition") else "OFF") if k == "ignition" else x.get(k) for k, _ in cols] for x in d["data"]]
    end2 = _table(ws2, r2, [h for _, h in cols], rows, widths=[20, 9, 12, 8, 12, 16, 12, 11, 8, 10, 10, 11, 11, 10, 10])
    if rows:
        for col, title, anchor in ((4, "RPM", "R6"), (6, "Temp needle (0-1)", "R22"), (8, "Fuel (0-1)", "R38"), (12, "Speed km/h", "R54")):
            ch = LineChart(); ch.title = title; ch.legend = None; ch.height, ch.width = 7, 18
            ch.add_data(Reference(ws2, min_col=col, min_row=r2, max_row=r2 + len(rows)), titles_from_data=True)
            ch.set_categories(Reference(ws2, min_col=1, min_row=r2 + 1, max_row=r2 + len(rows))); ws2.add_chart(ch, anchor)

    ws3 = wb.create_sheet("Engine sessions")
    r3 = _header(ws3, "Engine sessions", "Derived from ignition ON/OFF transitions", 8)
    _table(ws3, r3, ["Start (UTC)", "End (UTC)", "Duration min", "Avg RPM", "Max temp needle", "Max speed", "Idle %", "Distance km", "Fuel used %"],
           [[x["start"], x["end"] or "running", x["duration_min"], x["avg_rpm"], x["max_temp_pos"], x["max_speed"], x["idle_pct"], x["distance_km"], x["fuel_used_pct"]] for x in d["sessions"]],
           widths=[20, 20, 13, 10, 15, 11, 9, 12, 12])
    ws4 = wb.create_sheet("Alerts")
    r4 = _header(ws4, "Alerts in period", "", 7)
    _table(ws4, r4, ["Started (UTC)", "Ended (UTC)", "Duration min", "Type", "Severity", "Message", "Value"],
           [[a["started_at"], a["ended_at"], a["duration_min"], a["type"], a["severity"], a["message"], a["value"]] for a in d["alerts"]],
           widths=[20, 20, 13, 14, 11, 36, 10], sev_col=4)
    return _bytes(wb)


# --------------------------------------------------------------------------- alerts
def alerts_workbook(d, cols):
    wb = Workbook(); ws = wb.active; ws.title = "Summary"
    row = _header(ws, "AGTL — Alert Log", f"{d['from']} → {d['to']} UTC", 10)
    row = _kpis(ws, row, [("Total alerts", d["total"]), ("Critical", d["critical"]), ("Warning", d["warning"]), ("Still open", d["open"])])
    ws.cell(row=row, column=1, value="By type").font = Font(bold=True, size=12)
    end = _table(ws, row + 1, ["Type", "Count"], list(d["by_type"].items()), widths=[18, 10])
    ws.cell(row=end, column=1, value="Top tractors").font = Font(bold=True, size=12)
    _table(ws, end + 1, ["Tractor", "Alerts"], d["top_tractors"], widths=[18, 10])
    ws2 = wb.create_sheet("Alert log")
    r2 = _header(ws2, "Alert log", f"{d['total']} alerts", len(cols))
    _table(ws2, r2, [h for _, h in cols], [[a.get(k) for k, _ in cols] for a in d["alerts"]],
           widths=[20, 20, 12, 11, 22, 14, 11, 36, 10], sev_col=6)
    return _bytes(wb)
