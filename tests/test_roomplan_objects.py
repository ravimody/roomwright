"""Objects: fronts, types, stacking, pieces outside. A failing test demonstrates the finding its name starts with."""
import json

import numpy as np
import roomplan_import as roomplan
import roomplan_kit as sk


def _front(it):
    return sk.front_of(it["rot"])


def _raw_objects(doc):
    return [e for e in roomplan.parse(doc) if e.kind == "object"]


# ---------- C01: RoomPlan's local +z is the front; the converter ignores it ----------

def test_C01_sample_desk_chair_faces_its_desk():
    """The plain sample room: the swivel chair's parentIdentifier is the desk (a `table` against the wall) and its
    local +z points at the desk. The converted chair must face the desk too."""
    doc = sk.base_doc()
    _room, lay, _notes, _o = sk.convert(doc)
    chair = next(i for i in lay["items"] if i["type"] == "desk_chair")
    desk = next(i for i in lay["items"] if i["type"] == "desk")
    to_desk = np.array([desk["x"] - chair["x"], desk["y"] - chair["y"]])
    to_desk /= np.linalg.norm(to_desk)
    assert _front(chair) @ to_desk > 0.7, f"chair rot {chair['rot']}: front {_front(chair).round(2)}, desk is toward {to_desk.round(2)}"


def test_C01_converter_keeps_roomplans_front_on_the_sample():
    """Every converted item's front must be the object's own +z axis (what RoomPlan measured), on the sample room."""
    doc = sk.base_doc()
    _room, lay, _notes, _o = sk.convert(doc)
    R, _ = sk.frame()
    flipped = []
    for e in _raw_objects(doc):
        ez = R @ roomplan.dir_plan(e.axis(2))
        it = next(i for i in lay["items"] if abs(i["w"] - float(e.dims[0])) < 0.002 and abs(i["d"] - float(e.dims[2])) < 0.002)
        if _front(it) @ ez < 0.9:
            flipped.append((it["id"], it["rot"]))
    assert not flipped, f"turned around against the scan: {flipped}"


def test_C01_freestanding_sofa_facing_the_tv_wall_keeps_its_direction():
    """A sofa floating in a 6 x 5 m room, facing the north wall 1 m away (a TV wall). The room's middle is behind it,
    and the 'free-standing pieces face the middle of the room' rule turns it around."""
    room = sk.base_room([[0, 0], [6, 0], [6, 5], [0, 5]], [sk.door((0, 0.5), (0, 1.4))])
    lay = {"name": "x", "items": [sk.item("sofa", "sofa", 3.0, 3.5, 180), sk.item("tv", "tv", 3.0, 4.95, 0, z=1.0)]}
    for heading in (0, 37, 190):
        doc, world = sk.scan(room, lay, heading=heading)
        _out, olay, _notes, o = sk.convert(doc)
        _f, fdir = sk.mapper(doc, world, o)
        sofa = next(i for i in olay["items"] if i["type"] == "sofa")
        want = fdir(sk.front_of(180))
        assert _front(sofa) @ want > 0.95, f"heading {heading}: sofa front {_front(sofa).round(2)}, scanned front {want.round(2)}"


def test_C01_chair_at_a_desk_against_the_wall_faces_the_desk():
    room = sk.base_room(sk.RECT, [sk.door((0, 0.4), (0, 1.3))])
    lay = {"name": "x", "items": [sk.item("desk", "desk", 2.3, 3.27, 0), sk.item("chair", "desk_chair", 2.3, 2.75, 180)]}
    doc, world = sk.scan(room, lay, heading=20)
    _out, olay, _notes, o = sk.convert(doc)
    _f, fdir = sk.mapper(doc, world, o)
    chair = next(i for i in olay["items"] if i["type"] in ("desk_chair", "dining_chair", "armchair"))
    want = fdir(sk.front_of(180))
    assert _front(chair) @ want > 0.95, f"chair front {_front(chair).round(2)}, scanned front (toward the desk) {want.round(2)}"


# ---------- C09: type mapping ----------

def _one(cat, w, h, d, z=0.0, attrs=None, x=2.3, y=None, rot=0, parent=None, shape=sk.RECT):
    """A scan of a plain room plus one hand-made RoomPlan object (category, w x h x d, base height z) at the north wall."""
    room = sk.base_room(shape, [sk.door((0, 0.4), (0, 1.3))], [sk.window((1.0, 0), (2.2, 0))])
    doc, world = sk.scan(room, heading=0)
    y = y if y is not None else 3.6 - d / 2 - 0.01
    c = world((x, y))
    f = sk.front_of(rot)
    zax = world(f) - world((0, 0))
    up = np.array([0.0, 1.0, 0.0])
    xax = np.cross(up, zax)
    floor_y = doc["floors"][0]["transform"][13]
    obj = {"identifier": "11111111-1111-4111-8111-111111111111", "category": {cat: {}}, "confidence": {"low": {}}, "story": 0,
           "dimensions": [w, h, d], "attributes": attrs or {}, "parentIdentifier": parent,
           "transform": [*xax, 0.0, *up, 0.0, *zax, 0.0, c[0], floor_y + z + h / 2, c[2], 1.0]}
    doc["objects"].append(obj)
    return doc


def test_C09_wall_cabinet_is_not_a_floating_dresser():
    """An upper kitchen cabinet (storage, 0.8 m tall, 0.35 deep, base 1.4 m up: 5 of these in 3 real samples)."""
    doc = _one("storage", 2.3, 0.8, 0.35, z=1.4, attrs={"StorageType": "cabinet"})
    _room, lay, _notes, _o = sk.convert(doc)
    it = lay["items"][0]
    assert it["type"] not in ("dresser", "nightstand", "media_console", "wardrobe"), f"{it['type']} ({it['label']}) at z={it.get('z')}"


def test_C09_sink_is_not_a_floating_slab():
    """RoomPlan's `sink` is the basin only (0.12-0.20 m tall at 0.73-0.77 m; its parent is the cabinet below)."""
    doc = _one("sink", 0.6, 0.15, 0.45, z=0.75)
    _room, lay, _notes, _o = sk.convert(doc)
    it = lay["items"][0]
    assert it.get("z", 0) == 0 or it.get("on"), f"{it['type']} {it['w']}x{it['d']}x{it['h']} floats at z={it.get('z')} with nothing under it"


def test_C09_l_shaped_sofa_parts_are_one_group():
    """An L-shaped sofa arrives as two boxes (SofaType lShaped + lShapedExtension, the second parented to the first)."""
    doc = _one("sofa", 2.25, 0.84, 0.87, attrs={"SofaType": "lShaped"})
    main = doc["objects"][-1]
    ext = json.loads(json.dumps(main))
    ext.update(identifier="22222222-2222-4222-8222-222222222222", parentIdentifier=main["identifier"],
               attributes={"SofaType": "lShapedExtension"}, dimensions=[1.19, 0.84, 0.88])
    ext["transform"][12] += 0.5
    ext["transform"][14] += 0.9
    doc["objects"].append(ext)
    _room, lay, _notes, _o = sk.convert(doc)
    sofas = [i for i in lay["items"] if i["type"] == "sofa"]
    assert len(sofas) == 1 or (len(sofas) == 2 and sofas[0].get("group") and sofas[0].get("group") == sofas[1].get("group")), \
        f"two unrelated sofas: {[(s['id'], s.get('group')) for s in sofas]}"


def test_C09_stairs_are_not_furniture():
    doc = _one("stairs", 0.95, 2.43, 2.53, y=2.0)
    _room, lay, notes, _o = sk.convert(doc)
    assert not any(i["type"] == "stairs" for i in lay["items"]) or any("stairs" in n.lower() for n in notes), \
        "a staircase became a movable 2.4 m box with no note"


# ---------- C10: pieces at the wall line, outside, above, below ----------

def test_C10_wall_mounted_tv_on_the_wall_line_is_kept():
    """A wall-mounted TV whose box centre is 3 cm behind the wall line (scan noise; a real sample has one 8 cm out)."""
    doc = _one("television", 1.45, 0.84, 0.10, z=1.0, y=3.6 + 0.03)
    _room, lay, notes, _o = sk.convert(doc)
    assert any(i["type"] == "tv" for i in lay["items"]), f"dropped: {notes}"


def test_C10_object_from_the_floor_below_is_not_put_on_this_floor():
    """An object 3 m under the floor (another storey of a multi-floor structure) must not become furniture here."""
    doc = _one("bed", 1.6, 0.55, 2.1, z=-3.0, y=2.4)
    _room, lay, _notes, _o = sk.convert(doc)
    assert not lay["items"], f"kept {lay['items'][0]['type']} from 3 m below the floor at z={lay['items'][0].get('z', 0)}"


def test_C10_negative_dimensions_are_rejected_or_fixed():
    doc = _one("storage", -1.0, -0.9, -0.5, y=3.0)
    try:
        _room, lay, _notes, _o = sk.convert(doc)
    except ValueError:
        return
    assert all(i["w"] > 0 and i["d"] > 0 and i["h"] > 0 for i in lay["items"]), lay["items"]


# ---------- C16: scanned height squashes the catalog model ----------

def test_C16_bed_keeps_a_headboard_height():
    """RoomPlan's bed box is the mattress (0.46-0.61 m tall in 4 real beds); the catalog bed is 1.15 m with its
    headboard. Writing h=0.55 onto the item squashes the whole model, headboard included."""
    doc = _one("bed", 1.6, 0.55, 2.1, y=2.5)
    _room, lay, _notes, _o = sk.convert(doc)
    bed = lay["items"][0]
    assert bed["h"] >= 0.9 or "h" not in bed, f"bed h={bed['h']} (catalog 1.15): the parts model is stretched to it"
