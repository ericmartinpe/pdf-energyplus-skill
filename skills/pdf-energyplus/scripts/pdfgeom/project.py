"""Project-level commands: init, check, export, validate, to_idf, to_gbxml."""

from __future__ import annotations

import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from . import epjson, gbxml, geometry, model, pdfkit, qa

DEFAULT_VERSION = "25.2"  # EnergyPlus version written to the Version object unless the user asks otherwise

STARTER = {
    "schema": model.SCHEMA,
    "units": "ft",
    "project": {"name": "", "north_arrow_deg": 0},
    "source": {"pdf": "", "kind": "", "stated": {}, "dimension_chains": [], "calibrations": []},
    "levels": [],
    "foundation": {"type": None},
    "attic": {"roof_pitch": None},
    "rooms": [],
    "openings": [],
    "assumptions": [],
}


def bpath(project: str | Path) -> Path:
    p = Path(project).resolve()
    return p / "building.json" if p.is_dir() else p


def init(project: Path, pdf: Path | None, name: str) -> dict:
    project.mkdir(parents=True, exist_ok=True)
    (project / "work").mkdir(exist_ok=True)
    out = {"project": str(project)}
    starter = json.loads(json.dumps(STARTER))
    starter["project"]["name"] = name or project.name
    if pdf:
        (project / "plans").mkdir(exist_ok=True)
        dest = project / "plans" / pdf.name
        if pdf.resolve() != dest.resolve():
            shutil.copy2(pdf, dest)
        inf = pdfkit.info(str(dest))
        (project / "work" / "pdf_info.json").write_text(json.dumps(inf, indent=2), encoding="utf-8")
        pages = []
        for pg in inf["pages"]:
            png = project / "work" / "pages" / f"p{pg['page']}.png"
            pdfkit.render(str(dest), pg["page"], str(png), dpi=100)
            pages.append({"page": pg["page"], "kind": pg["kind"], "png": str(png),
                          "main_image_dpi": pg.get("main_image_dpi"), "scale_notes": pg["scale_notes_in_text_layer"]})
        starter["source"]["pdf"] = f"plans/{pdf.name}"
        starter["source"]["kind"] = inf["overall"]
        imperial = sum(len(p["dimension_strings_in_text_layer"]) for p in inf["pages"])
        metric = sum(len(p.get("metric_mm_like_numbers", [])) for p in inf["pages"])
        if metric > 3 * max(imperial, 1):
            starter["units"] = "mm"
        out["units_guess"] = f"{starter['units']} (imperial-looking strings: {imperial}, metric-looking numbers: " \
                             f"{metric}); check on the drawings"
        out.update(pdf_kind=inf["overall"], pages=pages, warning=inf.get("warning"))
    b = project / "building.json"
    if not b.exists():
        b.write_text(json.dumps(starter, indent=2), encoding="utf-8")
        out["building_json"] = str(b) + " (starter written)"
    else:
        out["building_json"] = str(b) + " (exists, not overwritten)"
    return out


def check(project) -> tuple[model.Building, dict, dict]:
    b = model.load(bpath(project))
    geo = geometry.build(b)
    rep = qa.check(b, geo)
    return b, geo, rep


def export(project, out: Path | None = None, version: str = DEFAULT_VERSION, force: bool = False) -> dict:
    bp = bpath(project)
    b, geo, rep = check(bp)
    if rep["errors"] and not force:
        return {"ok": False, "stage": "qa", "errors": rep["errors"], "warnings": rep["warnings"],
                "hint": "fix the takeoff (or rerun with --force after the user accepts the errors)"}
    out = out or bp.parent / "out" / f"{bp.parent.name}.epJSON"
    res = {"ok": True, **epjson.write(b, geo, out, version)}
    confirmed = b.raw.get("source", {}).get("geometry_confirmed")
    if not confirmed:
        res["warning"] = "source.geometry_confirmed is not set: the user has not confirmed this geometry"
    res["qa_warnings"] = rep["warnings"]
    res["zones"] = {z: {"name": b.room(z).name if v["kind"] == "room" else z, "floor_area_m2": round(v["floor_area"], 2),
                        "conditioned": bool(v.get("conditioned"))} for z, v in geo["zones"].items()}
    return res


def energyplus_exe() -> Path | None:
    if os.environ.get("PDF2EPJSON_ENERGYPLUS"):
        exe = Path(os.environ["PDF2EPJSON_ENERGYPLUS"])
        return exe if exe.is_file() else None
    for name in ("energyplus", "energyplus.exe"):
        if shutil.which(name):
            return Path(shutil.which(name))
    # default install folders of the EnergyPlus installers, newest first
    roots = glob.glob(r"C:\EnergyPlusV*") + glob.glob("/usr/local/EnergyPlus-*") + \
        glob.glob("/Applications/EnergyPlus-*")
    for root in sorted(roots, key=_version_key, reverse=True):
        for name in ("energyplus.exe", "energyplus"):
            if (Path(root) / name).exists():
                return Path(root) / name
    return None


_PIP_RUNNER = ("import sys\nfrom pyenergyplus.api import EnergyPlusAPI\napi = EnergyPlusAPI()\n"
               "a = sys.argv[1:]\n"
               "if a == ['--version']: print('EnergyPlus, Version', api.functional.ep_version()); sys.exit(0)\n"
               "sys.exit(api.runtime.run_energyplus(api.state_manager.new_state(), a))\n")


def energyplus_cmd() -> list[str] | None:
    """Command prefix that runs EnergyPlus: an installed executable, else the pip package `pyenergyplus-lbnl`
    (`uv run --with pyenergyplus-lbnl==25.2.0 scripts/pdf2epjson.py ...`), else None."""
    exe = energyplus_exe()
    if exe:
        return [str(exe)]
    if not os.environ.get("PDF2EPJSON_ENERGYPLUS") and importlib.util.find_spec("pyenergyplus"):
        return [sys.executable, "-c", _PIP_RUNNER]
    return None


def _version_key(path: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", Path(path).name))


# Added to a temporary copy only, so EnergyPlus processes the geometry (enclosure, convexity, interzone
# pairs, subsurface placement) during one short design day. Not written to the exported file.
VALIDATION_OBJECTS = {
    "SimulationControl": {"SimulationControl 1": {
        "do_zone_sizing_calculation": "No", "do_system_sizing_calculation": "No", "do_plant_sizing_calculation": "No",
        "run_simulation_for_sizing_periods": "Yes", "run_simulation_for_weather_file_run_periods": "No"}},
    "Timestep": {"Timestep 1": {"number_of_timesteps_per_hour": 4}},
    "Site:Location": {"Validation site": {"latitude": 40.0, "longitude": -100.0, "time_zone": -7.0, "elevation": 0.0}},
    "SizingPeriod:DesignDay": {"Validation day": {
        "month": 7, "day_of_month": 21, "day_type": "SummerDesignDay", "maximum_dry_bulb_temperature": 30.0,
        "daily_dry_bulb_temperature_range": 10.0, "humidity_condition_type": "WetBulb",
        "wetbulb_or_dewpoint_at_maximum_dry_bulb": 20.0, "barometric_pressure": 101325.0, "wind_speed": 3.0,
        "wind_direction": 180.0, "solar_model_indicator": "ASHRAEClearSky", "sky_clearness": 1.0}},
    "Output:Diagnostics": {"Output:Diagnostics 1": {"diagnostics": [{"key": "DisplayExtraWarnings"}]}},
}


# warnings caused by what the export deliberately leaves out (outputs, ground temperatures, HVAC)
IGNORED_WARNINGS = ("No reporting elements have been requested",
                    "Surfaces with interface to Ground found but no \"Ground Temperatures\" were input",
                    "No Timestep object found")


def _messages(err: str) -> list[tuple[str, str]]:
    """eplusout.err as (level, message) with continuation lines joined."""
    out: list[tuple[str, str]] = []
    for ln in err.splitlines():
        s = ln.strip()
        for tag, level in (("** Severe  **", "severe"), ("**  Fatal  **", "fatal"), ("** Warning **", "warning")):
            if s.startswith(tag):
                out.append((level, s[len(tag):].strip()))
                break
        else:
            if s.startswith("**   ~~~   **") and out:
                out[-1] = (out[-1][0], out[-1][1] + " | " + s[len("**   ~~~   **"):].strip())
    return out


def validate(path: Path) -> dict:
    """Run EnergyPlus on a copy of the file with a temporary design day and report its errors."""
    cmd = energyplus_cmd()
    exe = cmd and (cmd[0] if len(cmd) == 1 else "pip package pyenergyplus-lbnl")
    if not cmd:
        return {"ok": None, "error": "EnergyPlus not found: install it, add `--with pyenergyplus-lbnl==25.2.0` to `uv run`, or set PDF2EPJSON_ENERGYPLUS to energyplus(.exe)"}
    ep = json.loads(path.read_text(encoding="utf-8"))
    for key in ("SimulationControl", "Timestep", "SizingPeriod:DesignDay", "RunPeriod"):
        ep.pop(key, None)
    extra = json.loads(json.dumps(VALIDATION_OBJECTS))
    if set(ep.get("Site:Location") or {}) - {"Site not set"}:
        extra.pop("Site:Location")  # the file has its own site
    ep.update(extra)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_in = Path(tmp) / "validate.epJSON"
        tmp_in.write_text(json.dumps(ep), encoding="utf-8")
        t0 = time.time()
        r = subprocess.run([*cmd, "--output-directory", tmp, str(tmp_in)], capture_output=True, text=True,
                           timeout=600)
        err_file = Path(tmp) / "eplusout.err"
        err = err_file.read_text(encoding="utf-8", errors="replace") if err_file.exists() else ""
    msgs = _messages(err)
    severe = [m for lv, m in msgs if lv in ("severe", "fatal")]
    warn = list(dict.fromkeys(m for lv, m in msgs if lv == "warning" and not any(i in m for i in IGNORED_WARNINGS)))
    version = next((m for m in warn if m.startswith("Version: in IDF")), None)
    done = next((ln.strip() for ln in err.splitlines() if "EnergyPlus Completed Successfully" in ln
                 or "EnergyPlus Terminated" in ln), "")
    return {"ok": r.returncode == 0 and not severe, "energyplus": str(exe), "seconds": round(time.time() - t0, 1),
            "summary": done, "severe": severe[:20], "warnings": warn[:40], "n_warnings": len(warn),
            "note": "run on a temporary copy with a placeholder design day; the exported file is unchanged. Ignored: "
                    "missing output requests and ground temperatures (not part of a geometry export)",
            "stdout_tail": "" if r.returncode == 0 else r.stdout[-1500:],
            **({"version_mismatch": f"{version}: re-export with `export --version <this EnergyPlus version>`, "
                                    "or validate with the EnergyPlus version you will simulate with"}
               if version else {})}


def energyplus_version(cmd: list[str]) -> str | None:
    """Major.minor of an EnergyPlus executable, e.g. "25.2"."""
    try:
        r = subprocess.run([*cmd, "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"Version (\d+)\.(\d+)", r.stdout + r.stderr)
    return f"{m.group(1)}.{m.group(2)}" if m else None


def file_version(ep: dict) -> str | None:
    v = next(iter((ep.get("Version") or {}).values()), {}).get("version_identifier")
    return str(v) if v is not None else None


def to_idf(path: Path, out: Path | None = None) -> dict:
    """Convert an .epJSON to .idf with the local EnergyPlus (`energyplus --convert-only`).

    The epJSON stays the source of truth; the IDF is a converted copy written next to it by default.
    """
    cmd = energyplus_cmd()
    exe = cmd and (cmd[0] if len(cmd) == 1 else "pip package pyenergyplus-lbnl")
    if not cmd:
        return {"ok": None, "error": "EnergyPlus not found: install it, add `--with pyenergyplus-lbnl==25.2.0` to `uv run`, or set PDF2EPJSON_ENERGYPLUS to the full path "
                                     "of energyplus(.exe). The .epJSON is unchanged."}
    path = path.resolve()
    out = (out or path.with_suffix(".idf")).resolve()
    ep_ver, f_ver = energyplus_version(cmd), file_version(json.loads(path.read_text(encoding="utf-8")))
    if ep_ver and f_ver and ep_ver != f_ver:
        # EnergyPlus skips the conversion on a version mismatch (and still exits 0)
        return {"ok": False, "idf": None, "energyplus": str(exe), "energyplus_version": ep_ver, "file_version": f_ver,
                "error": f"the file declares EnergyPlus {f_ver} but the local EnergyPlus is {ep_ver}, and EnergyPlus "
                         f"only converts files of its own version: re-export with `export --version {ep_ver} --idf`"}
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run([*cmd, "--convert-only", "--output-directory", tmp, str(path)], capture_output=True,
                           text=True, timeout=600)
        err_file = Path(tmp) / "eplusout.err"
        err = err_file.read_text(encoding="utf-8", errors="replace") if err_file.exists() else ""
        converted = Path(tmp) / (path.stem + ".idf")
        ok = r.returncode == 0 and converted.exists()
        if ok:
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(converted), str(out))
    msgs = _messages(err)
    res = {"ok": ok, "idf": str(out) if ok else None, "energyplus": str(exe), "energyplus_version": ep_ver,
           "file_version": f_ver, "severe": [m for lv, m in msgs if lv in ("severe", "fatal")][:20],
           "warnings": list(dict.fromkeys(m for lv, m in msgs if lv == "warning"))[:20]}
    if not ok:
        res["stdout_tail"] = r.stdout[-1500:]
    return res


def to_gbxml(path: Path, out: Path | None = None) -> dict:
    """Convert the geometry of an .epJSON to gbXML (no EnergyPlus needed), e.g. for DesignBuilder.

    The default extension is .xml: DesignBuilder does not list .gbxml files.
    """
    path = path.resolve()
    out = (out or path.with_suffix(".xml")).resolve()
    try:
        root, rep = gbxml.build(json.loads(path.read_text(encoding="utf-8")))
    except model.ModelError as e:
        return {"ok": False, "gbxml": None, "errors": e.errors}
    out.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(out, encoding="utf-8", xml_declaration=True)
    return {"ok": True, "gbxml": str(out), **rep}
