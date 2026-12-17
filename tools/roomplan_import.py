# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy"]
# ///
"""Convert an Apple RoomPlan `CapturedRoom` (its Codable JSON) into a draft room.json and an as-scanned layout.

Usage, from inside rooms/<room>/ (or with --out):
  uv run ../../tools/roomplan_import.py <roomplan.json> [--name "Room name"] [--out DIR] [--force]

Writes room.json (outline, ceiling, doors, windows, openings, fixtures, assumed downlights, scenes) and
layouts/as-scanned.json (each scanned object as a generic catalog type at its scanned size). `roomwright import`
runs this on a room capture package (docs/PACKAGE.md) and also places the mesh and the photos; use this tool on its
own for a bare RoomPlan export.

RoomPlan works in ARKit world space: metres, y up, right-handed. Surfaces (walls, doors, windows, openings, floors)
and objects each carry a 4x4 `transform` (simd_float4x4, encoded as 16 floats column by column) whose translation is
the element's centre, and `dimensions` [x, y, z] in the element's own frame: a wall is [length, height, 0], an object
[width, height, depth], and an object's local +z is its front. Plan coordinates here are x = world x, y = -world z
(looking down, y "north"), then turned so the chosen room's main walls run along the axes and moved so the south-west
corner of its bounding box is the origin. The transform is kept in room.json `source` (rotationDeg, offset, floorY).

What the converter does, in order:
1. `parse`: read and check every element (finite numbers, sizes in metres, at most LIMIT elements of a kind).
2. `roomgraph.find_rooms`: the rooms are the closed loops of the wall graph; a multi-room scan keeps its largest room.
   Overlapping wall pieces (one wall scanned twice) are merged; a short unscanned stretch is closed along the floor
   polygon, and a room that is mostly guesswork is refused as partial.
3. Doors, windows and openings go on the edge that lies on their parent wall.
4. Objects keep RoomPlan's front and size, mapped to a generic type in shared/catalog.json.
5. Assumed ceiling downlights and two scenes (day, evening), so a room without windows isn't dark.

Open spaces (`space`): an open-plan area ("open") or an outdoor space ("outdoor") isn't a closed loop of walls. Its
edge comes from RoomPlan's floor, else a `boundary` the capture app recorded, else a hull of the mesh near the floor;
edges with a scanned wall along them stay walls and the rest are open sides. Indoors an open side is a wide cased
opening (`style: opening`, with the usual hint of the space beyond) under the scanned ceiling; outdoors it is a
`perimeter` element of kind `open`, the ceiling is `open` (no lid) and the sky is clear.

A scan that can't become a room raises `ScanError`, whose `reason` is one of no_walls, too_small, partial, invalid and
whose message says what to do. The returned notes say what was unusual about this scan (in metres and feet); the
full trail is in room.json `source.diagnostics`.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roomgraph

CATALOG = Path(__file__).resolve().parent.parent / "shared/catalog.json"

LIMIT = 400  # elements of one kind (walls, doors, objects, polygon corners...); the largest real scan has 20 walls
MAX_COORD = 1000.0  # metres from the ARKit origin
MAX_DIM = 100.0  # metres: anything longer isn't in metres
MIN_AREA = 2.0  # m2: smaller than this isn't a room
# A room is a partial scan when more than this share of its outline is a closing guess (no scanned wall there).
PARTIAL_MAX = 0.30
LOOSE_MAX = 1.0  # metres of guessed edge allowed where no floor polygon backs the guess (a corner gap)
# Storeys. Walls stand on one storey when their bases are within STOREY_SPAN of that storey's lowest wall (a step or
# a sunken room); the bound is on the whole group, not each neighbour, so walls at 0, 1.4 and 2.8 m never chain into
# one. A wall more than STOREY_SPAN but less than STOREY_MIN from a storey (a landing, a half level) is neither that
# storey nor a floor above it: a room whose closing guess runs along one is ambiguous, and refused as partial.
STOREY_SPAN = 0.5
STOREY_MIN = 2.0
FIT_NOISE = 0.03  # metres a scanned piece may be trimmed to fit its alcove: scan noise, well inside the 2 in tolerance
CENTRE_OUT = 0.05  # metres a kept piece's centre may lie past the wall line (drift); farther is the next room's
MIN_CEILING, MAX_CEILING = 1.8, 8.0
DOUBLE_DOOR, WIDE_DOOR = 1.2, 1.83  # metres: wider than the first is a pair of leaves, than the second an open doorway

MESSAGES = {
    "no_walls": "No walls were found in this scan. Scan the room again and point the phone at every wall.",
    "too_small": "This scan is smaller than a room. Scan the whole room, from wall to wall.",
    "partial": "Only part of the room was scanned. Scan again and go all the way around, wall by wall.",
    "invalid": "This scan file is damaged or isn't a room scan. Scan the room again.",
    "no_floor": "The scan has no floor to take the space's edge from. Scan again and point the phone at the floor "
                "all the way to the space's edges.",
}


class ScanError(ValueError):
    """A scan that can't become a room. `reason` is one of MESSAGES; str(e) says what to do, in plain words."""

    def __init__(self, reason: str, message: str | None = None):
        super().__init__(message or MESSAGES[reason])
        self.reason = reason


class _Bad(Exception):
    """One element has numbers we can't use."""


# ---------- parsing ----------

def _nums(v, n) -> np.ndarray:
    """n finite numbers, or _Bad. Strings such as "NaN" (Swift's non-conforming float encoding) count as numbers."""
    try:
        a = np.asarray(v, dtype=float).ravel()
    except (TypeError, ValueError):
        raise _Bad from None
    if a.size != n or not np.isfinite(a).all():
        raise _Bad
    return a


def mat4(t) -> np.ndarray:
    """A RoomPlan transform as a 4x4 numpy matrix. simd_float4x4 encodes as its four columns in order (16 numbers, or
    a list of 4 columns)."""
    try:
        return _nums(t, 16).reshape(4, 4).T  # column-major -> row-major
    except _Bad:
        raise ValueError("not a 4x4 transform of finite numbers") from None


def category(c) -> tuple[str, dict]:
    """("door", {"isOpen": true}) from {"door": {"isOpen": true}}; also accepts a bare string."""
    if isinstance(c, str):
        return c, {}
    if isinstance(c, dict) and c:
        k = next(iter(c))
        v = c[k]
        return str(k), (v if isinstance(v, dict) else {})
    return "unknown", {}


def attributes(o) -> list[str]:
    """RoomPlan object attributes (iOS 17+) flattened to strings such as 'ChairType.dining'."""
    out = []
    attrs = o.get("attributes") or []
    if isinstance(attrs, dict):  # the observed encoding: {"ChairType": "dining", "ChairArmType": "missing"}
        return [f"{k}.{next(iter(v)) if isinstance(v, dict) and v else v}" for k, v in attrs.items()]
    if not isinstance(attrs, list):
        return out
    for a in attrs:
        if isinstance(a, str):
            out.append(a)
        elif isinstance(a, dict):
            for k, v in a.items():
                out.append(f"{k}.{next(iter(v)) if isinstance(v, dict) and v else v}")
    return out


@dataclass
class Element:
    kind: str  # wall | door | window | opening | floor | object
    cat: str
    detail: dict
    m: np.ndarray
    dims: np.ndarray
    ident: str = ""
    parent: str | None = None
    corners: list = field(default_factory=list)
    attrs: list = field(default_factory=list)
    confidence: str = ""
    curved: bool = False

    @property
    def center(self):
        return self.m[:3, 3]

    def axis(self, i):
        v = self.m[:3, i]
        n = np.linalg.norm(v)
        return v / n if n else v


GROUPS = [("walls", "wall"), ("doors", "door"), ("windows", "window"), ("openings", "opening"), ("floors", "floor"),
          ("objects", "object")]
STRUCTURAL = ("wall", "floor")  # a bad one of these spoils the room; a bad door or object is only left out


def _has_scan(d) -> bool:
    return isinstance(d, dict) and bool(d.get("walls") or d.get("rooms"))


def _raw_groups(doc: dict, depth: int = 0) -> dict[str, list]:
    """The scan's element lists. A CapturedStructure without merged top-level arrays has its rooms merged here, each
    shared element (same identifier) once."""
    if not doc.get("walls") and isinstance(doc.get("rooms"), list) and doc["rooms"]:
        out: dict[str, list] = {key: [] for key, _ in GROUPS}
        seen = set()
        for r in doc["rooms"]:
            if not isinstance(r, dict) or depth > 2:
                raise ScanError("invalid")
            for key, items in _raw_groups(r, depth + 1).items():
                for e in items:
                    ident = (key, str(e["identifier"])) if isinstance(e, dict) and e.get("identifier") else None
                    if ident is not None and ident in seen:
                        continue
                    seen.add(ident)
                    out[key].append(e)
        return out
    out = {}
    for key, _ in GROUPS:
        items = doc.get(key) or []
        if not isinstance(items, list):
            raise ScanError("invalid")
        out[key] = items
    return out


def _element(e, kind) -> Element:
    """One checked element, or _Bad."""
    if not isinstance(e, dict):
        raise _Bad
    m = _nums(e.get("transform"), 16).reshape(4, 4).T
    dims = np.abs(_nums(e.get("dimensions", [0, 0, 0]), 3))
    if np.abs(m[:3, 3]).max() > MAX_COORD or dims.max() > MAX_DIM:
        raise _Bad
    if not all(0.5 < float(np.linalg.norm(m[:3, i])) < 2.0 for i in range(3)):  # a rotation, not a scale
        raise _Bad
    corners = e.get("polygonCorners") or []
    if not isinstance(corners, list) or len(corners) > LIMIT:
        raise _Bad
    corners = [_nums(q, 3).tolist() for q in corners]
    if corners and np.abs(np.asarray(corners)).max() > MAX_DIM:
        raise _Bad
    cat, detail = category(e.get("category", kind))
    conf, _ = category(e.get("confidence", ""))
    parent = e.get("parentIdentifier")
    return Element(kind=kind, cat=cat, detail=detail, m=m, dims=dims, ident=str(e.get("identifier", "")),
                   parent=str(parent) if parent else None, corners=corners, attrs=attributes(e), confidence=conf,
                   curved=bool(e.get("curve")))


def parse(doc: dict, log: list | None = None) -> list[Element]:
    """Every element of a CapturedRoom (or of all the rooms of a CapturedStructure) as checked Elements.

    Raises ScanError("invalid") for a file that isn't a scan, has more than LIMIT elements of a kind, or has a wall or
    floor with missing, non-finite or absurd numbers. A door, window, opening or object like that is left out (and
    counted in `log`)."""
    if not isinstance(doc, dict):
        raise ScanError("invalid")
    if not _has_scan(doc):  # a capture app's own wrapper around the Apple encoding
        inner = next((v for v in doc.values() if _has_scan(v)), None)
        if inner is not None:
            return parse(inner, log)
    out = []
    for (_key, kind), items in zip(GROUPS, _raw_groups(doc).values()):
        if len(items) > LIMIT:
            raise ScanError("invalid")
        for e in items:
            try:
                out.append(_element(e, kind))
            except _Bad:
                if kind in STRUCTURAL:
                    raise ScanError("invalid") from None
                if log is not None:
                    log.append(f"skipped an unreadable {kind}")
    return out


# ---------- geometry ----------

def to_plan(p) -> np.ndarray:
    """World (x, y, z) -> plan (x, y): y up in the world becomes looking down; -z is plan +y."""
    return np.array([p[0], -p[2]], dtype=float)


def dir_plan(v) -> np.ndarray:
    d = np.array([v[0], -v[2]], dtype=float)
    n = np.linalg.norm(d)
    return d / n if n else d


def rot2(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s], [s, c]])


def poly_area(pts) -> float:
    p = np.asarray(pts)
    x, y = p[:, 0], p[:, 1]
    return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def seg_dist(p, a, b):
    ab = b - a
    L2 = float(ab @ ab)
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, float((p - a) @ ab) / L2))
    return float(np.linalg.norm(p - (a + t * ab))), t


def dominant_angle(edges, window_deg: float = 2.0) -> float:
    """The main wall direction (mod 90 degrees) in radians: the direction with the most wall length within
    `window_deg` of it. A mode, not a mean, so one slanted wall can't turn the room off its square walls.
    `edges` are (direction angle in radians, length)."""
    edges = [(math.degrees(a) % 90.0, float(L)) for a, L in edges if L > 0]
    if not edges:
        return 0.0

    def diff(a, b):
        return (a - b + 45.0) % 90.0 - 45.0
    best, bs = edges[0][0], -1.0
    for a, _L in sorted(edges, key=lambda e: -e[1]):  # ties go to the longest wall
        s = sum(L2 for b, L2 in edges if abs(diff(b, a)) <= window_deg)
        if s > bs + 1e-9:
            best, bs = a, s
    near = [(diff(b, best), L) for b, L in edges if abs(diff(b, best)) <= window_deg]
    return math.radians(best + sum(d * L for d, L in near) / sum(L for _, L in near))


def snap_axis(pts, max_shift=0.03, tol_deg=6.0):
    """Make edges that are nearly horizontal or vertical exactly so, but only when no corner moves more than
    `max_shift`: a wall that is really 4 degrees off square stays as scanned (two passes)."""
    p = [np.array(q, dtype=float) for q in pts]
    n = len(p)
    for _ in range(2):
        for i in range(n):
            a, b = p[i], p[(i + 1) % n]
            d = b - a
            ang = abs(math.degrees(math.atan2(d[1], d[0]))) % 180
            if min(ang, 180 - ang) < tol_deg and abs(d[1]) / 2 <= max_shift:  # horizontal
                a[1] = b[1] = (a[1] + b[1]) / 2
            elif abs(ang - 90) < tol_deg and abs(d[0]) / 2 <= max_shift:
                a[0] = b[0] = (a[0] + b[0]) / 2
    return p


def _inside(pt, poly):
    return roomgraph.inside(pt, poly)


class _Outline:
    """A counter-clockwise polygon with vectorised nearest-edge and inside tests."""

    def __init__(self, pts):
        self.P = np.asarray(pts, float)
        self.Q = np.roll(self.P, -1, axis=0)
        self.AB = self.Q - self.P
        self.L = np.linalg.norm(self.AB, axis=1)
        self.U = self.AB / np.maximum(self.L, 1e-12)[:, None]
        self.N = np.stack([-self.U[:, 1], self.U[:, 0]], axis=1)  # inward normals (the room is on the left)
        self.n = len(self.P)

    def nearest(self, p):
        """(distance, edge index, parameter 0..1 along that edge) of the edge nearest to p."""
        ap = np.asarray(p, float) - self.P
        t = np.clip((ap * self.AB).sum(axis=1) / np.maximum(self.L ** 2, 1e-12), 0.0, 1.0)
        d = np.linalg.norm(ap - t[:, None] * self.AB, axis=1)
        k = int(np.argmin(d))
        return float(d[k]), k, float(t[k])

    def dist(self, p) -> float:
        return self.nearest(p)[0]

    def inside(self, p) -> bool:
        x, y = float(p[0]), float(p[1])
        y1, y2 = self.P[:, 1], self.Q[:, 1]
        x1, x2 = self.P[:, 0], self.Q[:, 0]
        cross = ((y1 > y) != (y2 > y)) & (x < (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1)
        return bool(np.count_nonzero(cross) % 2)

    def simple(self) -> bool:
        """No two non-adjacent edges cross."""
        P, Q, n = self.P, self.Q, self.n

        def side(a, b, c):
            return (c[..., 1] - a[..., 1]) * (b[..., 0] - a[..., 0]) - (b[..., 1] - a[..., 1]) * (c[..., 0] - a[..., 0])
        for i in range(n):
            a, b = P[i], Q[i]
            d1, d2 = side(P, Q, a), side(P, Q, b)
            d3, d4 = side(a, b, P), side(a, b, Q)
            hit = (d1 * d2 < -1e-12) & (d3 * d4 < -1e-12)
            hit[[i, (i + 1) % n, (i - 1) % n]] = False
            if hit.any():
                return False
        return True


def _fit_inside(ol: _Outline, c, ex, ez, w, d, margin=0.01):
    """Slide a w x d footprint (centre c, axes ex, ez) along wall normals until every corner is at least `margin`
    inside the outline. Returns (centre, True when it fits)."""
    c = np.array(c, float)
    for _ in range(8):
        worst = None
        for sx in (-1, 1):
            for sz in (-1, 1):
                q = c + ex * sx * w / 2 + ez * sz * d / 2
                dist, k, _ = ol.nearest(q)
                need = (margin - dist) if ol.inside(q) else (dist + margin)
                if need > 1e-6 and (worst is None or need > worst[0]):
                    worst = (need, k)
        if worst is None:
            return c, True
        c = c + ol.N[worst[1]] * worst[0]
    return c, False


# ---------- words ----------

def ft_in(m: float) -> str:
    """Feet and inches: 3.2 -> '10 ft 6 in'."""
    inch = round(m * 39.3701)
    ft, inch = divmod(inch, 12)
    if ft and inch:
        return f"{ft} ft {inch} in"
    return f"{ft} ft" if ft else f"{inch} in"


def length(m: float) -> str:
    """A length for the notes, metric first: 3.6 -> '3.6 m (11 ft 10 in)'."""
    return f"{m:.1f} m ({ft_in(m)})" if m >= 1 else f"{round(m * 100)} cm ({ft_in(m)})"


def area_words(m2: float) -> str:
    return f"{m2:.1f} m² ({round(m2 * 10.7639)} sq ft)"


def _count(n: int, one: str, many: str | None = None) -> str:
    words = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
    return f"{words[n] if n < len(words) else n} {one if n == 1 else (many or one + 's')}"


SECTION_NAMES = {"livingRoom": "living room", "diningRoom": "dining room", "bedroom": "bedroom", "kitchen": "kitchen",
                 "bathroom": "bathroom"}


# ---------- catalog mapping ----------

def load_catalog() -> dict:
    return json.loads(CATALOG.read_text())["items"]


def pick_type(cat: str, attrs: list[str], w: float, d: float, h: float, near_wall: bool, z: float = 0.0,
              kitchen: bool = False) -> str:
    """A catalog type for a RoomPlan object category, using its attributes (iOS 17+), size, the height of its base
    above the floor (`z`) and whether the room has kitchen appliances."""
    a = " ".join(attrs).lower()
    if cat == "bed":
        return "bed"
    if cat == "sofa":
        return "armchair" if "singleseat" in a or w < 1.1 else "sofa"
    if cat == "chair":
        if "swivel" in a or "office" in a or "chairlegtype.star" in a:
            return "desk_chair"
        if "dining" in a or "stool" in a or "chairarmtype.missing" in a or (w < 0.6 and d < 0.65 and h > 0.75):
            return "dining_chair"
        return "armchair"
    if cat == "table":
        if "coffee" in a or h < 0.52:
            return "coffee_table" if w * d > 0.2 else "side_table"
        if "circularelliptic" in a and h >= 0.65:
            return "dining_table_round"
        if h < 0.68 and w < 0.75:
            return "side_table"
        if near_wall and d < 0.85 and w < 1.9 and "dining" not in a:
            return "desk"
        return "dining_table"
    if cat == "storage":
        if z > 0.5:  # hangs on the wall: a wall cabinet or shelf, not a dresser in mid-air
            return "wall_cabinet"
        if kitchen and near_wall and 0.75 <= h <= 1.05 and "shelf" not in a:
            return "base_cabinet"
        if "shelf" in a or (h > 1.3 and d < 0.45):
            return "bookcase"
        if h > 1.3:
            return "wardrobe"
        if w < 0.75 and h < 0.8:
            return "nightstand"
        if h < 0.65:
            return "media_console"
        return "dresser"
    return {"television": "tv", "refrigerator": "refrigerator", "stove": "stove", "oven": "oven",
            "dishwasher": "dishwasher", "sink": "sink_cabinet", "toilet": "toilet", "bathtub": "bathtub",
            "washerDryer": "washer_dryer", "stairs": "stairs"}.get(cat, "storage_box")


KITCHEN = ("refrigerator", "stove", "oven", "dishwasher", "sink")

LABELS = {"bed": "Bed", "sofa": "Sofa", "armchair": "Armchair", "dining_chair": "Chair", "desk_chair": "Desk chair",
          "coffee_table": "Coffee table", "side_table": "Side table", "desk": "Desk", "dining_table": "Table",
          "bookcase": "Bookcase", "wardrobe": "Wardrobe", "nightstand": "Nightstand", "media_console": "Console",
          "dresser": "Dresser", "tv": "TV", "wall_cabinet": "Wall cabinet", "base_cabinet": "Base cabinet"}


# ---------- conversion ----------

DEFAULT_MATERIALS = {
    "wall": {"hex": "#E9E5DD", "roughness": 0.6, "note": "default until the photos give the real colour"},
    "ceiling": {"hex": "#F3F2EE", "roughness": 0.9},
    "trim": {"hex": "#F1F0EB", "roughness": 0.35},
    "baseboard": {"hex": "#F1F0EB", "roughness": 0.35},
    "floor": {"texture": "laminate_floor_02", "scale": 0.62, "hex": "#B08A62", "coat": 0.15,
              "note": "assumed wood until the photos or the person say what the floor is"},
}
DOWNLIGHT = {"lumens": 700, "kelvin": 2700, "beam": 110}  # the engine's stated default: a common LED downlight


def _split_rooms(segs, floors, virtual):
    """The scan's rooms. A "wall" that is one wide opening (RoomPlan draws a passage that way) doesn't divide the two
    spaces it stands between: they are one room."""
    try:
        found = roomgraph.find_rooms(segs, floors, min_area=0.5)
        skip = {w for w in virtual if sum(w in r["walls"] for r in found) >= 2}
        if skip:
            merged = roomgraph.find_rooms(segs, floors, skip=skip, min_area=0.5)
            if sum(r["area"] for r in merged) >= 0.9 * sum(r["area"] for r in found):
                return merged, skip
        return found, set()
    except roomgraph.TooComplex:
        raise ScanError("invalid") from None


def _storeys(bases: list[float]) -> list[list[int]]:
    """Wall indices grouped by storey, anchored to each storey's lowest wall base: a wall joins the storey when its
    base is within STOREY_SPAN of that anchor, else it starts the next storey. Lowest storey first."""
    order = sorted(range(len(bases)), key=lambda i: bases[i])
    out: list[list[int]] = []
    for i in order:
        if out and bases[i] - bases[out[-1][0]] <= STOREY_SPAN + 1e-9:
            out[-1].append(i)
        else:
            out.append([i])
    return [sorted(g) for g in out]


def _guessed_runs(room: dict) -> list[tuple[np.ndarray, np.ndarray]]:
    """The stretches of a room's outline that no scanned wall backs (closing guesses), as plan segments."""
    poly = [np.asarray(p, float) for p in room["poly"]]
    out = []
    for k, pieces in enumerate(room["pieces"]):
        a, b = poly[k], poly[(k + 1) % len(poly)]
        L = float(np.linalg.norm(b - a))
        u = (b - a) / L if L > 1e-9 else np.zeros(2)
        t = 0.0
        for w, piece in pieces:
            if w < 0:
                out.append((a + u * t, a + u * min(L, t + piece)))
            t += piece
    return out


def _along(seg, run, reach=0.2, min_overlap=0.3) -> bool:
    """Does a wall (plan segment) run along a stretch of outline: parallel, within `reach`, overlapping it?"""
    a, b = (np.asarray(p, float) for p in seg)
    p, q = run
    L = float(np.linalg.norm(q - p))
    if L < 1e-9 or float(np.linalg.norm(b - a)) < 1e-9:
        return False
    u = (q - p) / L
    n = np.array([-u[1], u[0]])
    if max(abs(float((a - p) @ n)), abs(float((b - p) @ n))) > reach:
        return False
    s0, s1 = sorted((float((a - p) @ u), float((b - p) @ u)))
    return min(s1, L) - max(s0, 0.0) >= min_overlap


def _weighted_quantile(pairs, q):
    pairs = sorted(pairs)
    tot = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= q * tot:
            return v
    return pairs[-1][0]


def _light_grid(ol: _Outline, spacing=1.8, most=24):
    """Positions for the assumed downlights: an even grid, at least 0.5 m from the walls."""
    lo, hi = ol.P.min(axis=0), ol.P.max(axis=0)
    span = hi - lo
    spacing = max(spacing, math.sqrt(float(span[0] * span[1]) / most))
    nx, ny = max(1, round(float(span[0]) / spacing)), max(1, round(float(span[1]) / spacing))
    pts = []
    for i in range(nx):
        for j in range(ny):
            q = lo + span * np.array([(i + 0.5) / nx, (j + 0.5) / ny])
            if ol.inside(q) and ol.dist(q) >= min(0.5, float(span.min()) / 4):
                pts.append([round(float(q[0]), 2), round(float(q[1]), 2)])
    if not pts:
        q = roomgraph.pole([tuple(p) for p in ol.P])
        pts = [[round(q[0], 2), round(q[1], 2)]]
    return pts


SPACES = ("room", "open", "outdoor")
OPEN_MIN = 0.3  # metres: a gap in the scanned walls shorter than this is scan noise, not an open side
OUTDOOR_CAP = 6.0  # metres: the highest a piece may stand outdoors (no ceiling to cap it)


def _hull(pts) -> list[np.ndarray]:
    """Convex hull (counter-clockwise) of 2D points."""
    P = sorted({(round(float(x), 3), round(float(y), 3)) for x, y in pts})
    if len(P) < 3:
        return [np.array(q) for q in P]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lo, hi = [], []
    for q in P:
        while len(lo) >= 2 and cross(lo[-2], lo[-1], q) <= 0:
            lo.pop()
        lo.append(q)
    for q in reversed(P):
        while len(hi) >= 2 and cross(hi[-2], hi[-1], q) <= 0:
            hi.pop()
        hi.append(q)
    return [np.array(q, float) for q in lo[:-1] + hi[:-1]]


def _simplify(poly, tol=0.05) -> list[np.ndarray]:
    """Drop corners within `tol` of the line through their neighbours, one at a time, keeping at least 3."""
    P = [np.asarray(q, float) for q in poly]
    changed = True
    while changed and len(P) > 3:
        changed = False
        for i in range(len(P)):
            a, b, c = P[i - 1], P[i], P[(i + 1) % len(P)]
            ac = c - a
            L = float(np.linalg.norm(ac))
            off = float(np.linalg.norm(b - a)) if L < 1e-9 else abs(float(ac[0] * (b - a)[1] - ac[1] * (b - a)[0])) / L
            if off < tol:
                del P[i]
                changed = True
                break
    return P


def _open_outline(els, boundary, mesh_points, log) -> tuple[list[np.ndarray], str, float | None]:
    """The edge of an open space in the unturned plan frame, where it came from, and the floor's height (world y) if
    that source knows it: RoomPlan's largest floor, else the app's boundary polygon, else a hull of the mesh's points
    near its floor."""
    best = None
    for f in (f for f in els if f.kind == "floor" and len(f.corners) >= 3):
        poly = [to_plan((f.m @ np.array([*q, 1.0]))[:3]) for q in f.corners]
        a = abs(poly_area(np.array(poly)))
        if a >= MIN_AREA and (best is None or a > best[0]):
            best = (a, poly, float(f.center[1]))
    if best:
        return best[1], "floor", best[2]
    fl = boundary.get("floor") if isinstance(boundary, dict) else None
    if isinstance(fl, list) and len(fl) >= 3:
        try:
            pts = np.array([_nums(q, 3) for q in fl[:LIMIT]])
        except _Bad:
            raise ScanError("invalid") from None
        if np.abs(pts).max() > MAX_COORD:
            raise ScanError("invalid")
        return [to_plan(q) for q in pts], "boundary", float(np.median(pts[:, 1]))
    if mesh_points is not None and len(mesh_points) >= 3:
        pts = np.asarray(mesh_points, float).reshape(-1, 3)
        pts = pts[np.isfinite(pts).all(axis=1) & (np.abs(pts).max(axis=1) < MAX_COORD)]
        if len(pts) >= 3:
            fy = float(np.percentile(pts[:, 1], 2))
            low = pts[pts[:, 1] < fy + 0.25]
            log.append(f"edge from a hull of {len(low)} mesh points within 25 cm of the floor")
            return _simplify(_hull([to_plan(q) for q in low]), 0.05), "mesh", fy
    raise ScanError("no_floor")


def _intervals(spans, L, gap=OPEN_MIN) -> list[tuple[float, float]]:
    """Merge [s0, s1] spans along an edge of length L, bridging gaps under `gap` (also at the edge's ends)."""
    out: list[list[float]] = []
    for s0, s1 in sorted(spans):
        s0, s1 = max(0.0, s0), min(L, s1)
        if s1 <= s0:
            continue
        if out and s0 - out[-1][1] < gap:
            out[-1][1] = max(out[-1][1], s1)
        else:
            out.append([s0, s1])
    if out and out[0][0] < gap:
        out[0][0] = 0.0
    if out and L - out[-1][1] < gap:
        out[-1][1] = L
    return [(a, b) for a, b in out]


def _minus(span, cuts) -> list[tuple[float, float]]:
    """The parts of `span` outside every interval in `cuts`, each at least OPEN_MIN long."""
    parts = [span]
    for c0, c1 in cuts:
        parts = [q for a, b in parts for q in ((a, min(b, c0)), (max(a, c1), b)) if q[1] > q[0]]
    return [(a, b) for a, b in parts if b - a >= OPEN_MIN]


def _along_edge(ol, k, a, b, reach=0.3) -> tuple[float, float] | None:
    """Where the segment a-b runs along edge k (parallel within 10 degrees, both ends within `reach` of its line):
    its span along the edge, or None."""
    d = b - a
    Lw = float(np.linalg.norm(d))
    if Lw < 0.15 or abs(float(d[0] * ol.U[k][1] - d[1] * ol.U[k][0])) / Lw > 0.17:
        return None
    if max(abs(float((a - ol.P[k]) @ ol.N[k])), abs(float((b - ol.P[k]) @ ol.N[k]))) > reach:
        return None
    s0, s1 = sorted((float((a - ol.P[k]) @ ol.U[k]), float((b - ol.P[k]) @ ol.U[k])))
    s0, s1 = max(s0, 0.0), min(s1, float(ol.L[k]))
    return (s0, s1) if s1 - s0 >= 0.2 else None


def convert(doc: dict, name: str = "Scanned room", space: str = "room", boundary: dict | None = None,
            mesh_points=None) -> tuple[dict, dict, list[str]]:
    """CapturedRoom JSON -> (room.json, as-scanned layout, notes for the person). Raises ScanError.

    `space`: "room" (a closed room: its walls must close), "open" (an open-plan area: open sides where no wall was
    scanned) or "outdoor" (no ceiling, open sides, a clear sky). For open spaces, `boundary` ({"floor": [[x, y, z],
    ...], "open": [[[x, y, z], [x, y, z]], ...]}, ARKit world) and `mesh_points` (N x 3 mesh vertices, ARKit world) give
    the edge when RoomPlan has no floor; `doc` may then be None."""
    if space not in SPACES:
        raise ValueError(f"space must be one of {', '.join(SPACES)}")
    log: list[str] = []
    notes: list[str] = []
    els = parse(doc, log) if doc is not None or space == "room" else []
    walls = [e for e in els if e.kind == "wall" and e.dims[0] > 0.15 and np.linalg.norm(dir_plan(e.m[:3, 0])) > 0.5]
    if not walls and space == "room":
        raise ScanError("no_walls")
    skipped = len(log)
    opened = None
    if space != "room":
        opened = _open_outline(els, boundary, mesh_points, log)

    # ---- the rooms of the scan, in the unturned plan frame, one storey at a time ----
    segs = []
    for w in walls:
        c, d = to_plan(w.center), dir_plan(w.axis(0))
        segs.append((c - d * w.dims[0] / 2, c + d * w.dims[0] / 2))
    floor_els = [f for f in els if f.kind == "floor" and len(f.corners) >= 3]
    floor_polys = [[to_plan((f.m @ np.array([*q, 1.0]))[:3]) for q in f.corners] for f in floor_els]
    if sum(roomgraph.perimeter(f) for f in floor_polys) > 4 * MAX_DIM:
        raise ScanError("invalid")
    wall_index = {w.ident: i for i, w in enumerate(walls) if w.ident}
    open_len: dict[int, float] = {}
    for e in els:
        if e.kind == "opening" and e.parent in wall_index:
            open_len[wall_index[e.parent]] = open_len.get(wall_index[e.parent], 0.0) + float(e.dims[0])
    virtual = {i for i, L in open_len.items() if 0.8 * float(walls[i].dims[0]) <= L}
    if opened is not None:  # an open space: its edge is given; walls are matched to it below
        chosen = {"poly": opened[0], "walls": set(), "pieces": [], "alias": {}, "guessed": 0.0, "bare": 0.0, "level": 0}
        others, levels, merged_walls, storeys, bases = [], 1, set(), [], []
        if len(opened[0]) >= 3 and poly_area(np.array(opened[0])) < 0:
            chosen["poly"] = opened[0][::-1]
        log.append(f"open space ({space}): edge from the {opened[1]}")
    else:
        # walls of different storeys must not meet in one plan graph: a room upstairs would close, or split, one below
        found, merged_walls = [], set()
        bases = [float(w.center[1] - w.dims[1] / 2) for w in walls]
        storeys = _storeys(bases)
        for level, members in enumerate(storeys):
            lo, hi = min(bases[i] for i in members), max(bases[i] for i in members)
            fl = [p for f, p in zip(floor_els, floor_polys) if lo - 0.25 <= float(f.center[1]) <= hi + 0.25]
            local = {g: k for k, g in enumerate(members)}
            rooms_here, merged = _split_rooms([segs[i] for i in members], fl, {local[i] for i in virtual if i in local})
            for r in rooms_here:  # back to the scan's own wall numbers
                r["pieces"] = [[(members[w] if w >= 0 else w, L) for w, L in ps] for ps in r["pieces"]]
                r["walls"] = {members[w] for w in r["walls"]}
                r["alias"] = {members[k]: members[v] for k, v in r.get("alias", {}).items()}
                r["level"] = level
            found += rooms_here
            merged_walls |= {members[w] for w in merged}
        if not found:
            raise ScanError("partial")
        for r in found:
            r["bare"] = r["guessed"] / max(roomgraph.perimeter(r["poly"]), 1e-9)
        # a closing guess is believable where a floor polygon with real area backs that edge; anywhere else only a
        # corner gap is (the mere presence of a floor polygon backs nothing)
        real = [r for r in found if r["bare"] <= PARTIAL_MAX and r["loose"] <= LOOSE_MAX]
        if not real:
            raise ScanError("too_small" if max(r["area"] for r in found) < MIN_AREA else "partial")
        real.sort(key=lambda r: -r["area"])
        chosen = real[0]  # the largest
        if chosen["area"] < MIN_AREA:
            raise ScanError("too_small")
        # a closing guess along a wall that stands a little above or below this storey (a landing, a half level): that
        # wall may be this room's own, or not; either way the outline is a guess we can't stand behind. Once the scan has
        # such in-between walls, its levels aren't clean storeys, so a guess under any other level's wall is refused too
        mine = set(storeys[chosen["level"]])
        anchor = min(bases[i] for i in mine)
        between = [i for i, b in enumerate(bases) if STOREY_SPAN < abs(b - anchor) < STOREY_MIN]
        suspects = [i for i in range(len(walls)) if i not in mine] if between else []
        if any(_along(segs[i], run) for i in suspects for run in _guessed_runs(chosen)):
            log.append("a closing guess runs along a wall between storeys: ambiguous")
            raise ScanError("partial")
        others = [r for r in real[1:] if r["area"] >= MIN_AREA and r["level"] == chosen["level"]]
        levels = max(1, len({r["level"] for r in found}))  # storeys with a room on them; a lone landing wall isn't one
        log.append(f"{len(found)} closed loops on {levels} level{'s' if levels != 1 else ''}; kept the largest of "
                   f"{1 + len(others)} rooms on its level ({chosen['area']:.1f} m2, {chosen['bare']:.0%} of its edge guessed)")

    # ---- the room's frame: its main walls along the axes, origin at the south-west corner of its bounding box ----
    poly0 = [np.array(p) for p in chosen["poly"]]
    n = len(poly0)
    ang = dominant_angle([(math.atan2(*(poly0[(k + 1) % n] - poly0[k])[::-1]), float(np.linalg.norm(poly0[(k + 1) % n] - poly0[k])))
                          for k in range(n)])
    R = rot2(-ang)
    outline = snap_axis([R @ p for p in poly0])
    o = np.min(np.array(outline), axis=0)
    outline = [q - o for q in outline]
    ol = _Outline(outline)
    if n < 3 or poly_area(outline) < MIN_AREA:
        raise ScanError("too_small")
    span = np.ptp(ol.P, axis=0)
    if float(span.max()) > MAX_DIM or not ol.simple():
        raise ScanError("invalid")

    def S(p3):  # world point -> room plan
        return R @ to_plan(p3) - o

    open_sides: list[tuple[int, float, float]] = []  # (edge, from, to) with no wall: an open space's open sides
    if opened is not None:
        chosen["pieces"] = [[] for _ in range(ol.n)]
        forced: dict[int, list] = {}
        segs_open = boundary.get("open") if isinstance(boundary, dict) else None
        for seg in segs_open[:LIMIT] if isinstance(segs_open, list) else []:
            try:
                a3, b3 = (_nums(q, 3) for q in seg[:2])
            except (_Bad, TypeError, ValueError):
                log.append("skipped an unreadable open side in the boundary")
                continue
            a, b = S(a3), S(b3)
            for k in range(ol.n):
                if (sp := _along_edge(ol, k, a, b)) is not None:
                    forced.setdefault(k, []).append(sp)
        cover: dict[int, list] = {}
        for i, (a0, b0) in enumerate(segs):
            a, b = R @ a0 - o, R @ b0 - o
            for k in range(ol.n):
                if (sp := _along_edge(ol, k, a, b)) is not None:
                    cover.setdefault(k, []).append(sp)
                    chosen["pieces"][k].append((i, sp[1] - sp[0]))
                    chosen["walls"].add(i)
        for k in range(ol.n):
            L = float(ol.L[k])
            walled = _intervals(cover.get(k, []), L)
            for f0, f1 in forced.get(k, []):  # the app said this stretch is open, whatever RoomPlan called a wall
                walled = [q for a, b in walled for q in _minus((a, b), [(f0, f1)])] if walled else []
            open_sides += [(k, a, b) for a, b in _minus((0.0, L), walled)]

    def D(v3):
        return R @ dir_plan(v3)

    def r3(v):
        return [round(float(v[0]), 3), round(float(v[1]), 3)]

    # ---- heights ----
    mine = [walls[i] for i in sorted(chosen["walls"])] or (walls if space != "outdoor" else [])
    assumed_h = False
    if mine:
        floor_y = float(np.median([w.center[1] - w.dims[1] / 2 for w in mine]))
        near_floors = [float(f.center[1]) for f in els if f.kind == "floor" and abs(float(f.center[1]) - floor_y) < 0.3]
        if near_floors:
            floor_y = min(near_floors, key=lambda y: abs(y - floor_y))
        # RoomPlan under-reads a wall whose top it didn't see and never over-reads, so the ceiling is the height that
        # 80% of the wall length reaches or stays under, not the median
        wall_h = _weighted_quantile([(float(w.center[1] + w.dims[1] / 2 - floor_y), float(w.dims[0])) for w in mine], 0.8)
    else:  # an open space with no wall on its edge: the floor from its source, the height assumed
        objs_y = [float(e.center[1] - e.dims[1] / 2) for e in els if e.kind == "object"]
        floor_y = opened[2] if opened[2] is not None else (min(objs_y) if objs_y else 0.0)
        wall_h, assumed_h = 2.4 if space == "outdoor" else 2.6, True
        if space == "open":
            notes.append(f"No wall was scanned, so the ceiling is assumed to be {length(wall_h)} high.")
    if wall_h > MAX_CEILING:
        raise ScanError("invalid")
    if wall_h < MIN_CEILING:
        raise ScanError("partial", "The walls weren't scanned up to the ceiling. Scan again and tilt the phone up "
                                   "along each wall.")
    if any(w.curved for w in mine):
        notes.append("A curved wall is shown as a straight one.")
    if mine and space != "outdoor" and (any(len(w.corners) >= 3 for w in mine) or
            max(float(w.center[1] + w.dims[1] / 2 - floor_y) for w in mine) > wall_h + 0.4):
        notes.append(f"The ceiling looks sloped or stepped. It's shown flat, {length(wall_h)} high.")

    # ---- doors, windows and openings: each on the edge that lies on its parent wall ----
    edges_of: dict[int, list[int]] = {}
    for k, pieces in enumerate(chosen["pieces"]):
        for w, _ in pieces:
            if w >= 0:
                edges_of.setdefault(w, []).append(k)
    for w, kept in chosen.get("alias", {}).items():  # a wall piece merged into another: its doors sit on that edge
        edges_of.setdefault(w, []).extend(edges_of.get(kept, []))
    doors, windows = [], []
    taken: dict[int, list[tuple[float, float]]] = {}
    narrowed = lost = partition = 0
    nd = 0
    for kind in ("door", "window", "opening"):  # the earlier one keeps a contested stretch of wall
        for e in els:
            if e.kind != kind:
                continue
            c, width = S(e.center), float(e.dims[0])
            u = D(e.axis(0))
            pw = wall_index.get(e.parent) if e.parent else None
            if not -0.5 < float(e.center[1]) - floor_y < wall_h + 0.5:
                continue  # on another storey: nothing of this room
            if pw in merged_walls:
                continue  # the passage between two spaces that are one room here
            place = None  # (edge, position of the centre along it)
            if pw is not None:
                for k in edges_of.get(pw, []):
                    s = float((c - ol.P[k]) @ ol.U[k])
                    off = abs(float((c - ol.P[k]) @ ol.N[k]))
                    if -0.05 <= s <= ol.L[k] + 0.05 and off < 0.35:
                        place = (k, s)
                        break
            else:  # no parent recorded: only an edge it plainly lies on
                dd, k, t = ol.nearest(c)
                if dd <= 0.25 and abs(float(u @ ol.U[k])) > 0.9:
                    place = (k, t * float(ol.L[k]))
            if place is None:
                if ol.inside(c) and ol.dist(c) > 0.3:
                    partition += 1
                log.append(f"a {kind} isn't on this room's walls")
                continue
            k, s = place
            L = float(ol.L[k])
            s0, s1 = max(0.0, s - width / 2), min(L, s + width / 2)
            for t0, t1 in sorted(taken.get(k, [])):  # keep clear of the openings already on this wall
                if min(s1, t1) - max(s0, t0) > 0.01:
                    if s0 < t0 and (t0 - s0) >= (s1 - t1):
                        s1 = t0
                    else:
                        s0 = t1
            if any(min(s1, t1) - max(s0, t0) > 0.01 for t0, t1 in taken.get(k, [])):
                s1 = s0  # no free stretch of wall left for it
            top = float(e.center[1] + e.dims[1] / 2 - floor_y)
            bottom = float(e.center[1] - e.dims[1] / 2 - floor_y)
            z0, z1 = max(0.0, bottom), min(wall_h - 0.02, top)
            if (s1 - s0 < 0.3 and s1 - s0 < width - 0.05) or s1 - s0 < 0.05 or (z1 - z0 < 0.2 if kind == "window" else z1 < 1.2):
                lost += 1
                log.append(f"left out a {kind} {width:.2f} m wide ({s1 - s0:.2f} m free on its wall, z {bottom:.2f}-{top:.2f})")
                continue
            if s1 - s0 < width - 0.05:
                narrowed += 1
                log.append(f"a {kind} narrowed from {width:.2f} to {s1 - s0:.2f} m to fit its wall")
            taken.setdefault(k, []).append((s0, s1))
            pa, pb = ol.P[k] + ol.U[k] * s0, ol.P[k] + ol.U[k] * s1
            if kind == "window":
                windows.append({"id": f"win-{len(windows) + 1}", "name": f"Window {len(windows) + 1}", "a": r3(pa),
                                "b": r3(pb), "z0": round(z0, 3), "z1": round(z1, 3), "grid": [2, 2]})
                continue
            nd += 1
            dr = {"id": f"door-{nd}", "name": f"Door {nd}", "a": r3(pa), "b": r3(pb), "height": round(z1, 3),
                  "swing": "in", "hinge": "a"}
            if kind == "opening":
                dr.update(name=f"Opening {nd}", style="opening")
            elif s1 - s0 > WIDE_DOOR:  # a closet front, a slider or a glazed wall: not a leaf swinging through the room
                dr.update(name=f"Wide opening {nd}", style="opening",
                          note="RoomPlan calls this a door; it is too wide for one, so it is drawn as an open doorway")
            elif s1 - s0 > DOUBLE_DOOR:
                dr["leaves"] = 2
            if kind == "door" and isinstance(e.detail.get("isOpen"), bool):
                dr["scannedOpen"] = e.detail["isOpen"]
            doors.append(dr)
    perimeter = []
    open_len = 0.0
    for k, t0, t1 in open_sides:
        for a, b in _minus((t0, t1), sorted(taken.get(k, []))):
            if space == "open":  # a wide cased opening; a short return of wall stays at a corner
                a, b = a + (0.05 if a < 0.01 else 0.0), b - (0.05 if b > float(ol.L[k]) - 0.01 else 0.0)
            if b - a < OPEN_MIN:
                continue
            open_len += b - a
            pa, pb = r3(ol.P[k] + ol.U[k] * a), r3(ol.P[k] + ol.U[k] * b)
            j = len(perimeter) + 1
            if space == "outdoor":
                perimeter.append({"id": f"open-{j}", "name": f"Open side {j}", "a": pa, "b": pb, "kind": "open",
                                  "note": "No wall was scanned here. Ask what is there (a railing, a step down, a fence, a hedge) and set `kind`."})
            else:
                perimeter.append({"id": f"open-{j}", "name": f"Open side {j}", "a": pa, "b": pb,
                                  "height": round(wall_h - 0.02, 3), "style": "opening",
                                  "note": "No wall was scanned here: open to the rest of the home (a wide opening with a hint of the space beyond)"})
    if space == "open":
        doors += perimeter
        perimeter = []
    swings = any(d.get("style") != "opening" for d in doors)

    # ---- objects ----
    cat = load_catalog()
    objs = [e for e in els if e.kind == "object"]
    kitchen = any(e.cat in KITCHEN for e in objs)
    by_ident = {e.ident: e for e in objs if e.ident}
    sink_units = {e.parent for e in objs if e.cat == "sink" and e.parent in by_ident and by_ident[e.parent].cat == "storage"}
    items, fixtures, rules = [], [], []
    item_of: dict[str, dict] = {}
    counts: dict[str, int] = {}
    outside = other_floor = too_big = nudged = 0
    misfit: list[dict] = []
    raised: list[tuple[dict, float]] = []
    stairs_note = None
    for e in objs:
        c = S(e.center)
        w, h, d = (float(x) for x in e.dims)
        ex, ez = D(e.axis(0)), D(e.axis(2))
        if abs(float(ex @ ez)) > 0.2 or min(np.linalg.norm(ex), np.linalg.norm(ez)) < 0.5:  # a tilted or sheared box
            ex = np.array([ez[1], -ez[0]]) if np.linalg.norm(ez) > 0.5 else ex
            ez = np.array([-ex[1], ex[0]])
        z = float(e.center[1] - h / 2 - floor_y)
        dd, k, t = ol.nearest(c)
        cap = OUTDOOR_CAP if space == "outdoor" else wall_h
        if z < -0.3 or z > cap - 0.05:
            other_floor += levels == 1  # with several storeys that is said once, for the whole scan
            continue
        # a piece whose centre lies past the wall line stands in the next room (the line is the middle of the wall),
        # unless it is within scan drift of it and faces this room: it is left out, never pulled inside
        # (a fireplace or stairs is part of the wall it was scanned in: it keeps the wider band)
        reach = 0.3 if e.cat in ("fireplace", "stairs") else CENTRE_OUT
        if not ol.inside(c) and (dd > reach or float(ez @ ol.N[k]) < -0.3):
            outside += dd < 1.0
            continue
        if min(w, d, h) < 0.02:
            log.append(f"left out a {e.cat} with no size")
            continue
        z = max(z, 0.0)
        if e.cat == "fireplace":
            fx = _fireplace(ol, c, w, h, len([f for f in fixtures if f.get("kind") == "fireplace"]))
            if fx:
                fixtures.append(fx)
            else:
                notes.append("A fireplace on an angled wall was left out.")
            continue
        if e.cat == "stairs":
            fx, rule = _stairs(ol, c, ex, ez, w, d, min(z + h, wall_h - 0.02), len(rules))
            rules.append(rule)
            if fx:
                fixtures.append(fx)
            stairs_note = "The stairs are shown as a fixed block." if fx else "The stairs aren't drawn; their place is kept clear."
            continue
        if e.cat == "sink" and e.parent in sink_units:
            continue  # the basin of the cabinet below it, which becomes the sink cabinet
        if max(w, d) > float(span.max()) + 0.3:
            too_big += 1
            continue
        if z + h > cap - 0.02:
            h = cap - z - 0.02
        # RoomPlan's local +z is the front: it points into the room for wall-backed pieces and at the table for chairs
        back_k = ol.nearest(c - ez * d / 2)
        near_wall = min(back_k[0], ol.dist(c + ez * d / 2)) < 0.35
        rot = math.degrees(math.atan2(ez[0], -ez[1])) % 360
        target = None
        if back_k[0] < 0.35:  # it stands against this wall: square it to the wall when it is within 10 degrees
            nrm = ol.N[back_k[1]]
            target = math.degrees(math.atan2(nrm[0], -nrm[1]))
        for base, tol in ((target, 10.0), (0.0, 3.0)):
            if base is None:
                continue
            snapped = (base + round((rot - base) / 90) * 90) % 360
            if abs(((rot - snapped + 180) % 360) - 180) < tol:
                rot = snapped
                break
        r = math.radians(rot)
        ez = np.array([math.sin(r), -math.cos(r)])
        ex = np.array([ez[1], -ez[0]])
        if e.cat == "sink" and z > 0.3:  # RoomPlan's sink is the basin: draw the unit down to the floor
            h, z = z + h, 0.0
        # the measured size is kept: it decides what fits when the piece is moved. Only scan noise (3 cm) is trimmed
        # to seat a box in its alcove; a piece bigger than that stays as measured and is named to the person
        tight = False
        for trim in (0.0, FIT_NOISE):
            c2, ok = _fit_inside(ol, c, ex, ez, max(w - trim, 0.02), max(d - trim, 0.02))
            if ok:
                c, w, d = c2, max(w - trim, 0.02), max(d - trim, 0.02)
                break
        else:
            c2 = _fit_inside(ol, c, ex, ez, w, d)[0]
            c = c2 if ol.inside(c2) else c
            tight = True
            log.append(f"a {e.cat} {w:.2f} x {d:.2f} m doesn't fit inside the outline where it was scanned; kept at "
                       "its measured size")
        nudged += float(np.linalg.norm(c - S(e.center))) > 0.05
        typ = "sink_cabinet" if e.ident in sink_units else pick_type(e.cat, e.attrs, w, d, h, near_wall, z, kitchen)
        parent = by_ident.get(e.parent) if e.parent else None
        if typ == "armchair" and e.cat == "chair" and parent is not None and parent.cat == "table" \
                and sum(o.parent == e.parent and o.cat == "chair" for o in objs) >= 3:
            typ = "dining_chair"  # one of several chairs round a table
        scan_h = h
        if typ == "bed":
            h = min(max(h, float(cat.get("bed", {}).get("h", h))), cap - 0.02)  # the scan sees the mattress only
        if typ not in cat:
            typ = "storage_box"
        counts[typ] = counts.get(typ, 0) + 1
        iid = typ.replace("_", "-") + (f"-{counts[typ]}" if counts[typ] > 1 else "")
        it = {"id": iid, "type": typ, "x": round(float(c[0]), 3), "y": round(float(c[1]), 3), "rot": round(rot, 1),
              "w": round(w, 3), "d": round(d, 3), "h": round(h, 3)}
        if z > 0.12:
            it["z"] = round(z, 3)
        if e.attrs:
            it["scanAttributes"] = e.attrs
        it["label"] = LABELS.get(typ, cat.get(typ, {}).get("name", typ))
        if h > scan_h:
            raised.append((it, scan_h))
        if tight:
            misfit.append(it)
        items.append(it)
        if e.ident:
            item_of[e.ident] = it
    for e in objs:  # the two boxes of an L-shaped sofa are one piece
        if e.cat == "sofa" and e.parent in item_of and e.ident in item_of and by_ident[e.parent].cat == "sofa":
            group = item_of[e.parent].setdefault("group", item_of[e.parent]["id"])
            item_of[e.ident]["group"] = group
            _abut(item_of[e.parent], item_of[e.ident])
    _group_sectionals(items)
    for it, scan_h in raised:  # a bed's headboard height must not reach into a shelf hung above the bed
        x0, y0, x1, y1 = _bounds(it)
        for other in items:
            oz = other.get("z", 0.0)
            if other is not it and scan_h <= oz < it["h"]:
                a0, b0, a1, b1 = _bounds(other)
                if a0 < x1 and x0 < a1 and b0 < y1 and y0 < b1:
                    it["h"] = round(max(scan_h, oz - 0.02), 3)

    # ---- lights: RoomPlan records none, so assume ordinary ceiling downlights ----
    area = poly_area(outline)
    glass = sum(math.dist(w["a"], w["b"]) * (w["z1"] - w["z0"]) for w in windows)
    lights = {"kelvin": 2700, "recessed": _light_grid(ol), "downlights": dict(DOWNLIGHT), "assumed": True,
              "note": "Assumed: RoomPlan doesn't record lights. An even grid of ordinary LED downlights."}
    if space == "outdoor":
        lights = {"kelvin": 2700, "recessed": [], "note": "Outdoors: no lights assumed. Add the space's own (wall "
                  "lanterns, string lights, lamps) as items, or downlights under a cover."}
        day = {"base": "day", "label": "Daylight"}
    elif space == "open" and open_len > 0:
        day = {"base": "standard", "downlights": 1.0, "label": "Daylight and lights on"} if windows else \
            {"base": "night", "downlights": 1.0, "label": "Lights on"}
    elif not windows:
        day = {"base": "night", "downlights": 1.0, "label": "Lights on"}
        notes.append("No windows were scanned, so the room is shown with its ceiling lights on.")
    elif glass < 0.05 * area:  # hardly any glass for the floor area
        day = {"base": "standard", "downlights": 1.0, "label": "Daylight and lights on"}
    else:
        day = {"base": "day", "label": "Daylight"}
    scenes = {"day": day, "evening": {"base": "night", "downlights": 0.7, "label": "Evening, lights on"}}
    if space == "outdoor":
        scenes = {"day": day}

    # ---- notes on what was unusual, the most important first ----
    head = []
    if levels > 1:
        head.append(f"Your scan covered {_count(levels, 'floor')} of the home. This is the largest room; the "
                    f"{'other floor was' if levels == 2 else 'other floors were'} left out.")
    if others:
        label = _section_label(doc, chosen["poly"])
        sizes = [area_words(r["area"]) for r in others]
        rest = f"The other ({sizes[0]}) was" if len(others) == 1 else \
            f"The others ({', '.join(sizes[:-1])} and {sizes[-1]}) were"
        head.append(f"Your scan had {len(others) + 1} rooms; this is the largest one{f' (the {label})' if label else ''}. "
                    f"{rest} left out.")
    if open_len and space == "open":
        head.append(f"No wall was scanned along {length(open_len)} of the space's edge; those sides are shown open to "
                    "the rest of the home.")
    if open_len and space == "outdoor":
        head.append(f"{length(open_len)} of the space's edge has no wall. It is shown open: say if there is a railing, "
                    "a fence or a hedge.")
    if opened is not None and opened[1] == "mesh":
        head.append("The space's edge was traced around the scanned floor; check it against the photos.")
    if chosen["guessed"] > 0.3:
        head.append(f"About {length(chosen['guessed'])} of the room's edge wasn't scanned, so a plain wall was drawn there.")
    notes[:0] = head
    wide = sum(d.get("name", "").startswith("Wide opening") for d in doors)
    if wide:
        notes.append(f"{_count(wide, 'door').capitalize()} wider than {length(WIDE_DOOR)} {'is' if wide == 1 else 'are'} "
                     "shown as an open doorway. It may be a closet or a sliding door.")
    if narrowed:
        notes.append(f"{_count(narrowed, 'door or window', 'doors or windows').capitalize()} didn't fit on "
                     f"{'its' if narrowed == 1 else 'their'} wall as scanned and {'is' if narrowed == 1 else 'are'} shown narrower.")
    if lost:
        notes.append(f"{_count(lost, 'door or window', 'doors or windows').capitalize()} couldn't be placed and "
                     f"{'was' if lost == 1 else 'were'} left out.")
    if partition:
        notes.append(f"{_count(partition, 'doorway').capitalize()} on a partition inside the room "
                     f"{'was' if partition == 1 else 'were'} left out.")
    if swings:  # true of every scan, so it is a standing caveat (docs/PACKAGE.md), not a note about this room
        log.append("door swings are assumed (inward, hinged at one end): RoomPlan doesn't record them")
    if stairs_note:
        notes.append(stairs_note)
    if nudged:
        notes.append(f"{_count(nudged, 'piece').capitalize()} {'was' if nudged == 1 else 'were'} moved a little to fit "
                     "inside the walls.")
    if misfit:
        names = [str(it["label"]).lower() for it in misfit]
        listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        notes.append(f"The {listed} measured a little bigger than the space {'it stands' if len(names) == 1 else 'they stand'} "
                     f"in. {'It is' if len(names) == 1 else 'They are'} shown at {'its' if len(names) == 1 else 'their'} "
                     "scanned size.")
    if outside and not others:
        notes.append(f"{_count(outside, 'piece').capitalize()} outside the room's walls {'was' if outside == 1 else 'were'} left out.")
    if other_floor:
        notes.append(f"{_count(other_floor, 'piece').capitalize()} above the ceiling or below the floor "
                     f"{'was' if other_floor == 1 else 'were'} left out.")
    if too_big:
        notes.append(f"{_count(too_big, 'piece').capitalize()} too big for the room {'was' if too_big == 1 else 'were'} left out.")
    if skipped:
        notes.append(f"{_count(skipped, 'part').capitalize()} of the scan couldn't be read and "
                     f"{'was' if skipped == 1 else 'were'} left out.")

    room = {
        "name": name,
        "units": "meters",
        "style": {"summary": "Unknown yet: ask the person (README, brief)"},
        "sourcing": {"furniture": "new", "practical": "new", "note": "assumed: ask the person (new | secondhand | "
                     "vintage-antique | custom | existing | mix)"},
        "frame": "Origin at the plan-SW corner of the room's bounding box. x = plan east, y = plan north (labels: true "
                 "north is site.northDeg), z = up. Plan rotation: rot 0 = item front faces plan south (-y), 90 = east, "
                 "180 = north, 270 = west. Converted from an Apple RoomPlan scan (tools/roomplan_import.py).",
        "outline": [r3(q) for q in outline],
        "wallHeight": round(wall_h, 3),
        "wallThickness": 0.12,
        "ceiling": {"top": round(wall_h, 3), "downstands": [], "note": "Assumed height: no wall was scanned" if assumed_h
                    else "Flat, from RoomPlan's wall heights"},
        "doors": doors,
        "windows": windows,
        "fixtures": fixtures,
        "rules": rules,
        "materials": json.loads(json.dumps(DEFAULT_MATERIALS)),
        "casings": True,
        "lights": lights,
        "daylight": {"sky": "overcast"},
        "scenes": scenes,
        "cameras": {},
        "flow": {"paths": [], "distances": []},
        "source": {"kind": "roomplan", "walls": len(mine), "objects": len(items), "rooms": 1 + len(others), "levels": levels,
                   "misfit": [it["id"] for it in misfit],
                   "rotationDeg": round(math.degrees(ang), 3), "offset": [round(float(o[0]), 4), round(float(o[1]), 4)],
                   "floorY": round(floor_y, 4), "guessedEdge": round(chosen["bare"], 3),
                   "worldToRoom": "plan = rot(-rotationDeg) @ [x, -z] - offset; height = y - floorY",
                   "notes": notes, "diagnostics": log, "space": space},
    }
    if space == "outdoor":
        room["ceiling"] = {"open": True, "top": round(wall_h, 3), "downstands": [],
                           "note": "Open to the sky. Add a roof, pergola or shade sail as a downstand with a `cover`."}
        room["perimeter"] = perimeter
        room["daylight"] = {"sky": "clear", "note": "Set `site` (latitude, northDeg) and a scene `time` for the sun "
                            "(COOKBOOK, Outdoor and in-between spaces)."}
        room["materials"]["floor"] = {"texture": "none", "hex": "#A59D92", "roughness": 0.85,
                                      "note": "assumed stone paving until the photos or the person say what the ground is"}
    problems = validate(room)
    if problems:  # by construction there are none; a room the engine can't build must not be handed over
        log.extend(problems)
        raise ScanError("invalid")
    layout = {"name": "As scanned", "description": "The room as RoomPlan saw it, each object mapped to a generic type at "
              "its scanned size.", "items": items}
    return room, layout, notes


def _bounds(it) -> tuple[float, float, float, float]:
    """An item's footprint as an axis-aligned box (x0, y0, x1, y1)."""
    r = math.radians(it["rot"])
    hx = (abs(math.cos(r)) * it["w"] + abs(math.sin(r)) * it["d"]) / 2
    hy = (abs(math.sin(r)) * it["w"] + abs(math.cos(r)) * it["d"]) / 2
    return it["x"] - hx, it["y"] - hy, it["x"] + hx, it["y"] + hy


def _abut(main: dict, ext: dict):
    """RoomPlan's two boxes for an L-shaped sofa overlap at the corner. Trim the extension so it ends where the main
    run begins (when the two are square to each other), so the pair isn't one piece standing inside the other."""
    turn = (ext["rot"] - main["rot"]) % 90
    if min(turn, 90 - turn) > 5:
        return
    r = math.radians(main["rot"])
    ux, uz = np.array([math.cos(r), math.sin(r)]), np.array([math.sin(r), -math.cos(r)])  # the main run's own axes
    rel = np.array([ext["x"] - main["x"], ext["y"] - main["y"]])
    c = np.array([float(rel @ ux), float(rel @ uz)])
    swap = round(((ext["rot"] - main["rot"]) % 180) / 90) % 2 == 1
    half = np.array([ext["d"], ext["w"]] if swap else [ext["w"], ext["d"]]) / 2
    mhalf = np.array([main["w"], main["d"]]) / 2
    over = np.minimum(c + half, mhalf) - np.maximum(c - half, -mhalf)  # overlap along each of the main run's axes
    if min(over) <= 0.01:
        return
    k = int(np.argmin(over))
    if over[k] >= 2 * half[k] - 0.2:
        return  # it would all but vanish: leave the scan as it is
    lo, hi = c[k] - half[k], c[k] + half[k]
    if c[k] > 0:
        lo = mhalf[k]
    else:
        hi = -mhalf[k]
    c[k], half[k] = (lo + hi) / 2, (hi - lo) / 2
    pos = np.array([main["x"], main["y"]]) + ux * c[0] + uz * c[1]
    ext["x"], ext["y"] = round(float(pos[0]), 3), round(float(pos[1]), 3)
    size = [round(float(2 * half[0]), 3), round(float(2 * half[1]), 3)]
    ext["d"], ext["w"] = size if swap else size[::-1]


SECTIONAL_PARTS = ("SofaType.lShaped", "SofaType.lShapedExtension")
TOUCH = 0.06  # metres: sofa boxes this close are touching (scan noise between two runs of one sectional)


def _gap(a: dict, b: dict) -> float:
    """The gap between two footprints (0 when they touch or overlap), on the axis-aligned boxes."""
    a0, a1, a2, a3 = _bounds(a)
    b0, b1, b2, b3 = _bounds(b)
    return math.hypot(max(0.0, b0 - a2, a0 - b2), max(0.0, b1 - a3, a1 - b3))


def _group_sectionals(items: list[dict]):
    """Sofa parts that touch are one sectional: an L-shaped sofa and its extension when RoomPlan didn't link them
    (no parentIdentifier), or two sofa boxes square to each other that meet at a corner. They share a `group` (the
    first part's id), which the planner and edits.py treat as one piece. Parts already grouped join their group."""
    sofas = [it for it in items if it["type"] == "sofa"
             or any(s in (it.get("scanAttributes") or []) for s in SECTIONAL_PARTS)]  # a short extension may be an armchair
    for i, a in enumerate(sofas):
        for b in sofas[i + 1:]:
            if a.get("group") and a.get("group") == b.get("group"):
                continue
            if _gap(a, b) > TOUCH or abs(a.get("z", 0) - b.get("z", 0)) > 0.1:
                continue
            turn = abs(((b["rot"] - a["rot"]) % 180) - 90)
            marked = any(s in (a.get("scanAttributes") or []) + (b.get("scanAttributes") or []) for s in SECTIONAL_PARTS)
            if not (marked or turn < 10):
                continue  # two straight sofas side by side are two sofas
            g = a.get("group") or b.get("group") or a["id"]
            old = {a.get("group"), b.get("group")} - {None, g}
            for it in items:
                if it is a or it is b or (it.get("group") in old):
                    it["group"] = g


def _section_label(doc, poly) -> str | None:
    """RoomPlan's own name for the room ("bedroom"), when exactly one of its named sections lies in it."""
    def sections(d, depth=0):
        if isinstance(d, dict) and depth < 3:
            if isinstance(d.get("sections"), list) and d["sections"]:
                return d["sections"]
            for v in d.values():
                found = sections(v, depth + 1) if isinstance(v, dict) else None
                if found:
                    return found
        return []
    names = set()
    for s in sections(doc):
        try:
            c = _nums(s.get("center"), 3)
        except (_Bad, AttributeError):
            continue
        if isinstance(s.get("label"), str) and s["label"] in SECTION_NAMES and roomgraph.inside(to_plan(c), poly):
            names.add(SECTION_NAMES[s["label"]])
    return names.pop() if len(names) == 1 else None


def _wall_side(nrm) -> str | None:
    """The engine's name for an axis-aligned wall from its inward normal (a north wall's room is to its south)."""
    for name, v in (("north", (0, -1)), ("south", (0, 1)), ("east", (-1, 0)), ("west", (1, 0))):
        if float(nrm[0] * v[0] + nrm[1] * v[1]) > 0.9986:  # within 3 degrees
            return name
    return None


def _fireplace(ol: _Outline, c, w, h, n):
    """A fireplace fixture on the wall nearest the scanned box, standing into the room; None on an angled wall."""
    _, k, t = ol.nearest(c)
    side = _wall_side(ol.N[k])
    if side is None:
        return None
    a, b = ol.P[k], ol.Q[k]
    p = a + (b - a) * t
    fx = {"id": "fireplace" if n == 0 else f"fireplace-{n + 1}", "name": "Fireplace", "kind": "fireplace", "z0": 0,
          "z1": round(min(h, 1.4), 3), "depth": 0.12, "color": "#f1efe9", "insert": "none", "wall": side}
    ax = 0 if side in ("north", "south") else 1
    lo, hi = sorted((float(a[ax]), float(b[ax])))
    c0, c1 = max(lo, float(p[ax]) - w / 2), min(hi, float(p[ax]) + w / 2)
    if side in ("north", "south"):
        fx.update({"x0": round(c0, 3), "x1": round(c1, 3), "y": round(float(p[1]), 3)})
    else:
        fx.update({"y0": round(c0, 3), "y1": round(c1, 3), "x": round(float(p[0]), 3)})
    return fx


def _stairs(ol: _Outline, c, ex, ez, w, d, top, n):
    """Stairs are part of the building, not furniture: a plain box fixture against the wall they run along (when that
    wall is square to the room) and a keep-clear zone over their footprint. Returns (fixture or None, rule)."""
    pts = np.array([c + ex * sx * w / 2 + ez * sz * d / 2 for sx in (-1, 1) for sz in (-1, 1)])
    lo = np.maximum(pts.min(axis=0), ol.P.min(axis=0))
    hi = np.minimum(pts.max(axis=0), ol.P.max(axis=0))
    rect = [round(float(v), 3) for v in (lo[0], lo[1], hi[0], hi[1])]
    rule = {"kind": "keepClear", "name": "Stairs", "rect": rect, "message": "is on the stairs"}
    dist, k, _ = ol.nearest(c)
    side = _wall_side(ol.N[k])
    if side is None or dist > max(w, d) / 2 + 0.6:
        return None, rule
    fx = {"id": "stairs" if n == 0 else f"stairs-{n + 1}", "name": "Stairs", "z0": 0, "z1": round(top, 3),
          "color": "#9a7b5a", "wall": side, "note": "From RoomPlan's stairs box"}
    if side in ("north", "south"):
        y = float(ol.P[k][1])
        fx.update({"x0": rect[0], "x1": rect[2], "y": round(y, 3), "depth": round(max(y - rect[1], rect[3] - y), 3)})
    else:
        x = float(ol.P[k][0])
        fx.update({"y0": rect[1], "y1": rect[3], "x": round(x, 3), "depth": round(max(x - rect[0], rect[2] - x), 3)})
    return fx, rule


def validate(room: dict) -> list[str]:
    """The engine's consistency rules for a room (its tools/validate_room.py, the geometric part), so the converter
    never hands over a room the renderer would build wrongly. Returns the problems found (none = valid)."""
    out = room["outline"]
    flat = [v for p in out for v in p] + [room["wallHeight"]]
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in flat):
        return ["non-finite numbers in the outline"]
    probs = []
    if poly_area(np.array(out, float)) <= 0:
        probs.append("outline not counter-clockwise")
    ol = _Outline(out)
    if not ol.simple():
        probs.append("outline crosses itself")
    if float(ol.L.min()) < 1e-6:
        probs.append("outline has a repeated corner")
    top = room["ceiling"]["top"]
    spans: dict[int, list] = {}
    for kind in ("doors", "windows"):
        for op in room[kind]:
            ends = []
            for p in (op["a"], op["b"]):
                dist, k, _ = ol.nearest(p)
                s = float((np.array(p) - ol.P[k]) @ ol.U[k])
                ends.append((k, s) if dist < 0.03 else None)
            if None in ends or ends[0][0] != ends[1][0]:  # a corner belongs to two edges: accept either
                k = next((k for k in range(ol.n) if all(
                    abs(float((np.array(p) - ol.P[k]) @ ol.N[k])) < 0.03
                    and -0.03 < float((np.array(p) - ol.P[k]) @ ol.U[k]) < ol.L[k] + 0.03 for p in (op["a"], op["b"]))), None)
                if k is None:
                    probs.append(f"{op['id']}: a and b aren't on one outline edge")
                    continue
                ends = [(k, float((np.array(p) - ol.P[k]) @ ol.U[k])) for p in (op["a"], op["b"])]
            k = ends[0][0]
            t0, t1 = sorted((ends[0][1], ends[1][1]))
            if t1 - t0 < 0.05:
                probs.append(f"{op['id']}: only {t1 - t0:.2f} m wide")
            for oid, s0, s1 in spans.get(k, []):
                if min(t1, s1) - max(t0, s0) > 0.011:
                    probs.append(f"{op['id']} overlaps {oid}")
            spans.setdefault(k, []).append((op["id"], t0, t1))
    for w in room["windows"]:
        if not w["z0"] < w["z1"] <= top + 0.01:
            probs.append(f"{w['id']}: needs z0 < z1 <= ceiling")
    for d in room["doors"]:
        if not 1.0 <= d["height"] <= top + 0.01:
            probs.append(f"{d['id']}: height {d['height']} under a {top} ceiling")
    return probs


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("roomplan", help="a RoomPlan CapturedRoom or CapturedStructure, as JSON")
    ap.add_argument("--name", default="Scanned room", help="the room's name in room.json")
    ap.add_argument("--out", default=".", help="the room folder to write into (default: the current folder)")
    ap.add_argument("--force", action="store_true", help="replace an existing room.json that isn't the template")
    a = ap.parse_args()
    out = Path(a.out)
    rj = out / "room.json"
    if rj.exists() and not a.force and not json.loads(rj.read_text()).get("name", "").startswith("<"):
        sys.exit(f"{rj} is already filled in; pass --force to replace it")
    try:
        doc = json.loads(Path(a.roomplan).read_text())
    except (OSError, ValueError) as e:
        sys.exit(f"can't read {a.roomplan}: {e}")
    try:
        room, layout, notes = convert(doc, a.name)
    except ScanError as e:
        sys.exit(f"not a room ({e.reason}): {e}")
    (out / "layouts").mkdir(parents=True, exist_ok=True)
    old = json.loads(rj.read_text()) if rj.exists() else {}
    if "scan" in old:  # keep where the scan sits, if the room has one
        room["scan"] = old["scan"]
    rj.write_text(json.dumps(room, indent=2, ensure_ascii=False) + "\n")
    (out / "layouts/as-scanned.json").write_text(json.dumps(layout, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {rj} and {out / 'layouts/as-scanned.json'}: {len(room['outline'])} corners, {len(room['doors'])} doors "
          f"and openings, {len(room['windows'])} windows, {len(layout['items'])} pieces")
    for n in notes:
        print(f"  note: {n}")


if __name__ == "__main__":
    main()
