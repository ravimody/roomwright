"""view_check: the layout diff, the shares and flags of one view, and a today/proposal pair (pure Python); and (with
Blender, when ROOMWRIGHT_BPY=1) that a camera aimed at a bare wall is flagged and a wide view of the furniture isn't."""

import json
import os
import shutil
import subprocess

import pytest
import view_check
from conftest import REPO

BEFORE = {"items": [
    {"id": "sofa", "type": "sofa", "x": 2.0, "y": 1.0, "rot": 0},
    {"id": "table", "type": "table", "x": 2.0, "y": 2.0, "rot": 0},
    {"id": "lamp", "type": "lamp", "x": 0.5, "y": 0.5, "rot": 0},
    {"id": "chair", "type": "chair", "x": 3.5, "y": 2.0, "rot": 0},
    {"id": "rug", "type": "rug", "x": 2.0, "y": 1.5, "rot": 0, "color": "#aaaaaa"},
    {"id": "plant", "type": "plant", "x": 4.0, "y": 0.4, "rot": 0},
]}
AFTER = {"items": [
    {"id": "sofa", "type": "sofa", "x": 2.05, "y": 1.0, "rot": 0, "note": "same place, a note added"},  # unchanged
    {"id": "table", "type": "table", "x": 2.0, "y": 2.3, "rot": 0},  # moved 30 cm
    {"id": "lamp", "type": "lamp_tall", "x": 0.5, "y": 0.5, "rot": 0},  # retyped
    {"id": "chair-1", "type": "chair", "x": 3.5, "y": 2.0, "rot": 0},  # a new id for the same chair
    {"id": "rug", "type": "rug", "x": 2.0, "y": 1.5, "rot": 90, "color": "#bbbbbb"},  # turned and recoloured
    {"id": "plant-2", "type": "plant", "x": 4.0, "y": 1.0, "rot": 0},  # a new id, moved 60 cm
    {"id": "shelf", "type": "shelf", "x": 0.2, "y": 3.0, "rot": 90},  # added
]}


def by_id(changes):
    return {c["id"]: c for c in changes}


def test_diff_layouts():
    changes, same = view_check.diff_layouts(BEFORE, AFTER)
    c = by_id(changes)
    assert set(c) == {"table", "lamp", "rug", "plant-2", "shelf"}
    assert c["table"]["change"] == "moved" and c["table"]["before"] == c["table"]["after"] == "table"
    assert c["lamp"]["change"] == "changed" and "lamp_tall" in c["lamp"]["detail"]
    assert c["rug"]["change"] == "moved" and "turned 90" in c["rug"]["detail"] and "color" in c["rug"]["detail"]
    assert c["plant-2"]["change"] == "moved" and c["plant-2"]["before"] == "plant" and c["plant-2"]["after"] == "plant-2"
    assert c["shelf"]["change"] == "added" and c["shelf"]["before"] is None
    assert ("sofa", "sofa") in same and ("chair", "chair-1") in same


def test_diff_layouts_removed_and_rotation_wraps():
    a = {"items": [{"id": "x", "type": "t", "x": 0, "y": 0, "rot": 359}, {"id": "gone", "type": "g", "x": 1, "y": 1, "rot": 0}]}
    b = {"items": [{"id": "x", "type": "t", "x": 0, "y": 0, "rot": 1}]}
    changes, same = view_check.diff_layouts(a, b)
    assert same == [("x", "x")]
    assert [(c["id"], c["change"], c["after"]) for c in changes] == [("gone", "removed", None)]


def test_diff_shell_fixtures_and_paint():
    room = {"fixtures": [{"id": "art", "kind": "art", "wall": "north"}], "materials": {"wall": {"hex": "#ffffff"}}}
    today = {"items": []}
    prop = {"items": [], "fixtures": [{"id": "fire", "kind": "fireplace", "wall": "north"}], "materials": {"wall": {"hex": "#334455"}}}
    c = by_id(view_check.diff_shell(room, today, prop))
    assert c["fixture:fire"]["change"] == "added" and c["paint:wall"]["change"] == "changed"
    assert "fixture:art" not in c


def rays(spec):
    """[(category, key, share)] -> rays for a 1000-ray frame, all 2 m away."""
    out = []
    for cat, key, share in spec:
        out += [(cat, key, 2.0)] * round(share * 1000)
    return out


def test_bare_wall_view_is_flagged():
    s = view_check.summarize(rays([("bare", "north wall", 0.78), ("bare", "floor", 0.1), ("item", "sofa", 0.12)]))
    assert s["bare"] == 0.88 and s["surfaces"]["north wall"] == 0.78
    flags = view_check.view_flags(s)
    assert len(flags) == 1 and "one bare surface (north wall" in flags[0]


def test_wide_view_is_not_flagged():
    s = view_check.summarize(rays([("bare", "north wall", 0.2), ("bare", "east wall", 0.15), ("bare", "floor", 0.1), ("bare", "ceiling", 0.1),
                                   ("item", "sofa", 0.2), ("item", "table", 0.1), ("feature", "window:w1", 0.1), ("open", "opening", 0.05)]))
    assert view_check.view_flags(s) == []


def test_mostly_bare_but_no_single_surface():
    s = view_check.summarize(rays([("bare", "north wall", 0.45), ("bare", "east wall", 0.4), ("item", "sofa", 0.15)]))
    assert view_check.view_flags(s) == ["85% of the frame is bare walls, floor and ceiling"]


def test_one_item_fills_the_frame_and_close_items():
    s = view_check.summarize(rays([("item", "tv", 0.64), ("bare", "north wall", 0.36)]))
    assert view_check.view_flags(s) == ["one item fills 64% of the frame (tv)"]
    close = [("item", "sofa", 0.2)] * 200 + rays([("bare", "north wall", 0.5), ("item", "table", 0.3)])
    s = view_check.summarize(close, near=0.3)
    assert s["near"] == {"sofa": 0.2}
    assert view_check.view_flags(s)[0].startswith("sofa is within 0.3 m of the lens")
    assert view_check.view_flags(s, inside=["sofa"])[0] == "camera is inside sofa"


def test_pair_report():
    changes, same = view_check.diff_layouts(BEFORE, AFTER)
    # today: a bare wall with nothing that changes; proposal: the new shelf in front of it
    today = view_check.summarize(rays([("bare", "west wall", 0.8), ("item", "sofa", 0.05), ("bare", "floor", 0.15)]))
    prop = view_check.summarize(rays([("bare", "west wall", 0.5), ("item", "shelf", 0.3), ("item", "sofa", 0.05), ("bare", "floor", 0.15)]))
    pr = view_check.pair_report(today, prop, changes, same)
    assert pr["changes_shown"] == ["shelf"] and pr["anchors"] == ["sofa"]
    assert pr["flags"] == ["today side is 95% bare walls, floor and ceiling and shows none of the 5 changed items"]
    # a wide pair: today shows the table that moves and both share the sofa and a window
    today = view_check.summarize(rays([("bare", "north wall", 0.3), ("item", "table", 0.1), ("item", "sofa", 0.2), ("feature", "window:w1", 0.1), ("bare", "floor", 0.3)]))
    pr = view_check.pair_report(today, today, changes, same)
    assert pr["flags"] == [] and pr["anchors"] == ["sofa", "window:w1"] and "table" in pr["changes_shown"]
    # nothing that changes in either side
    wall = view_check.summarize(rays([("bare", "north wall", 0.5), ("item", "sofa", 0.5)]))
    assert view_check.pair_report(wall, wall, changes, same)["flags"] == ["no changed item visible: this pair shows no difference"]


def test_wall_names():
    # an alcove: two north-facing and two west/east-facing edges get their positions
    names = view_check.wall_names([[0, 0], [5, 0], [5, 4], [3, 4], [3, 3.6], [2, 3.6], [2, 4], [0, 4]])
    assert names[0] == "south wall" and names[1] == "east wall (x 5.00)"
    assert names[2] == "north wall (y 4.00)" and names[4] == "north wall (y 3.60)" and names[7] == "west wall (x 0.00)"


ROOM = {
    "name": "Test room",
    "outline": [[0, 0], [5, 0], [5, 4], [0, 4]],
    "wallThickness": 0.12,
    "ceiling": {"top": 2.5, "downstands": []},
    "doors": [{"id": "door", "a": [0, 0.5], "b": [0, 1.4], "height": 2.03}],
    "windows": [{"id": "win", "a": [2, 4], "b": [3, 4], "z0": 0.8, "z1": 2.1}],
    "fixtures": [],
    "cameras": {
        "wide": {"eye": [0.4, 0.4, 1.6], "target": [3.5, 2.8, 0.7], "lens": 18},
        "bare_wall": {"eye": [4.0, 2.0, 1.2], "target": [5.0, 2.0, 1.2], "lens": 35},
    },
}
CATALOG = {"items": {
    "sofa": {"name": "Sofa", "model": "box", "w": 2.0, "d": 0.9, "h": 0.8},
    "table": {"name": "Table", "model": "box", "w": 1.0, "d": 0.6, "h": 0.45},
    "shelf": {"name": "Shelf", "model": "box", "w": 0.8, "d": 0.3, "h": 1.8},
    "chair": {"name": "Armchair", "model": "box", "w": 0.8, "d": 0.8, "h": 0.85},
    "cabinet": {"name": "Cabinet", "model": "box", "w": 1.2, "d": 0.45, "h": 1.1},
}}


@pytest.mark.skipif(os.environ.get("ROOMWRIGHT_BPY") != "1" or not shutil.which("uv"),
                    reason="set ROOMWRIGHT_BPY=1 to cast the rays with Blender (uv fetches bpy on first use)")
def test_bare_wall_camera_is_flagged_and_wide_view_is_not(tmp_path):
    (tmp_path / "room.json").write_text(json.dumps(ROOM))
    (tmp_path / "catalog.json").write_text(json.dumps(CATALOG))
    (tmp_path / "layouts").mkdir()
    today = {"items": [{"id": "sofa", "type": "sofa", "x": 2.5, "y": 3.45, "rot": 0}, {"id": "table", "type": "table", "x": 2.5, "y": 2.4, "rot": 0},
                       {"id": "chair-e", "type": "chair", "x": 4.2, "y": 2.4, "rot": 90}, {"id": "chair-w", "type": "chair", "x": 0.9, "y": 2.4, "rot": 270},
                       {"id": "cabinet", "type": "cabinet", "x": 4.75, "y": 0.9, "rot": 90}]}
    prop = {"items": today["items"] + [{"id": "shelf", "type": "shelf", "x": 1.0, "y": 3.8, "rot": 0}]}
    (tmp_path / "layouts/today.json").write_text(json.dumps(today))
    (tmp_path / "layouts/proposal.json").write_text(json.dumps(prop))
    r = subprocess.run(["uv", "run", "--quiet", str(REPO / "tools/view_check.py"), "proposal", "--compare", "today", "--json", "out.json"],
                       cwd=tmp_path, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    checks = [line for line in r.stdout.splitlines() if line.startswith("CHECK")]
    assert any(line.startswith("CHECK bare_wall:") and "one bare surface (east wall" in line for line in checks), r.stdout
    assert any(line.startswith("CHECK bare_wall:") and "shows no difference" in line for line in checks), r.stdout
    assert not any(line.startswith("CHECK wide:") for line in checks), r.stdout
    data = json.loads((tmp_path / "out.json").read_text())
    wide = data["views"]["wide"]
    assert "shelf" in wide["pair"]["changes_shown"] and {"sofa", "table"} <= set(wide["pair"]["anchors"])
    assert wide["today"]["item_shares"]["sofa"] > 0.03
