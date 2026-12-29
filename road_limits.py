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
Overspeed-Highway on a motorway. Those alerts are left out of everything the portal shows. One above the
road's own limit is still speeding, so it is shown as that road's violation unless Wialon raised that one
too. Some geofences are drawn off the road (M-5 near Rahim Yar Khan is 3.4 km away), so for the general
alert a motorway or national highway named in Wialon's address counts as well. The archive keeps every
alert as Wialon sent it: they are left out when read.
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
SAME_DRIVE_SEC = 300                                        # the road's own alert this near is the same speeding
RETRY_SEC = 300                                             # after Wialon fails, how long reads do not ask again
MOTORWAY_NAME = re.compile(r"موٹروے|\bmotorway\b", re.I)
HIGHWAY_NAME = re.compile(r"قومی شاہراہ|\bnational highway\b", re.I)


def road_limit(zones, highways, motorways):
    """The limit in km/h for a point inside these geofence ids; None off the highways and motorways."""
    if zones & motorways:
        return MOTORWAY_KMH
    if zones & highways:
        return HIGHWAY_KMH
    return None


def named_limit(v):
    """The limit by the road Wialon's address starts with, or None when it is neither kind."""
    road = re.split(r"[,،]", str(v.get("address") or v.get("location") or ""))[0]
    if MOTORWAY_NAME.search(road):
        return MOTORWAY_KMH
    return HIGHWAY_KMH if HIGHWAY_NAME.search(road) else None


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

    def verdicts(self, violations):
        """{id(violation): "FALSE" | None} for the overspeed alerts among these."""
        alerts = [v for v in violations if v["type"] in TYPES and v.get("speed_kmh") is not None
                  and v.get("lat") and v.get("lon")]
        with self._lock:
            points = sorted({(v["lat"], v["lon"]) for v in alerts} - set(self._limits))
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
            return {id(v): result(v, self._limits.get((v["lat"], v["lon"]))) for v in alerts}

    def settle(self, violations, type_labels):
        """(violations without the alerts another road's rule covers, True when every position was
        checked). When Wialon cannot be asked, only the address decides, and the caller should not keep
        the answer for long."""
        sure = True
        try:
            if time.time() - self._failed_at < RETRY_SEC:
                raise RuntimeError("Wialon did not answer a moment ago")
            self.verdicts(violations)
        except Exception as e:
            if time.time() - self._failed_at >= RETRY_SEC:
                self._failed_at = time.time()
                print(f"[RoadLimits] geofences not checked, using road names only: {e}")
            sure = False
        own = {}
        for v in violations:
            if v["type"] in OWN_TYPE.values():
                own.setdefault((v["vehicle_id"], v["type"]), []).append(v["time_unix"])
        out = []
        for v in violations:
            if v["type"] not in TYPES or v.get("speed_kmh") is None:
                out.append(v)
                continue
            point = (v.get("lat"), v.get("lon"))
            if all(point) and point not in self._limits:
                sure = False
            limit = self._limits.get(point) or (named_limit(v) if v["type"] == "OVERSPEED" else None)
            road = OWN_TYPE.get(limit)
            if road is None or road == v["type"]:
                out.append(v)
            elif float(v["speed_kmh"]) > limit and not any(
                    abs(t - v["time_unix"]) <= SAME_DRIVE_SEC for t in own.get((v["vehicle_id"], road), ())):
                out.append({**v, "type": road, "type_label": type_labels.get(road, road)})
        return out, sure
