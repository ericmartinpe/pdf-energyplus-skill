"""Sheet alignment on the column grid and glazing detection, on a synthetic plan set.

Three sheets at 1/8" = 1'-0" (9 pt per foot): the same grid at different places on the page, with a wing skewed by
30 degrees; the third sheet has a grid of its own.
"""

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from pdfgeom import sheets

CLI = Path(__file__).parents[1] / "skills" / "pdf-energyplus" / "scripts" / "pdf2epjson.py"
W, H, S = 1300, 1000, 9.0  # page size and points per foot
X = {"1": 0, "2": 24, "3": 48, "4": 72}
Y = {"A": 0, "B": 20, "C": 44, "D": 60}
WING = {"W1": 10, "W2": 30, "W3": 50}  # distance along the normal of lines at 30 degrees
ORIGIN = {1: (350, 800), 2: (411.5, 742.3), 3: (380, 820)}  # page points, y down
WINDOWS = [(12, 0, 6, 0), (36, 0, 8, 0), (60, 0, 6, 0), (0, 30, 5, 90)]  # x, y, width, angle


def _sheet(pdf, n):
    import matplotlib.pyplot as plt

    fig = plt.figure(figsize=(W / 72, H / 72))
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set(xlim=(0, W), ylim=(H, 0))
    ax.axis("off")
    ox, oy = ORIGIN[n]

    def pt(x, y):
        return ox + x * S, oy - y * S

    def line(a, b, w=0.4):
        ax.plot([a[0], b[0]], [a[1], b[1]], color="k", lw=w, solid_capstyle="butt")

    def text(x, y, s, size=9):
        ax.text(x, y, s, ha="center", va="center", fontsize=size)

    def bubble(end, toward, label):
        d = math.dist(end, toward)
        text(end[0] + (end[0] - toward[0]) / d * 13, end[1] + (end[1] - toward[1]) / d * 13, label)

    rename = {"1": "11", "2": "12", "3": "13", "4": "14", "A": "K", "B": "L", "C": "Q", "D": "R"} if n == 3 else {}
    for lab, x in X.items():
        a, b = pt(x, -12), pt(x, 68)
        line(a, b)
        bubble(b, a, rename.get(lab, lab))
        if n == 2 and lab == "2":  # this bubble is drawn aside, with a jogged line
            c = (a[0] + 30, a[1] + 20)
            line(a, c)
            line(c, (c[0], c[1] + 20))
            bubble((c[0], c[1] + 20), c, lab)
        else:
            bubble(a, b, rename.get(lab, lab))
    for lab, y in Y.items():
        a, b = pt(-12, y), pt(80, y)
        line(a, b)
        bubble(a, b, rename.get(lab, lab))
        bubble(b, a, rename.get(lab, lab))
    if n < 3:
        u, v = (math.cos(math.pi / 6), math.sin(math.pi / 6)), (-math.sin(math.pi / 6), math.cos(math.pi / 6))
        for lab, d in WING.items():
            a, b = (pt(u[0] * t + v[0] * d, u[1] * t + v[1] * d) for t in (-20, 90))
            line(a, b)
            bubble(a, b, lab)
            bubble(b, a, lab)
        xs, ys = list(X.values()), list(Y.values())
        for p, q in zip(xs, xs[1:]):
            text(*pt((p + q) / 2, -5), f"{q - p}'-0\"", 7)
        for p, q in zip(ys, ys[1:]):
            text(*pt(-5, (p + q) / 2), f"{q - p}'-0\"", 7)
    ax.annotate("", (1200, 60), (1200, 100), arrowprops={"arrowstyle": "->"})  # north arrow
    text(1200, 112, "N")
    # building 72 x 44 ft: glass is two lines 0.5 pt apart inside a frame 3 pt deep
    for x, y, w, ang in WINDOWS:
        t = math.radians(ang)
        c, s = math.cos(t), math.sin(t)

        def along(d, off):
            px, py = pt(x + d * c, y + d * s)
            return px + off * s, py + off * c

        for off in (-0.25, 0.25):  # two lites with a mullion
            line(along(-w / 2 + 0.2, off), along(-0.1, off), 0.8)
            line(along(0.1, off), along(w / 2 - 0.2, off), 0.8)
        for off in (-1.5, 1.5):
            line(along(-w / 2, off), along(w / 2, off), 0.25)
    for off in (-0.25, 0.25):  # decoy: a shower screen in the middle of the plan
        a, b = pt(30, 20), pt(34, 20)
        line((a[0], a[1] + off), (b[0], b[1] + off), 0.8)
    pdf.savefig(fig)
    plt.close(fig)


@pytest.fixture(scope="module")
def plans(tmp_path_factory):
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    from matplotlib.backends.backend_pdf import PdfPages

    out = tmp_path_factory.mktemp("grid") / "plans.pdf"
    with matplotlib.rc_context({"pdf.fonttype": 42}), PdfPages(out) as pdf:
        for n in (1, 2, 3):
            _sheet(pdf, n)
    return str(out)


def test_two_sheets_get_the_same_plan_coordinates(plans):
    r = sheets.align(plans, [1, 2], origin=("A", "1"))
    assert r["ok"], r["warnings"]
    for cal in r["calibrations"]:
        assert cal["origin_pt"] == pytest.approx(ORIGIN[cal["page"]], abs=0.3)
        assert 1 / cal["units_per_pt"] == pytest.approx(S, rel=1e-3)
        assert cal["max_residual"] < 0.05
    assert r["grid"]["x"] == pytest.approx(X, abs=0.05)
    assert r["grid"]["y"] == pytest.approx(Y, abs=0.05)
    wing = r["grid"]["skewed"]
    assert {k: abs(v["distance"]) for k, v in wing.items()} == pytest.approx(WING, abs=0.05)
    assert all(v["angle_deg"] == pytest.approx(30, abs=0.05) for v in wing.values())
    assert "N" not in str(r["grid"])


def test_a_sheet_with_its_own_grid_is_reported_until_its_lines_are_given(plans):
    r = sheets.align(plans, [1, 2, 3], origin=("A", "1"))
    assert not r["ok"]
    assert [c["page"] for c in r["calibrations"]] == [1, 2]
    assert any(w.startswith("page 3") and "--known" in w for w in r["warnings"])
    r = sheets.align(plans, [1, 2, 3], origin=("A", "1"), known={"11": 0, "14": 72, "K": 0, "Q": 44})
    assert r["ok"], r["warnings"]
    assert r["calibrations"][2]["origin_pt"] == pytest.approx(ORIGIN[3], abs=0.3)


def test_no_dimension_strings_means_no_guess_about_the_scale(plans):
    r = sheets.align(plans, [3])
    assert not r["ok"] and "--units-per-pt" in r["warnings"][-1]
    assert sheets.align(plans, [3], units_per_pt=1 / S)["ok"]


def test_align_command(plans):
    r = subprocess.run([sys.executable, str(CLI), "pdf-align", plans, "--pages", "1-2", "--origin", "A,1"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(json.loads(r.stdout)["calibrations"]) == 2
