"""
Fence-based trip engine
=======================
Reconstructs hub-to-hub trips, fence dwell, stops and exceptions from raw GPS
positions and the configured geofence set. No driver input, no manual trip sheets.

Rules (all thresholds come from the `params` table):
  01  Fence entry is confirmed after N consecutive positions inside the fence.
  02  Fence exit (= trip start) is confirmed after the vehicle has been outside for
      EXIT_CONFIRM_MIN minutes AND moved EXIT_CONFIRM_M metres beyond the boundary.
      The entry->exit interval is the dwell at that fence.
  03  The next confirmed entry into any other fence closes the trip (= trip end).
      A visit shorter than PASS_THROUGH_MIN is a "via" point and does not split the trip.
  04  Origin->dest is matched to the lane table for planned km / SLA.
      On Time <= SLA, Delayed <= SLA*(1+SLA_TOL), SLA Breach beyond that.
  05  Stationary (speed < STOP_SPEED_KMH) for >= STOP_MIN minutes outside all fences
      = Unauthorized Stop.
  06  > CORRIDOR_KM from the origin->dest corridor line for >= CORRIDOR_MIN minutes
      = Route Deviation.
  07  Origin dwell > TURNAROUND_H = Late Departure on the next trip.
  08  Stationary > ORPHAN_H outside any fence = Trip Not Closed (auto-flag).
  09  Round trip (vehicle-wise): the vehicle's HOME BASE is either its home fuel pump or its designated
      office (RT_ANCHOR selects which; both come from the vehicle list). Exit from the home base = round
      trip start (and first leg start); every fence-to-fence leg in between (offices and pumps alike) is
      listed under it; entry back into the home base = round trip completed. The next exit opens the next.
  10  Odometer: when positions carry an odometer reading, each leg and round trip records start/end ODO
      and the ODO difference is used as the leg distance.

Usage:  python fence_engine.py [db_path]      (default: tcs_trips.db)
"""
import json
import math
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from collections import defaultdict

DEFAULT_PARAMS = {
    "ENTRY_CONFIRM_N":  (3,    "positions", "Consecutive positions inside a fence to confirm entry"),
    "EXIT_CONFIRM_MIN": (5,    "min",       "Minutes outside a fence to confirm exit"),
    "EXIT_CONFIRM_M":   (500,  "m",         "Metres beyond fence boundary to confirm exit"),
    "PASS_THROUGH_MIN": (10,   "min",       "Visit shorter than this is a via point, not a trip end"),
    "STOP_SPEED_KMH":   (3,    "km/h",      "Speed below which the vehicle is stationary"),
    "STOP_MIN":         (15,   "min",       "Stationary minutes outside fences to flag a stop"),
    "CORRIDOR_KM":      (2,    "km",        "Lateral distance from corridor to flag deviation"),
    "CORRIDOR_MIN":     (10,   "min",       "Minutes off corridor to flag deviation"),
    "SLA_TOL":          (0.10, "ratio",     "Tolerance above SLA before breach"),
    "TURNAROUND_H":     (4.0,  "h",         "Planned dwell at origin before departure"),
    "ORPHAN_H":         (2.0,  "h",         "Stationary hours outside fences that auto-close a trip"),
    "SPEED_LIMIT_KMH":  (85,   "km/h",      "Overspeed threshold"),
    "NIGHT_START_H":    (23,   "h",         "Night window start"),
    "NIGHT_END_H":      (5,    "h",         "Night window end"),
    "AUTO_LANE":        (1,    "flag",      "1 = derive planned km / SLA for origin-destination pairs with no configured lane"),
    "ROAD_FACTOR":      (1.3,  "ratio",     "Road km ÷ straight-line km used for auto lanes"),
    "PLAN_SPEED_KMH":   (55,   "km/h",      "Planning speed used to derive SLA for auto lanes"),
    "MIN_TRIP_KM":      (5,    "km",        "Ignore fence-to-fence movements shorter than this (same-city shuttles)"),
    "RT_ENABLED":       (1,    "flag",      "1 = build round trips: exit from the vehicle's home base opens one, entry back into it closes it"),
    "RT_ANCHOR":        (0,    "0/1",       "Round-trip home base: 0 = vehicle's home fuel pump, 1 = vehicle's designated office"),
    "FUEL_MATCH_H":     (3,    "h",         "Window to match an uploaded fuel transaction to a round-trip start / fuel stop"),
}

R_EARTH = 6371.0088


def haversine_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_EARTH * math.asin(math.sqrt(a))


def cross_track_km(lat, lon, lat1, lon1, lat2, lon2):
    """Perpendicular distance (km) of a point from the corridor segment (lat1,lon1)->(lat2,lon2).
    Planar approximation in local km — adequate for sub-2,000 km corridors; swap for a polyline
    corridor table when road geometry is available."""
    kx = 111.0 * math.cos(math.radians((lat1 + lat2) / 2))
    px, py = (lon - lon1) * kx, (lat - lat1) * 111.0
    vx, vy = (lon2 - lon1) * kx, (lat2 - lat1) * 111.0
    L2 = vx * vx + vy * vy
    if L2 == 0:
        return math.hypot(px, py)
    u = max(0.0, min(1.0, (px * vx + py * vy) / L2))
    return math.hypot(px - u * vx, py - u * vy)


def _bearing(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    return math.atan2(math.sin(dl) * math.cos(p2),
                      math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))


def ts(s):
    return datetime.fromisoformat(s)


def iso(d):
    return d.isoformat(timespec="minutes")


class Fence:
    """Circle (lat/lon/radius) or polygon (geojson). Every fence (office or fuel pump) is a leg boundary:
    fence exit = leg start, fence entry = leg end. Rest fences are approved stops only."""
    TRIP_TYPES = ("Hub", "Station", "Office", "Fuel")   # Rest = approved stop only

    def __init__(self, row):
        self.code, self.name, self.city, self.type = row["code"], row["name"], row["city"], row["type"]
        self.lat, self.lon, self.radius_km = row["lat"], row["lon"], (row["radius_m"] or 200) / 1000.0
        self.is_trip_fence = self.type in self.TRIP_TYPES
        self.poly = None
        gj = row["geojson"] if "geojson" in row.keys() else None
        if gj:
            try:
                ring = json.loads(gj)["coordinates"][0]
                self.poly = [(p[1], p[0]) for p in ring]          # (lat, lon)
                self.kx = 111.0 * math.cos(math.radians(self.lat))
                self.bbox = (min(p[0] for p in self.poly), max(p[0] for p in self.poly), min(p[1] for p in self.poly), max(p[1] for p in self.poly))
            except Exception:
                self.poly = None

    def _inside_poly(self, lat, lon):
        b = self.bbox
        if not (b[0] <= lat <= b[1] and b[2] <= lon <= b[3]):
            return False
        inside, n = False, len(self.poly)
        for i in range(n):
            y1, x1 = self.poly[i]; y2, x2 = self.poly[(i + 1) % n]
            if (y1 > lat) != (y2 > lat):
                xi = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
                if lon < xi:
                    inside = not inside
        return inside

    def _edge_dist_km(self, lat, lon):
        best, n = float("inf"), len(self.poly)
        px, py = (lon - self.lon) * self.kx, (lat - self.lat) * 111.0
        for i in range(n):
            y1, x1 = self.poly[i]; y2, x2 = self.poly[(i + 1) % n]
            ax, ay = (x1 - self.lon) * self.kx, (y1 - self.lat) * 111.0
            bx, by = (x2 - self.lon) * self.kx, (y2 - self.lat) * 111.0
            vx, vy = bx - ax, by - ay; L2 = vx * vx + vy * vy
            u = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / L2))
            best = min(best, math.hypot(px - (ax + u * vx), py - (ay + u * vy)))
        return best

    def dist_outside_km(self, lat, lon):
        """Negative when inside; km beyond the boundary when outside."""
        if self.poly:
            d = self._edge_dist_km(lat, lon)
            return -d if self._inside_poly(lat, lon) else d
        return haversine_km(self.lat, self.lon, lat, lon) - self.radius_km

    def contains(self, lat, lon):
        if self.poly:
            return self._inside_poly(lat, lon)
        return self.dist_outside_km(lat, lon) <= 0


def load_params(con):
    p = {k: v[0] for k, v in DEFAULT_PARAMS.items()}
    for r in con.execute("SELECT key, value FROM params"):
        p[r["key"]] = r["value"]
    return p


def process_vehicle(vid, rows, fences, lanes, P, trip_seq, rt_seq=0, home_pump=None, home_office=None,
                    alt_home=None, alt_rt_seq=None):
    """rows: list of sqlite rows (ts, lat, lon, speed_kmh) sorted by ts.
    Round trips are tracked for home_pump (the selected home base) and, when alt_rt_seq is given, for
    alt_home (the other home base) in the same pass, so switching the home base needs no rebuild."""
    visits, trips, stops, excs = [], [], [], []
    trackers = [{"home": home_pump, "seq": rt_seq, "cur": None, "done": []}]   # [0] = selected home base
    if alt_rt_seq is not None:
        trackers.append({"home": alt_home, "seq": alt_rt_seq, "cur": None, "done": []})
    last_odo = None
    last_inside_odo = None
    cand_odo = None
    exit_odo = None
    trip_fences = [f for f in fences.values() if f.is_trip_fence]
    stop_fences = [f for f in fences.values() if not f.is_trip_fence]
    inside = None              # confirmed fence
    cand, cand_n, cand_first = None, 0, None
    out_since, out_max = None, 0.0
    trip = None                # open trip dict
    stat_start, stat_lat, stat_lon, stat_km, stat_fence = None, None, None, 0.0, None
    cur_visit = None
    last_dwell = None
    off_since = None

    def open_trip(origin, start, dwell_h):
        return {"vehicle_id": vid, "origin": origin, "start": start, "pts": [], "km": 0.0,
                "max_speed": 0.0, "over_n": 0, "orig_dwell": dwell_h, "via": [], "stops": [], "exc": [],
                "rts": [tk["cur"]["id"] if tk["cur"] else None for tk in trackers], "start_fuel": origin if fences[origin].type == "Fuel" else None,
                "start_odo": exit_odo if exit_odo is not None else last_odo, "end_odo": None}

    def open_rt(tk, fuel_code, start_ts, home):
        tk["seq"] += 1
        return {"id": f"R{tk['seq']:04d}", "vehicle_id": vid, "home_fence": home, "start_fence": fuel_code, "start_ts": iso(start_ts),
                "end_fence": None, "end_ts": None, "hours": None, "status": "Open", "start_odo": exit_odo if exit_odo is not None else last_odo, "end_odo": None}

    def close_rt(tk, r, fuel_code, end_ts):
        r["end_fence"], r["end_ts"] = fuel_code, iso(end_ts)
        r["hours"] = round((end_ts - ts(r["start_ts"])).total_seconds() / 3600, 2)
        r["status"] = "Closed"; r["end_odo"] = last_odo
        tk["done"].append(r)

    def close_trip(t, dest, end, status_override=None, end_odo=None):
        nonlocal trip_seq
        trip_seq += 1
        tid = f"T{trip_seq:04d}"
        lane = lanes.get((t["origin"], dest)) if dest else None
        same_city = bool(dest) and fences[t["origin"]].city == fences[dest].city and fences[t["origin"]].city not in (None, "")
        if dest and not lane and P.get("AUTO_LANE", 1) and not same_city:
            # no configured lane: derive planned km from straight line x road factor, SLA from planning speed
            sl = haversine_km(fences[t["origin"]].lat, fences[t["origin"]].lon, fences[dest].lat, fences[dest].lon)
            if sl >= P.get("MIN_TRIP_KM", 5):
                lane = {"distance_km": round(sl * P.get("ROAD_FACTOR", 1.3), 1), "sla_hours": round(sl * P.get("ROAD_FACTOR", 1.3) / P.get("PLAN_SPEED_KMH", 55), 2), "auto": True}
        tat = (end - t["start"]).total_seconds() / 3600
        # Road factor: lane km / straight-line km, so path km approximates road km
        road_factor = 1.0
        if lane:
            sl = haversine_km(fences[t["origin"]].lat, fences[t["origin"]].lon, fences[dest].lat, fences[dest].lon)
            road_factor = lane["distance_km"] / sl if sl else 1.0
        km = t["km"] * road_factor
        t["end_odo"] = end_odo if end_odo is not None else last_odo
        if t.get("start_odo") is not None and t.get("end_odo") is not None and t["end_odo"] >= t["start_odo"]:
            km = t["end_odo"] - t["start_odo"]        # odometer is authoritative when available
        if dest and km < 0.5:                      # sparse positions: no track between the two fences — use planned / straight-line distance
            sl = haversine_km(fences[t["origin"]].lat, fences[t["origin"]].lon, fences[dest].lat, fences[dest].lon)
            km = lane["distance_km"] if lane else round(sl * P.get("ROAD_FACTOR", 1.3), 1)
        sla = lane["sla_hours"] if lane else None
        if status_override:
            status = status_override
        elif not lane:
            status = "Local"            # short fence-to-fence hop (same city, e.g. office -> pump): no SLA applies
        elif tat <= sla:
            status = "On Time"
        elif tat <= sla * (1 + P["SLA_TOL"]):
            status = "Delayed"
        else:
            status = "SLA Breach"
        night = t["start"].hour >= P["NIGHT_START_H"] or t["start"].hour < P["NIGHT_END_H"]
        rec = {"id": tid, "vehicle_id": vid, "origin": t["origin"], "dest": dest, "start_ts": iso(t["start"]),
               "end_ts": iso(end), "plan_km": lane["distance_km"] if lane else None, "actual_km": round(km, 1),
               "sla_hours": sla, "tat_hours": round(tat, 2), "avg_speed_kmh": round(km / tat, 1) if tat else None,
               "status": status, "orig_dwell_hours": round(t["orig_dwell"], 2) if t["orig_dwell"] is not None else None,
               "night_departure": int(night), "via": ",".join(t["via"]) or None,
               "round_trip_id": t["rts"][0], "leg_no": None, "_rts": t["rts"], "start_fuel": t.get("start_fuel"),
               "start_odo": t.get("start_odo"), "end_odo": t.get("end_odo")}
        trips.append(rec)
        for s in t["stops"]:
            s["trip_id"] = tid; s.setdefault("kind", "Unauthorized"); s.setdefault("fence_code", None); stops.append(s)
            if s["kind"] == "Unauthorized" and s["minutes"] >= P["STOP_MIN"]:
                excs.append({"trip_id": tid, "vehicle_id": vid, "type": "Unauthorized Stop",
                             "severity": "Serious" if s["minutes"] > 40 else "Warning",
                             "detail": f"Stopped {s['minutes']} min outside any fence at km {s['km_from_origin']:.0f}", "ts": s["ts"]})
        for e in t["exc"]:
            e["trip_id"] = tid; excs.append(e)
        if t["over_n"]:
            mins = t["over_n"] * 5
            excs.append({"trip_id": tid, "vehicle_id": vid, "type": "Overspeed",
                         "severity": "Critical" if t["max_speed"] >= 105 else "Warning",
                         "detail": f"Peak {t['max_speed']:.0f} km/h vs {P['SPEED_LIMIT_KMH']:.0f} km/h limit for ~{mins} min", "ts": t["over_ts"]})
        if lane:
            # deviation: max cross-track distance over consecutive points
            run, run_start, worst = 0, None, 0.0
            o, d = fences[t["origin"]], fences[dest]
            for (pt_ts, la, lo) in t["pts"]:
                x = cross_track_km(la, lo, o.lat, o.lon, d.lat, d.lon)
                if x > P["CORRIDOR_KM"]:
                    run += 1; run_start = run_start or pt_ts; worst = max(worst, x)
                else:
                    run, run_start = 0, None
                if run_start and (pt_ts - run_start).total_seconds() / 60 >= P["CORRIDOR_MIN"] and not any(e["type"] == "Route Deviation" for e in excs if e["trip_id"] == tid):
                    excs.append({"trip_id": tid, "vehicle_id": vid, "type": "Route Deviation",
                                 "severity": "Serious" if worst > 5 else "Warning",
                                 "detail": f"{worst:.1f} km off approved corridor", "ts": iso(run_start)})
        if t["orig_dwell"] is not None and t["orig_dwell"] > P["TURNAROUND_H"] and fences[t["origin"]].type != "Fuel":
            excs.append({"trip_id": tid, "vehicle_id": vid, "type": "Late Departure", "severity": "Warning",
                         "detail": f"Dwell {t['orig_dwell']:.1f} h at {t['origin']} exceeded {P['TURNAROUND_H']:.1f} h planned turnaround", "ts": iso(t["start"])})
        if status == "SLA Breach":
            excs.append({"trip_id": tid, "vehicle_id": vid, "type": "SLA Breach",
                         "severity": "Critical" if tat > sla * 1.3 else "Serious",
                         "detail": f"TAT {tat:.1f} h vs SLA {sla:.1f} h (+{(tat / sla - 1) * 100:.0f}%)", "ts": iso(end)})
        if status == "Open / Outside Fence":
            excs.append({"trip_id": tid, "vehicle_id": vid, "type": "Trip Not Closed", "severity": "Serious",
                         "detail": f"Vehicle stationary >{P['ORPHAN_H']:.0f} h outside any fence; trip auto-flagged", "ts": iso(end)})
        return trip_seq

    def rt_on_exit(code, exit_ts):
        """Vehicle just left fence `code` (confirmed). Home-base exit opens a round trip (rule 09)."""
        for tk in trackers:
            if P.get("RT_ENABLED", 1) and tk["home"] and code == tk["home"]:
                if tk["cur"] is not None:           # left again without a confirmed entry: close the stale one
                    tk["done"].append(tk["cur"])
                tk["cur"] = open_rt(tk, code, exit_ts, home_office)

    def rt_on_entry(code, entry_ts, entry_odo=None):
        """Vehicle just entered fence `code` (confirmed). Home pump entry completes the round trip."""
        for tk in trackers:
            r = tk["cur"]
            if r is not None and code == tk["home"]:
                close_rt(tk, r, code, entry_ts); r["end_odo"] = entry_odo if entry_odo is not None else r["end_odo"]; tk["cur"] = None

    prev = None
    cur_visit_code = None
    pending = None            # {"fence": code, "entry": ts} — trip end awaiting dwell (via vs real stop)
    last_inside_ts = None
    for r in rows:
        t, la, lo, sp = ts(r["ts"]), r["lat"], r["lon"], r["speed_kmh"]
        if "odometer" in r.keys() and r["odometer"] is not None:
            last_odo = r["odometer"]
        here = next((f for f in trip_fences if f.contains(la, lo)), None)
        stop_fence = None if here else next((f for f in stop_fences if f.contains(la, lo)), None)

        if inside is None:
            # ---- entry confirmation (rule 01)
            if here is not None:
                if cand == here.code:
                    cand_n += 1
                else:
                    cand, cand_n, cand_first = here.code, 1, t; cand_odo = last_odo
                if cand_n >= P["ENTRY_CONFIRM_N"]:
                    inside = here.code; last_inside_ts = t
                    cur_visit = {"vehicle_id": vid, "fence_code": inside, "entry": cand_first, "odo": cand_odo}
                    cand, cand_n = None, 0
                    stat_start, stat_fence = None, None
                    if trip is not None:
                        pending = {"fence": inside, "entry": cand_first, "odo": cand_odo}   # decide on exit (rule 03)
                    rt_on_entry(inside, cand_first, cand_odo)
            else:
                cand, cand_n = None, 0
                if trip is not None:
                    # ---- stationary / stop / orphan (rules 05, 08)
                    if sp < P["STOP_SPEED_KMH"]:
                        if stat_start is None:
                            stat_start, stat_lat, stat_lon, stat_km = t, la, lo, trip["km"]
                            stat_fence = stop_fence.code if stop_fence else None
                        elif stat_fence is None and (t - stat_start).total_seconds() / 3600 >= P["ORPHAN_H"]:
                            trip_seq = close_trip(trip, None, stat_start, "Open / Outside Fence")
                            trip = None; stat_start = None
                    else:
                        if stat_start is not None:
                            mins = round((t - stat_start).total_seconds() / 60)
                            if stat_fence is not None:
                                ft = fences[stat_fence].type
                                trip["stops"].append({"ts": iso(stat_start), "minutes": mins, "lat": stat_lat, "lon": stat_lon,
                                                      "km_from_origin": stat_km * 1.15, "kind": ft, "fence_code": stat_fence})
                            elif mins >= P["STOP_MIN"]:
                                trip["stops"].append({"ts": iso(stat_start), "minutes": mins, "lat": stat_lat, "lon": stat_lon,
                                                      "km_from_origin": stat_km * 1.15, "kind": "Unauthorized", "fence_code": None})
                            stat_start = None
                    if trip is not None:
                        if prev is not None:
                            trip["km"] += haversine_km(prev[1], prev[2], la, lo)
                        trip["pts"].append((t, la, lo))
                        if sp > P["SPEED_LIMIT_KMH"]:
                            trip["over_n"] += 1
                            if sp > trip["max_speed"]:
                                trip["max_speed"], trip["over_ts"] = sp, iso(t)
        else:
            f = fences[inside]
            d_out = f.dist_outside_km(la, lo)
            if d_out <= 0:
                out_since, out_max, last_inside_ts, last_inside_odo = None, 0.0, t, last_odo
            else:
                out_since = out_since or t
                out_max = max(out_max, d_out)
                # ---- exit confirmation (rule 02)
                if (t - out_since).total_seconds() / 60 >= P["EXIT_CONFIRM_MIN"] and out_max * 1000 >= P["EXIT_CONFIRM_M"]:
                    exit_ts = last_inside_ts or out_since
                    _c = [x for x in (last_inside_odo, cur_visit.get("odo")) if x is not None]; exit_odo = max(_c) if _c else None
                    dwell_h = (exit_ts - cur_visit["entry"]).total_seconds() / 3600
                    pass_through = dwell_h * 60 < P["PASS_THROUGH_MIN"]
                    cur_visit.update({"exit": exit_ts, "dwell_hours": round(dwell_h, 2), "pass_through": int(pass_through)})
                    visits.append(cur_visit); cur_visit_code = cur_visit["fence_code"]
                    if not pass_through:
                        rt_on_exit(inside, exit_ts)
                    if pending is not None and trip is not None:
                        if pass_through and pending["fence"] != trip["origin"]:
                            trip["via"].append(pending["fence"])          # rule 03: via point, trip continues
                        else:
                            if pending["fence"] != trip["origin"]:
                                trip_seq = close_trip(trip, pending["fence"], pending["entry"], end_odo=pending.get("odo"))
                            trip = open_trip(inside, exit_ts, dwell_h)   # new trip from this fence
                        pending = None
                    else:
                        trip = open_trip(inside, exit_ts, dwell_h)
                    inside, cur_visit, out_since, out_max = None, None, None, 0.0
                    if here is not None and here.code != cur_visit_code:
                        cand, cand_n, cand_first = here.code, 1, t; cand_odo = last_odo      # already inside the next fence (small fences, sparse positions)
        prev = (t, la, lo)

    # end of data: close what is pending, keep open visit
    if pending is not None and trip is not None and pending["fence"] != trip["origin"]:
        close_trip(trip, pending["fence"], pending["entry"], end_odo=pending.get("odo"))
    if cur_visit is not None:
        cur_visit.update({"exit": None, "dwell_hours": None, "pass_through": 0})
        visits.append(cur_visit)
    for tk in trackers:
        if tk["cur"] is not None:
            tk["done"].append(tk["cur"])
    # leg numbers + round-trip aggregates, per home base
    legs_by = []
    for k, tk in enumerate(trackers):
        by_rt = {}
        for tr in trips:
            if tr["_rts"][k]:
                by_rt.setdefault(tr["_rts"][k], []).append(tr)
        leg_no = {}
        for r in tk["done"]:
            legs = sorted(by_rt.get(r["id"], []), key=lambda x: x["start_ts"])
            for i, l in enumerate(legs, 1):
                leg_no[l["id"]] = i
            r["legs"] = len(legs); r["km"] = round(sum(l["actual_km"] or 0 for l in legs), 1)
            if r.get("start_odo") is not None and r.get("end_odo") is not None and r["end_odo"] >= r["start_odo"]:
                r["km"] = round(r["end_odo"] - r["start_odo"], 1)
            r["on_time_legs"] = sum(l["status"] == "On Time" for l in legs); r["breach_legs"] = sum(l["status"] == "SLA Breach" for l in legs)
            r["exceptions"] = sum(1 for e in excs if e["trip_id"] in {l["id"] for l in legs})
        legs_by.append(leg_no)
    alt = None
    if len(trackers) > 1:
        alt = {"rts": trackers[1]["done"], "seq": trackers[1]["seq"],
               "legs": [(tr["id"], tr["_rts"][1], legs_by[1].get(tr["id"])) for tr in trips if tr["_rts"][1]]}
    for tr in trips:
        tr["leg_no"] = legs_by[0].get(tr["id"])
        del tr["_rts"]
    return visits, trips, stops, excs, trip_seq, trackers[0]["done"], trackers[0]["seq"], alt


def run(db_path="tcs_trips.db", verbose=True):
    t0 = time.time()
    con = sqlite3.connect(db_path, timeout=60)
    con.row_factory = sqlite3.Row
    P = load_params(con)
    fences = {r["code"]: Fence(r) for r in con.execute("SELECT * FROM fences")}
    lanes = {(r["origin"], r["dest"]): dict(r) for r in con.execute("SELECT * FROM lanes")}
    vehicles = [dict(r) for r in con.execute("SELECT id, home_fence, home_office FROM vehicles ORDER BY id")]

    con.execute("DELETE FROM exceptions"); con.execute("DELETE FROM trip_stops")
    con.execute("DELETE FROM trips"); con.execute("DELETE FROM fence_visits"); con.execute("DELETE FROM round_trips")
    con.execute("UPDATE fuel_transactions SET round_trip_id=NULL, match_note=NULL")
    ensure_alt_tables(con)
    con.execute("DELETE FROM rt_alt"); con.execute("DELETE FROM trip_rt_alt")
    active = 1 if P.get("RT_ANCHOR", 0) == 1 else 0
    other = 1 - active
    seq, rseq, aseq, n_pos, n_trips, n_exc, n_rt = 0, 0, 0, 0, 0, 0, 0

    def base(code):          # "home base" used by rule 09: only a trip fence counts
        return code if code in fences and fences[code].is_trip_fence else None
    for v in vehicles:
        vid = v["id"]
        bases = {0: base(v["home_fence"]), 1: base(v["home_office"])}
        home_pump, alt_home = bases[active], bases[other]
        rows = con.execute("SELECT ts, lat, lon, speed_kmh, odometer FROM positions WHERE vehicle_id=? ORDER BY ts", (vid,)).fetchall()
        n_pos += len(rows)
        if not rows:
            continue
        visits, trips, stops, excs, seq, rts, rseq, alt = process_vehicle(vid, rows, fences, lanes, P, seq, rseq, home_pump,
                                                                           v.get("home_office"), alt_home, aseq)
        aseq = alt["seq"]
        con.executemany(f"INSERT INTO rt_alt({', '.join(RT_COLS)}, anchor) VALUES ({', '.join(':' + c for c in RT_COLS)}, {other})", alt["rts"])
        con.executemany(f"INSERT INTO trip_rt_alt(trip_id, round_trip_id, leg_no, anchor) VALUES (?,?,?,{other})", alt["legs"])
        con.executemany("""INSERT INTO round_trips(id,vehicle_id,home_fence,start_fence,start_ts,end_fence,end_ts,hours,legs,km,on_time_legs,breach_legs,exceptions,status,start_odo,end_odo)
                           VALUES (:id,:vehicle_id,:home_fence,:start_fence,:start_ts,:end_fence,:end_ts,:hours,:legs,:km,:on_time_legs,:breach_legs,:exceptions,:status,:start_odo,:end_odo)""", rts)
        n_rt += len(rts)
        con.executemany("INSERT INTO fence_visits(vehicle_id,fence_code,entry_ts,exit_ts,dwell_hours,pass_through) VALUES (?,?,?,?,?,?)",
                        [(v["vehicle_id"], v["fence_code"], iso(v["entry"]), iso(v["exit"]) if v["exit"] else None, v["dwell_hours"], v["pass_through"]) for v in visits])
        con.executemany("""INSERT INTO trips(id,vehicle_id,origin,dest,start_ts,end_ts,plan_km,actual_km,sla_hours,tat_hours,avg_speed_kmh,status,orig_dwell_hours,night_departure,via,round_trip_id,leg_no,start_fuel,start_odo,end_odo)
                           VALUES (:id,:vehicle_id,:origin,:dest,:start_ts,:end_ts,:plan_km,:actual_km,:sla_hours,:tat_hours,:avg_speed_kmh,:status,:orig_dwell_hours,:night_departure,:via,:round_trip_id,:leg_no,:start_fuel,:start_odo,:end_odo)""", trips)
        con.executemany("INSERT INTO trip_stops(trip_id,ts,minutes,lat,lon,km_from_origin,kind,fence_code) VALUES (:trip_id,:ts,:minutes,:lat,:lon,:km_from_origin,:kind,:fence_code)", stops)
        con.executemany("INSERT INTO exceptions(trip_id,vehicle_id,type,severity,detail,ts) VALUES (:trip_id,:vehicle_id,:type,:severity,:detail,:ts)", excs)
        n_trips += len(trips); n_exc += len(excs)
    match_fuel_transactions(con, P)
    _set_setting(con, "rt_active_anchor", active); _set_setting(con, "rt_alt_anchor", other)
    secs = round(time.time() - t0, 2)
    con.execute("INSERT INTO engine_runs(ran_at,positions,trips,exceptions,seconds) VALUES (?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), n_pos, n_trips, n_exc, secs))
    con.commit(); con.close()
    if verbose:
        print(f"Engine: {n_pos:,} positions -> {n_trips} legs in {n_rt} round trips, {n_exc} exceptions in {secs}s")
    return {"positions": n_pos, "trips": n_trips, "round_trips": n_rt, "exceptions": n_exc, "seconds": secs}


RT_COLS = ["id", "vehicle_id", "home_fence", "start_fence", "start_ts", "end_fence", "end_ts", "hours", "legs", "km",
           "on_time_legs", "breach_legs", "exceptions", "status", "start_odo", "end_odo"]


def ensure_alt_tables(con):
    """The round trips for the home base NOT selected, built in the same engine run (see apply_anchor)."""
    con.execute("""CREATE TABLE IF NOT EXISTS rt_alt (id TEXT PRIMARY KEY, vehicle_id TEXT, home_fence TEXT, start_fence TEXT,
                   start_ts TEXT, end_fence TEXT, end_ts TEXT, hours REAL, legs INTEGER, km REAL, on_time_legs INTEGER,
                   breach_legs INTEGER, exceptions INTEGER, status TEXT, start_odo REAL, end_odo REAL, anchor INTEGER)""")
    con.execute("""CREATE TABLE IF NOT EXISTS trip_rt_alt (trip_id TEXT PRIMARY KEY, round_trip_id TEXT, leg_no INTEGER,
                   anchor INTEGER)""")


def _set_setting(con, key, value):
    con.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def _get_setting(con, key):
    r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return None if r is None else r[0]


def apply_anchor(con, want):
    """Switch the round-trip home base (0 = home pump, 1 = designated office) WITHOUT re-running the engine.
    The engine keeps the other home base's round trips in rt_alt / trip_rt_alt, so this swaps the two sets
    (round_trips <-> rt_alt, trips.round_trip_id/leg_no <-> trip_rt_alt) and re-matches fuel transactions.
    Returns True when done here, False when the engine must run (no other set stored yet). Caller commits."""
    want = 1 if want == 1 else 0
    con.row_factory = sqlite3.Row
    con.execute("INSERT INTO params(key,value,unit,description) VALUES ('RT_ANCHOR',?, '0/1', 'Round-trip home base: 0 = home fuel pump, 1 = designated office') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (want,))
    ensure_alt_tables(con)
    active, alt = _get_setting(con, "rt_active_anchor"), _get_setting(con, "rt_alt_anchor")
    if active == str(want):
        return True                                    # already showing this home base
    if alt != str(want):
        return False                                   # built before this change: one engine run needed
    cur_rts = [tuple(r) for r in con.execute(f"SELECT {', '.join(RT_COLS)} FROM round_trips")]
    cur_legs = [tuple(r) for r in con.execute("SELECT id, round_trip_id, leg_no FROM trips WHERE round_trip_id IS NOT NULL")]
    new_rts = [tuple(r) for r in con.execute(f"SELECT {', '.join(RT_COLS)} FROM rt_alt")]
    new_legs = [tuple(r) for r in con.execute("SELECT trip_id, round_trip_id, leg_no FROM trip_rt_alt")]
    ph = ", ".join("?" * len(RT_COLS))
    con.execute("DELETE FROM round_trips")
    con.executemany(f"INSERT INTO round_trips({', '.join(RT_COLS)}) VALUES ({ph})", new_rts)
    con.execute("UPDATE trips SET round_trip_id=NULL, leg_no=NULL WHERE round_trip_id IS NOT NULL")
    con.executemany("UPDATE trips SET round_trip_id=?, leg_no=? WHERE id=?", [(r, n, t) for t, r, n in new_legs])
    con.execute("DELETE FROM rt_alt"); con.execute("DELETE FROM trip_rt_alt")
    con.executemany(f"INSERT INTO rt_alt({', '.join(RT_COLS)}, anchor) VALUES ({ph}, ?)", [r + (int(active),) for r in cur_rts])
    con.executemany("INSERT INTO trip_rt_alt(trip_id, round_trip_id, leg_no, anchor) VALUES (?,?,?,?)", [r + (int(active),) for r in cur_legs])
    con.execute("UPDATE fuel_transactions SET round_trip_id=NULL, match_note=NULL")
    match_fuel_transactions(con, load_params(con))
    _set_setting(con, "rt_active_anchor", want); _set_setting(con, "rt_alt_anchor", active)
    return True


def match_fuel_transactions(con, P):
    """Link uploaded fuel transactions (vehicle, time, litres, amount) to the round trip that starts at that
    fuelling: nearest round-trip start within FUEL_MATCH_H, else the round trip whose window contains the time."""
    rts = [tuple(r) for r in con.execute("SELECT id, vehicle_id, start_ts, end_ts FROM round_trips")]
    fuels = [tuple(r) for r in con.execute("SELECT id, vehicle_id, ts FROM fuel_transactions")]
    for fid, (best, note) in fuel_matches(rts, fuels, P).items():
        con.execute("UPDATE fuel_transactions SET round_trip_id=?, match_note=? WHERE id=?", (best, note, fid))


def fuel_matches(round_trips, fuels, P):
    """round_trips: (id, vehicle_id, start_ts, end_ts); fuels: (id, vehicle_id, ts) -> {fuel id: (round trip id, note)}"""
    win = P.get("FUEL_MATCH_H", 3) * 3600
    rts, out = {}, {}
    for rid, vid, st, en in round_trips:
        rts.setdefault(vid, []).append((rid, ts(st), ts(en) if en else None))
    for fid, fvid, fts in fuels:
        f = {"id": fid, "vehicle_id": fvid}
        t = ts(fts); best, bd = None, None
        for rid, st, en in rts.get(f["vehicle_id"], []):
            d = abs((st - t).total_seconds())
            if d <= win and (bd is None or d < bd):
                best, bd = rid, d
        note = None
        if best:
            note = f"matched to round-trip start ({bd/60:.0f} min apart)"
        else:
            for rid, st, en in rts.get(f["vehicle_id"], []):
                if st <= t and (en is None or t <= en):
                    best, note = rid, "inside round trip (mid-trip fuelling)"; break
        if not best:
            note = "no round trip found for this vehicle/time"
        out[f["id"]] = (best, note)
    return out


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else "tcs_trips.db")
