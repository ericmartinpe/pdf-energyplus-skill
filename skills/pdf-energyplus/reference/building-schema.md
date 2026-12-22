# building.json reference (geometry)

One file per project describes the building's geometry. `pdf2epjson.py` turns it into typed 3D surfaces and writes them as epJSON. Keep every value traceable: give rooms and openings a `src` string that says where the value came from, for example `"p1 plan, dims 12'-0\" x 13'-0\""` or `"user answer 2026-09-30"`.

## Coordinates and units

- `units`: `ft` | `in` | `m` | `mm`. This applies to every length in the file: polygons, heights, elevations, opening sizes and `at` points. The epJSON is always in metres.
- Plan coordinates: **x points to the right of the sheet, y to the top of the sheet**, as drawn. Choose an origin at a building corner, usually the lower-left exterior corner. The epJSON keeps these coordinates (`GlobalGeometryRules` `Relative`) and puts the rotation in `Building` `north_axis`.
- `project.north_arrow_deg` is the clockwise angle of the drawing's north arrow from the top of the sheet. Use 0 if the arrow points straight up, 90 if it points right, and −30 (or 330) if it points up-left.
- z = 0 is finished grade. `level.elevation` is the height of the finished floor above grade. It is negative for basements.

## Top level

```jsonc
{
  "schema": "pdf2epjson.building/1",
  "units": "ft",
  "project": {"name": "...", "north_arrow_deg": 0,
              "site": {"name": "Santa Rosa CA", "latitude": 38.42, "longitude": -122.70, "time_zone": -8, "elevation": 289.25}},
  "source": {...}, "levels": [...], "rooms": [...], "openings": [...],
  "foundation": {...}, "attic": {...},
  "frames": {...}, "grade": [...], "shading": [...],     // optional: skewed wings, sloping sites, overhangs
  "assumptions": [{"item": "...", "value": "...", "basis": "..."}]
}
```

## frames (skewed wings)

```jsonc
"frames": {"C": {"origin": [0, 0], "angle_deg": 13}}   // u axis 13 degrees counter-clockwise from the plan x axis
```

Any point in `rooms`, `openings`, `grade` or `shading` may be written `[u, v, "C"]` instead of `[x, y]`. Put the origin on a grid intersection, so the coordinates read as grid dimensions. Where wings with different angles meet, calculate the intersection of the two wall lines and use that same point in every room that touches it.

## grade (sloping sites)

```jsonc
"grade": [{"line": [[0,0],[27,0],[27,0],[62,0],[100,0]], "z": [0, 0, 2.5, 2.9, 14.5], "src": "A-302/7 ground line"}]
```

- Ground height along the exterior walls, one `z` per point, in plan units above z = 0. Repeat a point for a step.
- A line applies to exterior walls that run along it (within 0.5 m and about 5 degrees). Walls without one see ground at z = 0.
- The wall is split at the ground line: the part above is Outdoors, the part below is `wall_below_grade` with Ground. Pieces are rectangles, trapezoids or triangles.
- Sills are still measured from the room floor. An opening that reaches below the ground line is raised, with a warning.
- Use it for above-grade levels. Levels with a negative elevation keep the flat split at z = 0.

## shading (overhangs, canopies, decks)

```jsonc
"shading": [
  {"id": "Eave", "polygon": [[-3,-3],[53,-3],[53,33],[-3,33]], "z": 29, "subtract_levels": ["L2"], "holes": [], "src": "A-103"},
  {"id": "Trellis", "polygon": [...], "z": 29, "transmittance": 0.5, "src": "assumed"},
  {"id": "Fin", "vertices": [[0,0,0],[0,-2,0],[0,-2,9],[0,0,9]]}
]
```

- Draw the whole roof or deck outline and name the levels to cut out in `subtract_levels`; only the overhang is written, in convex pieces. The pieces share edges but must stay separate surfaces: EnergyPlus drops most of the shadow of a concave shade.
- Written as `Shading:Building:Detailed`. `transmittance` (0 to 1, default 0) becomes a constant schedule.
- Movable shutters and blinds aren't fixed geometry: leave them out and tell the user.

## source (for QA)

```jsonc
"source": {
  "pdf": "plans/house.pdf", "kind": "raster",         // from pdf-info: vector | raster | mixed
  "stated": {"conditioned_area": 1136, "garage_area": 280, "glazing_area": 158},   // plan units², from the plans
  "dimension_chains": [
    {"label": "north overall", "page": 1, "parts": ["8'-0\"", "12'-0\"", "28'-0\""], "total": "48'-0\"",
     "axis": "x", "level": "L1"}                     // axis+level: the model extent must equal the total
  ],
  "calibrations": [{"page": 1, "level": "L1", "origin_pt": [158.4, 420.0], "units_per_pt": 0.158}],
  "stated_notes": {"conditioned_area": "stated area includes the 6'x4' recessed porch"},   // explains a reconciliation gap
  "stated_rooms": {"salon": 26.9, "cuisine": 23.0},    // printed room areas (plan units²), each checked within 2 %
  "stated_levels": {"L1": 83.2},                        // printed conditioned area per level
  "geometry_confirmed": "2026-09-30"          // set only after the user confirms the geometry
}
```

- Add `"resolution": "used the 48'-0\" overall"` to any chain whose parts don't add up, once you and the user have decided.
- `"frame": "C"` measures `axis` along that frame, and `"rooms": [...]` limits the check to one wing.
- Chains without `level` are checked against the lowest above-grade level.
- Chain parts and totals may be numbers (plan units) or strings such as `12'-6"` or `3.6m`.
- `calibrations` drive `pdf2epjson.py overlay`, which draws the model on the page.

## levels

```jsonc
{"id": "L1", "name": "Main floor", "elevation": 2.0, "ceiling_height": 8.0, "floor_to_floor": 9.0}
```

- `floor_to_floor` defaults to the next level's elevation minus this one. On the top level it defaults to the ceiling height.
- Walls of a room with a room above run up to the next floor (the floor framing is included). In the epJSON, the ceiling under that room is raised to the same height so the zone is closed.

## rooms

Each room becomes one EnergyPlus `Zone`, named by its `id`.

```jsonc
{"id": "bed1", "name": "Bedroom #1", "level": "L1", "type": "bedroom",   // ids "attic", "atticN", "crawlspace" are reserved
 "polygon": [[0,0],[12,0],[12,13],[0,13]],
 "ceiling": "attic",          // attic | cathedral | flat_roof  (only where no room is above)
 "floor": "auto",             // auto | slab | crawlspace | exposed (override for this room)
 "ceiling_height": 8.0,       // optional override of the level value
 "open_below": "L1_Lobby",    // optional: this room is the upper part of that double-height room
 "floor_elevation": 0.0,      // optional: this room's floor height ABOVE GRADE (plan units), e.g. a garage slab
 "src": "p1 plan"}
```

- **Tile the footprint.** Rooms on a level must not overlap and should leave no gaps.
- **Shared corners are welded.** Corners within 2 mm of another room's corner or wall line, on any level, are moved to touch it exactly.
  - Draw exterior edges on the **outside face of the exterior walls**, which matches the plan's overall dimensions and the stated gross areas.
  - Draw shared edges on partition centrelines.
  - Coincident edges are detected automatically and become interzone surface pairs.
- **Non-convex rooms become several zones.** A room of 50 m² (540 ft²) or more that fills less than 85 % of its convex hull is cut from its inside corners into parts `<id>_1`, `<id>_2`, ... The cuts favour short lines, convex parts and glazing that faces one way per part. A window that a cut meets is split with it.
  - One zone has one air temperature, so a commons with south and north glazing would otherwise share its solar gains. `FullInteriorAndExterior` solar distribution also needs convex zones.
  - The cuts get the construction `PH open_boundary` (little resistance, no mass, opaque). For an open space, replace it with `Construction:AirBoundary` to add mixing, light and radiation between the parts; that groups the parts into one solar enclosure again.
  - `"split": false` on a room keeps it whole, `"split": true` ignores the size limit, and `"split": [[[x, y], [x, y]], ...]` gives your own cut lines from wall to wall.
  - Top level: `"split_zones": false` turns it off; `"split_zones": {"convexity": 0.85, "min_area": 540}` changes the limits (`min_area` in plan units squared).
- **Double-height spaces** (atrium, lobby, tall retail): draw the upper part as a room on the upper level with `open_below` set to the id of the room underneath. The surface between them becomes `PH open_boundary`, and the upper part is left out of the floor area.
- `type` values:
  - conditioned: `bedroom`, `bath`, `kitchen`, `living`, `family`, `dining`, `hall`, `entry`, `closet`, `laundry`, `utility`, `office`, `stair`, `room`;
  - unconditioned: `garage`, `basement_unconditioned` (these default to `conditioned: false`, which sets the zone's `part_of_total_floor_area` to No).
- At least one room must be conditioned.
- Open-plan spaces can be one room or several.
- Stairs: model the stair footprint as a room on each level it occupies, or merge it into the hall.

## openings

```jsonc
{"id": "W3", "room": "living", "kind": "window", "at": [23.2, 0], "width": 3, "height": 4, "sill": 3,
 "label": "3040", "src": "p1 plan tag 3040; p2 south elevation"}
```

- `kind`: `window` | `glass_door` | `door` | `skylight`. These become `FenestrationSurface:Detailed` of type Window, GlassDoor, Door and Window (on the roof).
- `at` is a plan point near the opening's centre on the wall. It snaps to the nearest exterior or garage wall of that room within 1 m. Alternatively give `edge`: the index of the room polygon edge **as written** (edge i runs from vertex i to vertex i+1).
- A door between the house and the garage belongs to the house room. If you enter it on the garage, it is moved to the house side automatically. The epJSON gets the door on both sides of the interzone wall.
- An opening can't straddle two rooms. Give it to the room that holds most of it.
- `sill` is measured from the room floor. It defaults to 3 ft for windows and 0 for doors.
- US window tags such as `4030` mean **width first**: 4'-0" wide × 3'-0" high.
- Skylights need a room with a `cathedral` or `flat_roof` ceiling.
- `product` is not needed. Every opening gets the placeholder construction of its kind.
- **Close glazing is merged.** Windows and glass doors of one wall that are less than 1 ft apart, in any direction, become one opening: their bounding rectangle. The strips between them count as mullions.
  - Opaque doors are never merged or covered.
  - `merge_openings_within` (top level, plan units) changes the distance; `0` turns merging off.
  - The merged opening is named after the shared part of the window ids (`SF2_1`, `SF2_transom` → `SF2`), so give the lites of one storefront a common prefix.
  - If the glazing types differ, the merged opening gets the type with the larger area.
  - `merged_openings` in the `check` and `export` output lists the members, the area before and after, and the area of each glazing type.
- **Overlaps are errors.** Two openings that still overlap after merging stop the export.
- **Transoms over a door and its sidelights are split.** Draw them as they are. A long transom, the sidelights and an opaque door frame a piece of wall, which SketchUp would turn into a new surface. The export splits the transom at the door jambs, merges the side parts with the sidelights and keeps the middle part over the door. Walls that openings still cut into pieces are listed under `sketchup_warnings`.
- `angle_deg` (optional, skylights) turns a skylight counter-clockwise from the plan x axis, for wings that are not square to the sheet.
- `construction` (optional) keeps glazing types apart: `"construction": "GL2"` gives `PH window GL2`.

## foundation and attic

```jsonc
"foundation": {"type": "crawlspace", "depth_below_grade": 0.5},   // slab | crawlspace | exposed | basement
"attic": {"roof_pitch": 4,
          "roof_sections": [{"polygon": [[0,0],[48,0],[48,24],[0,24]], "type": "gable", "ridge": "x"}]}
```

- The foundation applies under any floor that has no room below it and is within 1.5 m of grade. Higher uncovered floors are exposed floors (cantilevers), and `check` warns about them.
- `foundation.type` is required: there is no default. Read it from the foundation plan. Use `basement` when the lowest level is a full basement; its floors are slabs either way.
- **Basements are levels**, not a foundation type. Put their rooms on a level with a negative elevation. Their exterior walls are split at grade in the epJSON: Outdoors above, Ground below.
- A crawlspace becomes its own zone (`crawlspace`), running from `-depth_below_grade` up to the lowest level's elevation.
- `roof_pitch` is the rise per 12 run. It is required when any room has an `attic` or `cathedral` ceiling; there is no default. Leave `attic` out when every roof is `flat_roof`.
- `roof_sections` is optional:
  - if it is omitted, the attic footprint is split into rectangles, each with a hip roof;
  - `type` can be `hip`, `gable`, `shed` or `flat`;
  - `ridge` is `x` or `y` (for a shed, the slope rises toward +y or +x).
- Sections are rectangles; valleys aren't modelled. For L-shaped houses, hips give the cleanest closed attic. With gables, a gable end shared with another section is left open.
- Ceilings under the attic at different heights get separate attic zones (`attic`, `attic2`, …), each with its own roof.

## How it maps to epJSON

| building.json | epJSON |
|---|---|
| `project.site` | `Site:Location`; a placeholder at 0, 0 with a note if it's missing |
| `project.name`, `north_arrow_deg` | `Building` name and `north_axis` |
| room | `Zone` (volume and floor area calculated by EnergyPlus) |
| generated attic and crawlspace | `Zone` `attic`, `attic2`, …, `crawlspace` |
| exterior wall, roof, exposed floor | `BuildingSurface:Detailed`, Outdoors |
| slab, below-grade part of a foundation wall | `BuildingSurface:Detailed`, Ground |
| shared wall, floor/ceiling between rooms, walls and ceilings to garage, attic or crawlspace | `BuildingSurface:Detailed` pairs, Surface (each names the other) |
| opening | `FenestrationSurface:Detailed`, mirrored onto the partner surface when its wall is interzone |
| exterior wall along a `grade` line | split into Outdoors and Ground parts |
| shading | `Shading:Building:Detailed`, with a transmittance schedule if not opaque |
| surface category | placeholder `Construction` `PH <category>` |

Surface names are the generated ids (`living_wall1`, `bed_slab1`, `attic_roof2`, …). Foundation walls get `_ag` and `_bg` suffixes for the parts above and below grade.

Placeholder constructions are symmetric (gypsum, a no-mass core, gypsum; doors and glazing a single layer), so both sides of an interzone pair can use the same one. Their values only let the file simulate. Replace each `PH <category>` with a real construction, for example `PH wall_exterior`, `PH slab`, `PH ceiling_attic` or `PH window`.

The epJSON has a one-day `RunPeriod` (January 1) and a `Timestep` of 4 per hour, so it runs with any weather file. Extend the run period for annual results. It has no `SimulationControl`, weather, ground temperatures, schedules, loads or HVAC. Add the ones your simulation needs.
