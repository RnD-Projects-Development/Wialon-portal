"""FFC Unified Fleet Safety Dashboard - Flask application, served inside the Wialon portal.

The portal mounts this app at /fleet-safety (app.py, DispatcherMiddleware), so every path below sits under
that prefix and url_for() adds it. It runs in the portal's process, signs in through the portal's
accounts (ffc/auth.py) and keeps its data in the portal's Supabase project, schema ffc (ffc/db.py).

Pages   : /            dashboard (KPIs, charts, per-vehicle table)
          /vehicles    vehicle master (CSV upload, inline edit, export)
          /events      raw event explorer + CSV backfill
API     : see routes under /api/ (JSON). Write endpoints need header X-API-Key.
"""
import csv
import io
import os
import re
import threading
from datetime import datetime, date, timedelta
from functools import wraps

from flask import (Flask, abort, flash, g, has_request_context, jsonify, redirect,
                   render_template, request, send_file, session, url_for)

from urllib.parse import urlparse

from . import db as dbm
from .classify import normalize_event, parse_time
from . import auth
from . import emailer
from . import trakker_archive
from . import user_alerts
from .report import km_value

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
URL_PREFIX = "/fleet-safety"   # where the portal mounts this app (app.py)


def start_background_jobs(app):
    """The nightly Trakker archive, the report mail thread and the user alert thread. Each starts once per process; the portal
    calls this with its own jobs, only in the process that serves pages. FFC_BACKGROUND_JOBS=false in the
    environment keeps them all off (a PC running a copy next to the server, which would mail reports twice)."""
    # A development run (app.py's auto-reload) starts half-finished code the moment a file is saved. On
    # 2026-12-30 that mailed the client and fought the server over the archive, so there the jobs run only
    # when FFC_BACKGROUND_JOBS=true asks for them. The server (waitress) has no reloader and runs them as before.
    default = "false" if os.environ.get("WERKZEUG_RUN_MAIN") == "true" else "true"
    if os.environ.get("FFC_BACKGROUND_JOBS", default).strip().lower() in ("0", "false", "no", "off"):
        if not getattr(start_background_jobs, "_noted", False):
            start_background_jobs._noted = True
            print("[FFC] background jobs off (FFC_BACKGROUND_JOBS=false, or a development run): no Trakker archive, report e-mails or user alerts in this process")
        return
    trakker_archive.start_scheduler(app)
    emailer.start_worker(app)   # its own thread: a slow mail server never holds up the archive
    user_alerts.start_worker(app)


def create_app(test_config=None, start_jobs=True):
    """The FFC app. start_jobs=False leaves the nightly archive and mail threads off (tests, scripts);
    the portal decides, so they run only in the process that serves pages (see app.py)."""
    app = Flask(__name__)
    app.config.from_mapping(
        # only for flash messages; sign-in is the portal's own cookie
        SECRET_KEY=os.environ.get("FFC_SECRET_KEY") or os.environ.get("JWT_SECRET_KEY") or "dev-change-me",
        API_KEY=os.environ.get("FFC_API_KEY", ""),
        CUSTOMER_NAME=os.environ.get("FFC_CUSTOMER_NAME", "Fauji Fertilizer Company"),
        MAX_CONTENT_LENGTH=32 * 1024 * 1024,
        # its own cookie, kept to FFC's paths, so it never collides with the portal's
        SESSION_COOKIE_NAME="ffc_session",
        SESSION_COOKIE_PATH="/fleet-safety",
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
    )
    if test_config:
        app.config.update(test_config)
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
    dbm.init_app(app)
    if start_jobs and not app.config.get("TESTING"):
        start_background_jobs(app)

    # ------------------------------------------------------------------ helpers
    def api_key():
        return dbm.get_setting(dbm.get_db(), "FFC_API_KEY", app.config["API_KEY"])

    def api_key_ok():
        key = request.headers.get("X-API-Key") or request.args.get("api_key")
        expected = api_key()
        return bool(key and expected) and key == expected   # no key configured: the API is closed

    def require_api_key(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not api_key_ok():
                return jsonify(error="invalid or missing API key"), 401
            return fn(*a, **kw)
        return wrapper

    @app.before_request
    def _auth_gate():
        path = request.path
        # same rule as the portal's gate: a state-changing request from another site is refused
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("Origin")
            if origin and origin != "null" and urlparse(origin).netloc != request.host:
                return jsonify(error="Cross-origin request refused"), 403
        if path.startswith("/static/") or path in ("/favicon.ico", "/api/health"):
            return None
        auth.load_current_user()
        # /api/ never redirects: the dashboard's chart calls use the session, integrations send X-API-Key
        if path.startswith("/api/"):
            if g.user is None and not api_key_ok():
                return jsonify(error="login or X-API-Key required"), 401
            return None
        if g.user is None:
            if g.account is None:
                return redirect(auth.PORTAL_LOGIN)       # not signed in: the portal's sign-in page
            if g.account.get("client") != auth.CLIENT:
                return redirect(auth.PORTAL_HOME)        # another client's account: back to its own portal
            return render_template("disabled.html"), 403  # an FFC account an admin switched off
        return None

    def resolve_range():
        """Read ?date= / ?from= / ?to= from the query string; default to latest date with data."""
        db = dbm.get_db()
        dates = dbm.available_dates(db)
        latest = dates[0] if dates else date.today().isoformat()
        d_from = request.args.get("from") or request.args.get("date") or latest
        d_to = request.args.get("to") or d_from
        if d_to < d_from:
            d_from, d_to = d_to, d_from
        return d_from, d_to, dates

    def current_group():
        if not has_request_context():
            return "all"
        return dbm.normalize_group(request.args.get("group", "all"))

    # The portal's side menu (theme.py), as on every portal page: its styles and the menu's frame
    import theme as portal_theme
    app.jinja_env.globals.update(portal_rail_kit=portal_theme.rail_kit(), portal_side_menu=portal_theme.side_menu,
                                 portal_side_rail=portal_theme.SIDE_RAIL, portal_brand=portal_theme.nav_brand("FFC Fleet"))

    @app.context_processor
    def inject_globals():
        return {
            "customer_name": app.config["CUSTOMER_NAME"],
            "event_labels": dbm.EVENT_LABELS,
            "fleet_groups": dbm.FLEET_GROUPS,
            "speed_limits": dbm.SPEED_LIMITS,
            "speed_legend": dbm.SPEED_LEGEND,
            "violation_criteria": dbm.VIOLATION_CRITERIA,
            "disclaimer": dbm.DISCLAIMER,
            "kam_email": dbm.KAM_EMAIL,
            "safety_score_on": dbm.SAFETY_SCORE_ENABLED,
            "group": current_group(),
            "now": datetime.now(),
            "current_user": getattr(g, "user", None),
            "is_admin": auth.is_admin(),
            "asset": asset_url,
        }

    def asset_url(filename):
        """Static URL with the file's modified time attached, so browsers fetch a changed CSS/JS file
        straight away instead of showing a cached old copy."""
        try:
            v = int(os.path.getmtime(os.path.join(app.static_folder, filename)))
        except OSError:
            v = 0
        return url_for("static", filename=filename, v=v)

    app.template_filter("km")(km_value)

    @app.template_filter("fmt_date")
    def fmt_date(s):
        try:
            return datetime.strptime(s, "%Y-%m-%d").strftime("%d-%b-%Y")
        except Exception:
            return s

    @app.route("/trakker/status")
    def trakker_status():
        """Where the nightly Trakker archive stands. Behind the login, unlike /api/."""
        out = trakker_archive.status(dbm.get_db())
        if out["last_error"]:
            out["last_error"] = "See the server log."
        for day in out["days"]:
            if day["status"] == "failed" and day.get("detail"):
                day["detail"] = "See the server log."
        return jsonify(out)

    # ------------------------------------------------------------------- auth
    # Signing in is the portal's (/login); passwords are reset with the portal's create_account.py.
    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        session.clear()
        return auth.sign_out_response()

    # ------------------------------------------------------------------- pages
    @app.route("/")
    def dashboard():
        db = dbm.get_db()
        d_from, d_to, dates = resolve_range()
        group = current_group()
        rows = trakker_archive.deduce_status(dbm.vehicle_day_rows(db, d_from, d_to, group=group), d_to)
        summary = dbm.summarize(rows)
        trends, trend_label = kpi_trends(db, summary, d_from, d_to, dates, group)
        rows.sort(key=lambda r: (-r["total_violations"], -r["distance_km"], r["reg_no"]))
        return render_template("dashboard.html", rows=rows, summary=summary, d_from=d_from, d_to=d_to,
                               trends=trends, trend_label=trend_label,
                               dates=dates[:60], event_types=[t for t in dbm.EVENT_TYPES if t != "other"])

    # KPI key -> how a rise reads: "bad" (red), "good" (green) or "neutral" (grey)
    KPI_TRENDS = {"total_vehicles": "neutral", "total_distance": "neutral", "max_speed": "bad",
                  "total_violations": "bad", "sv_city": "bad", "sv_highway": "bad", "sv_motorway": "bad",
                  "harsh": "bad", "tamper_fatigue": "bad", "night_km": "bad"}

    def kpi_trends(db, cur, d_from, d_to, dates, group):
        """Compare each KPI with the period of the same length just before this one
        (a single day against the day before, 7 days against the 7 days before)."""
        start, end = date.fromisoformat(d_from), date.fromisoformat(d_to)
        n = (end - start).days + 1
        p_to = start - timedelta(days=1)
        p_from = p_to - timedelta(days=n - 1)
        if not any(p_from.isoformat() <= d <= p_to.isoformat() for d in dates):
            return {}, ""
        prev = dbm.summarize(dbm.vehicle_day_rows(db, p_from.isoformat(), p_to.isoformat(), group=group))
        for s in (cur, prev):
            s["harsh"] = s["harsh_braking"] + s["harsh_accel"]
            s["tamper_fatigue"] = s["tampering"] + s["fatigue"]
        out = {}
        for key, kind in KPI_TRENDS.items():
            c, p = cur[key], prev[key]
            if c == p:
                out[key] = {"dir": "flat", "tone": "flat", "text": "no change"}
                continue
            up = c > p
            change = abs(c - p) / p * 100 if p else None
            pct = "from 0" if change is None else ("<1%" if change < 1 else f"{change:.0f}%")
            tone = "neutral" if kind == "neutral" else ("bad" if up == (kind == "bad") else "good")
            out[key] = {"dir": "up" if up else "down", "tone": tone, "text": pct}
        label = f"vs {p_to.strftime('%d %b')}" if n == 1 else f"vs previous {n} days"
        return out, label

    def vehicle_master_changed(db, regs=(), deleted=()):
        """After any change to the vehicle master: forget deletions of vehicles that are back, and remember
        new deletions, so the nightly archive does not add them again. (The json copy is no longer
        rewritten: the master lives in Supabase, and a folder copy on deploy would replace the file.)"""
        trakker_archive.set_removed_many(db, restored=regs, deleted=deleted)
        db.commit()

    @app.route("/vehicles")
    def vehicles_page():
        db = dbm.get_db()
        vehicles = dbm.list_vehicles(db, include_inactive=True)
        depts = sorted({v["department"] for v in vehicles if v["department"]})
        cats = sorted({v["category"] for v in vehicles if v["category"]})
        for v in vehicles:
            v["fleet_group"] = dbm.vehicle_group(v["category"])
        return render_template("vehicles.html", vehicles=vehicles, departments=depts, categories=cats,
                               without_email=sum(1 for v in vehicles if v["active"] and not emailer.valid_addresses(v["email"])),
                               fields=dbm.VEHICLE_FIELDS, management_categories=dbm.MANAGEMENT_CATEGORIES)

    @app.route("/events")
    def events_page():
        db = dbm.get_db()
        d_from, d_to, dates = resolve_range()
        reg = request.args.get("reg_no", "").strip().upper()
        etype = request.args.get("type", "")
        page = max(int(request.args.get("page", 1)), 1)
        per = 100
        gclause, gparams = dbm.group_clause(current_group())
        where = ["e.event_date BETWEEN ? AND ?", gclause]
        params = [d_from, d_to, *gparams]
        if reg:
            where.append("e.reg_no LIKE ?")
            params.append(f"%{reg}%")
        if etype:
            where.append("e.event_type = ?")
            params.append(etype)
        w = " AND ".join(where)
        total = db.execute(f"SELECT COUNT(*) FROM events e LEFT JOIN vehicles v ON v.reg_no = e.reg_no WHERE {w}",
                           params).fetchone()[0]
        rows = db.execute(
            f"""SELECT e.*, COALESCE(v.employee_name,'') AS employee_name, COALESCE(v.department,'') AS department
                FROM events e LEFT JOIN vehicles v ON v.reg_no = e.reg_no
                WHERE {w} ORDER BY e.event_time DESC LIMIT ? OFFSET ?""",
            params + [per, (page - 1) * per]).fetchall()
        return render_template("events.html", rows=[dict(r) for r in rows], total=total, page=page, per=per,
                               d_from=d_from, d_to=d_to, dates=dates[:60], reg=reg, etype=etype,
                               event_types=dbm.EVENT_TYPES)

    # ------------------------------------------------------------- vehicle CRUD
    @app.route("/vehicles/save", methods=["POST"])
    @auth.admin_required
    def vehicle_save():
        db = dbm.get_db()
        form = {f: request.form.get(f, "") for f in dbm.VEHICLE_FIELDS}
        original = request.form.get("original_reg_no", "").strip().upper()
        new_reg = form["reg_no"].strip().upper()
        if not new_reg:
            flash("Registration number is required.", "danger")
            return redirect(url_for("vehicles_page"))
        bad = emailer.bad_addresses(form["email"])
        if bad:
            flash(f"Not a valid e-mail address: {', '.join(bad)}. Nothing was saved.", "danger")
            return redirect(url_for("vehicles_page"))
        if original and original != new_reg:
            # Renaming a registration: move the row and its history.
            db.execute("UPDATE vehicles SET reg_no = ? WHERE reg_no = ?", (new_reg, original))
            db.execute("UPDATE events SET reg_no = ? WHERE reg_no = ?", (new_reg, original))
            db.execute("UPDATE daily_stats SET reg_no = ? WHERE reg_no = ?", (new_reg, original))
        result = dbm.upsert_vehicle(db, form)
        db.execute("UPDATE vehicles SET active = ? WHERE reg_no = ?",
                   (0 if request.form.get("active") == "0" else 1, new_reg))
        db.commit()
        vehicle_master_changed(db, regs=[new_reg])
        flash(f"Vehicle {new_reg} {result}.", "success")
        return redirect(url_for("vehicles_page"))

    @app.route("/vehicles/<int:vid>/delete", methods=["POST"])
    @auth.admin_required
    def vehicle_delete(vid):
        db = dbm.get_db()
        row = db.execute("SELECT reg_no FROM vehicles WHERE id = ?", (vid,)).fetchone()
        db.execute("DELETE FROM vehicles WHERE id = ?", (vid,))
        db.commit()
        if row:
            vehicle_master_changed(db, deleted=[row["reg_no"]])
        flash("Vehicle removed from the master list (its event history is kept).", "warning")
        return redirect(url_for("vehicles_page"))

    @app.route("/vehicles/upload", methods=["POST"])
    @auth.admin_required
    def vehicles_upload():
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose a CSV file first.", "danger")
            return redirect(url_for("vehicles_page"))
        mode = request.form.get("mode", "upsert")
        db = dbm.get_db()
        try:
            records = read_vehicle_table(f)
        except Exception as exc:  # noqa: BLE001
            flash(f"Could not read file: {exc}", "danger")
            return redirect(url_for("vehicles_page"))
        bad = []      # a wrong address is left out, so the stored one stays; the rest of the row is loaded
        for rec in records:
            wrong = emailer.bad_addresses(rec.get("email"))
            if wrong:
                bad.append(f"{rec.get('reg_no')} ({', '.join(wrong)})")
                rec["email"] = ""
        if mode == "replace":
            db.execute("UPDATE vehicles SET active = 0")
        # one batch: a vehicle on the uploaded sheet is shown, whatever its earlier state
        counts, regs = dbm.upsert_vehicles(db, records, keep_blank=True, activate=True)
        db.commit()
        vehicle_master_changed(db, regs=regs)
        flash(f"Vehicle master loaded: {counts['inserted']} added, {counts['updated']} updated, "
              f"{counts['skipped']} skipped.", "success")
        if bad:
            flash(f"E-mail addresses not loaded, not valid: {', '.join(bad[:10])}" + (f" and {len(bad) - 10} more" if len(bad) > 10 else ""), "warning")
        return redirect(url_for("vehicles_page"))

    @app.route("/vehicles/export.csv")
    def vehicles_export():
        db = dbm.get_db()
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=dbm.VEHICLE_FIELDS + ["active"], extrasaction="ignore")
        w.writeheader()
        for v in dbm.list_vehicles(db, include_inactive=True):
            w.writerow(v)
        return send_file(io.BytesIO(buf.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                         as_attachment=True, download_name="vehicle_master.csv")

    @app.route("/vehicles/template.csv")
    def vehicles_template():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(dbm.VEHICLE_FIELDS)
        w.writerow(["ABC-123", "Employee Name", "AM-SLS", "SR Multan", "SD Muzaffargarh",
                    "Toyota Yaris", "2024", "1234", "Management Cars", "name@example.com"])
        return send_file(io.BytesIO(buf.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                         as_attachment=True, download_name="vehicle_master_template.csv")

    # ------------------------------------------------------------ event uploads
    @app.route("/events/upload", methods=["POST"])
    @auth.admin_required
    def events_upload():
        """Backfill from a tracking-platform audit-log export (CSV/XLSX)."""
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose a file first.", "danger")
            return redirect(url_for("events_page"))
        db = dbm.get_db()
        good, bad = [], 0
        for rec in read_table(f):
            try:
                good.append(normalize_event(rec))
            except ValueError:
                bad += 1
        ins, dup = dbm.insert_events(db, good, source="csv")
        db.commit()
        flash(f"Events loaded: {ins} new, {dup} duplicates ignored, {bad} rows rejected.", "success")
        if good:
            return redirect(url_for("events_page", date=max(g["event_date"] for g in good)))
        return redirect(url_for("events_page"))

    @app.route("/stats/upload", methods=["POST"])
    @auth.admin_required
    def stats_upload():
        """Backfill distance / max speed / night km per vehicle per day."""
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose a file first.", "danger")
            return redirect(url_for("dashboard"))
        db = dbm.get_db()
        rows = []
        for rec in read_table(f):
            reg = rec.get("reg_no") or rec.get("device_name") or rec.get("vehicle")
            d = rec.get("date") or rec.get("stat_date")
            if not reg or not d:
                continue
            try:
                d = parse_time(d).date().isoformat()
            except ValueError:
                continue
            rows.append((reg, d, _num(rec.get("distance_km")), _num(rec.get("max_speed")), _num(rec.get("night_km"))))
        dbm.upsert_daily_stats(db, rows, source="csv")
        n = len(rows)
        db.commit()
        flash(f"Daily stats loaded for {n} vehicle-days.", "success")
        return redirect(url_for("dashboard"))

    # --------------------------------------------------------------- JSON API
    @app.route("/api/health")
    def api_health():
        db = dbm.get_db()
        return jsonify(status="ok", vehicles=db.execute("SELECT COUNT(*) FROM vehicles").fetchone()[0],
                       events=db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                       latest_date=(dbm.available_dates(db) or [None])[0])

    @app.route("/api/events", methods=["POST"])
    @require_api_key
    def api_events():
        payload = request.get_json(silent=True)
        if payload is None:
            return jsonify(error="JSON body required"), 400
        items = payload.get("events") if isinstance(payload, dict) else payload
        if isinstance(payload, dict) and items is None:
            items = [payload]
        if not isinstance(items, list):
            return jsonify(error="expected a list of events or {'events': [...]}"), 400
        good, errors = [], []
        for i, rec in enumerate(items):
            try:
                good.append(normalize_event(rec))
            except (ValueError, AttributeError) as exc:
                errors.append({"index": i, "error": str(exc)})
        db = dbm.get_db()
        ins, dup = dbm.insert_events(db, good, source="api")
        db.commit()
        return jsonify(received=len(items), inserted=ins, duplicates=dup, rejected=errors), (207 if errors else 201)

    @app.route("/api/daily-stats", methods=["POST"])
    @require_api_key
    def api_daily_stats():
        payload = request.get_json(silent=True)
        items = payload.get("stats") if isinstance(payload, dict) else payload
        if isinstance(payload, dict) and items is None:
            items = [payload]
        if not isinstance(items, list):
            return jsonify(error="expected a list of stats or {'stats': [...]}"), 400
        db = dbm.get_db()
        rows, errors = [], []
        for i, rec in enumerate(items):
            try:
                d = parse_time(rec["date"]).date().isoformat()
                rows.append((rec["reg_no"], d, _num(rec.get("distance_km")),
                             _num(rec.get("max_speed")), _num(rec.get("night_km"))))
            except (KeyError, ValueError, TypeError) as exc:
                errors.append({"index": i, "error": str(exc)})
        dbm.upsert_daily_stats(db, rows)
        n = len(rows)
        db.commit()
        return jsonify(upserted=n, rejected=errors), (207 if errors else 201)

    @app.route("/api/vehicles", methods=["GET"])
    def api_vehicles():
        return jsonify(dbm.list_vehicles(dbm.get_db(), include_inactive=request.args.get("all") == "1"))

    @app.route("/api/vehicles", methods=["POST"])
    @require_api_key
    def api_vehicles_post():
        payload = request.get_json(silent=True)
        items = payload.get("vehicles") if isinstance(payload, dict) else payload
        if isinstance(payload, dict) and items is None:
            items = [payload]
        db = dbm.get_db()
        counts, regs = dbm.upsert_vehicles(db, [r for r in items or [] if isinstance(r, dict)], keep_blank=True)
        db.commit()
        vehicle_master_changed(db, regs=regs)
        return jsonify(counts), 201

    @app.route("/api/summary")
    def api_summary():
        db = dbm.get_db()
        d_from, d_to, _ = resolve_range()
        group = current_group()
        rows = trakker_archive.deduce_status(dbm.vehicle_day_rows(db, d_from, d_to, group=group), d_to)
        summary = dbm.summarize(rows)
        by_dept = {}
        for r in rows:
            d = by_dept.setdefault(r["department"] or "Not Available",
                                   {"department": r["department"] or "Not Available", "vehicles": 0, "distance_km": 0,
                                    **{t: 0 for t in dbm.EVENT_TYPES}})
            d["vehicles"] += 1
            d["distance_km"] += r["distance_km"]
            for t in dbm.EVENT_TYPES:
                d[t] += r[t]
        for d in by_dept.values():
            d["total_violations"] = sum(d[t] for t in dbm.EVENT_TYPES if t != "other")
            d["distance_km"] = round(d["distance_km"])
        top = sorted(rows, key=lambda r: -r["total_violations"])[:10]
        return jsonify(
            range={"from": d_from, "to": d_to},
            summary=summary,
            labels=dbm.EVENT_LABELS,
            top_vehicles=[{"reg_no": r["reg_no"], "employee_name": r["employee_name"], "department": r["department"],
                           "total_violations": r["total_violations"], **{t: r[t] for t in dbm.EVENT_TYPES}}
                          for r in top if r["total_violations"] > 0],
            by_department=sorted(by_dept.values(), key=lambda d: -d["total_violations"])[:12],
            hourly=dbm.hourly_profile(db, d_from, d_to, group=group),
        )

    @app.route("/api/trend")
    def api_trend():
        db = dbm.get_db()
        days = min(int(request.args.get("days", 14)), 90)
        return jsonify(dbm.daily_trend(db, days=days, end_date=request.args.get("to"), group=current_group()))

    @app.route("/api/event-points")
    def api_event_points():
        db = dbm.get_db()
        d_from, d_to, _ = resolve_range()
        return jsonify(dbm.event_points(db, d_from, d_to, group=current_group()))

    # ----------------------------------------------------------------- export
    @app.route("/export/daily-report.xlsx")
    def export_daily_report():
        db = dbm.get_db()
        d_from, d_to, _ = resolve_range()
        rep = emailer.build_report(db, app.config["CUSTOMER_NAME"], current_group(), d_from, d_to)
        return send_file(io.BytesIO(rep["xlsx"]), as_attachment=True, download_name=rep["filename"],
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    # ------------------------------------------------------------ e-mail reports
    @app.route("/email/preview")
    def email_preview():
        db = dbm.get_db()
        d_from, d_to, _ = resolve_range()
        # "All" shows both nightly e-mails, Management then Staff / Pool, one under the other
        group = current_group()
        if group != "all":
            return emailer.build_report(db, app.config["CUSTOMER_NAME"], group, d_from, d_to)["html"]
        from html import escape
        parts = []
        for g in emailer.DAILY_GROUPS:
            rep = emailer.build_report(db, app.config["CUSTOMER_NAME"], g, d_from, d_to)
            parts.append(f'<h3 style="font:600 14px Segoe UI,Arial;margin:18px 16px 6px;color:#52514e">'
                         f'E-mail {len(parts) + 1} of {len(emailer.DAILY_GROUPS)} · {escape(rep["subject"])}</h3>'
                         f'<iframe srcdoc="{escape(rep["html"], quote=True)}" style="width:100%;height:1100px;border:0"></iframe>')
        return "<!doctype html><meta charset='utf-8'><body style='margin:0;background:#e9e8e3'>" + "".join(parts)

    @app.route("/email/send", methods=["POST"])
    @auth.admin_required
    def email_send():
        db = dbm.get_db()
        d_from = request.form.get("from") or request.args.get("from")
        d_to = request.form.get("to") or d_from
        groups = request.form.getlist("group") or [dbm.normalize_group(request.form.get("group_single", "all"))]
        extra = [e.strip() for e in request.form.get("extra", "").replace(";", ",").split(",") if e.strip()]
        bad = [e for e in extra if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", e)]
        if bad:
            flash(f"Not a valid e-mail address: {', '.join(bad)}. Nothing was sent.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
        # One e-mail per ticked group, as at night. To: only the typed addresses, unless "also the regular
        # recipients" is ticked (then their To and CC lines are added): they already get every day's report
        # at night, so a manual send should not mail them again by default.
        regular = request.form.get("regular") == "1"
        to = list(dict.fromkeys(extra + (emailer.report_to() if regular else [])))
        cc = emailer.report_cc() if regular else []
        if not to:
            flash("Type at least one e-mail address, or tick the regular recipients. Nothing was sent.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
        groups = [g for g in emailer.DAILY_GROUPS if g in {dbm.normalize_group(x) for x in groups}] or list(emailer.DAILY_GROUPS)
        customer = app.config["CUSTOMER_NAME"]

        # In the background: if the mail server's rate limit refuses it, the send waits a minute
        # (emailer.send_email), longer than a page request should hang. The result goes to the e-mail log.
        def run():
            with app.app_context():
                try:
                    for g in groups:
                        emailer.send_report(dbm.get_db(), customer, g, d_from, d_to, to, cc, kind="manual:" + g)
                except Exception as exc:  # noqa: BLE001
                    app.logger.warning("Manual report send failed: %s", exc)
                finally:
                    dbm.close_db()
        threading.Thread(target=run, name="manual-report-send", daemon=True).start()
        labels = " and ".join(dbm.FLEET_GROUPS[g]["label"] for g in groups)
        flash(f"Sending: {labels}, {'one e-mail each' if len(groups) > 1 else 'one e-mail'} to {', '.join(to)}"
              + (f" (CC {', '.join(cc)})" if cc else "")
              + ". The result appears in the e-mail log on the Users tab.", "info")
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/settings")
    @auth.admin_required
    def settings_page():
        return redirect(url_for("settings_users"))

    # ------------------------------------------------------------------ users
    @app.route("/settings/users")
    @auth.admin_required
    def settings_users():
        db = dbm.get_db()
        return render_template("settings_users.html", tab="users", users=dbm.list_users(db),
                               mail=emailer.status(db), alerts=user_alerts.status())

    @app.route("/settings/user-mail", methods=["POST"])
    @auth.admin_required
    def user_mail_save():
        """Switch the vehicle users' reports and alerts on or off, and the management extras."""
        reports, alerts = request.form.get("reports") == "1", request.form.get("alerts") == "1"
        scheduled = request.form.get("scheduled") == "1"
        emailer.save_scheduled(dbm.get_db(), scheduled)
        emailer.save_user_mail(dbm.get_db(), reports, alerts)
        flash(f"E-mail settings saved: management extras {'on' if scheduled else 'off'}, user reports {'on' if reports else 'off'}, user alerts {'on' if alerts else 'off'}.", "success")
        return redirect(url_for("settings_users"))

    @app.route("/settings/users/save", methods=["POST"])
    @auth.admin_required
    def user_save():
        """Change an FFC account's role. Accounts and passwords are the portal's (create_account.py)."""
        db = dbm.get_db()
        uid = request.form.get("id", type=int)
        role = "admin" if request.form.get("role") == "admin" else "viewer"
        u = dbm.get_user(db, user_id=uid) if uid else None
        if not u:
            flash("No such user.", "danger")
        elif u["id"] == g.user["id"] and role != "admin":
            flash("You cannot remove your own admin role.", "danger")
        else:
            db.execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
            db.commit()
            flash(f"{u['username']} is now {role}.", "success")
        return redirect(url_for("settings_users"))

    @app.route("/settings/users/<int:uid>/<action>", methods=["POST"])
    @auth.admin_required
    def user_action(uid, action):
        """Switch an account's FFC access off or on. Removing the row only resets it: the account would
        be added again, as a viewer, the next time it opens FFC. Deleting the account itself is done in
        the portal's accounts table."""
        db = dbm.get_db()
        if uid == g.user["id"]:
            flash("You cannot switch off your own access.", "danger")
        elif action == "toggle":
            db.execute("UPDATE users SET active = 1 - active WHERE id = ?", (uid,))
            db.commit()
        return redirect(url_for("settings_users"))

    return app


# ----------------------------------------------------------------------- utils
def _num(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


HEADER_ALIASES = {
    "vehicle registration no": "reg_no", "registration": "reg_no", "reg no": "reg_no", "reg_no": "reg_no",
    "vehicle": "reg_no", "device_name": "reg_no", "device name": "reg_no", "plate": "reg_no",
    "employee name": "employee_name", "employee": "employee_name", "driver": "employee_name",
    "designation": "designation", "department": "department", "dept": "department",
    "base location": "base_location", "location": "base_location", "base": "base_location",
    "make": "make", "model": "model", "p.no.": "p_no", "p no": "p_no", "p_no": "p_no", "phone": "p_no",
    "email": "email", "e-mail": "email", "email address": "email", "e-mail address": "email", "user email": "email",
    "category": "category", "type": "category", "vehicle type": "category",
    "time": "time", "event_time": "time", "timestamp": "time", "date": "date",
    "message": "message", "event": "message", "alert": "message",
    "speed": "speed", "latitude": "latitude", "lat": "latitude", "longitude": "longitude", "lon": "longitude",
    "lng": "longitude", "distance covered (km)": "distance_km", "distance_km": "distance_km", "distance": "distance_km",
    "max speed (kmph)": "max_speed", "max_speed": "max_speed", "night time (km)": "night_km", "night_km": "night_km",
}


def _norm_header(h):
    key = str(h or "").strip().lower()
    return HEADER_ALIASES.get(key, key.replace(" ", "_"))


def read_table(file_storage):
    """Yield dicts from an uploaded CSV or XLSX (first sheet, header row auto-detected)."""
    name = (file_storage.filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(file_storage.stream, read_only=True, data_only=True)
        preferred = [n for n in wb.sheetnames if any(k in n.lower() for k in ("audit", "log", "event", "stat"))]
        ws = wb[preferred[0]] if preferred else wb.worksheets[0]
        header = None
        for row in ws.iter_rows(values_only=True):
            if header is None:
                vals = [v for v in row if v not in (None, "")]
                if len(vals) >= 3:
                    header = [_norm_header(v) for v in row]
                continue
            if not any(v not in (None, "") for v in row):
                continue
            yield dict(zip(header, row))
        return
    raw = file_storage.stream.read()
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    header = None
    for row in reader:
        if header is None:
            if sum(1 for v in row if v.strip()) >= 3:
                header = [_norm_header(v) for v in row]
            continue
        if not any(v.strip() for v in row):
            continue
        yield dict(zip(header, row))


def read_vehicle_table(file_storage):
    """Vehicle master upload: accepts the headed CSV template, or the headerless
    9-column 'Metadata' sheet layout from the existing FFC workbook."""
    name = (file_storage.filename or "").lower()
    rows = []
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(file_storage.stream, read_only=True, data_only=True)
        ws = wb["Metadata"] if "Metadata" in wb.sheetnames else wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True) if any(v not in (None, "") for v in r)]
    else:
        text = file_storage.stream.read().decode("utf-8-sig", errors="replace")
        rows = [r for r in csv.reader(io.StringIO(text)) if any(v.strip() for v in r)]
    if not rows:
        return []
    first = [str(v or "").strip().lower() for v in rows[0]]
    headed = any(h in HEADER_ALIASES for h in first)
    if headed:
        header = [_norm_header(h) for h in rows[0]]
        return [dict(zip(header, r)) for r in rows[1:]]
    return [dict(zip(dbm.VEHICLE_FIELDS, r)) for r in rows]
