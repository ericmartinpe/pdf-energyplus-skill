"""Large rooms that are not convex become several zones."""

import copy

import pytest
from shapely.geometry import Polygon
from test_opening_merge import op, raw_with, run

from pdfgeom import epjson, geometry, model, qa

# 12 m arms, 5 m deep: glazing at the south end faces south, glazing at the west end faces west
L_SHAPE = [[0, 7], [7, 7], [7, 0], [12, 0], [12, 12], [0, 12]]
WINDOWS = [{"id": "S", "room": "a", "kind": "window", "at": [9.5, 0], "width": 3, "height": 1.5, "sill": 0.9},
           {"id": "W", "room": "a", "kind": "window", "at": [0, 9.5], "width": 3, "height": 1.5, "sill": 0.9}]


def l_room(**over):
    raw = raw_with(copy.deepcopy(WINDOWS))
    raw["rooms"][0].update(polygon=copy.deepcopy(L_SHAPE), **over)
    return raw


def test_l_shape_is_split_and_exposures_are_separated():
    b = model.load(l_room())
    assert [r.id for r in b.rooms] == ["a_1", "a_2"] and {r.split_of for r in b.rooms} == {"a"}
    assert sum(Polygon(r.polygon).area for r in b.rooms) == pytest.approx(Polygon(L_SHAPE).area)
    assert len({o.room for o in b.openings}) == 2
    geo, ep = run(l_room())
    cut = [s for s in ep["BuildingSurface:Detailed"].values() if s["construction_name"] == "PH open_boundary"]
    assert len(cut) == 2 and all(s["outside_boundary_condition"] == "Surface" for s in cut)
    assert epjson.audit(ep) == [] and any("not convex" in w for w in geo["warnings"])


def test_split_can_be_switched_off_or_drawn():
    assert len(model.load(l_room(split=False)).rooms) == 1
    raw = l_room()
    raw["split_zones"] = False
    assert len(model.load(raw).rooms) == 1
    b = model.load(l_room(split=[[[7, 7], [12, 7]]]))
    assert sorted(round(Polygon(r.polygon).area) for r in b.rooms) == [35, 60]
    b = model.load(l_room(split=[[[3, 9], [5, 9]]]))
    assert len(b.rooms) == 1 and any("do not cut" in w for w in b.warnings)


def test_convex_and_small_rooms_stay_whole():
    assert len(model.load(raw_with([op("W1", 2, 1, 1, 1)])).rooms) == 1
    raw = l_room()
    raw["openings"] = []
    raw["rooms"][0]["polygon"] = [[x / 2, y / 2] for x, y in L_SHAPE]
    assert len(model.load(raw).rooms) == 1


def test_window_across_a_cut_is_split_with_it():
    raw = l_room(split=[[[7, 7], [7, 12]]])
    raw["openings"].append({"id": "N", "room": "a", "kind": "window", "at": [7, 12], "width": 4, "height": 1, "sill": 1})
    geo, ep = run(raw)
    parts = {k: o for k, o in ep["FenestrationSurface:Detailed"].items() if k.startswith("N")}
    assert set(parts) == {"N_1", "N_2"}
    zones = {ep["BuildingSurface:Detailed"][o["building_surface_name"]]["zone_name"] for o in parts.values()}
    assert zones == {"a_1", "a_2"} and epjson.audit(ep) == []
    assert sum(s.area for s in geo["surfaces"] if s.id in parts) == pytest.approx(4 - 2 * 0.02, rel=1e-3)


def test_edge_openings_and_stated_areas_still_refer_to_the_drawn_room():
    raw = l_room()
    raw["openings"] = [{"id": "E", "room": "a", "kind": "window", "edge": 3, "width": 1, "height": 1, "sill": 1}]
    raw.setdefault("source", {})["stated_rooms"] = {"a": 95}
    b = model.load(raw)
    geo = geometry.build(b)
    assert next(s for s in geo["surfaces"] if s.id == "E").vertices[0][0] == pytest.approx(12)
    rep = qa.check(b, geo)
    assert not any("stated_rooms" in m for m in rep["errors"] + rep["warnings"])


def test_id_clash_is_an_error():
    raw = l_room()
    raw["rooms"].append({**copy.deepcopy(raw["rooms"][0]), "id": "a_1", "polygon": [[20, 0], [25, 0], [25, 5], [20, 5]]})
    with pytest.raises(model.ModelError, match="a_1"):
        model.load(raw)


def test_cuts_of_two_floors_line_up():
    raw = l_room()
    raw["levels"].append({**raw["levels"][0], "id": "up", "elevation": 3})
    raw["levels"][0]["ceiling_height"] = 3
    upper = {**copy.deepcopy(raw["rooms"][0]), "id": "b", "level": "up"}
    upper["polygon"][0] = [0, 7.1]  # slightly different, so that its cuts are worked out separately
    raw["rooms"].append(upper)
    assert epjson.audit(run(raw)[1]) == []


def test_open_below_joins_a_double_height_space():
    raw = raw_with([])
    raw["levels"].append({**raw["levels"][0], "id": "up", "elevation": raw["levels"][0]["ceiling_height"]})
    room = raw["rooms"][0]
    raw["rooms"].append({**copy.deepcopy(room), "id": "void", "level": "up", "open_below": "a"})
    _, ep = run(raw)
    joint = [s for s in ep["BuildingSurface:Detailed"].values() if s["construction_name"] == "PH open_boundary"]
    assert sorted(s["surface_type"] for s in joint) == ["Ceiling", "Floor"]
    assert ep["Zone"]["void"]["part_of_total_floor_area"] == "No"


def test_rounded_storey_heights_still_meet():
    raw = raw_with([])
    raw["levels"][0]["ceiling_height"] = 3.1496
    raw["levels"].append({**raw["levels"][0], "id": "up", "elevation": 3.1497})
    raw["rooms"].append({**copy.deepcopy(raw["rooms"][0]), "id": "b", "level": "up"})
    assert epjson.audit(run(raw)[1]) == []
