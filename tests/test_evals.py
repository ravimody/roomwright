"""The eval rooms (evals/): every room is in the manifest with a split, and carries the files a run and the app need."""

import json

import pytest
from conftest import REPO

EVALS = REPO / "evals"
pytestmark = pytest.mark.skipif(not (EVALS / "manifest.json").exists(), reason="no eval rooms in this checkout")
ROOMS = sorted(p for p in (EVALS / "rooms").glob("*") if (p / "room.json").exists()) if (EVALS / "rooms").is_dir() else []
META_KEYS = {"type", "market", "currency", "units", "language", "sourcing", "summary"}


def manifest():
    return json.loads((EVALS / "manifest.json").read_text())["rooms"]


def test_manifest_lists_every_room_once_with_a_split():
    m = manifest()
    assert sorted(m) == sorted(p.name for p in ROOMS), "evals/manifest.json and evals/rooms/ disagree"
    assert set(m.values()) <= {"tune", "test"}
    assert "test" in m.values() and "tune" in m.values()


@pytest.mark.parametrize("room", ROOMS, ids=lambda p: p.name)
def test_room_has_brief_capture_meta_and_scan_source(room):
    for f in ("REQUEST.md", "CAPTURE.md", "meta.json", "catalog.json", "layouts/as-scanned.json", "scan/source-layout.json",
              "scan/scan_raw.glb", "scan/scan_aligned.glb", "scan/alignment.json"):
        assert (room / f).exists(), f"{room.name}: missing {f}"
    meta = json.loads((room / "meta.json").read_text())
    assert set(meta) == META_KEYS, f"{room.name}: meta.json keys {sorted(meta)}"
    assert meta["units"] in ("metric", "imperial")
    room_json = json.loads((room / "room.json").read_text())
    assert room_json.get("displayUnits", "metric") == meta["units"], f"{room.name}: meta units differ from room.json displayUnits"
    assert room_json["sourcing"]["furniture"] == meta["sourcing"], f"{room.name}: meta sourcing differs from room.json"
    assert (room / "REQUEST.md").read_text().startswith("The person's request:")
