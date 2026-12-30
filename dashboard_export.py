"""
Management dashboard workbook
=============================
Rebuilds the "Unilever Violations - Dashboard" workbook from any frozen portal report.

The hand-made version of that workbook was a one-off: someone exported a Wialon notification list for
16-17 September, pasted it into a sheet, parsed a Region out of each event text, marked every row
Genuine or False by hand, and wrote COUNTIF tables to drive four charts. Everything in it except the
Genuine/False judgement is already in the portal, so this module reproduces the same three sheets for
whatever period the portal has loaded:

  Dashboard        headline numbers and the four charts
  Violation Data   one row per violation, same fourteen columns as the original, plus coordinates
                   and the fatigue timings the original had no way to carry
  Summary          the COUNTIF tables the charts read

Remarks (Genuine / False) is a reviewer's decision, not something Wialon reports, and nothing in the
data predicts it - in the original workbook the same vehicle and event type was marked both ways, and a
109 km/h overspeed was dismissed while an 86 km/h one was upheld. It is filled from the reviews made in
the portal and left empty (with a dropdown) where none was made. Change it and every number and chart
follows, because the workbook keeps the formulas live rather than pasting values.
"""

import io
import re
from collections import Counter

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.chart.data_source import NumFmt
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.text import RichText
from openpyxl.drawing.text import CharacterProperties, Paragraph, ParagraphProperties
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from regions import ALIASES, CITIES, UNASSIGNED, city_in, group_region  # noqa: F401  (shared with the portal)
from dashboard_data import OVERSPEED_TYPES, build as dashboard_build, speed_of   # the portal dashboard's own figures
from theme import UNILEVER_TOKENS

# Wialon writes the region into the notification text as "Region: <name>" before the verb, sometimes with
# no space: "CCJ-123-Region: Karachitriggered Seat Belt ...", "CCF-480 -Region: Islamabad recorded 93 km/h".
REGION_IN_TEXT = re.compile(r"Region:\s*(.*?)\s*(?:triggered|recorded)\b")
# Palette: Space Cadet (#25344F), Slate Gray (#617891), Tan (#D5B893), Coffee (#6F4D38), Caput Mortuum (#632024)
SPACE_CADET = "25344F"
LIGHT_TAN = "F5EFE6"
SLATE_GRAY = "617891"
GREY = "617891"
THIN = Side(style="thin", color="C3D0DE")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
REMARKS = {"GENUINE": "Genuine", "FALSE": "False"}   # portal review verdict -> Remarks column
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

NO_REGION = "No region set"                          # as the portal words it: not a region, so in no chart
# The portal dashboard's chart colours (dashboard_page.py VERDICT_COLORS, TYPE_COLORS)
VERDICT_TOKENS = {"Genuine": "ok", "False": "danger", "Pending": "edge2"}
TYPE_TOKENS = {"OVERSPEED": "danger", "OVERSPEED_HIGHWAY": "warn", "OVERSPEED_MOTORWAY": "danger-deep",
               "FATIGUE_DRIVING": "plum", "NIGHT_DRIVING": "info", "SEAT_BELT_DISCONNECTED": "teal",
               "DELAY_DRIVER_SEAT_BELT": "coffee", "SEAT_BELT_IGNITION_OFF": "slate"}
HIDE_ZERO = '0;-0;;'                                 # bar labels take the cells' format: no "0" on empty segments


CHART_WIDTH = 16.6                                   # cm: nine of the Dashboard sheet's columns, half its width


def token(name):
    return UNILEVER_TOKENS[name].lstrip("#")


def region_of(violation):
    """(region as written, grouped city, where it came from) for one violation. The portal attaches the
    vehicle's own region (from its Wialon record); without that, the Region tag in the alert text."""
    if violation.get("vehicle_region") == UNASSIGNED:
        return violation.get("vehicle_region_raw") or NO_REGION, NO_REGION, violation.get("vehicle_region_source") or "Not set in Wialon"
    if violation.get("vehicle_region"):
        return (violation.get("vehicle_region_raw") or violation["vehicle_region"],
                violation["vehicle_region"], violation.get("vehicle_region_source") or "Vehicle record")
    match = REGION_IN_TEXT.search(violation.get("details") or "")
    if match and match.group(1):
        raw = match.group(1).strip()
        return raw, group_region(raw) or raw, "Event text"
    city = city_in(violation.get("location") or violation.get("address") or "")
    if city:                                 # no tag in the text: read the city off the address
        return "(not in event text) " + city, city, "Derived from Location"
    return "(unknown)", "Unknown", "Not stated"


def date_parts(stamp):
    """'2026-09-16 16:07:35' -> ('16-Sep-2026', '16-Sep-2026 16:07:35', 16)."""
    text = str(stamp or "")
    try:
        month, day, hour = int(text[5:7]), int(text[8:10]), int(text[11:13])
        date = "%02d-%s-%s" % (day, MONTHS[month - 1], text[0:4])
        return date, date + " " + text[11:19], hour
    except (ValueError, IndexError):
        return text, text, None


def sheet_head(ws, titles, widths):
    for index, (title, width) in enumerate(zip(titles, widths), 1):
        cell = ws.cell(row=1, column=index, value=title)
        cell.font = Font(name="Arial", size=11, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=SPACE_CADET)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.row_dimensions[1].height = 30


def table_head(ws, row, col, titles, widths):
    for offset, (title, width) in enumerate(zip(titles, widths)):
        cell = ws.cell(row=row, column=col + offset, value=title)
        cell.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=SPACE_CADET)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(col + offset)].width = width


DATA_COLUMNS = [
    ("S.No", 7, "center", False, "0"),
    ("Vehicle", 15, "center", False, None),
    ("Driver", 24, "left", False, None),
    ("Event time", 22, "center", False, None),
    ("Date", 14, "center", False, None),
    ("Hour", 7, "center", False, "0"),
    ("Event name", 30, "left", False, None),
    ("Remarks", 13, "center", False, None),
    ("Region", 28, "left", False, None),
    ("Region (Grouped)", 18, "left", False, None),
    ("Region Source", 18, "center", False, None),
    ("Speed (km/h)", 12, "center", False, "0"),
    ("Location", 46, "left", True, None),
    ("Event text", 80, "left", True, None),
    ("Latitude", 12, "center", False, "0.000000"),
    ("Longitude", 12, "center", False, "0.000000"),
    ("Continuous Drive (min)", 15, "center", False, "0.0"),
    ("Day / Night", 11, "center", False, None),
    ("Rest Taken (min)", 13, "center", False, "0.0"),
]
# Last, so the Summary formulas' column letters stay where they are; only for a fleet with seat belt sensors
SEATBELT_COLUMN = ("Seatbelt", 14, "center", False, None)


def horizontal_bars(chart, chart_title, position, height):
    """A horizontal bar chart that shows what the page shows: every region name, the value axis, and
    the number on each bar (openpyxl hides both axes unless told otherwise)."""
    chart.title = chart_title
    chart.title.overlay = False                      # the title above the bars, not on the top one
    chart.height, chart.width, chart.style = height, CHART_WIDTH, 2
    chart.type = "bar"
    chart.gapWidth = 45
    chart.x_axis.delete = False                      # region names
    chart.y_axis.delete = False                      # the count scale
    chart.x_axis.scaling.orientation = "maxMin"      # biggest region on top, as on the page
    chart.y_axis.crosses = "max"                     # ... with the scale along the bottom
    chart.x_axis.title = chart.y_axis.title = None
    chart.y_axis.majorGridlines = None
    chart.y_axis.numFmt = NumFmt(formatCode="0", sourceLinked=False)   # the scale reads 0, not the cells' blank
    small = lambda size, bold=False: RichText(p=[Paragraph(pPr=ParagraphProperties(   # noqa: E731
        defRPr=CharacterProperties(sz=size, b=bold)), endParaRPr=CharacterProperties(sz=size))])
    chart.x_axis.txPr = small(800)
    chart.y_axis.txPr = small(800)
    chart.dataLabels = DataLabelList()
    chart.dataLabels.showVal = True                  # the number alone: Excel adds the series and
    chart.dataLabels.showSerName = chart.dataLabels.showCatName = False   # region name unless told not to
    chart.dataLabels.showLegendKey = chart.dataLabels.showPercent = False
    chart.dataLabels.position = position
    chart.dataLabels.txPr = small(800, True)
    return chart


def build_workbook(payload, type_labels, fleet_label="Unilever", seatbelt=False):
    """payload is the portal's report_payload(); type_labels is key -> label; seatbelt adds the seat belt
    state at each violation as the Violation Data sheet's last column. Returns workbook bytes."""
    columns = DATA_COLUMNS + ([SEATBELT_COLUMN] if seatbelt else [])
    violations = sorted((v for item in payload["vehicles"] for v in item["violations"]),
                        key=lambda v: v["time_unix"])
    present = {v["type"] for v in violations}          # as on the page: only the types that occurred
    types = [k for k in type_labels if k in present] or list(type_labels)
    labels = [type_labels[k] for k in types]
    figures = dashboard_build(violations, [{"key": k, "label": v} for k, v in type_labels.items()])["cards"]
    wb = Workbook()

    # ------------------------------------------------------------------ Violation Data
    data = wb.create_sheet("Violation Data")
    sheet_head(data, [c[0] for c in columns], [c[1] for c in columns])
    band = PatternFill("solid", fgColor=LIGHT_TAN)
    for number, vio in enumerate(violations, start=2):
        telemetry = vio.get("telemetry") or {}
        date, stamp, hour = date_parts(vio.get("time"))
        raw_region, grouped, source = region_of(vio)
        location, details = vio.get("location", ""), vio.get("details", "")
        values = [number - 1, vio.get("vehicle", "Unknown"), vio.get("driver", "Unassigned"),
                  stamp, date, hour, vio.get("type_label", vio.get("type")), REMARKS.get(vio.get("verdict")),
                  raw_region, grouped, source, speed_of(vio),
                  location, details, vio.get("lat"), vio.get("lon"),
                  vio.get("continuous_drive_minutes"), vio.get("period"), vio.get("rest_minutes")]
        if seatbelt:
            values.append(telemetry.get("seatbelt"))
        for index, (value, column) in enumerate(zip(values, columns), 1):
            _title, _width, align, wrap, fmt = column
            cell = data.cell(row=number, column=index, value=value)
            cell.font = Font(name="Arial", size=10)
            cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
            cell.border = BORDER
            if fmt and isinstance(value, (int, float)):
                cell.number_format = fmt
            if number % 2 == 0:
                cell.fill = band
        lines = max(len(str(details)) / 78.0, len(str(location)) / 44.0, 1)
        data.row_dimensions[number].height = 16 * min(int(lines) + (1 if lines % 1 else 0), 4)

    last = max(len(violations) + 1, 2)
    review = DataValidation(type="list", formula1='"Genuine,False"', allow_blank=True,
                            promptTitle="Review",
                            prompt="Mark the event Genuine or False. Every number and chart on the "
                                   "Dashboard follows this column.")
    data.add_data_validation(review)
    review.add("H2:H" + str(last))
    data.auto_filter.ref = "A1:" + get_column_letter(len(columns)) + str(last)
    data.freeze_panes = "A2"
    data.print_title_rows = "1:1"
    data.page_setup.orientation = "landscape"
    data.page_setup.fitToWidth = 1
    data.page_setup.fitToHeight = 0
    data.sheet_properties.pageSetUpPr.fitToPage = True
    data.sheet_view.showGridLines = False

    # ------------------------------------------------------------------ Summary
    def rng(col):
        return "'Violation Data'!$%s$2:$%s$%d" % (col, col, last)

    def judged(col, cell, verdict):
        return ('=SUMPRODUCT(--EXACT(%s,%s),--EXACT(UPPER(%s&""),"%s"))'
                % (rng(col), cell, rng("H"), verdict))

    summary = wb.create_sheet("Summary")
    by_region = Counter(region_of(v)[1] for v in violations)
    regions = sorted(by_region, key=lambda r: (r == NO_REGION, -by_region[r], r)) or [NO_REGION]
    named = [r for r in regions if r != NO_REGION]
    plates = [v for v, _ in Counter(v.get("vehicle", "Unknown") for v in violations).most_common(10)] or ["-"]

    for title, col in [("Violations by Region", 1), ("Violations by Event Type", 6),
                       ("Top 10 Vehicles by Violations", 11), ("Hourly Violation Pattern", 14),
                       ("Region x Event Type", 17)]:
        head = summary.cell(row=1, column=col, value=title)
        head.font = Font(name="Arial", size=12, bold=True, color=SPACE_CADET)

    table_head(summary, 2, 1, ["Region", "Genuine", "False", "Pending", "Total"], [22, 11, 11, 11, 11])
    for i, region in enumerate(regions, start=3):
        summary.cell(row=i, column=1, value=region)
        summary.cell(row=i, column=2, value=judged("J", "$A%d" % i, "GENUINE"))
        summary.cell(row=i, column=3, value=judged("J", "$A%d" % i, "FALSE"))
        summary.cell(row=i, column=4, value="=$E%d-$B%d-$C%d" % (i, i, i))
        summary.cell(row=i, column=5, value="=COUNTIF(%s,$A%d)" % (rng("J"), i))

    table_head(summary, 2, 6, ["Event Type", "Genuine", "False", "Pending", "Total"], [30, 11, 11, 11, 11])
    for i, label in enumerate(labels, start=3):
        summary.cell(row=i, column=6, value=label)
        summary.cell(row=i, column=7, value=judged("G", "$F%d" % i, "GENUINE"))
        summary.cell(row=i, column=8, value=judged("G", "$F%d" % i, "FALSE"))
        summary.cell(row=i, column=9, value="=$J%d-$G%d-$H%d" % (i, i, i))
        summary.cell(row=i, column=10, value="=COUNTIF(%s,$F%d)" % (rng("G"), i))

    table_head(summary, 2, 11, ["Vehicle", "Violations"], [16, 12])
    for i, plate in enumerate(plates, start=3):
        summary.cell(row=i, column=11, value=plate)
        summary.cell(row=i, column=12, value="=COUNTIF(%s,$K%d)" % (rng("B"), i))

    table_head(summary, 2, 14, ["Hour", "Violations"], [10, 12])
    for hour in range(24):
        summary.cell(row=3 + hour, column=14, value="%02d:00" % hour)
        summary.cell(row=3 + hour, column=15, value="=COUNTIF(%s,%d)" % (rng("F"), hour))

    table_head(summary, 2, 17, ["Region"] + labels, [22] + [16] * len(labels))
    for i, region in enumerate(regions, start=3):
        summary.cell(row=i, column=17, value=region)
        for j in range(len(labels)):
            letter = get_column_letter(18 + j)
            summary.cell(row=i, column=18 + j,
                         value="=COUNTIFS(%s,$Q%d,%s,%s$2)" % (rng("J"), i, rng("G"), letter))

    for row in summary.iter_rows(min_row=3):
        for cell in row:
            if cell.value is not None:
                cell.font = Font(name="Arial", size=10)
                cell.alignment = Alignment(vertical="center",
                                           horizontal="left" if cell.column in (1, 6, 11, 17) else "center")
                cell.border = BORDER
                if cell.column in (7, 8, 9):
                    cell.number_format = HIDE_ZERO
    summary.sheet_view.showGridLines = False

    # ------------------------------------------------------------------ Dashboard
    dash = wb.active
    dash.title = "Dashboard"
    region_end, type_end = 2 + max(len(named), 1), 2 + len(labels)     # vehicles with no region are in no chart

    title = dash.cell(row=1, column=1, value=f"{fleet_label.upper()} FLEET - DRIVER VIOLATION DASHBOARD")
    title.font = Font(name="Arial", size=20, bold=True, color=SPACE_CADET)
    dash.merge_cells("A1:R1")
    subtitle = dash.cell(row=3, column=1, value=(
        "Reporting period: %s - %s PKT  (%s)   |   Generated %s PKT"
        % (payload["from"], payload["to"], payload["label"], payload["generated_at"])))
    subtitle.font = Font(name="Arial", size=10, italic=True, color=GREY)
    dash.merge_cells("A3:R3")

    # the average is over overspeed alerts alone, as on the page: not the speed at a seat belt alert
    overspeed = ",".join('"%s"' % type_labels[k] for k in OVERSPEED_TYPES if k in type_labels) or '""'
    cards = [
        ("TOTAL EVENTS", "=COUNTA(%s)" % rng("A"), "0"),
        ("GENUINE", '=SUMPRODUCT(--EXACT(UPPER(%s&""),"GENUINE"))' % rng("H"), "0"),
        ("FALSE", '=SUMPRODUCT(--EXACT(UPPER(%s&""),"FALSE"))' % rng("H"), "0"),
        ("PENDING REVIEW", "=$A$6-$C$6-$E$6", "0"),
        ("GENUINE %", '=IF($A$6=0,"no events",$C$6/$A$6)', "0.0%"),
        ("VEHICLES INVOLVED", '=SUMPRODUCT((%s<>"")/COUNTIF(%s,%s&""))' % (rng("B"), rng("B"), rng("B")), "0"),
        ("REGIONS", '=SUMPRODUCT((%s<>"")*(%s<>"%s")/COUNTIF(%s,%s&""))'
         % (rng("J"), rng("J"), NO_REGION, rng("J"), rng("J")), "0"),
        ("MAX SPEED (km/h)", "=IFERROR(MAX(%s),0)" % rng("L"), "0"),
        ("AVG O/S SPEED (km/h)", '=IFERROR(ROUND(SUMPRODUCT(SUMIFS(%s,%s,{%s}))/SUMPRODUCT(COUNTIFS(%s,{%s},%s,"<>")),1),"-")'
         % (rng("L"), rng("G"), overspeed, rng("G"), overspeed, rng("L")), "0.0"),
    ]
    for index, (label, formula, fmt) in enumerate(cards):
        col = 1 + index * 2
        letter, letter2 = get_column_letter(col), get_column_letter(col + 1)
        dash.merge_cells("%s5:%s5" % (letter, letter2))
        dash.merge_cells("%s6:%s6" % (letter, letter2))
        head = dash.cell(row=5, column=col, value=label)
        head.font = Font(name="Arial", size=9, bold=True, color="FFFFFF")
        head.fill = PatternFill("solid", fgColor=SPACE_CADET)
        head.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        value = dash.cell(row=6, column=col, value=formula)
        value.font = Font(name="Arial", size=18, bold=True, color=SPACE_CADET)
        value.fill = PatternFill("solid", fgColor=LIGHT_TAN)
        value.alignment = Alignment(horizontal="center", vertical="center")
        value.number_format = fmt
        for row in (5, 6):
            for offset in (0, 1):
                dash.cell(row=row, column=col + offset).border = BORDER
    dash.row_dimensions[5].height = 26
    dash.row_dimensions[6].height = 34
    for col in range(1, 19):
        dash.column_dimensions[get_column_letter(col)].width = 9.5

    top, unset = figures["max_speed_at"], by_region.get(NO_REGION, 0)
    note = dash.cell(row=7, column=1, value=" · ".join(filter(None, [
        "Max speed: %s, %s, %s PKT" % (top["vehicle"], top["type"], top["time"]) if top else "",
        "%d violation(s) from vehicles with no region set in Wialon are not in the region charts" % unset if unset else ""])))
    note.font = Font(name="Arial", size=9, italic=True, color=GREY)
    dash.merge_cells("A7:R7")

    height = max(9.5, 0.62 * max(len(named), len(labels)) + 2.5)           # room for every name
    below = 9 + int(height / 0.529) + 2                                    # the first row under those charts

    region_chart = BarChart()
    region_chart.add_data(Reference(summary, min_col=5, min_row=2, max_row=region_end), titles_from_data=True)
    region_chart.set_categories(Reference(summary, min_col=1, min_row=3, max_row=region_end))
    horizontal_bars(region_chart, "Total Violations by Region", "outEnd", height)
    region_chart.legend = None
    region_chart.series[0].graphicalProperties.solidFill = token("brand")
    if named:
        dash.add_chart(region_chart, "A9")

    type_chart = BarChart()
    type_chart.grouping, type_chart.overlap = "stacked", 100
    type_chart.add_data(Reference(summary, min_col=7, max_col=9, min_row=2, max_row=type_end), titles_from_data=True)
    type_chart.set_categories(Reference(summary, min_col=6, min_row=3, max_row=type_end))
    horizontal_bars(type_chart, "Event Type - Genuine vs False", "ctr", height)
    type_chart.legend.position, type_chart.legend.overlay = "t", False
    for series, name in zip(type_chart.series, ("Genuine", "False", "Pending")):
        series.graphicalProperties.solidFill = token(VERDICT_TOKENS[name])
    dash.add_chart(type_chart, "J9")

    def upright(chart, chart_title):
        chart.title = chart_title
        chart.title.overlay = False
        chart.height, chart.width, chart.style = 9.5, CHART_WIDTH, 2
        chart.x_axis.delete = chart.y_axis.delete = False                  # openpyxl hides both otherwise
        chart.y_axis.numFmt = NumFmt(formatCode="0", sourceLinked=False)
        return chart

    hourly = upright(LineChart(), "Violations by Hour of Day")
    hourly.add_data(Reference(summary, min_col=15, min_row=2, max_row=26), titles_from_data=True)
    hourly.set_categories(Reference(summary, min_col=14, min_row=3, max_row=26))
    hourly.legend = None
    hourly.series[0].graphicalProperties.line.solidFill = token("brand")
    dash.add_chart(hourly, "A%d" % below)

    mix = upright(BarChart(), "Region-wise Violation Mix by Event Type")
    mix.type, mix.grouping, mix.overlap = "col", "stacked", 100
    mix.add_data(Reference(summary, min_col=18, max_col=17 + len(labels), min_row=2, max_row=region_end),
                 titles_from_data=True)
    mix.set_categories(Reference(summary, min_col=17, min_row=3, max_row=region_end))
    mix.legend.position, mix.legend.overlay = "t", False                   # clear of the slanted region names
    for series, key in zip(mix.series, types):
        series.graphicalProperties.solidFill = token(TYPE_TOKENS.get(key, "ink3"))
    if named:
        dash.add_chart(mix, "J%d" % below)

    dash.sheet_view.showGridLines = False
    dash.print_area = "A1:R%d" % (below + 19)
    dash.page_setup.orientation = "landscape"
    dash.page_setup.fitToWidth = 1
    dash.page_setup.fitToHeight = 1
    dash.sheet_properties.pageSetUpPr.fitToPage = True

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream.getvalue()


# ---------------------------------------------------------------------- fleet dashboard (SOS)
# SOS does not review violations, so its workbook follows its own dashboard rather than the Genuine/False
# one above: fleet cards (total, reporting, not reporting, regions, speeds), the two charts, and the
# reporting and not-reporting vehicles on sheets of their own. The numbers are the portal's, as values.

def _cells(ws, row, values, fmts=None, band=False, bold=False):
    for col, value in enumerate(values, 1):
        cell = ws.cell(row=row, column=col, value=value)
        cell.font = Font(name="Arial", size=10, bold=bold)
        cell.alignment = Alignment(vertical="center", horizontal="left" if isinstance(value, str) else "center")
        cell.border = BORDER
        if fmts and fmts[col - 1] and isinstance(value, (int, float)):
            cell.number_format = fmts[col - 1]
        if band:
            cell.fill = PatternFill("solid", fgColor=LIGHT_TAN)


def _silent_for(last_unix, now):
    if not last_unix:
        return "never"
    minutes = max(0, int((now - last_unix) // 60))
    if minutes < 60:
        return "%d min" % minutes
    hours = minutes // 60
    return "%d h %02d min" % (hours, minutes % 60) if hours < 48 else "%d days" % (hours // 24)


def _vehicle_sheet(wb, title, rows, counts, now, drivers):
    ws = wb.create_sheet(title)
    heads = ["S.No", "Vehicle", "Region"] + (["Driver"] if drivers else []) + \
            ["Last message (PKT)", "Silent for", "Violations in period"]
    sheet_head(ws, heads, [7, 16, 22] + ([24] if drivers else []) + [22, 14, 14])
    for n, v in enumerate(rows, 1):
        values = [n, v["vehicle"], v["region"]] + ([v.get("driver") or "Unassigned"] if drivers else []) + \
                 [v.get("last") or "no message", _silent_for(v.get("last_unix"), now),
                  counts.get(v.get("vehicle_id"), 0)]
        _cells(ws, n + 1, values, [None] * len(values), band=n % 2 == 0)
        ws.cell(row=n + 1, column=1).alignment = Alignment(horizontal="center")
    ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(heads)), max(len(rows) + 1, 2))
    ws.freeze_panes = "A2"
    ws.sheet_view.showGridLines = False
    return ws


def build_fleet_workbook(payload, types, fleet, fleet_label="SOS", max_plausible_kmh=None, seatbelt=False):
    """payload: report_payload(); types: the tenant's violation_types; fleet: fleet_status_payload().
    Sheets: Dashboard, Reporting, Not Reporting, Violation Data, Summary. Returns workbook bytes."""
    import time

    violations = sorted((v for item in payload["vehicles"] for v in item["violations"]),
                        key=lambda v: v["time_unix"])
    dash_data = dashboard_build(violations, types, max_plausible_kmh)
    c = dash_data["cards"]
    counts = Counter(v.get("vehicle_id") for v in violations)
    now = time.time()
    unassigned_label = lambda r: NO_REGION if r == UNASSIGNED else r     # noqa: E731

    every = [dict(v, region=unassigned_label(r["region"])) for r in fleet.get("by_region", [])
             for v in r.get("vehicles", [])]
    drivers = any(v.get("driver") for v in every)
    reporting = sorted((v for v in every if v.get("reporting")), key=lambda v: (v["region"], v["vehicle"]))
    silent = sorted((v for v in every if not v.get("reporting")), key=lambda v: (v.get("last_unix") or 0))
    named_fleet = [r for r in fleet.get("by_region", []) if r["region"] != UNASSIGNED]

    wb = Workbook()
    dash = wb.active
    dash.title = "Dashboard"
    _vehicle_sheet(wb, "Reporting", reporting, counts, now, drivers)
    _vehicle_sheet(wb, "Not Reporting", silent, counts, now, drivers)

    # ------------------------------------------------------------------ Violation Data (no Remarks)
    columns = [col for col in DATA_COLUMNS if col[0] != "Remarks"] + ([SEATBELT_COLUMN] if seatbelt else [])
    data = wb.create_sheet("Violation Data")
    sheet_head(data, [col[0] for col in columns], [col[1] for col in columns])
    for number, vio in enumerate(violations, start=2):
        date, stamp, hour = date_parts(vio.get("time"))
        raw_region, grouped, source = region_of(vio)
        location, details = vio.get("location", ""), vio.get("details", "")
        values = [number - 1, vio.get("vehicle", "Unknown"), vio.get("driver", "Unassigned"),
                  stamp, date, hour, vio.get("type_label", vio.get("type")),
                  raw_region, grouped, source, speed_of(vio),
                  location, details, vio.get("lat"), vio.get("lon"),
                  vio.get("continuous_drive_minutes"), vio.get("period"), vio.get("rest_minutes")]
        if seatbelt:
            values.append((vio.get("telemetry") or {}).get("seatbelt"))
        for index, (value, column) in enumerate(zip(values, columns), 1):
            _title, _width, align, wrap, fmt = column
            cell = data.cell(row=number, column=index, value=value)
            cell.font = Font(name="Arial", size=10)
            cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
            cell.border = BORDER
            if fmt and isinstance(value, (int, float)):
                cell.number_format = fmt
            if number % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=LIGHT_TAN)
        lines = max(len(str(details)) / 78.0, len(str(location)) / 44.0, 1)
        data.row_dimensions[number].height = 16 * min(int(lines) + (1 if lines % 1 else 0), 4)
    data.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(columns)), max(len(violations) + 1, 2))
    data.freeze_panes = "A2"
    data.sheet_view.showGridLines = False

    # ------------------------------------------------------------------ Summary (the charts' tables)
    summary = wb.create_sheet("Summary")
    summary.cell(row=1, column=1, value="Reporting Fleet by Region").font = Font(name="Arial", size=12, bold=True, color=SPACE_CADET)
    table_head(summary, 2, 1, ["Region", "Reporting", "Not reporting", "Total"], [22, 12, 14, 10])
    fleet_rows = named_fleet + [r for r in fleet.get("by_region", []) if r["region"] == UNASSIGNED]
    for i, r in enumerate(fleet_rows, start=3):
        # zero shows as "-": the bar labels take the cells' format, so an empty segment carries no "0"
        _cells(summary, i, [unassigned_label(r["region"]), r["reporting"], r["not_reporting"], r["total"]],
               [None, '0;-0;;', '0;-0;;', None])
    fleet_end = 2 + len(named_fleet)              # the chart leaves out vehicles with no region, as the portal

    summary.cell(row=1, column=6, value="Violations by Region").font = Font(name="Arial", size=12, bold=True, color=SPACE_CADET)
    table_head(summary, 2, 6, ["Region", "Violations", "Vehicles"], [22, 12, 10])
    vio_rows = dash_data["by_region"]
    named_vio = [r for r in vio_rows if r["region"] != UNASSIGNED]
    for i, r in enumerate(named_vio + [r for r in vio_rows if r["region"] == UNASSIGNED], start=3):
        for col, value in enumerate([unassigned_label(r["region"]), r["total"], r.get("vehicle_count", 0)], 6):
            cell = summary.cell(row=i, column=col, value=value)
            cell.font = Font(name="Arial", size=10)
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="left" if col == 6 else "center")
    vio_end = 2 + len(named_vio)
    summary.sheet_view.showGridLines = False

    # ------------------------------------------------------------------ Dashboard
    title = dash.cell(row=1, column=1, value=f"{fleet_label.upper()} FLEET - DASHBOARD")
    title.font = Font(name="Arial", size=20, bold=True, color=SPACE_CADET)
    dash.merge_cells("A1:R1")
    subtitle = dash.cell(row=3, column=1, value=(
        "Violations: %s - %s PKT  (%s)   |   Fleet read %s PKT; reporting = a message in the last %s minutes"
        % (payload["from"], payload["to"], payload["label"], fleet.get("read_at") or "-", fleet.get("window_min"))))
    subtitle.font = Font(name="Arial", size=10, italic=True, color=GREY)
    dash.merge_cells("A3:R3")

    speed_note = (" · %d alert(s) above %s km/h left out (GPS jumps)" % (c["implausible_speeds"], max_plausible_kmh)
                  if c.get("implausible_speeds") else "")
    cards = [
        ("TOTAL FLEET", fleet.get("total"), "0"),
        ("REPORTING", fleet.get("reporting"), "0"),
        ("NOT REPORTING", fleet.get("not_reporting"), "0"),
        ("REGIONS", len(named_fleet), "0"),
        ("TOTAL VIOLATIONS", c["total"], "0"),
        ("MAX SPEED (km/h)", c["max_speed"], "0"),
        ("AVG O/S SPEED (km/h)", c["avg_overspeed"], "0.0"),
    ]
    for index, (label, value_, fmt) in enumerate(cards):
        col = 1 + index * 2
        letter, letter2 = get_column_letter(col), get_column_letter(col + 1)
        dash.merge_cells("%s5:%s5" % (letter, letter2))
        dash.merge_cells("%s6:%s6" % (letter, letter2))
        head = dash.cell(row=5, column=col, value=label)
        head.font = Font(name="Arial", size=9, bold=True, color="FFFFFF")
        head.fill = PatternFill("solid", fgColor=SPACE_CADET)
        head.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        value = dash.cell(row=6, column=col, value=value_ if value_ is not None else "-")
        value.font = Font(name="Arial", size=18, bold=True, color=SPACE_CADET)
        value.fill = PatternFill("solid", fgColor=LIGHT_TAN)
        value.alignment = Alignment(horizontal="center", vertical="center")
        value.number_format = fmt
        for row in (5, 6):
            for offset in (0, 1):
                dash.cell(row=row, column=col + offset).border = BORDER
    top = c.get("max_speed_at")
    note = dash.cell(row=7, column=1, value=(
        ("Max speed: %s, %s, %s PKT" % (top["vehicle"], top["type"], top["time"]) if top else "") + speed_note))
    note.font = Font(name="Arial", size=9, italic=True, color=GREY)
    dash.merge_cells("A7:R7")
    dash.row_dimensions[5].height = 26
    dash.row_dimensions[6].height = 34
    for col in range(1, 19):
        dash.column_dimensions[get_column_letter(col)].width = 9.5

    height = max(9.5, 0.62 * max(len(named_fleet), len(named_vio), 1) + 2.5)   # room for every region name

    fleet_chart = BarChart()
    fleet_chart.grouping, fleet_chart.overlap = "stacked", 100
    fleet_chart.add_data(Reference(summary, min_col=2, max_col=3, min_row=2, max_row=max(fleet_end, 3)),
                         titles_from_data=True)
    fleet_chart.set_categories(Reference(summary, min_col=1, min_row=3, max_row=max(fleet_end, 3)))
    horizontal_bars(fleet_chart, "Reporting Fleet by Region", "ctr", height)
    fleet_chart.legend.position = "t"                 # below the title, clear of the scale
    fleet_chart.legend.overlay = False                # its own room, not on the first bar
    fleet_chart.series[0].graphicalProperties.solidFill = "1F7A4D"
    fleet_chart.series[1].graphicalProperties.solidFill = "B5B5B0"
    dash.add_chart(fleet_chart, "A9")

    vio_chart = BarChart()
    vio_chart.add_data(Reference(summary, min_col=7, min_row=2, max_row=max(vio_end, 3)), titles_from_data=True)
    vio_chart.set_categories(Reference(summary, min_col=6, min_row=3, max_row=max(vio_end, 3)))
    horizontal_bars(vio_chart, "Violations by Region", "outEnd", height)
    vio_chart.legend = None
    vio_chart.series[0].graphicalProperties.solidFill = "8C1D18"
    dash.add_chart(vio_chart, "J9")

    dash.sheet_view.showGridLines = False
    dash.page_setup.orientation = "landscape"
    dash.page_setup.fitToWidth = 1
    dash.page_setup.fitToHeight = 0
    dash.sheet_properties.pageSetUpPr.fitToPage = True

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream.getvalue()
