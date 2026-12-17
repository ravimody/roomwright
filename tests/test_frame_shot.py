"""frame_shot: viewpoint sampling, aiming and lens fitting, scoring and writing room.json (pure Python); and (with
Blender, when ROOMWRIGHT_BPY=1) a shot framed end to end on a made-up room, written into room.json."""

import json
import math
import os
import shutil
import subprocess

import frame_shot as F
import pytest
from conftest import REPO

ROOM = {
    "name": "Test room",
    "outline": [[0, 0], [5, 0], [5, 4], [0, 4]], "wallThickness": 0.12,
    "wallHeight": 2.6, "ceiling": {"top": 2.6, "downstands": []},
    "doors": [{"id": "d1", "a": [0, 0.5], "b": [0, 1.4], "height": 2.05}],
    "windows": [{"id": "w1", "a": [2, 4], "b": [3, 4], "z0": 0.9, "z1": 2.1}],
    "fixtures": [], "cameras": {},
}
CATALOG = {
    "sofa": {"name": "Sofa", "model": "box", "w": 2.0, "d": 0.9, "h": 0.85, "seatH": 0.45},
    "table": {"name": "Table", "model": "box", "w": 1.0, "d": 0.6, "h": 0.45},
    "rug": {"name": "Rug", "model": "mat", "w": 2.4, "d": 1.7, "h": 0.01, "floorLayer": True},
    "vase": {"name": "Vase", "model": "box", "w": 0.15, "d": 0.15, "h": 0.3},
}
LAYOUT = {"items": [
    {"id": "sofa", "type": "sofa", "x": 2.5, "y": 0.6, "rot": 180},  # faces plan north, toward the window
    {"id": "table", "type": "table", "x": 2.5, "y": 1.8, "rot": 0},
    {"id": "rug", "type": "rug", "x": 2.5, "y": 1.6, "rot": 0},
    {"id": "vase", "type": "vase", "x": 2.5, "y": 1.8, "rot": 0, "z": 0.45},
]}


def test_open_floor_viewpoints_keep_clear_of_items_and_walls():
    vps = F.viewpoints(ROOM, LAYOUT, CATALOG, None, None)
    assert len(vps) > 50
    obst = F.obstacles(ROOM, LAYOUT, CATALOG, 1.6)
    assert {o for o, _ in obst} == {"sofa", "table", "vase"}  # the rug is walked on
    for x, y, z, face, _, _ in vps:
        assert z == 1.6 and face is None
        assert 0.2 <= x <= 4.8 and 0.2 <= y <= 3.8
        assert all(F.poly_dist((x, y), poly) >= F.CLEAR for _, poly in obst)


def test_seat_viewpoint_sits_on_it_facing_its_front():
    vps = F.viewpoints(ROOM, LAYOUT, CATALOG, "sofa", None)
    assert len(vps) == 3  # a 2 m sofa: left, middle, right
    for _, y, z, face, _, label in vps:
        assert z == pytest.approx(0.45 + 0.7)
        assert abs(((face - 90) + 180) % 360 - 180) < 1e-6  # faces +y
        assert y < 0.6 and label == "seated on sofa"  # the head sits over the back half


def test_door_viewpoints_are_just_inside():
    vps = F.viewpoints(ROOM, LAYOUT, CATALOG, "d1", None)
    assert vps
    for x, y, _, face, _, _ in vps:
        assert 0.3 <= x <= 1.3 and 0.2 <= y <= 1.7
        assert abs(face) < 1e-6  # looking into the room (+x)


def test_point_viewpoints_and_bad_from():
    vps = F.viewpoints(ROOM, LAYOUT, CATALOG, "4,3", None)
    assert vps and all(math.dist((x, y), (4, 3)) <= 0.51 for x, y, *_ in vps)
    with pytest.raises(SystemExit):
        F.viewpoints(ROOM, LAYOUT, CATALOG, "nowhere", None)


def test_low_ceiling_has_no_standing_room():
    room = {**ROOM, "ceiling": {"top": 2.6, "downstands": [{"rect": [0, 0, 5, 2], "z": 1.5}]}}
    vps = F.viewpoints(room, {"items": []}, CATALOG, None, None)
    assert vps and all(y > 2 for _, y, *_ in vps)
    assert any(y < 2 for _, y, *_ in F.viewpoints(room, {"items": []}, CATALOG, None, 1.15))


def test_fit_lens_and_centre():
    eye = (0.0, 0.0, 1.6)
    pts = [(-1.0, 5.0, 1.6), (1.0, 5.0, 1.6)]
    tgt = (0.0, 5.0, 1.6)
    assert F.fit_lens(eye, tgt, pts, margin=0.0) == pytest.approx(18 / 0.2)
    assert F.fit_lens(eye, tgt, [(-2, 5, 1.6), (2, 5, 1.6)], margin=0.0) == pytest.approx(18 / 0.4)
    assert F.fit_lens(eye, tgt, [(0, -1, 1.6)]) == 0.0  # behind the camera
    yaw, pitch = F.centre_on(eye, [(2, 4, 1.6), (4, 2, 1.6)])
    assert yaw == pytest.approx(45, abs=0.5) and pitch == pytest.approx(0, abs=0.5)
    _, pitch = F.centre_on(eye, [(0, 1, 0), (0.2, 1, 0)])  # straight down at the floor: clamped
    assert pitch == F.PITCH_MIN


def test_frame_share_grows_with_lens():
    eye, tgt = (2.5, 3.5, 1.6), (2.5, 1.8, 0.3)
    s = F.resolve(ROOM, LAYOUT, CATALOG, "table")
    a, b = F.frame_share(eye, tgt, 24, s["corners"]), F.frame_share(eye, tgt, 48, s["corners"])
    assert 0 < a < b <= 1


def test_resolve_items_doors_windows_and_riders():
    t = F.resolve(ROOM, LAYOUT, CATALOG, "table")
    assert t["kind"] == "item" and t["riders"] == {"vase"} and len(t["corners"]) == 8
    assert F.resolve(ROOM, LAYOUT, CATALOG, "w1")["key"] == "window:w1"
    assert F.resolve(ROOM, LAYOUT, CATALOG, "door:d1")["key"] == "door:d1"
    with pytest.raises(SystemExit):
        F.resolve(ROOM, LAYOUT, CATALOG, "piano")


def test_candidates_fit_the_lens_or_report_too_tight():
    subj = [F.resolve(ROOM, LAYOUT, CATALOG, "table")]
    vps = F.viewpoints(ROOM, LAYOUT, CATALOG, None, None)
    cands, _ = F.candidates(ROOM, vps, subj, [], min_lens=22)
    assert cands and all(22 <= c["lens"] <= 50 for c in cands)
    assert all(F.PITCH_MIN <= c["pitch"] <= F.PITCH_MAX for c in cands)
    seat = F.viewpoints(ROOM, LAYOUT, CATALOG, "sofa", None)
    sc, _ = F.candidates(ROOM, seat, [F.resolve(ROOM, LAYOUT, CATALOG, "d1")], [], min_lens=22)
    assert sc == []  # the door is behind the sofa's left shoulder: out of a seated viewer's sight
    big = [F.resolve(ROOM, LAYOUT, CATALOG, s) for s in ("sofa", "w1", "d1")]
    c2, t2 = F.candidates(ROOM, vps, big, [], min_lens=60)
    assert c2 == [] and t2 > 0
    assert F.split_subjects(big) in ((["d1"], ["sofa", "w1"]), (["door:d1", "sofa"], ["window:w1"]), (["sofa", "door:d1"], ["window:w1"]))


def view(items=None, feats=None, bare=0.3, open_=0.0):
    items, feats = items or {}, feats or {}
    return {"item_shares": items, "feature_shares": feats, "bare": bare, "open": open_, "surfaces": {}, "near": {}, "surface_dist": {}}


def test_score_prefers_visible_subjects_anchors_and_no_foreground():
    subj = [F.resolve(ROOM, LAYOUT, CATALOG, "table")]
    anc = [F.resolve(ROOM, LAYOUT, CATALOG, "sofa")]
    c = {"pitch": -10, "lens": 28, "wall": 1.0, "mostly": False, "offcentre": 0.1}
    good, notes = F.score(view({"table": 0.25, "sofa": 0.1}), {"table": (1.0, 1.0)}, subj, anc, c, [])
    assert notes == []
    hidden, notes = F.score(view({"table": 0.1, "sofa": 0.1}), {"table": (1.0, 0.4)}, subj, anc, c, [])
    assert hidden < good and any("hidden" in n for n in notes)
    no_anchor, notes = F.score(view({"table": 0.25}), {"table": (1.0, 1.0)}, subj, anc, c, [])
    assert no_anchor < good and "anchor not in view: sofa" in notes
    fg, notes = F.score(view({"table": 0.25, "sofa": 0.1}), {"table": (1.0, 1.0)}, subj, anc, c, [], {"lamp": 0.12})
    assert fg < good - 15 and notes[0].startswith("lamp in the foreground")
    steep, _ = F.score(view({"table": 0.25, "sofa": 0.1}), {"table": (1.0, 1.0)}, subj, anc, {**c, "pitch": -25, "lens": 18}, [])
    assert steep < good - 10
    flagged, _ = F.score(view({"table": 0.25, "sofa": 0.1}), {"table": (1.0, 1.0)}, subj, anc, c, ["camera is inside table"])
    assert flagged < good


def test_foreground_ignores_subjects_riders_and_far_things():
    subj = [F.resolve(ROOM, LAYOUT, CATALOG, "table")]
    rays = [("item", "lamp", 0.5)] * 10 + [("item", "vase", 0.5)] * 10 + [("item", "shelf", 3.0)] * 10 + [("bare", "floor", 2)] * 70
    fg = F.foreground(rays, (2.5, 3.6, 1.6), subj, [])
    assert fg == {"lamp": 0.1}


def test_diverse_skips_near_duplicates():
    a = {"eye": (1, 1, 1.6), "yaw": 0, "lens": 24, "s": 3}
    b = {"eye": (1.1, 1, 1.6), "yaw": 5, "lens": 25, "s": 2}
    c = {"eye": (1.1, 1, 1.6), "yaw": 5, "lens": 40, "s": 1}
    assert F.diverse([a, b, c], 3, lambda x: x["s"]) == [a, c]


def cand(x, lens, yaw, variant, score, pitch=-10):
    return {"eye": (x, 1.0, 1.6), "lens": lens, "yaw": yaw, "pitch": pitch, "variant": variant, "score": score}


def test_distinct_needs_a_real_difference():
    a = cand(1.0, 30, 90, "tight", 1)
    assert not F.distinct(a, cand(1.3, 36, 100, "tight", 1))  # 0.3 m, 6 mm, 10 deg: the same picture
    assert F.distinct(a, cand(1.6, 30, 90, "tight", 1))  # 0.6 m apart
    assert F.distinct(a, cand(1.0, 38, 90, "tight", 1))  # 8 mm longer
    assert F.distinct(a, cand(1.0, 30, 105, "tight", 1))  # aimed 15 deg away


def test_pick_keeps_alternatives_and_a_context_and_a_tight_framing():
    same_spot = [cand(1.0, 39 - k, 90, "tight", 70 - k) for k in range(6)]  # 39..34 mm from one spot: one picture
    ctx = cand(1.1, 24, 92, "context", 40)
    out = F.pick([*same_spot, ctx], 4)
    assert ctx in out and sum(c["variant"] == "tight" for c in out) >= 1
    assert all(F.distinct(a, b) for i, a in enumerate(out) for b in out[i + 1:])
    only_ctx = [cand(x, 24, 90, "context", 60 - x) for x in (1, 2, 3)] + [cand(1.0, 40, 90, "tight", 10)]
    assert [c["variant"] for c in F.pick(only_ctx, 2)] == ["context", "tight"]
    assert [c["variant"] for c in F.pick(only_ctx, 2, want_tight=False)] == ["context", "context"]
    pinned = cand(5.0, 30, 0, "medium", 1)
    assert pinned in F.pick([*only_ctx, pinned], 2, must=[pinned])


def test_write_camera_keeps_formatting():
    cam = {"eye": [1, 2, 1.6], "target": [3, 2, 1], "lens": 28, "purpose": "the sofa"}
    plain = json.dumps({"outline": [[0, 0]], "cameras": {"a": {"eye": [0, 0, 1], "target": [1, 0, 1], "lens": 24}}}, indent=2) + "\n"
    out = F.write_camera(plain, "b", cam)
    assert out == json.dumps({**json.loads(plain), "cameras": {**json.loads(plain)["cameras"], "b": cam}}, indent=2) + "\n"
    compact = '{\n  "outline": [[0, 0], [1, 0]],\n  "cameras": {\n    "a": {"eye": [0, 0, 1], "target": [1, 0, 1], "lens": 24}\n  },\n  "x": 1\n}\n'
    out = F.write_camera(compact, "b", cam)
    assert '  "outline": [[0, 0], [1, 0]],' in out and '\n    "b": {"eye": [1, 2, 1.6]' in out
    assert json.loads(out)["cameras"]["b"] == cam and json.loads(out)["x"] == 1
    with pytest.raises(FileExistsError):
        F.write_camera(compact, "a", cam)
    out = F.write_camera(compact, "a", cam, force=True)
    assert json.loads(out)["cameras"] == {"a": cam} and '[[0, 0], [1, 0]]' in out
    empty = '{"outline": [[0, 0]], "cameras": {}}'
    assert json.loads(F.write_camera(empty, "b", cam))["cameras"] == {"b": cam}
    none = '{"outline": [[0, 0]]}\n'
    assert json.loads(F.write_camera(none, "b", cam))["cameras"] == {"b": cam}


@pytest.mark.skipif(os.environ.get("ROOMWRIGHT_BPY") != "1" or not shutil.which("uv"),
                    reason="set ROOMWRIGHT_BPY=1 to cast the rays with Blender (uv fetches bpy on first use)")
def test_frame_shot_end_to_end(tmp_path):
    room = {**ROOM, "cameras": {"existing": {"eye": [4.5, 3.5, 1.6], "target": [0, 0, 1], "lens": 24}}}
    (tmp_path / "room.json").write_text(json.dumps(room, indent=2) + "\n")
    (tmp_path / "catalog.json").write_text(json.dumps({"items": CATALOG}))
    (tmp_path / "layouts").mkdir()
    (tmp_path / "layouts/today.json").write_text(json.dumps({"items": LAYOUT["items"][:3]}))
    (tmp_path / "layouts/proposal.json").write_text(json.dumps(LAYOUT))
    cmd = ["uv", "run", "--quiet", str(REPO / "tools/frame_shot.py"), "proposal", "--subjects", "table", "--anchors", "sofa,w1",
           "--compare", "today", "--purpose", "the new vase on the table, with the sofa", "--name", "vase", "--n", "3", "--write"]
    r = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=False, env={**os.environ, "NO_OPEN": "1"})
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    data = json.loads((tmp_path / "renders/frame_shot/vase.json").read_text())
    assert 1 <= len(data["candidates"]) <= 3
    best = data["candidates"][0]
    assert best["camera"]["lens"] >= 22 and best["visibility"]["table"][0] > 0.9
    assert "vase" in best["pair"]["changes_after"]
    assert (tmp_path / "renders/frame_shot/vase.png").stat().st_size > 10000
    cams = json.loads((tmp_path / "room.json").read_text())["cameras"]
    assert set(cams) == {"existing", "vase"} and cams["vase"]["purpose"] == "the new vase on the table, with the sofa"
    r = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=False, env={**os.environ, "NO_OPEN": "1"})
    assert r.returncode != 0 and "already has a camera 'vase'" in r.stderr + r.stdout
