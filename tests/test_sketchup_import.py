"""The export opens in SketchUp-based editors without surfaces being subdivided."""

import copy
import math

import pytest
from test_opening_merge import raw_with, run

from pdfgeom import epjson, model


def skewed(rounding):
    """Two rooms side by side and one along both, turned 37 degrees, with coordinates typed to `rounding` decimals."""
    t = math.radians(37)

    def turn(pts):
        return [[round(x * math.cos(t) - y * math.sin(t), rounding), round(x * math.sin(t) + y * math.cos(t), rounding)]
                for x, y in pts]

    raw = raw_with([])
    room = raw["rooms"][0]
    raw["rooms"] = [{**copy.deepcopy(room), "id": i, "name": i, "polygon": turn(p)} for i, p in (
        ("a", [(0, 0), (4.37, 0), (4.37, 5), (0, 5)]), ("b", [(4.37, 0), (11, 0), (11, 5), (4.37, 5)]),
        ("hall", [(0, 5), (11, 5), (11, 8), (0, 8)]))]
    return raw


def test_corners_on_a_neighbours_wall_are_exact():
    geo, ep = run(skewed(4))
    assert epjson.audit(ep) == []
    assert len(ep["Zone"]) == 3
    old = [[(round(x, 4), round(y, 4)) for x, y in r["polygon"]] for r in skewed(4)["rooms"]]
    assert old != model._weld(old)  # the typed corner really was off the hall's wall


def test_dropped_corner_does_not_leave_a_neighbour_off_the_wall():
    raw = skewed(6)
    raw["rooms"][2]["polygon"].insert(1, [c + 0.00005 for c in raw["rooms"][0]["polygon"][2]])
    assert epjson.audit(run(raw)[1]) == []


def test_audit_reports_near_misses():
    _, ep = run(skewed(4))
    bad = copy.deepcopy(ep)
    wall = next(k for k in bad["BuildingSurface:Detailed"] if k.startswith("a_wall"))
    bad["BuildingSurface:Detailed"][wall]["vertices"][0]["vertex_z_coordinate"] += 0.00006
    assert any("should touch exactly" in e for e in epjson.audit(bad))


def test_weld_moves_points_onto_the_wall_and_leaves_real_offsets():
    line = [(0, 0), (10, 7), (10, 9), (0, 9)]
    on = (5.0, 3.50006)
    out = model._weld([line, [on, (5, -3), (9, -3)], [(3.0, 2.11), (3, -3), (4, -3)]])
    x, y = out[1][0]
    assert abs(y - 0.7 * x) < 1e-8
    assert out[2][0] == (3.0, 2.11)  # 8 mm off is a real step


@pytest.mark.parametrize("decimals", [3, 4, 6])
def test_rounding_of_the_takeoff_does_not_matter(decimals):
    assert epjson.audit(run(skewed(decimals))[1]) == []
