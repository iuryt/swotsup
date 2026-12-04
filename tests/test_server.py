import io
import itertools
import json
import sys
import time

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from fastapi.testclient import TestClient
from PIL import Image


@pytest.fixture
def client(store_path, monkeypatch):
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    sys.modules.pop("server", None)  # it opens the store when imported
    import server
    return TestClient(server.app)


PASS_7 = dict(west=29, east=31, south=-10, north=10, start="2024-01-03", days=1, variable="ssha_unfiltered")


def alpha(client, view, lon, lat, z=6):
    """Opacity of the map tile pixel at (lon, lat) for a view."""
    fx = (lon + 180) / 360 * 2**z
    fy = (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(lat) / 2)) / np.pi) / 2 * 2**z
    png = client.get(f"/api/tile/{z}/{int(fx)}/{int(fy)}.png", params=view | dict(mode="none")).content
    return np.asarray(Image.open(io.BytesIO(png)).convert("RGBA"))[int(fy % 1 * 256), int(fx % 1 * 256), 3]


def test_tile_is_where_the_swath_is(client):
    """Pass 7 spans lon 29.5-30.5, lat -10-10 on 2024-01-03: its pixels must land there on the map tiles."""
    assert client.get("/api/load", params=PASS_7).json()["passages"] == 1
    assert alpha(client, PASS_7, 30.0, 5.0) == 255  # on the swath
    assert alpha(client, PASS_7, 31.0, 5.0) == 0  # east of it
    assert alpha(client, PASS_7, 30.0, 10.5) == 0  # north of its end
    assert alpha(client, PASS_7, 30.0, -9.5) == 255


def test_tiles_of_a_view_that_left_memory(client, monkeypatch):
    """Other visitors' views push a view out of memory; its tiles must still be drawn, from the data."""
    import server

    monkeypatch.setattr(server, "MAX_BYTES", 0)  # keep only the newest view
    pass_150 = PASS_7 | dict(west=199, east=201, start="2024-01-05")
    client.get("/api/load", params=PASS_7)
    client.get("/api/load", params=pass_150)
    assert tuple(PASS_7.values()) not in server.loaded
    assert alpha(client, PASS_7, 30.0, 5.0) == 255


def test_swath_east_of_180_where_the_map_shows_it(client):
    """A box across 180 (170 to -150) keeps its passage at lon 200 (continuous, x past the map's east edge); the map
    shows it at -160: drawn there from the world's copy."""
    pass_150 = PASS_7 | dict(west=170, east=-150, start="2024-01-05")
    assert alpha(client, pass_150, -160.0, 5.0) == 255


def test_timeline_days_over_the_box(client):
    days = client.get("/api/timeline", params=dict(west=29, east=31, south=-1, north=1)).json()["day"]
    assert [np.datetime64(d, "ms").astype("datetime64[D]").astype(str) for d in days] == \
        ["2024-01-03", "2024-01-04", "2024-01-06"]  # passes 7 and 20, not 150


def test_swath_across_180_stays_one_piece(client):  # client: server imported on the fake store
    import server

    lon = np.array([[178.0, 179.0, -180.0, -179.0], [178.5, 179.5, -179.5, -178.5]])
    out = server.continuous(lon, center=-170)
    np.testing.assert_allclose(np.diff(out, axis=1), 1)  # no jump of 360 within a line
    assert -200 < out.mean() < -170  # placed next to the requested center


def test_nothing_drawn_across_a_gap(client):
    """Lines without data (land) between two runs of ocean stay empty: the runs are not bridged by quads."""
    import server
    import xarray as xr

    lat = np.repeat(np.linspace(-5, 5, 21)[:, None], 3, axis=1)[None]  # one passage, 21 lines, 3 pixels
    lon = np.broadcast_to([29.9, 30.0, 30.1], lat.shape).copy()
    values = np.ones(lat.shape)
    values[0, 8:13] = np.nan  # land from -1 to 1
    dims = ("time", "along", "cross")
    sub = xr.Dataset({"ssha_unfiltered": (dims, values)}, coords={"latitude": (dims, lat), "longitude": (dims, lon)})
    data = server.Loaded(sub, ["ssha_unfiltered"], 29, 31)

    # a view from -2 to 2, as a tile would see it: ocean lines on both sides of the land
    (x0, x1), (y0, y1) = server.mercator(np.array([29.95, 30.05]), np.array([-2, 2]))
    drawn = np.isfinite(data.mean_on("none", (x0, x1), (y0, y1), 4, 8)).all(axis=1)  # rows south to north, 0.5 deg
    assert drawn[0] and drawn[-1]  # ocean, south and north
    assert not drawn[2:6].any()  # -1 to 1: land (the rows next to it touch the last ocean cells)


def test_click_names_the_passages_and_the_time_of_their_line(client):
    """Passes 7 (ascending, 3 Jan) and 20 (descending, 4 Jan) overlap at lon 30.25. Their files start at
    05:45:34 with one line a second; at lat 5 pass 7 is at its line 149 (counted from the south) and pass 20
    at its line 50 (counted from the north)."""
    both = PASS_7 | dict(days=2)
    v = client.get("/api/value", params=both | dict(lon=30.25, lat=5.0, mode="none")).json()
    assert [(q["pass_id"], q["cycle"]) for q in v["passages"]] == [(7, 3), (20, 3)]
    assert [q["time"] for q in v["passages"]] == ["2024-01-03 05:48:03", "2024-01-04 05:46:24"]


def test_line_follows_great_circles(client):
    """Points every `step` km along great circles: two segments meet at their vertex, and a segment across
    180 is 222 km long, not around the world."""
    import server

    lon, lat, dist, step = server.along_line(np.array([0.0, 1.0, 1.0]), np.array([0.0, 0.0, 1.0]), 2.0)
    assert step == 2.0 and np.allclose(np.diff(dist)[:-1], 2.0)
    assert dist[-1] == pytest.approx(2 * 111.195, abs=0.01) and (lon[-1], lat[-1]) == pytest.approx((1, 1))
    first = dist <= 111.19
    assert np.allclose(lat[first], 0, atol=1e-9) and np.allclose(lon[~first], 1, atol=1e-6)
    lon, lat, dist, _ = server.along_line(np.array([179.0, -179.0]), np.array([0.0, 0.0]), 2.0)
    assert dist[-1] == pytest.approx(222.39, abs=0.01) and np.all((lon >= 179) | (lon <= -179))


def test_transect_takes_the_nearest_pixel_within_its_cell(client):
    """A swath of 0.01 deg pixels from lon 29.9 to 30.1 whose values are their longitude, with a 3 pixel gap
    at 30 (nadir): along lat 0.5, a point gets its nearest pixel, and nothing in the gap or off the swath."""
    import server
    import xarray as xr

    lats, lons = np.linspace(-1, 1, 201), np.linspace(29.9, 30.1, 21)
    lat, lon = np.meshgrid(lats, lons, indexing="ij")
    values = lon.copy()
    values[:, 9:12] = np.nan  # 29.99 to 30.01
    dims = ("time", "along", "cross")
    sub = xr.Dataset({"ssha_unfiltered": (dims, values[None])},
                     coords={"latitude": (dims, lat[None]), "longitude": (dims, lon[None]), "lat": ("along", lats)})
    data = server.Loaded(sub, ["ssha_unfiltered"], 29, 31)
    lon, lat, _, _ = server.along_line(np.array([29.8, 30.2]), np.array([0.5, 0.5]), 0.25)
    v = data.along("none", lon, lat)[0][0]
    on = (np.abs(lon - 30) > 0.03) & (np.abs(lon - 30) < 0.095)
    assert np.allclose(v[on], lon[on], atol=0.0051)  # its own pixel, on the swath
    assert np.isnan(v[np.abs(lon - 30) < 0.005]).all()  # the gap: 2.2 km from the nearest pixel
    assert np.isnan(v[np.abs(lon - 30) > 0.115]).all()  # off the swath, beyond 1.5 km


def test_transect_names_its_passages(client):
    """Along lon 30 from lat 4 to 6, pass 7 of cycle 3: its values come from lines 139 to 159 (data =
    3000 + line), and its time is that of the line at the middle, 149 (05:48:03, a line a second), not the
    passage's mean (05:47:13)."""
    t = client.get("/api/transect", params=PASS_7 | dict(points="30,4;30,6", mode="none")).json()
    assert [(q["pass_id"], q["cycle"]) for q in t["passages"]] == [(7, 3)]
    assert abs(pd.Timestamp(t["passages"][0]["time"]) - pd.Timestamp("2024-01-03 05:48:03")) <= pd.Timedelta("2s")
    v = np.array([np.nan if x is None else x for x in t["passages"][0]["value"]])
    assert np.isfinite(v).any() and np.nanmin(v) >= 3139 and np.nanmax(v) <= 3159
    assert t["distance"][-1] == pytest.approx(222.39, abs=0.01)
    # each value with the time of its own line: line k at 05:45:34.07 + k seconds
    at = np.array([np.nan if x is None else x for x in t["passages"][0]["line_time"]])
    line = pd.to_datetime(at[np.isfinite(v)], unit="ms") - pd.Timestamp("2024-01-03 05:45:34.074870274")
    assert np.allclose(line.total_seconds(), v[np.isfinite(v)] - 3000, atol=0.01)


def test_hovmoller_has_every_passage_with_its_own_values_and_time(fine_store_path, monkeypatch):
    """Pass 7 on a ~2 km grid in cycles 3 (3 Jan) and 5 (6 Jan), data = cycle*1000 + line, one line a second. Along
    lon 29.8 from lat 4 to 6, then to lon 28: each passage has its own values (lines 700-800), the time of its own
    line at the middle, and none off the swath."""
    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    h = TestClient(server.app).get("/api/hovmoller", params=dict(points="29.8,4;29.8,6;28,6", variable="ssha_unfiltered")).json()
    assert [(q["pass_id"], q["cycle"]) for q in h["passages"]] == [(7, 3), (7, 5)]
    distance = np.array(h["distance"])
    for q, cycle, day in zip(h["passages"], (3, 5), ("2024-01-03", "2024-01-06")):
        v = np.full(len(distance), np.nan)
        v[q["first"]:q["first"] + len(q["value"])] = [np.nan if x is None else x for x in q["value"]]
        north = distance <= 222.4  # the first segment, on the swath
        assert np.isfinite(v[north]).mean() > 0.9
        assert np.nanmin(v[north]) >= cycle * 1000 + 699 and np.nanmax(v[north]) <= cycle * 1000 + 801
        assert np.isnan(v[distance > 222.4 + 40]).all()  # toward lon 28, off the swath
        middle = np.nanmedian(v) - cycle * 1000  # the line at the middle of the points hit
        t = pd.to_datetime(q["time"], unit="ms") - pd.Timestamp(f"{day} 05:45:34.074870274")
        assert abs(t.total_seconds() - middle) <= 3


def test_chart_netcdf_has_the_chart_numbers(fine_store_path, monkeypatch):
    """The NetCDF of a Hovmöller has the same passages and values as the chart's JSON, each value at its point (the
    line starts off the swath, so the passages' values start further along)."""
    import xarray as xr

    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    c = TestClient(server.app)
    params = dict(points="28,6;29.8,6;29.8,4", variable="ssha_unfiltered")
    h = c.get("/api/hovmoller", params=params).json()
    assert all(q["first"] > 0 for q in h["passages"])
    nc = xr.open_dataset(io.BytesIO(c.get("/api/hovmoller.nc", params=params).content), engine="h5netcdf")
    assert nc.cycle.values.tolist() == [q["cycle"] for q in h["passages"]] == [3, 5]
    for k, q in enumerate(h["passages"]):
        row = nc.value.values[k, q["first"]:q["first"] + len(q["value"])]
        np.testing.assert_allclose(row, [np.nan if v is None else v for v in q["value"]])
        assert np.isnan(nc.value.values[k, :q["first"]]).all()


def test_swath_drawn_where_the_nadir_gap_has_no_position(client):
    """L2 Unsmoothed has no latitude/longitude in its nadir gap: the meshes interpolate them across each line, so
    the pixels with values on both sides are drawn (a line needs all its corners), across 180 too."""
    import server
    import xarray as xr

    lat = np.repeat(np.linspace(-1, 1, 21)[:, None], 7, axis=1)[None]  # one passage, 21 lines, 7 pixels
    lon = np.broadcast_to([179.7, 179.8, 179.9, 180.0, -179.9, -179.8, -179.7], lat.shape).copy()
    values = np.ones(lat.shape)
    values[0, :, 2:5] = np.nan  # the gap: no value...
    lat[0, :, 2:5] = lon[0, :, 2:5] = np.nan  # ...and no position
    dims = ("time", "along", "cross")
    sub = xr.Dataset({"ssha_unfiltered": (dims, values)}, coords={"latitude": (dims, lat), "longitude": (dims, lon)})
    data = server.Loaded(sub, ["ssha_unfiltered"], 179, -179)
    (x0, x1), (y0, y1) = server.mercator(np.array([179.65, 180.35]), np.array([-0.5, 0.5]))
    m = np.isfinite(data.mean_on("none", (x0, x1), (y0, y1), 14, 4))
    assert m[:, :3].all() and m[:, -3:].all()  # both sides of the gap
    assert not m[:, 6:8].any()  # not the gap itself


def test_detail_tiles_take_the_base_colors(store_path, monkeypatch):
    """A detail product (here the same store) is drawn from its zoom on, minus what the base view subtracts: where
    both have the same data, a detail tile has the base tile's colors; off the swath it is transparent."""
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    monkeypatch.setenv("SWOT_DETAIL_STORE", store_path[0])
    monkeypatch.setenv("SWOT_DETAIL_PRODUCT", "l3")
    monkeypatch.setenv("SWOT_DETAIL_ZOOM", "6")
    sys.modules.pop("server", None)
    import server

    monkeypatch.setattr(server, "DETAIL_PASSAGES", frozenset())  # the base whole under the detail, to compare them
    c = TestClient(server.app)
    view = PASS_7 | dict(mode="box", vmin=-0.05, vmax=0.05)  # values vary along the track: colors change
    c.get("/api/load", params=PASS_7)
    lon, lat = 30.0, 5.0
    for z in (6, 9):  # at 9 a line (2 km) is ~7 pixels: one missing at a tile's edge shows
        fx = (lon + 180) / 360 * 2**z
        fy = (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(lat) / 2)) / np.pi) / 2 * 2**z
        get = lambda kind: np.asarray(Image.open(io.BytesIO(c.get(f"/api/{kind}/{z}/{int(fx)}/{int(fy)}.png", params=view).content)).convert("RGBA"))  # noqa: E731
        base, fine = get("tile"), get("detail")
        on = base[..., 3] == 255
        assert on.sum() > 100 and (fine[..., 3] == 255).sum() > 100
        both = on & (fine[..., 3] == 255)
        assert np.abs(base[both].astype(int) - fine[both].astype(int)).max() <= 2
        assert (fine[~on][..., 3] == 0).all()  # nothing where the base has nothing
        assert (on & (fine[..., 3] == 0)).sum() <= 0.002 * on.sum()  # and every line up to the tile's edges
    z = 4
    fx, fy = (lon + 180) / 360 * 2**z, (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(lat) / 2)) / np.pi) / 2 * 2**z
    far = c.get(f"/api/detail/{z}/{int(fx)}/{int(fy)}.png", params=view).content
    assert (np.asarray(Image.open(io.BytesIO(far)).convert("RGBA"))[..., 3] == 0).all()  # not below its zoom - 1


def test_detail_tile_with_only_the_edges_of_lines(tmp_path, make_file, monkeypatch):
    """The track leans, so do its lines: north of the last nadir (lat 10), a zoom 11 tile holds only the west edges
    of the last lines. The detail tile draws them like the base does (the passes are found from lines near it)."""
    import icechunk
    from swot_cloud.store import append

    path = str(tmp_path / "tilted")
    session = icechunk.Repository.create(icechunk.local_filesystem_storage(path)).writable_session("main")
    append(session.store, make_file(3, 7, day=3, tilt=0.5, n_lines=1001, n_pixels=51), along_chunk=100, time_chunk=1)
    session.commit("tilted")
    monkeypatch.setenv("SWOT_STORE", path)
    monkeypatch.setenv("SWOT_DETAIL_STORE", path)
    monkeypatch.setenv("SWOT_DETAIL_PRODUCT", "l3")
    monkeypatch.setenv("SWOT_DETAIL_ZOOM", "6")
    sys.modules.pop("server", None)
    import server

    monkeypatch.setattr(server, "DETAIL_PASSAGES", frozenset())  # the base whole under the detail, to compare them
    c = TestClient(server.app)
    view = dict(west=33, east=37, south=8, north=12, start="2024-01-03", days=1, variable="ssha_unfiltered",
                mode="none", vmin=3500, vmax=4100)
    z, lon, lat = 11, 34.65, 10.17  # the west edge of the last lines: lon ~34.55-35, lat up to 10.22
    fx = (lon + 180) / 360 * 2**z
    fy = (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(lat) / 2)) / np.pi) / 2 * 2**z
    south = server.tile_ranges(z, int(fx), int(fy))[1][0]
    assert np.rad2deg(2 * np.arctan(np.exp(south / server.R)) - np.pi / 2) > 10  # all north of the last nadir
    get = lambda kind: np.asarray(Image.open(io.BytesIO(c.get(f"/api/{kind}/{z}/{int(fx)}/{int(fy)}.png", params=view).content)).convert("RGBA"))  # noqa: E731
    on = get("tile")[..., 3] == 255
    assert on.sum() > 100 and (on & (get("detail")[..., 3] == 0)).sum() <= 0.002 * on.sum()


def test_coarse_levels_draw_what_the_full_data_draws(fine_store_path, monkeypatch):
    """A view of the world (one tile pixel ~40 km over 2 km cells) is drawn from 16 x 16 block means as points: each
    block at its centre, so the tile's means are those of the cells (data = cycle*1000 + line: a block put at its
    corner would be ~8 lines off); a click reads the cells themselves."""
    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    c = TestClient(server.app)
    view = dict(west=29, east=31, south=-10, north=10, start="2024-01-03", days=1, variable="ssha_unfiltered")
    c.get("/api/load", params=view)
    data = server.load(**view)[0]
    assert 16 in data.points
    xr_, yr_ = server.tile_ranges(0, 0, 0)  # the world: pixels of ~150 km at the equator, the 16 x 16 blocks
    # the data grow linearly along the track (one per line, lines every 0.02 deg from -10): a block's mean is the
    # value at its centre, so each pixel should be, on average, the value at its own latitude
    y = yr_[1] - (np.arange(256) + 0.5) * (yr_[1] - yr_[0]) / 256  # pixel rows from north to south
    lat = np.rad2deg(2 * np.arctan(np.exp(y / server.R)) - np.pi / 2)
    expected = (3000 + (lat + 10) / 0.02)[::-1, None]  # rows south to north, as mean_on gives them
    m = data.mean_on("none", xr_, yr_, 256, 256)
    ok = np.isfinite(m)
    assert ok.sum() >= 10 and abs(np.mean((m - expected)[ok])) < 3
    # a click reads the cells themselves: the value of its latitude's line (603.5 at 2.07 N), not a block's mean
    assert abs(data.passages_at("none", *server.mercator(30.1, 2.07))[0][0] - (3000 + 12.07 / 0.02)) <= 1.5


def test_l2_values_only_where_the_quality_flag_is_good(client):
    """L2 values over land and ice reach kilometres: a product with a quality flag keeps only its pixels flagged 0,
    for drawing, colors and clicks."""
    import server
    import xarray as xr

    lat = np.repeat(np.linspace(-1, 1, 21)[:, None], 5, axis=1)[None]
    lon = np.broadcast_to([29.8, 29.9, 30.0, 30.1, 30.2], lat.shape).copy()
    values, flag = np.full(lat.shape, 0.1), np.zeros(lat.shape)
    values[0, :, 3:], flag[0, :, 3:] = 2000.0, 132  # the east side: land, flagged
    dims = ("time", "along", "cross")
    sub = xr.Dataset({"v": (dims, values), "q": (dims, flag)}, coords={"latitude": (dims, lat), "longitude": (dims, lon)})
    data = server.Loaded(sub, server.Variable("", ["v"], "q"), 29, 31)
    assert data.quantiles["none"][-1] < 1  # the flagged values are not in the colors
    (x0, x1), (y0, y1) = server.mercator(np.array([29.75, 30.25]), np.array([-0.5, 0.5]))
    m = data.mean_on("none", (x0, x1), (y0, y1), 10, 4)
    assert np.nanmax(m) < 1 and np.isfinite(m[:, :4]).all() and np.isnan(m[:, -2:]).all()


def test_one_absurd_pixel_does_not_move_the_colors(client):
    """What the modes subtract is a median: a pixel kilometres off (some L2 pixels pass their quality flag) leaves
    the others near zero once the box's or the passage's middle is taken away."""
    import server
    import xarray as xr

    lat = np.repeat(np.linspace(-1, 1, 21)[:, None], 5, axis=1)[None]
    lon = np.broadcast_to([29.8, 29.9, 30.0, 30.1, 30.2], lat.shape).copy()
    values = np.full(lat.shape, 0.1)
    values[0, 7, 0] = 3000.0  # pixel 35 of the passage: in its sample (every 7th)
    dims = ("time", "along", "cross")
    sub = xr.Dataset({"v": (dims, values)}, coords={"latitude": (dims, lat), "longitude": (dims, lon)})
    data = server.Loaded(sub, ["v"], 29, 31)
    for mode in ("box", "passage"):
        assert np.nanmedian(np.abs(data.value(mode, 0))) < 0.01


def test_level_follows_the_pixel_on_the_ground(fine_store_path, monkeypatch):
    """The level a view is drawn from compares a screen pixel with the cells on the ground at the view's latitude:
    the world tile takes the 16 x 16 blocks (35 km) as points; a zoom 7 tile (1.2 km pixels over 2.2 km cells), the
    cells as meshes."""
    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    view = dict(west=29, east=31, south=-10, north=10, start="2024-01-03", days=1, variable="ssha_unfiltered")
    data = server.load(**view)[0]
    assert 1800 < data.spacing < 2600  # 51 pixels over ~112 km
    drawn = []
    monkeypatch.setattr(server.dsh.Canvas, "points", lambda self, frame, *a, **k: drawn.append(len(frame)) or server.xr.DataArray(np.full((self.plot_height, self.plot_width), np.nan)))
    data.mean_on("none", *server.tile_ranges(0, 0, 0), 256, 256)  # the world: ~156 km pixels at its middle (0 N)
    data.mean_on("none", *server.tile_ranges(7, 74, 62), 256, 256)  # lon 30, lat 5
    # the world tile only (two passes: the latest passage per pixel, then its cells' mean), from the 16 x 16 blocks
    assert len(drawn) == 2 and 0 < drawn[0] <= len(data.points[16][0])



def test_cells_as_points_where_smaller_than_a_pixel(fine_store_path, monkeypatch):
    """At zoom 6 (2.4 km pixels over 2.2 km cells) the cells in view are drawn as points in one go: the same
    picture as their meshes, within a cell's value."""
    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    view = dict(west=29, east=31, south=-10, north=10, start="2024-01-03", days=1, variable="ssha_unfiltered")
    data = server.load(**view)[0]
    ranges = server.tile_ranges(6, 37, 31)  # lon 28-34, lat 0-6
    points = data.mean_on("none", *ranges, 256, 256)
    total, count = np.zeros((256, 256)), np.zeros((256, 256))
    for *_, m in data.rasters("none", *ranges, 256, 256):
        total, count = total + np.nan_to_num(m), count + np.isfinite(m)
    with np.errstate(invalid="ignore"):
        meshes = total / count
    both = np.isfinite(points) & np.isfinite(meshes)
    assert both.sum() > 200 and np.nanmedian(np.abs(points - meshes)[both]) <= 1.5



def detail_server(path, monkeypatch, fine=None):
    """The server with a detail store (`fine`, by default the same store) from zoom 6: what reads 250 m reads it."""
    monkeypatch.setenv("SWOT_STORE", path)
    monkeypatch.setenv("SWOT_DETAIL_STORE", fine or path)
    monkeypatch.setenv("SWOT_DETAIL_PRODUCT", "l3")
    monkeypatch.setenv("SWOT_DETAIL_ZOOM", "6")
    sys.modules.pop("server", None)
    import server

    return server, TestClient(server.app)


def test_fine_profile_from_the_detail_store(store_path, fine_store_path, monkeypatch):
    """A line at 250 m reads the detail store (the 2 km one here, over a coarser base): each passage's nearest pixel
    within 0.2 km. Along the meridian of a pixel column, only points that close to a line centre (every 0.02 degree)
    have a value, that line's (data = cycle*1000 + line), with its time; the dates are the view's (cycle 3 only)."""
    server, c = detail_server(store_path[0], monkeypatch, fine=fine_store_path)
    t = c.get("/api/transect", params=PASS_7 | dict(points="30.0,2.0;30.0,2.4", step=0.25, mode="none")).json()
    assert t["step"] == 0.25 and [(q["pass_id"], q["cycle"]) for q in t["passages"]] == [(7, 3)]
    q, lat = t["passages"][0], np.array(t["lat"])
    has = np.array([v is not None for v in q["value"]])
    line = np.round((lat + 10) / 0.02)
    off = np.abs((lat + 10) / 0.02 - line) * 0.02 * 111.2  # km from the nearest line centre
    assert has.sum() > 10 and (off[has] <= 0.21).all() and has[off < 0.15].all()
    np.testing.assert_allclose([v for v in q["value"] if v is not None], 3000 + line[has], atol=0.01)
    seconds = (np.array([ms for ms in q["line_time"] if ms is not None]) - pd.Timestamp("2024-01-03T05:45:34.074").value // 10**6) / 1000
    np.testing.assert_allclose(seconds, line[has], atol=0.01)  # one line a second


def test_timeline_marks_the_days_the_detail_store_has(store_path, tmp_path, monkeypatch):
    """The timeline's `fine`: the days with a passage of the detail store over the box too. The detail store here has
    pass 7 on 6 Jan and pass 150 (far east) on 3 Jan: of the box's days (3, 4 and 6 Jan) only 6 Jan."""
    import icechunk
    from conftest import fake_l3
    from swot_cloud.store import append

    session = icechunk.Repository.create(icechunk.local_filesystem_storage(str(tmp_path / "fine"))).writable_session("main")
    for cycle, pass_id, lon0, day in ((3, 150, 200.0, 3), (5, 7, 30.0, 6)):  # in time order
        append(session.store, fake_l3(tmp_path, cycle, pass_id, lon0=lon0, day=day), along_chunk=50, time_chunk=2)
    session.commit("detail")
    server, c = detail_server(store_path[0], monkeypatch, fine=str(tmp_path / "fine"))
    t = c.get("/api/timeline", params=dict(west=29, east=31, south=-1, north=1)).json()
    assert len(t["day"]) == 3 and t["fine"] == [False, False, True]


def test_fine_series_reads_the_detail_store_as_point_series(fine_store_path, monkeypatch):
    """The 250 m series of a point is the mean of the detail store's pixels within the radius, per passage, as
    point_series: with the same store as detail, the same numbers, also near the swath's end (lat 9.9)."""
    server, c = detail_server(fine_store_path, monkeypatch)
    for lat in (2.0, 9.9):
        q = dict(lon=30.1, lat=lat, variable="ssha_unfiltered", radius=5)
        base, fine = c.get("/api/series", params=q).json(), c.get("/api/series", params=q | dict(fine=True)).json()
        assert len(fine["time"]) == 2 and fine["time"] == base["time"]
        np.testing.assert_allclose(fine["value"], base["value"], atol=1e-4)


def test_fine_hovmoller_only_on_short_lines(store_path, fine_store_path, monkeypatch):
    """The Hovmöller at 250 m reads the detail store (the 2 km one, over a coarser base: both cycles of pass 7, the
    values of line 600, not pass 20 of the base) on lines up to 300 km."""
    server, c = detail_server(store_path[0], monkeypatch, fine=fine_store_path)
    h = c.get("/api/hovmoller", params=dict(points="29.6,2.0;30.4,2.0", step=0.25, variable="ssha_unfiltered")).json()
    assert [(q["pass_id"], q["cycle"]) for q in h["passages"]] == [(7, 3), (7, 5)]
    assert [{round(v) for v in q["value"] if v is not None} for q in h["passages"]] == [{3600}, {5600}]
    long = c.get("/api/hovmoller", params=dict(points="29.6,0.0;29.6,4.0", step=0.25, variable="ssha_unfiltered"))
    assert long.status_code == 413



def test_opening_on_the_latest_days():
    """The opening view: the days (11 by default) up to the day of the latest passage, whatever the cycles."""
    import server

    times = np.array(["2026-09-30T23:00", "2026-10-24T05:10", "2026-10-12T12:00"], "datetime64[ns]")
    assert server.latest_days(times, 21) == dict(start="2026-10-04", days=21)
    assert server.latest_days(times) == dict(start="2026-10-14", days=11)  # the opening view's


def test_overview_draws_what_the_view_in_memory_draws(fine_store_path, tmp_path, monkeypatch):
    """A view too big to keep is drawn from its overview: up to zoom 4 from the rasters it sums (each cell as a point;
    the modes as one number per passage or for the box), closer from its passages read a chunk at a time. Both give
    what the same view in memory gives, and clicks too. Kept on disk, it is read back the same."""
    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    monkeypatch.setattr(server, "CACHE_DIR", str(tmp_path))
    view = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable="ssha_unfiltered")
    memory = server.load(**view)[0]
    over = server.Overview(view, view["variable"])
    server.build_overviews(view, [over])
    assert len(over.times) == 2 and over.ready.is_set()
    for mode in ("none", "box", "passage"):
        assert abs(over.shift["box"][0] - memory.shift["box"][0]) < 1
        for z, tol in ((4, 3), (7, 0.01)):  # rasters: means of cells against means of 4 x 4 blocks; chunks: the same
            fx, fy = (30.1 + 180) / 360 * 2**z, (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(2.0) / 2)) / np.pi) / 2 * 2**z
            ranges = server.tile_ranges(z, int(fx), int(fy))
            a, b = over.mean_on(mode, *ranges, 256, 256), memory.mean_on(mode, *ranges, 256, 256)
            both = np.isfinite(a) & np.isfinite(b)
            assert both.sum() > 30 and np.median(np.abs(a - b)[both]) <= tol, (mode, z)
    x, y = server.mercator(30.1, 2.07)
    click = over.near(30.05, 30.15, 2.02, 2.12).passages_at("none", x, y)
    assert sorted(round(float(v)) for v, *_ in click) == sorted(round(float(v)) for v, *_ in memory.passages_at("none", x, y))
    again = server.Overview(view, view["variable"])
    assert again.restore()
    ranges = server.tile_ranges(2, 2, 1)
    np.testing.assert_array_equal(again.mean_on("box", *ranges, 256, 256), over.mean_on("box", *ranges, 256, 256))



def test_a_view_too_big_to_keep_becomes_an_overview(store_path, monkeypatch):
    """With a product that has overviews, a view bigger than OVERVIEW_PIXELS (e.g. another 21 days of the globe,
    after a click on a passage) is built as one, in the background, and drawn from it; a smaller view is read whole."""
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    sys.modules.pop("server", None)
    import server

    monkeypatch.setitem(server.PRODUCT, "overview", True)
    monkeypatch.setattr(server, "OVERVIEW_PIXELS", 5000)
    big = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable="ssha_unfiltered")
    data = server.load(**big)[0]
    assert isinstance(data, server.Overview) and data.ready.wait(60) and len(data.times) == 4
    assert server.load(**big)[0] is data  # once
    tile = TestClient(server.app).get("/api/tile/2/2/1.png", params=big | dict(mode="none", vmin=3000, vmax=5000))
    assert (np.asarray(Image.open(io.BytesIO(tile.content)).convert("RGBA"))[..., 3] == 255).sum() > 10
    small = PASS_7 | dict(south=4, north=5)
    assert isinstance(server.load(**small)[0], server.Loaded)



def test_overview_up_close_waits_for_what_the_modes_subtract(fine_store_path, monkeypatch):
    """Tiles up close, clicks and lines of an overview being built wait for its medians (known once it is all read):
    drawn before, they would keep colors of their own."""
    import threading
    import time

    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    view = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable="ssha_unfiltered")
    over, early = server.Overview(view, view["variable"]), []
    asking = threading.Thread(target=lambda: early.append(over.near(30.05, 30.15, 2.02, 2.12).shift["box"].copy()))
    asking.start()
    time.sleep(0.5)
    server.build_overviews(view, [over])
    asking.join()
    assert abs(early[0][0] - over.shift["box"][0]) < 1e-6 and abs(over.shift["box"][0]) > 1000



def test_progress_of_an_overview_being_built(store_path, monkeypatch):
    """While a view too big to keep is read, its progress: passages read, of how many; nothing for other views."""
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    sys.modules.pop("server", None)
    import server

    big = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable="ssha_unfiltered")
    over = server.Overview(big, big["variable"])
    over.started, over.done = server.time.perf_counter(), 2
    monkeypatch.setitem(server.OVERVIEWS, tuple(big.values()), over)
    c = TestClient(server.app)
    p = c.get("/api/progress", params=big).json()
    assert p["done"] == 2 and p["total"] == 4
    assert c.get("/api/progress", params=PASS_7).json() == {}
    over.ready.set()
    assert c.get("/api/progress", params=big).json() == {}



def test_an_overview_that_cannot_be_kept_or_read(store_path, tmp_path, monkeypatch):
    """An overview that cannot be kept on disk (a directory it may not write) is still ready; one whose reading fails
    answers with the error instead of keeping the page waiting."""
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    sys.modules.pop("server", None)
    import server

    monkeypatch.setitem(server.PRODUCT, "overview", True)
    monkeypatch.setattr(server, "OVERVIEW_PIXELS", 5000)
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, not a directory")
    monkeypatch.setattr(server, "CACHE_DIR", str(blocked))
    big = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable="ssha_unfiltered")
    both = [server.Overview(big, variable) for variable in ("ssha_unfiltered", "ssha_filtered")]  # as the opening's
    server.build_overviews(big, both)
    assert all(o.ready.is_set() and o.error is None and o.quantiles["none"] for o in both)
    c = TestClient(server.app)
    assert c.get("/api/load", params=big).json()["passages"] == 4
    other = big | dict(start="2024-01-04", days=3)
    monkeypatch.setattr(server, "read", lambda *a: (_ for _ in ()).throw(RuntimeError("the cloud is down")))
    failed = c.get("/api/load", params=other)
    assert failed.status_code == 500 and "the cloud is down" in failed.json()["detail"]



def test_a_variable_in_db_with_its_flag(client):
    """A variable's values: its arrays summed, NaN where its flag is not 0, in dB if so (sigma0: 10 and 100 -> 10 and
    20 dB; nothing for a value of 0 or below)."""
    import server

    arrays = {"s": np.array([10.0, 100.0, 50.0, 0.0]), "q": np.array([0, 0, 4, 0])}
    v = server.Variable("Sigma0", ["s"], "q", db=True).values(arrays.__getitem__)
    np.testing.assert_allclose(v[:2], [10, 20])
    assert np.isnan(v[2:]).all()


def test_tiles_in_the_colormap_asked_or_the_variable_own(client):
    """A tile takes the colormap asked for; an unknown name gives the variable's own."""
    import server

    mean = np.full((2, 2), 0.25)
    def color(cmap):
        tile = np.asarray(Image.open(io.BytesIO(server.png(mean, 0, 1, cmap).body)).convert("RGB"))
        return tile[0, 0].astype(int)
    for name in ("cmo.speed", "viridis"):
        assert np.abs(color(name) - np.array(server.COLORMAPS[name](0.25)[:3]) * 255).max() <= 1
    monkeypatch_var = server.VARIABLES["ssha_unfiltered"]
    assert server.colormap("no such map", "ssha_unfiltered") == monkeypatch_var.cmap == "RdBu_r"
    assert server.colormap("cmo.gray", "ssha_unfiltered") == "cmo.gray"



def test_copied_links_start_with_the_public_address(store_path, monkeypatch):
    """The address copied links start with (on the EC2, the link that wakes it) comes from SWOT_PUBLIC_URL."""
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    monkeypatch.setenv("SWOT_PUBLIC_URL", "https://wake.example/")
    sys.modules.pop("server", None)
    import server

    assert TestClient(server.app).get("/api/info").json()["public_url"] == "https://wake.example/"



def test_anonymous_usage(store_path, tmp_path, monkeypatch):
    """An event is kept with the view fields it may carry, the time, the country and the visitor of the day; never the
    address (nor anything else sent). The visitor is the same for one address and browser on a day, another on the
    next. Every API request's time is kept too. Unknown events are not."""
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    monkeypatch.setenv("SWOT_TELEMETRY_DIR", str(tmp_path))
    sys.modules.pop("server", None)
    import server

    monkeypatch.setattr(server, "country", lambda address: "BR" if address == "200.1.2.3" else "")
    c = TestClient(server.app)
    who = {"x-forwarded-for": "200.1.2.3, 10.0.0.1", "user-agent": "Firefox"}
    sent = dict(session="s1", event="point", variable="ssha_unfiltered", point_lon=30.1, point_lat=2.0, password="x")
    for _ in range(2):
        assert c.post("/api/event", json=sent, headers=who).status_code == 204
    c.post("/api/event", json=dict(session="s1", event="hack"), headers=who)
    c.get("/api/info")
    events = list(tmp_path.glob("events-*.jsonl"))
    assert len(events) == 1
    text = events[0].read_text()
    assert "200.1.2.3" not in text and "Firefox" not in text and "password" not in text
    rows = [json.loads(line) for line in text.splitlines()]
    assert [r["event"] for r in rows] == ["point", "point"] and rows[0]["country"] == "BR"
    assert rows[0]["point_lon"] == 30.1 and rows[0]["visitor_day"] == rows[1]["visitor_day"]
    today = rows[0]["time"][:10]
    assert server.visitor_day("200.1.2.3", "Firefox", today) == rows[0]["visitor_day"]
    assert server.visitor_day("200.1.2.3", "Firefox", "2099-01-01") != rows[0]["visitor_day"]
    assert server.visitor_day("200.1.2.3", "Firefox", today) != rows[0]["visitor_day"]  # that day's salt is gone
    for _ in range(20):  # tiles: one in ten kept, saying so
        c.get("/api/tile/2/2/1.png", params=PASS_7)
    requests = [json.loads(line) for line in next(tmp_path.glob("requests-*.jsonl")).read_text().splitlines()]
    assert {"endpoint": "/api/info", "status": 200, "sample": 1} == {k: requests[0][k] for k in ("endpoint", "status", "sample")}
    tiles = [r for r in requests if r["endpoint"] == "/api/tile/{z}/{x}/{y}.png"]
    assert len(tiles) == 2 and all(r["sample"] == 10 for r in tiles)



def test_robust_color_limits(client):
    """The default colors: the median ± 2 x 1.4826 x MAD of the values, about two standard deviations, where 5 % of
    pixels on rivers at 5 m push the 98th percentile to 5 m."""
    import server

    rng = np.random.default_rng(0)
    v = np.r_[rng.normal(0, 0.1, 9500), np.full(500, 5.0)]
    q, robust = server.color_limits(v)
    assert q[980] > 4 and abs(robust[0] + 0.2) < 0.03 and abs(robust[1] - 0.21) < 0.03



def test_ocean_only_with_classes_kept_once_per_pass(client):
    """SSHA on the ocean only: its surface classes (in L2 Expert one array per pass, not per passage) are read for
    each passage's own pass, and only open ocean (0) is kept; its twin keeps rivers and lakes (2)."""
    import server
    import xarray as xr

    dims = ("time", "along", "cross")
    surface = np.zeros((2, 3, 2))  # pass 7: all ocean; pass 20: continental water on its second line
    surface[1, 1] = 2
    sub = xr.Dataset({"v": (dims, np.ones((2, 3, 2))), "line_time": (("time", "along"), np.zeros((2, 3), "datetime64[ns]")),
                      server.SURFACE: (("pass_number", "along", "cross"), surface)},
                     coords={"latitude": (dims, np.zeros((2, 3, 2))), "longitude": (dims, np.zeros((2, 3, 2))),
                             "pass_number": [7, 20], "pass_id": ("time", [20, 7])})
    data, _ = server.read(sub, ["v", server.SURFACE])
    np.testing.assert_array_equal(data[server.SURFACE].values, surface[[1, 0]])  # passage 0 is pass 20
    ocean = server.Variable("", ["v"], surface=(0,)).values(lambda n: data[n].values)
    assert np.isnan(ocean[0, 1]).all() and np.isfinite(ocean[0, [0, 2]]).all() and np.isfinite(ocean[1]).all()
    assert np.isfinite(server.Variable("", ["v"]).values(lambda n: data[n].values)).all()


def test_series_on_the_ocean_only(fine_store_path):
    """A point's series kept to the ocean leaves out the pixels classed otherwise (here the swath's east half)."""
    import swot_view

    ds = swot_view.open_store(fine_store_path)
    classes = np.zeros((ds.sizes["pass_number"], ds.sizes["along"], ds.sizes["cross"]))
    classes[:, :, ds.sizes["cross"] // 2:] = 2
    ds = ds.assign({"ancillary_surface_classification_flag": (("pass_number", "along", "cross"), classes)})
    every = swot_view.point_series(ds, 30.0, 2.0, "ssha_filtered", radius=5)
    ocean = swot_view.point_series(ds, 30.0, 2.0, "ssha_filtered", radius=5, surface=(0,))
    assert (ocean.pixels.values < every.pixels.values * 0.7).all() and (ocean.pixels.values > 0).all()



def test_dates_the_detail_covers(store_path, tmp_path, make_file, monkeypatch):
    """The page says what dates the detail product (250 m, still being uploaded) covers so far: its first and last
    passages (10 and 12 Jan), not the base's (3 to 6 Jan)."""
    import icechunk
    from swot_cloud.store import append

    path = str(tmp_path / "later")
    session = icechunk.Repository.create(icechunk.local_filesystem_storage(path)).writable_session("main")
    for cycle, day in ((7, 10), (8, 12)):
        append(session.store, make_file(cycle, 7, day=day), along_chunk=50, time_chunk=1)
    session.commit("later")
    server, c = detail_server(store_path[0], monkeypatch, fine=path)
    d = c.get("/api/info").json()["detail"]
    assert d["first"][:10] == "2024-01-10" and d["last"][:10] == "2024-01-12"



def test_colors_of_what_is_on_screen(fine_store_path, monkeypatch):
    """The limits of the pixels on screen, robust and percentiles: zoomed into the swath's south end (data =
    cycle*1000 + line, line growing northward) they are about those lines' values, not the whole view's."""
    monkeypatch.setenv("SWOT_STORE", fine_store_path)
    sys.modules.pop("server", None)
    import server

    view = dict(west=29, east=31, south=-10, north=10, start="2024-01-03", days=1, variable="ssha_unfiltered")
    c = TestClient(server.app)
    whole = c.get("/api/load", params=view).json()["robust"]["none"]
    south = c.get("/api/limits", params=view | dict(lon0=29, lon1=31, lat0=-10, lat1=-8)).json()
    lo, hi = south["robust"]["none"]
    assert 2950 <= lo < hi <= 3150 and whole[1] - whole[0] > 600  # lines 0-100 there (3000-3100), of 1001
    q = south["quantiles"]["none"]
    assert 3000 <= q[20] < q[980] <= 3100  # the 2 and 98 % of the screen too
    assert c.get("/api/limits", params=view | dict(lon0=100, lon1=101, lat0=0, lat1=1)).json()["robust"]["none"] == whole  # none there


def test_base_inside_the_detail_swath(store_path, monkeypatch):
    """From the zoom before the detail's, the base is drawn without the cells at the ends of its lines' data (a 2 km
    cell would show past the 250 m's edges): on a row across pass 7, it starts later and ends sooner than the
    detail (here the same store, drawn whole) and never shows where the detail does not."""
    server, c = detail_server(store_path[0], monkeypatch)
    monkeypatch.setattr(server, "DETAIL_ZOOM", 8)  # trimmed from 7, where the cells are drawn as meshes
    view = PASS_7 | dict(mode="none", vmin=-1, vmax=1)
    c.get("/api/load", params=PASS_7)
    z = 7  # a cell (2 km) is ~2 pixels
    fx, fy = (30 + 180) / 360 * 2**z, (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(5) / 2)) / np.pi) / 2 * 2**z
    get = lambda kind: np.asarray(Image.open(io.BytesIO(c.get(  # noqa: E731
        f"/api/{kind}/{z}/{int(fx)}/{int(fy)}.png", params=view).content)).convert("RGBA"))[..., 3] > 0
    base, fine = get("tile"), get("detail")
    assert base.sum() > 100 and not (base & ~fine).any()
    row = int(fy % 1 * 256)
    b, f = np.flatnonzero(base[row]), np.flatnonzero(fine[row])
    assert b[0] > f[0] and b[-1] < f[-1]


def dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """The server on a store with a DTU25 MSS correction (pass / 100 + 0.001 per km of along) and a calibration, and a
    detail store without either (pass 7 only, its lines moved 2 km), with variables that add the one, or both."""
    server, c = detail_server(dtu_store_path, monkeypatch, fine=shifted_fine_store_path)
    monkeypatch.setitem(server.VARIABLES, "dtu", server.Variable("SSHA, DTU25 MSS", ["ssha_filtered", server.DTU]))
    monkeypatch.setitem(server.VARIABLES, "cal", server.Variable("SSHA, DTU25, calibrated", ["ssha_filtered", server.DTU],
                                                                 calibrated=True))
    return server, c


def test_dtu25_correction_of_each_passage_pass_at_2_km_and_250_m(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """The DTU25 correction is added at each passage's pass (passes 7 and 20 cross the point) in the 2 km series, and
    interpolated from the base store at the 250 m pixels' along (the detail store lacks it)."""
    server, c = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    lon, lat = 30.1, 2.0
    along = float(np.interp(lat, server.ds.lat.values, server.ds.along.values))
    for fine, atol in ((False, 0.002), (True, 0.0006)):
        get = lambda v: c.get("/api/series", params=dict(lon=lon, lat=lat, variable=v, fine=fine, radius=1 if fine else 5)).json()  # noqa: E731
        dtu, plain = get("dtu"), get("ssha_filtered")
        assert dtu["time"] == plain["time"] and len(plain["time"]) >= 2
        index = server.detail.index if fine else server.index  # the 250 m series: the detail store's passages
        times = index.time.values.astype("datetime64[ms]").astype("int64")
        passes = [int(index.pass_id.values[np.flatnonzero(times == t)[0]]) for t in plain["time"]]
        assert fine or set(passes) == {7, 20}
        np.testing.assert_allclose(np.subtract(dtu["value"], plain["value"]), np.array(passes) / 100 + 0.001 * along, atol=atol)


def test_dtu25_correction_in_the_250_m_hovmoller(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """The 250 m Hovmöller adds the correction at each pixel's along, interpolated from the base store."""
    server, c = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    points = "29.8,4;29.8,6"
    get = lambda v: c.get("/api/hovmoller", params=dict(points=points, variable=v, step=0.25)).json()  # noqa: E731
    dtu, plain = get("dtu"), get("ssha_filtered")
    assert len(plain["passages"]) == 2
    along = np.interp(plain["lat"], server.ds.lat.values, server.ds.along.values)
    for a, b in zip(dtu["passages"], plain["passages"]):
        k = a["first"] + np.arange(len(a["value"]))
        diff = np.array(a["value"], float) - np.array(b["value"], float)
        ok = np.isfinite(diff)
        assert ok.sum() > 100
        np.testing.assert_allclose(diff[ok], 0.07 + 0.001 * along[k][ok], atol=0.0011)  # two values to the mm


def test_dtu25_correction_interpolated_between_the_base_pixels(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """At points between the base store's pixels, its correction is interpolated linearly (here exact)."""
    server, _ = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    along = server.ds.along.values[100:110] + 0.37 * np.diff(server.ds.along.values[100:111])
    cross = np.linspace(-40, 40, 7)
    np.testing.assert_allclose(server.from_base(server.DTU, 20, along, cross), 0.2 + 0.001 * along[:, None] + 0 * cross,
                               rtol=1e-6)


def test_grid_interpolation_as_xarray_s(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """The base's arrays at a finer grid (from_base: two weight products) as xarray's linear interp (NaN beyond the
    ends); a NaN of the base only where it is a neighbour (xarray's makes them all NaN)."""
    server, _ = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    rng = np.random.default_rng(1)
    a = xr.DataArray(rng.normal(size=(12, 9)), dims=("along", "cross"),
                     coords=dict(along=np.sort(rng.uniform(0, 30, 12)), cross=np.linspace(-60, 60, 9)))
    along, cross = np.linspace(-3, 33, 40), np.linspace(-66, 66, 50)
    w = server.linear(a.along.values, along), server.linear(a.cross.values, cross)
    want = a.interp(along=along, cross=cross, kwargs={"fill_value": None}).values
    np.testing.assert_allclose(server.weighted(a.values, *w), want, rtol=1e-9, atol=1e-12)
    a[4, 3] = np.nan
    got = server.weighted(a.values, *w)
    near = (np.abs(along - a.along.values[4]) < 4)[:, None] & (np.abs(cross - a.cross.values[3]) < 15)[None]
    inside = ((along >= a.along.values[0]) & (along <= a.along.values[-1]))[:, None] & (np.abs(cross) <= 60)[None]
    assert np.isnan(got[near & inside]).any() and not np.isnan(got[~near & inside]).any() and np.isnan(got[~inside]).all()


def test_dtu25_line_code_gives_the_app_values(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """The code users copy for a line adds the DTU25 correction and subtracts the calibration as the app does: from the
    store at 2 km, interpolated from it at 250 m (the detail store's pixels fall between its own; its lines are moved)."""
    import swot_view
    from test_view import run_with_stores

    server, c = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    paths, points = {"expert": dtu_store_path, "fine": shifted_fine_store_path}, [(29.8, 4.0), (29.8, 6.0)]
    for (step, target, here), variable in itertools.product(((2, "s3://b/expert", "here"), (0.25, "s3://b/fine", "s3://b/expert")),
                                                          ("dtu", "cal")):
        app = {v: c.get("/api/hovmoller", params=dict(points="29.8,4;29.8,6", variable=v, step=step)).json()
               for v in (variable, "ssha_filtered")}
        corrections = dict(dtu=here, cal=here if variable == "cal" else None)
        code = [run_with_stores(swot_view.line_snippet(points, ["ssha_filtered"], step=step, mean="none", target=target,
                                                       radius=server.FINE_RADIUS if step < 1 else 1.5, **d), paths, monkeypatch)
                for d in (corrections, {})]
        diff = code[0]["values"] - code[1]["values"]
        assert len(app[variable]["passages"]) == len(diff) >= 1
        for row, a, b in zip(diff, app[variable]["passages"], app["ssha_filtered"]["passages"]):
            want = np.full(len(row), np.nan)
            want[a["first"]:a["first"] + len(a["value"])] = np.array(a["value"], float) - np.array(b["value"], float)
            ok = np.isfinite(want)
            assert ok.sum() > 50
            np.testing.assert_allclose(row[ok], want[ok], atol=6e-4)  # the app's Hovmöller to the mm


def test_calibration_at_2_km_and_from_the_expert_passage_at_250_m(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """Calibrated minus not: each pixel's side's bias + slope x cross / 60 (east here, cross ~11 km), the cross at 250 m
    taken from the satellite's nadir (the detail store's lines are moved 8 columns: 2 km)."""
    import swot_view

    server, c = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    lon, lat = 30.1, 2.0
    grid = np.array([[0.0, -5.0, 3.0]])  # one line, three pixels: the function itself, both sides
    np.testing.assert_allclose(server.calibration(np.array([[1.0, 2.0]]), np.array([[60.0, 120.0]]), grid[0]),
                               [[1.0, 1.0 - 5.0, 2.0 + 6.0]])
    for fine, radius, store, shift in ((False, 5, dtu_store_path, 0.0), (True, 1, shifted_fine_store_path, 2.0)):
        get = lambda v: c.get("/api/series", params=dict(lon=lon, lat=lat, variable=v, fine=fine, radius=radius)).json()  # noqa: E731
        cal, dtu = get("cal"), get("dtu")
        assert cal["time"] == dtu["time"] and len(dtu["time"]) >= 1
        own = swot_view.open_store(store)
        sub = swot_view.subset(own, lon - 0.6, lon + 0.6, lat - 0.6, lat + 0.6)[["latitude", "longitude"]].load()
        sub = sub.isel(time=np.isin(sub.time.values.astype("datetime64[ms]").astype("int64"), dtu["time"]))
        near = swot_view.distance(sub.latitude, sub.longitude, lat, lon) <= radius
        b = (sub.cross + 0 * sub.latitude).where(near).mean(("along", "cross")).values - shift  # each passage's, to nadir
        side = (b > 0).astype(int)
        along = float(np.interp(lat, own.lat.values, own.along.values))
        assert (np.abs(b) > 5).all() and (fine or set(side) == {0, 1})  # at 2 km, passes 7 (east of it) and 20 (west)
        want = -(0.01 + 0.02 * side + 0.005 * sub.cycle.values + 0.0001 * along + 0.06 * (1 + side) * b / 60)
        np.testing.assert_allclose(np.subtract(cal["value"], dtu["value"]), want, atol=5e-4)


def test_calibrated_series_and_region_code_give_the_app_values(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """The code users copy for a point's series (2 km and 250 m) and for the region, with DTU25 and the calibration,
    gives the app's numbers."""
    import swot_view
    from test_view import run_with_stores

    server, c = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    paths = {"expert": dtu_store_path, "fine": shifted_fine_store_path}
    fine = dict(target="s3://b/fine", names=["ssha_filtered"], radius=1, mask=None, pixel=2.0, label="250 m", dtu=True, cal=True)
    code = run_with_stores(swot_view.series_snippet(30.1, 2.0, ["ssha_filtered"], 5, target="s3://b/expert", fine=fine,
                                                    dtu=True, cal=True), paths, monkeypatch)
    for name, is_fine, radius in (("series", False, 5), ("fine", True, 1)):
        app = c.get("/api/series", params=dict(lon=30.1, lat=2.0, variable="cal", fine=is_fine, radius=radius)).json()
        assert len(app["time"]) >= 2
        np.testing.assert_allclose(code[name].values, app["value"], atol=2e-4)
    region = run_with_stores(swot_view.snippet(29, 31, 0, 4, "2024-01-01", "2024-01-31", "ssha_filtered",
                                               target="s3://b/expert", dtu=True, cal=True), paths, monkeypatch)
    view = dict(west=29, east=31, south=0, north=4, start="2024-01-01", days=21)
    values = server.load(*view.values(), "cal")[0].raw  # (passages, lines, pixels) as the map draws them
    np.testing.assert_allclose(region["ssha"].transpose("time", "along", "cross").values, values, atol=1e-5)


def test_read_arrays_in_any_order(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """A view's arrays are read with their positions whatever their order (overviews sort them: the calibration's,
    per line and side, first)."""
    server, _ = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    sub = server.ds.isel(time=[0, 1], along=slice(400, 450))
    data, _ = server.read(sub, sorted(server.VARIABLES["cal"].arrays))
    assert data.latitude.dims == ("time", "along", "cross") and data.cal_bias.dims == ("time", "along", "side")


def test_value_tiles_carry_the_means(store_path, monkeypatch):
    """A tile asked with values=1 (the page colors it) holds each pixel's mean in 24 bits (VALUE_SCALE units), with
    data where the colored tile has it, and colored with the same colormap and limits it is that tile: for the map's
    tiles and the detail's."""
    server, c = detail_server(store_path[0], monkeypatch)
    view = PASS_7 | dict(mode="box", vmin=-100, vmax=100, cmap="RdBu_r")  # the fake values minus the box's median
    c.get("/api/load", params=PASS_7)
    z, lon, lat = 6, 30.0, 5.0
    fx, fy = (lon + 180) / 360 * 2**z, (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(lat) / 2)) / np.pi) / 2 * 2**z
    for kind in ("tile", "detail"):
        get = lambda **p: np.asarray(Image.open(io.BytesIO(c.get(  # noqa: E731
            f"/api/{kind}/{z}/{int(fx)}/{int(fy)}.png", params=view | p).content)).convert("RGBA")).astype(int)
        colored, coded = get(), get(values=1)
        on = coded[..., 3] == 255
        assert on.sum() > 100 and (on == (colored[..., 3] == 255)).all()
        v = (((coded[..., 0] << 16) | (coded[..., 1] << 8) | coded[..., 2]) - 2**23) / server.VALUE_SCALE
        assert np.abs(v[on]).max() < 150  # not clipped
        want = (server.COLORMAPS["RdBu_r"](np.clip((v[on] + 100) / 200, 0, 1)) * 255).astype(int)[:, :3]
        assert np.abs(want - colored[on][:, :3]).max() <= 1



def test_region_netcdf_has_the_values_as_shown(dtu_store_path, shifted_fine_store_path, monkeypatch):
    """The region's file holds the view's values as the map shows them: SSHA as stored, or plus the DTU25 correction
    and minus the calibration (each from the fixture's formulas), at the passages' pixels, with what they are made of."""
    import swot_view

    server, c = dtu_server(dtu_store_path, shifted_fine_store_path, monkeypatch)
    view = dict(west=29, east=31, south=0, north=4, start="2024-01-01", days=21)
    store = swot_view.subset(swot_view.open_store(dtu_store_path), 29, 31, 0, 4, "2024-01-01", "2024-01-21T23:59:59")
    for variable in ("ssha_filtered", "cal"):
        got = c.get("/api/netcdf", params=view | dict(variable=variable))
        assert got.status_code == 200
        nc = xr.load_dataset(io.BytesIO(got.content), engine="h5netcdf")
        sub = store.sel(time=nc.time.values).isel(along=np.isin(store.along.values, nc.along.values))
        want = sub.ssha_filtered.values
        if variable == "cal":
            side = (sub.cross > 0).astype(int)
            dtu = sub.pass_id / 100 + 0.001 * sub.along
            cal = 0.01 + 0.02 * side + 0.005 * sub.cycle + 0.0001 * sub.along + 0.06 * (1 + side) * sub.cross / 60
            want = (sub.ssha_filtered + dtu - cal).transpose("time", "along", "cross").values
            assert "DTU25" in nc.attrs["mean_sea_surface"] and "calibration" in nc[variable].attrs["comment"]
        assert nc[variable].shape == want.shape and np.isfinite(want).sum() > 1000
        np.testing.assert_allclose(nc[variable].values, want, atol=1e-4)


def maps_server(maps_paths, monkeypatch):
    """The server on the fake Expert with its daily maps (SWOT_RASTERS), and the maps' variable (SSHA with the
    crossover correction, DTU25 and the calibration) on the open ocean and with continental water."""
    monkeypatch.setenv("SWOT_STORE", maps_paths[0])
    monkeypatch.setenv("SWOT_RASTERS", maps_paths[1])
    sys.modules.pop("server", None)
    import server

    for key, surface, cal in (("final", (0,), True), ("final_water", None, True), ("uncalibrated", (0,), False)):
        monkeypatch.setitem(server.VARIABLES, key, server.Variable(key, ["ssha_karin_2_xover", server.DTU],
                                                                   surface=surface, calibrated=cal, edit=True))
    monkeypatch.setattr(server, "RASTER_VARIABLES", server.raster_variables(server.VARIABLES))
    return server


def test_maps_draw_what_the_passages_draw(maps_paths, monkeypatch):
    """The whole globe on 3-6 Jan from swot_cloud's daily maps draws what the same view read from the passages draws
    (tiles of the maps' finest zoom, 2 here: a mean of cells against cells as points): the same pixels, the same values,
    a tile alone or from the window summed at every zoom; on the open ocean, and with the continental water (3 m
    higher), which adds pixels. Only the maps' own product comes from them (not SSHA without the calibration)."""
    server = maps_server(maps_paths, monkeypatch)
    assert server.RASTER_VARIABLES == {"final", "final_water"} and server.RASTERS.covers("2024-01-03", 4)
    assert not server.RASTERS.covers("2024-01-02", 2)
    fx, compared = (30.1 + 180) / 360 * 4, {"final": 0, "final_water": 0}
    for lat in (2.0, -9.0):  # the open ocean; the south end, continental water only
        fy = (1 - np.log(np.tan(np.pi / 4 + np.deg2rad(lat) / 2)) / np.pi) / 2 * 4
        ranges, shown = server.tile_ranges(2, int(fx), int(fy)), {}
        for variable in ("final", "final_water"):
            view = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable=variable)
            assert server.from_rasters(*view.values())
            maps, memory = server.RasterView(view, variable), server.load(**view)[0]
            for levels in (None, server.RASTERS.pyramid(view["start"], view["days"], water=variable == "final_water")):
                maps.levels = levels
                a, b = maps.mean_on("none", *ranges, 256, 256), memory.mean_on("none", *ranges, 256, 256)
                both = np.isfinite(a) & np.isfinite(b)
                assert (np.isfinite(a) == np.isfinite(b)).mean() > 0.99, (variable, lat)
                assert not both.any() or np.median(np.abs(a - b)[both]) <= 0.005, (variable, lat)
                compared[variable] += both.sum()
            shown[variable] = np.isfinite(a).sum()
        assert shown["final_water"] > shown["final"], lat
    assert min(compared.values()) > 60
    # coarser, the window composed in the server from the finest zoom's days is what swot_cloud's coarser zooms give
    levels = server.RASTERS.pyramid("2024-01-03", 4)
    for z in (0, 1):
        m = server.RASTERS.mean(z, slice(None), slice(None), "2024-01-03", 4)
        both = np.isfinite(levels[z][0]) & np.isfinite(m)
        assert both.sum() > 10 and np.allclose(levels[z][0][both], m[both], atol=2e-3)  # each zoom rounded to mm


def test_editing_flag_removes_its_pixels_at_2_km_and_from_its_nearest_at_250_m(maps_paths, monkeypatch):
    """With the editing flag (the fake one: along 300-400 km, east of nadir), the passages' values are NaN there and
    only there; a finer store without a flag takes Expert's nearest pixel's (bits, never a mean of them); and the code
    people copy gives the same values."""
    server = maps_server(maps_paths, monkeypatch)
    view = dict(west=29, east=31, south=-10, north=10, start="2024-01-03", days=1, variable="final")
    data = server.load(**view)[0]
    v, cross = data.raw, data.sub.cross.values
    along = data.sub.along.values
    band = ((along >= 300) & (along < 400))[:, None] & (cross > 0)[None, :]
    ocean = (along >= 200)[:, None] & (cross != 0)[None, :]  # the fixture's first 200 km: continental water
    assert np.isnan(v[:, band]).all() and np.isfinite(v[:, ~band & ocean]).mean() > 0.9
    a, c = xr.DataArray(np.linspace(250, 450, 81), dims="pixel"), xr.DataArray(np.linspace(-20, 20, 81), dims="pixel")
    got = server.from_base(server.EDIT, 7, a, c, 3)
    want = ((a >= 300) & (a < 400) & (c > 0)).values * 2.0
    near = np.abs(c.values) > 1.5  # off nadir, where the nearest pixel is on the same side
    assert set(np.unique(got[np.isfinite(got)])) <= {0.0, 2.0} and (got[near] == want[near]).mean() > 0.95
    import swot_view

    scope = {}
    code = swot_view.snippet(29, 31, -10, 10, "2024-01-03", "2024-01-03T23:59", "ssha_karin_2_xover",
                             target="s3://bucket/prefix", edit=True)
    monkeypatch.setattr(__import__("icechunk"), "s3_storage",
                        lambda **kw: __import__("icechunk").local_filesystem_storage(maps_paths[0]))
    exec(code, scope)
    np.testing.assert_array_equal(np.isnan(scope["ssha"].values), np.isnan(scope["sub"].ssha_karin_2_xover.values) | band[None])


def test_basemap_tiles_from_the_mbtiles_file(store_path, tmp_path, monkeypatch):
    """The basemap's tiles come from the MBTiles file: an XYZ tile (y from the north) is the file's TMS row (from the
    south); one it lacks is a 404."""
    import sqlite3

    db = sqlite3.connect(tmp_path / "b.mbtiles")
    db.execute("CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)")
    db.executemany("INSERT INTO tiles VALUES (?, ?, ?, ?)", [(2, 1, 0, b"south"), (2, 1, 3, b"north")])
    db.commit()
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    monkeypatch.setenv("SWOT_BASEMAP", str(tmp_path / "b.mbtiles"))
    sys.modules.pop("server", None)
    import server

    c = TestClient(server.app)
    assert c.get("/api/basemap/2/1/0.webp").content == b"north" and c.get("/api/basemap/2/1/3.webp").content == b"south"
    assert c.get("/api/basemap/2/2/2.webp").status_code == 404 and c.get("/api/info").json()["basemap"]


def test_limits_keep_one_visitor_from_holding_the_server(client, monkeypatch):
    """Lines with too many points, or too long for their step, are refused (413) before anything is read; so is a
    region whose NetCDF file would pass SWOT_MAX_NETCDF_MB; past HEAVY's requests a minute from one address, 429."""
    import server

    view = PASS_7 | dict(mode="none")
    many = ";".join(f"{30 + k * 0.01},{k * 0.01}" for k in range(server.MAX_VERTICES + 1))
    r = client.get("/api/transect", params=view | dict(points=many))
    assert r.status_code == 413 and "points" in r.json()["detail"]
    long = "0,0;150,0"  # ~16700 km
    assert client.get("/api/hovmoller", params=dict(points=long, variable="ssha_unfiltered")).status_code == 413
    assert client.get("/api/transect", params=view | dict(points="30,0;35,0")).status_code == 200  # ~556 km at 2 km
    assert client.get("/api/transect", params=view | dict(points="30,0;35,0", step=0.25)).status_code == 413
    monkeypatch.setattr(server, "MAX_NETCDF_MB", 0.001)
    monkeypatch.setattr(server, "NETCDF", True)
    r = client.get("/api/netcdf", params=PASS_7)
    assert r.status_code == 413 and "MB" in r.json()["detail"]
    monkeypatch.setattr(server.HEAVY, "n", 2)
    server.HEAVY.seen.clear()
    codes = [client.get("/api/series", params=dict(lon=30, lat=0, variable="ssha_unfiltered")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_telemetry_keeps_small_events_only(client, monkeypatch):
    """An event is recorded; a body bigger than an event (4 kB) is not."""
    import server

    kept = []
    monkeypatch.setattr(server, "TELEMETRY", "x")
    monkeypatch.setattr(server, "record", lambda kind, row: kept.append(row))
    client.post("/api/event", json=dict(event="open", session="s"))
    client.post("/api/event", json=dict(event="open", session="s" * 5000))
    assert len(kept) == 1


def test_overlapping_passages_drawn_latest_on_top(store_path, maps_paths, monkeypatch):
    """Where passages overlap, the map shows the latest (an average blended a passage with rain or noise into the
    others): pass 7 in cycles 3 (3 Jan, data 3000 + line) and 5 (6 Jan, 5000 + line), drawn together, give cycle 5's
    values, as meshes and as points; the daily maps take each pixel's latest day."""
    monkeypatch.setenv("SWOT_STORE", store_path[0])
    sys.modules.pop("server", None)
    import server

    view = dict(west=29, east=31, south=-10, north=10, start="2024-01-03", days=4, variable="ssha_unfiltered")
    data = server.load(**view)[0]
    last = server.load(**view | dict(start="2024-01-06", days=1))[0]  # cycle 5 alone
    for z, x, y in ((7, 74, 63), (4, 9, 8)):  # meshes, then points (zoom 4: ~10 km pixels over 2 km cells)
        ranges = server.tile_ranges(z, x, y)
        m, five = data.mean_on("none", *ranges, 256, 256), last.mean_on("none", *ranges, 256, 256)
        here = np.isfinite(five)
        assert here.sum() > 30 and np.allclose(m[here], five[here]), z  # where cycle 5 is, its values only
    server = maps_server(maps_paths, monkeypatch)
    view = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable="final")
    one = server.RASTERS.mean(2, slice(None), slice(None), "2024-01-06", 1)  # cycle 5's day alone
    all4 = server.RASTERS.mean(2, slice(None), slice(None), "2024-01-03", 4)
    both = np.isfinite(one)
    assert both.sum() > 30 and np.allclose(all4[both], one[both], atol=1e-3)


def test_screen_colors_before_the_window_is_summed(maps_paths, monkeypatch):
    """New dates: before their window is summed, the screen's colors come from the daily maps' pixels in the box,
    the same as once it is (#110: they came back as the whole view's, the colors already shown)."""
    server = maps_server(maps_paths, monkeypatch)
    view = dict(west=-180, east=180, south=-90, north=90, start="2024-01-03", days=4, variable="final")
    data = server.RasterView(view, "final")
    box = (20, 40, -10, 10)  # the fixture's passes (maps of zoom 2: ~40 km pixels)
    early = data.screen_limits(*box)
    data.levels = server.RASTERS.pyramid(view["start"], view["days"])
    late = data.screen_limits(*box)
    assert early and late and np.allclose(early["robust"]["none"], late["robust"]["none"], atol=1e-3)


def test_series_from_the_lambda_function_and_here_when_it_fails(fine_store_path, monkeypatch):
    """With SWOT_LAMBDA the series comes from the function; if that fails, it is worked out here, the same."""
    server, client = detail_server(fine_store_path, monkeypatch)
    q = dict(lon=30.1, lat=2.0, variable="ssha_unfiltered", radius=5)
    here = client.get("/api/series", params=q).json()
    assert len(here["time"]) > 0
    monkeypatch.setattr(server, "LAMBDA", "swot-explorer-work")
    monkeypatch.setattr(server, "remote_series", lambda args: dict(time=[1], value=[0.5]))
    assert client.get("/api/series", params=q).json() == dict(time=[1], value=[0.5])

    def fails(args):
        raise RuntimeError("throttled")

    monkeypatch.setattr(server, "remote_series", fails)
    assert client.get("/api/series", params=q).json() == here

    def slow(args):  # a machine of the function starting: here too, the first answer wins
        time.sleep(5)
        return dict(time=[1], value=[0.5])

    monkeypatch.setattr(server, "remote_series", slow)
    monkeypatch.setattr(server, "HEDGE", 0.5)
    assert client.get("/api/series", params=q).json() == here


def test_warming_pings_the_function_at_once(fine_store_path, monkeypatch):
    """Keeping the function warm: WARM pings sent together (one after another would reach the same machine)."""
    import asyncio
    import threading

    server, _ = detail_server(fine_store_path, monkeypatch)
    monkeypatch.setattr(server, "WARM", 3)
    inside, most, lock = [0], [0], threading.Lock()

    def ping():
        with lock:
            inside[0] += 1
            most[0] = max(most[0], inside[0])
        time.sleep(0.3)
        with lock:
            inside[0] -= 1
        return True

    monkeypatch.setattr(server, "remote_ping", ping)

    async def once():
        task = asyncio.create_task(server.warm())
        await asyncio.sleep(1)
        task.cancel()

    asyncio.run(once())
    assert most[0] == 3 and server.REMOTE["warm"] == 3


def test_hovmoller_from_the_lambda_function_and_here_when_it_fails(fine_store_path, monkeypatch):
    """The Hovmöller too: from the function with SWOT_LAMBDA (asked with its arguments), here if that fails."""
    server, client = detail_server(fine_store_path, monkeypatch)
    q = dict(points="29.5,2;30.5,2", variable="ssha_unfiltered", step=2)
    here = client.get("/api/hovmoller", params=q).json()
    assert len(here["passages"]) > 0
    asked = []
    monkeypatch.setattr(server, "LAMBDA", "swot-explorer-work")
    monkeypatch.setattr(server, "remote_series", lambda args: asked.append(args) or dict(passages=[], distance=[0]))
    assert client.get("/api/hovmoller", params=q).json() == dict(passages=[], distance=[0])
    assert asked == [dict(kind="hovmoller", points=q["points"], variable=q["variable"], step=2.0)]

    def fails(args):
        raise RuntimeError("payload too large")

    monkeypatch.setattr(server, "remote_series", fails)
    assert client.get("/api/hovmoller", params=q).json() == here


def test_region_code_opens_the_server_s_store(client, monkeypatch):
    """The region's code opens the store the server reads, not swot_view's own default (they differ in production:
    the server opens L2 on Arraylake by default)."""
    import server
    import swot_view

    monkeypatch.setattr(swot_view, "STORE", "s3://elsewhere/not-this-one")
    code = client.get("/api/load", params=PASS_7).json()["code"]
    assert "elsewhere" not in code and swot_view.repository(server.STORE)[2] in code


def test_the_page_can_say_someone_is_there(client):
    """The page's sign of use (deploy/in_use.txt counts it): /api/alive answers, or the page's requests would be 404s."""
    assert client.get("/api/alive").status_code == 204
