"""Excel report in the client's own workbook layout (FAUJI FERTILIZER - Unified Fleet Safety Dashboard):
two sheets, no charts. One builder, so the dashboard download and every e-mail attachment are the same file.

    Dashboard   title, report date, two KPI blocks, then the 21-column vehicle table with a Grand Total row
    Audit_Logs  every violation event (device, time, message, speed, lat, lon, Google Maps link)

The sample's Metadata sheet (the vehicle master) is left out: the Dashboard table already carries those columns.
Colours, fonts, number formats and column widths follow sample/FFC_Fleet_Safety_Dashboard_03-Nov-2026.xlsx.
"""
import io
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import db as dbm

# ---- the workbook's own palette --------------------------------------------------
NAVY = "0B2545"        # title band, Grand Total text
NAVY2 = "1D3557"       # report-date band, table headers
LABEL_BG = "E9ECEF"    # KPI labels, Grand Total row
LABEL_INK = "495057"
VALUE_BG = "F8F9FA"
BLUE = "0077B6"        # first KPI block values
RED = "D90429"         # second KPI block values
INK = "212529"
LINK = "0000FF"

CENTER = Alignment(horizontal="center")
LEFT = Alignment(horizontal="left")

# (header, key, number format, width). Widths of A-F, G, M and S are the sample's; the rest fit their header.
COLUMNS = [
    ("Vehicle Registration No", "reg_no", None, 25.4),
    ("Employee Name", "employee_name", None, 32.4),
    ("Designation", "designation", None, 24.7),
    ("Department", "department", None, 26.4),
    ("Base Location", "base_location", None, 24.7),
    ("Make", "make", None, 34.0),
    ("Model", "model", None, 6.9),
    ("P.No.", "p_no", None, 13),
    ("Distance Covered (KM)", "distance_km", "#,##0", 21),
    ("Max Speed (Kmph)", "max_speed", "#,##0", 17),
    ("SV City ({city})", "sv_city", None, 12),
    ("SV Highway ({hwy})", "sv_highway", None, 16),
    ("SV Motorway ({mwy})", "sv_motorway", None, 17.9),
    ("Total SV Violations", "total_sv", None, 18),
    ("Harsh Braking", "harsh_braking", None, 14),
    ("Harsh Acceleration", "harsh_accel", None, 18),
    ("Tracker Tampering", "tampering", None, 17),
    ("Driver Fatigue", "fatigue", None, 14),
    ("Night Time (KM)", "night_km", None, 17.7),
    ("Night KM %", "night_pct", "0%", 11),
    ("Total Violations", "total_violations", "#,##0", 15),
]
NCOL = len(COLUMNS)


def _argb(color):
    return color if len(color) == 8 else "FF" + color   # opaque, as Excel writes it


def _fill(color):
    return PatternFill("solid", fgColor=_argb(color))


def _fmt(d):
    return datetime.strptime(d, "%Y-%m-%d").strftime("%d-%b-%Y")


def _whole_month(d_from, d_to):
    """'November 2026' when [d_from, d_to] is exactly one calendar month, else None."""
    import calendar
    a, b = datetime.strptime(d_from, "%Y-%m-%d"), datetime.strptime(d_to, "%Y-%m-%d")
    if a.day == 1 and (a.year, a.month) == (b.year, b.month) and b.day == calendar.monthrange(b.year, b.month)[1]:
        return a.strftime("%B %Y")
    return None


def _company(customer):
    """'Fauji Fertilizer Company' -> 'FAUJI FERTILIZER', as in the workbook's title."""
    name = (customer or "").upper().strip()
    return name[:-len(" COMPANY")] if name.endswith(" COMPANY") else name


def _num(value):
    """Model years and P.No. are numbers in the workbook; anything else stays text ('Not Available')."""
    s = str(value or "").strip()
    if not s:
        return "Not Available"
    try:
        f = float(s)
        return int(f) if f.is_integer() else f
    except ValueError:
        return s


def _band(ws, row, text, fill, size, color):
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=NCOL if ws.title == "Dashboard" else 7)
    c = ws.cell(row=row, column=1, value=text)
    c.font = Font(name="Calibri", size=size, bold=True, color=_argb(color))
    c.fill = _fill(fill)
    c.alignment = LEFT


def _kpi_block(ws, row, items, value_color):
    for col, (label, value) in enumerate(items, start=1):
        lc = ws.cell(row=row, column=col, value=label)
        lc.font = Font(name="Calibri", size=9, bold=True, color=_argb(LABEL_INK))
        lc.fill = _fill(LABEL_BG)
        lc.alignment = CENTER
        vc = ws.cell(row=row + 1, column=col, value=value)
        vc.font = Font(name="Calibri", size=12, bold=True, color=_argb(value_color))
        vc.fill = _fill(VALUE_BG)
        vc.alignment = CENTER


def _header_row(ws, row, headers):
    for col, text in enumerate(headers, start=1):
        c = ws.cell(row=row, column=col, value=text)
        c.font = Font(name="Calibri", bold=True, color=_argb("FFFFFF"))
        c.fill = _fill(NAVY2)
        c.alignment = CENTER


def _ordered(rows, vehicles):
    """Vehicle master order (as uploaded); vehicles missing from the master go last."""
    pos = {v["reg_no"]: i for i, v in enumerate(vehicles or [])}
    return sorted(rows, key=lambda r: (pos.get(r["reg_no"], len(pos)), r["reg_no"]))


def build_daily_report_xlsx(customer, d_from, d_to, rows, summary, events, title_suffix="", vehicles=None, **_unused):
    """rows: dbm.vehicle_day_rows(...); summary: dbm.summarize(rows); events: violation events of the period;
    vehicles: the vehicle master (dicts) in upload order, used for the row order. Returns a BytesIO holding the .xlsx."""
    limits = dbm.SPEED_LIMITS
    single = d_from == d_to
    period = _fmt(d_from) if single else f"{_fmt(d_from)} to {_fmt(d_to)}"
    month = None if single else _whole_month(d_from, d_to)
    if month:
        period = f"{month} ({period})"
    scope = title_suffix or "All Vehicles"
    rows = _ordered(rows, vehicles)

    wb = Workbook()

    # ---- Dashboard ------------------------------------------------------------------------
    ws = wb.active
    ws.title = "Dashboard"
    kind = "Daily Fleet Safety Dashboard" if single else ("Monthly Fleet Safety Dashboard" if month else "Fleet Safety Dashboard")
    _band(ws, 1, f"{_company(customer)} - {kind} - {scope}", NAVY, 14, "FFFFFF")
    _band(ws, 2, f"Report Date: {period}", NAVY2, 10, LABEL_BG)

    s = summary
    _kpi_block(ws, 4, [("TOTAL VEHICLES", s["total_vehicles"]),
                       ("TOTAL DISTANCE", f"{s['total_distance']} KM"),
                       ("MAX SPEED", f"{s['max_speed']} Kmph"),
                       ("TOTAL VIOLATIONS", s["total_violations"])], BLUE)
    _kpi_block(ws, 7, [(f"SV (CITY / HWY {limits['sv_highway']} / MWY {limits['sv_motorway']})",
                        f"{s['sv_city']} / {s['sv_highway']} / {s['sv_motorway']}"),
                       ("HARSH BRAKING", s["harsh_braking"]),
                       ("HARSH ACCEL", s["harsh_accel"]),
                       ("TAMPERING / FATIGUE", f"{s['tampering']} / {s['fatigue']}"),
                       ("NIGHT TIME (KM / %)", f"{s['night_km']} KM ({round(s['night_pct'])}%)")], RED)

    head_row = 10
    _header_row(ws, head_row, [h.format(city=limits["sv_city"], hwy=limits["sv_highway"], mwy=limits["sv_motorway"])
                               for h, _k, _f, _w in COLUMNS])
    r = head_row
    for r, row in enumerate(rows, start=head_row + 1):
        dist = row["distance_km"] or 0
        vals = dict(row)
        vals["model"] = _num(row["model"]) if row["model"] else "Not Available"
        vals["p_no"] = _num(row["p_no"])
        vals["distance_km"] = round(dist)
        vals["total_sv"] = row["sv_city"] + row["sv_highway"] + row["sv_motorway"]
        vals["night_km"] = round(row["night_km"] or 0)
        vals["night_pct"] = round((row["night_km"] or 0) / dist, 2) if dist else 0
        for c, (_h, key, fmt, _w) in enumerate(COLUMNS, start=1):
            cell = ws.cell(row=r, column=c, value=vals[key])
            cell.font = Font(name="Calibri", color=_argb(INK))
            cell.fill = _fill("FFFFFF")
            cell.alignment = CENTER
            if fmt:
                cell.number_format = fmt

    total = r + 1
    tot = {"reg_no": "Grand Total", "distance_km": s["total_distance"], "max_speed": s["max_speed"],
           "sv_city": s["sv_city"], "sv_highway": s["sv_highway"], "sv_motorway": s["sv_motorway"], "total_sv": s["total_sv"],
           "harsh_braking": s["harsh_braking"], "harsh_accel": s["harsh_accel"], "tampering": s["tampering"],
           "fatigue": s["fatigue"], "night_km": s["night_km"],
           "night_pct": round(s["night_km"] / s["total_distance"], 2) if s["total_distance"] else 0,
           "total_violations": s["total_violations"]}
    for c, (_h, key, fmt, _w) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=total, column=c, value=tot.get(key, "-"))
        cell.font = Font(name="Calibri", bold=True, color=_argb(NAVY))
        cell.fill = _fill(LABEL_BG)
        cell.alignment = CENTER
        if fmt:
            cell.number_format = fmt
    for c, (_h, _k, _f, width) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(c)].width = width

    # ---- Audit_Logs -----------------------------------------------------------------------
    al = wb.create_sheet("Audit_Logs")
    _band(al, 1, f"Audit Logs - {'Daily Report' if single else ('Monthly Report' if month else 'Report')} ({period})", NAVY, 14, "FFFFFF")
    _header_row(al, 3, ["device_name", "time", "message", "speed", "latitude", "longitude", "location"])
    evs = sorted(events, key=lambda e: (e["reg_no"], e["event_time"]))
    for r, e in enumerate(evs, start=4):
        try:
            when = datetime.fromisoformat(str(e["event_time"]).replace("T", " ")[:19])
        except ValueError:
            when = e["event_time"]
        lat, lon = e.get("latitude"), e.get("longitude")
        vals = [e["reg_no"], when, e["raw_message"], e["speed"], lat, lon,
                f'=HYPERLINK("https://maps.google.com/maps?q={lat},{lon}", "View Location")' if lat is not None and lon is not None else ""]
        for c, v in enumerate(vals, start=1):
            cell = al.cell(row=r, column=c, value=v)
            cell.font = Font(name="Calibri", color=_argb(LINK), underline="single") if c == 7 else Font(name="Calibri")
            cell.alignment = CENTER
            if c == 2 and isinstance(v, datetime):
                cell.number_format = "yyyy-mm-dd h:mm:ss"
    for col, width in (("A", 14), ("B", 27.4), ("C", 39), ("D", 9), ("E", 14), ("F", 14), ("G", 15)):
        al.column_dimensions[col].width = width

    wb.active = 0   # opens on Dashboard
    ws.sheet_view.tabSelected = True
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
