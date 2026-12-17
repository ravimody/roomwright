# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "jsonschema>=4.18", "pillow"]
# ///
"""Import a room capture package (docs/PACKAGE.md: a `.roomwright.zip` or its folder) as a new room.

Usage (from the household folder, the one holding rooms/; `roomwright import` runs this):
  uv run tools/package_import.py <package.roomwright.zip | folder> [--name NAME] [--rooms-dir rooms]
  uv run tools/package_import.py <package> --name NAME --cameras-only    (redo the photo cameras of an imported room)

What it does:
  1. checks package.json (format, version; a newer major version is refused) and unpacks the zip safely (no paths
     outside the package, no links, at most --max-mb unpacked);
  2. creates rooms/<name>/ from the template and converts capture/roomplan.json (roomplan_import.py) into room.json
     and layouts/as-scanned.json;
  3. puts capture/mesh.glb in scan/scan_raw.glb, with scan/scan_aligned.glb and scan/alignment.json in the room frame,
     so geometry_check, ceiling_compare and the other scan tools line up;
  4. copies the photos to photos/originals/ and makes each posed photo a camera `photo-NN` (eye, target, lens, roll,
     photo) in room.json, so photo_compare, color_match and light_match work at once;
  5. writes brief.json (goals, notes, style, what the scan missed) into the room's README and keeps the package's own
     files in capture/;
  6. validates the room and prints a summary and the next steps.

Open-plan areas and outdoor spaces (`space`: "open" or "outdoor" in package.json or brief.json) are imported as
spaces with open sides: the edge comes from RoomPlan's floor, else `capture.boundary`, else the mesh near the floor;
scanned walls stay walls. Outdoors the ceiling is open and the sky clear.

A capture that can't become a room (no RoomPlan file, or no closed outline) still imports as a mesh-only room: the
mesh is in scan/scan_raw.glb, and the printed steps map it (`roomwright new-room`) and then place the photo cameras
(`--cameras-only`). Without a mesh either, the room is measured by hand (COOKBOOK, "Without a scan").
--cameras-only recomputes the cameras from room.json `scan` (rotationYDeg, position), so run it again after moving
the room's origin.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import stat
import struct
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roomplan_import
import validate_room

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "rooms/_template"
SCHEMA = REPO / "schema"
FORMAT, VERSION = "roomwright-capture", 1
MAX_FILES = 5000
MAX_MB = 2048  # unpacked; a long LiDAR mesh plus a few dozen photos is a few hundred MB
MAX_JSON = 64 << 20  # bytes: a RoomPlan file is well under 1 MB, frames.json a few hundred KB
MAX_TEXT = 4000  # characters kept of each free-text field in brief.json
SENSOR = 36.0  # the engine's sensor width across the long side (roomframe.SENSOR)
NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class BadPackage(ValueError):
    """A package that can't be imported; str(e) says why."""


# ---------------------------------------------------------------- reading a package safely

def safe_name(name: str) -> str | None:
    """A zip entry's path relative to the package, or None when it could escape the folder."""
    if not isinstance(name, str) or "\\" in name or name.startswith("/") or "\0" in name:
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or re.match(r"^[A-Za-z]:", parts[0]):
        return None
    return "/".join(parts)


def unpack(zip_path: Path, dest: Path, max_bytes: int) -> Path:
    """Extract the package into the empty folder `dest`. Refuses entries that would escape it, links and other special
    files, more than MAX_FILES entries and more than `max_bytes` unpacked (counted as written, not trusted from the
    headers). Returns the package folder (the one holding package.json)."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise BadPackage(f"{zip_path} isn't a zip file ({e})") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise BadPackage(f"too many files in the package (more than {MAX_FILES})")
        root = dest.resolve()
        written = 0
        for info in infos:
            mode = info.external_attr >> 16
            if mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise BadPackage(f"{info.filename!r}: links and special files aren't allowed in a package")
            rel = safe_name(info.filename)
            if rel is None:
                raise BadPackage(f"{info.filename!r}: unsafe path in the package")
            if info.is_dir() or rel.split("/")[-1] in (".DS_Store",) or rel.startswith("__MACOSX/"):
                continue
            out = (dest / rel).resolve()
            if root not in out.parents:
                raise BadPackage(f"{info.filename!r}: unsafe path in the package")
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(out, "wb") as dst:
                    while chunk := src.read(1 << 20):
                        written += len(chunk)
                        if written > max_bytes:
                            raise BadPackage(f"the package unpacks to more than {max_bytes >> 20} MB (--max-mb)")
                        dst.write(chunk)
            except OSError as err:  # e.g. both `a` and `a/b` in the zip
                raise BadPackage(f"{info.filename!r}: can't be unpacked ({err.strerror})") from err
    return package_root(dest)


def package_root(folder: Path) -> Path:
    """The folder holding package.json: `folder` itself, or its one top folder (`<slug>/`)."""
    if (folder / "package.json").is_file():
        return folder
    subs = [p for p in folder.iterdir() if p.is_dir() and not p.name.startswith((".", "__MACOSX"))]
    if len(subs) == 1 and (subs[0] / "package.json").is_file():
        return subs[0]
    raise BadPackage("no package.json at the top of the package (or in its one top folder)")


def inside(root: Path, rel) -> Path | None:
    """A file the package names, if it is a regular file (not a link) inside the package."""
    if safe_name(rel) is None:
        return None
    p = Path(root) / rel
    try:
        if p.is_symlink() or not p.is_file() or Path(root).resolve() not in p.resolve().parents:
            return None
    except OSError:
        return None
    return p


def read_json(path: Path | None, what: str):
    if path is None:
        return None
    if path.stat().st_size > MAX_JSON:
        raise BadPackage(f"{what} is larger than {MAX_JSON >> 20} MB")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise BadPackage(f"{what} isn't valid JSON ({e})") from None


def schema_problems(data, name: str) -> list[str]:
    from jsonschema import Draft202012Validator

    v = Draft202012Validator(json.loads((SCHEMA / f"{name}.schema.json").read_text()))
    return [f"{'/'.join(map(str, e.path)) or '(top)'}: {e.message[:160]}" for e in v.iter_errors(data)]


def read_manifest(root: Path) -> tuple[dict, list[str]]:
    """package.json, checked: (manifest, warnings). A wrong format or a newer major version is refused."""
    m = read_json(inside(root, "package.json"), "package.json")
    if not isinstance(m, dict) or m.get("format") != FORMAT:
        raise BadPackage(f'package.json must say "format": "{FORMAT}"')
    v = m.get("version")
    if not isinstance(v, int) or isinstance(v, bool) or v < 1:
        raise BadPackage("package.json `version` must be a whole number (1 for this format)")
    if v > VERSION:
        raise BadPackage(f"this package is format version {v}; this engine reads version {VERSION}. Update roomwright "
                         "(`uv tool upgrade roomwright` or `pip install -U roomwright`) and import it again")
    warnings = [f"package.json {p}" for p in schema_problems(m, "capture-package")]
    if m.get("kind", "ai") not in ("ai", "design"):
        warnings.append(f"package.json kind {m.get('kind')!r} is unknown; read as \"ai\"")
    return m, warnings


def as_list(value) -> list:
    """A brief list field: a list as is, a lone string as one item, anything else (a number, null) as none."""
    if isinstance(value, list):
        return value
    return [value] if isinstance(value, str) else []


def clean_text(v, limit=MAX_TEXT) -> str:
    """Free text from the person, as data: control characters removed, length capped."""
    if not isinstance(v, str):
        return ""
    v = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", v).strip()
    return v[:limit] + ("…" if len(v) > limit else "")


def read_brief(root: Path, manifest: dict) -> tuple[dict, list[str]]:
    path = inside(root, manifest.get("brief") or "brief.json")
    if path is None:
        return {}, []
    b = read_json(path, "brief.json")
    if not isinstance(b, dict):
        return {}, ["brief.json isn't an object; left out"]
    return b, [f"brief.json {p}" for p in schema_problems(b, "capture-brief")]


SPACE_WORDS = {"room": "a room (closed by its walls)",
               "open": "an open-plan area: sides with no scanned wall are open to the rest of the home",
               "outdoor": "an outdoor space: open to the sky, sides with no scanned wall are open"}


def read_boundary(root: Path, value) -> tuple[dict | None, list[str]]:
    """`capture.boundary`: inline, or the path of a JSON file in the package. `polygon` is accepted for `floor`."""
    if value is None:
        return None, []
    if isinstance(value, str):
        path = inside(root, value)
        if path is None or not path.is_file():
            return None, [f"package.json names a boundary ({value}) that isn't in the package"]
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            return None, [f"{value}: not readable JSON ({e}); the edge comes from the scan instead"]
    if not isinstance(value, dict):
        return None, ["capture.boundary is neither an object nor a file path; ignored"]
    value = dict(value)
    if "floor" not in value and isinstance(value.get("polygon"), list):
        value["floor"] = value.pop("polygon")
    return value, []


def read_space(manifest: dict, brief: dict) -> tuple[str, list[str]]:
    """The kind of space: package.json `space`, else brief.json `space`, else "room"."""
    for where, v in (("package.json", manifest.get("space")), ("brief.json", brief.get("space"))):
        if v is None:
            continue
        if v in SPACE_WORDS:
            return v, []
        return "room", [f"{where} space {v!r} isn't room, open or outdoor; imported as a room"]
    return "room", []


def nums(v, n):
    if not isinstance(v, list) or len(v) != n:
        return None
    try:
        a = np.array([float(x) for x in v], dtype=float)
    except (TypeError, ValueError):
        return None
    return a if np.all(np.isfinite(a)) else None


def read_frames(root: Path, manifest: dict) -> tuple[list[dict], list[str]]:
    """Every photo frames.json lists whose file is in the package. A frame keeps its JSON and gains `_path`, and `_T`
    (4x4 camera-to-world) and `_K` (3x3) when its pose and intrinsics are usable."""
    rel = manifest.get("photos") or "photos/frames.json"
    path = inside(root, rel)
    if path is None:
        return [], ([] if not (root / "photos").is_dir() else [f"{rel} is missing: photos imported without cameras"])
    base = path.parent
    doc = read_json(path, rel)
    warnings = [f"{rel} {p}" for p in schema_problems(doc, "capture-frames")] if isinstance(doc, dict) else [f"{rel} isn't an object"]
    out, seen = [], set()
    for f in (doc.get("frames") if isinstance(doc, dict) else None) or []:
        if not isinstance(f, dict):
            continue
        p = inside(base, f.get("file")) if isinstance(f.get("file"), str) and "/" not in f["file"] else None
        if p is None or p.suffix.lower() not in (".jpg", ".jpeg") or p.name in seen:
            warnings.append(f"photo {f.get('file')!r}: missing, not a .jpg, or listed twice; left out")
            continue
        seen.add(p.name)
        g = {**f, "_path": p}
        t, k = nums(f.get("transform"), 16), nums(f.get("intrinsics"), 9)
        w, h = f.get("width"), f.get("height")
        sized = isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0
        if t is not None and k is not None and sized and k[0] > 0 and k[4] > 0:
            T = t.reshape(4, 4).T
            R = T[:3, :3]
            if np.allclose(R.T @ R, np.eye(3), atol=0.02) and np.linalg.det(R) > 0 and np.allclose(T[3], [0, 0, 0, 1], atol=1e-4):
                g["_T"], g["_K"] = T, k.reshape(3, 3).T
            else:
                warnings.append(f"photo {p.name}: its transform isn't a rotation plus a move; no camera")
        elif f.get("transform") is not None or f.get("kind", "keyframe") == "keyframe":
            warnings.append(f"photo {p.name}: no usable pose (transform, intrinsics, width, height); no camera")
        out.append(g)
    listed = {f["_path"].name for f in out}
    for p in sorted(base.glob("*.jp*g")):
        if p.name not in listed and not p.is_symlink():
            out.append({"file": p.name, "kind": "added", "_path": p})
    return out, warnings


# ---------------------------------------------------------------- frames: ARKit world -> room

class RoomFrame:
    """ARKit world (metres, y up) -> room frame (x plan east, y plan north, z up): room = M @ world + t."""

    def __init__(self, M, t):
        self.M, self.t = np.asarray(M, float), np.asarray(t, float)

    @classmethod
    def from_source(cls, src: dict) -> RoomFrame:
        """From roomplan_import's room.json `source`: plan = rot(-rotationDeg) @ [x, -z] - offset, z = y - floorY."""
        a = math.radians(float(src["rotationDeg"]))
        c, s = math.cos(a), math.sin(a)
        M = np.array([[c, 0.0, -s], [-s, 0.0, -c], [0.0, 1.0, 0.0]])
        return cls(M, [-float(src["offset"][0]), -float(src["offset"][1]), -float(src["floorY"])])

    @classmethod
    def from_scan(cls, scan: dict) -> RoomFrame:
        """From room.json `scan`: the raw glTF (= the capture's world) turned about +Y by rotationYDeg and moved by
        `position` gives the room in glTF axes (x, height, -y)."""
        a = math.radians(float(scan["rotationYDeg"]))
        c, s = math.cos(a), math.sin(a)
        Ry = np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])
        unswap = np.array([[1.0, 0, 0], [0, 0, -1.0], [0, 1.0, 0]])  # glTF (x, y, z) -> room (x, -z, y)
        return cls(unswap @ Ry, unswap @ np.asarray(scan["position"], float))

    def point(self, p):
        return self.M @ np.asarray(p, float)[:3] + self.t

    def vector(self, v):
        return self.M @ np.asarray(v, float)[:3]

    def gltf(self, origin=(0.0, 0.0)):
        """(R, t) taking the raw glTF to glTF axes of the room frame shifted by `origin` (the aligned scan)."""
        swap = np.array([[1.0, 0, 0], [0, 0, 1.0], [0, -1.0, 0]])  # room (x, y, z) -> glTF (x, z, -y)
        return swap @ self.M, swap @ self.t + np.array([origin[0], 0.0, -origin[1]])

    def rotation_y_deg(self) -> float:
        R, _ = self.gltf()
        return math.degrees(math.atan2(R[0, 2], R[0, 0]))


def camera_axes(eye, target, roll=0.0):
    """The engine's camera axes (right, up, back), as tools/roomframe.camera_axes."""
    d = np.asarray(target, float) - np.asarray(eye, float)
    d = d / np.linalg.norm(d)
    back = -d
    if abs(d[0]) < 1e-9 and abs(d[1]) < 1e-9:
        up0 = np.array([0.0, 1.0 if d[2] < 0 else -1.0, 0.0])
        right0 = np.cross(up0, back)
        right0 /= np.linalg.norm(right0)
    else:
        right0 = np.cross(d, [0.0, 0.0, 1.0])
        right0 /= np.linalg.norm(right0)
        up0 = np.cross(back, right0)
    a = math.radians(-roll)
    c, s = math.cos(a), math.sin(a)
    return c * right0 + s * up0, -s * right0 + c * up0, back


def lens_mm(K, width, height) -> float:
    """Blender lens for the saved image: the focal length along the long side, on a 36 mm sensor across it."""
    f_long = K[0, 0] if width >= height else K[1, 1]
    return float(f_long) * SENSOR / max(width, height)


def f35_from_lens(lens, width, height) -> float:
    """The 35 mm-equivalent focal length that roomframe.lens_from_f35 turns back into `lens`."""
    long_, short = max(width, height), min(width, height)
    return lens * 43.267 / (SENSOR * (1 + (short / long_) ** 2) ** 0.5)


def engine_camera(frame: dict, rf: RoomFrame) -> dict:
    """A room.json camera for one posed photo: eye, target (1 m ahead), lens, roll. The pose is ARKit's camera for the
    saved image (+x right of the image, +y up, looking down -z)."""
    T, K = frame["_T"], frame["_K"]
    eye = rf.point(T[:3, 3])
    fwd = rf.vector(-T[:3, 2])
    right = rf.vector(T[:3, 0])
    fwd /= np.linalg.norm(fwd)
    target = eye + fwd
    r0, u0, _ = camera_axes(eye, target, 0.0)
    roll = -math.degrees(math.atan2(float(right @ u0), float(right @ r0)))
    cam = {"eye": [round(float(v), 4) for v in eye], "target": [round(float(v), 4) for v in target],
           "lens": round(lens_mm(K, frame["width"], frame["height"]), 3)}
    if abs(roll) >= 0.005:
        cam["roll"] = round(roll, 3)
    return cam


# ---------------------------------------------------------------- GLB

def read_glb(raw: bytes) -> tuple[dict, bytearray]:
    if len(raw) < 20:
        raise BadPackage("the mesh isn't a GLB file")
    magic, version, _ = struct.unpack_from("<III", raw, 0)
    if magic != 0x46546C67 or version != 2:
        raise BadPackage("the mesh isn't a glTF 2.0 binary (GLB)")
    jlen, _ = struct.unpack_from("<II", raw, 12)
    try:
        doc = json.loads(raw[20:20 + jlen])
    except ValueError:
        raise BadPackage("the mesh's glTF JSON is damaged") from None
    at = 20 + jlen
    body = bytearray()
    if at + 8 <= len(raw):
        blen, _ = struct.unpack_from("<II", raw, at)
        body = bytearray(raw[at + 8:at + 8 + blen])
    return doc, body


def write_glb(doc: dict, body: bytes) -> bytes:
    j = json.dumps(doc, separators=(",", ":")).encode()
    j += b" " * (-len(j) % 4)
    body = bytes(body) + b"\0" * (-len(body) % 4)
    total = 12 + 8 + len(j) + 8 + len(body)
    return (struct.pack("<III", 0x46546C67, 2, total) + struct.pack("<II", len(j), 0x4E4F534A) + j
            + struct.pack("<II", len(body), 0x004E4942) + body)


def _vec3_view(doc, body, acc_index):
    """A writable (n, 3) float32 view of a VEC3 float accessor, or None."""
    acc = doc["accessors"][acc_index]
    if acc.get("componentType") != 5126 or acc.get("type") != "VEC3" or "bufferView" not in acc:
        return None
    view = doc["bufferViews"][acc["bufferView"]]
    stride = view.get("byteStride") or 12
    start = int(view.get("byteOffset", 0)) + int(acc.get("byteOffset", 0))
    n = int(acc["count"])
    if stride % 4 or start % 4 or stride < 12:
        raise BadPackage("a float accessor in the mesh isn't 4-byte aligned")
    if n and start + (n - 1) * stride + 12 > len(body):
        raise BadPackage("an accessor runs past the mesh's buffer")
    floats = np.frombuffer(body, dtype=np.float32, count=len(body) // 4)
    return np.lib.stride_tricks.as_strided(floats[start // 4:], shape=(n, 3), strides=(stride, 4))


def _posed(doc) -> bool:
    return any(k in n for n in doc.get("nodes", []) for k in ("matrix", "translation", "rotation", "scale"))


def transform_glb(raw: bytes, R, t) -> bytes:
    """The GLB with every POSITION moved by p' = R p + t and every NORMAL turned by R, baked into the buffer (same
    size); a GLB with posed nodes gets one parent node with the transform instead."""
    doc, body = read_glb(raw)
    R, t = np.asarray(R, float), np.asarray(t, float)
    if _posed(doc):
        m = np.eye(4)
        m[:3, :3], m[:3, 3] = R, t
        for scene in doc.get("scenes", []):
            doc.setdefault("nodes", []).append({"name": "room_frame", "matrix": [float(x) for x in m.T.reshape(-1)],
                                                "children": scene.get("nodes", [])})
            scene["nodes"] = [len(doc["nodes"]) - 1]
        return write_glb(doc, body)
    done = set()
    for mesh in doc.get("meshes", []):
        for prim in mesh.get("primitives", []):
            for key in ("POSITION", "NORMAL"):
                i = prim.get("attributes", {}).get(key)
                if i is None or i in done:
                    continue
                done.add(i)
                v = _vec3_view(doc, body, i)
                if v is None:
                    continue
                new = np.array(v, dtype=np.float64) @ R.T + (t if key == "POSITION" else 0.0)
                v[:] = new.astype(np.float32)
                if key == "POSITION" and len(new):
                    doc["accessors"][i]["min"] = [float(x) for x in new.min(axis=0).astype(np.float32)]
                    doc["accessors"][i]["max"] = [float(x) for x in new.max(axis=0).astype(np.float32)]
    return write_glb(doc, body)


def _node_matrix(n) -> np.ndarray:
    if "matrix" in n:
        return np.asarray(n["matrix"], float).reshape(4, 4).T
    m = np.eye(4)
    x, y, z, w = n.get("rotation", [0, 0, 0, 1])
    m[:3, :3] = np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                          [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                          [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]) * np.asarray(n.get("scale", [1, 1, 1]), float)
    m[:3, 3] = n.get("translation", [0, 0, 0])
    return m


def glb_vertices(raw: bytes, most=200_000) -> np.ndarray:
    """The mesh's vertices in its world space, (n, 3), node transforms applied; at most `most` of them (evenly
    subsampled)."""
    doc, body = read_glb(raw)
    nodes = doc.get("nodes", [])
    out = []

    def walk(i, parent, depth):
        if depth > 32 or not 0 <= i < len(nodes):
            return
        n = nodes[i]
        m = parent @ _node_matrix(n)
        if "mesh" in n:
            for prim in doc["meshes"][n["mesh"]].get("primitives", []):
                pa = prim.get("attributes", {}).get("POSITION")
                v = _vec3_view(doc, body, pa) if pa is not None else None
                if v is not None and len(v):
                    step = max(1, len(v) // most)
                    p = np.array(v[::step], dtype=np.float64)
                    out.append(p @ m[:3, :3].T + m[:3, 3])
        for c in n.get("children", []):
            walk(c, m, depth + 1)

    scenes = doc.get("scenes") or [{"nodes": list(range(len(nodes)))}]
    for i in scenes[doc.get("scene", 0) if doc.get("scene", 0) < len(scenes) else 0].get("nodes", []):
        walk(i, np.eye(4), 0)
    if not nodes:  # meshes with no nodes: their own coordinates
        for mesh in doc.get("meshes", []):
            for prim in mesh.get("primitives", []):
                pa = prim.get("attributes", {}).get("POSITION")
                v = _vec3_view(doc, body, pa) if pa is not None else None
                if v is not None:
                    out.append(np.array(v, dtype=np.float64))
    return np.concatenate(out) if out else np.zeros((0, 3))


# ---------------------------------------------------------------- photos

def _exif_segment(frame: dict, lens: float | None) -> bytes | None:
    """An APP1 Exif segment with what the engine reads from a photo: ExposureTime, FNumber, ISOSpeedRatings
    (roomframe.photo_ev100) and FocalLengthIn35mmFilm (photo_match --f35, from the frame's intrinsics)."""
    try:
        from PIL import Image
        from PIL.TiffImagePlugin import IFDRational
    except ImportError:
        return None
    exif, sub = Image.Exif(), {}

    def num(*keys):
        for k in keys:
            v = frame.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
                return float(v)
        return None
    t, n, iso = num("exposureDuration"), num("fNumber"), num("iso")
    if t:
        sub[0x829A] = IFDRational(t)
    if n:
        sub[0x829D] = IFDRational(n)
    if iso:
        sub[0x8827] = round(iso)
    if lens:
        sub[0xA405] = round(f35_from_lens(lens, frame["width"], frame["height"]))
    if not sub:
        return None
    exif[0x8769] = sub
    data = exif.tobytes()
    if not data.startswith(b"Exif\x00\x00"):
        data = b"Exif\x00\x00" + data
    return b"\xff\xe1" + struct.pack(">H", len(data) + 2) + data if len(data) + 2 < 65536 else None


def copy_photo(src: Path, dst: Path, frame: dict, lens: float | None):
    """Copy a JPEG, replacing any Exif block with the engine's (no re-encoding: the pixels are untouched)."""
    raw = src.read_bytes()
    seg = _exif_segment(frame, lens) if raw[:2] == b"\xff\xd8" else None
    if seg is None:
        dst.write_bytes(raw)
        return
    i, keep = 2, []
    while i + 4 <= len(raw) and raw[i] == 0xFF and raw[i + 1] not in (0xDA, 0xD9):  # header segments, up to the scan
        size = struct.unpack(">H", raw[i + 2:i + 4])[0]
        if not (raw[i + 1] == 0xE1 and raw[i + 4:i + 10] == b"Exif\x00\x00"):
            keep.append(raw[i:i + 2 + size])
        i += 2 + size
    dst.write_bytes(b"\xff\xd8" + seg + b"".join(keep) + raw[i:])


def place_photos(frames: list[dict], room: Path, rf: RoomFrame | None) -> dict:
    """Copy every photo to photos/originals/; with a room frame, a camera `photo-NN` for each posed one."""
    orig = room / "photos/originals"
    orig.mkdir(parents=True, exist_ok=True)
    cams = {}
    for f in frames:
        cam = engine_camera(f, rf) if rf is not None and "_T" in f else None
        copy_photo(f["_path"], orig / f["_path"].name, f, cam["lens"] if cam else None)
        if cam:
            kind = "added photo" if f.get("kind") == "added" else "scan keyframe"
            at = f" at {float(f['timestamp']):.1f} s" if isinstance(f.get("timestamp"), (int, float)) else ""
            cams[f"photo-{len(cams) + 1:02d}"] = {**cam, "photo": f"photos/originals/{f['_path'].name}",
                                                  "note": f"{kind}{at}; pose from the capture (ARKit)"}
    return cams


# ---------------------------------------------------------------- the room

def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")[:60].strip("-")


def readme(name: str, manifest: dict, brief: dict, notes: list[str], status: str, space: str = "room") -> str:
    """The template README with a section from the capture on top: the brief in the person's words, as data."""
    kind = manifest.get("kind", "ai")
    lines = [f"# {name}", "", "## From the capture", "",
             f"Imported from a room capture package (docs/PACKAGE.md) with `roomwright import`. {status}", ""]
    s = manifest.get("summary") if isinstance(manifest.get("summary"), dict) else {}
    app, dev = manifest.get("app") or {}, manifest.get("device") or {}
    facts = []
    if isinstance(app, dict) and app.get("name"):
        facts.append(f"captured with {clean_text(app.get('name'), 80)} {clean_text(app.get('version'), 40)}".strip())
    if isinstance(dev, dict) and dev.get("model"):
        facts.append(f"on {clean_text(dev.get('model'), 40)}" + (" (LiDAR)" if dev.get("lidar") else ""))
    if manifest.get("created"):
        facts.append(clean_text(str(manifest["created"]), 40))
    if facts:
        lines += ["- Capture: " + ", ".join(facts)]
    if isinstance(s.get("area_m2"), (int, float)):
        lines += [f"- The app measured {s['area_m2']:.1f} m² ({round(s['area_m2'] * 10.7639)} sq ft)"
                  + (f", ceiling {s['ceiling_m']:.2f} m" if isinstance(s.get("ceiling_m"), (int, float)) else "")]
    lines += [f"- Space: {space}, {SPACE_WORDS[space]}"]
    room_type = clean_text(brief.get("roomType"), 80)
    guess = brief.get("roomTypeGuess") if isinstance(brief.get("roomTypeGuess"), dict) else {}
    if room_type:
        lines += [f"- Room type: {room_type}"]
    elif kind == "ai" and guess.get("value"):
        lines += [f"- Room type (the app's guess, not confirmed): {clean_text(guess.get('value'), 80)}"]
    lines.append("")
    goals = [clean_text(g, 300) for g in as_list(brief.get("goals")) if clean_text(g, 300)]
    lines += ["### Goals (the person's words)", "", *([f"- {g}" for g in goals] or ["- (none given: ask)"]), ""]
    if kind == "ai":
        sug = [clean_text(g, 300) for g in as_list(brief.get("suggestedGoals")) if clean_text(g, 300)]
        if sug:
            lines += ["### Goals the app suggested (not chosen by the person; ask before using)", "", *[f"- {g}" for g in sug], ""]
    for key, title in (("notes", "Notes"), ("style", "Style, in their words"), ("missed", "What the person said the scan missed")):
        t = clean_text(brief.get(key))
        if t:
            lines += [f"### {title}", "", *[f"> {ln}" if ln else ">" for ln in t.splitlines()], ""]
    missed = [clean_text(m, 300) for m in as_list(s.get("missed")) if clean_text(m, 300)]
    if missed or notes:
        lines += ["### What the scan and the import noticed", "", *[f"- {m}" for m in missed], *[f"- {n}" for n in notes], ""]
    lines += ["### Assumed until confirmed", "",
              "- Door swings (inward, hinged at one end), wall, ceiling and floor colours, the downlights (an even grid of "
              "ordinary LED downlights), style and sourcing: RoomPlan records none of these. Ask the person.",
              "- Furniture is generic stand-ins at the scanned sizes (`layouts/as-scanned.json`); identify each piece "
              "from the photos and the person.",
              *(["- The open sides: what is beyond each (`Open side` openings in room.json); the space beyond is a "
                 "stand-in."] if space == "open" else []),
              *(["- Outdoors: what each open side is (a railing, a step, a fence or a hedge: room.json `perimeter`), the "
                 "ground's finish, the lights, and where the sun is: set `site` (latitude, northDeg) and a scene `time`."]
                if space == "outdoor" else []), "",
              "The package's own files are in `capture/`, the scan in `scan/`, the photos in `photos/originals/`.", ""]
    tmpl = (TEMPLATE / "README.md").read_text() if (TEMPLATE / "README.md").exists() else ""
    rest = tmpl.split("\n", 1)[1].lstrip("\n") if tmpl.startswith("# ") else tmpl
    return "\n".join(lines) + ("\n" + rest if rest else "")


def keep_package_files(root: Path, manifest: dict, room: Path):
    """The package's own files in capture/ (the mesh and the photos are in scan/ and photos/originals/)."""
    cap = room / "capture"
    cap.mkdir(exist_ok=True)
    files = manifest.get("capture") if isinstance(manifest.get("capture"), dict) else {}
    pairs = [("package.json", "package.json"), ("brief.json", "brief.json"), ("README.md", "README.md"),
             ("START_HERE.md", "START_HERE.md"), (files.get("roomplan") or "capture/roomplan.json", "roomplan.json"),
             (files.get("usdz") or "capture/room.usdz", "room.usdz"), (manifest.get("photos") or "photos/frames.json", "frames.json")]
    for rel, dst in pairs:
        p = inside(root, rel) if isinstance(rel, str) else None
        if p is not None:
            shutil.copyfile(p, cap / dst)
    if (root / "plan").is_dir() and not (root / "plan").is_symlink():
        for p in sorted((root / "plan").iterdir()):
            if inside(root, f"plan/{p.name}") is not None:
                (cap / "plan").mkdir(exist_ok=True)
                shutil.copyfile(p, cap / "plan" / p.name)


def place_mesh(mesh: Path, room_dir: Path, rf: RoomFrame | None, outline=None, wall_h=None) -> tuple[dict | None, list[str]]:
    """scan/scan_raw.glb, and with a room frame scan/scan_aligned.glb and scan/alignment.json. Returns the room.json
    `scan` block (None without a frame) and warnings."""
    warnings = []
    (room_dir / "scan").mkdir(exist_ok=True)
    raw = mesh.read_bytes()
    (room_dir / "scan/scan_raw.glb").write_bytes(raw)
    if rf is None:
        return None, warnings
    v = glb_vertices(raw)
    if not len(v):
        return None, ["the mesh has no vertices; scan/scan_aligned.glb not written"]
    p = v @ rf.M.T + rf.t  # room frame
    lo = np.percentile(p[:, :2], 0.5, axis=0)
    origin = [round(max(0.0, -float(lo[0])), 3) or 0.001, round(max(0.0, -float(lo[1])), 3) or 0.001]  # never [0, 0]
    if outline is not None:
        P = np.asarray(outline, float)
        (x0, y0), (x1, y1) = P.min(axis=0) - 0.5, P.max(axis=0) + 0.5
        near = (p[:, 0] > x0) & (p[:, 0] < x1) & (p[:, 1] > y0) & (p[:, 1] < y1) & (p[:, 2] > -0.5) & (p[:, 2] < (wall_h or 3) + 1)
        if near.mean() < 0.5:
            warnings.append(f"only {near.mean():.0%} of the mesh lies in and around the room: is it in the same world space "
                            "as roomplan.json? Check with `roomwright blender-scene compare` before trusting it")
    R, t = rf.gltf(origin)
    (room_dir / "scan/scan_aligned.glb").write_bytes(transform_glb(raw, R, t))
    rot = round(rf.rotation_y_deg(), 6)
    (room_dir / "scan/alignment.json").write_text(json.dumps({
        "rotationYDeg": rot, "translate": [round(float(x), 6) for x in t],
        "note": "glTF (Y-up) transform taking scan_raw.glb to scan_aligned.glb: rotate about +Y, then translate. From the "
                "RoomPlan room frame (package_import.py), not align_and_render."}, indent=2) + "\n")
    _, t0 = rf.gltf()
    scan = {"file": "scan/scan_raw.glb", "rotationYDeg": rot, "position": [round(float(x), 4) for x in t0],
            "alignedOrigin": origin, "note": "From the capture's RoomPlan frame (package_import.py). The mesh and the "
            "RoomPlan walls come from one ARKit session, so they line up without align_and_render."}
    return scan, warnings


def validate(room_dir: Path) -> validate_room.Report:
    rep = validate_room.Report()
    validate_room.check_room(room_dir, rep)
    return rep


def import_package(src: Path, rooms_dir: Path, name: str | None = None, cameras_only=False, max_mb=MAX_MB) -> dict:
    """Import one package; returns a summary dict (also printed by main)."""
    src = Path(src)
    with tempfile.TemporaryDirectory(prefix="roomwright-import-") as tmp:
        if src.is_dir():
            root = package_root(src)
            too_big = sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and not p.is_symlink())
            if too_big > max_mb << 20:
                raise BadPackage(f"the package folder holds more than {max_mb} MB (--max-mb)")
        elif src.is_file():
            root = unpack(src, Path(tmp) / "pkg", max_mb << 20)
        else:
            raise BadPackage(f"{src}: no such file or folder")
        return _import(root, src, Path(rooms_dir), name, cameras_only)


def _import(root: Path, src: Path, rooms_dir: Path, name: str | None, cameras_only: bool) -> dict:
    manifest, warnings = read_manifest(root)
    display = clean_text(manifest.get("name"), 80) or root.name
    folder = name or slug(manifest.get("name") or "") or slug(re.sub(r"\.roomwright(\.zip)?$", "", src.name)) or "scanned-room"
    if not NAME.match(folder):
        raise BadPackage(f"room name {folder!r}: use lowercase letters, digits and dashes (--name)")
    room_dir = rooms_dir / folder
    frames, w = read_frames(root, manifest)
    warnings += w

    if cameras_only:
        rj = room_dir / "room.json"
        if not rj.is_file():
            raise BadPackage(f"{room_dir} has no room.json: import the package first")
        room = json.loads(rj.read_text())
        scan = room.get("scan") or {}
        if not (room_dir / "scan/scan_aligned.glb").is_file() or "rotationYDeg" not in scan or "position" not in scan:
            raise BadPackage("room.json has no scan placement yet: map the scan first (`roomwright new-room`), then run this again")
        cams = place_photos(frames, room_dir, RoomFrame.from_scan(scan))
        room["cameras"] = {**{k: v for k, v in room.get("cameras", {}).items() if not re.fullmatch(r"photo-\d+", k)}, **cams}
        rj.write_text(json.dumps(room, indent=2, ensure_ascii=False) + "\n")
        rep = validate(room_dir)
        return {"room": str(room_dir), "kind": "cameras", "cameras": len(cams), "warnings": warnings, "errors": rep.errors,
                "validation": rep.warnings}

    if room_dir.exists():
        raise BadPackage(f"{room_dir} already exists: pick another --name (or --cameras-only to redo its photo cameras)")
    if not TEMPLATE.is_dir():
        raise BadPackage(f"the room template is missing ({TEMPLATE}): broken install?")
    brief, w = read_brief(root, manifest)
    warnings += w
    space, w = read_space(manifest, brief)
    warnings += w
    files = manifest.get("capture") if isinstance(manifest.get("capture"), dict) else {}
    boundary, w = read_boundary(root, files.get("boundary"))
    warnings += w
    rp_path = inside(root, files.get("roomplan") or "capture/roomplan.json")
    mesh = inside(root, files.get("mesh") or "capture/mesh.glb")
    if files.get("mesh") and mesh is None:
        warnings.append(f"package.json names a mesh ({files['mesh']}) that isn't in the package")

    room = layout = None
    notes: list[str] = []
    failed = None
    if rp_path is None and space == "room":
        failed = "the package has no RoomPlan file (capture/roomplan.json)"
    else:
        try:
            points = None
            if space != "room" and mesh is not None:
                try:
                    points = glb_vertices(mesh.read_bytes())
                except (BadPackage, ValueError, KeyError, IndexError, TypeError, struct.error):
                    points = None
            doc = read_json(rp_path, "roomplan.json") if rp_path is not None else None
            room, layout, notes = roomplan_import.convert(doc, display, space=space, boundary=boundary, mesh_points=points)
        except BadPackage as e:
            failed = str(e)
        except roomplan_import.ScanError as e:
            failed = f"the scan isn't a {'room' if space == 'room' else 'space'} ({e.reason}): {e}"

    shutil.copytree(TEMPLATE, room_dir)
    try:
        kind = "room" if room else ("mesh-only" if mesh else "photos-only")
        rf = RoomFrame.from_source(room["source"]) if room else None
        scan = None
        if mesh is not None:
            try:
                scan, w = place_mesh(mesh, room_dir, rf, room and room["outline"], room and room["wallHeight"])
                warnings += w
            except (BadPackage, ValueError, KeyError, IndexError, TypeError, struct.error) as e:
                warnings.append(f"the mesh couldn't be read ({e}); scan/scan_raw.glb kept as it came")
        if room is None:
            room = json.loads((TEMPLATE / "room.json").read_text())  # the outline stays the template's, so new-room seeds it
            room["name"] = display
        elif scan is not None:
            room["scan"] = scan
        else:
            room.pop("scan", None)
        style = clean_text(brief.get("style"), 500)
        if style and room.get("style"):
            room["style"]["summary"] = f"In the person's words (brief): {style}"
        cams = place_photos(frames, room_dir, RoomFrame.from_source(room["source"]) if kind == "room" else None)
        room["cameras"] = {**room.get("cameras", {}), **cams}
        (room_dir / "room.json").write_text(json.dumps(room, indent=2, ensure_ascii=False) + "\n")
        if layout is not None:
            (room_dir / "layouts/as-scanned.json").write_text(json.dumps(layout, indent=2, ensure_ascii=False) + "\n")
        status = {"room": "The room below was converted from the scan; treat it as a draft to check (COOKBOOK 2c).",
                  "mesh-only": f"It didn't become a room: {failed}. The mesh is in `scan/scan_raw.glb`; map it with `roomwright "
                               "new-room` (see the import's next steps) or measure by hand.",
                  "photos-only": f"It didn't become a room: {failed}, and there is no mesh. Measure the room by hand "
                                 "(COOKBOOK, \"Without a scan\") and use the photos."}[kind]
        (room_dir / "README.md").write_text(readme(display, manifest, brief, notes, status, space))
        keep_package_files(root, manifest, room_dir)
    except Exception:
        shutil.rmtree(room_dir, ignore_errors=True)  # no half-made room left behind
        raise
    rep = validate(room_dir)
    return {"room": str(room_dir), "folder": folder, "name": display, "kind": kind, "packageKind": manifest.get("kind", "ai"),
            "space": space, "openSides": len([d for d in room.get("doors", []) if str(d.get("id", "")).startswith("open-")])
            + len(room.get("perimeter", [])),
            "failed": failed, "notes": notes, "cameras": len(cams), "photos": len(frames), "scan": scan is not None,
            "warnings": warnings, "errors": rep.errors, "validation": rep.warnings,
            "outline": room["outline"] if kind == "room" else None, "wallHeight": room.get("wallHeight"),
            "doors": len(room.get("doors", [])), "windows": len(room.get("windows", [])),
            "items": len(layout["items"]) if layout else 0}


def next_steps(s: dict, src: str) -> list[str]:
    r, f = s["room"], s.get("folder", Path(s["room"]).name)
    steps = [f"Read {r}/README.md (the brief, in the person's words) and look at {r}/photos/originals/."]
    if s["kind"] == "room":
        steps += ["Ask the person what the scan can't know (COOKBOOK 1, 'What to give the agent'): how much to do (Quick or "
                  "Standard), the room's style and sourcing, wall paint and floor, which way each door swings, how the room "
                  "is lit by day and at night. Record the answers in the README and room.json.",
                  f"cd {r} && roomwright validate-room && roomwright check-layout layouts/as-scanned.json"]
        if s.get("space") == "outdoor":
            steps += ["Outdoors: set room.json `site` (latitude, northDeg) and a scene `time` for the sun, and give each "
                      "open side its `kind` (COOKBOOK, 'Outdoor and in-between spaces')"]
        if s["scan"]:
            steps += ["Standard depth: roomwright geometry-check as-scanned  (model vs. the mesh; fix or explain each CHECK)"]
        if s["cameras"]:
            steps += ["roomwright render-photoreal as-scanned --lighting day --views photo-01 --samples 16  (a quick look)",
                      "roomwright photo-compare renders/photoreal/as-scanned  (photo | model, every photo camera)"]
        steps += ["roomwright serve  (from the household folder) to see and edit the layout in 3D"]
    elif s["kind"] == "mesh-only":
        steps += [f"roomwright new-room {f} {r}/scan/scan_raw.glb  (from the household folder: align, map, seed room.json; "
                  "about a minute, needs the Blender module on first use)",
                  "Finish room.json by hand (doors, windows, cameras; COOKBOOK 2b-2c)",
                  f"roomwright import {src} --name {f} --cameras-only  (then place the photo cameras)"]
    else:
        steps += ["Measure the room by hand into room.json (COOKBOOK, 'Without a scan'); the photos are references."]
    return steps


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("package", help="a .roomwright.zip, or its unpacked folder")
    ap.add_argument("--name", help="the room's folder name (lowercase, dashes); default: from the package's name")
    ap.add_argument("--rooms-dir", default="rooms", help="where rooms live (default: ./rooms)")
    ap.add_argument("--cameras-only", action="store_true", help="redo the photo cameras of an imported room from its room.json scan placement")
    ap.add_argument("--max-mb", type=int, default=MAX_MB, help=f"largest unpacked package (default {MAX_MB} MB)")
    a = ap.parse_args()
    rooms = Path(a.rooms_dir)
    if not rooms.is_dir():
        sys.exit(f"roomwright import: no {rooms}/ here; run it from your household folder (`roomwright init` creates one)")
    try:
        s = import_package(Path(a.package), rooms, a.name, a.cameras_only, a.max_mb)
    except BadPackage as e:
        sys.exit(f"roomwright import: {e}")
    if s["kind"] == "cameras":
        print(f"{s['room']}: {s['cameras']} photo cameras written to room.json")
    elif s["kind"] == "room":
        P = np.asarray(s["outline"], float)
        wx, wy = np.ptp(P, axis=0)
        area = abs(roomplan_import.poly_area(P))
        kind = {"room": "", "open": " (open-plan area)", "outdoor": " (outdoor space)"}[s["space"]]
        height = "open to the sky" if s["space"] == "outdoor" else f"ceiling {s['wallHeight']:.2f} m"
        sides = f"{s['openSides']} open sides, " if s["space"] != "room" else ""
        print(f"imported {s['room']}{kind}: {wx:.2f} x {wy:.2f} m ({area:.1f} m², {round(area * 10.7639)} sq ft), {height}, "
              f"{sides}{s['doors']} doors and openings, {s['windows']} windows, {s['items']} pieces, "
              f"{s['photos']} photos ({s['cameras']} cameras), {'with' if s['scan'] else 'without'} the mesh")
        for n in s["notes"]:
            print(f"  note: {n}")
    else:
        print(f"imported {s['room']} as a {s['kind']} room: {s['failed']}")
    for w in s["warnings"]:
        print(f"  warning: {w}")
    for line in s["errors"] + s["validation"]:
        print(f"  {line}")
    if s["errors"]:
        print("validation found errors: fix room.json before going on")
    if s["kind"] != "cameras":
        print("\nNext steps:")
        for i, step in enumerate(next_steps(s, a.package), 1):
            print(f"  {i}. {step}")
    sys.exit(1 if s["errors"] else 0)


if __name__ == "__main__":
    main()
