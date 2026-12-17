"""Spaces open to the sky (room.json `ceiling.open`): the data validates, the frame helpers see no lid, the layout checker
keeps people clear of a pool's water and a cover's posts, and (with Blender, when ROOMWRIGHT_BPY=1) a stand-in scan
of one can be made."""

import json
import math
import os
import shutil
import subprocess

import measure_common
import pytest
import validate_room
from conftest import REPO

import roomframe

NODE = shutil.which("node")

DECK = {
    "name": "Test deck",
    "outline": [[0, 0], [8, 0], [8, 6], [0, 6]],
    "wallHeight": 3.0,
    "wallThickness": 0.2,
    "ceiling": {"open": True, "downstands": [
        {"name": "Pergola", "rect": [0, 0, 4, 3], "z": 2.6, "cover": "slats", "posts": [[3.9, 2.9]], "postSize": 0.1}]},
    "doors": [{"id": "slider", "a": [1, 0], "b": [3, 0], "height": 2.1, "style": "sliding"}],
    "windows": [],
    "perimeter": [
        {"id": "rail", "a": [8, 0], "b": [8, 6], "kind": "railing", "height": 1.0},
        {"id": "edge", "a": [8, 6], "b": [0, 6], "kind": "open"},
        {"id": "hedge", "a": [0, 6], "b": [0, 0], "kind": "hedge", "height": 1.5},
    ],
    "fixtures": [{"id": "pool", "name": "Pool", "kind": "pool", "rect": [5, 3, 7.5, 5.5], "depth": 1.4, "margin": 0.9}],
    "site": {"latitude": 34, "northDeg": 0, "ground": {"hex": "#5c7a38", "z": -0.3}},
    "cameras": {"main": {"eye": [0.5, 0.5, 1.6], "target": [6, 5, 0.8], "lens": 18}},
}
CATALOG = {"items": {
    "lounger": {"name": "Lounger", "model": "box", "w": 0.7, "d": 1.9, "h": 0.4},
    "fan": {"name": "Fan", "model": "box", "w": 1.0, "d": 1.0, "h": 0.4, "hang": "ceiling"},
}}


def room_dir(tmp_path, room=DECK):
    (tmp_path / "room.json").write_text(json.dumps(room))
    (tmp_path / "catalog.json").write_text(json.dumps(CATALOG))
    (tmp_path / "layouts").mkdir(exist_ok=True)
    return tmp_path


def errors(tmp_path, room):
    rep = validate_room.Report()
    validate_room.check_room(room_dir(tmp_path, room), rep)
    return rep.errors


def test_open_deck_validates(tmp_path):
    assert errors(tmp_path, DECK) == []


def test_closed_room_still_needs_a_top(tmp_path):
    room = {**DECK, "ceiling": {"downstands": []}}
    assert errors(tmp_path, room)


def test_perimeter_on_two_edges_and_doors_in_a_railing_are_errors(tmp_path):
    room = json.loads(json.dumps(DECK))
    room["perimeter"][0]["b"] = [4, 6]  # runs round the corner
    assert any("perimeter rail" in e for e in errors(tmp_path, room))
    room = json.loads(json.dumps(DECK))
    room["doors"].append({"id": "gate", "a": [8, 2], "b": [8, 3], "height": 1.0})
    assert any("overlaps perimeter" in e for e in errors(tmp_path, room))


def test_a_corner_point_lies_on_both_edges(tmp_path):
    room = json.loads(json.dumps(DECK))
    room["perimeter"] = [{"id": "all-east", "a": [8, 0], "b": [8, 6], "kind": "glass"}]  # both ends are corners
    assert errors(tmp_path, room) == []


def test_frame_helpers_see_open_sky_and_covers():
    room = roomframe.normalize_room(json.loads(json.dumps(DECK)))
    assert roomframe.is_open(room)
    assert math.isinf(roomframe.ceiling_z(room, 6, 4))  # open sky
    assert roomframe.ceiling_z(room, 1, 1) == pytest.approx(2.6)  # under the pergola
    assert room["ceiling"]["top"] >= 3.0  # a finite top for tools that frame views or heights
    assert math.isinf(measure_common.ceiling_z(DECK, 6, 4))
    assert measure_common.headroom(DECK, 6, 4) == pytest.approx(room["ceiling"]["top"])


needs_node = pytest.mark.skipif(not NODE, reason="node not installed")


def check(tmp_path, items):
    room_dir(tmp_path)
    (tmp_path / "layouts/t.json").write_text(json.dumps({"name": "t", "items": items}))
    r = subprocess.run(["node", str(REPO / "tools/check_layout.mjs"), "layouts/t.json"], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert "Error:" not in r.stderr, r.stderr
    return r.returncode, r.stdout


@needs_node
def test_pool_water_is_keep_out_with_a_margin(tmp_path):
    code, out = check(tmp_path, [{"id": "l", "type": "lounger", "x": 6.0, "y": 4.0, "rot": 0}])
    assert code == 1 and "over the water of the Pool" in out, out
    code, out = check(tmp_path, [{"id": "l", "type": "lounger", "x": 4.4, "y": 4.2, "rot": 0}])  # 0.25 m from the water
    assert code == 0 and "from the Pool's edge" in out and "warn" in out, out
    code, out = check(tmp_path, [{"id": "l", "type": "lounger", "x": 2.0, "y": 4.5, "rot": 0}])
    assert code == 0 and "Pool" not in out, out


@needs_node
def test_cover_posts_and_ceiling_hung_items_under_open_sky(tmp_path):
    code, out = check(tmp_path, [{"id": "l", "type": "lounger", "x": 3.7, "y": 2.4, "rot": 0}])
    assert code == 1 and "post of the Pergola" in out, out
    code, out = check(tmp_path, [{"id": "f", "type": "fan", "x": 6.0, "y": 1.0, "rot": 0}])
    assert "open sky" in out, out


@pytest.mark.skipif(os.environ.get("ROOMWRIGHT_BPY") != "1" or not shutil.which("uv"),
                    reason="set ROOMWRIGHT_BPY=1 to build a stand-in scan with Blender (uv fetches bpy on first use)")
def test_fake_scan_of_an_open_deck(tmp_path):
    room_dir(tmp_path)
    (tmp_path / "layouts/as-scanned.json").write_text(json.dumps({"items": [{"id": "l", "type": "lounger", "x": 2.0, "y": 4.5, "rot": 0}]}))
    r = subprocess.run(["uv", "run", "--quiet", str(REPO / "tools/fake_scan.py"), "as-scanned"], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    assert (tmp_path / "scan/scan_raw.glb").stat().st_size > 10_000
