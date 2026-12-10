"""
Import geofences from a TPL Trakker platform export (.gexp / JSON) into the `fences` table.

    python import_fences.py geofences_report.gexp [--db tcs_trips.db] [--replace] [--print]

Names are kept exactly as on the platform. A short code is generated so the type is obvious
at a glance:  TCS-<station>  for TCS offices (group "ER GEO FENCE"),  FUEL-<station>  for fuel
stations (group "Fuel Stations").  Type:  Office -> trip start/end fence,  Fuel -> approved stop
(a halt inside it is a "Fuel Stop", not an Unauthorized Stop, and it never splits a trip).

Code overrides (if the heuristic gets a name wrong) go in CODE_OVERRIDES below.
"""
import argparse
import json
import math
import re
import sqlite3

CODE_OVERRIDES = {
    "TCS HEAD OFFICE GH": "TCS-HO-GH",
    "TCS HEAD OFFICE OPS": "TCS-HO-OPS",
    "TCS LHA APO": "TCS-LHE-APO",
    "TCS RWP KHANNA OFFICE": "TCS-RWP-KHANNA",
    "TCS LALKURTI OFFICE": "TCS-RWP-LALKURTI",
    "TCS JHAANGRA OFFICE": "TCS-JHAANGRA",
    "TOTAL PARCO KHI APO": "FUEL-KHI",
    "TOTAL PARCO (FARHAN PETROLEUM SERVICE) HDD": "FUEL-HDD",
    "TOTAL PARCO (BUGTI FILLING STATION) SKZ": "FUEL-SKZ-1",
    "TOTAL PARCO (MADINA FILLING STATION) SKZ": "FUEL-SKZ-2",
    "TOTAL PARCO FILLING STATION(ROSE MOUNT) RWP": "FUEL-RWP",
    "Divine CNG & Filling Station (P.v.t) Ltd(LHE APO))": "FUEL-LHE-1",
    "FINE FUELS TOTAL PARCO, KHUDA BUKSH COLONY, APO LAHORE": "FUEL-LHE-2",
    "TOTAL PARCO STATION Multan Road , Lahore, Punjab": "FUEL-LHE-3",
    "BABU 2 TOTAL PARCO (FSD)": "FUEL-FSD",
}
GROUP_TYPE = {"ER GEO FENCE": "Office", "Fuel Stations": "Fuel"}


def make_code(name, ftype, used):
    if name.strip() in CODE_OVERRIDES:
        code = CODE_OVERRIDES[name.strip()]
    else:
        n = name.strip().upper()
        m = re.match(r"^TCS\s+([A-Z0-9 ]+?)\s+OFFICE\s*$", n)
        if m:
            code = "TCS-" + m.group(1).replace(" ", "-")
        else:
            toks = [t for t in re.findall(r"[A-Z0-9]+", n) if t not in ("TCS", "TOTAL", "PARCO", "OFFICE", "STATION", "FILLING")]
            code = ("TCS-" if ftype == "Office" else "FUEL-") + "-".join(toks[:2])
    base, i = code, 2
    while code in used:
        code = f"{base}-{i}"; i += 1
    used.add(code)
    return code


def city_of(name, code):
    # the station token after the prefix: TCS-HO-GH -> HO ; FUEL-SKZ-1 -> SKZ
    parts = code.split("-")
    city = parts[1] if len(parts) > 1 else name
    return "KHI" if city == "HO" else city      # head office fences belong to Karachi


def centroid_and_radius(pts):
    lat = sum(p["lat"] for p in pts) / len(pts)
    lon = sum(p["lng"] for p in pts) / len(pts)
    kx = 111.0 * math.cos(math.radians(lat))
    # shoelace area in km² -> equivalent circle radius (used for the schematic view only)
    xy = [((p["lng"] - lon) * kx, (p["lat"] - lat) * 111.0) for p in pts]
    area = abs(sum(xy[i][0] * xy[(i + 1) % len(xy)][1] - xy[(i + 1) % len(xy)][0] * xy[i][1] for i in range(len(xy)))) / 2
    r_m = max(60, int(math.sqrt(area / math.pi) * 1000))
    return lat, lon, r_m


def load(path):
    d = json.load(open(path, encoding="utf-8"))
    groups = {g["id"]: g["title"] for g in d["groups"]}
    used, out = set(), []
    for f in d["geofences"]:
        ftype = GROUP_TYPE.get(groups.get(f["group_id"], ""), "Office")
        pts = json.loads(f["coordinates"]) if isinstance(f["coordinates"], str) else f["coordinates"]
        if f.get("type") == "circle" and f.get("center"):
            c = f["center"] if isinstance(f["center"], dict) else json.loads(f["center"])
            lat, lon, r = c["lat"], c["lng"], int(f["radius"] or 200); geo = None
        else:
            lat, lon, r = centroid_and_radius(pts)
            geo = json.dumps({"type": "Polygon", "coordinates": [[[p["lng"], p["lat"]] for p in pts] + [[pts[0]["lng"], pts[0]["lat"]]]]})
        code = make_code(f["name"], ftype, used)
        out.append({"code": code, "name": f["name"].strip(), "city": city_of(f["name"], code), "type": ftype,
                    "lat": lat, "lon": lon, "radius_m": r, "geojson": geo, "platform_id": f["id"], "group": groups.get(f["group_id"])})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("gexp"); ap.add_argument("--db", default="tcs_trips.db")
    ap.add_argument("--replace", action="store_true", help="delete existing fences (and lanes) first")
    ap.add_argument("--print", action="store_true", help="print the code mapping only")
    a = ap.parse_args()
    fences = load(a.gexp)
    if a.print:
        for f in fences:
            print(f"{f['code']:<24} {f['type']:<7} {f['name']}")
        return
    con = sqlite3.connect(a.db)
    if a.replace:
        con.execute("DELETE FROM lanes"); con.execute("DELETE FROM fences")
    con.executemany("""INSERT INTO fences(code,name,city,type,lat,lon,radius_m,geojson) VALUES (:code,:name,:city,:type,:lat,:lon,:radius_m,:geojson)
                       ON CONFLICT(code) DO UPDATE SET name=excluded.name,city=excluded.city,type=excluded.type,lat=excluded.lat,lon=excluded.lon,radius_m=excluded.radius_m,geojson=excluded.geojson""", fences)
    con.commit(); con.close()
    print(f"Imported {len(fences)} fences ({sum(f['type']=='Office' for f in fences)} offices, {sum(f['type']=='Fuel' for f in fences)} fuel stations) into {a.db}")


if __name__ == "__main__":
    main()
