# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Soft goods worked out from a few numbers, shared by both renderers: the `bedding` part (a made-up mattress: the
mattress, a duvet or coverlet over the top and down the sides and foot, pillows, an optional turned-down sheet, throw
and bedskirt), all derived from the mattress size so it always sits on the mattress, whatever frame is under it.
No Blender import: tools/blender_models.py turns the result into meshes and editor/src/bedding.js is the same maths
for the editor (keep the two in step; tests/test_bedding.py compares them).

Usage: `uv run tools/softgoods.py '{"size": [1.52, 2.03, 0.28]}'` prints what a bedding part builds (pieces, sizes,
the duvet's lowest point).
"""

import json
import math
import sys

# Bedding styles: cloth thickness `t`, edge roll radius `r`, fold depth where it hangs `ripple`, lumpiness on top
# `puff`, outward flare at the hem `flare`, and the defaults for `drop` and `foldBack`.
STYLES = {
    "duvet": {"t": 0.05, "r": 0.07, "ripple": 0.016, "puff": 0.007, "flare": 0.03, "drop": 0.25, "foldBack": 0.35, "pillowH": 0.15, "skew": 0.0},
    "coverlet": {"t": 0.012, "r": 0.025, "ripple": 0.005, "puff": 0.0015, "flare": 0.006, "drop": 0.3, "foldBack": 0.3, "pillowH": 0.13, "skew": 0.0},
    "rumpled": {"t": 0.04, "r": 0.08, "ripple": 0.026, "puff": 0.016, "flare": 0.05, "drop": 0.27, "foldBack": 0.5, "pillowH": 0.15, "skew": 0.12},
}
STYLE_ALIASES = {"tailored": "coverlet", "quilt": "coverlet", "casual": "rumpled"}
ROLES = {  # material role -> (part key naming the item's material, default colour)
    "duvet": ("material", "#ecebe6"), "sheet": ("sheet", "#f5f3ee"), "pillow": ("pillow", None), "accent": ("accent", None),
    "throw": ("throw", "#9a8e7e"), "skirt": ("skirt", None),
}
STEP = 0.025  # cloth grid spacing, metres


def style_of(p):
    name = STYLE_ALIASES.get(p.get("style", "duvet"), p.get("style", "duvet"))
    return name if name in STYLES else "duvet"


def material_refs(p):
    """Role -> the item's material reference (a `materials` name or "#rrggbb"), or None for the role's default.
    Pillows fall back to the sheet, accent pillows to the pillows, the skirt to the sheet."""
    refs = {role: p.get(key) if isinstance(p.get(key), str) else None for role, (key, _) in ROLES.items()}  # throw, skirt: true or a material
    refs["pillow"] = refs["pillow"] or refs["sheet"]
    refs["accent"] = refs["accent"] or refs["pillow"]
    refs["skirt"] = refs["skirt"] or refs["sheet"]
    return refs


def default_hex(role):
    return ROLES[role][1] or ROLES["sheet"][1]


def _wave(q):
    return 0.7 * math.sin(2 * math.pi * q / 0.37 + 0.7) + 0.3 * math.sin(2 * math.pi * q / 0.21 + 2.1)


def _pillows(w, d, h, n, st):
    """Pillow cushions (item-local, origin at the mattress base centre): a back row of one or two, then up to two in
    front, sized for the mattress width. Returns (parts, front edge y of the pillows)."""
    head = d / 2
    nb = 1 if n == 1 else 2
    pw = max(0.3, min(0.76, w - 0.12) if nb == 1 else min(0.92, (w - 0.06) / 2 - 0.02))
    pd, ph = max(0.3, min(0.5, pw * 0.72)), st["pillowH"]
    out, front = [], head
    tb = math.radians(35)  # back row leans on its back edge (against a headboard, a wall or nothing)
    yb = head - 0.02 - (pd / 2 * math.cos(tb) + ph / 2 * math.sin(tb))
    zb = h + 0.8 * (pd / 2 * math.sin(tb) + ph / 2 * math.cos(tb))
    xs = [0.0] if nb == 1 else [-(pw / 2 + 0.01), pw / 2 + 0.01]
    for i, x in enumerate(xs):
        out.append({"name": f"pillow {i + 1}", "size": [pw, pd, ph], "at": [x, yb, zb], "rot": [35, 0, 0], "puff": 0.9, "role": "pillow"})
    front = yb - (pd / 2 * math.cos(tb) + ph / 2 * math.sin(tb))
    nf = max(0, n - 2)
    if nf:
        fw = min(0.5, pw * 0.75)
        fd, fh = fw * 0.9, ph * 0.9
        tf = math.radians(25)
        yf = yb - 0.1 - 0.3 * (fd / 2 * math.cos(tf))
        zf = h + 0.8 * (fd / 2 * math.sin(tf) + fh / 2 * math.cos(tf)) + 0.02
        fx = [0.0] if nf == 1 else [-(fw / 2 + 0.02), fw / 2 + 0.02]
        for i, x in enumerate(fx):
            out.append({"name": f"accent pillow {i + 1}", "size": [fw, fd, fh], "at": [x, yf, zf], "rot": [25, 0, 0], "puff": 1.0, "role": "accent"})
        front = min(front, yf - (fd / 2 * math.cos(tf) + fh / 2 * math.sin(tf)))
    return out, front


class _Drape:
    """The cloth over a mattress: a flat top, a rolled edge of radius r and a hang down to the hem, mapped from a flat
    (s, y) grid so the sides and foot are one piece with rounded corners (offset surface around the top's rectangle)."""

    def __init__(self, w, d, h, st, drop, floor, ripple):
        t, r = st["t"], st["r"]
        clear = 0.3 * (r - t / 2) + 0.004  # so the roll clears the mattress's top edge
        self.t, self.r, self.ripple, self.puff, self.flare = t, r, ripple, st["puff"], st["flare"]
        self.zt = h + clear + t / 2  # mid-surface of the cloth on top
        xs, ys = w / 2 + clear + t / 2, -d / 2 - clear - t / 2  # where the hang hangs (sides, foot)
        self.a, self.yf = xs - r, ys + r  # the flat top's rectangle (|x| <= a, y >= yf)
        self.zh = max(h - drop, floor + 0.012 + t / 2)  # hem: never below the floor or the frame given as `floor`
        self.floor = floor
        fall = self.zt - self.zh
        if fall < r:  # a short drop: the cloth only rolls part way over the edge
            self.phi = math.acos(max(-1.0, min(1.0, (r - fall) / r)))
            self.vert = 0.0
        else:
            self.phi, self.vert = math.pi / 2, fall - r
        self.L = r * self.phi + self.vert  # arc length from the top's edge to the hem

    def profile(self, e):
        """(outward offset, z, outward normal (horizontal, vertical), hang 0..1, hem fraction 0..1) at arc length e
        past the top's edge."""
        r = self.r
        if e <= r * self.phi:
            th = e / r
            return r * math.sin(th), self.zt - r * (1 - math.cos(th)), (math.sin(th), math.cos(th)), math.sin(th), 0.0
        v = e - r * self.phi
        u = v / self.vert if self.vert > 1e-6 else 1.0
        return r + self.flare * u * u, self.zt - r - v, (1.0, 0.0), 1.0, u

    def point(self, s, y, lift=0.0, emax=None, droop=0.35):
        a, yf = self.a, self.yf
        cap = self.L if emax is None else min(emax, self.L)
        ex, ey = min(max(abs(s) - a, 0.0), cap), min(max(yf - y, 0.0), cap)
        e = math.hypot(ex, ey)
        if e > cap:  # beyond the hem only at the corners: the corner hangs a little lower, as cloth does
            e = cap + droop * (e - cap) if (emax is None and self.vert > 0) else cap
        bx, by = max(-a, min(a, s)), max(y, yf)
        if e < 1e-9:
            z = self.zt + lift + self.puff * (0.5 * math.sin(2 * math.pi * s / 0.47 + 1.3) * math.sin(2 * math.pi * y / 0.61 + 0.4)
                                              + 0.5 * math.sin(2 * math.pi * (s + 0.7 * y) / 0.83))
            return bx, by, z
        nx, ny = math.copysign(ex / e, s) if ex else 0.0, -ey / e
        o, z, (no, nz), hang, u = self.profile(e)
        if e > self.L:  # drooping corner below the hem line
            z -= e - self.L
        fold = self.ripple * hang * (0.35 + 0.65 * u) * (nx * nx * _wave(y) + ny * ny * _wave(s))
        o += fold + lift * no
        z = max(z + lift * nz, self.floor + self.t / 2 + 0.003)
        return bx + nx * o, by + ny * o, z

    def grid(self, y0, y1, lift=0.0, emax=None, skew=0.0):
        """Rows (one per s step, left to right) of points from the head edge y0 (skewed by `skew` across the width)
        down to y1, past the foot."""
        span = self.a + (self.L if emax is None else min(emax, self.L))
        cols = max(2, int(2 * span / STEP) + 1)
        n = max(2, int((y0 - y1) / STEP) + 1)  # the same count in every row, so the rows join into one sheet
        rows = []
        for c in range(cols):
            s = -span + 2 * span * c / (cols - 1)
            top = y0 - skew * (0.5 + 0.5 * max(-1.0, min(1.0, s / max(self.a, 1e-6))))
            rows.append([self.point(s, top + (y1 - top) * k / (n - 1), lift, emax) for k in range(n)])
        return rows


def bedding(p):
    """A `bedding` part's pieces in its own frame (origin at the mattress's base centre, `at`): `cushions` (the
    mattress and pillows, as cushion parts with a `role`) and `cloths` (duvet, turned-down sheet, throw, bedskirt:
    {name, role, rows, t}, rows as from drape_points: one list of (x, y, z) per step across)."""
    w, d, h = p["size"]
    st = STYLES[style_of(p)]
    floor = p.get("floor", 0.0) - p.get("at", (0, 0, 0))[2]  # item frame -> this part's frame
    drop = max(0.0, p.get("drop", st["drop"]))
    fold = max(0.0, p.get("foldBack", st["foldBack"]))
    n = int(max(0, min(4, p.get("pillows", 2))))
    ripple = p.get("ripple", st["ripple"])
    cushions = [{"name": "mattress", "size": [w, d, h], "at": [0, 0, h / 2], "puff": 0.15, "role": "sheet"}]
    pil, front = _pillows(w, d, h, n, st) if n else ([], d / 2 - 0.05)
    cushions += pil
    cloth = _Drape(w, d, h, st, drop, floor, ripple)
    y_head = front - (0.03 if n else 0.0)  # the duvet's top edge, just in front of the pillows
    if fold > 0:  # a turned-down band: the duvet starts a little higher and the band covers its top edge
        y_head = min(y_head + 0.04, d / 2 - 0.03)
    y_foot = cloth.yf - cloth.L
    cloths = [{"name": "duvet", "role": "duvet", "t": st["t"], "rows": cloth.grid(y_head, y_foot, skew=st["skew"])}]
    if fold > 0:
        band = min(fold, y_head - cloth.yf - 0.1)
        if band > 0.02:
            cloths.append({"name": "turned-down sheet", "role": "sheet", "t": 0.008,
                           "rows": cloth.grid(y_head + 0.005, y_head - band, lift=st["t"] / 2 + 0.006, skew=st["skew"])})
    if p.get("throw"):
        y0 = cloth.yf + 0.12 + 0.45
        cloths.append({"name": "throw", "role": "throw", "t": 0.018,
                       "rows": cloth.grid(y0, cloth.yf + 0.12, lift=st["t"] / 2 + 0.012, emax=min(0.22, max(cloth.L * 0.8, 0.03)))})
    if p.get("skirt") and floor < -0.05:  # a bedskirt from the mattress's base to the floor (sides and foot)
        cloths.append({"name": "bedskirt", "role": "skirt", "t": 0.004, "rows": _skirt(w, d, floor)})
    return {"cushions": cushions, "cloths": cloths}


def _skirt(w, d, floor):
    """A pleated skirt hanging from the mattress base just outside it, around the sides and the foot."""
    off, rc = 0.008, 0.03
    x0, y0, yh = w / 2 + off, -d / 2 - off, d / 2 - 0.02
    path = [(-x0, yh), (-x0, y0 + rc)]
    path += [(-x0 + rc - rc * math.cos(a), y0 + rc - rc * math.sin(a)) for a in (math.pi / 8 * k for k in range(1, 4))]
    path += [(-x0 + rc, y0), (x0 - rc, y0)]
    path += [(x0 - rc + rc * math.sin(a), y0 + rc - rc * math.cos(a)) for a in (math.pi / 8 * k for k in range(1, 4))]
    path += [(x0, y0 + rc), (x0, yh)]
    seg = [math.dist(path[i], path[i + 1]) for i in range(len(path) - 1)]
    total = sum(seg)
    n = max(2, int(total / 0.02) + 1)
    rows = []
    for k in range(n):
        q, i = total * k / (n - 1), 0
        while i < len(seg) - 1 and q > seg[i]:
            q -= seg[i]
            i += 1
        (xa, ya), (xb, yb) = path[i], path[i + 1]
        u = q / seg[i] if seg[i] else 0
        tx, ty = (xb - xa) / (seg[i] or 1), (yb - ya) / (seg[i] or 1)
        pleat = 0.007 * math.sin(2 * math.pi * total * k / (n - 1) / 0.12)
        x, y = xa + (xb - xa) * u, ya + (yb - ya) * u
        row = []
        for j in range(4):  # the top tucks in under the mattress; the pleats open towards the hem (outward normal (ty, -tx))
            f = j / 3
            o = pleat * f - 0.016 * (1 - f)
            row.append((x + ty * o, y - tx * o, 0.01 + (floor + 0.008 - 0.01) * f))
        rows.append(row)
    return rows


def lowest(cloth_rows):
    return min(z for row in cloth_rows for _, _, z in row)


if __name__ == "__main__":
    part = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {"size": [1.52, 2.03, 0.28]}
    out = bedding(part)
    print(f"style {style_of(part)}")
    for c in out["cushions"]:
        print(f"  {c['name']}: {[round(v, 3) for v in c['size']]} at {[round(v, 3) for v in c['at']]}")
    for c in out["cloths"]:
        xs = [x for row in c["rows"] for x, _, _ in row]
        ys = [y for row in c["rows"] for _, y, _ in row]
        print(f"  {c['name']}: x {min(xs):.3f}..{max(xs):.3f}, y {min(ys):.3f}..{max(ys):.3f}, lowest z {lowest(c['rows']):.3f}")
