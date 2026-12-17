"""Malformed, hostile and oversized scans. convert() should either return a sane room or raise ValueError with a
message a person can read; it should never return NaN, absurd sizes or take seconds."""
import copy
import json
import math
import signal
import time

import numpy as np
import pytest
import roomplan_import as roomplan
import roomplan_kit as sk

BASE = sk.base_doc()
nan, inf = float("nan"), float("inf")


def mut(fn):
    d = copy.deepcopy(BASE)
    fn(d)
    return json.loads(json.dumps(d))  # as it arrives: Python's json accepts NaN and Infinity


def finite(x):
    if isinstance(x, float):
        return math.isfinite(x)
    if isinstance(x, dict):
        return all(finite(v) for v in x.values())
    if isinstance(x, (list, tuple)):
        return all(finite(v) for v in x)
    return True


def sane(room, lay):
    probs = []
    if not finite(room) or not finite(lay):
        return ["NaN or infinity in the output"]
    P = np.array(room["outline"], float)
    if np.ptp(P, axis=0).max() > 40:
        probs.append(f"room {np.ptp(P, axis=0).max():.0f} m across")
    if not 1.8 <= room["wallHeight"] <= 6.5:
        probs.append(f"ceiling {room['wallHeight']} m")
    probs += sk.engine_valid(room)
    for it in lay["items"]:
        if min(it["w"], it["d"], it["h"]) <= 0:
            probs.append(f"{it['id']} has a non-positive size")
        if it.get("z", 0) + it["h"] > room["wallHeight"] + 0.05:
            probs.append(f"{it['id']} reaches {it.get('z', 0) + it['h']:.2f} m under a {room['wallHeight']} m ceiling")
    return probs


CASES = {
    "nan_wall_transform": lambda d: d["walls"][0]["transform"].__setitem__(12, nan),
    "inf_wall_transform": lambda d: d["walls"][0]["transform"].__setitem__(12, inf),
    "nan_door_transform": lambda d: d["doors"][0]["transform"].__setitem__(12, nan),
    "nan_window_height": lambda d: d["windows"][0]["dimensions"].__setitem__(1, nan),
    "nan_window_width": lambda d: d["windows"][0]["dimensions"].__setitem__(0, nan),
    "walls_1cm_tall": lambda d: [w["dimensions"].__setitem__(1, 0.01) for w in d["walls"]],
    "walls_100m_tall": lambda d: [w["dimensions"].__setitem__(1, 100.0) for w in d["walls"]],
    "door_0m_wide": lambda d: d["doors"][0]["dimensions"].__setitem__(0, 0.0),
    "door_50m_wide": lambda d: d["doors"][0]["dimensions"].__setitem__(0, 50.0),
    "window_3m_higher": lambda d: d["windows"][0]["transform"].__setitem__(13, d["windows"][0]["transform"][13] + 3.0),
    "object_negative_size": lambda d: d["objects"][0].update(dimensions=[-1.0, -1.0, -1.0]),
    "object_3m_above_ceiling": lambda d: d["objects"][0]["transform"].__setitem__(13, 5.0),
    "sofa_8m_wide": lambda d: d["objects"][0]["dimensions"].__setitem__(0, 8.0),
}


@pytest.mark.parametrize("name", list(CASES))
def test_R01_bad_numbers_are_rejected_or_repaired(name):
    doc = mut(CASES[name])
    try:
        room, lay, _notes = roomplan.convert(doc, "x")
    except ValueError as e:
        assert not any(s in str(e) for s in ("convert float", "unpack", "gufunc", "0-d array")), f"rejected, but with a Python message: {e}"
        return
    probs = sane(room, lay)
    assert not probs, f"accepted: {probs[:3]}"


CRASHERS = {
    "walls_is_a_string": lambda d: d.update(walls="abc"),
    "objects_has_null": lambda d: d.update(objects=[None]),
    "wall_without_transform": lambda d: d["walls"][0].pop("transform"),
    "object_two_dimensions": lambda d: d["objects"][0].update(dimensions=[1.0, 1.0]),
    "object_null_dimensions": lambda d: d["objects"][0].update(dimensions=None),
    "rooms_of_strings": lambda d: (d.clear(), d.update(rooms=["x"])),
}


@pytest.mark.parametrize("name", list(CRASHERS))
def test_R03_malformed_elements_raise_valueerror_with_a_readable_message(name):
    """str(e) is shown to the person (the import prints it), so it must not be a Python message."""
    doc = mut(CRASHERS[name])
    try:
        roomplan.convert(doc, "x")
    except ValueError as e:
        assert not any(s in str(e) for s in ("unpack", "0-d array", "gufunc")), f"Python message shown to the user: {e}"
    except Exception as e:
        pytest.fail(f"{type(e).__name__}: {e}")


def test_R03_one_bad_object_does_not_reject_the_whole_scan():
    doc = mut(lambda d: d["objects"][0].update(dimensions=[1.0, 1.0]))
    _room, lay, _notes = roomplan.convert(doc, "x")  # the four good objects and the room are fine
    assert len(lay["items"]) == 4


class _Timeout(Exception):
    pass


def _limit(seconds):
    def handler(*_):
        raise _Timeout()
    signal.signal(signal.SIGALRM, handler)
    signal.alarm(seconds)


def _timed(doc, limit=6):
    _limit(limit)
    t0 = time.perf_counter()
    try:
        roomplan.convert(doc, "x")
    except _Timeout:
        return float("inf")
    except ValueError:
        pass
    finally:
        signal.alarm(0)
    return time.perf_counter() - t0


def test_R02_1000_objects_under_a_second():
    """1,000 copies of the sample's objects."""
    doc = mut(lambda d: d.update(objects=[copy.deepcopy(d["objects"][i % 5]) for i in range(1000)]))
    t = _timed(doc)
    assert t < 1.0, f"{t:.1f} s"


def test_R02_500_walls_under_a_second():
    doc = mut(lambda d: (d.update(walls=[copy.deepcopy(d["walls"][i % 4]) for i in range(500)]), d.update(floors=[])))
    t = _timed(doc)
    assert t < 1.0, f"{t:.1f} s"


def test_R02_floor_polygon_with_2000_corners_under_a_second():
    """1,000 saw-tooth corners plus 1,000 collinear ones: a 60 KB floor polygon."""
    def big(d):
        w, h = d["floors"][0]["dimensions"][:2]
        m = k = 1000
        pts = [[-w / 2 + w * i / m, -h / 2 + (0.03 if i % 2 else 0.0), 0] for i in range(m)]
        pts += [[w / 2, -h / 2, 0], [w / 2, h / 2, 0]]
        pts += [[w / 2 - w * (j + 1) / (k + 1), h / 2, 0] for j in range(k)]
        pts.append([-w / 2, h / 2, 0])
        d["floors"][0]["polygonCorners"] = pts
    t = _timed(mut(big), limit=20)
    assert t < 1.0, f"{t:.1f} s"


def test_R02_millimetres_instead_of_metres_is_rejected_quickly():
    """Every length x1000 (a client that sends millimetres): a 4.6 km room."""
    def mm(d):
        for key in ("walls", "doors", "windows", "floors", "objects"):
            for e in d[key]:
                e["dimensions"] = [v * 1000 for v in e["dimensions"]]
                e["transform"][12:15] = [v * 1000 for v in e["transform"][12:15]]
        d["floors"][0]["polygonCorners"] = [[v * 1000 for v in c] for c in d["floors"][0]["polygonCorners"]]
    doc = mut(mm)
    _limit(30)
    t0 = time.perf_counter()
    try:
        with pytest.raises(ValueError):
            roomplan.convert(doc, "x")
    except _Timeout:
        pytest.fail("still running after 30 s")
    finally:
        signal.alarm(0)
    assert time.perf_counter() - t0 < 1.0


JUNK = [None, "x", "NaN", [], {}, -1, 0, 1e9, -1e9, float("nan"), float("inf"), True, [1, 2], {"a": 1}, 1e-9, "1.5"]


def _leaves(d, path=()):
    if isinstance(d, dict):
        for k, v in d.items():
            yield from _leaves(v, (*path, k))
    elif isinstance(d, list):
        for k, v in enumerate(d):
            yield from _leaves(v, (*path, k))
    yield path


def _two_rooms():
    doc, world = sk.scan(sk.base_room([[0, 0], [7, 0], [7, 5], [0, 5]], [sk.door((7, 0.4), (7, 1.3))]),
                         {"items": [sk.item("bed", "bed", 1.5, 2.5, 90), sk.item("sofa", "sofa", 5.0, 4.4, 0)]}, heading=20)
    a, b = world((3.0, 0.0)), world((3.0, 5.0))
    w = copy.deepcopy(doc["walls"][1])  # the east wall, moved to x = 3 as a partition
    w["identifier"] = "PARTITION"
    w["transform"][12], w["transform"][14] = (a[0] + b[0]) / 2, (a[2] + b[2]) / 2
    doc["walls"].append(w)
    return json.loads(json.dumps(doc))


@pytest.mark.parametrize("sample", ["base", "two_rooms"])
def test_R03_fuzz_any_damaged_scan_converts_sanely_or_raises_scan_error(sample):
    """Replace or delete values anywhere in a scan: the only exception allowed is ScanError, and a room that does come
    out is valid and finite."""
    base = sk.base_doc() if sample == "base" else _two_rooms()
    paths = [p for p in _leaves(base) if p]
    rng = np.random.default_rng(7)
    for _ in range(250):
        doc = copy.deepcopy(base)
        for _ in range(int(rng.integers(1, 4))):
            path = paths[int(rng.integers(len(paths)))]
            node = doc
            try:
                for k in path[:-1]:
                    node = node[k]
                if rng.random() < 0.2:
                    del node[path[-1]]
                else:
                    node[path[-1]] = JUNK[int(rng.integers(len(JUNK)))]
            except (KeyError, IndexError, TypeError):
                continue
        doc = json.loads(json.dumps(doc))
        try:
            room, lay, notes = roomplan.convert(doc, "x")
        except roomplan.ScanError as e:
            assert e.reason in roomplan.MESSAGES
            continue
        assert not sane(room, lay), (sane(room, lay), path)
        assert all(isinstance(n, str) for n in notes)
