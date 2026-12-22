# Plan takeoff: PDF to building.json

Most geometry errors come from the takeoff, and the biggest single source is **scale**. The rule of this skill: **geometry comes from dimension strings; pixels and points only locate things.**

## 1. Classify the PDF

```bash
uv run scripts/pdf2epjson.py init <project> --pdf <plans.pdf>     # copies, classifies, renders pages at 100 dpi
```

- **vector**: line work and text are real PDF objects. `pdf-vectors` returns every line and every word with coordinates, so dimension text can be read exactly.
- **raster** (scanned, or images placed in a document): everything is read visually.
  - **Tell the user now**: "These plans are rasterized; I'll read them visually, which is less reliable than a CAD/vector PDF. I'll ask you to confirm dimensions and windows before I export the model."
  - If a vector version exists, ask for it.
- **mixed**: treat as raster for the image regions.

## 2. Find the sheets

Look at every page render. Identify:
- the floor plan per level;
- elevations (window heights, grade line, roof pitch);
- sections (ceiling heights, floor framing, foundation depth);
- schedules (window and door sizes, areas);
- the area table or title block ("house area", "garage area", "glazing area");
- the north arrow.

## 3. Read at a legible resolution

```bash
uv run scripts/pdf2epjson.py pdf-render plans.pdf --page 1 --dpi 200 --crop x0,y0,x1,y1 --grid 10 --out work/p1_plan.png
```

- The grid labels are **page points** (1/72 in, origin at top-left, y down).
- Read a feature's page coordinates straight off the grid. Crop tighter and use 300–400 dpi for small text such as window tags and dimension strings.
- Vector pages: `pdf-vectors plans.pdf --page 1 --out work/p1_vectors.json` gives the following:
  - **words** with `top`/`x0`, including vertical text in reading order;
  - **lines** grouped by stroke width (walls are usually the thickest);
  - **curves**: arcs and filled shapes. A north arrow is a short line inside a circle, or a small filled triangle; its bearing is atan2(dx, −dy) from base to tip.
  - Dimension strings, imperial or metric millimetres such as `3 200`, are in `dimension_words`.
- Rotated pages: grid labels and `--crop` coordinates follow the rendered (upright) view, not pdfplumber's unrotated coordinates.

## 4. Calibrate the scale, and never trust the printed scale note

A "1/4" = 1'-0"" note is only true if the sheet was printed at 100%. PDFs are often reduced, placed in documents or rescanned.
- Calibrate on the **longest overall dimension string**: find the page points of its two extension lines.
- Verify with a second overall dimension in the **other axis**. The two scales must agree within about 1%. If they don't, the page may be distorted (a skewed scan); tell the user.

```bash
# locate extension lines exactly (raster): a thin band across the dimension line, vertical lines -> x positions
uv run scripts/pdf2epjson.py pdf-profile plans.pdf --page 1 --crop 150,160,470,172 --axis x
uv run scripts/pdf2epjson.py pdf-measure --calib-points "158.4,166;462.6,166" --calib-length "48'-0\"" \
   --verify-points "468,268.8;468,496.7" --verify-length "36'-0\"" \
   --origin "158.4,420" --points "234,218.4;259.2,218.4"          # → plan coordinates of points
```

`pdf-measure` exits 1 if the two axes disagree by more than 1%. It also prints the implied drawing scale (e.g. `1:75`); if a printed scale note differs, tell the user the sheet was reduced.

- Record the calibration in `source.calibrations` (page, level, origin_pt, units_per_pt) so `overlay` works.

**Several sheets with a column grid (vector PDFs).** Let `pdf-align` calibrate them together. It reads the grid bubbles, takes the scale from the dimension strings between grid lines, and gives every sheet the same plan (0,0), also for skewed wings:

```bash
uv run scripts/pdf2epjson.py pdf-align plans.pdf --pages 14,16,22-31 --origin "A,1"
```

- Compare `grid` with the printed dimension strings before you use it. `labels_not_confirmed` holds lines seen only once and stray tags.
- Copy `calibrations` into `source.calibrations` and add each page's `level`. `max_residual` should be well below 0.1 ft.
- `bubbles_drawn_aside` lists bubbles that were moved to make room; their lines are elsewhere, so never read a position from those bubbles.
- A sheet with a grid of its own (a podium below an apartment block, for example) is reported, not guessed. Give the plan coordinates of its lines with `--known`, from a sheet that shows both grids.
- The command exits 1 if a sheet could not be placed. Without readable bubbles, use `pdf-measure` per sheet.

## 5. Build rooms from dimension chains

1. Write down every overall and partial dimension chain as `source.dimension_chains`. Add `axis` and `level` on the overall ones.
2. Set out the exterior outline from the chains. Use the outside face of the exterior walls unless the plans say otherwise (the notes often say "dimensions to face of stud or foundation").
3. Split the outline into rooms using the interior dimensions. Where a partition isn't dimensioned, measure it with the calibration and round to a sensible increment (1 in, or 10 mm).
4. **Tile the footprint:** no overlaps and no gaps. Put closets and halls in their own rooms or merge them into the adjacent room.
5. Check that the chain parts add up. **Drawings are often internally inconsistent.** Real example: 12' + 6' + 15'-10" + 14'-4" = 48'-2" against an overall 48'-0". When they don't add up, prefer the overall dimension, note the discrepancy in `assumptions`, and tell the user.
6. Record stated areas in `source.stated`, plus `stated_rooms` / `stated_levels` when the plans print them, and reconcile. The modelled conditioned area should be within 2% of the plan's stated area. If it isn't, find the error before going on. The sum of stated window areas is also a good check.

## 6. Openings

- Window and door **tags**:
  - US: `3040` = 3'-0" wide × 4'-0" high; `6068` = 6'-0" × 6'-8"; `T` = tempered.
  - Metric plans: a schedule, or `900x1200`.
- Use the schedule when there is one.
- Place each opening with `at` at its centre on the wall line (from the grid, via `pdf-measure`).
- Sill height comes from elevations or sections. The default is 3 ft; egress windows are often 2 ft.
- Classify each opening:
  - door to garage: `door` on the garage wall;
  - patio sliders and French doors: `glass_door`;
  - openings in unconditioned rooms (garage windows, overhead door): include them, because they set the garage temperature.
- Check glazing totals against any stated glazing area.

**Finding the glazing on vector plans.** Once the sheets are calibrated and the rooms are in, point at one window and let `pdf-windows` find the rest:

```bash
uv run scripts/pdf2epjson.py pdf-render plans.pdf --page 28 --crop 2050,1600,2200,1700 --grid 10 --out w.png   # find one plain window
uv run scripts/pdf2epjson.py pdf-windows <project> --sample 28:2105,1645,2158,1659
```

- It learns the spacing and line width of the glass lines from the sample. Sets often draw windows, storefronts and glass doors differently: repeat `--sample` for each. If the learnt spacing looks wrong (frame or wall lines), crop tighter.
- `not_in_building`: glazing on an exterior wall with no opening entered: position, width and room. Look at each one on the plan. Guard rails, slab edges and casework against the wall can look like glass.
- `width_differs` and `openings_without_drawn_glass`: check these against the plan and the schedule. Doors drawn open are normal here.
- It gives position and width only. Heights, sills and what is really glass still come from schedules and elevations.
- Run it again at the end of the takeoff: it is an independent check that no window was forgotten.

## 7. Heights, floors, roof

- **Ceiling heights** come from sections or notes; the typical US default is 8'-0". Check for vaulted areas: a ridge beam plus insulation along the rafters means `cathedral`.
- **Floor elevation above grade**: from sections and elevations. Crawlspace floors are typically 1.5–2.5 ft above grade; basements are negative.
- **Foundation type**: from the foundation plan and sections, for example girders and piers means a crawlspace, and "4" slab" means slab on grade.
- **Garage**: use `floor_elevation` for a slab below the house floor, and `ceiling: cathedral` if it is open to the rafters.
- **Roof pitch**: from the elevation pitch symbol, e.g. "12 / 4". Add `roof_sections` from the roof framing plan if you want an accurate 3D roof.

## 8. North arrow

`north_arrow_deg` is the clockwise angle of the arrow from the top of the sheet. If there is no arrow, **ask**; never assume. It becomes the epJSON `Building` north axis, so it sets the azimuth of every surface.

**Site.** Fill in `project.site` from the title-block address: latitude, longitude (west is negative), standard-time offset from UTC, and the ground-floor elevation in plan units if the drawings give one. Two decimals of latitude and longitude are enough. If there is no address, ask.

**Plan north or true north?** An arrow that points exactly up on every sheet is usually plan north. If the site plan or survey prints property-line bearings, compare a long line's bearing with its drawn angle: rotation = printed azimuth − drawn azimuth (clockwise from sheet-up). Real example: S 89°19'29" E (azimuth 90.7°) was drawn at 85.6°, so sheet-up faces 5.1° and `north_arrow_deg` is −5.1. Check two or three lines; they should agree. Tell the user which north you used.

## Commercial and sloping-site plans

1. **Which building?** Sets often hold several. Use the site plan and sheet titles, and exclude the others.
2. **Skewed wings.** `wall_directions` from `pdf-vectors` gives the angles. Define a `frames` entry per wing with its origin on a grid intersection.
3. **Sheets are not registered.** The same grid sits at different page points on each level's sheet. Run `pdf-align` (section 4); on scans, read two grid bubbles per sheet and give each its own `calibrations` origin.
4. **Zone by thermal block** if the user wants a simplified model. Put the edges on real partitions. Use the same outline on both levels where their faces are within about 0.5 ft, or the model fills with slivers. Keep real overhangs.
5. **Ground line.** Read it from every elevation and section into `grade`. Retaining walls drawn with earth behind them in section are buried, even if no elevation shows them.
6. **Storefronts.** Locate the tag on the elevation using the grid lines. Take sizes from the schedule and count vision glass only: exclude insulated metal panels, louvers and hollow-metal doors. Enter each lite, transom and glass door as drawn, with a common id prefix; the tool merges those less than 1 ft apart. Mark fritted or translucent bands with `construction`: their area is reported when they are merged into clear glazing. Glazing legends can contradict the finish schedule: tell the user.
7. **Doors** come from the door schedule: full-lite aluminium doors are `glass_door`, flush doors are `door`. Interior elevations show whether overhead doors are glazed.
8. **Overhangs.** Trace the roof plan's outer edge and the deck edges into `shading`.
9. **Area check.** If no sheet prints areas, use a published figure as a sanity check and say where it came from.

## 9. QA gates: do not skip

```bash
uv run scripts/pdf2epjson.py check <project>                   # errors must be zero
uv run scripts/pdf2epjson.py overlay <project>                 # model drawn on the plan (cropped, 200 dpi): look at it
```

- Open the overlay PNG(s) and compare every room outline and opening dot with the drawing. Misalignment is a takeoff error.
- Open `work/model3d_preview.html` in a browser, or publish or screenshot it, and **show it to the user with the room table and area reconciliation. Get explicit confirmation before exporting.**
- For raster input, walk the user through the largest rooms and the walls with the most glazing, and ask them to confirm those dimensions.
- For every drawing inconsistency (`check` warnings), propose a resolution and confirm it with the user. Record it as the chain's `resolution` or in `source.stated_notes`, and set `source.geometry_confirmed`.
- The 3D preview has a top view and room labels. A local HTML file opens directly in the user's browser (`start file.html` on Windows, `open` on macOS).

## Common takeoff mistakes

| Mistake | Consequence | Guard |
|---|---|---|
| Using the printed scale note on a reduced PDF | Every length wrong by the same factor | Two-axis calibration on dimension strings |
| Reading window tags height-first | Window shape and area wrong | US tags are width × height |
| Interior dimensions for exterior walls | Gross wall and floor areas low by 3–5% | Tile to the outside face; reconcile stated area |
| Forgetting the band joist and floor framing on multi-storey houses | Wall area low | Levels use floor_to_floor |
| Missing garage/house adjacency | The wall to the garage becomes an exterior wall or a room-to-room partition | Tile the garage as an unconditioned room |
| Aligning two levels by page position | The upper floor is shifted by several feet | Give each sheet its own origin from the grid bubbles (`pdf-align`) |
| Copying a typical floor's windows to the top floor | Windows missing or extra where the floors differ | Run `pdf-windows` on every level's sheet |
| Assuming north is up | Every surface azimuth wrong | Read the arrow or ask |
| Treating a vaulted room as a flat ceiling under the attic | Wrong roof, attic zone and room volume | Check sections for a ridge beam or rafter insulation |
