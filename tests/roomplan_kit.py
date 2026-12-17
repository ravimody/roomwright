"""Synthetic RoomPlan scans for the converter's tests (tools/roomplan_import.py): no real home in them.

`make(room, layout, catalog)` turns a roomwright room (room.json + a layout) into a RoomPlan-shaped CapturedRoom JSON,
placed at a heading and offset in an ARKit-like world (y up, metres) with optional measurement noise, as a real scan
would be. It matches what real exports do where a converter could come to depend on it: a wall's local +z points into
the room, the floor polygon runs clockwise in plan, an object's +z is its front, `attributes` is a dict, every surface
has a `curve` key, chairs name the table they stand at as their parent, and there is no top-level `identifier`.

`scan(room, layout, heading)` returns that JSON (noise 0 by default) and a function mapping source plan coordinates
to the world, so every corner, door, window and item can be compared point by point after conversion.
"""
import json
import math
import re
import uuid
from pathlib import Path

import numpy as np
import roomplan_import as roomplan

CAT = roomplan.load_catalog()
FIXTURES = Path(__file__).resolve().parent / "fixtures/roomplan"
SYN_ARC = FIXTURES / "arcwall.structure.SYNTHETIC.json"  # MIT, hand-made: two walls, one curved
SYN_TWO = FIXTURES / "two-rooms.captured-room.SYNTHETIC.json"  # MIT, hand-made: two rooms, a partition door


KEYWORDS = [  # (RoomPlan category, words in a catalog type id or name)
    ("bed", ("bed",)),
    ("sofa", ("sofa", "couch", "loveseat", "sectional", "settee")),
    ("television", ("tv", "television")),
    ("chair", ("chair", "stool", "armchair", "recliner")),
    ("table", ("table", "desk")),
    ("storage", ("bookcase", "shelf", "shelves", "dresser", "cabinet", "wardrobe", "chest", "nightstand", "console",
                 "credenza", "sideboard", "storage", "toy_box", "armoire", "secretary", "bureau")),
]
SKIP = ("lamp", "rug", "plant", "art", "vase", "book", "pillow", "throw", "candle", "light", "mirror", "basket", "curtain",
        "crate", "speaker", "sconce", "frame", "print", "tray", "bin", "chandelier", "pendant", "fan", "toy")


def roomplan_category(type_id: str, entry: dict) -> str | None:
    if entry.get("roomplan"):
        return entry["roomplan"]
    tokens = set(re.split(r"[^a-z]+", f"{type_id} {entry.get('name', '')}".lower()))
    tokens |= {t[:-1] for t in tokens if t.endswith("s")}
    if tokens & set(SKIP):
        return None
    for cat, words in KEYWORDS:
        if tokens & set(words) or any(t.startswith(w) for t in tokens for w in words if len(w) > 4):
            return cat
    return None


def _uuid(rng):
    return str(uuid.UUID(int=int(rng.integers(0, 2**63)) << 64 | int(rng.integers(0, 2**63)))).upper()


def _cols(x, y, z, p):
    """simd_float4x4 Codable form: the four columns, flattened."""
    return [*map(float, x), 0.0, *map(float, y), 0.0, *map(float, z), 0.0, *map(float, p), 1.0]


def make(room: dict, layout: dict, catalog: dict, seed: int = 7, noise: float = 0.015, heading_deg: float | None = None,
         floor_polygon: bool = True) -> dict:
    rng = np.random.default_rng(seed)
    th = math.radians(heading_deg if heading_deg is not None else float(rng.uniform(0, 360)))
    off = np.array([rng.uniform(-3, 3), -1.4, rng.uniform(-3, 3)])  # ARKit world origin is where the session began
    G = np.array([[math.cos(th), 0, math.sin(th)], [0, 1, 0], [-math.sin(th), 0, math.cos(th)]])  # yaw about +y

    def W(px, py, z):  # plan (x, y) + height -> world
        return G @ np.array([px, z, -py]) + off

    def Wd(dx, dy):  # plan direction -> world direction
        return G @ np.array([dx, 0.0, -dy])

    up = G @ np.array([0.0, 1.0, 0.0])
    n = lambda: float(rng.normal(0, noise))
    h = float(room.get("wallHeight", 2.6))
    out = room["outline"]
    walls, wall_edges = [], []
    for i in range(len(out)):
        a, b = np.array(out[i], float), np.array(out[(i + 1) % len(out)], float)
        L = float(np.linalg.norm(b - a))
        d = (b - a) / L
        c = (a + b) / 2
        z = Wd(-d[1], d[0])  # the outline is counter-clockwise: the room is on the left, and +z points into it
        x = np.cross(up, z)
        wid = _uuid(rng)
        walls.append({"identifier": wid, "category": {"wall": {}}, "confidence": {"high": {}},
                      "dimensions": [L + n(), h + n() / 2, 0.0], "transform": _cols(x, up, z, W(c[0] + n(), c[1] + n(), h / 2)),
                      "polygonCorners": [], "completedEdges": [], "story": 0, "parentIdentifier": None, "curve": None})
        wall_edges.append((a, b, wid, x, z))

    def on_wall(pa, pb):
        mid = (np.array(pa, float) + np.array(pb, float)) / 2
        best = None
        for a, b, wid, x, z in wall_edges:
            ab = b - a
            t = max(0, min(1, float((mid - a) @ ab) / float(ab @ ab)))
            dd = float(np.linalg.norm(mid - (a + t * ab)))
            if best is None or dd < best[0]:
                best = (dd, wid, x, z)
        return mid, best[1], best[2], best[3]

    doors, openings, windows = [], [], []
    for d in room.get("doors", []):
        mid, wid, x, z = on_wall(d["a"], d["b"])
        wdt = float(np.linalg.norm(np.array(d["b"], float) - np.array(d["a"], float)))
        ht = float(d.get("height", 2.03))
        el = {"identifier": _uuid(rng), "parentIdentifier": wid, "confidence": {"high": {}}, "story": 0,
              "dimensions": [wdt + n(), ht + n() / 2, 0.0], "transform": _cols(x, up, z, W(mid[0] + n(), mid[1] + n(), ht / 2)),
              "polygonCorners": [], "completedEdges": [], "curve": None}
        if d.get("style") == "opening":
            el["category"] = {"opening": {}}
            openings.append(el)
        else:
            el["category"] = {"door": {"isOpen": bool(rng.integers(0, 2))}}
            doors.append(el)
    for w in room.get("windows", []):
        mid, wid, x, z = on_wall(w["a"], w["b"])
        wdt = float(np.linalg.norm(np.array(w["b"], float) - np.array(w["a"], float)))
        z0, z1 = float(w.get("z0", 0.8)), float(w.get("z1", 2.1))
        windows.append({"identifier": _uuid(rng), "parentIdentifier": wid, "category": {"window": {}},
                        "confidence": {"medium": {}}, "story": 0, "dimensions": [wdt + n(), z1 - z0 + n() / 2, 0.0],
                        "transform": _cols(x, up, z, W(mid[0] + n(), mid[1] + n(), (z0 + z1) / 2)),
                        "polygonCorners": [], "completedEdges": [], "curve": None})

    floors = []
    if floor_polygon:
        poly = np.array(out, float)
        c = poly.mean(axis=0)
        fx, fy = Wd(1, 0), Wd(0, 1)
        fz = np.cross(fx, fy)
        corners = [[float(p[0] - c[0] + n()), float(p[1] - c[1] + n()), 0.0] for p in poly[::-1]]  # clockwise in plan
        ext = poly.max(axis=0) - poly.min(axis=0)
        floors.append({"identifier": _uuid(rng), "category": {"floor": {}}, "confidence": {"high": {}}, "story": 0,
                       "dimensions": [float(ext[0]), float(ext[1]), 0.0], "transform": _cols(fx, fy, fz, W(c[0], c[1], 0.0)),
                       "polygonCorners": corners, "completedEdges": [], "parentIdentifier": None, "curve": None})

    objects = []
    for it in layout.get("items", []):
        e = {**catalog.get(it["type"], {}), **it}
        cat = roomplan_category(it["type"], catalog.get(it["type"], {}))
        if not cat or e.get("hang") == "ceiling" or float(e.get("z", 0)) > 1.0:
            continue
        w, d, hh = float(e.get("w", 0.6)), float(e.get("d", 0.6)), float(e.get("h", 0.8))
        rot = math.radians(float(e.get("rot", 0)) + float(rng.normal(0, 1.0)))
        f = np.array([math.sin(rot), -math.cos(rot)])  # front direction in plan
        zax = Wd(*f)
        xax = np.cross(up, zax)
        z = float(e.get("z", 0))
        objects.append({"identifier": _uuid(rng), "category": {cat: {}}, "confidence": {"high": {}}, "story": 0,
                        "dimensions": [w + n(), hh + n() / 2, d + n()], "attributes": {}, "parentIdentifier": None,
                        "transform": _cols(xax, up, zax, W(float(e["x"]) + n(), float(e["y"]) + n(), z + hh / 2)),
                        "_at": (float(e["x"]), float(e["y"]))})
    tables = [o for o in objects if "table" in o["category"]]
    for o in objects:  # RoomPlan parents a chair to the table it stands at
        if "chair" in o["category"] and tables:
            near = min(tables, key=lambda t: math.dist(t["_at"], o["_at"]))
            if math.dist(near["_at"], o["_at"]) < 1.2:
                o["parentIdentifier"] = near["identifier"]
    for o in objects:
        del o["_at"]
    for fx in room.get("fixtures", []):
        if fx.get("kind") != "fireplace":
            continue
        if "x0" in fx:
            cx, cy, wdt, f = (fx["x0"] + fx["x1"]) / 2, fx["y"], fx["x1"] - fx["x0"], (0, -1 if fx.get("wall") == "north" else 1)
        else:
            cx, cy, wdt, f = fx["x"], (fx["y0"] + fx["y1"]) / 2, fx["y1"] - fx["y0"], (-1 if fx.get("wall") == "east" else 1, 0)
        zax = Wd(*f)
        xax = np.cross(up, zax)
        hh = float(fx.get("z1", 1.2))
        objects.append({"identifier": _uuid(rng), "category": {"fireplace": {}}, "confidence": {"high": {}}, "story": 0,
                        "dimensions": [wdt, hh, 0.3], "attributes": {}, "parentIdentifier": None,
                        "transform": _cols(xax, up, zax, W(cx - f[0] * 0.15, cy - f[1] * 0.15, hh / 2))})

    return {"story": 0, "version": 2, "walls": walls, "doors": doors, "windows": windows,
            "openings": openings, "floors": floors, "objects": objects, "sections": [],
            "_synthetic": "made by tests/roomplan_kit.py from a roomwright room; not a real scan"}



# ---- converting and comparing ----

_last = {}


def convert(doc):
    """roomplan.convert plus the origin shift it applied; the frame is kept for `mapper` and `frame`."""
    room, lay, notes = roomplan.convert(doc, "t")
    _last.update(room["source"])
    return room, lay, notes, np.array(room["source"]["offset"])


def frame():
    """(R, o) of the last conversion: room plan = R @ to_plan(world) - o."""
    return roomplan.rot2(-math.radians(_last["rotationDeg"])), np.array(_last["offset"])


def base_room(outline, doors=(), windows=(), h=2.6, fixtures=()):
    return {"name": "t", "outline": [list(map(float, p)) for p in outline], "wallHeight": h,
            "ceiling": {"top": h, "downstands": []}, "doors": list(doors), "windows": list(windows),
            "fixtures": list(fixtures), "cameras": {}}


def door(a, b, height=2.03, **kw):
    return {"id": "d", "a": list(a), "b": list(b), "height": height, **kw}


def window(a, b, z0=0.9, z1=2.1):
    return {"id": "w", "a": list(a), "b": list(b), "z0": z0, "z1": z1}


def item(iid, typ, x, y, rot=0, **kw):
    return {"id": iid, "type": typ, "x": x, "y": y, "rot": rot, **kw}


def scan(room, layout=None, heading=30.0, seed=3, noise=0.0, floor_polygon=True):
    layout = layout or {"name": "x", "items": []}
    doc = make(room, layout, CAT, seed=seed, noise=noise, heading_deg=heading, floor_polygon=floor_polygon)
    doc = json.loads(json.dumps(doc))
    # replicate synth's placement (same RNG draws) to know where each source point lands in the world
    rng = np.random.default_rng(seed)
    th = math.radians(heading)
    off = np.array([rng.uniform(-3, 3), -1.4, rng.uniform(-3, 3)])
    G = np.array([[math.cos(th), 0, math.sin(th)], [0, 1, 0], [-math.sin(th), 0, math.cos(th)]])

    def world(p):
        return G @ np.array([p[0], 0.0, -p[1]]) + off
    return doc, world


def mapper(doc, world, o):
    """source plan point -> converter output plan point, for the doc converted last."""
    R, o = frame()

    def f(p):
        return R @ roomplan.to_plan(world(p)) - o

    def fdir(v):
        w = world(v) - world((0, 0))
        return R @ roomplan.dir_plan(w)
    return f, fdir


def front_of(rot_deg):
    r = math.radians(rot_deg)
    return np.array([math.sin(r), -math.cos(r)])


def seg_dist(p, a, b):
    return roomplan.seg_dist(np.asarray(p, float), np.asarray(a, float), np.asarray(b, float))[0]


def outline_dist(p, outline):
    return min(seg_dist(p, outline[i], outline[(i + 1) % len(outline)]) for i in range(len(outline)))


def on_edge(p, outline, tol=0.03):
    """The engine's rule (tools/validate_room.py on_edge): index of the outline edge p lies on, else None."""
    n = len(outline)
    for i in range(n):
        (ax, ay), (bx, by) = outline[i], outline[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy)
        if L < 1e-9:
            continue
        t = ((p[0] - ax) * dx + (p[1] - ay) * dy) / L
        d = abs((p[0] - ax) * dy - (p[1] - ay) * dx) / L
        if d < tol and -tol < t < L + tol:
            return i
    return None


def segs_cross(p1, p2, p3, p4):
    def ccw(a, b, c):
        return (c[1] - a[1]) * (b[0] - a[0]) - (b[1] - a[1]) * (c[0] - a[0])
    d1, d2 = ccw(p3, p4, p1), ccw(p3, p4, p2)
    d3, d4 = ccw(p1, p2, p3), ccw(p1, p2, p4)
    return (d1 * d2 < -1e-12) and (d3 * d4 < -1e-12)


def is_simple(outline):
    n = len(outline)
    for i in range(n):
        for j in range(i + 1, n):
            if j == i or (j + 1) % n == i or (i + 1) % n == j:
                continue
            if segs_cross(outline[i], outline[(i + 1) % n], outline[j], outline[(j + 1) % n]):
                return False
    return True


def engine_valid(room):
    """The engine's consistency rules for a room; a list of problems (empty = valid)."""
    return roomplan.validate(room)


# ---- shapes (CCW, metres, origin at the SW corner of the bounding box) ----
RECT = [[0, 0], [4.6, 0], [4.6, 3.6], [0, 3.6]]
LSHAPE = [[0, 0], [5.4, 0], [5.4, 3.0], [3.0, 3.0], [3.0, 5.2], [0, 5.2]]
USHAPE = [[0, 0], [6.6, 0], [6.6, 5.0], [4.6, 5.0], [4.6, 2.6], [2.0, 2.6], [2.0, 5.0], [0, 5.0]]
TSHAPE = [[1.8, 0], [4.2, 0], [4.2, 2.4], [6.0, 2.4], [6.0, 5.0], [0, 5.0], [0, 2.4], [1.8, 2.4]]
CHAMFER = [[0, 0], [5.0, 0], [5.0, 2.6], [3.6, 4.0], [0, 4.0]]  # one 45-degree wall
BAY = [[0, 0], [4.6, 0], [4.6, 4.0], [3.5, 4.0], [3.05, 4.55], [1.55, 4.55], [1.1, 4.0], [0, 4.0]]  # canted bay window
SKEW4 = [[0, 0], [5.0, 0], [5.28, 4.0], [0, 4.0]]  # the east wall is 4 degrees off square (old house)
SKEW5_LONG = [[0, 0], [7.0, 0], [7.0, 3.6], [0, 4.2]]  # the north wall falls 0.6 m over 7 m (4.9 degrees)
HEX = [[1.5, 0], [4.5, 0], [6.0, 2.6], [4.5, 5.2], [1.5, 5.2], [0, 2.6]]
BATH = [[0, 0], [1.5, 0], [1.5, 2.1], [0, 2.1]]
CHIMNEY = [[0, 0], [4.6, 0], [4.6, 3.8], [2.9, 3.8], [2.9, 3.45], [1.7, 3.45], [1.7, 3.8], [0, 3.8]]  # chimney breast
SHAPES = {"rect": RECT, "L": LSHAPE, "U": USHAPE, "T": TSHAPE, "chamfer": CHAMFER, "bay": BAY, "skew4": SKEW4,
          "skew5long": SKEW5_LONG, "hex": HEX, "bath": BATH, "chimney": CHIMNEY}


def footprints(items):
    """Each item's footprint corners (front is -y at rot 0; w along its own x)."""
    out = []
    for it in items:
        r = math.radians(it.get("rot", 0))
        ex, ez = np.array([math.cos(r), math.sin(r)]), np.array([math.sin(r), -math.cos(r)])
        c = np.array([it["x"], it["y"]])
        out.append([c + ex * sx * it["w"] / 2 + ez * sz * it["d"] / 2 for sx, sz in ((-1, -1), (1, -1), (1, 1), (-1, 1))])
    return out


# ---- a plain furnished room, in place of a real scan: two doors, two windows, five pieces ----
BASE_ROOM = base_room([[0, 0], [5.0, 0], [5.0, 4.0], [0, 4.0]], [door((0, 0.5), (0, 1.4)), door((2.0, 4.0), (2.9, 4.0))],
                      [window((1.0, 0), (2.4, 0)), window((5.0, 1.2), (5.0, 2.6))])
BASE_LAYOUT = {"name": "x", "items": [item("sofa", "sofa", 2.6, 1.05, 180), item("coffee", "coffee_table", 2.6, 2.2),
                                      item("desk", "desk", 1.0, 3.55, 0), item("chair", "desk_chair", 1.0, 2.9, 180),
                                      item("arm", "armchair", 4.45, 3.3, 270)]}


def base_doc():
    """The plain room as a RoomPlan scan (heading 30 degrees), the desk chair marked as a swivel chair."""
    doc, _world = scan(BASE_ROOM, BASE_LAYOUT, heading=30)
    for o in doc["objects"]:
        if "chair" in o["category"] and o["dimensions"][1] > 0.9:
            o["attributes"] = {"ChairType": "swivel"}
    return json.loads(json.dumps(doc))


# ---- open spaces: an open-plan eating area (walls on two sides) and a patio (no walls) ----
OPEN_ROOM = base_room([[0, 0], [5.0, 0], [5.0, 4.0], [0, 4.0]], [door((0, 0.6), (0, 1.5))], [window((1.5, 0), (3.5, 0))])
OPEN_LAYOUT = {"name": "x", "items": [item("table", "dining_table", 2.4, 2.0), item("c1", "dining_chair", 2.4, 1.3, 180),
                                      item("c2", "dining_chair", 2.4, 2.7, 0), item("shelf", "bookcase", 0.2, 2.6, 90)]}
OPEN_WALLS = (0, 3)  # the south and west walls stay; east and north are open to the rest of the home
PATIO_ROOM = base_room([[0, 0], [5.0, 0], [5.0, 4.0], [0, 4.0]])
PATIO_LAYOUT = {"name": "x", "items": [item("table", "dining_table", 2.5, 1.8), item("c1", "dining_chair", 2.5, 1.1, 180),
                                       item("c2", "dining_chair", 2.5, 2.5, 0), item("sofa", "sofa", 2.5, 3.5, 180)]}


def open_doc(walls=OPEN_WALLS, room=OPEN_ROOM, layout=OPEN_LAYOUT, heading=30.0, floor_polygon=True):
    """A scan of `room` with only the walls on the edges in `walls` (by outline edge), as RoomPlan sees an open space."""
    doc, _world = scan(room, layout, heading=heading, floor_polygon=floor_polygon)
    doc["walls"] = [w for k, w in enumerate(doc["walls"]) if k in walls]
    return json.loads(json.dumps(doc))


def patio_doc(**kw):
    return open_doc(walls=(), room=PATIO_ROOM, layout=PATIO_LAYOUT, **kw)
