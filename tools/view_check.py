# /// script
# requires-python = "==3.11.*"
# dependencies = ["bpy==4.5.*", "numpy<2", "pillow>=10.1"]
# ///
"""View check: what does each camera actually show, and does a today/proposal pair show the change?

Casts one ray per pixel of a small frame (default 160x100) through each room.json camera into the model (room.json
shell + a layout's furniture; no scan, no lighting, a few seconds) and sorts what it hits:
  * bare: walls, floor and ceiling with nothing in front (each wall plane, the floor and the ceiling counted apart);
  * items: layout items, each with its share of the frame;
  * features: doors, casings and fixtures (a fireplace, shelves, art), named after the room.json entry;
  * open: windows and glazed doors, openings into the next room, open sky.
It flags views a client can't learn from: one bare surface filling most of the frame (a camera aimed at a blank wall),
a frame of mostly bare shell, one item filling the frame, and a camera inside an item or right against one.

With --compare <other layout> (run `view-check <proposal> --compare <today>`) it also diffs the two layouts (items
added, removed, moved more than 10 cm or turned, retyped or restyled; the layouts' own fixtures and paint) and, per
view, says which changes each side shows and how many unchanged items, doors, windows and fixtures both show
("anchors", what a viewer orients by). A pair is flagged when the today side is mostly bare and shows none of the
changes, when neither side shows any change, or when the two share nothing to orient by.

Usage, from inside rooms/<room>/:
  uv run ../../tools/view_check.py <layout> [--compare <other layout>] [--views a,b] [--res 160x100]
      [--surface-max 0.6] [--bare-max 0.8] [--item-max 0.5] [--near 0.3] [--near-share 0.1] [--pair-bare 0.75]
      [--min-share 0.005] [--json out.json]

Prints a table and `CHECK <view>: <reason>` lines; always exits 0 (advice, not a gate). Run it before rendering a
report set, and move a flagged camera (wider, or aimed at the zone that changes) or show the proposal alone.
"""

import argparse
import copy
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roomframe

ROOM = Path(os.environ.get("ROOM", ".")).resolve()
# keys that don't change what an item looks like
NON_VISUAL = {"id", "x", "y", "rot", "z", "name", "note", "notes", "label", "description", "comment", "why", "link", "url", "price"}


# ---------------------------------------------------------------- layout diff (pure Python)


def _spec(it, catalog):
    return {**(catalog or {}).get(it.get("type"), {}), **it}


def _rot_delta(a, b):
    d = abs((a - b) % 360)
    return min(d, 360 - d)


def diff_layouts(before, after, catalog=None, move_tol=0.10, rot_tol=2.0, reid_dist=1.0):
    """Items that differ between two layouts, matched by id. Returns (changes, same): changes is a list of
    {"id", "change", "detail", "before", "after"} (change: added, removed, moved, changed; before/after: the item's id
    on each side or None), same is a list of (before_id, after_id) for items that didn't change. An item that only
    got a new id (same type, same place) counts as the same item, and one of the same type within `reid_dist` as moved."""
    A = {it["id"]: it for it in before.get("items", [])}
    B = {it["id"]: it for it in after.get("items", [])}
    changes, same = [], []
    for i in A.keys() & B.keys():
        a, b = A[i], B[i]
        dist = math.hypot(b["x"] - a["x"], b["y"] - a["y"])
        dz = abs(b.get("z", 0) - a.get("z", 0))
        drot = _rot_delta(a.get("rot", 0), b.get("rot", 0))
        if a.get("type") != b.get("type"):
            changes.append({"id": i, "change": "changed", "detail": f"type {a.get('type')} -> {b.get('type')}", "before": i, "after": i})
            continue
        keys = sorted(k for k in (a.keys() | b.keys()) - NON_VISUAL if a.get(k) != b.get(k))
        if dist > move_tol or dz > move_tol or drot > rot_tol:
            parts = [f"{dist:.2f} m"] if dist > move_tol else []
            parts += [f"up/down {dz:.2f} m"] if dz > move_tol else []
            parts += [f"turned {drot:.0f} deg"] if drot > rot_tol else []
            parts += [f"and {', '.join(keys)}"] if keys else []
            changes.append({"id": i, "change": "moved", "detail": " ".join(parts), "before": i, "after": i})
        elif keys:
            changes.append({"id": i, "change": "changed", "detail": ", ".join(keys), "before": i, "after": i})
        else:
            same.append((i, i))
    gone = [A[i] for i in sorted(A.keys() - B.keys())]
    new = [B[i] for i in sorted(B.keys() - A.keys())]
    for a in list(gone):  # a new id for the same thing in the same place
        for b in new:
            if (a.get("type") == b.get("type") and math.hypot(b["x"] - a["x"], b["y"] - a["y"]) <= move_tol
                    and _rot_delta(a.get("rot", 0), b.get("rot", 0)) <= rot_tol and abs(b.get("z", 0) - a.get("z", 0)) <= move_tol):
                same.append((a["id"], b["id"]))
                gone.remove(a)
                new.remove(b)
                break
    for a in sorted(gone, key=lambda a: a["id"]):  # a new id for the same type moved a little: one item, moved
        near = [b for b in new if b.get("type") == a.get("type") and math.hypot(b["x"] - a["x"], b["y"] - a["y"]) <= reid_dist]
        if near:
            b = min(near, key=lambda b: math.hypot(b["x"] - a["x"], b["y"] - a["y"]))
            changes.append({"id": b["id"], "change": "moved", "detail": f"{math.hypot(b['x'] - a['x'], b['y'] - a['y']):.2f} m (was {a['id']})", "before": a["id"], "after": b["id"]})
            gone.remove(a)
            new.remove(b)
    changes += [{"id": a["id"], "change": "removed", "detail": _spec(a, catalog).get("name", a.get("type", "")), "before": a["id"], "after": None} for a in gone]
    changes += [{"id": b["id"], "change": "added", "detail": _spec(b, catalog).get("name", b.get("type", "")), "before": None, "after": b["id"]} for b in new]
    order = {"added": 0, "removed": 1, "moved": 2, "changed": 3}
    changes.sort(key=lambda c: (order[c["change"]], c["id"]))
    return changes, sorted(same)


def diff_shell(room, before, after):
    """Fixtures and paint that differ between two layouts (their own `fixtures` and `materials` over room.json's):
    changes with ids "fixture:<id>" and "paint:<material key>"."""
    rb = roomframe.apply_layout_fixtures(copy.deepcopy(room), before)
    ra = roomframe.apply_layout_fixtures(copy.deepcopy(room), after)
    fb = {f.get("id"): f for f in rb.get("fixtures", []) if f.get("id")}
    fa = {f.get("id"): f for f in ra.get("fixtures", []) if f.get("id")}
    out = []
    for i in sorted(fb.keys() | fa.keys()):
        if fb.get(i) != fa.get(i):
            kind = "added" if i not in fb else "removed" if i not in fa else "changed"
            out.append({"id": f"fixture:{i}", "change": kind, "detail": "fixture", "before": f"fixture:{i}" if i in fb else None, "after": f"fixture:{i}" if i in fa else None})
    mb, ma = rb.get("materials") or {}, ra.get("materials") or {}
    for k in sorted(mb.keys() | ma.keys()):
        if mb.get(k) != ma.get(k):
            out.append({"id": f"paint:{k}", "change": "changed", "detail": "material", "before": f"paint:{k}", "after": f"paint:{k}"})
    return out


# ---------------------------------------------------------------- what a view shows (pure Python)


def summarize(rays, near=0.3):
    """rays: (category, key, distance) per ray; category is bare / item / feature / open. Returns shares of the frame
    by category, by bare surface (plane), by item and by feature, each item's share closer than `near`, and each bare
    surface's median distance."""
    n = max(len(rays), 1)
    cats, planes, items, feats, close, dists = {}, {}, {}, {}, {}, {}
    for cat, key, d in rays:
        cats[cat] = cats.get(cat, 0) + 1
        bucket = {"bare": planes, "item": items, "feature": feats}.get(cat)
        if bucket is not None:
            bucket[key] = bucket.get(key, 0) + 1
        if cat == "bare":
            dists.setdefault(key, []).append(d)
        if cat == "item" and d < near:
            close[key] = close.get(key, 0) + 1
    share = lambda m: dict(sorted(((k, round(v / n, 3)) for k, v in m.items()), key=lambda kv: -kv[1]))
    return {"bare": round(cats.get("bare", 0) / n, 3), "items": round(cats.get("item", 0) / n, 3),
            "features": round(cats.get("feature", 0) / n, 3), "open": round(cats.get("open", 0) / n, 3),
            "surfaces": share(planes), "item_shares": share(items), "feature_shares": share(feats), "near": share(close),
            "surface_dist": {k: round(sorted(v)[len(v) // 2], 2) for k, v in dists.items()}}


def pct(x):
    return f"{x * 100:.0f}%"


def view_flags(s, inside=(), opt=None):
    """Plain-language problems with one side of a view (a summarize() result); inside: ids of items the camera is in."""
    o = {"surface_max": 0.6, "bare_max": 0.8, "item_max": 0.5, "near": 0.3, "near_share": 0.1, **(opt or {})}
    out = [f"camera is inside {i}" for i in inside]
    for i, v in s["near"].items():
        if v >= o["near_share"] and i not in inside:
            out.append(f"{i} is within {o['near']:.1f} m of the lens ({pct(v)} of the frame)")
    if s["item_shares"]:
        i, v = next(iter(s["item_shares"].items()))
        if v >= o["item_max"]:
            out.append(f"one item fills {pct(v)} of the frame ({i})")
    if s["surfaces"]:
        k, v = next(iter(s["surfaces"].items()))
        if v >= o["surface_max"]:
            out.append(f"{pct(v)} of the frame is one bare surface ({k}, {s['surface_dist'].get(k, 0):.1f} m away)")
        elif s["bare"] >= o["bare_max"]:
            out.append(f"{pct(s['bare'])} of the frame is bare walls, floor and ceiling")
    return out


def change_visible(c, side, s, min_share):
    """Does one side of a view (summarize() result) show change c? side: "before" or "after"."""
    key = c[side]
    if key is None:
        return False
    if key.startswith("paint:"):
        what = key.split(":", 1)[1]
        if what in ("floor", "ceiling"):
            return s["surfaces"].get(what, 0) >= 0.05
        return sum(v for k, v in s["surfaces"].items() if k not in ("floor", "ceiling")) >= 0.1
    if key.startswith("fixture:"):
        return s["feature_shares"].get(key, 0) >= min_share
    return s["item_shares"].get(key, 0) >= min_share


def pair_report(before, after, changes, same, opt=None, names=("today", "proposal")):
    """Compare both sides of one view: which changes each shows, the anchors both share, and the pair's flags."""
    o = {"pair_bare": 0.75, "min_share": 0.005, **(opt or {})}
    ms = o["min_share"]
    seen_b = [c["id"] for c in changes if change_visible(c, "before", before, ms)]
    seen_a = [c["id"] for c in changes if change_visible(c, "after", after, ms)]
    anchors = [b if a == b else f"{b}/{a}" for b, a in same if before["item_shares"].get(b, 0) >= ms and after["item_shares"].get(a, 0) >= ms]
    changed_feats = {c["id"] for c in changes}
    anchors += [k for k in before["feature_shares"] if k not in changed_feats and before["feature_shares"][k] >= ms and after["feature_shares"].get(k, 0) >= ms]
    if before["open"] >= ms and after["open"] >= ms:
        anchors.append("openings")
    shown = sorted(set(seen_b) | set(seen_a))
    flags = []
    if changes and not shown:
        flags.append("no changed item visible: this pair shows no difference")
    elif changes and not seen_b and before["bare"] >= o["pair_bare"]:
        flags.append(f"{names[0]} side is {pct(before['bare'])} bare walls, floor and ceiling and shows none of the {len(changes)} changed items")
    if not anchors and shown:
        flags.append("the two sides share no unchanged item, door, window or fixture to orient by")
    return {"changes_before": seen_b, "changes_after": seen_a, "changes_shown": shown, "anchors": anchors, "flags": flags}


# ---------------------------------------------------------------- ray casting (Blender)


def wall_names(outline):
    """A name per outline edge from its outward normal (plan labels): "north wall", or "north wall (y 3.80)" where
    several edges face the same way (a stepped wall, an alcove); "wall 3" for a slanted one."""
    names = []
    for i, a in enumerate(outline):
        b = outline[(i + 1) % len(outline)]
        ux, uy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(ux, uy) or 1
        nx, ny = uy / L, -ux / L  # outward (outline is counter-clockwise)
        if abs(nx) > 0.95:
            names.append(("east" if nx > 0 else "west", f"x {a[0]:.2f}"))
        elif abs(ny) > 0.95:
            names.append(("north" if ny > 0 else "south", f"y {a[1]:.2f}"))
        else:
            names.append((f"wall {i + 1}", ""))
    count = {}
    for n, _ in names:
        count[n] = count.get(n, 0) + 1
    return [n if n.startswith("wall") else f"{n} wall" + (f" ({at})" if count[n] > 1 else "") for n, at in names]


def _seg_dist(p, a, b):
    ax, ay, bx, by = a[0], a[1], b[0], b[1]
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / ((dx * dx + dy * dy) or 1)))
    return math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy)


def nearest_wall(room, p, names):
    out = room["outline"]
    k = min(range(len(out)), key=lambda i: _seg_dist(p, out[i], out[(i + 1) % len(out)]))
    return names[k]


def feature_at(room, p, z):
    """The door, window or fixture a shell point belongs to (named "door:<id>", "window:<id>", "fixture:<id>")."""
    best, bd = None, 0.45
    for kind in ("doors", "windows"):
        for k, d in enumerate(room.get(kind, [])):
            z0, z1 = (0, d.get("height", 2.1)) if kind == "doors" else (d.get("z0", 0), d.get("z1", 2.1))
            if not (z0 - 0.15 <= z <= z1 + 0.15):
                continue
            dist = _seg_dist(p, d["a"], d["b"])
            if dist < bd:
                best, bd = f"{kind[:-1]}:{d.get('id', k + 1)}", dist
    for k, f in enumerate(room.get("fixtures", [])):
        if f.get("kind") == "pool":
            x0, y0, x1, y1 = (f.get("rect") or [0, 0, 0, 0])
        elif "x0" in f:
            x0, x1, y0, y1 = f["x0"], f["x1"], f["y"] - f.get("depth", 0.3), f["y"] + f.get("depth", 0.3)
        elif "y0" in f:
            x0, x1, y0, y1 = f["x"] - f.get("depth", 0.3), f["x"] + f.get("depth", 0.3), f["y0"], f["y1"]
        else:
            continue
        m = 0.25
        if min(x0, x1) - m <= p[0] <= max(x0, x1) + m and min(y0, y1) - m <= p[1] <= max(y0, y1) + m:
            return f"fixture:{f.get('id', k + 1)}"
    return best or "feature"


def build_side(room, layout_slug):
    """Build the shell and a layout's items; return (layout, catalog, bvh, per-polygon (category, key)).
    Everything is converted to plain data, so the scene can be reset for the other side."""
    import sandbox_guard  # noqa: F401  (stops with advice where bpy would crash: Codex's macOS sandbox)

    import bpy

    from geometry_check import owner
    from mathutils.bvhtree import BVHTree

    import blender_models
    import blender_scene

    lp = ROOM / f"layouts/{layout_slug}.json"
    if not lp.exists():
        sys.exit(f"no layouts/{layout_slug}.json; layouts: {', '.join(sorted(p.stem for p in (ROOM / 'layouts').glob('*.json')))}")
    layout = json.loads(lp.read_text())
    room = roomframe.apply_layout_fixtures(copy.deepcopy(room), layout)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    coll = bpy.context.scene.collection
    blender_scene.build_room(room, coll)
    blender_models.LAMPS_ON = False
    blender_models.CEILING = 0.0
    catalog = blender_models.load_catalog(ROOM)
    blender_models.place_items(layout, catalog, coll, room)
    bpy.context.view_layer.update()
    names = wall_names(room["outline"])
    dg = bpy.context.evaluated_depsgraph_get()
    verts, polys, tags = [], [], []
    for ob in [o for o in bpy.data.objects if o.type == "MESH"]:
        who = owner(ob)
        ev = ob.evaluated_get(dg)
        me = ev.to_mesh()
        mw = ob.matrix_world
        base = len(verts)
        verts.extend(mw @ v.co for v in me.vertices)
        mats = [(s.material.name.split(".")[0] if s.material else "") for s in ob.material_slots]
        oname = ob.name.split(".")[0]
        for p in me.polygons:
            polys.append([base + i for i in p.vertices])
            if not who.startswith("shell:"):
                tags.append(("item", who))
                continue
            c = mw @ p.center
            nz = (mw.to_3x3() @ p.normal).normalized().z
            m = mats[p.material_index] if p.material_index < len(mats) else ""
            if oname.startswith("beyond") or m in ("glass", "pool_water"):
                tags.append(("open", "opening"))
            elif m in ("wall", "floor", "ceiling", "ceil_top") or m.startswith("ceil_"):
                f = feature_at(room, (c.x, c.y), c.z)
                if f.startswith(("door:", "window:")) and _wall_face_in_opening(room, (c.x, c.y), c.z):
                    tags.append(("feature", f))  # the jambs, head and sill of a door or window belong to it
                elif nz > 0.5 and c.z < 0.1:
                    tags.append(("bare", "floor"))
                elif nz < -0.5:
                    tags.append(("bare", "ceiling"))
                else:  # a wall, a soffit's side, the top of a low wall
                    tags.append(("bare", nearest_wall(room, (c.x, c.y), names)))
            else:
                tags.append(("feature", feature_at(room, (c.x, c.y), c.z)))
        ev.to_mesh_clear()
    bvh = BVHTree.FromPolygons(verts, polys, all_triangles=False)
    return layout, catalog, bvh, tags


def _wall_face_in_opening(room, p, z):
    """A wall face inside a door or window's span (its jamb, head or sill), as opposed to the wall beside it."""
    for kind in ("doors", "windows"):
        for d in room.get(kind, []):
            z1 = d.get("height", 2.1) if kind == "doors" else d.get("z1", 2.1)
            z0 = 0 if kind == "doors" else d.get("z0", 0)
            if z0 - 0.02 <= z <= z1 + 0.02 and _seg_dist(p, d["a"], d["b"]) < room.get("wallThickness", 0.12) + 0.03:
                ax, ay, bx, by = d["a"][0], d["a"][1], d["b"][0], d["b"][1]
                L2 = (bx - ax) ** 2 + (by - ay) ** 2 or 1
                t = ((p[0] - ax) * (bx - ax) + (p[1] - ay) * (by - ay)) / L2
                if -0.01 <= t <= 1.01:
                    return True
    return False


def cast_view(cam, bvh, tags, w, h):
    from mathutils import Vector

    eye = Vector(cam["eye"])
    rays = []
    for d in roomframe.camera_rays(cam, w, h):
        loc, _, i, dist = bvh.ray_cast(eye, Vector(tuple(d)), 60.0)
        rays.append(("open", "sky", math.inf) if loc is None else (*tags[i], dist))
    return rays


def inside_items(cam, bvh, tags):
    """Items the camera sits inside: from the eye, at least half of 14 rays (the axes and the diagonals) first hit the
    back of the same item's faces. A camera above a mattress or under an umbrella sees their front faces, so isn't."""
    from mathutils import Vector

    dirs = [Vector(d) for d in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))]
    dirs += [Vector((x, y, z)).normalized() for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)]
    count = {}
    for d in dirs:
        loc, nrm, i, _ = bvh.ray_cast(Vector(cam["eye"]), d, 60.0)
        if loc is not None and tags[i][0] == "item" and nrm.dot(d) > 0:
            count[tags[i][1]] = count.get(tags[i][1], 0) + 1
    return sorted(k for k, v in count.items() if v >= len(dirs) / 2)


# ---------------------------------------------------------------- report


def side_line(name, s):
    top_s = ", ".join(f"{k} {pct(v)}" for k, v in list(s["surfaces"].items())[:2]) or "-"
    top_i = ", ".join(f"{k} {pct(v)}" for k, v in list(s["item_shares"].items())[:4]) or "-"
    return f"  {name:28s} bare {pct(s['bare']):>4s}  items {pct(s['items']):>4s}  features {pct(s['features']):>4s}  open {pct(s['open']):>4s}  | surfaces: {top_s} | items: {top_i}"


def main():
    ap = argparse.ArgumentParser(description="What each camera shows, and whether a today/proposal pair shows the change.")
    ap.add_argument("layout")
    ap.add_argument("--compare", help="the other layout of a pair (e.g. today's): diff the two and check each view shows the change")
    ap.add_argument("--views", help="comma-separated room.json cameras (default: all)")
    ap.add_argument("--res", default="160x100", help="rays across x down (default 160x100)")
    ap.add_argument("--surface-max", type=float, default=0.6, help="flag a view when one bare surface fills this share")
    ap.add_argument("--bare-max", type=float, default=0.8, help="flag a view when bare walls, floor and ceiling fill this share")
    ap.add_argument("--item-max", type=float, default=0.5, help="flag a view when one item fills this share")
    ap.add_argument("--near", type=float, default=0.3, help="an item closer than this (m) to the lens is 'right against it'")
    ap.add_argument("--near-share", type=float, default=0.1, help="... flagged when it fills this share of the frame")
    ap.add_argument("--pair-bare", type=float, default=0.75, help="flag a pair whose compare side is this bare and shows no change")
    ap.add_argument("--min-share", type=float, default=0.005, help="an item counts as visible from this share of the frame")
    ap.add_argument("--json", help="write the per-view data here")
    a = ap.parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:])
    opt = {"surface_max": a.surface_max, "bare_max": a.bare_max, "item_max": a.item_max, "near": a.near, "near_share": a.near_share,
           "pair_bare": a.pair_bare, "min_share": a.min_share}
    room = roomframe.normalize_room(json.loads((ROOM / "room.json").read_text()))
    views = a.views.split(",") if a.views else list(room.get("cameras", {}))
    roomframe.check_views(room, views)
    w, h = (int(v) for v in a.res.split("x"))

    sides = [a.layout] + ([a.compare] if a.compare else [])
    data = {}
    for slug in sides:
        layout, catalog, bvh, tags = build_side(room, slug)
        per = {}
        for v in views:
            cam = room["cameras"][v]
            s = summarize(cast_view(cam, bvh, tags, w, h), a.near)
            s["inside"] = inside_items(cam, bvh, tags)
            s["flags"] = view_flags(s, s["inside"], opt)
            per[v] = s
        data[slug] = {"layout": layout, "catalog": catalog, "views": per}

    out = {"layout": a.layout, "compare": a.compare, "res": [w, h], "thresholds": opt, "views": {}}
    checks = []
    if a.compare:
        before, after = data[a.compare], data[a.layout]
        changes, same = diff_layouts(before["layout"], after["layout"], {**before["catalog"], **after["catalog"]})
        changes += diff_shell(room, before["layout"], after["layout"])
        out["changes"], out["same"] = changes, same
        print(f"View check: {a.layout} vs {a.compare} ({w}x{h} rays per view)\n")
        print(f"Changes ({len(changes)}):" if changes else "Changes: none (the two layouts are the same)")
        for c in changes:
            print(f"  {c['change']:8s} {c['id']:24s} {c['detail']}")
        print()
        for v in views:
            sb, sa = before["views"][v], after["views"][v]
            pr = pair_report(sb, sa, changes, same, opt, names=(a.compare, a.layout))
            print(f"{v}:")
            print(side_line(f"{a.compare} (compare)", sb))
            print(side_line(a.layout, sa))
            print(f"  changes shown: {', '.join(pr['changes_shown']) or 'none'}   anchors ({len(pr['anchors'])}): {', '.join(pr['anchors'][:8]) or 'none'}")
            for f in sb["flags"]:
                checks.append(f"CHECK {v}: {a.compare} side: {f}")
            for f in sa["flags"]:
                checks.append(f"CHECK {v}: {a.layout} side: {f}")
            checks += [f"CHECK {v}: {f}" for f in pr["flags"]]
            out["views"][v] = {a.compare: sb, a.layout: sa, "pair": pr}
    else:
        print(f"View check: {a.layout} ({w}x{h} rays per view)\n")
        for v in views:
            s = data[a.layout]["views"][v]
            print(f"{v}:")
            print(side_line(a.layout, s))
            checks += [f"CHECK {v}: {f}" for f in s["flags"]]
            out["views"][v] = {a.layout: s}
    print()
    print("\n".join(checks) if checks else "No CHECK items: every view shows something to look at" + (" and the change" if a.compare else "") + ".")
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=2, default=str) + "\n")
        print("wrote", a.json)


if __name__ == "__main__":
    main()
