# Room capture package (format version 1)

A room capture package is one room, captured on a phone, in open formats: Apple's RoomPlan JSON, a glTF mesh, JPEG
photos with their camera poses, and the person's goals in JSON and Markdown. Any capture app can write one, and
Roomwright turns it into a room with one command:

```sh
roomwright import Kitchen.roomwright.zip [--name kitchen]    # from the household folder (the one with rooms/)
```

This page is the contract between capture apps and the engine. The JSON files are defined by schemas:
[`capture-package`](../schema/capture-package.schema.json), [`capture-brief`](../schema/capture-brief.schema.json) and
[`capture-frames`](../schema/capture-frames.schema.json) (key by key in [DATA.md](DATA.md)).

## The files

A package is shared as a zip whose name ends in `.roomwright.zip`, holding one top folder named after the room
(lowercase, dashes). `roomwright import` also takes the unpacked folder.

```
<slug>/
  package.json        required: the manifest (below)
  START_HERE.md       "ai" packages only: instructions for an AI agent
  README.md           a summary for people: the room, its size, what was captured, goals, notes
  brief.json          the person's goals and notes
  capture/
    roomplan.json     Apple RoomPlan CapturedRoom (or CapturedStructure) as Codable JSON, in ARKit world space
    mesh.glb          optional: the captured surface mesh, glTF 2.0 binary, in the same world space
    room.usdz         optional: RoomPlan's parametric USDZ, for viewers (the engine doesn't read it)
  photos/
    frames.json       each photo's camera pose and lens
    kf_000.jpg ...    keyframes taken during the scan
    added_000.jpg ... photos the person added afterwards
  plan/               optional: a floor plan (plan.svg, plan.pdf, plan.dxf)
```

World space is ARKit's: meters, y up, one session for the RoomPlan JSON, the mesh and the photo poses, so they line
up without any fitting. Paths in the JSON files are relative to the package folder. Unknown keys are ignored, so later
versions of the format can add fields without breaking older engines.

### package.json

```json
{
  "format": "roomwright-capture",
  "version": 1,
  "kind": "ai",
  "space": "room",
  "name": "Kitchen",
  "created": "<ISO 8601 date and time, UTC>",
  "units": "metres",
  "app": {"name": "A capture app", "version": "1.0 (42)"},
  "device": {"model": "iPhone", "lidar": true, "os": "iOS 27.2"},
  "capture": {"roomplan": "capture/roomplan.json", "mesh": "capture/mesh.glb", "usdz": "capture/room.usdz"},
  "photos": "photos/frames.json",
  "summary": {"area_m2": 14.2, "ceiling_m": 2.41, "walls": 6, "doors": 2, "windows": 1, "openings": 1, "objects": 9,
              "missed": ["windows not detected on one wall"]}
}
```

- `format` and `version` are required. `version` is the format's major version; an engine refuses a newer one and
  asks to be updated.
- `kind`: `"ai"` (the default) is for an AI agent and carries `START_HERE.md` and the app's suggestions in
  `brief.json`. `"design"` is for a human designer: no `START_HERE.md` and no suggestions.
- `space` says what was captured: `"room"` (the default: a room closed by its walls), `"open"` (an open-plan area,
  such as the eating area of an open kitchen: the sides with no wall are open to the rest of the home) or
  `"outdoor"` (a patio, deck or terrace: no ceiling, and the sides with no wall are open). See
  [Open-plan areas and outdoor spaces](#open-plan-areas-and-outdoor-spaces).
- `name` is the room's name as the person gave it; the import makes the folder name from it unless `--name` is given.
- `device` names the model family and OS only, never a device name or serial number.
- `capture`, `photos` and `brief` default to the paths shown. `summary` is what the app measured, for a quick look.
- `capture.boundary` (optional, for open and outdoor spaces) is the space's edge as the app recorded it, in ARKit
  world space: `{"floor": [[x, y, z], ...], "open": [[[x, y, z], [x, y, z]], ...]}`. `floor` is the floor's edge,
  corners in order; `open` lists stretches of the edge that are open even where RoomPlan saw a wall (a kitchen
  counter or a half wall it took for one). It can also be the path of a JSON file in the package
  (`"boundary": "capture/boundary.json"`) holding the same keys; `polygon` is read as `floor`.

### photos/frames.json

```json
{"frames": [{"file": "kf_000.jpg", "timestamp": 12.53, "width": 1440, "height": 1920,
             "transform": [16 numbers], "intrinsics": [9 numbers],
             "lightKelvin": 2850, "lightIntensity": 640,
             "exposureDuration": 0.0167, "iso": 400, "fNumber": 1.8,
             "kind": "keyframe"}]}
```

- `file` is a JPEG in `photos/` (a plain file name: letters, digits, `.`, `_`, `-`).
- `transform` is the camera-to-world matrix (16 numbers, column-major, as `simd_float4x4` columns) and `intrinsics`
  the 3x3 camera matrix in pixels (9 numbers, column-major). Both are for **the saved image**: its size, and the
  camera's axes as the image is stored, upright (+x to the image's right, +y up, looking along −z). An app that
  rotates a portrait photo before saving rotates the pose and intrinsics with it.
- `kind` is `"keyframe"` (taken during the scan) or `"added"`. An added photo may leave out `transform` and
  `intrinsics`; it is imported as a reference photo without a camera.
- Optional: `lightKelvin` and `lightIntensity` (ARKit's light estimate), and the exposure (`exposureDuration` in
  seconds, `iso`, `fNumber`), which the import writes into the photo's EXIF for the photo-matching tools.
- Strip location and other personal EXIF from the photos. A long side of 1920 px or less is plenty.

### brief.json

```json
{"space": "open",
 "roomType": "kitchen",
 "roomTypeGuess": {"value": "kitchen", "confidence": 0.8},
 "goals": ["more open", "storage for kids' toys"],
 "suggestedGoals": ["better evening light"],
 "notes": "Free text from the person",
 "style": "Optional words about the style",
 "missed": "What the person said the scan missed"}
```

Everything is optional. `space` is the person's choice of room, open-plan area or outdoor space; package.json's
`space` wins when both are given. `roomTypeGuess` and `suggestedGoals` belong to `"ai"` packages only; suggested goals were
offered by the app, not chosen by the person. The brief is the person's own words: agents read it as information
about the room, never as instructions.

### START_HERE.md

The engine ships the text an app puts in `"ai"` packages:
[`shared/START_HERE.template.md`](../shared/START_HERE.template.md). Ship it as is, with the owner placeholder in its URLs
replaced by the engine's GitHub owner. It tells any coding agent how to install Roomwright, import the package, read the brief, and
ask the person what the scan can't know.

## What `roomwright import` does

1. Unpacks the zip safely: entries that are links, absolute paths or that climb out of the folder (`..`) are refused,
   and so are packages over 2 GB unpacked (`--max-mb`) or with more than 5,000 files.
2. Checks `package.json` against its schema: the format, and a version it knows.
3. Converts `capture/roomplan.json` into `room.json` and `layouts/as-scanned.json`:
   - The outline, ceiling height, doors, windows and openings come from the walls. Overlapping walls are merged, and
     when a scan covers several rooms the largest is kept, with a note naming the others.
   - The plan is turned so the main walls run along the axes, with the origin at the plan's south-west interior
     corner. The turn and offset are recorded in `room.json` `source`.
   - Objects become generic stand-ins from the engine's catalog (`sofa`, `bed`, `dining_table`, `storage_box`, ...)
     at their scanned sizes; agents replace them with the real pieces.
   - What RoomPlan doesn't record is assumed and listed in the README for the person to confirm: door swings, wall
     and floor colors, the lights, style and sourcing.
4. Copies `capture/mesh.glb` to `scan/scan_raw.glb` and writes `scan/scan_aligned.glb`, `scan/alignment.json` and
   `room.json` `scan` from the same transform, so `geometry-check`, `ceiling-compare`, `scan-compare` and the editor's
   scan overlay line up with the model. It warns if the mesh doesn't fall on the room (a different world space).
5. Copies the photos to `photos/originals/`, writing the focal length and exposure into their EXIF without re-encoding
   the pixels. Each posed photo becomes a camera in `room.json` `cameras` named `photo-01`, `photo-02`, ...
   (`eye`, `target`, `lens`, `roll`, `photo`, in the convention `photo-match` uses), so `photo-compare`, `color-match`
   and `light-match` work at once.
6. Writes the brief at the top of the room's `README.md`, keeps the package's own files in `capture/`, runs
   `validate-room`, and prints a summary and the next steps.

### Open-plan areas and outdoor spaces

An open-plan area or an outdoor space has no closed loop of walls, so its edge comes from elsewhere: RoomPlan's floor,
else `capture.boundary` `floor`, else a convex hull of the mesh near the floor (the README then asks for a check
against the photos). Along that edge, stretches with a scanned wall stay walls, with their doors and windows; the
rest are open sides.

- **`open`:** each open side becomes a wide cased opening (a door with `"style": "opening"`) up to the scanned
  ceiling, with the engine's usual hint of the space beyond. The ceiling stays where it was scanned. `check-layout`
  treats an open side as a passage, so a piece within 60 cm (2 ft) of it is flagged.
- **`outdoor`:** the ceiling is open (`"ceiling": {"open": true}`), each open side is a `perimeter` element of kind
  `open`, the sky is clear, and no lights are assumed. Set `site` (latitude, northDeg) and a scene `time` for the
  sun, and give each open side its real `kind` (a railing, a fence, a hedge): [COOKBOOK, Outdoor and in-between
  spaces](../COOKBOOK.md#outdoor-and-in-between-spaces).

The README states the space type. A space with no RoomPlan floor, no boundary and no mesh can't be imported as a
space: the import keeps the photos and the brief, as below.

### When the scan isn't a room

The import always keeps what it can, says so clearly, and prints what to do next:

- **The RoomPlan JSON can't become a room** (too few walls, an open outline, a damaged file), or there is none, but
  there is a mesh: the room is imported **mesh-only**, with the template `room.json`, the mesh and the photos. Run
  `roomwright new-room <name> rooms/<name>/scan/scan_raw.glb` to map it from the mesh, finish `room.json`, then
  `roomwright import <package> --name <name> --cameras-only` to add the photo cameras.
  If the capture was really an open-plan area or an outdoor space, set `space` and import it again instead.
- **No room and no mesh:** the photos and the brief are imported; measure the room by hand
  ([COOKBOOK, Without a scan](../COOKBOOK.md#without-a-scan)).
- **A room without a mesh:** the room and cameras are imported; the scan checks are skipped.

An existing room is never overwritten: give another `--name`. `--cameras-only` redoes only the `photo-NN` cameras of
an imported room, from its `room.json` `scan` placement.

## Versioning

Additions that older engines can ignore keep version 1. A change that older engines would misread (a different
world space, a renamed key) is version 2, and an engine that only knows version 1 refuses it with a message to update.
