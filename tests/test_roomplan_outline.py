"""Outline properties: a noise-free synthetic scan of a known room must come back as the same room."""
import math

import numpy as np
import pytest
import roomplan_import as roomplan
import roomplan_kit as sk

HEADINGS = [0, 17, 44, 45, 46, 90, 133.3, 200, 291]


def _recover(shape, heading, floor_polygon, noise=0.0, seed=3):
    room = sk.base_room(sk.SHAPES[shape])
    doc, world = sk.scan(room, heading=heading, floor_polygon=floor_polygon, noise=noise, seed=seed)
    out, _lay, notes, o = sk.convert(doc)
    f, _fdir = sk.mapper(doc, world, o)
    return room, out, notes, f


def _max_corner_error(room, out, f):
    """Largest distance from a true corner (mapped into the output frame) to the nearest output corner."""
    conv = np.array(out["outline"])
    return max(float(np.min(np.linalg.norm(conv - f(p), axis=1))) for p in room["outline"])


@pytest.mark.parametrize("shape", list(sk.SHAPES))
@pytest.mark.parametrize("floor_polygon", [True, False])
def test_C00_outline_recovered_exactly_without_noise(shape, floor_polygon):
    worst = 0.0
    bad = []
    for h in HEADINGS:
        room, out, notes, f = _recover(shape, h, floor_polygon)
        err = _max_corner_error(room, out, f)
        a0 = abs(roomplan.poly_area(np.array(room["outline"], float)))
        a1 = abs(roomplan.poly_area(np.array(out["outline"], float)))
        probs = sk.engine_valid(out)
        if err > 0.02 or abs(a1 - a0) / a0 > 0.01 or len(out["outline"]) != len(room["outline"]) or probs:
            bad.append((h, round(err, 3), len(out["outline"]), round(a1 - a0, 2), probs, [n for n in notes if "CHECK" in n]))
        worst = max(worst, err)
    assert not bad, f"{shape} floor_polygon={floor_polygon}: (heading, corner error m, corners, area change m2, problems, notes) {bad}"


@pytest.mark.parametrize("shape", list(sk.SHAPES))
def test_C00_outline_with_realistic_noise(shape):
    """1.5 cm of scan noise (synth's default): corners within 8 cm (wall lines crossing at 45 degrees amplify the noise), same corner count, a valid engine room."""
    bad = []
    for seed in range(6):
        for h in (0, 31, 200):
            room, out, _notes, f = _recover(shape, h, True, noise=0.015, seed=seed)
            err = _max_corner_error(room, out, f)
            probs = sk.engine_valid(out)
            if err > 0.08 or len(out["outline"]) != len(room["outline"]) or probs:
                bad.append((seed, h, round(err, 3), len(out["outline"]), probs))
    assert not bad, f"{shape}: (seed, heading, corner error m, corners, problems) {bad[:6]} ... {len(bad)} of 18 runs"


SLANT = [[0, 0], [6.0, 0], [6.0, 2.0], [0, 4.8]]  # three square walls and one slanted 25 degrees (an attic or bay side)


def test_C13_frame_follows_the_main_walls_not_their_average():
    """The 'dominant angle' is a length-weighted circular MEAN of all wall directions. With 34% of the wall length on a
    slant, the frame lands 7 degrees off the three square walls: no wall is on an axis, and the 8-degree item snap then
    turns the furniture square to the axes, off the walls it stands against. (A real sample does this: 7.8 degrees,
    six pieces turned, a sofa corner moved 15 cm.)"""
    room = sk.base_room(SLANT, [sk.door((0, 0.4), (0, 1.3))])
    lay = {"name": "x", "items": [sk.item("sofa", "sofa", 3.0, 0.5, 180)]}  # back on the south wall
    doc, world = sk.scan(room, lay, heading=0)
    _out, olay, _notes, o = sk.convert(doc)
    _f, fdir = sk.mapper(doc, world, o)
    south = fdir((1, 0))  # the south wall's direction in the output frame
    off_axis = min(abs(math.degrees(math.atan2(south[1], south[0])) % 90), 90 - abs(math.degrees(math.atan2(south[1], south[0])) % 90))
    sofa = olay["items"][0]
    back = sk.front_of(sofa["rot"] + 90)  # the sofa's long axis
    turn = math.degrees(math.acos(min(1.0, abs(float(back @ south)))))
    assert off_axis < 1.0 and turn < 1.0, f"the 6 m wall is {off_axis:.1f} degrees off the room's axes; the sofa is turned {turn:.1f} degrees off that wall"
