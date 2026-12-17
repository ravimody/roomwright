"""Find the rooms of a RoomPlan scan from its walls (a helper of roomplan_import.py).

A RoomPlan scan is a set of wall segments, not a closed outline: a scan of one room gives one loop, a scan of a flat
gives several, and a scan somebody stopped early gives walls that don't close at all. Here the walls are joined into a
planar graph (ends pulled onto the walls they meet, walls split at T-junctions and crossings) and the graph's bounded
faces are the rooms. Each face keeps, for every edge, the scanned wall it lies on, so doors and windows go to their
own wall and nothing has to be projected onto "the nearest edge".

Where the walls leave a gap, a *closing guess* closes it: the stretch of a floor polygon that no wall stands on
(wall index GUESS), or a straight line between two loose wall ends (wall index LOOSE, which nothing backs). A floor
polygon is only believed when it has real area and most of its edge runs along scanned walls: three coincident
corners, or a floor that lies somewhere else, back nothing. The caller can tell how much of a room was actually
scanned, and how much of the rest a floor polygon supports.

Everything is plain floats and tuples (no numpy): the work is many tiny operations, and a damaged or hostile file with
hundreds of walls must still finish in well under a second.
"""

from __future__ import annotations

import itertools
import math

GUESS = -1  # wall index of an edge nobody scanned, drawn along a trusted floor polygon's edge
LOOSE = -2  # wall index of an edge nobody scanned and no floor polygon backs (two loose wall ends joined)
FLOOR_MIN_AREA = 1.0   # m2: a floor polygon smaller than this backs nothing
FLOOR_MIN_COVER = 0.5  # the share of a floor polygon's edge that must run along scanned walls for it to be believed
EPS = 0.02  # points closer than this are one graph node
SAME_LINE = 0.06  # metres: two wall pieces this close to one line, overlapping along it, are one wall scanned twice
SAME_LINE_SIN = 0.05  # and at most about 3 degrees apart
MAX_NODES = 6000  # a real scan has tens of nodes; more than this is a scribble of crossing walls


class TooComplex(ValueError):
    """The walls cross each other so often that this isn't a room scan."""


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1])


def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _pt_seg(p, a, b):
    """(distance from p to segment a-b, parameter of p's projection on the line: 0 at a, 1 at b)."""
    abx, aby = b[0] - a[0], b[1] - a[1]
    L2 = abx * abx + aby * aby
    if L2 == 0:
        return _dist(p, a), 0.0
    t = ((p[0] - a[0]) * abx + (p[1] - a[1]) * aby) / L2
    tc = 0.0 if t < 0 else 1.0 if t > 1 else t
    return math.hypot(p[0] - (a[0] + tc * abx), p[1] - (a[1] + tc * aby)), t


def _unit(a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy) or 1.0
    return (dx / n, dy / n)


def _line_x(p1, d1, p2, d2, min_sin=0.17):
    """Where two lines (point + unit direction) cross; None when they are less than about 10 degrees apart."""
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < min_sin:
        return None
    t = ((p2[0] - p1[0]) * d2[1] - (p2[1] - p1[1]) * d2[0]) / den
    return (p1[0] + t * d1[0], p1[1] + t * d1[1])


def area(poly) -> float:
    """Signed area: positive when counter-clockwise."""
    s = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        s += x1 * y2 - x2 * y1
    return s / 2


def inside(pt, poly) -> bool:
    x, y = float(pt[0]), float(pt[1])
    res = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1:
            res = not res
    return res


def _near_pairs(boxes, pad):
    """Index pairs (i < j) whose padded bounding boxes overlap: a sweep along x."""
    order = sorted(range(len(boxes)), key=lambda k: boxes[k][0])
    for oi, i in enumerate(order):
        bi = boxes[i]
        hi = bi[2] + pad
        for j in order[oi + 1:]:
            bj = boxes[j]
            if bj[0] > hi:
                break
            if bj[1] <= bi[3] + pad and bi[1] <= bj[3] + pad:
                yield (i, j) if i < j else (j, i)


def _bbox(s):
    (ax, ay), (bx, by) = s
    return (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))


def _one_wall(s, o) -> bool:
    """Do two wall pieces lie on one line (a few cm, a few degrees) and overlap along it?"""
    (a, b), (c, d) = (s, o) if _dist(*s) >= _dist(*o) else (o, s)
    u, v = _unit(a, b), _unit(c, d)
    if abs(u[0] * v[1] - u[1] * v[0]) > SAME_LINE_SIN:
        return False
    n = (-u[1], u[0])
    if max(abs((p[0] - a[0]) * n[0] + (p[1] - a[1]) * n[1]) for p in (c, d)) > SAME_LINE:
        return False
    t = sorted((p[0] - a[0]) * u[0] + (p[1] - a[1]) * u[1] for p in (c, d))
    return min(t[1], _dist(a, b)) - max(t[0], 0.0) >= EPS  # end to end, or apart, is not one wall scanned twice


def merge_overlaps(segs, labels):
    """Wall pieces that lie on one line and overlap along it (RoomPlan sometimes scans one wall as two pieces that
    run past each other) become one segment covering both. Without this the overlap is a dead end the outline has
    to walk back along, as if nobody had scanned it. Returns (segments, labels, {absorbed label: kept label}); the
    longest piece of each group keeps its label and its line. Pieces that only meet end to end are left for
    join_ends."""
    segs = [tuple(s) for s in segs]
    parent = list(range(len(segs)))

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    for i, j in _near_pairs([_bbox(s) for s in segs], SAME_LINE):
        if _one_wall(segs[i], segs[j]):
            parent[root(i)] = root(j)
    groups: dict[int, list[int]] = {}
    for k in range(len(segs)):
        groups.setdefault(root(k), []).append(k)
    if all(len(g) == 1 for g in groups.values()):
        return segs, list(labels), {}
    out, out_labels, alias = [], [], {}
    for k in range(len(segs)):  # keep the order of the first piece of each group
        g = groups[root(k)]
        if k != g[0]:
            continue
        keep = max(g, key=lambda m: _dist(*segs[m]))
        a, b = segs[keep]
        u = _unit(a, b)
        t = [(p[0] - a[0]) * u[0] + (p[1] - a[1]) * u[1] for m in g for p in segs[m]]
        lo, hi = min(t), max(t)
        out.append(((a[0] + u[0] * lo, a[1] + u[1] * lo), (a[0] + u[0] * hi, a[1] + u[1] * hi)))
        out_labels.append(labels[keep])
        alias.update({labels[m]: labels[keep] for m in g if m != keep})
    return out, out_labels, alias


def join_ends(segs, tol=0.30, fixed=0):
    """Pull every segment end onto the segment it meets (a corner or a T-junction) when it is within `tol`. The last
    `fixed` segments are met by others but never moved themselves."""
    n = len(segs)
    dirs = [_unit(a, b) for a, b in segs]
    out = [[a, b] for a, b in segs]
    near: dict[int, list[int]] = {}
    for i, j in _near_pairs([_bbox(s) for s in segs], tol):
        near.setdefault(i, []).append(j)
        near.setdefault(j, []).append(i)
    for i in range(n - fixed):
        s = segs[i]
        for e in (0, 1):
            E, best, bd = s[e], None, 0.0
            for j in near.get(i, ()):
                o = segs[j]
                dist, _ = _pt_seg(E, o[0], o[1])
                if dist > tol:
                    continue
                X = _line_x(s[0], dirs[i], o[0], dirs[j])
                if X is None:  # a collinear continuation: meet at the other segment's nearer end
                    X = o[0] if _dist(E, o[0]) < _dist(E, o[1]) else o[1]
                    if _dist(X, E) > tol:
                        continue
                d = _dist(X, E)
                if d <= 2 * tol and (best is None or d < bd):
                    best, bd = X, d
            if best is not None and _dist(best, s[1 - e]) > EPS:
                out[i][e] = best
    return [(a, b) for a, b in out]


def _bare_runs(floor, walls, reach=0.15, step=0.05, min_len=0.30):
    """The stretches of a floor polygon's edges that no wall stands on (within `reach`): the room's open or unscanned
    sides. Returns (segments, the share of the polygon's edge that walls do stand on)."""
    boxes = [_bbox(w) for w in walls]
    out = []
    on = total = 0
    for k in range(len(floor)):
        a, b = floor[k], floor[(k + 1) % len(floor)]
        L = _dist(a, b)
        if L < 1e-6:
            continue
        lo = (min(a[0], b[0]) - reach, min(a[1], b[1]) - reach, max(a[0], b[0]) + reach, max(a[1], b[1]) + reach)
        cand = [walls[i] for i, bx in enumerate(boxes) if bx[0] <= lo[2] and bx[2] >= lo[0] and bx[1] <= lo[3] and bx[3] >= lo[1]]
        n = max(1, math.ceil(L / step))
        covered = []
        for q in range(n + 1):
            t = q / n
            p = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
            covered.append(any(_pt_seg(p, w[0], w[1])[0] <= reach for w in cand))
        on += sum(covered) * L / (n + 1)
        total += L
        q = 0
        while q <= n:
            if covered[q]:
                q += 1
                continue
            r = q
            while r + 1 <= n and not covered[r + 1]:
                r += 1
            t0, t1 = max(0.0, (q - 1) / n), min(1.0, (r + 1) / n)  # reach back to the last covered sample
            if (t1 - t0) * L >= min_len:
                out.append(((a[0] + (b[0] - a[0]) * t0, a[1] + (b[1] - a[1]) * t0),
                            (a[0] + (b[0] - a[0]) * t1, a[1] + (b[1] - a[1]) * t1)))
            q = r + 1
    return out, (on / total if total > 0 else 0.0)


def floor_guesses(floor, walls) -> list:
    """The closing guesses a floor polygon backs: its bare runs, when the polygon can be believed (real area, and
    most of its edge along the scanned walls). Otherwise none."""
    fl = [(float(p[0]), float(p[1])) for p in floor]
    if len(fl) < 3 or abs(area(fl)) < FLOOR_MIN_AREA:
        return []
    runs, cover = _bare_runs(fl, walls)
    return runs if cover >= FLOOR_MIN_COVER else []


def _graph(segs, labels):
    """Nodes and labelled edges after splitting the segments at junctions and crossings."""
    len(segs)
    pts_on = [[s[0], s[1]] for s in segs]
    for i, j in _near_pairs([_bbox(s) for s in segs], EPS):
        a, b = segs[i]
        c, d = segs[j]
        for p in (c, d):  # an end of j on i
            dist, t = _pt_seg(p, a, b)
            if dist < EPS and -1e-9 <= t <= 1 + 1e-9:
                pts_on[i].append(p)
        for p in (a, b):
            dist, t = _pt_seg(p, c, d)
            if dist < EPS and -1e-9 <= t <= 1 + 1e-9:
                pts_on[j].append(p)
        d1, d2 = _sub(b, a), _sub(d, c)
        den = d1[0] * d2[1] - d1[1] * d2[0]
        if abs(den) > 1e-9:  # a proper crossing
            t = ((c[0] - a[0]) * d2[1] - (c[1] - a[1]) * d2[0]) / den
            u = ((c[0] - a[0]) * d1[1] - (c[1] - a[1]) * d1[0]) / den
            if 0.001 < t < 0.999 and 0.001 < u < 0.999:
                X = (a[0] + t * d1[0], a[1] + t * d1[1])
                pts_on[i].append(X)
                pts_on[j].append(X)
    if sum(len(p) for p in pts_on) > 4 * MAX_NODES:
        raise TooComplex("too many wall crossings")
    nodes: list[tuple[float, float]] = []
    grid: dict[tuple[int, int], list[int]] = {}

    def node(p):
        gx, gy = math.floor(p[0] / EPS), math.floor(p[1] / EPS)
        for cx in (gx - 1, gx, gx + 1):
            for cy in (gy - 1, gy, gy + 1):
                for k in grid.get((cx, cy), ()):
                    if _dist(p, nodes[k]) < EPS:
                        return k
        nodes.append((float(p[0]), float(p[1])))
        grid.setdefault((gx, gy), []).append(len(nodes) - 1)
        return len(nodes) - 1

    edges: dict[tuple[int, int], int] = {}
    for i, (a, b) in enumerate(segs):
        if _dist(a, b) < EPS:
            continue
        dx, dy = b[0] - a[0], b[1] - a[1]
        ids = [node(p) for p in sorted(pts_on[i], key=lambda p: (p[0] - a[0]) * dx + (p[1] - a[1]) * dy)]
        for u, v in itertools.pairwise(ids):
            if u == v:
                continue
            key = (min(u, v), max(u, v))
            # where a wall and a guess run together, keep the wall; a floor-backed guess beats a loose one
            if key not in edges or (edges[key] < 0 and labels[i] > edges[key]):
                edges[key] = labels[i]
    if len(nodes) > MAX_NODES:
        raise TooComplex("too many wall crossings")
    return nodes, edges


def _faces(nodes, edges):
    """Every face of the planar graph as a loop of directed edges [(u, v)], the face kept on the left."""
    nbr: dict[int, list[int]] = {}
    for u, v in edges:
        nbr.setdefault(u, []).append(v)
        nbr.setdefault(v, []).append(u)
    pos = {}
    for u, ring in nbr.items():
        ring.sort(key=lambda v: math.atan2(nodes[v][1] - nodes[u][1], nodes[v][0] - nodes[u][0]))
        for k, v in enumerate(ring):
            pos[(u, v)] = k
    seen, out = set(), []
    for u, ring0 in nbr.items():
        for v in ring0:
            if (u, v) in seen:
                continue
            loop, a, b = [], u, v
            while (a, b) not in seen:
                seen.add((a, b))
                loop.append((a, b))
                ring = nbr[b]
                a, b = b, ring[(pos[(b, a)] - 1) % len(ring)]  # the next edge clockwise from b->a
            out.append(loop)
    return out


def _strip_spurs(loop):
    """Remove dead-end walls walked out and back (a -> b -> a) from a face boundary."""
    out = []
    for e in loop:
        if out and out[-1] == (e[1], e[0]):
            out.pop()
        else:
            out.append(e)
    while len(out) >= 2 and out[0] == (out[-1][1], out[-1][0]):
        out = out[1:-1]
    return out


def _merge_collinear(poly, pieces, tol=0.015):
    """Drop corners that lie on the straight line between their neighbours; the merged edge keeps both edges' wall
    pieces. `pieces[k]` lists (wall index, length) along the edge that leaves corner k."""
    poly, pieces = list(poly), [list(p) for p in pieces]
    k = 0
    guard = 4 * len(poly) + 8
    while len(poly) > 3 and k < len(poly) and guard > 0:
        guard -= 1
        a, b, c = poly[k - 1], poly[k], poly[(k + 1) % len(poly)]
        dist, t = _pt_seg(b, a, c)
        if dist < tol and 0 < t < 1:
            pieces[k - 1] = pieces[k - 1] + pieces[k]
            poly.pop(k)
            pieces.pop(k)
            k = max(0, k - 1)
        else:
            k += 1
    return poly, pieces


def _close_loose_ends(segs, labels):
    """Without a floor polygon: join loose wall ends in pairs with guessed edges (through the corner their walls point
    at when there is one nearby, else straight)."""
    nodes, edges = _graph(segs, labels)
    deg: dict[int, list[int]] = {}
    for u, v in edges:
        deg.setdefault(u, []).append(v)
        deg.setdefault(v, []).append(u)
    loose = [u for u, vs in deg.items() if len(vs) == 1]
    extra = []
    while len(loose) >= 2:
        u = loose.pop(0)
        w = min(loose, key=lambda k: _dist(nodes[u], nodes[k]))
        loose.remove(w)
        pu, pw = nodes[u], nodes[w]
        X = _line_x(pu, _unit(nodes[deg[u][0]], pu), pw, _unit(nodes[deg[w][0]], pw))
        if X is not None and _dist(X, pu) > EPS and _dist(X, pw) > EPS and max(_dist(X, pu), _dist(X, pw)) < 1.5 * _dist(pu, pw):
            extra += [(pu, X), (X, pw)]
        elif _dist(pu, pw) > EPS:
            extra.append((pu, pw))
    return extra


def find_rooms(walls, floors=(), skip=(), min_area=1.5, tol=0.30) -> list[dict]:
    """The rooms enclosed by `walls` [(a, b)] (plan coordinates, metres), largest first.

    `floors` are floor polygons: where no wall stands on the edge of one that can be believed (floor_guesses), that
    stretch closes the room as a guess.
    `skip` lists wall indices to leave out (a "wall" that is really one wide opening between two spaces).
    Each room is {"poly": counter-clockwise corners, "pieces": per edge [(wall index, GUESS or LOOSE, length)],
    "area", "guessed": metres of its edge nobody scanned, "loose": the metres of those that no floor polygon backs,
    "walls": set of wall indices on its edge, "alias": {wall index merged into another: the wall it was merged into}}.
    """
    skip = set(skip)
    idx = [i for i in range(len(walls)) if i not in skip and _dist(walls[i][0], walls[i][1]) >= EPS]
    segs = [((float(walls[i][0][0]), float(walls[i][0][1])), (float(walls[i][1][0]), float(walls[i][1][1]))) for i in idx]
    segs, idx, alias = merge_overlaps(segs, idx)
    segs = join_ends(segs, tol)
    guesses = []
    for fl in floors:
        guesses += floor_guesses(fl, segs)
    if guesses:
        both = join_ends(segs + guesses, tol)  # guesses reach the walls they run up to
        rooms = _rooms_of(both, idx + [GUESS] * len(guesses), min_area)
    else:
        rooms = _rooms_of(segs, list(idx), min_area)
    if not rooms:  # the walls don't close: guess the missing sides from the loose ends
        labels = idx + [GUESS] * len(guesses)
        allsegs = segs + guesses
        extra = _close_loose_ends(allsegs, labels)
        if extra:
            rooms = _rooms_of(allsegs + extra, labels + [LOOSE] * len(extra), min_area)
    for r in rooms:  # a piece merged into a wall of this room is on its edge too (its doors and openings sit there)
        r["walls"] |= {k for k, v in alias.items() if v in r["walls"]}
        r["alias"] = {k: v for k, v in alias.items() if v in r["walls"]}
    return rooms


def _rooms_of(segs, labels, min_area):
    nodes, edges = _graph(segs, labels)
    rooms = []
    for loop in _faces(nodes, edges):
        loop = _strip_spurs(loop)
        if len(loop) < 3:
            continue
        poly = [nodes[u] for u, _ in loop]
        a = area(poly)
        if a <= min_area:  # the outside face is clockwise (negative); slivers and cupboards are too small
            continue
        pieces = [[(edges[(min(u, v), max(u, v))], _dist(nodes[u], nodes[v]))] for u, v in loop]
        poly, pieces = _merge_collinear(poly, pieces)
        rooms.append({"poly": poly, "pieces": pieces, "area": area(poly),
                      "guessed": sum(L for ps in pieces for w, L in ps if w < 0),
                      "loose": sum(L for ps in pieces for w, L in ps if w == LOOSE),
                      "walls": {w for ps in pieces for w, _ in ps if w >= 0}})
    rooms.sort(key=lambda r: -r["area"])
    return rooms


def perimeter(poly) -> float:
    return sum(_dist(poly[i], poly[(i + 1) % len(poly)]) for i in range(len(poly)))


def pole(poly, steps=28) -> tuple[float, float]:
    """A point well inside a polygon: the grid point farthest from its edges."""
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    best, bd = (sum(xs) / len(xs), sum(ys) / len(ys)), -1.0
    for i in range(steps + 1):
        for j in range(steps + 1):
            q = (min(xs) + (max(xs) - min(xs)) * i / steps, min(ys) + (max(ys) - min(ys)) * j / steps)
            if inside(q, poly):
                d = min(_pt_seg(q, poly[k], poly[(k + 1) % len(poly)])[0] for k in range(len(poly)))
                if d > bd:
                    best, bd = q, d
    return best
