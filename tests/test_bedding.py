"""The `bedding` part (tools/softgoods.py, editor/src/bedding.js): a made-up mattress worked out from the mattress size,
so the duvet always lies on it, hangs evenly down the sides and foot and stops above the floor or frame."""

import json
import shutil
import subprocess

import pytest
import validate_room
from conftest import REPO

import softgoods

CASES = [
    {"size": [1.52, 2.03, 0.28]},  # queen, puffy duvet, two pillows, turned-down sheet
    {"size": [1.37, 1.91, 0.25], "at": [0, 0.02, 0.42], "style": "coverlet", "pillows": 4, "skirt": True, "throw": True},
    {"size": [1.52, 2.03, 0.2], "style": "rumpled", "pillows": 3, "floor": 0.0},  # a mattress on the floor
    {"size": [0.97, 1.9, 0.15], "at": [0, 0, 1.2], "drop": 0, "pillows": 1, "foldBack": 0},  # a top bunk: covers the top only
    {"size": [1.6, 2.0, 0.22], "at": [0, -0.04, 0.24], "floor": 0.21, "drop": 0.4, "style": "tailored"},  # wide platform
    {"size": [0.7, 1.4, 0.12], "pillows": 0, "foldBack": 0.2, "throw": True},  # toddler bed
]


def pts(cloth):
    return [q for row in cloth["rows"] for q in row]


def piece(out, name):
    return next(c for c in out["cloths"] if c["name"] == name)


@pytest.mark.parametrize("p", CASES, ids=range(len(CASES)))
def test_duvet_covers_the_mattress_and_hangs_evenly(p):
    w, d, h = p["size"]
    out = softgoods.bedding(p)
    st = softgoods.STYLES[softgoods.style_of(p)]
    duvet = pts(piece(out, "duvet"))
    floor = p.get("floor", 0.0) - p.get("at", [0, 0, 0])[2]
    # nothing below the floor or frame it hangs to
    assert min(z for *_, z in duvet) - st["t"] / 2 >= floor - 1e-6
    # over the mattress, the cloth is above the mattress top (never inside it)
    inside = [z for x, y, z in duvet if abs(x) < w / 2 - 0.02 and -d / 2 + 0.02 < y < d / 2 - 0.02]
    assert inside and min(inside) - st["t"] / 2 > h
    # it reaches past the mattress on both sides and the foot: no inward taper
    xs, ys = [x for x, *_ in duvet], [y for _, y, _ in duvet]
    assert min(xs) < -w / 2 and max(xs) > w / 2 and min(ys) < -d / 2
    # the hanging cloth never comes back in over the mattress below its top (sides and foot)
    hanging = [(x, y) for x, y, z in duvet if z < h - 0.01]
    assert all(abs(x) > w / 2 or y < -d / 2 for x, y in hanging)
    # the side hem and the foot hem end at the same height, so the sides meet the foot
    rows = piece(out, "duvet")["rows"]
    side_hem, foot_hem = rows[0][len(rows[0]) // 2][2], rows[len(rows) // 2][-1][2]
    assert abs(side_hem - foot_hem) < 0.02


@pytest.mark.parametrize("p", CASES, ids=range(len(CASES)))
def test_pillows_sit_on_the_mattress(p):
    w, d, h = p["size"]
    for c in softgoods.bedding(p)["cushions"][1:]:
        x, y, z = c["at"]
        assert abs(x) + c["size"][0] / 2 <= w / 2 + 1e-6 and y + c["size"][1] / 2 <= d / 2 + 1e-6
        assert h < z < h + 0.3


def test_drop_and_floor():
    deep = softgoods.bedding({"size": [1.52, 2.03, 0.28], "drop": 0.6, "floor": 0.0, "at": [0, 0, 0.1]})
    assert min(z for *_, z in pts(piece(deep, "duvet"))) >= -0.1  # stops at the floor, not 0.6 m down
    flat = softgoods.bedding({"size": [0.97, 1.9, 0.15], "drop": 0})
    assert min(z for *_, z in pts(piece(flat, "duvet"))) > 0.1  # just rolls over the edge
    styled = softgoods.bedding({"size": [1.52, 2.03, 0.28], "skirt": True})
    assert "bedskirt" not in [c["name"] for c in styled["cloths"]]  # mattress on the floor: no room for a skirt


def test_material_roles_fall_back():
    refs = softgoods.material_refs({"material": "duvet", "sheet": "linen"})
    assert refs["pillow"] == refs["accent"] == refs["skirt"] == "linen" and refs["throw"] is None


def test_schema_accepts_bedding():
    entry = {"bed": {"model": "parts", "w": 1.6, "d": 2.1, "h": 1.0, "parts": [
        {"shape": "bedding", "size": [1.52, 2.03, 0.28], "at": [0, -0.03, 0.3], "style": "rumpled", "drop": 0.2, "floor": 0.1,
         "foldBack": 0.3, "pillows": 4, "throw": True, "skirt": False, "material": "duvet", "sheet": "#ffffff"}]}}
    rep = validate_room.Report()
    validate_room.schema_check({"items": entry}, "catalog", "test", rep)
    assert not rep.errors, rep.errors
    for bad in ({"pillows": 7}, {"size": None}):  # too many pillows; no mattress size
        part = {**entry["bed"]["parts"][0], **bad}
        part = {k: v for k, v in part.items() if v is not None}
        rep = validate_room.Report()
        validate_room.schema_check({"items": {"bed": {**entry["bed"], "parts": [part]}}}, "catalog", "test", rep)
        assert rep.errors, bad


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_editor_maths_matches_python():
    js = f"import {{ bedding }} from '{(REPO / 'editor/src/bedding.js').as_uri()}';\n" \
         f"console.log(JSON.stringify({json.dumps(CASES)}.map(bedding)));"
    r = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
    for p, got in zip(CASES, json.loads(r.stdout), strict=True):
        want = softgoods.bedding(p)
        assert [c["name"] for c in got["cushions"]] == [c["name"] for c in want["cushions"]]
        for a, b in zip(got["cushions"], want["cushions"], strict=True):
            assert a["size"] == pytest.approx(b["size"], abs=1e-9) and a["at"] == pytest.approx(b["at"], abs=1e-9)
        assert [c["name"] for c in got["cloths"]] == [c["name"] for c in want["cloths"]]
        for a, b in zip(got["cloths"], want["cloths"], strict=True):
            assert len(a["rows"]) == len(b["rows"]) and len(a["rows"][0]) == len(b["rows"][0])
            flat_a = [v for row in a["rows"] for q in row for v in q]
            flat_b = [v for row in b["rows"] for q in row for v in q]
            assert flat_a == pytest.approx(flat_b, abs=1e-9)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_editor_draws_bedding_where_the_maths_says():
    """editor/src/kit.js builds a bedding part (three.js from editor/vendor) where the maths puts it, on the frame's
    other parts."""
    p = {"shape": "bedding", "size": [1.52, 2.03, 0.25], "at": [0, -0.02, 0.24], "floor": 0.24, "throw": True, "pillows": 4}
    spec = {"model": "parts", "w": 1.68, "d": 2.12, "h": 0.8, "parts": [{"size": [1.68, 2.08, 0.1], "at": [0, -0.02, 0.19]}, p]}
    r = subprocess.run(["node", str(REPO / "tests/editor_kit_node.mjs"), json.dumps({"bed": spec})], capture_output=True, text=True, check=True)
    got = json.loads(r.stdout)["bed"]
    out = softgoods.bedding(p)
    duvet = [q for c in out["cloths"] for q in pts(c)]  # duvet, turned-down sheet and throw
    assert got["meshes"] == 1 + len(out["cushions"]) + len(out["cloths"])
    assert got["min"][0] == pytest.approx(min(x for x, *_ in duvet), abs=0.005)
    assert got["max"][0] == pytest.approx(max(x for x, *_ in duvet), abs=0.005)
    assert got["min"][1] == pytest.approx(min(y for _, y, _ in duvet) - 0.02, abs=0.005)
    assert got["min"][2] == pytest.approx(0.14, abs=0.001)  # the platform's underside: no bedding below it
