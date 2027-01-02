# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "numpy>=1.26",
#   "shapely>=2.1",
#   "pdfplumber>=0.11",
#   "pypdfium2>=4.30",
#   "pillow>=10",
# ]
# ///
"""pdf2epjson: command-line helpers for the pdf-energyplus skill.

Run with uv (dependencies install automatically):
    uv run scripts/pdf2epjson.py <command> [options]
Run any command with -h for its options.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
for _stream in (sys.stdout, sys.stderr):  # accents in names and help text on Windows consoles
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def _pts(s: str):
    return [tuple(float(v) for v in p.split(",")) for p in s.split(";") if p.strip()]


def _cmd_pdf_info(a):
    from pdfgeom import pdfkit

    print(pdfkit.dump(pdfkit.info(a.pdf)))


def _cmd_pdf_render(a):
    from pdfgeom import pdfkit

    crop = tuple(float(v) for v in a.crop.split(",")) if a.crop else None
    print(pdfkit.dump(pdfkit.render(a.pdf, a.page, a.out, dpi=a.dpi, crop=crop, grid=a.grid)))


def _cmd_pdf_vectors(a):
    from pdfgeom import pdfkit

    res = pdfkit.vectors(a.pdf, a.page, min_len=a.min_len)
    Path(a.out).write_text(pdfkit.dump(res), encoding="utf-8")
    print(pdfkit.dump({k: v for k, v in res.items() if k not in ("lines", "words", "curves")} | {"written": a.out}))


def _cmd_pdf_profile(a):
    from pdfgeom import pdfkit

    crop = tuple(float(v) for v in a.crop.split(","))
    print(pdfkit.dump(pdfkit.profile(a.pdf, a.page, crop, a.axis, dpi=a.dpi, min_fraction=a.min_fraction)))


def _cmd_pdf_measure(a):
    from pdfgeom import pdfkit

    (p1, p2) = _pts(a.calib_points)
    s = pdfkit.calibrate(p1, p2, a.calib_length, a.units)
    metres_per_pt = s * (0.3048 if a.units == "ft" else 1.0)
    out = {"units_per_pt": s, "units": a.units,
           "implied_scale": f"1:{metres_per_pt / (0.0254 / 72):.0f} on this page (compare with any printed scale note)",
           "check": "calibrate on the LONGEST dimension string; verify with a second one in the other direction"}
    if a.origin:
        origin = _pts(a.origin)[0]
        out["origin_pt"] = origin
        out["points"] = [{"pt": p, "plan": [round(c, 3) for c in pdfkit.to_plan(p, origin, s)]}
                         for p in _pts(a.points or "")]
    if a.lengths:
        segs = _pts(a.lengths)
        out["lengths"] = [round(math.dist(segs[i], segs[i + 1]) * s, 3) for i in range(0, len(segs) - 1, 2)]
    ok = True
    if a.verify_points and a.verify_length:
        v1, v2 = _pts(a.verify_points)
        s2 = pdfkit.calibrate(v1, v2, a.verify_length, a.units)
        diff = 100 * (s2 - s) / s
        ok = abs(diff) <= 1.0
        out["verify"] = {"units_per_pt": s2, "diff_pct": round(diff, 2), "ok": ok,
                         "note": "within 1 % is expected; more means a distorted scan or a misread dimension"}
    else:
        out["verify"] = "not checked: pass --verify-points/--verify-length (a dimension in the other axis)"
    print(json.dumps(out, indent=2))
    sys.exit(0 if ok else 1)


def _page_list(text: str) -> list[int]:
    """"14,16,22-24" -> [14, 16, 22, 23, 24]"""
    out = []
    for part in text.split(","):
        lo, _, hi = part.strip().partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


def _cmd_pdf_align(a):
    from pdfgeom import sheets

    origin = tuple(v.strip() for v in a.origin.split(",")) if a.origin else None
    if origin and len(origin) != 2:
        raise SystemExit('--origin takes two crossing grid lines, e.g. "A,1"')
    known = {}
    for part in (a.known or "").split(","):
        if part.strip():
            label, _, value = part.partition("=")
            known[label.strip()] = float(value)
    rep = sheets.align(a.pdf, _page_list(a.pages), origin, a.units, a.units_per_pt, known)
    print(json.dumps(rep, indent=2))
    sys.exit(0 if rep["ok"] else 1)


def _cmd_pdf_windows(a):
    from pdfgeom import sheets
    from pdfgeom.model import ModelError, load, resolve_frames

    bpath = _building_path(a.project)
    raw = resolve_frames(json.loads(bpath.read_text(encoding="utf-8")))
    cals = raw.get("source", {}).get("calibrations") or []
    if not cals:
        raise SystemExit("building.json source.calibrations is empty: run pdf-align (or pdf-measure) first")
    samples = []
    for text in a.sample or []:
        page, _, box = text.partition(":")
        samples.append((int(page), tuple(float(v) for v in box.split(","))))
        if len(samples[-1][1]) != 4:
            raise SystemExit("--sample is PAGE:x0,y0,x1,y1 in page points")
    signs = [{"gap_pt": a.gap, "stroke_pt": a.stroke, "frame_pt": 0.0}] if a.gap is not None and a.stroke is not None else []
    note = None
    try:
        b = load(bpath)
    except ModelError as e:
        b, note = None, f"building.json does not load yet, so nothing was compared with it: {e.errors[:2]}"
    pdf = a.pdf or raw.get("source", {}).get("pdf")
    pdf = str((bpath.parent / pdf).resolve()) if pdf and not Path(pdf).is_absolute() else pdf
    try:
        rep = sheets.windows(pdf, cals, samples, signs, raw.get("units", "ft"), b)
    except ValueError as e:
        raise SystemExit(str(e))
    out = Path(a.out) if a.out else bpath.parent / "work" / "windows.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=1), encoding="utf-8")
    for rec in rep["pages"]:  # the full list is in the file
        rec["glazing"] = f"{len(rec['glazing'])} runs"
    rep["all_glazing"] = str(out)
    if note:
        rep["note"] = note
    print(json.dumps(rep, indent=2))


def _cmd_overlay(a):
    from pdfgeom import pdfkit

    bpath = _building_path(a.project)
    from pdfgeom.model import resolve_frames

    raw = resolve_frames(json.loads(bpath.read_text(encoding="utf-8")))
    cals = raw.get("source", {}).get("calibrations") or []
    if not cals:
        raise SystemExit("building.json source.calibrations is empty: add {page, origin_pt, units_per_pt, level}")
    pdf = a.pdf or raw.get("source", {}).get("pdf")
    pdf = str((bpath.parent / pdf).resolve()) if pdf and not Path(pdf).is_absolute() else pdf
    outs = []
    for cal in cals:
        out = bpath.parent / "work" / f"overlay_p{cal['page']}_{cal.get('level', 'all')}.png"
        crop = tuple(float(v) for v in a.crop.split(",")) if a.crop else None
        outs.append(pdfkit.overlay(pdf, cal["page"], raw, cal, str(out), dpi=a.dpi, crop=crop))
    print(json.dumps(outs, indent=2))


def _cmd_preview_png(a):
    from pdfgeom import shots

    import re as _re

    html = Path(a.html) if a.html.endswith(".html") else _building_path(a.html).parent / "work" / "model3d_preview.html"
    m = _re.search(r'"levels":(\[.*?\])', html.read_text(encoding="utf-8"))
    level_ids = [lv["id"] for lv in json.loads(m.group(1))] if m else []
    if a.level:
        level_ids = [a.level]
    mode = f"&mode={a.mode}" if a.mode else ""
    views = [("iso_" + f, f"view=iso&labels=0&from={f}" + mode) for f in ("se", "sw", "nw", "ne")] + [(f"top_{lid}", f"view=top&roof=0&level={lid}" + mode) for lid in level_ids]
    pngs = []
    for name, q in views:
        pngs.append(shots.screenshot(html, html.parent / f"{html.stem}_{name}.png", q))
    print(json.dumps({"png": pngs, "note": "look at these, then show them to the user (or have them open the HTML)"
                      if all(pngs) else "no headless Edge/Chrome found, or rendering failed"}, indent=2))


def _building_path(p: str) -> Path:
    path = Path(p)
    return path / "building.json" if path.is_dir() else path


def _cmd_init(a):
    from pdfgeom import project

    print(json.dumps(project.init(Path(a.project), Path(a.pdf) if a.pdf else None, a.name or ""), indent=2))


def _cmd_check(a):
    from pdfgeom import project, viewer
    from pdfgeom.model import ModelError

    try:
        b, geo, rep = project.check(a.project)
    except ModelError as e:
        print(json.dumps({"ok": False, "stage": "model", "errors": e.errors}, indent=2))
        sys.exit(2)
    work = _building_path(a.project).parent / "work"
    html = viewer.build(b, geo, work / "model3d_preview.html",
                        subtitle="PREVIEW before export - confirm the geometry with the user")
    rep["preview_3d"] = html
    rep.pop("info", None) if a.brief else None
    print(json.dumps(rep, indent=2, default=str))
    sys.exit(0 if rep["ok"] else 1)


def _cmd_export(a):
    from pdfgeom import project, viewer
    from pdfgeom.model import ModelError

    version = a.version or ("auto" if a.idf else project.DEFAULT_VERSION)
    if version == "auto":  # match the local EnergyPlus: it only converts files of its own version
        cmd = project.energyplus_cmd()
        version = (project.energyplus_version(cmd) if cmd else None) or project.DEFAULT_VERSION
    try:
        res = project.export(a.project, Path(a.out) if a.out else None, version=version, force=a.force)
    except ModelError as e:
        res = {"ok": False, "stage": "model", "errors": e.errors}
    if res.get("ok"):
        b, geo, _ = project.check(a.project)
        res["model3d"] = viewer.build(b, geo, Path(res["epjson"]).parent / "model3d.html",
                                      subtitle="same surfaces as the exported epJSON")
        if a.validate:
            res["validation"] = project.validate(Path(res["epjson"]))
        if a.idf:
            res["idf"] = project.to_idf(Path(res["epjson"]))
        if a.gbxml:
            res["gbxml"] = project.to_gbxml(Path(res["epjson"]))
    print(json.dumps(res, indent=2, default=str))
    failed = [res.get(k) for k in ("validation", "idf", "gbxml") if res.get(k) and res[k].get("ok") is not True]
    sys.exit(0 if res.get("ok") and not failed else 1)


def _cmd_to_idf(a):
    from pdfgeom import project

    res = project.to_idf(Path(a.epjson), Path(a.out) if a.out else None)
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["ok"] else 1)


def _cmd_to_gbxml(a):
    from pdfgeom import project

    res = project.to_gbxml(Path(a.epjson), Path(a.out) if a.out else None)
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["ok"] else 1)


def _cmd_validate(a):
    from pdfgeom import project

    res = project.validate(Path(a.epjson))
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["ok"] else 1)


def main(argv=None):
    p = argparse.ArgumentParser(prog="pdf2epjson", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create a project folder, copy + classify the PDF, render pages, write a starter building.json")
    s.add_argument("project")
    s.add_argument("--pdf")
    s.add_argument("--name")
    s.set_defaults(fn=_cmd_init)

    s = sub.add_parser("pdf-info", help="classify pages (vector/raster/mixed), list scale notes and dimension text")
    s.add_argument("pdf")
    s.set_defaults(fn=_cmd_pdf_info)

    s = sub.add_parser("pdf-render", help="render a page or crop to PNG, optionally with a labelled point grid")
    s.add_argument("pdf")
    s.add_argument("--page", type=int, default=1)
    s.add_argument("--out", required=True)
    s.add_argument("--dpi", type=int, default=150)
    s.add_argument("--crop", help="x0,y0,x1,y1 in page points (top-left origin)")
    s.add_argument("--grid", type=float, help="grid spacing in page points, labels are page coordinates")
    s.set_defaults(fn=_cmd_pdf_render)

    s = sub.add_parser("pdf-vectors", help="extract line work + positioned words from a vector page to JSON")
    s.add_argument("pdf")
    s.add_argument("--page", type=int, default=1)
    s.add_argument("--out", required=True)
    s.add_argument("--min-len", type=float, default=8.0, help="ignore lines shorter than this (points)")
    s.set_defaults(fn=_cmd_pdf_vectors)

    s = sub.add_parser("pdf-profile", help="locate straight dark lines (extension lines, wall faces) in a page crop")
    s.add_argument("pdf")
    s.add_argument("--page", type=int, default=1)
    s.add_argument("--crop", required=True, help="x0,y0,x1,y1 in page points: a narrow band across the feature")
    s.add_argument("--axis", default="x", choices=["x", "y"], help="x: vertical lines, y: horizontal lines")
    s.add_argument("--dpi", type=int, default=300)
    s.add_argument("--min-fraction", type=float, default=0.35, help="dark share of the band needed to count as a line")
    s.set_defaults(fn=_cmd_pdf_profile)

    s = sub.add_parser("pdf-measure", help="two-point scale calibration; convert page points to plan coordinates")
    s.add_argument("--calib-points", required=True, help='"x1,y1;x2,y2" page points at the ends of a dimension')
    s.add_argument("--calib-length", required=True, help="real length of that dimension, e.g. 48ft, 12'-6\", 14.6m")
    s.add_argument("--units", default="ft", choices=["ft", "m"])
    s.add_argument("--origin", help='"x,y" page point that becomes plan (0,0)')
    s.add_argument("--points", help='"x,y;x,y;..." page points to convert to plan coordinates')
    s.add_argument("--lengths", help='"x1,y1;x2,y2;x3,y3;x4,y4" pairs of page points to measure')
    s.add_argument("--verify-points", help='"x1,y1;x2,y2" ends of a dimension in the OTHER axis')
    s.add_argument("--verify-length", help="its printed length; exit 1 if the two scales differ by more than 1 %%")
    s.set_defaults(fn=_cmd_pdf_measure)

    s = sub.add_parser("pdf-align", help="calibrate several plan sheets at once on their column grid (vector PDFs)")
    s.add_argument("pdf")
    s.add_argument("--pages", required=True, help="plan sheets, e.g. 14,16,22-31")
    s.add_argument("--origin", help='two crossing grid lines that become plan (0,0), e.g. "A,1"')
    s.add_argument("--units", default="ft", choices=["ft", "m"])
    s.add_argument("--units-per-pt", type=float, help="scale from pdf-measure, if no dimension strings match the grid")
    s.add_argument("--known", help='plan coordinates of grid lines, for sheets with a grid of their own: "B=0,C=24,5=116.46"')
    s.set_defaults(fn=_cmd_pdf_align)

    s = sub.add_parser("pdf-windows", help="find the glazing drawn on the calibrated plans and compare it with the openings entered")
    s.add_argument("project", help="project folder or building.json (needs source.calibrations)")
    s.add_argument("--sample", action="append", metavar="PAGE:x0,y0,x1,y1",
                   help="crop in page points around one window; repeat for each way the set draws glass")
    s.add_argument("--gap", type=float, help="instead of --sample: distance between the two glass lines, points")
    s.add_argument("--stroke", type=float, help="with --gap: their line width, points")
    s.add_argument("--pdf", help="override source.pdf")
    s.add_argument("--out", help="default: work/windows.json in the project")
    s.set_defaults(fn=_cmd_pdf_windows)

    s = sub.add_parser("overlay", help="draw the model's rooms/openings over the plan page(s) for visual QA")
    s.add_argument("project", help="project folder or building.json")
    s.add_argument("--pdf", help="override source.pdf")
    s.add_argument("--dpi", type=int, default=200)
    s.add_argument("--crop", help="x0,y0,x1,y1 in page points (default: model extent + margin)")
    s.set_defaults(fn=_cmd_overlay)

    s = sub.add_parser("preview-png", help="render the 3D viewer to PNG (3D + top view) with headless Edge/Chrome")
    s.add_argument("html", help="project folder (uses work/model3d_preview.html) or an .html file (e.g. out/model3d.html)")
    s.add_argument("--level", help="only this level's top view (default: one top view per level)")
    s.add_argument("--mode", choices=["type", "boundary"])
    s.set_defaults(fn=_cmd_preview_png)

    s = sub.add_parser("check", help="validate building.json, run takeoff QA gates, write a 3D preview")
    s.add_argument("project")
    s.add_argument("--brief", action="store_true", help="omit the detailed info block")
    s.set_defaults(fn=_cmd_check)

    s = sub.add_parser("export", help="write the geometry as a minimal EnergyPlus model (.epJSON) + 3D viewer")
    s.add_argument("project")
    s.add_argument("--out", help="output .epJSON path (default: <project>/out/<project>.epJSON)")
    s.add_argument("--version", help='EnergyPlus version written in the Version object, or "auto" for the local '
                                     'EnergyPlus (default: 25.2, or auto with --idf)')
    s.add_argument("--validate", action="store_true", help="then run EnergyPlus on the file and report errors")
    s.add_argument("--idf", action="store_true", help="also save an .idf next to the .epJSON (converted by EnergyPlus)")
    s.add_argument("--gbxml", action="store_true", help="also save the geometry as gbXML (.xml) next to the .epJSON")
    s.add_argument("--force", action="store_true", help="export despite QA errors (only after the user accepts them)")
    s.set_defaults(fn=_cmd_export)

    s = sub.add_parser("to-idf", help="convert an .epJSON to .idf with the local EnergyPlus (--convert-only)")
    s.add_argument("epjson")
    s.add_argument("--out", help="output .idf path (default: same name next to the .epJSON)")
    s.set_defaults(fn=_cmd_to_idf)

    s = sub.add_parser("to-gbxml", help="convert the geometry of an .epJSON to gbXML, e.g. for DesignBuilder (no EnergyPlus needed)")
    s.add_argument("epjson")
    s.add_argument("--out", help="output path (default: same name next to the .epJSON, with .xml)")
    s.set_defaults(fn=_cmd_to_gbxml)

    s = sub.add_parser("validate", help="run EnergyPlus on an .epJSON and report severe errors and warnings")
    s.add_argument("epjson")
    s.set_defaults(fn=_cmd_validate)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
