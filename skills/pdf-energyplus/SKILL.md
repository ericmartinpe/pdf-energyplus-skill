---
name: pdf-energyplus
description: Use when a user provides house, school, office or other building plans (PDF, vector or scanned) and wants the building geometry as an EnergyPlus model — zones per room, walls, floors, roofs, windows and doors in .epJSON — as the starting point of an energy model.
---

# Building geometry from plans to epJSON

## Overview

Turn a set of plans into an EnergyPlus geometry model (`.epJSON`):
- one `Zone` per room, plus generated attic and crawlspace zones;
- `BuildingSurface:Detailed` for every wall, floor, ceiling and roof, with boundary conditions (outdoors, ground, or a paired surface in the next zone);
- `FenestrationSurface:Detailed` for every window, glass door, door and skylight;
- placeholder constructions named `PH <category>`, ready to be replaced.

The file has no weather, schedules, loads or HVAC.

**Core principle:** every length must trace to a plan dimension or a user answer, and the user must confirm the geometry before you export it. Scale comes from dimension strings, never from the printed scale note.

**Larger buildings.** When the user asks for a *simplified* model, or the building has more than about 20 rooms, group rooms into thermal zones (same level, use, exposure and HVAC type) and list which room numbers each zone holds. For skewed wings, sloping sites, overhangs and storefront schedules, read "Commercial and sloping-site plans" in `reference/plan-takeoff.md`.

All tools: `uv run scripts/pdf2epjson.py <command>` (run from this skill's folder; `-h` on any command).

## Workflow

Each step has a gate. Don't pass a gate without meeting it.

1. **Intake**: `init <project> --pdf plans.pdf`. Use a new, empty project folder. Read `pdf_kind`.
   - If it's **raster or mixed**, tell the user now: the geometry is read visually from images and is less accurate than from a vector/CAD PDF.
   - Ask for what the plans may not show: the north arrow if there is none, the foundation type, ceiling heights and floor elevations if no section gives them.
2. **Takeoff**: follow `reference/plan-takeoff.md`. Write `building.json` (`reference/building-schema.md`):
   - calibrate on dimension strings with a second-axis check (never the printed scale); for several vector sheets with a column grid, use `pdf-align`;
   - tile rooms;
   - record dimension chains, stated areas and a `src` for every room and opening;
   - on vector plans, run `pdf-windows` and explain or enter every item in `not_in_building`.
3. **Geometry QA**:
   - Run `check` and fix every error.
   - Run `overlay` and look at the PNGs yourself.
   - Run `preview-png P` (a 3D view plus one top view per level) and look at the images yourself.
   - Show the user the 3D preview (the PNGs, or `work/model3d_preview.html` opened in their browser), the room list with areas, the area reconciliation and each drawing inconsistency with your proposed resolution.
   - **HARD STOP**: get explicit confirmation of the geometry, then record `source.geometry_confirmed` (date) and each `resolution` / `stated_notes`.
4. **Export**: before saving, ask the user whether they also want an IDF copy, or a gbXML copy for another program such as DesignBuilder. The `.epJSON` is always written; the IDF is converted from it by the user's own EnergyPlus, the gbXML by this skill.
   - epJSON only: `export P --validate`.
   - epJSON and IDF: `export P --validate --idf`. The file then declares the local EnergyPlus version, because EnergyPlus only converts files of its own version. Tell the user which version that is (`idf.energyplus_version`).
   - gbXML: add `--gbxml` to either command. It writes `out/<project>.xml` with geometry only (zones, surfaces, openings, shading; constructions as names) and doesn't need EnergyPlus. Read `gbxml.notes` to the user, and tell them `gbxml.north_axis_deg` so they can check the orientation after the import.
   - Writes `out/<project>.epJSON` and `out/model3d.html` (the same surfaces), and `out/<project>.idf` with `--idf`.
   - `--validate` runs EnergyPlus on a temporary copy with a placeholder design day, if EnergyPlus is installed. Any `severe` error must be fixed. Explain each remaining warning to the user.
   - No EnergyPlus installed? Use the pip build: `uv run --with pyenergyplus-lbnl==25.2.0 scripts/pdf2epjson.py export P --validate`.
   - The export stops if an opening is off the plane or outside the outline of its base surface, if openings overlap, if two surfaces overlap in one plane, or if corners that should touch are a hair apart (SketchUp then subdivides the surface). Fix the takeoff; don't edit the epJSON by hand.
   - Read `merged_openings` and tell the user which windows and glass doors were combined, how the glazed area changed, and any glazing types that were mixed.
   - Tell the user which rooms were split because they are not convex (`qa_warnings`), and that the cuts have the placeholder `PH open_boundary`. `sketchup_warnings` lists walls that SketchUp would still subdivide.
   - Read `notes`: openings raised above grade, partitions left adiabatic, ceilings raised to the floor above.
   - If `idf.ok` is not true, give the user the `error`: usually EnergyPlus isn't installed or found. The `.epJSON` is still valid. If the user asks for an IDF later, run `to-idf out/<project>.epJSON`; for gbXML later, run `to-gbxml out/<project>.epJSON`.
5. **Deliver**: give the user:
   - the `.epJSON` path, the `.idf` and gbXML `.xml` paths if they were saved, and `model3d.html`;
   - the zone list with floor areas;
   - the placeholder constructions to replace (`constructions` in the export output);
   - what the file deliberately leaves out (SimulationControl, weather, ground temperatures, schedules, loads, HVAC), and that its run period is only January 1 until they extend it;
   - the raster warning, if it applies.

## Non-negotiables

| Never | Instead |
|---|---|
| Trust a printed scale note ("1/4" = 1'-0"") | Two-axis calibration on overall dimension strings (`pdf-measure --verify-*`) |
| Assume north is up | Read the north arrow, or ask. A title-block arrow is often only *plan* north: check it against the property-line bearings on the site plan |
| Treat a wall as fully above ground on a sloping site | Read the ground line on every elevation and section, and enter it as `grade` |
| Model glazing as the storefront's overall size | Deduct the metal panels, louvers, spandrels and opaque doors shown in the schedule |
| Export before the user confirms the geometry | Hard stop at step 3 |
| Present placeholder constructions as real ones | Say they are `PH <category>` placeholders, only there so the file simulates |
| Hide an EnergyPlus severe error or geometry warning | Fix it, or tell the user what it means |
| Use `examples/` as the project folder | `init` a new folder; the example `building.json` would be kept |

## Quick reference

| Command | Purpose |
|---|---|
| `init P --pdf F` | New project (PDF classified, pages rendered, starter `building.json`) |
| `pdf-info F`, `pdf-render F --page N --crop x0,y0,x1,y1 --grid 10 --dpi 200 --out png` | Classify pages; readable crops with a point grid |
| `pdf-profile F --page N --crop ... --axis x` | Exact positions of extension lines and wall faces on raster pages |
| `pdf-vectors F --page N --out json` | Vector lines with their angle, positioned words, and `wall_directions`: skewed wings show up as angles other than 0/90 |
| `pdf-measure --calib-points ... --calib-length 48ft --verify-points ... --verify-length 36ft --origin ... --points ...` | Calibration with a second-axis check; page points → plan coordinates |
| `pdf-align F --pages 14,16,22-31 --origin "A,1"` | Calibrate several plan sheets at once on their column grid (vector PDFs) |
| `pdf-windows P --sample PAGE:x0,y0,x1,y1` | Find the glazing drawn on the calibrated plans; report windows missing from `building.json` |
| `check P`, `overlay P`, `preview-png P` | QA gates, model drawn over the plans, 3D views from four corners and top-view PNGs |
| `export P [--out F] [--version 25.2\|auto] [--validate] [--idf] [--gbxml] [--force]` | Write the `.epJSON` and 3D viewer; `--idf` also saves an `.idf`, `--gbxml` a gbXML `.xml` |
| `validate F.epJSON` | Run EnergyPlus on a copy and report severe errors and warnings |
| `to-idf F.epJSON [--out F.idf]` | Convert an `.epJSON` to `.idf` with the local EnergyPlus |
| `to-gbxml F.epJSON [--out F.xml]` | Convert the geometry of an `.epJSON` to gbXML (no EnergyPlus needed) |

`validate` and `to-idf` find EnergyPlus in `PDF2EPJSON_ENERGYPLUS` (the path to `energyplus` or `energyplus.exe`), on the PATH, in the installer's default folder (`C:\EnergyPlusV*`, `/usr/local/EnergyPlus-*`, `/Applications/EnergyPlus-*`), or as the pip package `pyenergyplus-lbnl` in the running environment. Without it, the `.epJSON` export still works; say the file wasn't validated and no IDF was saved.

## Example

`examples/two-room/building.json` is a minimal complete input (two rooms, slab, attic). Copy it into a new folder and run `export` to see the output.
