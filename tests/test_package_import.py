"""Room capture packages (docs/PACKAGE.md): the schemas, safe unpacking, and `roomwright import` end to end on a
synthetic package (tests/capture_kit.py): the room validates, the mesh lines up with the outline, and every photo
camera sees a world point where the photo's own intrinsics put it."""

import json
import math
import sys
import zipfile
from pathlib import Path

import capture_kit as ck
import numpy as np
import package_import as pi
import pytest
import roomplan_kit as sk
import validate_room
from conftest import REPO
from jsonschema import Draft202012Validator

import roomframe

sys.path.insert(0, str(REPO))
from roomwright import cli


def schema(name):
    return Draft202012Validator(json.loads((REPO / "schema" / f"{name}.schema.json").read_text()))


@pytest.fixture
def home(tmp_path):
    (tmp_path / "home/rooms").mkdir(parents=True)
    return tmp_path / "home"


@pytest.fixture
def package(tmp_path):
    return ck.make_package(tmp_path / "sample-den")


def imported(package, home, **kw):
    s = pi.import_package(package, home / "rooms", **kw)
    return s, Path(s["room"]), json.loads((Path(s["room"]) / "room.json").read_text())


# ---------- the schemas ----------

def test_every_schema_is_a_valid_schema():
    for f in sorted((REPO / "schema").glob("*.schema.json")):
        Draft202012Validator.check_schema(json.loads(f.read_text()))


def test_sample_package_files_match_their_schemas(package):
    for name, rel in (("capture-package", "package.json"), ("capture-brief", "brief.json"), ("capture-frames", "photos/frames.json")):
        errors = list(schema(name).iter_errors(json.loads((package / rel).read_text())))
        assert not errors, (rel, [e.message for e in errors])


@pytest.mark.parametrize("name,doc", [
    ("capture-package", {"format": "something-else", "version": 1}),
    ("capture-package", {"format": "roomwright-capture"}),
    ("capture-package", {"format": "roomwright-capture", "version": 1, "kind": "robot"}),
    ("capture-brief", {"goals": "not a list"}),
    ("capture-frames", {"frames": [{"file": "../escape.jpg"}]}),
    ("capture-frames", {"frames": [{"file": "a.jpg", "transform": [1, 2, 3]}]}),
])
def test_schemas_reject_bad_files(name, doc):
    assert list(schema(name).iter_errors(doc))


# ---------- end to end ----------

def test_import_a_zip_makes_a_valid_room(package, home, tmp_path):
    s, room_dir, room = imported(ck.zip_package(package, tmp_path), home)
    assert s["kind"] == "room" and s["folder"] == "sample-den" and not s["errors"], s
    rep = validate_room.Report()
    validate_room.check_room(room_dir, rep)
    assert not rep.errors, rep.errors
    lay = json.loads((room_dir / "layouts/as-scanned.json").read_text())
    assert sorted(i["type"] for i in lay["items"]) == ["armchair", "coffee_table", "desk", "desk_chair", "sofa"]
    assert abs(abs(sk.roomplan.poly_area(np.array(room["outline"]))) - 20.0) < 0.05
    assert sorted(room["cameras"]) == ["photo-01", "photo-02", "photo-03", "photo-04"]
    for f in ("scan/scan_raw.glb", "scan/scan_aligned.glb", "scan/alignment.json", "capture/package.json", "capture/roomplan.json",
              "capture/frames.json", "capture/brief.json", "capture/START_HERE.md", "photos/originals/kf_000.jpg"):
        assert (room_dir / f).is_file(), f
    assert room["name"] == "Sample Den" and "warm and simple" in room["style"]["summary"]


def test_the_mesh_lines_up_with_the_room(package, home):
    """scan_aligned.glb minus alignedOrigin is the room frame (as roomframe.scan_mesh reads it): every wall vertex lies
    on the outline, the floor at z = 0; room.json `scan` maps the raw mesh to the same place (as the editor does)."""
    _s, room_dir, room = imported(package, home)
    ox, oy = room["scan"]["alignedOrigin"]
    v = pi.glb_vertices((room_dir / "scan/scan_aligned.glb").read_bytes())
    p = np.c_[v[:, 0] - ox, -v[:, 2] - oy, v[:, 1]]
    walls = p[: 6 * len(room["outline"])]  # capture_kit writes the walls first
    assert max(sk.outline_dist(q[:2], room["outline"]) for q in walls) < 0.005
    assert abs(p[:, 2].min()) < 0.005 and abs(p[:, 2].max() - room["wallHeight"]) < 0.01
    rf = pi.RoomFrame.from_scan(room["scan"])
    raw = pi.glb_vertices((room_dir / "scan/scan_raw.glb").read_bytes())
    assert np.abs(raw @ rf.M.T + rf.t - p).max() < 1e-4
    al = json.loads((room_dir / "scan/alignment.json").read_text())
    assert al["rotationYDeg"] == room["scan"]["rotationYDeg"]
    assert np.allclose(np.array(al["translate"]) + [-ox, 0, oy], room["scan"]["position"], atol=1e-3)


def _engine_pixel(cam, world_room, w, h):
    """Where the engine's camera (eye, target, lens, roll; 36 mm across the long side) sees a room point."""
    r, u, b = (np.array(x) for x in roomframe.camera_axes(cam["eye"], cam["target"], cam.get("roll", 0.0)))
    d = np.asarray(world_room) - np.array(cam["eye"])
    f = cam["lens"] / roomframe.SENSOR * max(w, h)
    return np.array([w / 2 + f * (d @ r) / (d @ -b), h / 2 - f * (d @ u) / (d @ -b)])


def test_photo_cameras_see_what_the_photo_sees(package, home):
    """For each posed photo, project scene points with ARKit's pose and intrinsics, then with the engine camera the
    import wrote (same convention as photo_match.py): they land on the same pixel, portrait and rolled shots included."""
    _s, _room_dir, room = imported(package, home)
    rf = pi.RoomFrame.from_scan(room["scan"])
    frames = json.loads((package / "photos/frames.json").read_text())["frames"]
    world = ck._world()
    for k, f in enumerate(frames):
        cam = room["cameras"][f"photo-{k + 1:02d}"]
        T = np.array(f["transform"]).reshape(4, 4).T
        K = np.array(f["intrinsics"]).reshape(3, 3).T
        for pt in ((2.5, 2.0, 0.4), (4.9, 3.9, 2.5), (0.1, 3.0, 1.0), (2.0, 0.1, 2.0)):
            P = world(*pt)
            pc = np.linalg.inv(T) @ np.r_[P, 1.0]
            if pc[2] > -0.2:
                continue  # behind this camera
            arkit = np.array([K[0, 2] + K[0, 0] * pc[0] / -pc[2], K[1, 2] - K[1, 1] * pc[1] / -pc[2]])
            eng = _engine_pixel(cam, rf.point(P), f["width"], f["height"])
            assert np.linalg.norm(arkit - eng) < 0.5, (f["file"], pt, arkit, eng)
    assert room["cameras"]["photo-01"]["photo"] == "photos/originals/kf_000.jpg"


def test_photos_carry_the_exif_the_engine_reads(package, home):
    _s, room_dir, room = imported(package, home)
    cam = room["cameras"]["photo-01"]
    photo = room_dir / cam["photo"]
    f35 = roomframe.photo_f35(photo)
    assert f35 and abs(roomframe.lens_from_f35(f35, ck.W, ck.H) - cam["lens"]) < 0.8
    from PIL import Image

    with Image.open(photo) as im:  # the pixels are the package's own (no re-encoding)
        sub = im.getexif().get_ifd(0x8769)
        assert sub.get(0x8827) == 400 and abs(float(sub.get(0x829A)) - 1 / 60) < 1e-6
    src = (package / "photos/kf_000.jpg").read_bytes()
    assert photo.read_bytes().endswith(src[src.index(b"\xff\xdb"):])


def test_brief_goes_into_the_readme_as_data(package, home):
    _s, room_dir, _room = imported(package, home)
    text = (room_dir / "README.md").read_text()
    assert "- more open" in text and "> We have a dog." in text and "a radiator under the window" in text
    assert "better evening light" in text and "not chosen by the person" in text
    assert "## Style for this room" in text  # the template's questions follow


def test_design_package_has_no_ai_suggestions(tmp_path, home):
    pkg = ck.make_package(tmp_path / "den-design", kind="design")
    brief = json.loads((pkg / "brief.json").read_text())
    (pkg / "brief.json").write_text(json.dumps({**brief, "suggestedGoals": ["should not show"]}))
    s, room_dir, _room = imported(pkg, home)
    assert s["kind"] == "room" and s["packageKind"] == "design" and not s["errors"]
    assert "should not show" not in (room_dir / "README.md").read_text()
    assert not (room_dir / "capture/START_HERE.md").exists()


@pytest.mark.parametrize("roomplan", ["partial", "missing"])
def test_a_scan_that_is_not_a_room_imports_mesh_only(tmp_path, home, roomplan):
    doc = sk.base_doc()
    doc["walls"], doc["floors"] = doc["walls"][:2], []
    pkg = ck.make_package(tmp_path / "half", roomplan=doc if roomplan == "partial" else False)
    s, room_dir, room = imported(pkg, home)
    assert s["kind"] == "mesh-only" and not s["errors"], s
    assert ("partial" in s["failed"]) if roomplan == "partial" else ("no RoomPlan" in s["failed"])
    assert (room_dir / "scan/scan_raw.glb").is_file() and not (room_dir / "scan/scan_aligned.glb").exists()
    template = json.loads((REPO / "rooms/_template/room.json").read_text())
    assert room["outline"] == template["outline"] and not room["cameras"]  # new-room seeds it; cameras come after
    assert len(list((room_dir / "photos/originals").glob("*.jpg"))) == 4
    assert any("new-room sample-den" in step for step in pi.next_steps(s, "x.zip"))
    assert "didn't become a room" in (room_dir / "README.md").read_text()


def test_no_mesh_and_no_room_still_keeps_the_photos_and_brief(tmp_path, home):
    pkg = ck.make_package(tmp_path / "bare", roomplan=False, mesh=False)
    s, room_dir, _room = imported(pkg, home)
    assert s["kind"] == "photos-only" and not s["errors"]
    assert "- more open" in (room_dir / "README.md").read_text()


def test_room_without_a_mesh_has_no_scan_block(tmp_path, home):
    pkg = ck.make_package(tmp_path / "nomesh", mesh=False)
    s, _room_dir, room = imported(pkg, home)
    assert s["kind"] == "room" and not s["scan"] and "scan" not in room and len(room["cameras"]) == 4


def test_cameras_only_redoes_the_photo_cameras(package, home):
    _s, room_dir, room = imported(package, home)
    before = room["cameras"]
    room["cameras"] = {"keep-me": before["photo-01"]}
    (room_dir / "room.json").write_text(json.dumps(room))
    s, _d, after = imported(package, home, name="sample-den", cameras_only=True)
    assert s["cameras"] == 4 and set(after["cameras"]) == {"keep-me", *before}
    for k, v in before.items():
        assert np.allclose(after["cameras"][k]["eye"], v["eye"], atol=1e-3) and abs(after["cameras"][k]["lens"] - v["lens"]) < 1e-3


def test_an_existing_room_is_never_overwritten(package, home):
    imported(package, home)
    with pytest.raises(pi.BadPackage, match="already exists"):
        imported(package, home)
    _s, room_dir, _room = imported(package, home, name="den-two")
    assert room_dir.name == "den-two"


# ---------- refusing bad packages ----------

def _zip(tmp_path, entries, name="bad.roomwright.zip"):
    out = tmp_path / name
    with zipfile.ZipFile(out, "w") as z:
        for n, data in entries:
            z.writestr(n, data)
    return out


MANIFEST = json.dumps({"format": "roomwright-capture", "version": 1})


@pytest.mark.parametrize("entry", ["../evil.txt", "pkg/../../evil.txt", "/etc/evil", "C:/evil.txt", "pkg\\..\\evil.txt"])
def test_zip_paths_that_escape_are_refused(tmp_path, home, entry):
    z = _zip(tmp_path, [("pkg/package.json", MANIFEST), (entry, "x")])
    with pytest.raises(pi.BadPackage, match="unsafe path"):
        pi.import_package(z, home / "rooms")
    assert not (tmp_path / "evil.txt").exists() and not list((home / "rooms").iterdir())


def test_zip_links_are_refused(tmp_path, home):
    link = zipfile.ZipInfo("pkg/capture/mesh.glb")
    link.external_attr = (0o120777 << 16)  # a symlink
    z = _zip(tmp_path, [("pkg/package.json", MANIFEST), (link, "/etc/passwd")])
    with pytest.raises(pi.BadPackage, match="links"):
        pi.import_package(z, home / "rooms")


def test_zip_size_limit(package, home, tmp_path):
    z = ck.zip_package(package, tmp_path)
    with pytest.raises(pi.BadPackage, match="more than"):
        pi.import_package(z, home / "rooms", max_mb=0)


@pytest.mark.parametrize("manifest,match", [
    ({"format": "roomwright-capture", "version": 2}, "version 2"),
    ({"format": "something-else", "version": 1}, "format"),
    ({"format": "roomwright-capture", "version": "1"}, "whole number"),
])
def test_manifest_checks(tmp_path, home, manifest, match):
    z = _zip(tmp_path, [("pkg/package.json", json.dumps(manifest))])
    with pytest.raises(pi.BadPackage, match=match):
        pi.import_package(z, home / "rooms")


def test_not_a_zip_and_no_manifest(tmp_path, home):
    (tmp_path / "x.roomwright.zip").write_text("hello")
    with pytest.raises(pi.BadPackage, match="isn't a zip"):
        pi.import_package(tmp_path / "x.roomwright.zip", home / "rooms")
    with pytest.raises(pi.BadPackage, match=r"no package\.json"):
        pi.import_package(_zip(tmp_path, [("pkg/readme.txt", "x")]), home / "rooms")


def test_frames_naming_files_outside_photos_are_left_out(package, home):
    fr = json.loads((package / "photos/frames.json").read_text())
    fr["frames"][0]["file"] = "../package.json"
    (package / "photos/frames.json").write_text(json.dumps(fr))
    s, _room_dir, room = imported(package, home)
    assert len(room["cameras"]) == 3  # kf_000.jpg still comes in, as a photo without a pose (no camera)
    assert any("../package.json" in w for w in s["warnings"])


def test_a_mesh_in_another_world_space_is_flagged(tmp_path, home):
    pkg = ck.make_package(tmp_path / "shifted")
    raw = (pkg / "capture/mesh.glb").read_bytes()
    (pkg / "capture/mesh.glb").write_bytes(pi.transform_glb(raw, np.eye(3), [40.0, 0.0, 0.0]))
    s, _room_dir, _room = imported(pkg, home)
    assert any("same world space" in w for w in s["warnings"])


# ---------- the CLI ----------

def test_roomwright_import_runs_the_tool_from_the_household(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(cli, "run_tool", lambda p, args: calls.append((p, args)) or 0)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["import", "x.roomwright.zip"])  # no rooms/ here
    (tmp_path / "rooms").mkdir()
    assert cli.main(["import", "x.roomwright.zip", "--name", "den"]) == 0
    p, args = calls[0]
    assert p.name == "package_import.py" and args[:3] == ["x.roomwright.zip", "--name", "den"]
    assert args[-2:] == ["--rooms-dir", str(tmp_path / "rooms")]


def test_start_here_template_is_agent_neutral():
    text = (REPO / "shared/START_HERE.template.md").read_text()
    assert "roomwright import" in text and "uv tool install" in text and "Quick" in text and "Standard" in text
    assert "Claude Code" in text and "Codex" in text and len(text) < 5000


def test_import_cleans_up_after_a_failure(package, home, monkeypatch):
    monkeypatch.setattr(pi, "keep_package_files", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        imported(package, home)
    assert not (home / "rooms/sample-den").exists()


def test_frame_round_trip():
    """RoomFrame.from_source and from_scan agree, at any heading."""
    for heading in (0, 30, 137, 271):
        doc, _w = sk.scan(sk.BASE_ROOM, sk.BASE_LAYOUT, heading=heading)
        room, _lay, _n = sk.roomplan.convert(doc, "x")
        a = pi.RoomFrame.from_source(room["source"])
        R, t = a.gltf()
        scan = {"rotationYDeg": a.rotation_y_deg(), "position": t.tolist()}
        b = pi.RoomFrame.from_scan(scan)
        assert np.allclose(a.M, b.M, atol=1e-9) and np.allclose(a.t, b.t, atol=1e-9)
        assert math.isclose(math.cos(math.radians(scan["rotationYDeg"])), R[0, 0], abs_tol=1e-9)


def test_package_doc_is_shipped():
    assert (REPO / "docs/PACKAGE.md").is_file() and "roomwright import" in (REPO / "docs/PACKAGE.md").read_text()


# ---------- open-plan areas and outdoor spaces ----------

def _check_layout(room_dir):
    import shutil
    import subprocess

    if not shutil.which("node"):
        pytest.skip("node not installed")
    r = subprocess.run(["node", str(REPO / "tools/check_layout.mjs"), "layouts/as-scanned.json"], cwd=room_dir,
                       capture_output=True, text=True, check=False)
    return r.returncode, r.stdout + r.stderr


def test_open_plan_area_imports_with_open_sides(tmp_path, home):
    """Two scanned walls, two open sides: the walls stay (with their door and window), each open side is a wide
    cased opening up to the scanned ceiling; the room validates and its layout checks clean."""
    pkg = ck.make_package(tmp_path / "eating", space="open", name="Eating area")
    s, room_dir, room = imported(pkg, home)
    assert s["kind"] == "room" and s["space"] == "open" and not s["errors"], s
    opens = [d for d in room["doors"] if d["id"].startswith("open-")]
    assert len(opens) == 2 and all(d["style"] == "opening" and d.get("beyond", True) for d in opens)
    assert sum(math.dist(d["a"], d["b"]) for d in opens) > 8.5  # the east and north sides, less a short return at the corners
    assert all(abs(d["height"] - (room["ceiling"]["top"] - 0.02)) < 1e-6 for d in opens)
    assert not room["ceiling"].get("open") and abs(room["ceiling"]["top"] - 2.6) < 0.02
    assert len(room["windows"]) == 1 and len(room["doors"]) == 3 and "perimeter" not in room
    code, out = _check_layout(room_dir)
    assert code == 0 and "clean" in out, out
    text = (room_dir / "README.md").read_text()
    assert "- Space: open, an open-plan area" in text and "open sides" in text.lower()
    assert room["source"]["space"] == "open"


def test_outdoor_patio_imports_open_to_the_sky(tmp_path, home):
    """No walls, a floor and furniture: every side is an open perimeter edge, no ceiling, a clear sky with a note to
    set the site and time; the room validates and its layout checks clean."""
    pkg = ck.make_package(tmp_path / "patio", space="outdoor", name="Patio")
    s, room_dir, room = imported(pkg, home)
    assert s["kind"] == "room" and s["space"] == "outdoor" and not s["errors"], s
    assert room["ceiling"]["open"] is True and not room["doors"] and not room["windows"]
    assert [p["kind"] for p in room["perimeter"]] == ["open"] * 4
    assert room["daylight"]["sky"] == "clear" and "site" in room["daylight"]["note"]
    assert room["lights"]["recessed"] == [] and set(room["scenes"]) == {"day"}
    lay = json.loads((room_dir / "layouts/as-scanned.json").read_text())
    assert sorted(i["type"] for i in lay["items"]) == ["dining_chair", "dining_chair", "dining_table", "sofa"]
    code, out = _check_layout(room_dir)
    assert code == 0 and "clean" in out, out
    assert "- Space: outdoor" in (room_dir / "README.md").read_text()
    assert any("site" in step for step in pi.next_steps(s, "x.zip"))


def test_space_from_the_brief_and_unknown_spaces(tmp_path, home):
    pkg = ck.make_package(tmp_path / "terrace", roomplan=sk.patio_doc(), name="Terrace")
    (pkg / "brief.json").write_text(json.dumps({**ck.BRIEF, "space": "outdoor"}))
    s, _d, room = imported(pkg, home)
    assert s["space"] == "outdoor" and room["ceiling"]["open"]
    pkg2 = ck.make_package(tmp_path / "odd", name="Odd")
    m = json.loads((pkg2 / "package.json").read_text())
    (pkg2 / "package.json").write_text(json.dumps({**m, "space": "garage"}))
    s2, _d, _r = imported(pkg2, home)
    assert s2["space"] == "room" and any("garage" in w for w in s2["warnings"])


@pytest.mark.parametrize("source", ["boundary", "mesh"])
def test_open_space_edge_without_a_roomplan_floor(tmp_path, home, source):
    """No RoomPlan floor: the edge comes from capture.boundary, else from a hull of the mesh near the floor."""
    doc = sk.patio_doc(floor_polygon=False)
    world = ck._world()
    boundary = {"floor": [world(x, y).tolist() for x, y in sk.PATIO_ROOM["outline"]]} if source == "boundary" else None
    pkg = ck.make_package(tmp_path / "yard", space="outdoor", roomplan=doc, boundary=boundary, name="Yard")
    s, _room_dir, room = imported(pkg, home)
    assert s["kind"] == "room" and not s["errors"], s
    assert abs(abs(sk.roomplan.poly_area(np.array(room["outline"]))) - 20.0) < 0.3, room["outline"]
    assert f"edge from the {source}" in " ".join(room["source"]["diagnostics"])
    assert (source == "mesh") == any("traced around the scanned floor" in n for n in s["notes"])


def test_boundary_open_sides_override_walls():
    """A stretch the app marks open stays open even where RoomPlan saw a wall."""
    world = ck._world()
    bnd = {"open": [[world(5.0, 0.0).tolist(), world(5.0, 4.0).tolist()]]}
    room, _lay, _n = sk.roomplan.convert(sk.open_doc(walls=(0, 1, 3)), "x", space="open", boundary=bnd)
    opens = [d for d in room["doors"] if d["id"].startswith("open-")]
    assert len(opens) == 2, opens  # east (forced) and north (unscanned)


def test_open_space_without_floor_boundary_or_mesh_is_refused():
    with pytest.raises(sk.roomplan.ScanError) as e:
        sk.roomplan.convert(sk.patio_doc(floor_polygon=False), "x", space="outdoor")
    assert e.value.reason == "no_floor" and "floor" in str(e.value)


def test_boundary_as_a_file_with_polygon_key(tmp_path):
    """The app writes the edge to capture/boundary.json with `polygon`; package.json names the file."""
    (tmp_path / "capture").mkdir()
    pts = [[0, 0, 0], [4, 0, 0], [4, 0, -3], [0, 0, -3]]
    (tmp_path / "capture/boundary.json").write_text(json.dumps({"polygon": pts, "space": "world"}))
    b, w = pi.read_boundary(tmp_path, "capture/boundary.json")
    assert b["floor"] == pts and not w
    assert pi.read_boundary(tmp_path, "capture/missing.json")[0] is None
    assert pi.read_boundary(tmp_path, {"floor": pts})[0]["floor"] == pts
