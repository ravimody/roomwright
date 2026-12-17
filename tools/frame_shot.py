# /// script
# requires-python = "==3.11.*"
# dependencies = ["bpy==4.5.*", "numpy<2", "pillow>=10.1"]
# ///
"""Frame a shot: say what a picture must show, get candidate cameras worked out from the geometry and drafts to pick from.

Instead of typing a camera's numbers blind, name the subjects (and optionally where the viewer is, what to orient by,
and the layout to compare with). The tool:
  * samples viewpoints on open floor at eye height: across the room, at a seat (sitting on it, looking the way it
    faces), just inside a door, or around a point; never inside an item, within 0.25 m of one or under a low ceiling;
  * aims each at the subjects (pitch kept between 20 deg down and 10 deg up) and picks the longest lens >= --min-lens
    that fits them with a margin (backed off so they fill at most about 40% of the frame), plus a looser "context"
    framing that also takes in the anchors (or leaves the subjects about a fifth of the frame); viewpoints that need
    a wider lens are dropped;
  * scores the best few with view_check's rays: how much of each subject is in frame and not hidden (other subjects
    and things standing on them don't count as hiding it), the subjects' share of the frame and how central they
    are, anchors in view (the ones asked for count most, else any other item, door, window or fixture), bare walls,
    floor and ceiling, a piece in the foreground blocking the middle of the frame, a camera inside or right against
    an item, the pitch and lens, and a camera hugging a wall; with --compare, also what the same camera shows on the
    other layout (view_check's pair report: changes shown, anchors shared);
  * keeps the top --n only if they differ meaningfully (viewpoints >= 0.6 m apart, or lenses >= 8 mm apart, or aims
    >= 15 deg apart), always with a "context" framing among them and, for up to three subjects, a "tight" one (a
    "medium" framing sits between the two); each is labelled tight / medium / context;
  * prints the top --n as a table with plain-language notes and saves a contact sheet of fast clay drafts (Blender
    Workbench, a few seconds; not Cycles) with each candidate's number, lens and score and the purpose line, the
    subjects outlined in orange: renders/frame_shot/<name>.png, plus <name>.json. With --compare each candidate
    shows both layouts side by side.
When nothing fits at --min-lens it says so: it suggests splitting the subjects into two shots when each half fits,
else how wide a lens the best spot would need. --rate scores room.json cameras for the same purpose, next to the
candidates (on the sheet too), to compare a camera typed by hand.

Subjects and anchors are layout item ids, or door, window and fixture ids from room.json (`door:<id>`, `window:<id>`,
`fixture:<id>`, or the bare id when it is unambiguous).

Usage, from inside rooms/<room>/:
  uv run ../../tools/frame_shot.py <layout> --subjects a,b [--from <seat item | door id | x,y>]
      [--eye standing|seated|child|<metres>] [--anchors c,window:w1] [--compare <other layout>]
      [--purpose "what this picture shows the client"] [--n 4] [--min-lens 22] [--max-lens 50] [--name <camera>]
      [--res 1400x875] [--rate cam1,cam2] [--show] [--write [--pick k] [--force]]

--write puts candidate --pick (default: the best) into room.json `cameras[<name>]`, with the purpose as its `purpose`
key, keeping the file's formatting; an existing camera of that name is kept unless --force. Cameras typed by hand work
as before: this is an aid, not a gate. Eye heights: standing 1.6 m, seated 1.15 m (a seat's own `seatH` + 0.7 m
with --from), child 0.9 m.
"""

import argparse
import copy
import json
import math
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import view_check
from measure_common import footprint

import roomframe

ROOM = Path(os.environ.get("ROOM", ".")).resolve()
EYES = {"standing": 1.6, "seated": 1.15, "child": 0.9}
SEAT_WORDS = ("sofa", "couch", "chair", "bench", "stool", "settee", "loveseat", "sectional", "ottoman", "bed", "cushion", "daybed", "pouf", "lounger", "recliner")
PITCH_MIN, PITCH_MAX = -20.0, 10.0  # degrees: steeper looks "from above", higher shows mostly ceiling
CLEAR, WALL = 0.25, 0.2  # metres of free floor around the eye: to items, to walls


# ---------------------------------------------------------------- small vector helpers (pure Python)


def _sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def aim(eye, yaw, pitch, dist=3.0):
    """Target point `dist` from the eye along yaw (degrees CCW from plan +x) and pitch (degrees, negative = down)."""
    y, p = math.radians(yaw), math.radians(pitch)
    return (eye[0] + dist * math.cos(p) * math.cos(y), eye[1] + dist * math.cos(p) * math.sin(y), eye[2] + dist * math.sin(p))


def project(eye, target, p):
    """(u, v, depth): tangent-space coordinates of point p in the camera's frame (u right, v up) and its depth."""
    r, up, back = roomframe.camera_axes(eye, target, 0.0)
    d = _sub(p, eye)
    depth = -_dot(d, back)
    if depth <= 1e-6:
        return math.inf, math.inf, depth
    return _dot(d, r) / depth, _dot(d, up) / depth, depth


def yaw_pitch(eye, target):
    d = _sub(target, eye)
    return math.degrees(math.atan2(d[1], d[0])), math.degrees(math.atan2(d[2], math.hypot(d[0], d[1])))


def centre_on(eye, pts, pitch_range=(PITCH_MIN, PITCH_MAX)):
    """Yaw and pitch that centre `pts` in the frame (pitch clamped to a natural range). None if they surround the eye."""
    cx, cy, cz = (sum(p[k] for p in pts) / len(pts) for k in range(3))
    yaw, pitch = yaw_pitch(eye, (cx, cy, cz))
    for _ in range(6):
        tgt = aim(eye, yaw, pitch)
        pr = [project(eye, tgt, p) for p in pts]
        if any(d <= 0.05 for _, _, d in pr):
            return None
        us, vs = [u for u, _, _ in pr], [v for _, v, _ in pr]
        yaw -= math.degrees(math.atan((min(us) + max(us)) / 2))
        pitch += math.degrees(math.atan((min(vs) + max(vs)) / 2))
        pitch = max(pitch_range[0], min(pitch_range[1], pitch))
    return yaw, pitch


def fit_lens(eye, target, pts, aspect=1.6, margin=0.08):
    """The longest focal length (mm, 36 mm sensor fitted to the long side) that keeps every point inside the frame with
    `margin` (a share of the half-frame) to spare; 0 when a point is behind the camera."""
    need = 0.0
    for p in pts:
        u, v, d = project(eye, target, p)
        if d <= 0.05:
            return 0.0
        need = max(need, abs(u), abs(v) * aspect)
    return math.inf if need == 0 else (1 - margin) * roomframe.SENSOR / 2 / need


def _clip(poly, lo=-1.0, hi=1.0):
    """Sutherland-Hodgman clip of a polygon to the square [lo, hi]^2."""
    def edge(pts, inside, inter):
        out = []
        for i, cur in enumerate(pts):
            prev = pts[i - 1]
            if inside(cur):
                if not inside(prev):
                    out.append(inter(prev, cur))
                out.append(cur)
            elif inside(prev):
                out.append(inter(prev, cur))
        return out

    def ix(a, b, x):
        t = (x - a[0]) / (b[0] - a[0])
        return (x, a[1] + t * (b[1] - a[1]))

    def iy(a, b, y):
        t = (y - a[1]) / (b[1] - a[1])
        return (a[0] + t * (b[0] - a[0]), y)

    for inside, inter in ((lambda p: p[0] >= lo, lambda a, b: ix(a, b, lo)), (lambda p: p[0] <= hi, lambda a, b: ix(a, b, hi)),
                          (lambda p: p[1] >= lo, lambda a, b: iy(a, b, lo)), (lambda p: p[1] <= hi, lambda a, b: iy(a, b, hi))):
        poly = edge(poly, inside, inter) if poly else poly
    return poly


def _hull(pts):
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts
    cross = lambda o, a, b: (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lo, hi = [], []
    for p in pts:
        while len(lo) >= 2 and cross(lo[-2], lo[-1], p) <= 0:
            lo.pop()
        lo.append(p)
    for p in reversed(pts):
        while len(hi) >= 2 and cross(hi[-2], hi[-1], p) <= 0:
            hi.pop()
        hi.append(p)
    return lo[:-1] + hi[:-1]


def _area(poly):
    return abs(sum(poly[i - 1][0] * p[1] - p[0] * poly[i - 1][1] for i, p in enumerate(poly))) / 2


def frame_share(eye, target, lens, corners, aspect=1.6):
    """Estimated share of the frame a box (its 8 corners) covers: its projected hull, clipped to the frame."""
    hx = roomframe.SENSOR / 2 / lens
    hy = hx / aspect
    pr = [project(eye, target, p) for p in corners]
    if any(d <= 0.05 for _, _, d in pr):
        return 0.0
    poly = _clip(_hull([(u / hx, v / hy) for u, v, _ in pr]))
    return min(1.0, _area(poly) / 4) if len(poly) >= 3 else 0.0


# ---------------------------------------------------------------- room and layout geometry (pure Python)


def spec(it, catalog):
    s = {**catalog.get(it.get("type"), catalog.get("generic_box", {})), **it}
    for k, v in (("w", 0.5), ("d", 0.5), ("h", 0.5)):
        s.setdefault(k, v)
    return s


def item_box(room, s):
    """{poly (plan footprint), z0, z1} of a merged item spec, hung items under the ceiling."""
    z0 = s.get("z", 0) or 0
    if s.get("hang") == "ceiling" and not z0:
        c = roomframe.ceiling_z(room, s["x"], s["y"])
        z0 = c - s["h"] if math.isfinite(c) else 0
    elif s.get("ceiling") is not None and not z0:
        z0 = s["ceiling"] - s["h"]
    return {"poly": footprint(s), "base": footprint(s, base=True), "z0": z0, "z1": z0 + s["h"]}


def box_corners(poly, z0, z1, shrink=1.0):
    cx, cy = sum(p[0] for p in poly) / len(poly), sum(p[1] for p in poly) / len(poly)
    pts = [(cx + (x - cx) * shrink, cy + (y - cy) * shrink) for x, y in poly]
    zc, zh = (z0 + z1) / 2, (z1 - z0) / 2 * shrink
    return [(x, y, z) for x, y in pts for z in (zc - zh, zc + zh)]


def box_samples(poly, z0, z1, n=3, inset=0.9):
    """Points spread over a box's four sides and top (not its underside), slightly inset: visibility probes."""
    cx, cy = sum(p[0] for p in poly) / 4, sum(p[1] for p in poly) / 4
    q = [(cx + (x - cx) * inset, cy + (y - cy) * inset) for x, y in poly]
    zc, zh = (z0 + z1) / 2, (z1 - z0) / 2 * inset
    zs = [zc - zh + 2 * zh * (k + 0.5) / n for k in range(n)]
    ts = [(k + 0.5) / n for k in range(n)]
    out = []
    for i in range(4):
        a, b = q[i], q[(i + 1) % 4]
        out += [(a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]), z) for t in ts for z in zs]
    for s in ts:  # the top
        for t in ts:
            a = (q[0][0] + s * (q[1][0] - q[0][0]), q[0][1] + s * (q[1][1] - q[0][1]))
            b = (q[3][0] + s * (q[2][0] - q[3][0]), q[3][1] + s * (q[2][1] - q[3][1]))
            out.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]), zc + zh))
    return out


def fixture_rect(f):
    """Plan rectangle (x0, y0, x1, y1) of a wall fixture or pool, else None."""
    if f.get("kind") == "pool":
        if f.get("poly"):
            xs, ys = [p[0] for p in f["poly"]], [p[1] for p in f["poly"]]
            return min(xs), min(ys), max(xs), max(ys)
        return tuple(f["rect"]) if f.get("rect") else None
    dep = f.get("depth", 0.05)
    if "x0" in f and "y" in f:
        y0, y1 = sorted([f["y"], f["y"] + (-dep if f.get("wall") == "north" else dep)])
        return min(f["x0"], f["x1"]), y0, max(f["x0"], f["x1"]), y1
    if "y0" in f and "x" in f:
        x0, x1 = sorted([f["x"], f["x"] + (-dep if f.get("wall") == "east" else dep)])
        return x0, min(f["y0"], f["y1"]), x1, max(f["y0"], f["y1"])
    return None


def resolve(room, layout, catalog, ref):
    """A subject or anchor: an item id, door:/window:/fixture:<id>, or a bare door/window/fixture id. Returns
    {key (as view_check names it), kind, label, corners, samples} or exits with the valid names."""
    items = {it["id"]: it for it in layout.get("items", [])}
    kind, _, rid = ref.partition(":") if ":" in ref else ("", "", ref)
    if not kind and rid in items:
        s = spec(items[rid], catalog)
        b = item_box(room, s)
        riders = set()  # things standing on it (a vase on the table, books on a shelf) count as part of it
        for oid, o in items.items():
            if oid != rid:
                so = spec(o, catalog)
                bo = item_box(room, so)
                if roomframe.point_in_poly((so["x"], so["y"]), b["poly"]) and bo["z0"] >= b["z1"] - 0.08 and bo["z0"] <= b["z1"] + 0.15:
                    riders.add(oid)
        return {"key": rid, "kind": "item", "label": rid, "corners": box_corners(b["poly"], b["z0"], b["z1"]), "riders": riders,
                "samples": box_samples(b["poly"], b["z0"], b["z1"]), "floor": bool(s.get("floorLayer")) or s["h"] < 0.05}
    found = []
    for k, (coll, name) in {"door": ("doors", "door"), "window": ("windows", "window"), "fixture": ("fixtures", "fixture")}.items():
        if kind and kind != k:
            continue
        for i, d in enumerate(room.get(coll, [])):
            if str(d.get("id", i + 1)) == rid:
                found.append((name, d, i))
    if len(found) != 1:
        opts = sorted(items) + [f"door:{d.get('id')}" for d in room.get("doors", [])] + [f"window:{d.get('id')}" for d in room.get("windows", [])]
        opts += [f"fixture:{d.get('id')}" for d in room.get("fixtures", [])]
        sys.exit(f"{'ambiguous' if found else 'unknown'} subject or anchor {ref!r}; choose from: {', '.join(opts)}")
    name, d, i = found[0]
    key = f"{name}:{d.get('id', i + 1)}"
    if name == "fixture":
        r = fixture_rect(d)
        if r is None:
            sys.exit(f"fixture {rid!r} has no position this tool understands")
        poly = [(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])]
        z0, z1 = d.get("z0", 0), d.get("z1", 1.2 if d.get("kind") == "fireplace" else 0.02 if d.get("kind") == "pool" else 1.5)
    else:
        (ax, ay), (bx, by) = d["a"], d["b"]
        L = math.hypot(bx - ax, by - ay) or 1
        nx, ny = -(by - ay) / L * 0.03, (bx - ax) / L * 0.03
        poly = [(ax - nx, ay - ny), (bx - nx, by - ny), (bx + nx, by + ny), (ax + nx, ay + ny)]
        z0, z1 = (0, d.get("height", 2.1)) if name == "door" else (d.get("z0", 0.9), d.get("z1", 2.1))
    return {"key": key, "kind": name, "label": key, "corners": box_corners(poly, z0, z1), "samples": box_samples(poly, z0, z1), "floor": False}


def obstacles(room, layout, catalog, eye_z):
    """Plan polygons the viewer can't stand in or right next to: items reaching below eye height (not rugs) and
    fixtures standing on the floor (a hearth, a pool)."""
    out = []
    for it in layout.get("items", []):
        s = spec(it, catalog)
        if s.get("floorLayer") or s["h"] < 0.05:
            continue
        b = item_box(room, s)
        if b["z0"] < eye_z + 0.1:
            out.append((it["id"], b["poly"]))
    for f in room.get("fixtures", []):
        r = fixture_rect(f)
        if r and (f.get("kind") == "pool" or (f.get("z0", 0) < 1.0 and f.get("depth", 0) > 0.05)):
            out.append((f"fixture:{f.get('id')}", [(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])]))
    return out


def poly_dist(p, poly):
    if roomframe.point_in_poly(p, poly):
        return 0.0
    return min(view_check._seg_dist(p, poly[i], poly[(i + 1) % len(poly)]) for i in range(len(poly)))


def wall_dist(room, p):
    out = room["outline"]
    return min(view_check._seg_dist(p, out[i], out[(i + 1) % len(out)]) for i in range(len(out)))


def free_floor(room, obst, p, eye_z, clear=CLEAR, wall=WALL, skip=()):
    """Can a viewer stand (or sit) at plan point p with the eye at eye_z? skip: obstacle ids to ignore (the seat)."""
    if not roomframe.point_in_poly(p, room["outline"]) or wall_dist(room, p) < wall:
        return False
    if roomframe.ceiling_z(room, *p) < eye_z + 0.15:
        return False
    return all(poly_dist(p, poly) >= clear for oid, poly in obst if oid not in skip)


def is_seat(s):
    t = f"{s.get('type', '')} {s.get('name', '')}".lower()
    return s.get("seatH") is not None or any(w in t for w in SEAT_WORDS)


def front_dir(rot):
    """Plan unit vector an item faces (its front faces plan south at rot 0)."""
    a = math.radians(rot)
    return math.sin(a), -math.cos(a)


def viewpoints(room, layout, catalog, where, eye_z, step=None):
    """[(x, y, eye_z, facing_yaw or None, max_turn, label)] to try. where: None (open floor across the room), a seat
    item id, a door id, or an "x,y" point. A seat's eye height is its seatH + 0.7 m unless eye_z was given."""
    obst = obstacles(room, layout, catalog, eye_z if eye_z is not None else EYES["standing"])
    items = {it["id"]: it for it in layout.get("items", [])}
    doors = {str(d.get("id", i + 1)): d for i, d in enumerate(room.get("doors", []))}
    if where and where.removeprefix("door:") in doors and (where.startswith("door:") or where not in items):
        d = doors[where.removeprefix("door:")]
        z = eye_z or EYES["standing"]
        (ax, ay), (bx, by) = d["a"], d["b"]
        mx, my = (ax + bx) / 2, (ay + by) / 2
        L = math.hypot(bx - ax, by - ay) or 1
        ux, uy = (bx - ax) / L, (by - ay) / L
        nx, ny = -uy, ux
        if not roomframe.point_in_poly((mx + nx * 0.3, my + ny * 0.3), room["outline"]):
            nx, ny = -nx, -ny
        face = math.degrees(math.atan2(ny, nx))
        out = []
        for k in (0.35, 0.6, 0.9, 1.2):
            for t in (-0.3, 0.0, 0.3):
                p = (mx + nx * k + ux * t * L, my + ny * k + uy * t * L)
                if free_floor(room, obst, p, z, clear=0.2):
                    out.append((p[0], p[1], z, face, 100.0, f"inside door {d.get('id')}"))
        return out
    if where and where in items:
        s = spec(items[where], catalog)
        if not is_seat(s):
            print(f"note: {where} doesn't look like a seat; standing in front of it instead")
            fx, fy = front_dir(s.get("rot", 0))
            z = eye_z or EYES["standing"]
            out = []
            for k in (0.4, 0.7, 1.0):
                p = (s["x"] + fx * (s["d"] / 2 + k), s["y"] + fy * (s["d"] / 2 + k))
                if free_floor(room, obst, p, z, clear=0.2):
                    out.append((p[0], p[1], z, math.degrees(math.atan2(fy, fx)), 75.0, f"in front of {where}"))
            return out
        z = eye_z or ((s["seatH"] + 0.7) if s.get("seatH") is not None else EYES["seated"])
        fx, fy = front_dir(s.get("rot", 0))
        rx, ry = -fy, fx  # along the seat's width
        back = s["d"] * 0.15  # the head sits over the back half of the seat
        offs = [-s["w"] / 3, 0.0, s["w"] / 3] if s["w"] > 1.2 else [0.0]
        out = []
        for o in offs:
            p = (s["x"] - fx * back + rx * o, s["y"] - fy * back + ry * o)
            if free_floor(room, obst, p, z, clear=0.0, wall=0.1, skip={where}):
                out.append((p[0], p[1], z, math.degrees(math.atan2(fy, fx)), 70.0, f"seated on {where}"))
        return out
    z = eye_z or EYES["standing"]
    if where:
        try:
            px, py = (float(v) for v in where.split(","))
        except ValueError:
            sys.exit(f"--from {where!r}: not an item id, a door id ({', '.join(doors) or 'none'}) or an x,y point")
        out = [(px, py, z, None, 180.0, f"at {px:.2f},{py:.2f}")] if free_floor(room, obst, (px, py), z, clear=0.1) else []
        for r in (0.25, 0.5):
            for k in range(8):
                a = k * math.pi / 4
                p = (px + r * math.cos(a), py + r * math.sin(a))
                if free_floor(room, obst, p, z):
                    out.append((p[0], p[1], z, None, 180.0, f"near {px:.2f},{py:.2f}"))
        return out
    xs, ys = [p[0] for p in room["outline"]], [p[1] for p in room["outline"]]
    area = (max(xs) - min(xs)) * (max(ys) - min(ys))
    step = step or (0.2 if area < 25 else 0.3 if area < 60 else 0.45)
    out = []
    y = min(ys) + step / 2
    while y < max(ys):
        x = min(xs) + step / 2
        while x < max(xs):
            if free_floor(room, obst, (x, y), z):
                out.append((round(x, 3), round(y, 3), z, None, 180.0, "standing" if abs(z - 1.6) < 0.05 else f"eye {z:.2f} m"))
            x += step
        y += step
    return out


def _turn(a, b):
    d = abs((a - b) % 360)
    return min(d, 360 - d)


def candidates(room, vps, subjects, anchors, min_lens=22.0, max_lens=50.0, aspect=1.6):
    """Cameras worth casting rays for: per viewpoint a "tight" framing (the subjects with a margin, at the longest lens
    that fits, backed off so they fill at most about 40% of the frame) and a "context" one (the subjects plus the
    anchors, or the subjects about a fifth of the frame). Returns (candidates, viewpoints that need a wider lens)."""
    out, tight = [], 0
    sub_pts = [p for s in subjects for p in s["corners"]]
    anc_pts = [p for a in anchors for p in box_corners_from(a, 0.5)]
    for x, y, z, face, turn, label in vps:
        eye = (x, y, z)
        if any(roomframe.point_in_poly((x, y), [(p[0], p[1]) for p in s["corners"][::2]]) and s["corners"][1][2] > z - 0.3 for s in subjects):
            continue  # standing in a subject
        variants = []
        for name, pts, mostly in (("tight", sub_pts, False), ("tight", [p for s in subjects for p in box_corners_from(s, 0.85)], True)):
            c = centre_on(eye, pts)
            if c is None:
                continue
            tgt = aim(eye, *c)
            L = fit_lens(eye, tgt, pts, aspect)
            if min_lens <= L:
                variants.append((name, c, tgt, min(L, max_lens), mostly))
                break
        if not variants:
            tight += 1
            continue
        _, c, tgt, L, mostly = variants[0]
        share = sum(frame_share(eye, tgt, L, s["corners"], aspect) for s in subjects)
        if share > 0.4:  # one object filling the frame: back off
            L = max(min_lens, L * math.sqrt(0.4 / share))
            variants[0] = ("tight", c, tgt, L, mostly)
        if anc_pts:
            pts = sub_pts + anc_pts
            L2 = fit_lens(eye, tgt, pts, aspect)  # keep the subjects centred, widen to take in the anchors
            cc = centre_on(eye, pts) if min_lens > L2 else None
            t2 = aim(eye, *cc) if cc else None
            L3 = fit_lens(eye, t2, pts, aspect) if t2 else 0.0
            if min_lens <= L2:
                variants.append(("context", c, tgt, min(L2, max_lens), mostly))
            elif min_lens <= L3:  # ... or centre subjects and anchors together
                variants.append(("context", cc, t2, min(L3, max_lens), mostly))
            elif min_lens * 1.1 < L:  # anchors don't all fit: as much around the subjects as the widest lens allows
                variants.append(("context", c, tgt, min_lens, mostly))
        elif min_lens * 1.15 < L:  # a clearly wider view of the subjects' surroundings: at least a quarter wider, toward the widest lens
            wide = L * math.sqrt(0.12 / share) if share > 0.12 else min_lens  # (the estimate runs about twice the subjects' real share)
            variants.append(("context", c, tgt, max(min_lens, min(wide, 0.75 * L)), mostly))
        ctx = [v for v in variants if v[0] == "context"]
        if ctx and variants[0][3] / ctx[0][3] >= 1.3:  # a framing between the two
            t, cx = variants[0], ctx[0]
            variants.append(("medium", t[1], t[2], math.sqrt(t[3] * cx[3]), t[4]))
        for name, (yaw, pitch), tgt, L, mostly in variants:
            if face is not None and _turn(yaw, face) > turn:
                continue
            est = sum(frame_share(eye, tgt, L, s["corners"], aspect) for s in subjects)
            cu, cv, _ = project(eye, tgt, tuple(sum(p[k] for p in sub_pts) / len(sub_pts) for k in range(3)))
            hx = roomframe.SENSOR / 2 / L
            inn = []  # the anchors' centres inside the frame
            for an in anchors:
                u, v, _ = project(eye, tgt, box_corners_from(an, 0.0)[0])
                inn.append(abs(u) <= hx and abs(v) <= hx / aspect)
            out.append({"eye": eye, "target": tgt, "lens": L, "yaw": yaw, "pitch": pitch, "variant": name, "from": label,
                        "mostly": mostly, "est_share": est, "wall": wall_dist(room, (x, y)),
                        "anchors_in": sum(inn) / len(inn) if inn else 0,
                        "offcentre": max(abs(cu) / (roomframe.SENSOR / 2 / L), abs(cv) / (roomframe.SENSOR / 2 / L / aspect))})
    return out, tight


def box_corners_from(s, shrink):
    """A subject's corners shrunk toward its centre (0: just the centre)."""
    c = s["corners"]
    cx, cy, cz = (sum(p[k] for p in c) / len(c) for k in range(3))
    return [(cx + (p[0] - cx) * shrink, cy + (p[1] - cy) * shrink, cz + (p[2] - cz) * shrink) for p in c] if shrink else [(cx, cy, cz)]


def existing_candidate(room, name, subjects, aspect=1.6):
    """A room.json camera as a candidate, to rate it for the same purpose (--rate)."""
    cam = room["cameras"][name]
    eye, tgt, lens = tuple(cam["eye"]), tuple(cam["target"]), float(cam["lens"])
    yaw, pitch = yaw_pitch(eye, tgt)
    pts = [p for s in subjects for p in s["corners"]]
    cu, cv, d = project(eye, tgt, tuple(sum(p[k] for p in pts) / len(pts) for k in range(3)))
    hx = roomframe.SENSOR / 2 / lens
    off = max(abs(cu) / hx, abs(cv) / (hx / aspect)) if d > 0 else 9.0
    return {"eye": eye, "target": tgt, "lens": lens, "yaw": yaw, "pitch": pitch, "variant": "as typed", "from": f"room.json camera {name}",
            "mostly": False, "est_share": 0.0, "wall": wall_dist(room, eye[:2]), "offcentre": off, "rated": name}


def prescore(c):
    """Cheap ranking before any rays: the subjects' estimated share of the frame (best from a fifth to two fifths), the
    anchors asked for in frame, the subjects near the middle, a natural pitch, a lens that neither distorts nor
    flattens, not against a wall."""
    s = c["est_share"]
    v = min(s / 0.2, 1.0) * 40 - max(0.0, s - 0.4) * 60 + 12 * c.get("anchors_in", 0) - 25 * max(0.0, c.get("offcentre", 0) - 0.4)
    v -= max(0.0, -c["pitch"] - 12) * 1.0 + max(0.0, c["pitch"] - 3) * 1.0
    v -= max(0.0, 24 - c["lens"]) * 1.5 + max(0.0, c["lens"] - 40) * 0.5
    v -= 3 if c["wall"] < 0.35 else 0
    return v


def diverse(cands, n, key, min_dist=0.6, min_turn=20.0, min_lens_ratio=1.25):
    """The best n by `key`, skipping near-duplicates (same spot, same direction, similar lens)."""
    out = []
    for c in sorted(cands, key=key, reverse=True):
        dup = any(math.dist(c["eye"][:2], o["eye"][:2]) < min_dist and _turn(c["yaw"], o["yaw"]) < min_turn
                  and max(c["lens"], o["lens"]) / min(c["lens"], o["lens"]) < min_lens_ratio for o in out)
        if not dup:
            out.append(c)
        if len(out) >= n:
            break
    return out


def distinct(a, b, dist=0.6, lens=8.0, turn=15.0):
    """Two candidates differ meaningfully: viewpoints >= 0.6 m apart, or lenses >= 8 mm apart, or aims >= 15 deg apart."""
    return (math.dist(a["eye"][:2], b["eye"][:2]) >= dist or abs(a["lens"] - b["lens"]) >= lens
            or _turn(a["yaw"], b["yaw"]) >= turn or abs(a["pitch"] - b["pitch"]) >= turn)


def pick(cands, n, want_tight=True, must=(), key=lambda c: c["score"]):
    """The top n by score that all differ meaningfully from each other (distinct()), always with a "context"
    framing among them when there is one, and a "tight" one when want_tight (few subjects). must: candidates kept
    whatever their score (the best framing with every anchor in view)."""
    ranked = sorted(cands, key=key, reverse=True)
    out = list(must)[:n]
    for variant in ("tight", "context", "medium") if want_tight else ("context", "medium"):  # one of each kind first
        best = next((c for c in ranked if c["variant"] == variant and c not in out and all(distinct(c, o) for o in out)), None)
        if best is not None and len(out) < n:
            out.append(best)
    for c in ranked:
        if len(out) < n and all(distinct(c, o) for o in out):
            out.append(c)
    for variant in ("context", "tight") if want_tight else ("context",):
        if n < 2 or any(c["variant"] == variant for c in out):
            continue
        best = next((c for c in ranked if c["variant"] == variant and all(distinct(c, o) for o in out[:-1])), None)
        if best is None:
            continue
        protected = {"context", "tight"} - {variant}
        # replace the lowest-ranked pick that isn't pinned or the only one of a variant we also need
        for i in range(len(out) - 1, -1, -1):
            if out[i] not in must and not (out[i]["variant"] in protected and sum(o["variant"] == out[i]["variant"] for o in out) == 1):
                out[i] = best
                break
        else:
            out.append(best)
        if len(out) > n:
            out = out[:n]
    return sorted(out, key=key, reverse=True)


def foreground(rays, eye, subjects, anchors, w=None, h=None):
    """{item: share of the frame} for things between the camera and the subjects that block the view: items other
    than the subjects, what stands on them and the anchors, nearer than 1.5 m and than 70% of the nearest subject.
    With the frame's w x h, only the middle 60% of its width counts: a piece at the edge frames the shot."""
    near = min(math.dist(eye, p) for s in subjects for p in s["corners"])
    lim = min(1.5, 0.7 * near)
    mine = {s["key"] for s in subjects} | {a["key"] for a in anchors} | {r for s in subjects for r in s.get("riders", ())}
    out = {}
    for k, (cat, key, d) in enumerate(rays):
        if w and abs((k % w + 0.5) / w - 0.5) > 0.3:
            continue
        if cat == "item" and key not in mine and d < lim:
            out[key] = out.get(key, 0) + 1
    n = max(len(rays), 1)
    return {k: v / n for k, v in sorted(out.items(), key=lambda kv: -kv[1])}


def score(view, vis, subjects, anchors_req, c, flags, fg=None):
    """0-100 and plain-language notes for one candidate. view: view_check.summarize() of the frame; vis: subject key ->
    (share of its probes in frame, share of those unoccluded); flags: view_check.view_flags() lines; fg: foreground()."""
    notes = []
    fgs = sum((fg or {}).values())
    if fgs > 0.02:
        k, v = next(iter(fg.items()))
        notes.append(f"{k} in the foreground fills {pct(v)} of the frame")
    keys = [s["key"] for s in subjects]
    sh = lambda k: view["item_shares"].get(k, 0) + view["feature_shares"].get(k, 0)
    seen = [vis[k][0] * vis[k][1] for k in keys]
    v = 35 * (sum(seen) / len(seen))
    for k in keys:
        inf, unocc = vis[k]
        if inf < 0.9:
            notes.append(f"{k} {pct(inf)} in frame")
        if unocc < 0.8:
            notes.append(f"{k} {pct(1 - unocc)} hidden behind other things")
    share = sum(sh(k) for k in keys)
    v += 20 * min(share / 0.2, 1.0) - 40 * max(0.0, share - 0.4)
    if anchors_req:
        got = [a["key"] for a in anchors_req if sh(a["key"]) >= (0.003 if a["kind"] in ("door", "window") else 0.01)]
        v += 12 * len(got) / len(anchors_req)
        miss = [a["key"] for a in anchors_req if a["key"] not in got]
        if miss:
            notes.append(f"anchor not in view: {', '.join(miss)}")
    else:
        others = [k for k, s in {**view["item_shares"], **view["feature_shares"]}.items() if k not in keys and s >= 0.01]
        v += 15 * min(len(others) / 4, 1.0) + (5 if view["open"] >= 0.01 else 0)
    v -= 15 * max(0.0, view["bare"] - 0.45) / 0.4 + 200 * max(0.0, fgs - 0.02)
    v -= 8 * len(flags)
    v -= max(0.0, -c["pitch"] - 12) * 1.0 + max(0.0, c["pitch"] - 3) * 0.6
    v -= max(0.0, 24 - c["lens"]) * 1.5 + max(0.0, c["lens"] - 40) * 0.5  # wide distorts, long flattens a room
    v -= 3 if c["wall"] < 0.35 else 0
    off = c.get("offcentre", 0)
    if off > 0.4:
        v -= 25 * (off - 0.4)
        notes.append("subjects off to one side")
    if c["mostly"]:
        notes.append("subjects cropped a little at the edges")
    return round(max(0.0, min(100.0, v)), 1), notes


def pct(x):
    return f"{x * 100:.0f}%"


def split_subjects(subjects):
    """Two groups along the subjects' widest spread in plan: the suggestion when one shot can't hold them all."""
    cs = [(s["key"], sum(p[0] for p in s["corners"]) / 8, sum(p[1] for p in s["corners"]) / 8) for s in subjects]
    ax = 1 if max(c[1] for c in cs) - min(c[1] for c in cs) >= max(c[2] for c in cs) - min(c[2] for c in cs) else 2
    cs.sort(key=lambda c: c[ax])
    h = (len(cs) + 1) // 2
    return [c[0] for c in cs[:h]], [c[0] for c in cs[h:]]


def widest_needed(vps, subjects, aspect=1.6):
    """The longest lens (mm) that fits all subjects from the best of the viewpoints (0 if none can see them all)."""
    pts = [p for s in subjects for p in s["corners"]]
    best = 0.0
    for x, y, z, face, turn, _ in vps:
        c = centre_on((x, y, z), pts)
        if c is not None and (face is None or _turn(c[0], face) <= turn):
            best = max(best, fit_lens((x, y, z), aim((x, y, z), *c), pts, aspect))
    return best


def too_tight_advice(vps, subjects, min_lens, aspect=1.6, where=None):
    """What to do when no viewpoint fits the subjects at min_lens: split them into two shots when each half fits,
    else say how wide a lens the best spot would need."""
    msg = f"too tight for one shot at >= {min_lens:.0f} mm"
    names = ", ".join(s["key"] for s in subjects)
    if len(subjects) > 1:
        g1, g2 = split_subjects(subjects)
        by = {s["key"]: s for s in subjects}
        if all(widest_needed(vps, [by[k] for k in g], aspect) >= min_lens for g in (g1, g2)):
            return msg + f": split into two shots (subjects {','.join(g1)} | {','.join(g2)})"
    where_s = f" at {where}" if where else ""
    need = widest_needed(vps, subjects, aspect)
    if need > 0:
        return msg + f": the best spot{where_s} needs about {need:.0f} mm to fit {names}; frame part of it, stand elsewhere, or lower --min-lens (wide lenses distort)"
    return msg + f": no spot{where_s} sees all of {names} at once (out of sight, or behind the viewer); try another --from or fewer subjects"


# ---------------------------------------------------------------- writing room.json (pure Python)


def _match_brace(text, i):
    """Index of the brace closing the one at text[i], skipping JSON strings."""
    depth, k, ins = 0, i, False
    while k < len(text):
        ch = text[k]
        if ins:
            if ch == "\\":
                k += 1
            elif ch == '"':
                ins = False
        elif ch == '"':
            ins = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return k
        k += 1
    raise ValueError("unbalanced JSON")


def write_camera(text, name, cam, force=False):
    """room.json text with cameras[name] = cam, keeping the file's own formatting: re-dumped when the file is plain
    json.dumps output, else the entry is inserted (or replaced, with force) as one line in the cameras block."""
    data = json.loads(text)
    cams = data.get("cameras") or {}
    if name in cams and not force:
        raise FileExistsError(f"room.json already has a camera {name!r}; pass --force to replace it, or pick another --name")
    for ind in (2, 4, "\t"):
        for asc in (True, False):
            if json.dumps(data, indent=ind, ensure_ascii=asc).strip() == text.strip():
                data.setdefault("cameras", {})[name] = cam
                return json.dumps(data, indent=ind, ensure_ascii=asc) + ("\n" if text.endswith("\n") else "")
    entry = json.dumps(cam, ensure_ascii=False)
    m = re.search(r'"cameras"\s*:\s*\{', text)
    if not m:  # no cameras block: add one at the end of the top-level object
        end = text.rstrip().rfind("}")
        body = text[:end].rstrip()
        out = f'{body},\n  "cameras": {{\n    {json.dumps(name)}: {entry}\n  }}\n' + text[end:]
    else:
        start = m.end() - 1
        close = _match_brace(text, start)
        inner = text[start + 1:close]
        km = re.search(r'\n([ \t]*)"', inner)
        ind = km.group(1) if km else "    "
        if name in cams:
            em = re.search(re.escape(json.dumps(name)) + r'\s*:\s*\{', inner)
            vs = start + 1 + em.end() - 1
            ve = _match_brace(text, vs)
            out = text[:vs] + entry + text[ve + 1:]
        elif inner.strip():
            last = start + 1 + len(inner.rstrip())
            out = text[:last] + f",\n{ind}{json.dumps(name)}: {entry}" + text[last:]
        else:
            line = text[:start].rsplit("\n", 1)[-1]
            outer = line[:len(line) - len(line.lstrip())]
            out = text[:start + 1] + f"\n{outer}  {json.dumps(name)}: {entry}\n{outer}" + text[close:]
    json.loads(out)
    return out


def camera_entry(c, purpose=None):
    cam = {"eye": [round(v, 2) for v in c["eye"]], "target": [round(v, 2) for v in c["target"]], "lens": round(c["lens"])}
    if purpose:
        cam["purpose"] = purpose
    return cam


# ---------------------------------------------------------------- rays and drafts (Blender)


def subject_visibility(cam, bvh, tags, subj, aspect, wanted=()):
    """(share of the subject's probe points inside the frame, share of those not hidden by something else). wanted:
    keys of the other subjects and what stands on them, which don't count as hiding it (a chair in front of its table)."""
    from mathutils import Vector

    eye, tgt, lens = cam["eye"], cam["target"], cam["lens"]
    hx = roomframe.SENSOR / 2 / lens
    hy = hx / aspect
    inside = clear = 0
    for p in subj["samples"]:
        u, v, d = project(eye, tgt, p)
        if d <= 0.05 or abs(u) > hx or abs(v) > hy:
            continue
        inside += 1
        dv = Vector(p) - Vector(eye)
        dist = dv.length
        loc, _, i, hit = bvh.ray_cast(Vector(eye), dv.normalized(), dist + 0.5)
        if loc is None or hit >= dist - 0.06:
            clear += 1
            continue
        cat, key = tags[i]
        if subj["kind"] == "item":
            clear += key == subj["key"] or key in subj.get("riders", ()) or key in wanted
        else:  # a door, window or fixture: hidden only by furniture in front of it
            clear += cat != "item"
    n = len(subj["samples"])
    return (inside / n if n else 0.0), (clear / inside if inside else 0.0)


def evaluate(cands, bvh, tags, subjects, anchors, res, opt, aspect):
    w, h = res
    for c in cands:
        cam = {"eye": list(c["eye"]), "target": list(c["target"]), "lens": c["lens"]}
        rays = view_check.cast_view(cam, bvh, tags, w, h)
        s = view_check.summarize(rays, opt["near"])
        s["inside"] = view_check.inside_items(cam, bvh, tags)
        flags = view_check.view_flags(s, s["inside"], opt)
        wanted = {sb["key"] for sb in subjects} | {r for sb in subjects for r in sb.get("riders", ())}
        vis = {sb["key"]: subject_visibility(cam, bvh, tags, sb, aspect, wanted) for sb in subjects}
        sc, notes = score(s, vis, subjects, anchors, c, flags, foreground(rays, c["eye"], subjects, anchors, w, h))
        if s["inside"]:
            sc = 0.0
        c["anchors_ok"] = all(s["item_shares"].get(x["key"], 0) + s["feature_shares"].get(x["key"], 0) >= 0.003 for x in anchors)
        c.update(view=s, vis=vis, flags=flags, score=sc, notes=notes)


class quiet:
    """Silence Blender's own "Saved: ..." lines (written straight to file descriptor 1) for a block."""

    def __enter__(self):
        sys.stdout.flush()
        self.fd = os.dup(1)
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.close(null)

    def __exit__(self, *exc):
        sys.stdout.flush()
        os.dup2(self.fd, 1)
        os.close(self.fd)


def subject_mask(cam, bvh, tags, keys, w, h):
    rays = view_check.cast_view(cam, bvh, tags, w, h)
    return [[rays[r * w + k][1] in keys for k in range(w)] for r in range(h)]


def draft(cam, res, path, bvh, tags, keys):
    """A clay draft (Workbench: studio light, cavity, item colours) of the current scene, subjects outlined."""
    import bpy

    from PIL import Image, ImageDraw

    sc = bpy.context.scene
    sc.render.engine = "BLENDER_WORKBENCH"
    sh = sc.display.shading
    sh.light, sh.color_type, sh.show_cavity, sh.show_shadows = "STUDIO", "MATERIAL", True, False
    sc.view_settings.view_transform = "Standard"
    sc.world = sc.world or bpy.data.worlds.new("w")
    sc.world.color = (0.80, 0.85, 0.90)
    sc.render.resolution_x, sc.render.resolution_y = res
    sc.render.resolution_percentage = 100
    if sc.camera is None:
        cd = bpy.data.cameras.new("draft_cam")
        cd.clip_start = 0.05
        co = bpy.data.objects.new("draft_cam", cd)
        sc.collection.objects.link(co)
        sc.camera = co
    roomframe.apply_camera(sc.camera, cam)
    sc.render.filepath = str(path)
    with quiet():
        bpy.ops.render.render(write_still=True)
    img = Image.open(path).convert("RGB")
    mw, mh = 160, max(1, round(160 * res[1] / res[0]))
    m = subject_mask(cam, bvh, tags, set(keys), mw, mh)
    d = ImageDraw.Draw(img)
    sx, sy = res[0] / mw, res[1] / mh
    for r in range(mh):
        for k in range(mw):
            if m[r][k] and (r == 0 or k == 0 or r == mh - 1 or k == mw - 1 or not (m[r - 1][k] and m[r + 1][k] and m[r][k - 1] and m[r][k + 1])):
                d.rectangle([k * sx, r * sy, (k + 1) * sx - 1, (r + 1) * sy - 1], fill=(255, 140, 0))
    img.save(path)
    return img


def sheet(tiles, header, out):
    """tiles: rows of (image, caption lines); header: lines on top."""
    from PIL import Image, ImageDraw

    f, fb = roomframe.font(15), roomframe.font(20)
    tw, th = tiles[0][0][0].size
    cols = max(len(row) for row in tiles)
    cap = 20 * max(len(c) for row in tiles for _, c in row) + 10
    pad, top = 10, 30 * len(header) + 14
    W = cols * (tw + pad) + pad
    H = top + len(tiles) * (th + cap + pad) + pad
    img = Image.new("RGB", (W, H), (250, 250, 248))
    d = ImageDraw.Draw(img)
    for i, line in enumerate(header):
        d.text((pad, 8 + 30 * i), line, fill=(20, 20, 20), font=fb if i == 0 else f)
    for r, row in enumerate(tiles):
        y = top + r * (th + cap + pad)
        for k, (im, lines) in enumerate(row):
            x = pad + k * (tw + pad)
            img.paste(im, (x, y))
            for j, line in enumerate(lines):
                d.text((x + 4, y + th + 4 + 20 * j), line, fill=(30, 30, 30) if j else (180, 60, 0), font=fb if j == 0 else f)
    img.save(out)
    return out


# ---------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(description="Candidate cameras for a stated purpose, scored with rays, with clay drafts to pick from.")
    ap.add_argument("layout")
    ap.add_argument("--subjects", required=True, help="comma-separated item ids (or door:/window:/fixture:<id>) the frame must show")
    ap.add_argument("--from", dest="where", help="where the viewer is: a seat item, a door id, or x,y (default: anywhere on open floor)")
    ap.add_argument("--eye", help="standing (1.6 m), seated (1.15 m), child (0.9 m) or a height in metres")
    ap.add_argument("--anchors", help="comma-separated items, doors, windows or fixtures to orient by (in view if possible)")
    ap.add_argument("--compare", help="the other layout of a pair: also show what each candidate shows there")
    ap.add_argument("--purpose", default="", help="one line: what this picture shows the client")
    ap.add_argument("--n", type=int, default=4, help="candidates to show (default 4)")
    ap.add_argument("--min-lens", type=float, default=22.0, help="widest lens allowed, mm (default 22)")
    ap.add_argument("--max-lens", type=float, default=50.0, help="longest lens used, mm (default 50)")
    ap.add_argument("--name", help="camera name (default frame_<subjects>)")
    ap.add_argument("--res", default="1400x875", help="the frame the camera is for (sets the aspect; default 1400x875)")
    ap.add_argument("--draft-res", default="480x300", help="draft size per candidate (default 480x300)")
    ap.add_argument("--rays", default="96x60", help="rays per candidate for scoring (default 96x60)")
    ap.add_argument("--show", action="store_true", help="open the contact sheet")
    ap.add_argument("--write", action="store_true", help="write the picked candidate into room.json cameras[<name>]")
    ap.add_argument("--pick", type=int, help="candidate number for --write (default: the best)")
    ap.add_argument("--force", action="store_true", help="with --write: replace an existing camera of that name")
    ap.add_argument("--rate", help="comma-separated room.json cameras to score for the same purpose, next to the candidates")
    a = ap.parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:])

    room0 = roomframe.normalize_room(json.loads((ROOM / "room.json").read_text()))
    lp = ROOM / f"layouts/{a.layout}.json"
    if not lp.exists():
        sys.exit(f"no layouts/{a.layout}.json; layouts: {', '.join(sorted(p.stem for p in (ROOM / 'layouts').glob('*.json')))}")
    layout = json.loads(lp.read_text())
    room = roomframe.apply_layout_fixtures(copy.deepcopy(room0), layout)
    catalog = roomframe.load_catalog(ROOM)
    W, H = (int(v) for v in a.res.split("x"))
    aspect = W / H
    eye_z = None
    if a.eye:
        eye_z = EYES.get(a.eye)
        if eye_z is None:
            try:
                eye_z = float(a.eye)
            except ValueError:
                sys.exit(f"--eye {a.eye!r}: standing, seated, child or a height in metres")
    subjects = [resolve(room, layout, catalog, s) for s in a.subjects.split(",") if s]
    rate = [v for v in (a.rate or "").split(",") if v]
    roomframe.check_views(room0, rate) if rate else None
    anchors = [resolve(room, layout, catalog, s) for s in (a.anchors or "").split(",") if s]
    name = a.name or "frame_" + "_".join(re.sub(r"[^A-Za-z0-9]+", "_", s["key"]) for s in subjects)[:40]
    purpose = a.purpose or f"{', '.join(s['key'] for s in subjects)}"

    vps = viewpoints(room, layout, catalog, a.where, eye_z)
    if not vps:
        sys.exit("no open floor to stand on" + (f" at {a.where}" if a.where else "") + ": try another --from, or a lower --eye")
    cands, too_tight = candidates(room, vps, subjects, anchors, a.min_lens, a.max_lens, aspect)
    print(f"Frame shot {name!r} on {a.layout}: {len(vps)} viewpoints, {len(cands)} framings"
          + (f"; {too_tight} viewpoints need a lens wider than {a.min_lens:.0f} mm" if too_tight else ""))
    if not cands:
        print(too_tight_advice(vps, subjects, a.min_lens, aspect, a.where))
        sys.exit(1)

    dv = {"min_dist": 0.1 if a.where else 0.35, "min_turn": 5 if a.where else 10, "min_lens_ratio": 1.1}
    shortlist = diverse(cands, max(4 * a.n, 24), prescore, **dv)
    for variant in ("tight", "medium", "context"):  # the best few of every kind of framing
        shortlist += diverse([c for c in cands if c["variant"] == variant and c not in shortlist], 6, prescore, **dv)
    if anchors:  # and the best few that take in every anchor
        shortlist += diverse([c for c in cands if c["anchors_in"] >= 0.99 and c not in shortlist], 6, prescore, **dv)
    opt = {"surface_max": 0.6, "bare_max": 0.8, "item_max": 0.5, "near": 0.3, "near_share": 0.1, "pair_bare": 0.75, "min_share": 0.005}
    rw, rh = (int(v) for v in a.rays.split("x"))
    dres = tuple(int(v) for v in a.draft_res.split("x"))
    out_dir = ROOM / "renders/frame_shot"
    out_dir.mkdir(parents=True, exist_ok=True)

    _, _, bvh, tags = view_check.build_side(room0, a.layout)
    evaluate(shortlist, bvh, tags, subjects, anchors, (rw, rh), opt, aspect)
    few = len(subjects) <= 3
    pool = [c for c in shortlist if c["score"] > 0]
    must = []
    if anchors and pool and not any(c["anchors_ok"] for c in pick(pool, a.n, few)):  # always offer the best framing with every anchor
        best = max((c for c in pool if c["anchors_ok"]), key=lambda c: c["score"], default=None)
        if best is not None:
            best["notes"].append("the best framing with every anchor in view")
            must = [best]
    keep = pick(pool, 2 * a.n if a.compare else a.n, few, must)
    if not keep:
        sys.exit("every framing puts the camera inside an item: try another --from")
    rated = [existing_candidate(room0, v, subjects, aspect) for v in rate]
    evaluate(rated, bvh, tags, subjects, anchors, (rw, rh), opt, aspect)
    keys = [s["key"] for s in subjects]
    for i, c in enumerate(keep + rated):
        c["draft"] = draft({"eye": list(c["eye"]), "target": list(c["target"]), "lens": c["lens"]}, dres, out_dir / f"_{name}_{i}_a.png", bvh, tags, keys)

    if a.compare:
        other = json.loads((ROOM / f"layouts/{a.compare}.json").read_text()) if (ROOM / f"layouts/{a.compare}.json").exists() else None
        _, ocat, obvh, otags = view_check.build_side(room0, a.compare)
        changes, same = view_check.diff_layouts(other, layout, {**ocat, **catalog})
        changes += view_check.diff_shell(room0, other, layout)
        for i, c in enumerate(keep + rated):
            cam = {"eye": list(c["eye"]), "target": list(c["target"]), "lens": c["lens"]}
            so = view_check.summarize(view_check.cast_view(cam, obvh, otags, rw, rh), opt["near"])
            so["inside"] = view_check.inside_items(cam, obvh, otags)
            pr = view_check.pair_report(so, c["view"], changes, same, opt, names=(a.compare, a.layout))
            oflags = view_check.view_flags(so, so["inside"], opt)
            c["pair"], c["other_flags"] = pr, oflags
            c["score"] = round(max(0.0, c["score"] - 10 * len(pr["flags"]) - 4 * len(oflags) + 5 * min(len(pr["anchors"]) / 3, 1)), 1)
            c["draft_b"] = draft(cam, dres, out_dir / f"_{name}_{i}_b.png", obvh, otags, keys)
        keep = pick(keep, a.n, few, [m for m in must if m in keep])
    keep.sort(key=lambda c: -c["score"])

    print(f"purpose: {purpose}\n")
    print(f"{'#':>2} {'score':>5}  {'eye (x, y, z)':22s} {'target':22s} {'lens':>4}  {'pitch':>5}  subjects  bare  from")
    rows = []
    for i, c in enumerate(keep + rated, 1):
        if c.get("rated") and c is rated[0]:
            print("\nroom.json cameras rated for the same purpose:")
        sh = sum(c["view"]["item_shares"].get(k, 0) + c["view"]["feature_shares"].get(k, 0) for k in keys)
        e, t = c["eye"], c["target"]
        label = f"{i:>2}" if not c.get("rated") else " R"
        print(f"{label} {c['score']:5.1f}  ({e[0]:.2f}, {e[1]:.2f}, {e[2]:.2f}){'':4s} ({t[0]:.2f}, {t[1]:.2f}, {t[2]:.2f}){'':4s} {c['lens']:4.0f}  {c['pitch']:5.0f}  {pct(sh):>8s}  {pct(c['view']['bare']):>4s}  {c['from']} ({c['variant']})")
        vis_items = [k for k, v in list(c["view"]["item_shares"].items()) if k not in keys and v >= 0.01][:5]
        notes = c["notes"] + c["flags"]
        if c.get("pair"):
            notes += [f"on {a.compare}: shows {', '.join(c['pair']['changes_before']) or 'none of the changes'}; anchors shared: {', '.join(c['pair']['anchors'][:5]) or 'none'}"]
            notes += c["pair"]["flags"] + [f"{a.compare} side: {f}" for f in c["other_flags"]]
        print(f"     also in view: {', '.join(vis_items) or '-'}" + "".join(f"\n     - {n}" for n in notes))
        rows.append({"n": i if not c.get("rated") else None, "rated": c.get("rated"), "score": c["score"], "camera": camera_entry(c), "pitch": round(c["pitch"], 1), "from": c["from"], "variant": c["variant"],
                     "subject_share": round(sh, 3), "visibility": {k: [round(x, 2) for x in v] for k, v in c["vis"].items()},
                     "bare": c["view"]["bare"], "items": c["view"]["item_shares"], "notes": notes, "pair": c.get("pair")})

    header = [f"{name}: {purpose}", f"layout {a.layout}" + (f"  |  left: {a.layout}, right: {a.compare}" if a.compare else "") + "  |  clay drafts, not renders; subjects outlined in orange"]
    tiles = []
    for i, c in enumerate(keep + rated, 1):
        tag = f"#{i}" if not c.get("rated") else f"room.json {c['rated']}"
        cap = [f"{tag}  {c['variant'] if not c.get('rated') else ''}  {c['lens']:.0f} mm  score {c['score']:.0f}".replace("    ", "  "), f"{c['from']}" + ("" if c["from"].startswith("eye ") else f", eye {c['eye'][2]:.2f} m") + f", pitch {c['pitch']:.0f} deg", "; ".join((c["notes"] + c["flags"])[:2])[:70]]
        row = [(c["draft"], cap)]
        if a.compare:
            row.append((c["draft_b"], [f"{tag}  on {a.compare}", f"shows: {', '.join(c['pair']['changes_before']) or 'no change'}"[:70], "; ".join(c["pair"]["flags"])[:70]]))
        tiles.append(row)
    if not a.compare:  # two candidates to a row
        tiles = [[t for row in tiles[i:i + 2] for t in row] for i in range(0, len(tiles), 2)]
    png = sheet(tiles, header, out_dir / f"{name}.png")
    for p in out_dir.glob(f"_{name}_*.png"):
        p.unlink()
    js = out_dir / f"{name}.json"
    js.write_text(json.dumps({"name": name, "layout": a.layout, "compare": a.compare, "purpose": purpose, "subjects": keys,
                              "anchors": [x["key"] for x in anchors], "from": a.where, "candidates": [r for r in rows if not r["rated"]],
                              "rated": [r for r in rows if r["rated"]]}, indent=2, default=str) + "\n")
    print(f"\nwrote {png.relative_to(ROOM)} and {js.relative_to(ROOM)}")
    if a.write:
        k = a.pick or 1
        if not 1 <= k <= len(keep):
            sys.exit(f"--pick {k}: choose 1-{len(keep)}")
        rp = ROOM / "room.json"
        try:
            rp.write_text(write_camera(rp.read_text(), name, camera_entry(keep[k - 1], a.purpose or None), a.force))
        except FileExistsError as e:
            sys.exit(str(e))
        print(f"room.json cameras[{name!r}] = candidate {k}: {json.dumps(camera_entry(keep[k - 1], a.purpose or None))}")
    if a.show:
        roomframe.show([png])


if __name__ == "__main__":
    main()
