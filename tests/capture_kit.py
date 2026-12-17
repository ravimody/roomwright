"""A synthetic room capture package (docs/PACKAGE.md) for the import tests: no real home in it.

`make_package(folder)` writes the plain sample room of roomplan_kit as a capture app would: a RoomPlan JSON, a mesh
(walls, floor, ceiling and the furniture as boxes, in the same ARKit world), a few posed photos, a brief and the
manifest. `zip_package` packs it as `<slug>.roomwright.zip` with one top folder.
"""
import io
import json
import math
import shutil
import struct
import zipfile
from pathlib import Path

import numpy as np
import roomplan_kit as sk

REPO = Path(__file__).resolve().parent.parent
HEADING = 30.0
W, H = 160, 120  # photo size (landscape); one photo is saved portrait


def _world(heading=HEADING, seed=3):
    """roomplan_kit.scan's world map for this heading and seed, with heights: plan (x, y) + z -> ARKit world."""
    _doc, world = sk.scan(sk.BASE_ROOM, sk.BASE_LAYOUT, heading=heading, seed=seed)
    return lambda x, y, z=0.0: world((x, y)) + np.array([0.0, z, 0.0])


def _quad(a, b, c, d):
    return [a, b, c, a, c, d]


def mesh_triangles(world, room=sk.BASE_ROOM, layout=sk.BASE_LAYOUT, walls=None, ceiling=True):
    """The room's surfaces as triangles (world points): walls (those on the outline edges in `walls`, default all),
    floor, ceiling (unless `ceiling` is False), and each item as a box."""
    tri = []
    out, h = room["outline"], room["wallHeight"]
    for i in range(len(out)):
        if walls is not None and i not in walls:
            continue
        (ax, ay), (bx, by) = out[i], out[(i + 1) % len(out)]
        tri += _quad(world(ax, ay, 0), world(bx, by, 0), world(bx, by, h), world(ax, ay, h))
    xs, ys = [p[0] for p in out], [p[1] for p in out]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    tri += _quad(world(x0, y0), world(x1, y0), world(x1, y1), world(x0, y1))
    if ceiling:
        tri += _quad(world(x0, y0, h), world(x0, y1, h), world(x1, y1, h), world(x1, y0, h))
    for it in layout["items"]:
        e = {**sk.CAT[it["type"]], **it}
        r = math.radians(e.get("rot", 0))
        ex, ez = np.array([math.cos(r), math.sin(r)]), np.array([math.sin(r), -math.cos(r)])
        c = np.array([e["x"], e["y"]])
        corners = [c + ex * sx * e["w"] / 2 + ez * sz * e["d"] / 2 for sx, sz in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        z0, z1 = e.get("z", 0.0), e.get("z", 0.0) + e["h"]
        for k in range(4):
            p, q = corners[k], corners[(k + 1) % 4]
            tri += _quad(world(*p, z0), world(*q, z0), world(*q, z1), world(*p, z1))
        tri += _quad(*(world(*p, z1) for p in corners))
    return np.array(tri, dtype=np.float32)


def write_glb(path, verts):
    """A minimal glTF 2.0 binary: one mesh, POSITION and indices, no node transforms."""
    idx = np.arange(len(verts), dtype=np.uint32)
    body = verts.tobytes() + idx.tobytes()
    doc = {"asset": {"version": "2.0", "generator": "tests/capture_kit.py"}, "scene": 0, "scenes": [{"nodes": [0]}],
           "nodes": [{"mesh": 0}], "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
           "buffers": [{"byteLength": len(body)}],
           "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": verts.nbytes, "target": 34962},
                           {"buffer": 0, "byteOffset": verts.nbytes, "byteLength": idx.nbytes, "target": 34963}],
           "accessors": [{"bufferView": 0, "componentType": 5126, "count": len(verts), "type": "VEC3",
                          "min": verts.min(axis=0).tolist(), "max": verts.max(axis=0).tolist()},
                         {"bufferView": 1, "componentType": 5125, "count": len(idx), "type": "SCALAR"}]}
    j = json.dumps(doc).encode()
    j += b" " * (-len(j) % 4)
    body += b"\0" * (-len(body) % 4)
    Path(path).write_bytes(struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(j) + 8 + len(body)) + struct.pack("<II", len(j), 0x4E4F534A)
                           + j + struct.pack("<II", len(body), 0x004E4942) + body)


def pose(world, eye, target, roll_deg=0.0):
    """ARKit camera-to-world (4x4) for a camera at plan `eye` (x, y, z) looking at `target`, turned `roll_deg` about
    its view axis (positive = the image turns clockwise as you look through it)."""
    e, t = world(*eye), world(*target)
    fwd = (t - e) / np.linalg.norm(t - e)
    right = np.cross(fwd, [0.0, 1.0, 0.0])
    right /= np.linalg.norm(right)
    up = np.cross(right, fwd)
    a = math.radians(roll_deg)
    right, up = math.cos(a) * right - math.sin(a) * up, math.sin(a) * right + math.cos(a) * up
    T = np.eye(4)
    T[:3, 0], T[:3, 1], T[:3, 2], T[:3, 3] = right, up, -fwd, e
    return T


def jpeg(w, h, seed=0):
    from PIL import Image

    rng = np.random.default_rng(seed)
    img = Image.fromarray((rng.random((h, w, 3)) * 255).astype(np.uint8))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


SHOTS = [  # (eye, target, roll, portrait, kind)
    ((0.6, 0.6, 1.5), (4.0, 3.2, 1.0), 0.0, False, "keyframe"),
    ((4.4, 0.5, 1.6), (1.0, 3.5, 0.9), 4.0, False, "keyframe"),
    ((2.5, 3.6, 1.4), (2.6, 1.0, 0.6), -3.0, True, "keyframe"),
    ((1.0, 2.0, 1.2), (4.0, 2.0, 1.2), 0.0, False, "added"),
]


def frames(world):
    out = []
    for k, (eye, target, roll, portrait, kind) in enumerate(SHOTS):
        w, h = (H, W) if portrait else (W, H)
        f = 0.8 * max(w, h)
        out.append({"file": f"{'kf' if kind == 'keyframe' else 'added'}_{k:03d}.jpg", "timestamp": 2.0 + 3 * k, "width": w,
                    "height": h, "transform": pose(world, eye, target, roll).T.reshape(-1).tolist(),
                    "intrinsics": [f, 0, 0, 0, f, 0, w / 2, h / 2, 1], "lightKelvin": 3200, "lightIntensity": 800,
                    "kind": kind, **({"exposureDuration": 1 / 60, "iso": 400, "fNumber": 1.8} if k == 0 else {})})
    return out


BRIEF = {"roomType": "living room", "roomTypeGuess": {"value": "living room", "confidence": 0.8},
         "goals": ["more open", "a reading corner"], "suggestedGoals": ["better evening light"],
         "notes": "The sofa is new; the desk can go.\nWe have a dog.", "style": "warm and simple", "missed": "a radiator under the window"}


SPACES = {  # space -> (RoomPlan doc maker, room, layout, walls in the mesh, ceiling in the mesh)
    "room": (sk.base_doc, sk.BASE_ROOM, sk.BASE_LAYOUT, None, True),
    "open": (sk.open_doc, sk.OPEN_ROOM, sk.OPEN_LAYOUT, sk.OPEN_WALLS, True),
    "outdoor": (sk.patio_doc, sk.PATIO_ROOM, sk.PATIO_LAYOUT, (), False),
}


def make_package(folder, kind="ai", roomplan=None, mesh=True, photos=True, name="Sample Den", version=1, space=None,
                 boundary=None):
    """Write a package into `folder` (created); returns the folder. `space` (open, outdoor) writes that kind of
    space: an open-plan eating area or a patio (roomplan_kit), with `space` in package.json."""
    folder = Path(folder)
    (folder / "capture").mkdir(parents=True)
    world = _world()
    make_doc, room, layout, walls, ceiling = SPACES[space or "room"]
    doc = roomplan if roomplan is not None else make_doc()
    if doc is not False:
        (folder / "capture/roomplan.json").write_text(json.dumps(doc))
    if mesh:
        write_glb(folder / "capture/mesh.glb", mesh_triangles(world, room, layout, walls, ceiling))
    if photos:
        (folder / "photos").mkdir()
        fr = frames(world)
        for k, f in enumerate(fr):
            (folder / "photos" / f["file"]).write_bytes(jpeg(f["width"], f["height"], k))
        (folder / "photos/frames.json").write_text(json.dumps({"frames": fr}))
    brief = dict(BRIEF)
    if kind == "design":
        brief.pop("roomTypeGuess")
        brief.pop("suggestedGoals")
    (folder / "brief.json").write_text(json.dumps(brief))
    manifest = {"format": "roomwright-capture", "version": version, "kind": kind, "name": name, "created": "2026-12-13T18:04:00Z",
                "units": "metres", "app": {"name": "Test Capture", "version": "1.0 (1)"},
                "device": {"model": "iPhone", "lidar": True, "os": "iOS 27.2"},
                "capture": {"roomplan": "capture/roomplan.json", **({"mesh": "capture/mesh.glb"} if mesh else {}),
                            **({"boundary": boundary} if boundary else {})},
                **({"space": space} if space else {}),
                "photos": "photos/frames.json",
                "summary": {"area_m2": 20.0, "ceiling_m": 2.6, "walls": 4, "doors": 2, "windows": 2, "openings": 0, "objects": 5,
                            "missed": []}}
    (folder / "package.json").write_text(json.dumps(manifest, indent=2))
    (folder / "README.md").write_text(f"# {name}\n\nA synthetic test room.\n")
    if kind == "ai":
        shutil.copyfile(REPO / "shared/START_HERE.template.md", folder / "START_HERE.md")
    return folder


def zip_package(folder, dest_dir) -> Path:
    """`<slug>.roomwright.zip` with the package under one top folder `<slug>/`."""
    folder = Path(folder)
    out = Path(dest_dir) / f"{folder.name}.roomwright.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                z.write(p, f"{folder.name}/{p.relative_to(folder).as_posix()}")
    return out
