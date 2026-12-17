"""Doors, windows, openings, multi-room scans, partial scans, heights, lighting defaults."""
import copy
import json
import math

import numpy as np
import pytest
import roomplan_import as roomplan
import roomplan_kit as sk


def _raw_openings(doc):
    """Each raw door/window/opening: (kind, centre in the output frame of the last conversion, width)."""
    R, o = sk.frame()
    return [(e.kind, R @ roomplan.to_plan(e.center) - o, float(e.dims[0])) for e in roomplan.parse(doc)
            if e.kind in ("door", "window", "opening")]


def _moved(doc):
    """Convert; for every converted door, opening and window, how far its middle is from the nearest scanned one of
    its kind: (id, metres, converted width)."""
    room, _lay, notes, _o = sk.convert(doc)
    raw = _raw_openings(doc)
    out = []
    for kind, ops in (("window", room["windows"]), ("door", room["doors"])):
        for d in ops:
            mid = (np.array(d["a"]) + np.array(d["b"])) / 2
            near = min((float(np.linalg.norm(mid - c)) for k, c, w in raw if (k == "window") == (kind == "window")), default=99.0)
            out.append((d["id"], round(near, 2), round(math.dist(d["a"], d["b"]), 2)))
    return room, notes, out


def add_wall(doc, world, a, b, h=2.6, door=None, kind="door"):
    """Append a wall from plan point a to b (source frame) to a synth scan, optionally with a door/opening on it
    (door = (centre offset along the wall, width, height))."""
    a, b = np.array(a, float), np.array(b, float)
    L = float(np.linalg.norm(b - a))
    d = (b - a) / L
    up = np.array([0.0, 1.0, 0.0])
    x = world(d) - world((0, 0))
    z = np.cross(x, up)
    floor_y = doc["walls"][0]["transform"][13] - doc["walls"][0]["dimensions"][1] / 2
    c = world((a + b) / 2)
    wid = f"AAAAAAAA-0000-4000-8000-{len(doc['walls']):012d}"
    doc["walls"].append({"identifier": wid, "category": {"wall": {}}, "confidence": {"high": {}}, "dimensions": [L, h, 0.0],
                         "transform": [*x, 0.0, *up, 0.0, *z, 0.0, c[0], floor_y + h / 2, c[2], 1.0], "polygonCorners": [],
                         "completedEdges": [], "story": 0, "parentIdentifier": None, "curve": None})
    if door:
        off, w, dh = door
        dc = world(a + d * off)
        el = {"identifier": f"BBBBBBBB-0000-4000-8000-{len(doc['doors']):012d}", "parentIdentifier": wid, "confidence": {"high": {}},
              "story": 0, "dimensions": [w, dh, 0.0], "transform": [*x, 0.0, *up, 0.0, *z, 0.0, dc[0], floor_y + dh / 2, dc[2], 1.0],
              "polygonCorners": [], "completedEdges": [], "curve": None,
              "category": {"door": {"isOpen": False}} if kind == "door" else {"opening": {}}}
        doc["doors" if kind == "door" else "openings"].append(el)
    return wid


# ---------- C02: a scan of several rooms is split; the largest room is kept, with its own doors ----------

def _two_rooms():
    """A 7 x 5 m scan split by a wall at x = 3.0 with a door: two rooms, 15 and 20 m2."""
    room = sk.base_room([[0, 0], [7, 0], [7, 5], [0, 5]], [sk.door((7, 0.4), (7, 1.3))], [sk.window((4.0, 0), (6.0, 0))])
    lay = {"items": [sk.item("bed", "bed", 1.5, 2.5, 90), sk.item("sofa", "sofa", 5.0, 4.4, 0)]}
    doc, world = sk.scan(room, lay, heading=20)
    add_wall(doc, world, (3.0, 0.0), (3.0, 5.0), door=(1.0, 0.9, 2.05))
    return doc


def test_C02_multiroom_scan_keeps_its_largest_room_and_only_its_furniture():
    """Two rooms in one scan: the larger (20 m2) is kept with its own doors and furniture; the note names the other."""
    doc = _two_rooms()
    room, notes, moved = _moved(doc)
    _r, lay, _n, _o = sk.convert(doc)
    assert abs(roomplan.poly_area(np.array(room["outline"])) - 20.0) < 0.2
    assert room["source"]["rooms"] == 2 and notes[0].startswith("Your scan had 2 rooms"), notes
    assert sorted(i["type"] for i in lay["items"]) == ["sofa"]
    far = [m for m in moved if m[1] > 0.1]
    assert len(room["doors"]) == 2 and not far, f"doors or windows off their scanned walls (id, metres, width): {far}"
    assert not sk.engine_valid(room)


def test_C02_partition_wall_with_a_door_two_rooms():
    """Two rooms scanned as one, a partition wall with a door between them, no floor polygon (a hand-made MIT
    fixture, tests/fixtures/roomplan). The door belongs to both rooms; the kept room has it on the partition wall."""
    doc = json.loads(sk.SYN_TWO.read_text())
    room, notes, moved = _moved(doc)
    assert room["source"]["rooms"] == 2 and notes[0].startswith("Your scan had 2 rooms"), notes
    assert len(room["doors"]) == 1 and not [m for m in moved if m[1] > 0.1], moved


def test_C02_a_wall_that_is_one_wide_opening_does_not_split_a_room():
    """RoomPlan draws the passage between two parts of an open-plan room as a wall that is all opening."""
    room = sk.base_room([[0, 0], [7, 0], [7, 5], [0, 5]], [sk.door((0, 0.4), (0, 1.3))])
    doc, world = sk.scan(room, heading=10)
    add_wall(doc, world, (3.5, 0.0), (3.5, 5.0), door=(2.5, 4.8, 2.4), kind="opening")
    out, _lay, _notes, _o = sk.convert(doc)
    assert abs(roomplan.poly_area(np.array(out["outline"])) - 35.0) < 0.5 and out["source"]["rooms"] == 1
    assert len(out["doors"]) == 1  # the passage itself is no longer a doorway


# ---------- C03: openings go to the nearest outline edge, whatever their parent wall ----------

def test_C03_closet_partition_opening_does_not_land_on_the_window():
    """A room with a short closet partition 0.9 m in front of the east wall, fully taken by an opening (RoomPlan emits
    such 'virtual walls': 100% opening, as in 9 real openings). The opening must not be drawn on the east wall, where
    the window is."""
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))], [sk.window((4.6, 1.0), (4.6, 2.6))])
    doc, world = sk.scan(room, heading=25)
    add_wall(doc, world, (3.7, 1.1), (3.7, 2.5), door=(0.7, 1.4, 2.3), kind="opening")
    out, _lay, notes, _o = sk.convert(doc)
    assert not sk.engine_valid(out)
    assert len(out["doors"]) == 1 and len(out["windows"]) == 1
    assert any("partition" in n for n in notes), notes


def test_C03_opening_far_from_every_outline_edge_is_not_invented_on_one():
    room = sk.base_room([[0, 0], [7, 0], [7, 5], [0, 5]], [sk.door((0, 0.4), (0, 1.3))])
    doc, world = sk.scan(room, heading=10)
    add_wall(doc, world, (3.5, 0.0), (3.5, 5.0), door=(2.5, 0.9, 2.05))  # a wall across the middle, with a door
    room2, _notes, moved = _moved(doc)
    assert room2["source"]["rooms"] == 2
    far = [m for m in moved if m[1] > 0.1]
    assert not far, f"a door 2.5 m from every outside wall was drawn on one: {far}"


def test_C03_every_converted_room_is_valid_for_the_engine():
    """The converter's own output must satisfy the engine's rules (tools/validate_room.py): openings on one edge, no two
    openings sharing wall, windows with z0 < z1, on every sample we may ship as a fixture."""
    bad = {}
    for f, doc in (("sample", sk.base_doc()), ("two rooms", _two_rooms()), (sk.SYN_TWO.name, json.loads(sk.SYN_TWO.read_text()))):
        room, _lay, _notes, _o = sk.convert(doc)
        probs = sk.engine_valid(room)
        if probs:
            bad[f[:40]] = probs
    assert not bad, bad


# ---------- C04: every door is a single inward-swinging slab, whatever its width ----------

def test_C04_wide_door_is_not_one_swinging_leaf():
    """RoomPlan calls closets, sliders and double doors `door`: 6 of 38 real doors are 1.45-2.56 m wide. The engine's fit
    check keeps a width x width square clear in front of a single-leaf door."""
    room = sk.base_room([[0, 0], [3.1, 0], [3.1, 4.4], [0, 4.4]], [sk.door((0.3, 0), (2.8, 0), height=2.4), sk.door((3.1, 3.2), (3.1, 4.0))])
    doc, _world = sk.scan(room, heading=0)
    out, _lay, _notes, _o = sk.convert(doc)
    wide = max(out["doors"], key=lambda d: math.dist(d["a"], d["b"]))
    w = math.dist(wide["a"], wide["b"])
    assert wide.get("leaves") == 2 or wide.get("style") in ("opening", "sliding", "glass") or wide.get("swing") == "out", \
        f"a {w:.2f} m door is one leaf swinging in: the fit check keeps {w * w:.1f} m2 of a {3.1 * 4.4:.1f} m2 room clear"


def test_C04_door_widths_single_double_and_open_doorway():
    room = sk.base_room([[0, 0], [6, 0], [6, 4.4], [0, 4.4]], [sk.door((0.3, 0), (1.2, 0)), sk.door((2.0, 0), (3.5, 0)), sk.door((6, 1.0), (6, 3.4))])
    doc, _world = sk.scan(room, heading=40)
    out, _lay, notes, _o = sk.convert(doc)
    by_width = sorted(out["doors"], key=lambda d: math.dist(d["a"], d["b"]))
    assert "leaves" not in by_width[0] and by_width[0].get("style") != "opening"
    assert by_width[1].get("leaves") == 2
    assert by_width[2].get("style") == "opening"
    assert any("open doorway" in n for n in notes), notes
    assert all(abs(math.dist(d["a"], d["b"]) - w) < 0.02 for d, w in zip(by_width, (0.9, 1.5, 2.4))), "no door is narrowed"


def test_C04_open_door_flag_is_recorded():
    """`isOpen` is the only thing RoomPlan says about a door."""
    doc = sk.base_doc()
    room, _lay, notes, _o = sk.convert(doc)
    assert all(isinstance(d.get("scannedOpen"), bool) for d in room["doors"] if d.get("style") != "opening"), room["doors"]
    assert not any("swing" in n for n in notes)  # true of every scan: kept in the diagnostics, not said per room
    assert any("swings are assumed" in n for n in room["source"]["diagnostics"])


def test_C03_window_wider_than_its_wall_is_reported_not_silently_narrowed():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))], [sk.window((1.0, 3.6), (3.6, 3.6))])
    doc, _world = sk.scan(room, heading=0)
    doc["windows"][0]["dimensions"][0] = 5.4  # 0.8 m wider than the 4.6 m wall it is on
    out, _lay, notes, _o = sk.convert(doc)
    assert abs(math.dist(out["windows"][0]["a"], out["windows"][0]["b"]) - 4.6) < 0.02
    assert any("shown narrower" in n for n in notes), notes


def test_C03_two_openings_never_share_a_stretch_of_wall():
    room = sk.base_room(sk.RECT, [sk.door((1.0, 0), (1.9, 0)), sk.door((1.5, 0), (2.4, 0))], [sk.window((1.2, 0), (2.2, 0))])
    doc, _world = sk.scan(room, heading=0)
    out, _lay, notes, _o = sk.convert(doc)
    assert not sk.engine_valid(out), sk.engine_valid(out)
    assert any("left out" in n or "narrower" in n for n in notes), notes


# ---------- C05: a room without windows has no light at all in the 'day' scene ----------

def test_C05_windowless_room_has_lights_and_lit_scenes():
    """7 of 19 real scans have no window (RoomPlan missed it, or there is none). Daylight used to be the only light the
    converted room had, so those rooms rendered black."""
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))])
    doc, _world = sk.scan(room, heading=0)
    out, _lay, notes, _o = sk.convert(doc)
    lights = out["lights"]
    assert len(lights["recessed"]) >= 2 and lights["downlights"]["lumens"] >= 500 and lights["assumed"] is True
    assert all(roomplan._inside(p, out["outline"]) and sk.outline_dist(p, out["outline"]) > 0.4 for p in lights["recessed"])
    assert out["scenes"]["day"]["base"] == "night" and out["scenes"]["day"]["downlights"] == 1.0  # the lights are on
    assert out["scenes"]["evening"]["base"] == "night" and out["scenes"]["evening"]["downlights"] > 0
    assert any("No windows were scanned" in n for n in notes), notes


def test_C05_room_with_windows_keeps_daylight_and_has_evening_lights():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))], [sk.window((1.0, 0), (3.4, 0))])
    out, _lay, notes, _o = sk.convert(sk.scan(room, heading=0)[0])
    assert out["scenes"]["day"]["base"] == "day"
    assert out["lights"]["recessed"] and out["scenes"]["evening"]["base"] == "night"
    assert not any("No windows" in n for n in notes)


@pytest.mark.parametrize("shape", ["L", "U", "T", "bath", "hex"])
def test_C05_assumed_lights_are_inside_any_room(shape):
    out, _lay, _notes, _o = sk.convert(sk.scan(sk.base_room(sk.SHAPES[shape]), heading=20)[0])
    pts = out["lights"]["recessed"]
    assert pts and all(roomplan._inside(p, out["outline"]) for p in pts), pts


# ---------- C06: partial scans are accepted ----------

def test_C06_two_walls_are_not_a_room():
    """A hand-made MIT fixture (tests/fixtures/roomplan): two walls, one of them curved."""
    doc = json.loads(sk.SYN_ARC.read_text())
    with pytest.raises(roomplan.ScanError) as e:
        sk.convert(doc)
    assert e.value.reason == "partial" and "Scan again" in str(e.value)


@pytest.mark.parametrize("keep", [2, 3])
def test_C06_real_sample_with_walls_removed_and_no_floor_is_partial(keep):
    """Two or three walls of the sample room, no floor polygon: a convex hull would supply the missing sides."""
    doc = sk.base_doc()
    doc["walls"] = doc["walls"][:keep]
    doc["floors"] = []
    with pytest.raises(roomplan.ScanError) as e:
        roomplan.convert(doc, "x")
    assert e.value.reason == "partial"


def test_C06_three_walls_of_four_without_a_floor_polygon_is_partial():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))])
    doc, _world = sk.scan(room, heading=0, floor_polygon=False)
    doc["walls"] = doc["walls"][:3]
    with pytest.raises(roomplan.ScanError) as e:
        sk.convert(doc)
    assert e.value.reason == "partial"


def test_C06_one_open_side_backed_by_the_floor_polygon_is_kept_and_said():
    """The person didn't scan one short wall (or the room is open there), but RoomPlan's floor polygon closes the
    room: 22% of the outline is a guess. Real rooms with an open side look like this; the note says so."""
    room = sk.base_room(sk.RECT, [sk.door((1.0, 0), (1.9, 0))])
    doc, _world = sk.scan(room, heading=0)
    doc["walls"] = [doc["walls"][k] for k in (0, 1, 2)]  # drop the 3.6 m west wall
    out, _lay, notes, _o = sk.convert(doc)
    assert abs(out["source"]["guessedEdge"] - 3.6 / 16.4) < 0.02
    assert any("wasn't scanned" in n and "11 ft 10 in" in n for n in notes), notes
    assert abs(roomplan.poly_area(np.array(out["outline"])) - 16.56) < 0.1


def test_C06_mostly_guessed_outline_is_partial_even_with_a_floor_polygon():
    """Two walls of four: half the outline is the floor polygon's guess."""
    room = sk.base_room(sk.RECT, [sk.door((1.0, 0), (1.9, 0))])
    doc, _world = sk.scan(room, heading=0)
    doc["walls"] = doc["walls"][:2]
    with pytest.raises(roomplan.ScanError) as e:
        sk.convert(doc)
    assert e.value.reason == "partial"


def test_C06_curved_wall_is_noticed():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))])
    doc, _world = sk.scan(room, heading=0)
    doc["walls"][2]["curve"] = {"radius": 6.0, "startAngle": 0.0, "endAngle": 0.6, "center": [0, 0, 0]}
    _out, _lay, notes, _o = sk.convert(doc)
    assert any("curved wall" in n.lower() for n in notes), notes


# ---------- C07: ceiling height is the median wall height ----------

def test_C07_partly_seen_walls_do_not_lower_the_ceiling():
    """RoomPlan under-reads the height of walls whose top it didn't see (research/01, TU Delft). Four of seven walls
    read short here; the two full-height long walls show the real 2.6 m ceiling."""
    room = sk.base_room(sk.LSHAPE + [], [sk.door((0, 0.4), (0, 1.3), height=2.03)], [sk.window((1.0, 0), (2.4, 0), 1.2, 2.2)])
    doc, _world = sk.scan(room, heading=0)
    floor = doc["floors"][0]["transform"][13]
    for k in (1, 2, 3, 4):  # the four shortest walls were only seen up to 1.7 m
        w = doc["walls"][k]
        w["dimensions"][1] = 1.7
        w["transform"][13] = floor + 0.85
    out, _lay, _notes, _o = sk.convert(doc)
    assert out["wallHeight"] > 2.4, f"ceiling {out['wallHeight']} m; door height {out['doors'][0]['height']}, window {out['windows'][0]['z0']}-{out['windows'][0]['z1']}"


def test_C07_window_above_the_assumed_ceiling_is_still_valid():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))], [sk.window((1.0, 3.6), (2.4, 3.6), 1.9, 2.4)])
    doc, _world = sk.scan(room, heading=0)
    floor = doc["floors"][0]["transform"][13]
    for k in (0, 1, 3):
        doc["walls"][k]["dimensions"][1] = 1.75
        doc["walls"][k]["transform"][13] = floor + 0.875
    out, _lay, _notes, _o = sk.convert(doc)
    probs = sk.engine_valid(out)
    assert not probs, f"wallHeight {out['wallHeight']}: {probs}"


# ---------- C11: fireplaces ----------

def _fireplace_scan(shape, fx, heading=0):
    room = sk.base_room(sk.SHAPES[shape], [sk.door((0, 0.4), (0, 1.3))], fixtures=[fx])
    doc, world = sk.scan(room, heading=heading)
    out, _lay, notes, o = sk.convert(doc)
    f, fdir = sk.mapper(doc, world, o)
    return room, out, f, fdir, notes


def test_C11_fireplace_on_an_inner_wall_of_an_L_room_faces_into_the_room():
    """L-shaped room; the fireplace is on the wall y = 2.0 (x 2.0-5.4): the room is SOUTH of that wall, so it is a
    'north' wall. The converter names the wall by comparing it with the mean of the outline's corners."""
    fx = {"id": "fp", "kind": "fireplace", "wall": "north", "x0": 3.0, "x1": 4.2, "y": 2.0, "z0": 0, "z1": 1.2, "depth": 0.12}
    sk.SHAPES["L2"] = [[0, 0], [5.4, 0], [5.4, 2.0], [2.0, 2.0], [2.0, 5.2], [0, 5.2]]
    _room, out, _f, _fdir, _notes = _fireplace_scan("L2", fx)
    got = out["fixtures"][0]
    # the direction the fixture stands out from its wall, per the engine: north -> -y, south -> +y, east -> -x, west -> +x
    into = {"north": (0, -1), "south": (0, 1), "east": (-1, 0), "west": (1, 0)}[got["wall"]]
    c = np.array([(got["x0"] + got["x1"]) / 2, got["y"]]) if "x0" in got else np.array([got["x"], (got["y0"] + got["y1"]) / 2])
    probe = c + np.array(into) * 0.3
    assert roomplan._inside(probe, out["outline"]), f"fireplace on the '{got['wall']}' wall at {c.round(2)} stands out of the room (outline {out['outline']})"


def test_C11_two_fireplaces_get_two_ids():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))], fixtures=[
        {"id": "a", "kind": "fireplace", "wall": "north", "x0": 1.6, "x1": 2.8, "y": 3.6, "z0": 0, "z1": 1.2},
        {"id": "b", "kind": "fireplace", "wall": "east", "y0": 1.2, "y1": 2.4, "x": 4.6, "z0": 0, "z1": 1.2}])
    doc, _world = sk.scan(room, heading=0)
    out, _lay, _notes, _o = sk.convert(doc)
    ids = [f["id"] for f in out["fixtures"]]
    assert len(ids) == len(set(ids)) == 2, ids


def test_C11_fireplace_on_an_angled_wall():
    """Fireplaces are often on the diagonal wall of a chamfered corner. Engine fixtures only know north/south/east/west."""
    room = sk.base_room(sk.CHAMFER, [sk.door((0, 0.4), (0, 1.3))])
    doc, world = sk.scan(room, heading=0)
    # a fireplace object centred on the 45-degree wall from (5.0, 2.6) to (3.6, 4.0), facing into the room
    mid = np.array([4.3, 3.3]); n_in = np.array([-1, -1]) / math.sqrt(2)
    c = world(mid + n_in * 0.15)
    up = np.array([0.0, 1.0, 0.0]); zax = world(n_in) - world((0, 0)); xax = np.cross(up, zax)
    floor_y = doc["floors"][0]["transform"][13]
    doc["objects"].append({"identifier": "X", "category": {"fireplace": {}}, "confidence": {"high": {}}, "story": 0,
                           "dimensions": [1.2, 1.2, 0.3], "attributes": {}, "parentIdentifier": None,
                           "transform": [*xax, 0.0, *up, 0.0, *zax, 0.0, c[0], floor_y + 0.6, c[2], 1.0]})
    out, _lay, notes, _o = sk.convert(doc)
    assert not out["fixtures"] or any("fireplace" in n.lower() for n in notes), \
        f"a fireplace on a 45-degree wall became an axis-aligned '{out['fixtures'][0]['wall']}' wall fixture with no note: {out['fixtures'][0]}"


# ---------- C12: sloped walls (polygonCorners) ----------

def test_C12_sloped_ceiling_is_noticed():
    """An attic room: both gable walls carry polygonCorners (a pentagon 2.6 m at the ridge, 1.2 m at the eaves) and the
    eaves walls are 1.2 m tall. 16 of 174 real walls carry a polygon."""
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))])
    doc, _world = sk.scan(room, heading=0)
    floor = doc["floors"][0]["transform"][13]
    for k in (0, 2):  # the long south and north walls are low eaves walls
        doc["walls"][k]["dimensions"][1] = 1.2
        doc["walls"][k]["transform"][13] = floor + 0.6
    for k in (1, 3):  # gable walls: polygon in the wall's own plane, relative to its centre
        L = doc["walls"][k]["dimensions"][0]
        doc["walls"][k]["polygonCorners"] = [[-L / 2, -1.3, 0], [L / 2, -1.3, 0], [L / 2, -0.1, 0], [0, 1.3, 0], [-L / 2, -0.1, 0]]
    out, _lay, notes, _o = sk.convert(doc)
    flat = not out["ceiling"]["downstands"]
    assert not flat or any("slop" in n.lower() or "ceiling" in n.lower() for n in notes), \
        f"sloped ceiling read as flat at {out['wallHeight']} m with no note: {notes}"


# ---------- C14: several floors / storeys ----------

def test_C14_second_floor_polygon_is_not_ignored_silently():
    """A CapturedStructure of two rooms keeps one floor surface per room; only floors[0] is read."""
    a = sk.base_room(sk.RECT, [sk.door((4.6, 1.0), (4.6, 1.9))])
    doc, world = sk.scan(a, heading=0)
    b = sk.base_room(sk.RECT)
    doc_b, world_b = sk.scan(b, heading=0)
    shift = np.array(world((4.75, 0))) - np.array(world_b((0, 0)))  # room b starts 15 cm east of room a
    for key in ("walls", "floors"):
        for e in doc_b[key]:
            e = copy.deepcopy(e)
            e["transform"][12] += shift[0]; e["transform"][14] += shift[2]
            e["identifier"] = "C" + e["identifier"][1:]
            doc[key].append(e)
    out, _lay, notes, _o = sk.convert(doc)
    area = abs(roomplan.poly_area(np.array(out["outline"], float)))
    assert abs(area - 16.56) < 0.2 and out["source"]["rooms"] == 2
    assert notes[0].startswith("Your scan had 2 rooms"), notes


def test_one_wall_scanned_as_two_overlapping_pieces_is_one_wall():
    """RoomPlan sometimes scans one wall as two pieces a couple of cm apart that run past each other, one of them
    mostly a wide opening. The overlap was a dead end the outline walked back along: the room was refused as partial,
    or got two extra corners. The pieces are one wall now, and the opening on its piece stays on it."""
    room = sk.base_room(sk.RECT)
    cases = [((0, 2.4), (1.28, 4.6), 1.66), ((2.2, 4.6), (0, 3.32), 1.66), ((0, 3.0), (1.8, 4.6), 1.5)]
    for floor_polygon in (True, False):
        for off in (0.02, -0.02):
            for a, b, at in cases:
                doc, world = sk.scan(room, heading=30, floor_polygon=floor_polygon)
                south = min(range(len(doc["walls"])), key=lambda i: np.linalg.norm(
                    np.array(doc["walls"][i]["transform"][12:15:2]) - world((2.3, 0.0))[::2]))
                del doc["walls"][south]
                add_wall(doc, world, (a[0], 0.0), (a[1], 0.0))
                add_wall(doc, world, (b[0], off), (b[1], off), door=(at, 2.4, 2.04), kind="opening")
                out, _lay, _notes, _o = sk.convert(doc)
                case = (floor_polygon, off, a)
                assert abs(roomplan.poly_area(np.array(out["outline"])) - 4.6 * 3.6) < 0.2, case
                assert len(out["outline"]) == 4 and len(out["doors"]) == 1, (case, out["outline"])
                p, q = (np.array(out["doors"][0][k]) for k in "ab")
                assert np.linalg.norm(q - p) == pytest.approx(2.4, abs=0.05), case


def test_overlap_merge_leaves_parallel_walls_and_end_to_end_pieces_alone():
    """Only pieces on one line (within a few cm) that overlap are merged: the two faces of a partition, and two pieces
    that meet end to end, stay as they are."""
    import roomgraph
    segs = [((0, 0), (3, 0)), ((0, 0.12), (3, 0.12)), ((3, 0), (5, 0))]
    out, labels, alias = roomgraph.merge_overlaps(segs, [0, 1, 2])
    assert alias == {} and labels == [0, 1, 2]
    out, labels, alias = roomgraph.merge_overlaps([((0, 0), (3, 0)), ((2, 0.02), (5, 0.03)), ((4, 0), (6, 0))],
                                                  [7, 8, 9])
    assert len(out) == 1 and set(alias) | set(labels) == {7, 8, 9}
    (a, b), = out
    assert min(a[0], b[0]) == pytest.approx(0, abs=0.01) and max(a[0], b[0]) == pytest.approx(6, abs=0.05)
