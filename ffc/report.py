"""Excel report in the client's own workbook layout (FAUJI FERTILIZER - Unified Fleet Safety Dashboard):
three sheets, no charts. One builder, so the dashboard download and every e-mail attachment are the same file.

    Dashboard   title, report date, two KPI blocks, then the vehicle table with a Grand Total row and the disclaimer;
                each registration links to its first row on Audit_Logs
    Audit_Logs  every violation event (device, time, message, speed, lat, lon, Google Maps link)
    Legend      what counts as each violation, and the disclaimer

The sample's Metadata sheet (the vehicle master) is left out: the Dashboard table already carries those columns.
Colours, fonts, number formats and column widths follow sample/FFC_Fleet_Safety_Dashboard_03-Nov-2026.xlsx.
"""
import io
from copy import copy
from datetime import datetime, timedelta

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink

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
    ("Violations per 100 KM", "per_100km", "0.00", 21),
    *([("Safety Score", "safety_score", "0", 13)] if dbm.SAFETY_SCORE_ENABLED else []),
    ("Reporting Status", "reporting_status", None, 17),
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


def period_name(d_from, d_to):
    """Daily / Fortnightly / Monthly, or '' for any other range."""
    a, b = datetime.strptime(d_from, "%Y-%m-%d"), datetime.strptime(d_to, "%Y-%m-%d")
    if a == b:
        return "Daily"
    if _whole_month(d_from, d_to):
        return "Monthly"
    if (a.year, a.month) == (b.year, b.month) and ((a.day, b.day) == (1, 15) or (a.day == 16 and (b + timedelta(days=1)).day == 1)):
        return "Fortnightly"
    return ""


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


def km_value(km):
    """Whole km, but one decimal under 1 km: a vehicle that moved a little does not read as 0."""
    km = km or 0
    return round(km, 1) if 0 < km < 1 else round(km)


def _link(cell, sheet, ref, tip):
    cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'{sheet}'!{ref}", tooltip=tip)


def _disclaimer(ws, row, last_col):
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=last_col)
    c = ws.cell(row=row, column=1, value=f"{dbm.DISCLAIMER}{dbm.KAM_EMAIL}.")
    c.font = Font(name="Calibri", italic=True, color=_argb(LABEL_INK))
    c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    c.hyperlink = f"mailto:{dbm.KAM_EMAIL}"


def _ordered(rows, vehicles):
    """Vehicle master order (as uploaded); vehicles missing from the master go last."""
    pos = {v["reg_no"]: i for i, v in enumerate(vehicles or [])}
    return sorted(rows, key=lambda r: (pos.get(r["reg_no"], len(pos)), r["reg_no"]))


def build_list_xlsx(sheet, title, subtitle, headers, rows, widths):
    """A plain one-sheet list in the report's style (the non-reporting vehicles). A ("url", "text") cell is a link."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    for r, (text, fill, size) in enumerate(((title, NAVY, 14), (subtitle, NAVY2, 10)), start=1):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=len(headers))
        c = ws.cell(row=r, column=1, value=text)
        c.font, c.fill, c.alignment = Font(name="Calibri", size=size, bold=True, color=_argb("FFFFFF")), _fill(fill), LEFT
    _header_row(ws, 4, headers)
    r = 4
    for r, row in enumerate(rows, start=5):
        for c, value in enumerate(row, start=1):
            link = isinstance(value, tuple)
            cell = ws.cell(row=r, column=c, value=value[1] if link else value)
            cell.font = Font(name="Calibri", color=_argb(LINK), underline="single") if link else Font(name="Calibri")
            cell.alignment = CENTER
            if link:
                cell.hyperlink = value[0]
            if isinstance(value, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm"
    _disclaimer(ws, r + 2, len(headers))
    ws.row_dimensions[r + 2].height = 32
    for c, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(c)].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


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
    evs = sorted(events, key=lambda e: (e["reg_no"], e["event_time"]))
    audit_row, dash_row = {}, {}      # registration -> its first row on the other sheet
    for i, e in enumerate(evs, start=4):
        audit_row.setdefault(e["reg_no"], i)

    wb = Workbook()

    # ---- Dashboard ------------------------------------------------------------------------
    ws = wb.active
    ws.title = "Dashboard"
    kind = f"{period_name(d_from, d_to)} Fleet Safety Dashboard".strip()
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
        vals["distance_km"] = km_value(dist)
        vals["total_sv"] = row["sv_city"] + row["sv_highway"] + row["sv_motorway"]
        vals["night_km"] = round(row["night_km"] or 0)
        for key in ("per_100km", "safety_score"):
            vals[key] = "N/A" if row[key] is None else row[key]
        dash_row[row["reg_no"]] = r
        vals["night_pct"] = round((row["night_km"] or 0) / dist, 2) if dist else 0
        for c, (_h, key, fmt, _w) in enumerate(COLUMNS, start=1):
            cell = ws.cell(row=r, column=c, value=vals[key])
            cell.font = Font(name="Calibri", color=_argb(INK))
            cell.fill = _fill("FFFFFF")
            cell.alignment = CENTER
            if fmt:
                cell.number_format = "0.0" if key == "distance_km" and 0 < vals[key] < 1 else fmt
            if key == "reg_no" and row["reg_no"] in audit_row:
                _link(cell, "Audit_Logs", f"A{audit_row[row['reg_no']]}", "Open this vehicle's audit log")
                cell.font = Font(name="Calibri", color=_argb(LINK), underline="single")
            elif key == "reporting_status" and vals[key] == dbm.NOT_REPORTING:
                cell.font = Font(name="Calibri", bold=True, color=_argb(RED))

    total = r + 1
    tot = {"reg_no": "Grand Total", "distance_km": s["total_distance"], "max_speed": s["max_speed"],
           "sv_city": s["sv_city"], "sv_highway": s["sv_highway"], "sv_motorway": s["sv_motorway"], "total_sv": s["total_sv"],
           "harsh_braking": s["harsh_braking"], "harsh_accel": s["harsh_accel"], "tampering": s["tampering"],
           "fatigue": s["fatigue"], "night_km": s["night_km"],
           "night_pct": round(s["night_km"] / s["total_distance"], 2) if s["total_distance"] else 0,
           "total_violations": s["total_violations"], "per_100km": s["violations_per_100km"],
           "reporting_status": s["reporting_note"]}
    for c, (_h, key, fmt, _w) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=total, column=c, value=tot.get(key, "-"))
        cell.font = Font(name="Calibri", bold=True, color=_argb(NAVY))
        cell.fill = _fill(LABEL_BG)
        cell.alignment = CENTER
        if fmt:
            cell.number_format = fmt
    for c, (_h, _k, _f, width) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(c)].width = width
    _disclaimer(ws, total + 2, 8)

    # ---- Audit_Logs -----------------------------------------------------------------------
    al = wb.create_sheet("Audit_Logs")
    _band(al, 1, f"Audit Logs - {(period_name(d_from, d_to) + ' Report').strip()} ({period})", NAVY, 14, "FFFFFF")
    _header_row(al, 3, ["device_name", "time", "message", "speed", "latitude", "longitude", "location"])
    looks = {}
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
            look = (c, isinstance(v, datetime))
            if look not in looks:       # a month has 25,000+ rows: each kind of cell is styled once, then copied
                cell.font = Font(name="Calibri", color=_argb(LINK), underline="single") if c == 7 else Font(name="Calibri")
                cell.alignment = CENTER
                if look == (2, True):
                    cell.number_format = "yyyy-mm-dd h:mm:ss"
                looks[look] = copy(cell._style)
            cell._style = copy(looks[look])
            if c == 1 and v in dash_row and audit_row[v] == r:   # first row only: Excel allows 65,530 links a sheet
                _link(cell, "Dashboard", f"A{dash_row[v]}", "Back to this vehicle on the dashboard")
    for col, width in (("A", 14), ("B", 27.4), ("C", 39), ("D", 9), ("E", 14), ("F", 14), ("G", 15)):
        al.column_dimensions[col].width = width

    # ---- Legend ---------------------------------------------------------------------------
    lg = wb.create_sheet("Legend")
    _band(lg, 1, "Legend - how each figure is counted", NAVY, 14, "FFFFFF")
    _header_row(lg, 3, ["Item", "Criteria"])
    for r, (name, text) in enumerate(dbm.VIOLATION_CRITERIA, start=4):
        lg.cell(row=r, column=1, value=name).font = Font(name="Calibri", bold=True)
        lg.cell(row=r, column=2, value=text).font = Font(name="Calibri")
    _disclaimer(lg, r + 2, 2)
    lg.row_dimensions[r + 2].height = 32
    lg.column_dimensions["A"].width = 26
    lg.column_dimensions["B"].width = 110

    wb.active = 0   # opens on Dashboard
    ws.sheet_view.tabSelected = True
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
