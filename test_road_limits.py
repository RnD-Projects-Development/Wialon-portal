"""
Tests for road_limits.py and its automatic review rule: which limit applies at a point, and that only an
overspeed alert within it is marked. Wialon is an in-memory stand-in.

  python -m unittest test_road_limits -v
"""

import contextlib
import unittest

import auto_review
import road_limits

RULES = [{"name": "road", "type": t, "check": "road_limit"} for t in road_limits.TYPES]
N5, M5, CITY = 11, 21, 31
PLACES = {(30.0, 70.0): [N5], (30.1, 70.0): [M5], (30.2, 70.0): [N5, M5], (30.3, 70.0): [], (30.4, 70.0): [CITY]}


class FakeWialon:
    def __init__(self, groups=None, broken=()):
        self.groups = {"Highway": [N5], "Motorways": [M5]} if groups is None else groups
        self.broken, self.asked = set(broken), 0

    @contextlib.contextmanager
    def session(self):
        yield self

    def search(self, _type, _flags):
        return [{"nm": "other", "id": 1}, {"nm": "tpl_unilever", "id": 9, "zg": {
            str(i): {"id": i, "n": n, "zns": z} for i, (n, z) in enumerate(self.groups.items())}}]

    def call(self, _svc, params):
        out = []
        for c in params["params"]:
            self.asked += 1
            at = (c["params"]["spec"]["lat"], c["params"]["spec"]["lon"])
            out.append({"error": 5} if at in self.broken else {"9": PLACES[at]} if PLACES[at] else {})
        return out


def vio(lat, speed, vtype="OVERSPEED", t=1, vid=1):
    return {"vehicle_id": vid, "type": vtype, "time_unix": t, "lat": lat, "lon": 70.0, "speed_kmh": speed}


def verdict(v, wialon=None):
    roads = road_limits.RoadLimits((wialon or FakeWialon()).session, "tpl_unilever")
    return {k: d[0] for k, d in auto_review.decide(RULES, [v], roads).items()}.get((1, v["type"], 1))


class RoadLimitTests(unittest.TestCase):
    def test_limits(self):
        for lat, speed, vtype, want in (
                (30.0, 90, "OVERSPEED", "FALSE"), (30.0, 105, "OVERSPEED", "FALSE"), (30.0, 106, "OVERSPEED", None),
                (30.1, 125, "OVERSPEED", "FALSE"), (30.1, 126, "OVERSPEED", None),
                (30.2, 111, "OVERSPEED_HIGHWAY", "FALSE"),        # highway and motorway overlap: 125
                (30.0, 106, "OVERSPEED_HIGHWAY", None),
                (30.3, 86, "OVERSPEED", None), (30.4, 86, "OVERSPEED", None),
                (30.1, 110, "OVERSPEED_MOTORWAY", None)):         # not a type this check covers
            with self.subTest(lat=lat, speed=speed, vtype=vtype):
                self.assertEqual(verdict(vio(lat, speed, vtype)), want)

    def test_missing_speed_or_position_is_left_for_a_person(self):
        self.assertIsNone(verdict(vio(30.0, None)))
        self.assertIsNone(verdict(vio(None, 90)))

    def test_a_point_wialon_could_not_answer_is_left_and_asked_again(self):
        w = FakeWialon(broken=[(30.0, 70.0)])
        roads = road_limits.RoadLimits(w.session, "tpl_unilever")
        v = vio(30.0, 90)
        self.assertEqual(auto_review.decide(RULES, [v], roads), {})
        w.broken.clear()
        self.assertEqual(auto_review.decide(RULES, [v], roads), {(1, "OVERSPEED", 1): ("FALSE", "road")})
        asked = w.asked
        auto_review.decide(RULES, [v], roads)
        self.assertEqual(w.asked, asked)                          # a known point is not asked for again

    def test_missing_group_costs_only_the_road_verdicts(self):
        rules = RULES + [{"name": "night", "type": "NIGHT_DRIVING", "verdict": "GENUINE"}]
        roads = road_limits.RoadLimits(FakeWialon(groups={"Highway": [N5]}).session, "tpl_unilever")
        night = {"vehicle_id": 2, "type": "NIGHT_DRIVING", "time_unix": 5}
        self.assertEqual(auto_review.decide(rules, [vio(30.0, 90), night], roads),
                         {(2, "NIGHT_DRIVING", 5): ("GENUINE", "night")})

    def test_without_a_lookup_nothing_is_decided(self):
        self.assertEqual(auto_review.decide(RULES, [vio(30.0, 90)]), {})

    # ---- settle(): what the portal shows
    def settle(self, *violations, wialon=None):
        roads = road_limits.RoadLimits((wialon or FakeWialon()).session, "tpl_unilever")
        out, sure = roads.settle(list(violations), {"OVERSPEED_HIGHWAY": "Overspeed-Highway"})
        return [(v["type"], v["speed_kmh"]) for v in out], sure

    def test_general_overspeed_is_left_out_on_a_highway_or_motorway(self):
        self.assertEqual(self.settle(vio(30.0, 94), vio(30.1, 120), vio(30.1, 115, "OVERSPEED_HIGHWAY")), ([], True))

    def test_other_roads_and_the_roads_own_rules_stay(self):
        kept = [vio(30.3, 87), vio(30.0, 110, "OVERSPEED_HIGHWAY"), vio(30.1, 130, "OVERSPEED_MOTORWAY"),
                {"vehicle_id": 1, "type": "NIGHT_DRIVING", "time_unix": 1, "speed_kmh": None}]
        self.assertEqual(self.settle(*kept), ([(v["type"], v["speed_kmh"]) for v in kept], True))

    def test_highway_and_motorway_never_overlap(self):
        # a motorway alert on a highway is that highway's violation, listed once
        self.assertEqual(self.settle(vio(30.0, 130, "OVERSPEED_MOTORWAY"))[0], [("OVERSPEED_HIGHWAY", 130)])
        self.assertEqual(self.settle(vio(30.0, 130, "OVERSPEED_MOTORWAY"), vio(30.0, 128, "OVERSPEED_HIGHWAY", t=9))[0],
                         [("OVERSPEED_HIGHWAY", 128)])
        # one drive that raised both on a motorway, and a point where the two fences overlap
        for lat in (30.1, 30.2):
            self.assertEqual(self.settle(vio(lat, 107, "OVERSPEED_HIGHWAY"), vio(lat, 127, "OVERSPEED_MOTORWAY", t=264))[0],
                             [("OVERSPEED_MOTORWAY", 127)])

    def test_above_the_roads_limit_becomes_that_roads_violation_once(self):
        self.assertEqual(self.settle(vio(30.0, 108))[0], [("OVERSPEED_HIGHWAY", 108)])
        self.assertEqual(self.settle(vio(30.0, 109), vio(30.0, 109, "OVERSPEED_HIGHWAY", t=60))[0],
                         [("OVERSPEED_HIGHWAY", 109)])

    def test_the_road_named_in_the_address_does_not_decide(self):
        """Wialon names the nearest big road: this vehicle was on an ordinary road 3.4 km from the M-5."""
        address = "مُلتان- سكھر موٹروے, Punjab, Pakistan, 3.21 km from Hāji Yūnis"
        v = {**vio(30.3, 87), "address": address, "details": f"moved with speed 87 km/h near '{address}'."}
        self.assertEqual(self.settle(v), ([("OVERSPEED", 87)], True))
        # nor is it named as the place
        out = road_limits.RoadLimits(FakeWialon().session, "tpl_unilever").settle([v], {})[0][0]
        self.assertEqual(out["address"], "3.21 km from Hāji Yūnis, Punjab, Pakistan")
        self.assertEqual(out["details"], "moved with speed 87 km/h near '3.21 km from Hāji Yūnis, Punjab, Pakistan'.")
        self.assertEqual(v["address"], address)                   # the caller's own record is not changed

    def test_locations_name_only_the_road_the_vehicle_was_on(self):
        for lat, text, want in (
                (30.1, "M-5 Motorway, Punjab", "M-5 Motorway, Punjab"),
                (30.0, "N-5 National Highway, Punjab", "N-5 National Highway, Punjab"),
                (30.0, "M-5 Motorway, Punjab", "Other road, Punjab"),               # on a highway, not the motorway
                (30.3, "N-55 National Highway, Sindh, Pakistan, 1.2 km from Losran", "1.2 km from Losran, Sindh, Pakistan"),
                (30.3, "College Road, Punjab, 2 km from Motorway City", "College Road, Punjab, 2 km from Motorway City"),
                (30.3, None, None)):
            with self.subTest(text=text, lat=lat):
                roads = road_limits.RoadLimits(FakeWialon().session, "tpl_unilever")
                self.assertEqual(roads.relabel([{"lat": lat, "lon": 70.0, "location": text}])[0]["location"], want)
        broken = road_limits.RoadLimits(FakeWialon(groups={}).session, "tpl_unilever")
        row = {"lat": 30.3, "lon": 70.0, "location": "M-5 Motorway, Punjab"}
        self.assertEqual(broken.relabel([row]), [row])            # not checked: left as it is

    def test_nothing_is_lost_and_the_answer_not_kept_when_wialon_fails(self):
        self.assertEqual(self.settle(vio(30.0, 94), wialon=FakeWialon(broken=[(30.0, 70.0)])), ([("OVERSPEED", 94)], False))
        self.assertEqual(self.settle(vio(30.0, 94), wialon=FakeWialon(groups={})), ([("OVERSPEED", 94)], False))


if __name__ == "__main__":
    unittest.main()
