"""
Station guide: reads a TfL Stop Structure layout and answers
"which exit, how many minutes, lifts or stairs".

What the XML holds (worked out from St James's Park and London Bridge):
  stopArea      one place in the station: entrance, platform, ticket hall, bus stop
                level  0 street, negative below ground
                areaGid  NaPTAN id of the place:
                         4900... entrance, 9400.../9100... platform, 490G... bus stop
  footpathInfo  a walk from one area to another (listed once per direction)
                footpathPartInfo type = LEVEL, STAIRS, ESCALATOR, ELEVATOR, RAMP
                attributes duration is in tenths of a minute (45 = 4.5 min)

Usage:
  python station_guide.py 940GZZLUSJP              # list exits and platforms
  python station_guide.py 940GZZLUSJP --step-free  # only lifts, ramps, level paths
  python station_guide.py samples/st_james_park.xml
"""
import heapq
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

NOT_STEP_FREE = {"STAIRS", "ESCALATOR"}

# areaName prefixes TfL uses for platforms, e.g. "DisEB" = District eastbound
LINE_CODES = {
    "Bak": "Bakerloo", "Cen": "Central", "Cir": "Circle", "Dis": "District",
    "Eli": "Elizabeth line", "H&C": "Hammersmith & City", "Ham": "Hammersmith & City",
    "Jub": "Jubilee", "Met": "Metropolitan", "Nor": "Northern", "Pic": "Piccadilly",
    "Vic": "Victoria", "W&C": "Waterloo & City", "DLR": "DLR", "Ove": "Overground",
}
DIRECTIONS = {"EB": "eastbound", "WB": "westbound", "NB": "northbound", "SB": "southbound"}


@dataclass
class Area:
    key: str                 # "stopID:area", unique inside one layout
    name: str                # TfL short code, e.g. "B-TOT", "DisEB"
    stop_name: str
    level: int
    area_type: int
    gid: str                 # station NaPTAN id
    area_gid: str            # NaPTAN id of this area, if any
    lines: list = field(default_factory=list)

    @property
    def kind(self):
        g, n = self.area_gid, self.name
        if g.startswith("490G") or self.gid.startswith("490G") or n.startswith("Bus"):
            return "bus"
        if g.startswith("9300"):
            return "pier"
        if g.startswith("4900") or re.match(r"^[A-Z]-", n):
            return "entrance"
        if self.lines or (re.match(r"^(9400|9100)", g) and g[-1].isdigit()):
            return "platform"
        if n.startswith("Book") or "ticket" in n.lower():
            return "ticket hall"
        return "other"

    def label(self):
        if self.kind == "platform":
            m = re.match(r"^(.{3})(EB|WB|NB|SB)?", self.name)
            if m and m.group(1) in LINE_CODES:
                line = LINE_CODES[m.group(1)]
                return f"{line} {DIRECTIONS.get(m.group(2) or '', '')}".strip() + " platform"
            rail = re.match(r"^RPL\s*(\d+)$", self.name)          # National Rail, e.g. RPL23
            if rail:
                d = rail.group(1)
                if len(d) == 2 and int(d[1]) == int(d[0]) + 1:   # "23" = platforms 2-3
                    return f"National Rail platforms {d[0]}–{d[1]}"
                return f"National Rail platform {d}"
            if self.name.startswith("RPL"):
                return f"National Rail platforms ({self.name})"
            if self.lines:
                return " / ".join(self.lines[:2]) + " platform"
        if self.kind == "entrance":
            return f"Entrance {self.name}"
        if self.kind == "ticket hall":
            return "ticket hall"
        return self.name or self.stop_name


@dataclass
class Walk:
    to: str
    minutes: float
    types: list              # e.g. ["STAIRS"], ["LEVEL", "ELEVATOR"]
    metres: int


def parse(xml_text):
    """Turn Stop Structure XML into ({area_key: Area}, {area_key: [Walk]})."""
    root = ET.fromstring(xml_text)
    err = root.find(".//itdMessage[@type='error']")
    if err is not None:
        raise ValueError(f"TfL returned an error: {err.text}")

    areas = {}
    for sal in root.iter("stopAreaLines"):
        sa = sal.find("stopArea")
        pt = sa.find("itdPoint") if sa is not None else None
        if pt is None:
            continue
        key = f"{pt.get('stopID')}:{pt.get('area')}"
        lines = []
        for sl in sal.iter("itdServingLine"):
            name = sl.get("name") or sl.get("number") or sl.get("symbol") or ""
            if name and name not in lines:
                lines.append(name)
        areas[key] = Area(key, sa.get("areaName", ""), sa.get("stopName", ""),
                          int(sa.get("level", 0)), int(sa.get("areaType", 0)),
                          pt.get("gid", ""), pt.get("areaGid", ""), lines)

    walks = {}
    for fp in root.iter("footpathInfo"):
        ends = fp.findall("itdPoint")
        if len(ends) < 2:
            continue
        a = f"{ends[0].get('stopID')}:{ends[0].get('area')}"
        b = f"{ends[1].get('stopID')}:{ends[1].get('area')}"
        types, tenths = [], 0
        for part in fp.iter("footpathPartInfo"):
            types.append(part.get("type", "LEVEL"))
            att = part.find("attributes")
            tenths += int(att.get("duration", 0)) if att is not None else 0
        minutes = tenths / 10 if tenths else float(fp.get("duration", 0))
        walks.setdefault(a, []).append(Walk(b, minutes, types, int(fp.get("distance", 0))))
    return areas, walks


def shortest(areas, walks, start, goal, step_free=False):
    """Quickest walk from area start to area goal. Returns (minutes, [(area, Walk), ...]) or None."""
    best = {start: 0.0}
    heap = [(0.0, start, [])]
    while heap:
        mins, here, path = heapq.heappop(heap)
        if here == goal:
            return mins, path
        if mins > best.get(here, 1e9):
            continue
        for w in walks.get(here, []):
            if step_free and NOT_STEP_FREE & set(w.types):
                continue
            # do not walk through bus stops, or out of one exit and in another
            if w.to != goal and areas.get(w.to) and areas[w.to].kind in ("bus", "entrance"):
                continue
            m = mins + w.minutes
            if m < best.get(w.to, 1e9):
                best[w.to] = m
                heapq.heappush(heap, (m, w.to, path + [(here, w)]))
    return None


def describe(areas, path):
    """'Platform -> stairs -> ticket hall -> ramp -> Entrance A-PET'"""
    if not path:
        return ""
    out = [areas[path[0][0]].label()]
    for _, w in path:
        how = "/".join(t.lower() for t in w.types if t != "LEVEL") or "walk"
        out.append(f"{how} → {areas[w.to].label()}")
    return " → ".join(out)


def exits_from(areas, walks, platform_key, step_free=False):
    """Every entrance reachable from one platform, quickest first."""
    rows = []
    for k, a in areas.items():
        if a.kind != "entrance":
            continue
        r = shortest(areas, walks, platform_key, k, step_free)
        if r:
            rows.append({"exit": a.label(), "area_gid": a.area_gid, "minutes": round(r[0], 1),
                         "step_free": not any(NOT_STEP_FREE & set(w.types) for _, w in r[1]),
                         "route": describe(areas, r[1])})
    return sorted(rows, key=lambda r: r["minutes"])


def entrance_info(stop_point_json):
    """Entrance NaPTAN ids (4900...) -> {name, lat, lon} from the Unified API StopPoint.
    TfL often names every entrance just "<station> Station"; then the name is left empty
    and the short code from the layout is kept. lat/lon are used to pick the exit
    nearest the traveller's destination."""
    station = stop_point_json.get("commonName", "")
    info = {}

    def walk(node):
        if isinstance(node, dict):
            nid = node.get("naptanId") or node.get("id") or ""
            if nid.startswith("4900"):
                name = node.get("commonName", "")
                ind = node.get("indicator", "")
                if not name or name == station or name.lower().endswith("station"):
                    name = ind if ind and not ind.lower().startswith("entrance") else ""
                info[nid] = {"name": name, "lat": node.get("lat"), "lon": node.get("lon")}
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(stop_point_json)
    return info


def guide(stop_id_or_file, step_free=False):
    """Load a layout (live or from file) and return platforms with their exits."""
    p = Path(stop_id_or_file)
    areas, walks, info = load(stop_id_or_file)
    out = []
    for k, a in areas.items():
        if a.kind != "platform":
            continue
        rows = exits_from(areas, walks, k, step_free)
        for r in rows:
            e = info.get(r["area_gid"], {})
            if e.get("name"):
                r["exit"] = f"{r['exit']} ({e['name']})"
            r["lat"], r["lon"] = e.get("lat"), e.get("lon")
        out.append({"platform": a.label(), "level": a.level, "exits": rows})
    return out


def find_area(areas, name):
    """Area key by TfL short code ('JubWB', 'RPL23', 'A-DUK') or by label text."""
    for k, a in areas.items():
        if a.name.lower() == name.lower():
            return k
    for k, a in areas.items():
        if name.lower() in a.label().lower():
            return k
    return None


def walk_between(stop_id_or_file, from_name, to_name, step_free=False):
    """Interchange or exit walk inside one station, e.g. ('RPL23', 'JubWB').
    Returns {"minutes", "step_free", "route"} or None if no route."""
    areas, walks, _ = load(stop_id_or_file)
    a, b = find_area(areas, from_name), find_area(areas, to_name)
    if not (a and b):
        raise ValueError(f"area not found: {from_name if not a else to_name}")
    r = shortest(areas, walks, a, b, step_free)
    if not r:
        return None
    return {"minutes": round(r[0], 1),
            "step_free": not any(NOT_STEP_FREE & set(w.types) for _, w in r[1]),
            "route": describe(areas, r[1])}


def load(stop_id_or_file):
    p = Path(stop_id_or_file)
    if p.suffix == ".xml" and p.exists():
        areas, walks = parse(p.read_text(encoding="utf-8"))
        return areas, walks, {}
    import tfl_api as t
    areas, walks = parse(t.stop_structure(stop_id_or_file))
    info = entrance_info(t.stop_point(stop_id_or_file)) if not stop_id_or_file.isdigit() else {}
    return areas, walks, info


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    src = args[0] if args else "samples/st_james_park.xml"
    step_free = "--step-free" in sys.argv
    if "--areas" in sys.argv:              # list every area, to check the labels
        areas, walks, info = load(src)
        for k, a in areas.items():
            print(f"{k:<12} {a.kind:<11} lvl {a.level:>2}  {a.name:<8} {a.area_gid:<14} "
                  f"{a.stop_name[:30]:<30} {', '.join(a.lines[:3])}")
        sys.exit()
    if "--walk" in sys.argv:               # python station_guide.py 940GZZLULNB --walk RPL23 JubWB
        print(walk_between(src, args[1], args[2], step_free))
        sys.exit()
    for plat in guide(src, step_free):
        print(f"\n{plat['platform']} (level {plat['level']})")
        if not plat["exits"]:
            print("  no exit found" + (" without stairs or escalators" if step_free else ""))
        for r in plat["exits"]:
            flag = "step-free" if r["step_free"] else "stairs"
            print(f"  {r['minutes']:>4} min  {r['exit']:<14} [{flag}]  {r['route']}")
