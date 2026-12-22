"""Line up plan sheets on their column grid (vector PDFs only).

Every level is usually drawn at its own place on its sheet, and long buildings are split over two sheets per level.
The grid bubbles are the only thing the sheets share, so they give each sheet its calibration. A grid line is kept
as a line (direction and offset), not as a row or column, so grids of skewed wings work too.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from itertools import combinations
from statistics import median

from .pdfkit import parse_length, vectors

LABEL = re.compile(r"[A-Z]{1,2}\d{0,2}(?:\.\d{1,2})?|\d{1,2}(?:\.\d{1,2})?")  # A, B.4, 12, 6.15, AA, A7
BUBBLE = 34.0  # pt, a grid line ends within this distance of the centre of its label
FIT = 1.5  # pt, labels that agree within this distance are on the same grid line


def _normal(angle: float) -> tuple[float, float]:
    """Unit normal of a line with this direction (degrees, page axes with y down)."""
    t = math.radians(angle)
    return math.sin(t), -math.cos(t)


def _parallel(a: float, b: float, tol: float = 0.6) -> bool:
    d = abs(a - b) % 180
    return min(d, 180 - d) <= tol


def grid_lines(vec: dict) -> list[dict]:
    """Grid lines of a page: [{label, angle, offset, at}]. `offset` is the distance of the line from the page origin
    along its normal. A label counts when a line points straight at it and stops just short of it (the bubble)."""
    ends = []
    for ln in vec["lines"]:
        a, b = (ln["x0"], ln["y0"]), (ln["x1"], ln["y1"])
        ends += [(a, b, ln["len"]), (b, a, ln["len"])]
    cell: dict[tuple[int, int], list] = {}
    for e in ends:
        cell.setdefault((int(e[0][0] // BUBBLE), int(e[0][1] // BUBBLE)), []).append(e)
    out = []
    for w in vec["words"]:
        label = w["text"].strip()
        if not LABEL.fullmatch(label):
            continue
        cx, cy = (w["x0"] + w["x1"]) / 2, (w["top"] + w["bottom"]) / 2
        gx, gy = int(cx // BUBBLE), int(cy // BUBBLE)
        best: dict[int, tuple] = {}
        for near, far, length in (e for i in (-1, 0, 1) for j in (-1, 0, 1) for e in cell.get((gx + i, gy + j), [])):
            r = math.dist(near, (cx, cy))
            if not 4 < r < BUBBLE or math.dist(far, (cx, cy)) < r + 0.9 * length or length < 12:
                continue
            ang = math.degrees(math.atan2(far[1] - near[1], far[0] - near[0])) % 180
            nx, ny = _normal(ang)
            if abs((cx - near[0]) * nx + (cy - near[1]) * ny) > 2.5:
                continue
            if length > best.get(round(ang), (0, 0))[0]:
                best[round(ang)] = (length, ang, near)
        if best:
            length, ang, near = max(best.values())
            out.append({"label": label, "angle": ang, "length": length, "end": near, "at": [round(cx, 1), round(cy, 1)]})
    _same_direction(out)
    letters = {g["label"] for g in out}
    if not letters & {"M", "P"}:  # the N of a north arrow
        out = [g for g in out if g["label"] != "N" or _twin(g, out)]
    return _consistent(out)


def _same_direction(lines: list[dict]) -> None:
    """Lines of one direction get one angle, set by the long ones: a short stub at the bubble is a poor protractor."""
    left = sorted(lines, key=lambda g: -g["length"])
    while left:
        kin = [g for g in left if _parallel(g["angle"], left[0]["angle"], 0.8)]
        left = [g for g in left if not any(g is h for h in kin)]
        base = kin[0]["angle"]
        turn = [((g["angle"] - base + 90) % 180 - 90, g["length"]) for g in kin]
        ang = (base + sum(a * w for a, w in turn) / sum(w for _, w in turn)) % 180
        ang = next((q for q in (0.0, 45.0, 90.0, 135.0, 180.0) if abs(ang - q) < 0.15), round(ang, 3))
        ang = ang - 180 if ang > 179 else ang  # the normal must not flip between 179.9 and 0.1
        n = _normal(ang)
        for g in kin:
            g["angle"], g["offset"] = ang, round(g["end"][0] * n[0] + g["end"][1] * n[1], 2)


def _kind(label: str) -> str:
    return re.sub(r"\d+", "9", re.sub(r"[A-Z]", "A", label.split(".")[0]))


def _twin(g: dict, lines: list[dict]) -> bool:
    return any(h is not g and h["label"] == g["label"] and _parallel(h["angle"], g["angle"])
               and abs(h["offset"] - g["offset"]) < FIT for h in lines)


def _consistent(lines: list[dict]) -> list[dict]:
    """Drop section marks, keynotes and title-block text: the lines of one direction carry one kind of label (letters
    or numbers), and two labels never share a line."""
    keep = []
    for g in lines:
        kin = [h for h in lines if _parallel(h["angle"], g["angle"])]
        score: Counter = Counter()
        for label in {h["label"] for h in kin}:
            score[_kind(label)] += 1 + 2 * any(_twin(h, kin) for h in kin if h["label"] == label)
        same = [h for h in kin if _kind(h["label"]) == _kind(g["label"])]
        if score[_kind(g["label"])] < max(score.values()) or len({h["label"] for h in same}) < 2:
            continue
        rivals = [h for h in same if h["label"] != g["label"] and abs(h["offset"] - g["offset"]) < FIT]
        if rivals and not _twin(g, kin):
            continue
        keep.append(g)
    return keep


def _merge(lines: list[dict]) -> list[dict]:
    """One entry per grid line: the bubbles at both ends agree; a jogged bubble (moved aside to make room) does not."""
    out: list[dict] = []
    for g in lines:
        for h in out:
            if h["label"] == g["label"] and _parallel(h["angle"], g["angle"]) and abs(h["offset"] - g["offset"]) < FIT:
                h["n"] += 1
                break
        else:
            out.append({**g, "n": 1})
    return out


def _standard(units_per_pt: float, units: str) -> bool:
    """Is this a scale people draw at (1/8" = 1'-0", 1:100, ...)?"""
    if units == "ft":  # points per foot of 1/16, 3/32, 1/8, 3/16, 1/4 in per foot and 1" = 10, 20, 30, 40 ft
        usual = [1 / p for p in (4.5, 6.75, 9.0, 13.5, 18.0, 7.2, 3.6, 2.4, 1.8)]
    else:
        usual = [n * 0.0254 / 72 for n in (50, 75, 100, 125, 150, 200, 250, 500)]
    return any(abs(units_per_pt / u - 1) < 0.003 for u in usual)


def scale_from_dimensions(vec: dict, lines: list[dict], units: str = "ft", expect: float | None = None) -> dict | None:
    """Plan units per point: the ratio that the dimension strings between grid lines agree on. With `expect`, also
    count the strings that agree with that scale."""
    dims = []
    for w in vec["dimension_words"]:
        try:
            v = parse_length(w["text"], units)
        except (ValueError, KeyError):
            continue
        if v > (3 if units == "ft" else 1):
            dims.append(((w["x0"] + w["x1"]) / 2, (w["top"] + w["bottom"]) / 2, v))
    votes = []
    for a, b in combinations(_merge(lines), 2):
        if not _parallel(a["angle"], b["angle"], 0.2):
            continue
        nx, ny = _normal(a["angle"])
        d = abs(a["offset"] - b["offset"])
        if d < 30:
            continue
        mid = (a["offset"] + b["offset"]) / 2
        votes += [(v / d, a["label"], b["label"], v) for x, y, v in dims if abs(x * nx + y * ny - mid) < 0.06 * d]
    if not votes:
        return None
    best = max(votes, key=lambda v: len({(q[1], q[2]) for q in votes if abs(q[0] / v[0] - 1) < 0.003}))
    agree = [q for q in votes if abs(q[0] / best[0] - 1) < 0.003]
    pairs = {(q[1], q[2]) for q in agree}
    scale = median(q[0] for q in agree)
    if expect:
        return {"units_per_pt": scale, "grid_spacings_that_agree": len(pairs),
                "agree_with_expected": len({(q[1], q[2]) for q in votes if abs(q[0] / expect - 1) < 0.003})}
    return {"units_per_pt": scale, "grid_spacings_that_agree": len(pairs), "usual_scale": _standard(scale, units),
            "examples": [f"{a}-{b} = {v:.3f}" for _, a, b, v in agree[:4]]}


def _fit(page: list[dict], ref: list[dict]) -> dict | None:
    """Scale k and shift t that put the reference grid on this page: offset_page = k * offset_ref + n . t."""
    pairs = [(g, r) for g in page for r in ref if g["label"] == r["label"] and _parallel(g["angle"], r["angle"])]
    if len({g["label"] for g, _ in pairs}) < 2:
        return None
    ratios = [1.0]
    for (g1, r1), (g2, r2) in combinations(pairs, 2):
        if g1["label"] != g2["label"] and _parallel(g1["angle"], g2["angle"], 0.2) and abs(r1["offset"] - r2["offset"]) > 60:
            k = (g1["offset"] - g2["offset"]) / (r1["offset"] - r2["offset"])
            if 0.05 < k < 20 and abs(k - 1) > 0.004:
                ratios.append(k)
    common = Counter(round(math.log(k) / 0.01) for k in ratios[1:])
    tries = [1.0] + [median(k for k in ratios[1:] if round(math.log(k) / 0.01) == c) for c, _ in common.most_common(3)]
    best = None
    for k in tries:
        for (g1, r1), (g2, r2) in combinations(pairs, 2):
            n1, n2 = _normal(g1["angle"]), _normal(g2["angle"])
            det = n1[0] * n2[1] - n1[1] * n2[0]
            if abs(det) < 0.1:
                continue
            c1, c2 = g1["offset"] - k * r1["offset"], g2["offset"] - k * r2["offset"]
            t = ((c1 * n2[1] - c2 * n1[1]) / det, (n1[0] * c2 - n2[0] * c1) / det)
            res = [(g, r, g["offset"] - k * r["offset"] - _normal(g["angle"])[0] * t[0] - _normal(g["angle"])[1] * t[1])
                   for g, r in pairs]
            good = [q for q in res if abs(q[2]) < FIT]
            n = len({q[0]["label"] for q in good})
            err = sum(abs(q[2]) for q in good)
            if best is None or (n, -err) > (best["n"], -best["err"]):
                best = {"n": n, "err": err, "k": k, "t": t, "good": good}
    if not best:
        return None
    # refine the shift on all lines that agree (least squares, 2 x 2)
    a11 = a12 = a22 = b1 = b2 = 0.0
    for g, r, _ in best["good"]:
        nx, ny = _normal(g["angle"])
        c = g["offset"] - best["k"] * r["offset"]
        a11, a12, a22, b1, b2 = a11 + nx * nx, a12 + nx * ny, a22 + ny * ny, b1 + nx * c, b2 + ny * c
    det = a11 * a22 - a12 * a12
    if abs(det) > 1e-9:
        best["t"] = ((b1 * a22 - b2 * a12) / det, (a11 * b2 - a12 * b1) / det)
    nx_ny = [(_normal(g["angle"]), g["offset"] - best["k"] * r["offset"]) for g, r, _ in best["good"]]
    best["max_residual_pt"] = max(abs(c - n[0] * best["t"][0] - n[1] * best["t"][1]) for n, c in nx_ny)
    first = best["good"][0][0]["angle"]
    best["labels"] = sorted({g["label"] for g, _, _ in best["good"]})
    best["both_directions"] = any(not _parallel(g["angle"], first, 10) for g, _, _ in best["good"])
    best["moved_bubbles"] = sorted({g["label"] for g, _ in pairs} - set(best["labels"]))
    return best


def _convincing(f: dict) -> bool:
    """Two unrelated grids always share a few labels; a real match has most labels in place, in both directions."""
    per_way = Counter(round(g["angle"] / 10) % 18 for g in {q[0]["label"]: q[0] for q in f["good"]}.values())
    enough = f["n"] >= (4 if abs(f["k"] - 1) < 0.002 else 7)
    weakest = min(sorted(per_way.values())[-2:])
    if weakest == 1 and len(per_way) >= 2:  # sheets that meet in a single line: both ends of it must agree
        way = min(per_way, key=per_way.get)
        ends = [q for q in f["good"] if round(q[0]["angle"] / 10) % 18 == way]
        enough = enough and f["n"] >= 8 and len({tuple(q[0]["at"]) for q in ends}) >= 2
    return enough and len(per_way) >= 2 and \
        f["n"] >= 0.6 * (f["n"] + len(f["moved_bubbles"]))


def _settled(table: list[dict]) -> list[dict]:
    """One position per grid line, the one most bubbles agree on; `sure` when at least two bubbles do, most bubbles
    with that label do, and it carries the usual kind of label for its direction."""
    def clear(g):  # tags and notes turn up all over the place, a grid line only where it is
        same = [h["n"] for h in table if h["label"] == g["label"] and _parallel(h["angle"], g["angle"])]
        return g["n"] > 1 and 2 * g["n"] > sum(same)

    out = []
    for g in table:
        same = [h for h in table if h["label"] == g["label"] and _parallel(h["angle"], g["angle"])]
        if g is not max(same, key=lambda h: h["n"]):
            continue
        kinds: Counter = Counter()
        for h in table:
            if _parallel(h["angle"], g["angle"]) and clear(h):
                kinds[_kind(h["label"])] += h["n"]
        out.append({**g, "sure": clear(g) and kinds[_kind(g["label"])] == max(kinds.values())})
    return out


def _crossing(table: list[dict], origin) -> tuple[float, float] | str:
    if origin:
        lines = []
        for lab in origin:
            hit = [g for g in table if g["label"] == lab]
            if not hit:
                return f"origin grid line {lab} was not found; the sheets have {', '.join(sorted({g['label'] for g in table}))}"
            lines.append(max(hit, key=lambda g: g["n"]))
    else:
        good = [g for g in table if g["sure"]] or table
        ways = Counter(round(g["angle"]) for g in good)
        a = min(good, key=lambda g: (-ways[round(g["angle"])], g["label"]))
        lines = [a, min((g for g in good if not _parallel(g["angle"], a["angle"], 10)),
                        key=lambda g: (-ways[round(g["angle"])], g["label"]), default=a)]
    (n1, c1), (n2, c2) = ((_normal(g["angle"]), g["offset"]) for g in lines)
    det = n1[0] * n2[1] - n1[1] * n2[0]
    if abs(det) < 0.1:
        return "the two origin grid lines must cross each other"
    return (c1 * n2[1] - c2 * n1[1]) / det, (n1[0] * c2 - n2[0] * c1) / det


def align(pdf_path: str, pages: list[int], origin: tuple[str, str] | None = None, units: str = "ft",
          units_per_pt: float | None = None, known: dict[str, float] | None = None, _vectors=None) -> dict:
    """Calibrate every sheet to one plan coordinate system.

    origin: two crossing grid lines, e.g. ("A.1", "1"), that become plan (0, 0); default: the first two found.
    known: plan coordinate of grid lines, for sheets that share no label with the others (x of a vertical line,
    y of a horizontal one), e.g. {"A.3": 0.125, "5": 116.46}.
    """
    vecs = _vectors or {p: vectors(pdf_path, p, min_len=8.0) for p in pages}
    grids = {p: grid_lines(vecs[p]) for p in pages}
    _same_direction([g for lines in grids.values() for g in lines])  # the wings have the same angles on every sheet
    scales = {p: scale_from_dimensions(vecs[p], grids[p], units) for p in pages}
    warnings = [f"page {p}: no grid bubbles found" for p in pages if not grids[p]]
    usable = [p for p in pages if len({g["label"] for g in grids[p]}) >= 2]
    if not usable:
        return {"ok": False, "warnings": warnings + ["no page has a readable grid; calibrate with pdf-measure"]}

    def quality(p):
        q = scales[p] or {}
        return q.get("grid_spacings_that_agree", 0) + 2 * q.get("usual_scale", False), len({g["label"] for g in grids[p]})

    first = max(usable, key=quality)
    s_ref = units_per_pt or (scales[first] or {}).get("units_per_pt")
    if not units_per_pt and quality(first)[0] < 5:
        s_ref = None  # one or two matches can be a coincidence
    if not s_ref:
        return {"ok": False, "warnings": warnings + ["no dimension strings match the grid spacing; pass --units-per-pt "
                                                     "(from pdf-measure)"]}
    table = _merge(grids[first])  # the grid in the coordinates of the first page
    placed: dict[int, tuple[float, tuple[float, float], dict]] = {}
    todo = list(usable)

    def place_all():
        while todo:
            fits = [(f["n"], -f["max_residual_pt"], p, f) for p in todo if (f := _fit(grids[p], table))
                    and _convincing(f)]
            if not fits:
                return
            _, _, p, f = max(fits, key=lambda q: q[:3])
            todo.remove(p)
            k, t = f["k"], f["t"]
            placed[p] = (k, t, f)
            for g in _merge(grids[p]):  # every sheet votes on where a line is: bubbles moved aside differ from sheet to sheet
                n = _normal(g["angle"])
                off = (g["offset"] - n[0] * t[0] - n[1] * t[1]) / k
                same = next((h for h in table if h["label"] == g["label"] and _parallel(h["angle"], g["angle"])
                             and abs(h["offset"] - off) < FIT), None)
                if p == first:
                    continue
                if same:
                    same["n"] += g["n"]
                else:
                    table.append({**g, "offset": off})

    place_all()
    table[:] = _settled(table)
    zero = _crossing(table, origin)
    if isinstance(zero, str):
        return {"ok": False, "warnings": warnings + [zero]}
    if known and todo:
        for lab, v in known.items():  # lines the user gave, for sheets with a grid of their own
            for ang in (90.0, 0.0):
                if any(g["label"] == lab and _parallel(g["angle"], ang) for p in todo for g in grids[p]):
                    off = zero[0] + v / s_ref if ang == 90.0 else -(zero[1] - v / s_ref)
                    table.append({"label": lab, "angle": ang, "offset": off, "n": 9, "at": None})
        place_all()
        table[:] = _settled(table)
    cal = {}
    for p, (k, t, f) in placed.items():
        cal[p] = {"page": p, "origin_pt": [round(k * zero[0] + t[0], 2), round(k * zero[1] + t[1], 2)],
                  "units_per_pt": s_ref / k, "grid_lines_used": len(f["labels"]),
                  "max_residual": round(f["max_residual_pt"] * s_ref / k, 3)}
        if f["moved_bubbles"]:
            cal[p]["bubbles_drawn_aside"] = f["moved_bubbles"]
        own = scale_from_dimensions(vecs[p], grids[p], units, expect=cal[p]["units_per_pt"])
        if own and own["grid_spacings_that_agree"] > max(4 - 2 * _standard(own["units_per_pt"], units),
                                                              2 * own["agree_with_expected"]):
            warnings.append(f"page {p}: its own dimensions give {own['units_per_pt']:.5f} {units}/pt, the grid gives "
                            f"{cal[p]['units_per_pt']:.5f}; check the sheet")
    for p in todo:
        labels = ", ".join(sorted({g["label"] for g in grids[p]}))
        warnings.append(f"page {p}: shares too few grid lines with the other sheets to be placed (it has {labels}). Add a "
                        "sheet that shows both grids (a key plan) to --pages, or give the plan coordinates of two or "
                        "more of its lines in each direction with --known")
    out, unsure = {}, []
    for g in sorted(table, key=lambda g: (round(g["angle"]), g["offset"])):
        n = _normal(g["angle"])
        if not g["sure"]:
            unsure.append(g["label"])
            continue
        d = (g["offset"] - zero[0] * n[0] - zero[1] * n[1]) * s_ref
        ang = -g["angle"] % 180  # plan y runs up
        if _parallel(g["angle"], 90):
            out.setdefault("x", {}).setdefault(g["label"], round(d, 3))
        elif _parallel(g["angle"], 0):
            out.setdefault("y", {}).setdefault(g["label"], round(d, 3))
        else:
            out.setdefault("skewed", {}).setdefault(g["label"], {"angle_deg": round(ang, 2), "distance": round(d, 3)})
    return {"ok": len(cal) == len(pages), "units": units, "scale_page": first,
            "scale_check": scales[first] or "given by the user", "grid": out,
            "labels_not_confirmed": sorted(set(unsure)),
            "calibrations": [cal[p] for p in pages if p in cal], "warnings": warnings,
            "next": "compare `grid` with the printed dimension strings, copy `calibrations` into source.calibrations and "
                    "add each page's level"}
