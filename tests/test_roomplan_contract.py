"""The converter's contract: ScanError reasons and messages, notes in plain words, limits and speed, and the room
frame it records."""
import contextlib
import copy
import json
import math
import re
import time

import numpy as np
import pytest
import roomplan_import as roomplan
import roomplan_kit as sk

import roomgraph as rooms

BASE = sk.base_doc()
nan = float("nan")


def mut(fn):
    d = copy.deepcopy(BASE)
    fn(d)
    return json.loads(json.dumps(d))  # as it arrives: Python's json accepts NaN and Infinity


def _tiny(d):
    for key in ("walls", "floors", "doors", "windows", "objects"):
        for e in d[key]:
            e["dimensions"] = [v * 0.2 for v in e["dimensions"]]
            e["transform"][12], e["transform"][14] = e["transform"][12] * 0.2, e["transform"][14] * 0.2
    d["floors"][0]["polygonCorners"] = [[v * 0.2 for v in c] for c in d["floors"][0]["polygonCorners"]]
    for w in d["walls"]:
        w["dimensions"][1] = 2.5


def _millimetres(d):
    for key in ("walls", "doors", "windows", "floors", "objects"):
        for e in d[key]:
            e["dimensions"] = [v * 1000 for v in e["dimensions"]]
            e["transform"][12:15] = [v * 1000 for v in e["transform"][12:15]]


REJECTS = {
    "no_walls": [lambda d: d.update(walls=[]), lambda d: d.clear(),
                 lambda d: [w["dimensions"].__setitem__(0, 0.05) for w in d["walls"]]],
    "too_small": [_tiny],
    "partial": [lambda d: (d.update(walls=d["walls"][:2]), d.update(floors=[])),
                lambda d: [w["dimensions"].__setitem__(1, 1.0) for w in d["walls"]]],
    "invalid": [lambda d: d["walls"][0]["transform"].__setitem__(12, nan),
                lambda d: d["walls"][0]["transform"].__setitem__(12, float("inf")),
                lambda d: d["walls"][0]["transform"].__setitem__(12, "NaN"),
                lambda d: d["floors"][0]["polygonCorners"][0].__setitem__(0, nan),
                lambda d: d["walls"][0].pop("transform"),
                lambda d: d["walls"][0].update(dimensions=[1.0, 2.0]),
                lambda d: d.update(walls="abc"),
                lambda d: d.update(objects=[copy.deepcopy(d["objects"][0]) for _ in range(401)]),
                lambda d: d.update(walls=[copy.deepcopy(d["walls"][i % 4]) for i in range(401)]),
                lambda d: [w["dimensions"].__setitem__(1, 100.0) for w in d["walls"]],
                lambda d: d["floors"][0].update(polygonCorners=[[0, 0, 0]] * 401),
                _millimetres],
}


@pytest.mark.parametrize("reason,k", [(r, k) for r, fns in REJECTS.items() for k in range(len(fns))])
def test_scan_error_reason_and_a_message_for_the_person(reason, k):
    with pytest.raises(roomplan.ScanError) as e:
        roomplan.convert(mut(REJECTS[reason][k]), "x")
    assert e.value.reason == reason
    msg = str(e.value)
    assert msg[0].isupper() and msg.endswith(".") and len(msg) < 140
    assert not re.search(r"float|NaN|array|unpack|Error|\bm2\b|transform|None|\d m\b", msg), msg


@pytest.mark.parametrize("doc", [None, [], "scan", 3, {"walls": [None]}, {"rooms": ["x"]}, {"room": {"walls": 5}}])
def test_not_a_scan_is_invalid_or_has_no_walls(doc):
    with pytest.raises(roomplan.ScanError) as e:
        roomplan.convert(doc, "x")
    assert e.value.reason in ("invalid", "no_walls")


def test_scan_error_is_a_value_error():
    assert issubclass(roomplan.ScanError, ValueError)
    assert set(roomplan.MESSAGES) == {"no_walls", "too_small", "partial", "invalid", "no_floor"}


@pytest.mark.parametrize("fn", [
    lambda d: d["objects"][0]["transform"].__setitem__(13, nan),
    lambda d: d["objects"][0]["dimensions"].__setitem__(1, "NaN"),  # Swift's non-conforming float strategy
    lambda d: d["objects"][0].update(dimensions=[1.0, 1.0]),
    lambda d: d["objects"][0].update(dimensions=None),
    lambda d: d["objects"].__setitem__(0, None),
    lambda d: d["doors"][0]["transform"].__setitem__(12, nan),
    lambda d: d["windows"][0]["dimensions"].__setitem__(0, nan),
])
def test_one_unreadable_door_window_or_object_is_left_out_and_said(fn):
    """A bad wall spoils the room; a bad door, window or object is only left out."""
    good = roomplan.convert(mut(lambda d: None), "x")
    room, lay, notes = roomplan.convert(mut(fn), "x")
    n0 = len(good[1]["items"]) + len(good[0]["doors"]) + len(good[0]["windows"])
    assert len(lay["items"]) + len(room["doors"]) + len(room["windows"]) == n0 - 1
    assert any("couldn't be read" in n for n in notes), notes
    assert not sk.engine_valid(room)
    assert json.loads(json.dumps(room, allow_nan=False)) and json.loads(json.dumps(lay, allow_nan=False))


def test_notes_are_plain_sentences_in_metres_and_feet():
    seen = roomplan.convert(json.loads(sk.SYN_TWO.read_text()), "x")[2]
    two = sk.base_room([[0, 0], [7, 0], [7, 5], [0, 5]], [sk.door((7, 0.4), (7, 1.3)), sk.door((0.5, 0), (2.6, 0))])
    doc, world = sk.scan(two, heading=20)
    a, b = world((3.0, 0.0)), world((3.0, 5.0))
    w = copy.deepcopy(doc["walls"][1])
    w["identifier"] = "PARTITION"
    w["transform"][12], w["transform"][14] = (a[0] + b[0]) / 2, (a[2] + b[2]) / 2
    doc["walls"].append(w)
    seen += roomplan.convert(json.loads(json.dumps(doc)), "x")[2]
    room = sk.base_room(sk.RECT, [sk.door((1.0, 0), (3.4, 0))])
    doc, _world = sk.scan(room, {"items": [sk.item("s", "sofa", 2.3, 3.4, 0)]}, heading=0)
    doc["walls"] = doc["walls"][:3]
    doc["windows"] = []
    seen += roomplan.convert(doc, "x")[2]
    assert len(seen) >= 6
    for n in seen:
        assert n[0].isupper() and n.endswith(".") and len(n) <= 150, n
        assert not re.search(r"CHECK|RoomPlan|\bm2\b|polygon|outline|parent|None|nan", n), n
        for m in re.finditer(r"\d(\.\d+)? (m|cm)\b", n):  # metric first, then feet and inches
            assert re.match(r" \(\d+ (ft|in)", n[m.end():]), n
    assert any(re.search(r"\d+ ft( \d+ in)?", n) for n in seen) and any("sq ft" in n and "m²" in n for n in seen)


def test_ft_in():
    assert roomplan.ft_in(3.2) == "10 ft 6 in" and roomplan.ft_in(3.048) == "10 ft" and roomplan.ft_in(0.2) == "8 in"
    assert roomplan.ft_in(3.6449) == "12 ft"  # 11 ft 11.5 in rounds up to a whole foot, not "11 ft 12 in"


def test_the_room_frame_is_recorded():
    """source.rotationDeg, offset and floorY map any world point (a keyframe's camera) into the room."""
    doc = sk.base_doc()
    room, _lay, _notes = roomplan.convert(doc, "x")
    src = room["source"]
    R, o = roomplan.rot2(-math.radians(src["rotationDeg"])), np.array(src["offset"])
    for e in (e for e in roomplan.parse(doc) if e.kind == "wall"):
        p = R @ roomplan.to_plan(e.center) - o
        assert sk.outline_dist(p, room["outline"]) < 0.03
        assert abs((e.center[1] - e.dims[1] / 2) - src["floorY"]) < 0.05
    assert src["rooms"] == 1 and src["guessedEdge"] == 0 and src["notes"] == _notes and isinstance(src["diagnostics"], list)


def test_sample_with_a_fireplace_converts():
    room0 = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))], [sk.window((1.0, 0), (2.4, 0))], fixtures=[
        {"id": "fp", "kind": "fireplace", "wall": "north", "x0": 1.6, "x1": 2.8, "y": 3.6, "z0": 0, "z1": 1.2}])
    room, _lay, _notes = roomplan.convert(sk.scan(room0, sk.BASE_LAYOUT, heading=33)[0], "Den")
    assert not sk.engine_valid(room) and any(f.get("kind") == "fireplace" for f in room["fixtures"])
    assert room["scenes"]["day"]["base"] == "day"


# ---------- speed ----------

def _timed(doc):
    t0 = time.perf_counter()
    with contextlib.suppress(roomplan.ScanError):
        roomplan.convert(doc, "x")
    return time.perf_counter() - t0


def test_R02_400_objects_convert_in_about_a_second():
    doc = mut(lambda d: d.update(objects=[copy.deepcopy(d["objects"][i % 5]) for i in range(400)]))
    _room, lay, _notes = roomplan.convert(doc, "x")
    assert len(lay["items"]) == 400
    assert _timed(doc) < 2.0


def test_R02_a_2_7_mb_scan_of_6400_walls_is_refused_at_once():
    doc = mut(lambda d: d.update(walls=[copy.deepcopy(d["walls"][i % 4]) for i in range(6400)]))
    assert len(json.dumps(doc)) > 2_000_000
    assert _timed(doc) < 0.5


def test_R02_400_walls_in_a_grid_and_400_crossing_walls_take_under_two_seconds():
    rng = np.random.default_rng(1)
    grid, cross = copy.deepcopy(BASE), copy.deepcopy(BASE)
    grid["walls"], grid["floors"] = [], []
    for i in range(200):
        for horiz in (0, 1):
            w = copy.deepcopy(BASE["walls"][0])
            t = w["transform"]
            t[0], t[2], t[8], t[10] = (1, 0, 0, 1) if horiz else (0, 1, -1, 0)
            gx, gy = i % 14, i // 14
            t[12], t[14] = (gx * 3 + 1.5, gy * 3) if horiz else (gx * 3, gy * 3 + 1.5)
            w["dimensions"][0] = 3.0
            w["identifier"] = f"G{i}{horiz}"
            grid["walls"].append(w)
    for i in range(396):
        w = copy.deepcopy(BASE["walls"][0])
        a, t = rng.uniform(0, math.pi), w["transform"]
        t[0], t[2], t[8], t[10] = math.cos(a), math.sin(a), -math.sin(a), math.cos(a)
        t[12] += rng.uniform(-3, 3)
        t[14] += rng.uniform(-3, 3)
        w["dimensions"][0] = rng.uniform(1, 5)
        w["identifier"] = f"X{i}"
        cross["walls"].append(w)
    room, _lay, _notes = roomplan.convert(json.loads(json.dumps(grid)), "x")
    assert abs(roomplan.poly_area(np.array(room["outline"])) - 9.0) < 0.1  # one 3 x 3 m cell of the grid
    assert _timed(grid) < 2.0 and _timed(json.loads(json.dumps(cross))) < 2.0


def test_R02_floor_polygon_with_400_corners():
    def big(d):
        w, h = d["floors"][0]["dimensions"][:2]
        pts = [[-w / 2 + w * i / 198, -h / 2 + (0.03 if i % 2 else 0.0), 0] for i in range(198)]
        pts += [[w / 2, -h / 2, 0], [w / 2, h / 2, 0]]
        pts += [[w / 2 - w * (j + 1) / 200, h / 2, 0] for j in range(199)] + [[-w / 2, h / 2, 0]]
        d["floors"][0]["polygonCorners"] = pts
    assert _timed(mut(big)) < 2.0


# ---------- the pieces ----------

def test_C13_dominant_angle_is_the_mode_not_the_mean():
    deg = math.radians
    square = [(deg(10), 6.0), (deg(100), 2.0), (deg(190), 3.4)]
    assert abs(math.degrees(roomplan.dominant_angle([*square, (deg(35), 6.6)])) - 10) < 1e-6  # a slanted wall
    assert abs(math.degrees(roomplan.dominant_angle([(deg(9.5), 5.0), (deg(100.5), 5.0)])) - 10) < 1e-6  # within the window: averaged
    hexagon = [(deg(a), 3.0) for a in (0, 60, 120, 180, 240, 300)]
    assert min(abs(math.degrees(roomplan.dominant_angle(hexagon)) - a) for a in (0, 30, 60)) < 1e-6  # one of its walls


def test_C08_axis_snap_never_moves_a_corner_more_than_3_cm():
    for poly in ([[0, 0], [5, 0.02], [5.01, 4], [0, 4.03]], sk.SKEW4, sk.SKEW5_LONG, sk.HEX, sk.BAY):
        snapped = roomplan.snap_axis(poly)
        assert max(float(np.linalg.norm(np.array(a) - b)) for a, b in zip(poly, snapped)) <= 0.03 + 1e-9
    tidy = roomplan.snap_axis([[0, 0], [5, 0.02], [5.01, 4], [0, 4.03]])
    assert tidy[0][1] == tidy[1][1] and tidy[1][0] == tidy[2][0]  # 1-2 cm off square is squared up


def test_T01_synthetic_scans_look_like_real_exports():
    """A wall's +z points into the room and the floor polygon is clockwise in plan, as in real exports."""
    room = sk.base_room(sk.LSHAPE, [sk.door((0, 0.4), (0, 1.3))])
    made = json.loads(json.dumps(sk.make(room, {"items": []}, sk.CAT, seed=5, noise=0.0)))
    for doc in (sk.base_doc(), made):
        els = roomplan.parse(doc)
        floor = next(e for e in els if e.kind == "floor")
        poly = [tuple(roomplan.to_plan((floor.m @ np.array([*q, 1.0]))[:3])) for q in floor.corners]
        assert rooms.area(poly) < 0
        for w in (e for e in els if e.kind == "wall"):
            assert rooms.inside(roomplan.to_plan(w.center) + roomplan.dir_plan(w.axis(2)) * 0.2, poly)
        assert "identifier" not in doc and all("curve" in w for w in doc["walls"])
        assert all(isinstance(o["attributes"], dict) for o in doc["objects"])


def test_C09_chairs_round_a_table_are_dining_chairs_and_kitchen_units_are_not_dressers():
    assert roomplan.pick_type("storage", ["StorageType.cabinet"], 1.2, 0.6, 0.9, True, 0.0, kitchen=True) == "base_cabinet"
    assert roomplan.pick_type("storage", ["StorageType.cabinet"], 1.2, 0.6, 0.9, True, 0.0) == "dresser"
    assert roomplan.pick_type("storage", [], 0.8, 0.35, 0.7, True, 1.4) == "wall_cabinet"
    room = sk.base_room([[0, 0], [5, 0], [5, 4], [0, 4]], [sk.door((0, 0.4), (0, 1.3))], [sk.window((1, 0), (3, 0))])
    seats = [sk.item(f"c{k}", "armchair", x, y, rot, w=0.62, d=0.62, h=0.8)
             for k, (x, y, rot) in enumerate([(2.5, 1.2, 180), (2.5, 2.8, 0), (1.4, 2.0, 90), (3.6, 2.0, 270)])]
    lay = {"items": [sk.item("t", "dining_table", 2.5, 2.0, 0), *seats]}
    doc, _world = sk.scan(room, lay, heading=15)
    for o in doc["objects"]:
        if "chair" in o["category"]:
            o["attributes"] = {"ChairArmType": "existing", "ChairBackType": "existing"}
    _out, olay, _notes, _o = sk.convert(doc)
    assert sorted(i["type"] for i in olay["items"]) == ["dining_chair"] * 4 + ["dining_table"]


def test_C09_l_shaped_sofa_extension_ends_where_the_main_run_begins():
    """RoomPlan's two boxes for an L-shaped sofa overlap at the corner; as scanned they must not fail the fit check."""
    room = sk.base_room([[0, 0], [5, 0], [5, 4], [0, 4]], [sk.door((0, 0.4), (0, 1.3))], [sk.window((1, 0), (3, 0))])
    lay = {"items": [sk.item("a", "sofa", 2.5, 3.5, 0, w=2.4, d=0.9, h=0.85), sk.item("b", "sofa", 3.25, 2.9, 270, w=1.6, d=0.9, h=0.85)]}
    for heading in (0, 33):
        doc, _world = sk.scan(room, lay, heading=heading)
        main, ext = doc["objects"]
        main["attributes"], ext["attributes"] = {"SofaType": "lShaped"}, {"SofaType": "lShapedExtension"}
        ext["parentIdentifier"] = main["identifier"]
        _out, olay, _notes, _o = sk.convert(doc)
        a, b = olay["items"]
        assert a["group"] == b["group"] and (a["w"], a["d"]) == (2.4, 0.9)
        fa, fb = sk.footprints([a, b])
        inner = [p for p in fb if roomplan._inside(p, fa) and sk.outline_dist(p, fa) > 0.011]
        assert not inner and abs(b["w"] - 0.95) < 0.02 and b["d"] == 0.9, (a, b)  # 1.6 m less the 0.65 m it shared


def test_C16_bed_height_stops_under_a_shelf_hung_over_it():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))], [sk.window((1, 0), (3, 0))])
    doc, world = sk.scan(room, heading=0)
    floor_y = doc["floors"][0]["transform"][13]

    def box(cat, x, y, w, h, d, z):
        c = world((x, y))
        return {"identifier": f"ID-{cat}", "category": {cat: {}}, "dimensions": [w, h, d], "attributes": {}, "parentIdentifier": None,
                "transform": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, c[0], floor_y + z + h / 2, c[2], 1.0]}
    doc["objects"] = [box("bed", 2.3, 2.5, 1.6, 0.5, 2.1, 0.0), box("storage", 2.3, 3.4, 1.8, 0.4, 0.3, 0.9)]
    _out, olay, _notes, _o = sk.convert(doc)
    bed, shelf = olay["items"]
    assert shelf["label"] == "Wall cabinet" and shelf["z"] == 0.9
    assert 0.5 <= bed["h"] <= 0.88


def test_P01_scanned_pieces_end_up_inside_the_walls_not_on_them():
    """A piece scanned flush on (or a little through) a wall is moved 1 cm inside, and the move is said."""
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))])
    lay = {"items": [sk.item("d", "dresser", 4.38, 1.8, 270, w=1.4, d=0.5), sk.item("w", "wardrobe", 2.3, 3.4, 0, w=1.2, d=0.6)]}
    out, olay, notes, _o = sk.convert(sk.scan(room, lay, heading=0)[0])
    for pts, iid in zip(sk.footprints(olay["items"]), [i["id"] for i in olay["items"]]):
        for p in pts:
            assert roomplan._inside(p, out["outline"]) and sk.outline_dist(p, out["outline"]) >= 0.009, (iid, p)
    assert any("moved a little" in n for n in notes), notes


def test_a_plain_room_has_no_notes():
    """Nothing unusual happened, so there is nothing to tell the person."""
    room, _lay, notes = roomplan.convert(sk.base_doc(), "x")
    assert notes == [] and room["source"]["notes"] == [] and room["source"]["diagnostics"], notes


def test_C17_structure_rooms_are_merged_without_duplicates():
    """A CapturedStructure with `rooms` and no merged top-level arrays: a wall or door shared by two rooms comes once."""
    one = sk.base_doc()
    doc = {"rooms": [one, copy.deepcopy(one)], "version": 2}
    assert len(roomplan.parse(doc)) == len(roomplan.parse(one))
    room, lay, _notes = roomplan.convert(doc, "x")
    assert len(room["doors"]) == 2 and len(lay["items"]) == 5 and room["source"]["rooms"] == 1
