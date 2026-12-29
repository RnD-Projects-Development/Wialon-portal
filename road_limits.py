"""
Overspeed alerts checked against the limit of the road they happened on
=======================================================================
Wialon has three overspeed rules for this account: Overspeed (85 km/h, meant for everywhere off the
highways and motorways), Overspeed-Highway (105) and Overspeed-Motorway (125). The 85 rule also fires
inside the Highway and Motorways geofence groups: 218 of its 358 alerts from 2026-12-16 to 22 did,
216 of them within the limit of the road the vehicle was on. The automatic review
(auto_review.py, rules with "check": "road_limit") marks those FALSE, as decided by the portal's owner
on 2026-12-24.

  in a Motorways geofence            limit 125 (also where a highway geofence overlaps it)
  in a Highway geofence only         limit 105
  in neither                         no verdict: the alert's own rule applies

FALSE when the alert's speed is within the limit. Never GENUINE: an alert above the limit is left for
a person, as is one with no position or speed, or when Wialon cannot be asked. Which geofences hold a
point is Wialon's own answer (resource/get_zones_by_point), so the shapes are never copied here.

The portal goes further (settle(), decided by the portal's owner on 2026-12-29): each road has its own
rule, so the general Overspeed alert is not a violation at all on a highway or motorway, nor is
Overspeed-Highway on a motorway or Overspeed-Motorway on a highway. Those alerts are left out of everything the portal shows. One above the
road's own limit is still speeding, so it is shown as that road's violation unless Wialon raised that one
too. Only the geofences decide. The road in Wialon's address must not: it is the nearest big road, so an
ordinary road 3.4 km from the M-5 is named after the motorway. Off that kind of geofence the name is taken
out of the location, which then gives the nearest place (relabel()). The archive keeps every alert as
Wialon sent it: all of this happens when it is read.
"""

import re
import threading
import time

CHECK = "road_limit"
TYPES = ("OVERSPEED", "OVERSPEED_HIGHWAY")
HIGHWAY_GROUP, MOTORWAY_GROUP = "Highway", "Motorways"      # geofence group names in the resource
HIGHWAY_KMH, MOTORWAY_KMH = 105, 125                        # the limits of the Wialon rules
BATCH_POINTS = 50                                           # points per core/batch request
ZONE_GROUPS_FLAG = 0x100000
OWN_TYPE = {HIGHWAY_KMH: "OVERSPEED_HIGHWAY", MOTORWAY_KMH: "OVERSPEED_MOTORWAY"}   # the rule of each road
ROAD_TYPES = ("OVERSPEED", "OVERSPEED_HIGHWAY", "OVERSPEED_MOTORWAY")                # what settle() sorts by road
SAME_DRIVE_SEC = 300                                        # the road's own alert this near is the same speeding
RETRY_SEC = 300                                             # after Wialon fails, how long reads do not ask again
MOTORWAY_NAME = re.compile(r"موٹروے|\bmotorway\b", re.I)
HIGHWAY_NAME = re.compile(r"قومی شاہراہ|\bnational highway\b", re.I)
LABEL_POINTS = 300                                          # most new positions one relabel() asks about


def split_place(text):
    """(road, the rest) of a Wialon address or a portal label: "M-5 Motorway, Punjab, Pakistan"."""
    road, _comma, rest = str(text or "").partition(",")
    return road, rest.strip()


def names_big_road(text):
    road = split_place(text)[0]
    return bool(MOTORWAY_NAME.search(road) or HIGHWAY_NAME.search(road))


def true_place(text, limit):
    """The place without a motorway or national highway that the point, whose road limit is given, is
    not on: "3.21 km from Haji Yunis, Punjab, Pakistan"."""
    road, rest = split_place(text)
    wrong = limit != MOTORWAY_KMH if MOTORWAY_NAME.search(road) else limit is None
    if not wrong or not names_big_road(text):
        return text
    area, _comma, near = rest.rpartition(", ")
    if re.match(r"[\d.]+ km from ", near):
        return f"{near}, {area}"
    return f"Other road, {rest}" if rest else "Other road"


def road_limit(zones, highways, motorways):
    """The limit in km/h for a point inside these geofence ids; None off the highways and motorways."""
    if zones & motorways:
        return MOTORWAY_KMH
    if zones & highways:
        return HIGHWAY_KMH
    return None


def result(v, limit):
    """"FALSE" when the alert's speed is within the road's limit, else None (left for a person)."""
    speed = v.get("speed_kmh")
    if limit is None or speed is None:
        return None
    return "FALSE" if float(speed) <= limit else None


class RoadLimits:
    """Looks up the road limit at alerts' positions. session: a context manager giving a Wialon session
    (reports.ReportService._session); resource_name: the Wialon resource holding the geofences."""

    def __init__(self, session, resource_name):
        self.session = session
        self.resource_name = resource_name
        self._limits = {}               # (lat, lon) -> limit, so a rebuilt day does not ask again
        self._lock = threading.Lock()
        self._failed_at = 0.0

    def _groups(self, s):
        resource = next((r for r in s.search("avl_resource", 1 | ZONE_GROUPS_FLAG)
                         if r.get("nm") == self.resource_name), None)
        if resource is None:
            raise RuntimeError(f"Wialon resource {self.resource_name} is not visible to this token")
        groups = {g["n"]: {int(z) for z in g["zns"]} for g in (resource.get("zg") or {}).values()}
        for name in (HIGHWAY_GROUP, MOTORWAY_GROUP):
            if not groups.get(name):
                raise RuntimeError(f"geofence group '{name}' is missing or empty in {self.resource_name}")
        return str(resource["id"]), groups[HIGHWAY_GROUP], groups[MOTORWAY_GROUP]

    def verdicts(self, violations, types=TYPES):
        """{id(violation): "FALSE" | None} for the overspeed alerts of these types among these."""
        alerts = [v for v in violations if v["type"] in types and v.get("speed_kmh") is not None
                  and v.get("lat") and v.get("lon")]
        self._learn({(v["lat"], v["lon"]) for v in alerts})
        return {id(v): result(v, self._limits.get((v["lat"], v["lon"]))) for v in alerts}

    def _learn(self, points):
        """Ask Wialon which road each of these positions not asked about before is on."""
        with self._lock:
            points = sorted(set(points) - set(self._limits))
            if points:
                with self.session() as s:
                    rid, highways, motorways = self._groups(s)
                    for i in range(0, len(points), BATCH_POINTS):
                        chunk = points[i:i + BATCH_POINTS]
                        calls = [{"svc": "resource/get_zones_by_point",
                                  "params": {"spec": {"zoneId": {rid: []}, "lat": lat, "lon": lon}}}
                                 for lat, lon in chunk]
                        answers = s.call("core/batch", {"params": calls, "flags": 0})
                        for point, answer in zip(chunk, answers):
                            if not isinstance(answer, dict) or "error" in answer:
                                continue            # not known: no verdict, and asked again next time
                            zones = {int(z) for z in answer.get(rid) or []}
                            self._limits[point] = road_limit(zones, highways, motorways)

    def _try_learn(self, points):
        """_learn(), False when Wialon cannot be asked; it is then left alone for RETRY_SEC."""
        if time.time() - self._failed_at < RETRY_SEC:
            return False
        try:
            self._learn(points)
            return True
        except Exception as e:
            self._failed_at = time.time()
            print(f"[RoadLimits] geofences not checked, alerts and locations left as they are: {e}")
            return False

    def relabel(self, rows):
        """Rows (violations or telemetry, with lat and lon) whose address, location and details no longer
        name a motorway or national highway they were not on. A position not checked keeps its name."""
        named = [(r.get("lat"), r.get("lon")) for r in rows
                 if names_big_road(r.get("address")) or names_big_road(r.get("location"))]
        new = {p for p in named if all(p)} - set(self._limits)
        if new:
            self._try_learn(sorted(new)[:LABEL_POINTS])
        return [self._relabelled(r) for r in rows]

    def _relabelled(self, r):
        point = (r.get("lat"), r.get("lon"))
        if point not in self._limits:
            return r
        out = r
        for key in ("address", "location"):
            old = r.get(key)
            new = true_place(old, self._limits[point])
            if new != old:
                out = {**out, key: new}
                if out.get("details"):
                    out["details"] = out["details"].replace(old, new)
        return out

    def settle(self, violations, type_labels):
        """(violations without the alerts another road's rule covers, True when every position was
        checked). An alert whose position could not be checked stays, and the caller should not keep the
        answer for long."""
        sure = self._try_learn({(v["lat"], v["lon"]) for v in violations if v.get("lat") and v.get("lon") and (
            v["type"] in ROAD_TYPES or names_big_road(v.get("address")) or names_big_road(v.get("location")))})
        own = {}
        for v in violations:
            if v["type"] in OWN_TYPE.values():
                own.setdefault((v["vehicle_id"], v["type"]), []).append(v["time_unix"])
        out = []
        for v in violations:
            if v["type"] not in ROAD_TYPES or v.get("speed_kmh") is None:
                out.append(v)
                continue
            point = (v.get("lat"), v.get("lon"))
            if all(point) and point not in self._limits:
                sure = False
            limit = self._limits.get(point)
            road = OWN_TYPE.get(limit)
            if road is None or road == v["type"]:
                out.append(v)
            elif float(v["speed_kmh"]) > limit and not any(
                    abs(t - v["time_unix"]) <= SAME_DRIVE_SEC for t in own.get((v["vehicle_id"], road), ())):
                out.append({**v, "type": road, "type_label": type_labels.get(road, road)})
        return [self._relabelled(v) for v in out], sure
