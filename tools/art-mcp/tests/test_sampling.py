"""sample_spots and image_stats on both servers, plus the pure statistics."""

import base64
import io
import json
import random
from pathlib import Path

import pytest
from fake_backend import FakeArtBackend, peak_overlap
from fake_live_art import FakeEditor, FakeGuiBackend, answer, fail, write_preview
from mcp.client.client import Client
from PIL import Image

from art_mcp.frame import Rect, region_rect
from art_mcp.live.server import build_server as build_live
from art_mcp.preview import PreviewFolder
from art_mcp.render.preview_tools import Region
from art_mcp.render.server import build_server as build_render
from art_mcp.sampling import (
    IMAGE_STATS_DOC,
    MAX_SPOTS,
    MAX_SPOTS_PER_CALL,
    RegionTooSmall,
    check_spots,
    check_stats_band,
    check_stats_bins,
    check_stats_detail,
    check_stats_paths,
    image_stats,
    plan_runs,
    spot_runs,
)

pytestmark = pytest.mark.anyio

EDITOR_PROFILE = "[Exposure]\nCompensation=0\n"

STATS_SHAPE = (
    "with `path` the statistics are the result's top level (`r`, `g`, `b`, `lum`, `width`, `height`, ...); "
    "with `paths` they are under `items[i].stats` (each item `{path, stats}` or `{path, error}`)"
)
"""What image_stats says about where its statistics are, whichever of `path` and `paths` is given."""


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def known_png(tmp_path):
    """100 pixels: 5 white, 10 black, 85 of (100, 150, 200)."""
    img = Image.new("RGB", (10, 10))
    img.putdata([(255, 255, 255)] * 5 + [(0, 0, 0)] * 10 + [(100, 150, 200)] * 85)
    path = tmp_path / "known.png"
    img.save(path)
    return path


def check_known_stats(stats, histogram):
    assert (stats["width"], stats["height"]) == (10, 10)
    r, g, b, lum = stats["r"], stats["g"], stats["b"], stats["lum"]
    for channel in (r, g, b, lum):
        assert channel["clipped_high"] == 0.05 and channel["clipped_low"] == 0.10
        # N=100, nearest rank: 10 zeros, then 85 mid values, then 5 at 255.
        assert [channel["percentiles"][p] for p in ("0.1", "1", "5")] == [0, 0, 0]
    # means by hand: (85 * v + 5 * 255) / 100
    assert (r["mean"], g["mean"], b["mean"]) == (97.75, 140.25, 182.75)
    # mid luma 0.2126*100 + 0.7152*150 + 0.0722*200 = 142.98 -> 143; (85*143 + 1275)/100
    assert lum["mean"] == 134.3
    assert [r["percentiles"][p] for p in ("50", "95", "99", "99.9")] == [100, 100, 255, 255]
    assert [g["percentiles"][p] for p in ("50", "95", "99", "99.9")] == [150, 150, 255, 255]
    assert [lum["percentiles"][p] for p in ("50", "95", "99", "99.9")] == [143, 143, 255, 255]
    if histogram:
        assert len(r["histogram"]) == 256
        assert (r["histogram"][0], r["histogram"][100], r["histogram"][255]) == (10, 85, 5)
        assert lum["histogram"][143] == 85
    else:
        assert "histogram" not in r and "histogram" not in lum
    assert all("bins" not in channel for channel in (r, g, b, lum))  # not asked for: left out, not null
    assert "region" not in stats


def test_stats_of_a_known_image(known_png):
    check_known_stats(image_stats(known_png, histogram=True).model_dump(), True)
    check_known_stats(image_stats(known_png).model_dump(), False)


def test_percentile_nearest_rank_on_a_ramp(tmp_path):
    img = Image.new("L", (256, 4))
    img.putdata([v for v in range(256) for _ in range(4)])  # each value 4 times, N=1024
    path = tmp_path / "ramp.png"
    img.save(path)
    stats = image_stats(path)
    # rank ceil(0.5 * 1024) = 512 -> value 127; 99.9%: rank 1024 -> 255;
    # 1%: rank ceil(10.24) = 11 -> value 2
    assert stats.r.percentiles["50"] == 127 and stats.r.percentiles["99.9"] == 255
    assert stats.r.percentiles["1"] == 2
    assert stats.r.clipped_low == 0.003906  # 4 of 1024 pixels, rounded to 6 decimals


def test_unreadable_image_is_a_value_error(tmp_path):
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not a png")
    with pytest.raises(ValueError):
        image_stats(bad)


# -- a region of the image ------------------------------------------------------


def save_pixels(path, size, pixel):
    """A PNG of `size` whose pixel (x, y) is `pixel(x, y)`."""
    width, height = size
    img = Image.new("RGB", size)
    img.putdata([pixel(x, y) for y in range(height) for x in range(width)])
    img.save(path)
    return path


@pytest.fixture
def lamps(tmp_path):
    """20 x 10: a bright left half (200, the 20 pixels of its top two rows
    at 255: the lamps) and a dark right half (20, its 10 bottom-row pixels at 0)."""

    def pixel(x, y):
        if x < 10:
            return (255,) * 3 if y < 2 else (200,) * 3
        return (0,) * 3 if y == 9 else (20,) * 3

    return save_pixels(tmp_path / "lamps.png", (20, 10), pixel)


LEFT = {"x": 0, "y": 0, "w": 0.5, "h": 1}
RIGHT = {"x": 0.5, "y": 0, "w": 0.5, "h": 1}
BELOW_THE_LAMPS = {"x": 0, "y": 0.2, "w": 0.5, "h": 0.8}
LEFT_PIXELS = {"x": 0, "y": 0, "w": 10, "h": 10}
RIGHT_PIXELS = {"x": 10, "y": 0, "w": 10, "h": 10}


def check_lamp_halves(whole, left, right):
    """The results for `lamps` (as dicts): the halves differ from the whole and
    match what each half alone holds, by hand."""
    # whole: (80 * 200 + 20 * 255 + 90 * 20 + 10 * 0) / 200 pixels
    assert whole["r"]["mean"] == 114.5
    assert whole["r"]["clipped_high"] == 0.1 and whole["r"]["clipped_low"] == 0.05
    # left: (80 * 200 + 20 * 255) / 100, the lamps being 20 % of it
    assert left["r"]["mean"] == 211.0 and left["lum"]["mean"] == 211.0
    assert left["r"]["clipped_high"] == 0.2 and left["r"]["clipped_low"] == 0
    assert [left["r"]["percentiles"][p] for p in ("0.1", "50", "95", "99.9")] == [200, 200, 255, 255]
    # right: (90 * 20 + 10 * 0) / 100; nothing clipped high
    assert right["r"]["mean"] == 18.0
    assert right["r"]["clipped_high"] == 0 and right["r"]["clipped_low"] == 0.1
    assert [right["r"]["percentiles"][p] for p in ("0.1", "50", "99.9")] == [0, 20, 20]
    # the new numbers, of the part measured
    assert [left["r"][k] for k in ("std", "min", "max", "mode")] == [22.0, 200, 255, 200]
    assert [right["r"][k] for k in ("std", "min", "max", "mode")] == [6.0, 0, 20, 20]
    assert [whole["r"][k] for k in ("min", "max", "mode")] == [0, 255, 20]


def test_stats_of_a_region_are_the_stats_of_that_part_of_the_image(lamps):
    whole = image_stats(lamps, detail="full").model_dump()
    left = image_stats(lamps, region=Region(**LEFT), detail="full").model_dump()
    right = image_stats(lamps, region=Region(**RIGHT), detail="full").model_dump()
    check_lamp_halves(whole, left, right)

    # width/height stay the whole rendered image's; `region` is the part, in its pixels
    for stats in (whole, left, right):
        assert (stats["width"], stats["height"]) == (20, 10)
    assert "region" not in whole  # no region asked for: no null
    assert left["region"] == LEFT_PIXELS and right["region"] == RIGHT_PIXELS


def test_a_region_below_the_lamps_measures_without_them(lamps):
    stats = image_stats(lamps, histogram=True, bins=8, region=Region(**BELOW_THE_LAMPS), detail="full")
    assert stats.region.model_dump() == {"x": 0, "y": 2, "w": 10, "h": 8}
    assert stats.r.mean == 200 and stats.r.clipped_high == 0 and stats.r.std == 0
    assert stats.r.histogram[200] == 80 and sum(stats.r.histogram) == 80
    assert stats.r.bins == [0, 0, 0, 0, 0, 0, 1.0, 0]  # 200 is in 192..223


def test_region_is_the_top_left_corner_and_size_rounded_like_render_preview(lamps):
    frame = Rect(0, 0, 20, 10)
    for fractions in (
        {"x": 0.3, "y": 0.1, "w": 0.45, "h": 0.6},
        {"x": 0.55, "y": 0.35, "w": 0.4, "h": 0.65},
        {"x": 0, "y": 0, "w": 1, "h": 1},
    ):
        rect = region_rect(frame, **fractions)
        stats = image_stats(lamps, region=Region(**fractions))
        assert stats.region.model_dump() == {"x": rect.x, "y": rect.y, "w": rect.w, "h": rect.h}
    # by hand: columns 0.3 * 20 = 6 up to 0.75 * 20 = 15 (9 wide), rows 1 up to 7 (6 high)
    assert image_stats(lamps, region=Region(x=0.3, y=0.1, w=0.45, h=0.6)).region.model_dump() == {
        "x": 6, "y": 1, "w": 9, "h": 6
    }  # fmt: skip


@pytest.mark.parametrize(
    "region",
    [
        {"x": 0, "y": 0, "w": 0.2, "h": 0.3},  # 4 x 3 = 12 pixels
        {"x": 0.5, "y": 0.5, "w": 0.04, "h": 0.5},  # 1 x 5 = 5 pixels
        {"x": 0.99, "y": 0.99, "w": 0.01, "h": 0.01},  # the clamp makes it 1 x 1
    ],
)
def test_a_region_of_a_few_pixels_is_too_small(lamps, region):
    with pytest.raises(RegionTooSmall, match="at least 16 pixels") as caught:
        image_stats(lamps, region=Region(**region))
    assert isinstance(caught.value, ValueError) and "20 x 10" in str(caught.value)


def test_a_region_of_exactly_the_minimum_is_measured(lamps):
    stats = image_stats(lamps, region=Region(x=0, y=0, w=0.2, h=0.4))  # 4 x 4 = 16 pixels
    assert stats.region.model_dump() == {"x": 0, "y": 0, "w": 4, "h": 4}
    assert stats.r.clipped_high == 0.5  # its top two rows are the lamps


# -- std, min, max, mode and bins ------------------------------------------------


@pytest.fixture
def shape(tmp_path):
    """100 pixels. r: 10 at 0, 30 at 64, 40 at 128, 20 at 255. g = 255 - r.
    b: 50 throughout. Luminance rounds to 186 (10), 154 (30), 122 (40), 58 (20)."""
    values = [0] * 10 + [64] * 30 + [128] * 40 + [255] * 20
    img = Image.new("RGB", (10, 10))
    img.putdata([(v, 255 - v, 50) for v in values])
    path = tmp_path / "shape.png"
    img.save(path)
    return path


def test_std_min_max_and_mode_of_a_known_histogram(shape):
    stats = image_stats(shape, detail="full").model_dump()
    # population standard deviation, worked out by hand with statistics.pstdev
    assert [stats["r"][k] for k in ("mean", "std", "min", "max", "mode")] == [121.4, 77.78, 0, 255, 128]
    assert [stats["g"][k] for k in ("mean", "std", "min", "max", "mode")] == [133.6, 77.78, 0, 255, 127]
    assert [stats["b"][k] for k in ("mean", "std", "min", "max", "mode")] == [50.0, 0.0, 50, 50, 50]
    assert [stats["lum"][k] for k in ("mean", "std", "min", "max", "mode")] == [125.2, 39.06, 58, 186, 122]
    for channel in ("r", "g", "b", "lum"):  # not asked for: not there
        assert "bins" not in stats[channel] and "histogram" not in stats[channel]


def test_mode_is_the_lowest_value_on_a_tie(tmp_path):
    path = save_pixels(tmp_path / "tie.png", (10, 10), lambda x, y: (200,) * 3 if y < 5 else (10,) * 3)
    stats = image_stats(path, detail="full")
    assert stats.r.mode == 10 and (stats.r.min, stats.r.max) == (10, 200)


def test_a_flat_image_has_no_spread(tmp_path):
    stats = image_stats(save_pixels(tmp_path / "flat.png", (4, 4), lambda x, y: (7, 7, 7)), detail="full")
    assert (stats.r.std, stats.r.min, stats.r.max, stats.r.mode) == (0.0, 7, 7, 7)


@pytest.mark.parametrize(
    "bins, r, g, b, lum",
    [
        # 8 groups of 32 values: r 0 -> 0, 64 -> 2, 128 -> 4, 255 -> 7
        (
            8, {0: 0.1, 2: 0.3, 4: 0.4, 7: 0.2}, {0: 0.2, 3: 0.4, 5: 0.3, 7: 0.1},
            {1: 1.0}, {1: 0.2, 3: 0.4, 4: 0.3, 5: 0.1},
        ),
        # 16 groups of 16: r 0 -> 0, 64 -> 4, 128 -> 8, 255 -> 15
        (
            16, {0: 0.1, 4: 0.3, 8: 0.4, 15: 0.2}, {0: 0.2, 7: 0.4, 11: 0.3, 15: 0.1},
            {3: 1.0}, {3: 0.2, 7: 0.4, 9: 0.3, 11: 0.1},
        ),
        # 32 groups of 8: r 0 -> 0, 64 -> 8, 128 -> 16, 255 -> 31
        (
            32, {0: 0.1, 8: 0.3, 16: 0.4, 31: 0.2}, {0: 0.2, 15: 0.4, 23: 0.3, 31: 0.1},
            {6: 1.0}, {7: 0.2, 15: 0.4, 19: 0.3, 23: 0.1},
        ),
        # 64 groups of 4: r 0 -> 0, 64 -> 16, 128 -> 32, 255 -> 63
        (
            64, {0: 0.1, 16: 0.3, 32: 0.4, 63: 0.2}, {0: 0.2, 31: 0.4, 47: 0.3, 63: 0.1},
            {12: 1.0}, {14: 0.2, 30: 0.4, 38: 0.3, 46: 0.1},
        ),
    ],
)  # fmt: skip
def test_bins_are_the_fractions_of_pixels_in_equal_groups_of_values(shape, bins, r, g, b, lum):
    stats = image_stats(shape, bins=bins).model_dump()
    for channel, expected in (("r", r), ("g", g), ("b", b), ("lum", lum)):
        got = stats[channel]["bins"]
        assert len(got) == bins
        assert {i: v for i, v in enumerate(got) if v} == expected
        assert "histogram" not in stats[channel]


def test_bins_and_the_raw_histogram_can_come_together(shape):
    stats = image_stats(shape, histogram=True, bins=8)
    assert len(stats.r.histogram) == 256 and len(stats.r.bins) == 8
    assert stats.r.histogram[64] == 30 and stats.r.bins[2] == 0.3


def test_bins_are_rounded_to_four_decimals(tmp_path):
    path = tmp_path / "thirds.png"
    img = Image.new("RGB", (3, 1))
    img.putdata([(0, 0, 0), (100, 100, 100), (200, 200, 200)])
    img.save(path)
    # 0 -> group 0, 100 -> group 3 (96..127), 200 -> group 6 (192..223)
    assert image_stats(path, bins=8).r.bins == [0.3333, 0, 0, 0.3333, 0, 0, 0.3333, 0]


@pytest.mark.parametrize("bins", [8, 16, 32, 64, None])
def test_check_stats_bins_accepts_what_divides_256_in_the_documented_range(bins):
    check_stats_bins(bins, lambda code, why: AssertionError(why))


@pytest.mark.parametrize("bins", [0, 1, 2, 4, 7, 12, 100, 128, 256, -8])
def test_check_stats_bins_rejects_anything_else(bins):
    with pytest.raises(ValueError, match="bins must be 8, 16, 32 or 64") as caught:
        check_stats_bins(bins, lambda code, why: ValueError(f"{code}: {why}"))
    assert str(caught.value).startswith("out_of_range: ")


# -- detail levels and omitted fields ----------------------------------------------

CHANNELS = ("r", "g", "b", "lum")
STANDARD_PERCENTILES = ["0.1", "1", "5", "50", "95", "99", "99.9"]
COMPACT_PERCENTILES = ["0.1", "50", "99.9"]


def test_standard_detail_is_what_image_stats_returned_before_the_extras(shape):
    stats = image_stats(shape).model_dump()
    assert set(stats) == {"width", "height", "r", "g", "b", "lum"}
    for channel in CHANNELS:
        assert set(stats[channel]) == {"mean", "clipped_high", "clipped_low", "percentiles"}
        assert list(stats[channel]["percentiles"]) == STANDARD_PERCENTILES
    assert image_stats(shape, detail="standard").model_dump() == stats


def test_compact_detail_is_clipping_and_three_percentiles_only(shape):
    stats = image_stats(shape, detail="compact").model_dump()
    assert set(stats) == {"width", "height", "r", "g", "b", "lum"}
    for channel in CHANNELS:
        assert set(stats[channel]) == {"clipped_high", "clipped_low", "percentiles"}  # no mean
        assert list(stats[channel]["percentiles"]) == COMPACT_PERCENTILES
    # by hand (N = 100, nearest rank): r is 10 x 0, 30 x 64, 40 x 128, 20 x 255; g = 255 - r; b is 50
    # throughout; luminance is 58 (20), 122 (40), 154 (30), 186 (10)
    assert stats["r"] == {"clipped_high": 0.2, "clipped_low": 0.1, "percentiles": {"0.1": 0, "50": 128, "99.9": 255}}
    assert stats["g"] == {"clipped_high": 0.1, "clipped_low": 0.2, "percentiles": {"0.1": 0, "50": 127, "99.9": 255}}
    assert stats["b"] == {"clipped_high": 0, "clipped_low": 0, "percentiles": {"0.1": 50, "50": 50, "99.9": 50}}
    assert stats["lum"] == {"clipped_high": 0, "clipped_low": 0, "percentiles": {"0.1": 58, "50": 122, "99.9": 186}}


def test_full_detail_is_standard_plus_std_min_max_and_mode(shape):
    standard = image_stats(shape).model_dump()
    full = image_stats(shape, detail="full").model_dump()
    for channel in CHANNELS:
        assert full[channel].keys() - standard[channel].keys() == {"std", "min", "max", "mode"}
        assert {k: v for k, v in full[channel].items() if k in standard[channel]} == standard[channel]
    assert [full["r"][k] for k in ("std", "min", "max", "mode")] == [77.78, 0, 255, 128]


@pytest.mark.parametrize("detail", ["compact", "standard", "full"])
def test_bins_and_the_histogram_add_their_fields_at_any_detail(shape, detail):
    plain = image_stats(shape, detail=detail).model_dump()
    asked = image_stats(shape, histogram=True, bins=16, detail=detail).model_dump()
    for channel in CHANNELS:
        assert asked[channel].keys() - plain[channel].keys() == {"bins", "histogram"}
        assert len(asked[channel]["bins"]) == 16 and len(asked[channel]["histogram"]) == 256
        assert {k: v for k, v in asked[channel].items() if k in plain[channel]} == plain[channel]
    only_bins = image_stats(shape, bins=8, detail=detail).model_dump()
    assert only_bins["r"].keys() - plain["r"].keys() == {"bins"}


def test_a_result_leaves_out_what_carries_nothing_in_every_serialised_form(shape, lamps):
    for stats in (image_stats(shape), image_stats(shape, detail="full"), image_stats(lamps, region=Region(**LEFT))):
        assert "null" not in stats.model_dump_json()
        assert None not in stats.model_dump().values() and None not in stats.model_dump(mode="json").values()
        for channel in CHANNELS:
            assert None not in stats.model_dump(mode="json")[channel].values()
    assert "region" not in image_stats(shape).model_dump()
    assert image_stats(lamps, region=Region(**LEFT)).model_dump()["region"] == LEFT_PIXELS


@pytest.mark.parametrize("detail", ["compact", "standard", "full", None])
def test_check_stats_detail_accepts_the_three_levels_and_none(detail):
    check_stats_detail(detail, lambda code, why: AssertionError(why))


@pytest.mark.parametrize("detail", ["", "Compact", "huge", "short", "all"])
def test_check_stats_detail_rejects_anything_else(detail):
    with pytest.raises(ValueError, match="detail must be compact, standard or full") as caught:
        check_stats_detail(detail, lambda code, why: ValueError(f"{code}: {why}"))
    assert str(caught.value).startswith("out_of_range: ")


def stats_problem(path, paths):
    """The refusal check_stats_paths raises for (path, paths), or None."""
    try:
        check_stats_paths(path, paths, lambda code, why: ValueError(f"{code}: {why}"))
    except ValueError as e:
        return str(e)
    return None


def test_check_stats_paths_takes_exactly_one_of_path_and_paths_of_one_to_fifty():
    assert stats_problem("a.ARW", None) is None
    assert stats_problem(None, ["a.ARW"]) is None
    assert stats_problem(None, [f"{n}.ARW" for n in range(50)]) is None
    both = stats_problem("a.ARW", ["a.ARW"])
    assert both.startswith("out_of_range: ") and "not both" in both
    neither = stats_problem(None, None)
    assert neither.startswith("out_of_range: ") and "path or paths" in neither and "not both" not in neither
    assert stats_problem(None, []) == "out_of_range: paths is empty"
    many = stats_problem(None, [f"{n}.ARW" for n in range(51)])
    assert many.startswith("out_of_range: ") and "51" in many and "50" in many


# -- sample_spots takes up to 64 spots, in runs of at most 16 -----------------------------


def spot_error(code, why):
    return RuntimeError(f"{code}: {why}")


def test_a_call_takes_1_to_64_spots_and_a_run_16():
    assert (MAX_SPOTS, MAX_SPOTS_PER_CALL) == (16, 64)
    for count in (1, 16, 17, 64):
        check_spots([(1, 1)] * count, 32, "working", (6000, 4000), spot_error)
    for count in (0, 65):
        with pytest.raises(RuntimeError) as caught:
            check_spots([(1, 1)] * count, 32, "working", None, spot_error)
        assert str(caught.value) == f"out_of_range: give 1 to 64 spots, not {count}"


@pytest.mark.parametrize(
    ("count", "runs"),
    [
        (1, [(0, 1)]),
        (16, [(0, 16)]),
        (17, [(0, 16), (16, 17)]),
        (40, [(0, 16), (16, 32), (32, 40)]),
        (64, [(0, 16), (16, 32), (32, 48), (48, 64)]),
    ],
)
def test_spot_runs_split_a_request_in_order_into_at_most_16(count, runs):
    assert [(r.start, r.stop) for r in spot_runs(count)] == runs


# -- Render server ---------------------------------------------------------------


@pytest.fixture
def image(tmp_path):
    img = tmp_path / "photos" / "IMG_1.ARW"
    img.parent.mkdir()
    img.write_bytes(b"raw")
    return img


@pytest.fixture
def render(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    backend = FakeArtBackend()
    server = build_render(backend, config, PreviewFolder(tmp_path / "previews"))
    return server, backend


def spot_coords(args):
    pos = [v for i, v in enumerate(args) if v != "--stage" and (i == 0 or args[i - 1] != "--stage")]
    return [int(v) for v in pos[2::2]]


async def test_render_sample_spots_runs_sample_spots_verb(render, image):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "sample_spots",
            {"path": str(image), "spots": [{"x": 10, "y": 20}, {"x": 5999, "y": 3999}], "size": 8},
        )

    assert not result.is_error, result.content
    assert result.structured_content == {
        "width": 6000, "height": 4000, "space": "working", "size": 8,
        "stage": "source", "unit": "linear_65535",
        "spots": [
            {"x": 10, "y": 20, "size": 8, "avg": [10, 20, 8], "max": [11, 21, 9], "sd": [0.0, 0.0, 0.0]},
            {"x": 5999, "y": 3999, "size": 8, "avg": [5999, 3999, 8], "max": [6000, 4000, 9], "sd": [0.0, 0.0, 0.0]},
        ],
    }  # fmt: skip
    [call] = backend.calls_for("sample-spots")
    assert call == ("8", "working", "10", "20", "5999", "3999", "--stage", "source")


async def test_render_sample_spots_default_size_and_input_space(render, image):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "sample_spots", {"path": str(image), "spots": [{"x": 1, "y": 2}], "space": "input"}
        )

    assert result.structured_content["size"] == 32 and result.structured_content["space"] == "input"
    [call] = backend.calls_for("sample-spots")
    assert call[:4] == ("32", "input", "1", "2")


@pytest.mark.parametrize(
    "arguments",
    [
        {"spots": [{"x": 6000, "y": 0}]},
        {"spots": [{"x": 0, "y": 4000}]},
        {"spots": [{"x": -1, "y": 0}]},
        {"spots": []},
        {"spots": [{"x": 1, "y": 1}] * 65},
        {"spots": [{"x": 1, "y": 1}], "size": 1},
        {"spots": [{"x": 1, "y": 1}], "size": 257},
        {"spots": [{"x": 1, "y": 1}], "space": "srgb"},
    ],
)
async def test_render_sample_spots_validates_before_running(render, image, arguments):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), **arguments})

    assert result.is_error and "out_of_range:" in result.content[0].text
    assert not backend.calls_for("sample-spots")


async def test_render_sample_spots_without_fork_support_is_unsupported(render, image):
    server, backend = render
    backend.spots_mode = "unsupported"
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": [{"x": 1, "y": 1}]})

    assert result.is_error
    assert "unsupported: needs an ART build" in result.content[0].text
    assert "needs an ART build with spot sampling" in result.content[0].text


async def test_render_sample_spots_not_open(render, image):
    server, _ = render
    async with Client(server) as client:
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": [{"x": 1, "y": 1}]})
    assert result.is_error and "not_open" in result.content[0].text


def forty_spots():
    """40 distinct spots, x = 1..40 (the fake's avg is [x, y, size], so a result shows its spot)."""
    return [{"x": n, "y": 100 + n} for n in range(1, 41)]


def sampling_runs(backend):
    """The x of every spot of each sample-spots call, in the order the runs started."""
    return [spot_coords(call) for call in backend.calls_for("sample-spots")]


async def test_render_sample_spots_40_spots_make_3_runs_and_come_back_in_order(render, image):
    server, backend = render
    # the first run is the slowest: it finishes last, the answer still follows the request
    backend.spots_slow_x = 1
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        backend.reset_calls()
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": forty_spots(), "size": 8})

    assert not result.is_error, result.content
    runs = sampling_runs(backend)
    assert sorted(len(r) for r in runs) == [8, 16, 16]
    assert sorted(sum(runs, [])) == list(range(1, 41))
    sampled = result.structured_content
    assert (sampled["width"], sampled["height"], sampled["space"], sampled["size"]) == (6000, 4000, "working", 8)
    assert [(s["x"], s["y"]) for s in sampled["spots"]] == [(n, 100 + n) for n in range(1, 41)]
    assert [s["avg"] for s in sampled["spots"]] == [[n, 100 + n, 8] for n in range(1, 41)]
    assert [s["max"] for s in sampled["spots"]] == [[n + 1, 101 + n, 9] for n in range(1, 41)]
    # the frame is measured once via get-info, not per run
    assert len(backend.calls_for("get-info")) == 1


async def test_render_sample_spots_takes_64_spots_in_4_runs_and_17_in_2(render, image):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        many = [{"x": n, "y": 5} for n in range(1, 65)]
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": many})
        assert not result.is_error, result.content
        assert [s["x"] for s in result.structured_content["spots"]] == list(range(1, 65))
        assert sorted(len(r) for r in sampling_runs(backend)) == [16, 16, 16, 16]
        start = len(sampling_runs(backend))
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": many[:17]})
        assert not result.is_error and len(result.structured_content["spots"]) == 17
        assert sorted(len(r) for r in sampling_runs(backend)[start:]) == [1, 16]


async def test_render_sample_spots_16_spots_stay_one_run_with_the_plain_error(render, image):
    server, backend = render
    backend.spots_fail_x = 3
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": forty_spots()[:16]})

    assert len(sampling_runs(backend)) == 1
    assert result.is_error and "render_failed: sampling failed" in result.content[0].text
    assert "spots " not in result.content[0].text


async def test_render_sample_spots_a_failing_run_fails_the_call_and_says_which_spots(render, image):
    server, backend = render
    backend.spots_fail_x = 20  # spot 20 is in the second run, spots 17 to 32
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": forty_spots()})

    assert result.is_error and not result.structured_content
    text = result.content[0].text
    assert "render_failed: sampling failed" in text
    assert "(spots 17 to 32 of 40; no result returned)" in text


async def test_render_sample_spots_40_spots_without_spot_sampling_is_unsupported(render, image):
    server, backend = render
    backend.spots_mode = "unsupported"
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": forty_spots()})

    assert result.is_error and "unsupported: needs an ART build with spot sampling" in result.content[0].text


async def test_sample_spots_description_is_generic_and_points_at_the_skills(render):
    server, _ = render
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    text = tools["sample_spots"].description
    for needle in ("crop.x", "camera space", "0..65535", "see the skills in tools/art-mcp/skills"):
        assert needle in text
    for gone in ("RedRatio", "RefInput", "RefOutput", "65535/24"):
        assert gone not in text
    assert "1 to 64 spots per call" in text and "1 to 16" not in text


@pytest.mark.parametrize("histogram", [False, True])
async def test_render_image_stats_of_a_known_image(render, image, known_png, histogram, tmp_path):
    server, backend = render
    backend.png_source = known_png
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("image_stats", {"path": str(image), "histogram": histogram})

    assert not result.is_error, result.content
    check_known_stats(result.structured_content, histogram)
    [call] = backend.calls_for("preview")
    assert call[0].endswith(".png")
    assert not list((tmp_path / "previews").glob("stats-*"))


@pytest.mark.parametrize("size", [0, 2577])
async def test_render_image_stats_max_size_range(render, image, size):
    server, _ = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("image_stats", {"path": str(image), "max_size": size})
    assert result.is_error and "out_of_range:" in result.content[0].text


OUTSIDE_THE_IMAGE = [
    {"x": -0.1, "y": 0, "w": 0.5, "h": 0.5},
    {"x": 0, "y": 0, "w": 0, "h": 0.5},
    {"x": 0.6, "y": 0, "w": 0.5, "h": 0.5},
    {"x": 0, "y": 0.5, "w": 0.5, "h": 0.6},
    {"x": 0, "y": 0, "w": 1.5, "h": 1},
]


async def test_render_image_stats_of_a_region_is_one_render_cropped_afterwards(
    render, image, lamps, tmp_path
):
    server, backend = render
    backend.png_source = lamps
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        calls = {}
        for name, arguments in (("whole", {}), ("left", {"region": LEFT}), ("right", {"region": RIGHT})):
            before = len(backend.calls_for("preview"))
            calls[name] = await client.call_tool("image_stats", {"path": str(image), "detail": "full", **arguments})
            assert len(backend.calls_for("preview")) == before + 1, name

    for result in calls.values():
        assert not result.is_error, result.content
    left, right = calls["left"].structured_content, calls["right"].structured_content
    check_lamp_halves(calls["whole"].structured_content, left, right)
    assert left["region"] == LEFT_PIXELS and right["region"] == RIGHT_PIXELS
    assert (left["width"], left["height"]) == (20, 10)
    for call in backend.calls_for("preview"):
        assert "0,0,6000,4000" in call  # whole-image render; region cropped in Python
    assert not list((tmp_path / "previews").glob("stats-*"))


async def test_render_image_stats_region_and_bins_of_a_part(render, image, lamps):
    server, backend = render
    backend.png_source = lamps
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "image_stats", {"path": str(image), "region": BELOW_THE_LAMPS, "bins": 16, "detail": "full"}
        )
    assert not result.is_error, result.content
    stats = result.structured_content
    assert stats["region"] == {"x": 0, "y": 2, "w": 10, "h": 8}
    assert stats["r"]["clipped_high"] == 0 and stats["r"]["std"] == 0
    assert stats["r"]["bins"] == [0] * 12 + [1.0, 0, 0, 0]  # 200 is in 192..207
    assert stats["lum"]["bins"] == [0] * 12 + [1.0, 0, 0, 0]


@pytest.mark.parametrize("region", OUTSIDE_THE_IMAGE)
async def test_render_image_stats_region_outside_the_image_is_out_of_range(render, image, region):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        before = len(backend.calls_for("preview"))
        result = await client.call_tool("image_stats", {"path": str(image), "region": region})
        preview = await client.call_tool("render_preview", {"path": str(image), "region": region})
        assert len(backend.calls_for("preview")) == before  # refused before anything ran

    assert result.is_error and "out_of_range:" in result.content[0].text
    # one rectangle, one rule: the same refusal as render_preview's
    assert result.content[0].text.partition("out_of_range:")[2] == preview.content[0].text.partition("out_of_range:")[2]


async def test_render_image_stats_region_of_a_few_pixels_is_out_of_range(render, image, lamps, tmp_path):
    server, backend = render
    backend.png_source = lamps
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "image_stats", {"path": str(image), "region": {"x": 0, "y": 0, "w": 0.1, "h": 0.1}}
        )
    assert result.is_error and "out_of_range:" in result.content[0].text
    assert "at least 16 pixels" in result.content[0].text and "max_size" in result.content[0].text
    assert not list((tmp_path / "previews").glob("stats-*"))


@pytest.mark.parametrize("bins", [0, 7, 12, 128, 256])
async def test_render_image_stats_bins_out_of_range(render, image, bins):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        before = len(backend.calls_for("preview"))
        result = await client.call_tool("image_stats", {"path": str(image), "bins": bins})
        assert len(backend.calls_for("preview")) == before
    assert result.is_error and "out_of_range:" in result.content[0].text and "8, 16, 32 or 64" in result.content[0].text


async def test_render_image_stats_summary_numbers_and_bins_of_a_known_image(render, image, shape):
    server, backend = render
    backend.png_source = shape
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        default = await client.call_tool("image_stats", {"path": str(image)})
        binned = await client.call_tool("image_stats", {"path": str(image), "bins": 8})
    r = default.structured_content["r"]
    assert r["mean"] == 121.4 and "bins" not in r  # the default level: no std, min, max or mode
    assert binned.structured_content["r"]["bins"] == [0.1, 0, 0.3, 0, 0.4, 0, 0, 0.2]
    assert "region" not in binned.structured_content


async def test_render_image_stats_documents_region_and_bins(render):
    server, _ = render
    async with Client(server) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
    assert {"region", "bins"} <= set(tool.input_schema["properties"])
    for needle in ("`region`", "fractions", "render_preview", "`bins`", "16", "std"):
        assert needle in tool.description


# -- Render: detail levels and several images -------------------------------------


def render_server(tmp_path, *, backend=None, max_workers=2):
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    b = backend or FakeArtBackend(max_workers=max_workers)
    if (tmp_path / "pngs").is_dir() and b.png_dir is None:
        b.png_dir = tmp_path / "pngs"
    return build_render(b, config, PreviewFolder(tmp_path / "previews"))


async def open_all(client, frames):
    for frame in frames:
        opened = await client.call_tool("open_image", {"path": str(frame)})
        assert not opened.is_error, opened.content


def level(low, high, p01, p50, p999):
    """A channel at the compact detail."""
    return {"clipped_low": low, "clipped_high": high, "percentiles": {"0.1": p01, "50": p50, "99.9": p999}}


FULL_KEYS = {"mean", "std", "min", "max", "mode", "clipped_high", "clipped_low", "percentiles"}
STANDARD_KEYS = FULL_KEYS - {"std", "min", "max", "mode"}


@pytest.fixture
def roll(tmp_path):
    """Three raws of 10 x 10 pixels, each 'rendered' by the fake backend from a PNG of its own:
    1 is (100, 150, 200) throughout; 2 has 10 black pixels in 100, the rest grey 50; 3 has 5 white
    pixels in 100, the rest grey 200."""
    folder, pngs = tmp_path / "roll", tmp_path / "pngs"
    folder.mkdir()
    pngs.mkdir()
    looks = [
        lambda x, y: (100, 150, 200),
        lambda x, y: (0, 0, 0) if y == 0 else (50, 50, 50),
        lambda x, y: (255, 255, 255) if y == 0 and x < 5 else (200, 200, 200),
    ]
    frames = []
    for n, look in enumerate(looks, start=1):
        frame = folder / f"FILM_{n}.ARW"
        frame.write_bytes(b"raw")
        save_pixels(pngs / f"FILM_{n}.png", (10, 10), look)
        frames.append(frame)
    return frames


def check_roll_compact(items):
    """What the compact detail says of the three frames of `roll`, worked out by hand (N = 100, nearest rank)."""
    first, second, third = (item["stats"] for item in items)
    assert [first[c] for c in CHANNELS] == [
        level(0, 0, 100, 100, 100), level(0, 0, 150, 150, 150), level(0, 0, 200, 200, 200), level(0, 0, 143, 143, 143)
    ]  # fmt: skip
    for channel in CHANNELS:
        assert second[channel] == level(0.1, 0, 0, 50, 50)
        assert third[channel] == level(0, 0.05, 200, 200, 255)


async def test_render_image_stats_default_is_standard_detail_without_nulls(render, image, known_png):
    server, backend = render
    backend.png_source = known_png
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("image_stats", {"path": str(image)})

    assert not result.is_error, result.content
    stats = result.structured_content
    assert set(stats) == {"width", "height", "r", "g", "b", "lum"}  # no `region`, `items` or `failed`
    for channel in CHANNELS:
        assert set(stats[channel]) == STANDARD_KEYS
        assert list(stats[channel]["percentiles"]) == STANDARD_PERCENTILES
    assert "null" not in result.content[0].text  # the text form leaves them out too
    assert json.loads(result.content[0].text) == stats


@pytest.mark.parametrize(
    "detail, keys, percentiles",
    [
        ("compact", {"clipped_high", "clipped_low", "percentiles"}, COMPACT_PERCENTILES),
        ("standard", STANDARD_KEYS, STANDARD_PERCENTILES),
        ("full", FULL_KEYS, STANDARD_PERCENTILES),
    ],
)
async def test_render_image_stats_detail_levels(render, image, known_png, detail, keys, percentiles):
    server, backend = render
    backend.png_source = known_png
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("image_stats", {"path": str(image), "detail": detail})

    assert not result.is_error, result.content
    for channel in CHANNELS:
        assert set(result.structured_content[channel]) == keys
        assert list(result.structured_content[channel]["percentiles"]) == percentiles
    assert "null" not in result.content[0].text


async def test_render_image_stats_output_schema_keeps_the_omitted_fields_optional(render, image, lamps):
    jsonschema = pytest.importorskip("jsonschema")
    server, backend = render
    backend.png_source = lamps
    everything = {"detail": "full", "bins": 8, "histogram": True, "region": LEFT}
    async with Client(server) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
        await client.call_tool("open_image", {"path": str(image)})
        results = [
            await client.call_tool("image_stats", {"path": str(image), **arguments})
            for arguments in ({}, {"detail": "compact"}, everything)
        ]

    schema = tool.output_schema
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    for result in results:
        assert not result.is_error, result.content
        assert not list(validator.iter_errors(result.structured_content))
    channel = schema["$defs"]["ChannelStats"]
    for optional in ("mean", "std", "min", "max", "mode", "histogram", "bins"):
        assert optional in channel["properties"] and optional not in channel.get("required", [])
    assert {"clipped_high", "clipped_low", "percentiles"} <= set(channel["required"])
    assert "region" in schema["properties"] and "region" not in schema.get("required", [])


async def test_render_image_stats_unknown_detail_is_out_of_range_before_rendering(render, image):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        before = len(backend.calls_for("preview"))
        result = await client.call_tool("image_stats", {"path": str(image), "detail": "huge"})
        several = await client.call_tool("image_stats", {"paths": [str(image)], "detail": "huge"})
        assert len(backend.calls_for("preview")) == before

    for refused in (result, several):
        assert refused.is_error and "out_of_range:" in refused.content[0].text
        assert "detail must be compact, standard or full" in refused.content[0].text


@pytest.mark.parametrize(
    "arguments, words",
    [
        (lambda image: {}, "path or paths"),
        (lambda image: {"path": str(image), "paths": [str(image)]}, "not both"),
        (lambda image: {"paths": []}, "paths is empty"),
        (lambda image: {"paths": [str(image)] * 51}, "51 entries"),
        (lambda image: {"paths": [str(image)], "max_size": 0}, "max_size"),
        (lambda image: {"paths": [str(image)], "bins": 7}, "8, 16, 32 or 64"),
        (lambda image: {"paths": [str(image)], "region": {"x": 0.6, "y": 0, "w": 0.5, "h": 0.5}}, "fractions"),
    ],
)
async def test_render_image_stats_refuses_a_bad_call_before_rendering_anything(render, image, arguments, words):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        before = len(backend.calls_for("preview"))
        result = await client.call_tool("image_stats", arguments(image))
        assert len(backend.calls_for("preview")) == before

    assert result.is_error and "out_of_range:" in result.content[0].text and words in result.content[0].text


async def test_render_image_stats_of_several_images_is_an_item_per_image_in_order_and_compact(tmp_path, roll):
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll]})

    assert not result.is_error, result.content
    data = result.structured_content
    assert set(data) == {"items", "failed"} and data["failed"] == 0
    assert [item["path"] for item in data["items"]] == [str(f) for f in roll]
    for item in data["items"]:
        assert set(item) == {"path", "stats"}  # no null `error`
        assert (item["stats"]["width"], item["stats"]["height"]) == (10, 10)
        assert "region" not in item["stats"]
    check_roll_compact(data["items"])
    assert "null" not in result.content[0].text
    assert json.loads(result.content[0].text) == data


@pytest.mark.parametrize("detail, keys", [("standard", STANDARD_KEYS), ("full", FULL_KEYS)])
async def test_render_image_stats_of_several_images_keeps_a_detail_the_caller_gives(tmp_path, roll, detail, keys):
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll], "detail": detail})

    assert not result.is_error, result.content
    for item in result.structured_content["items"]:
        for channel in CHANNELS:
            assert set(item["stats"][channel]) == keys


async def test_render_image_stats_of_several_images_gives_each_the_same_options(tmp_path, roll):
    arguments = {"detail": "standard", "bins": 8, "histogram": True, "region": {"x": 0, "y": 0, "w": 0.5, "h": 1}}
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll], **arguments})

    assert not result.is_error, result.content
    items = result.structured_content["items"]
    for item in items:
        stats = item["stats"]
        assert stats["region"] == {"x": 0, "y": 0, "w": 5, "h": 10}  # each image's own pixels
        assert (stats["width"], stats["height"]) == (10, 10)
        assert len(stats["r"]["bins"]) == 8 and len(stats["lum"]["histogram"]) == 256
    # the left half: the first frame is flat, the second has 5 black and the third 5 white pixels of 50
    assert items[0]["stats"]["r"]["mean"] == 100 and items[0]["stats"]["r"]["clipped_low"] == 0
    assert items[1]["stats"]["r"]["clipped_low"] == 0.1 and items[2]["stats"]["r"]["clipped_high"] == 0.1


async def test_render_image_stats_one_image_that_fails_is_its_own_error_and_the_others_come_back(tmp_path, roll):
    unopened = str(roll[0].with_name("FILM_9.ARW"))
    unreadable = roll[0].with_name("FILM_4.ARW")
    unreadable.write_bytes(b"raw")
    paths = [str(roll[0]), unopened, str(roll[2]), str(unreadable)]
    backend = FakeArtBackend()
    backend.png_dir = tmp_path / "pngs"

    def corrupt_fourth(verb, args, handle):
        if verb == "preview" and handle.image and handle.image.name == "FILM_4.ARW":
            Path(args[0]).write_bytes(b"not a png")
            return {"width": 1, "height": 1}
        return None

    backend.on_call = corrupt_fourth
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, [roll[0], roll[2], unreadable])
        result = await client.call_tool("image_stats", {"paths": paths})

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["failed"] == 2 and [item["path"] for item in data["items"]] == paths
    first, missing, third, broken = data["items"]
    assert set(first) == {"path", "stats"} and set(third) == {"path", "stats"}
    assert set(missing) == {"path", "error"} and missing["error"].startswith("not_open:")
    assert set(broken) == {"path", "error"} and broken["error"].startswith("render_failed:")
    assert first["stats"]["r"]["percentiles"]["50"] == 100 and third["stats"]["r"]["clipped_high"] == 0.05


async def test_render_image_stats_a_region_too_small_for_an_image_is_that_images_error(tmp_path, roll):
    small = {"x": 0, "y": 0, "w": 0.2, "h": 0.2}  # 2 x 2 pixels of a 10 x 10 render
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll], "region": small})

    assert not result.is_error, result.content
    assert result.structured_content["failed"] == 3
    for item in result.structured_content["items"]:
        assert item["error"].startswith("out_of_range:") and "at least 16 pixels" in item["error"]


async def test_render_image_stats_of_several_images_reports_progress_per_image(tmp_path, roll):
    seen = []

    async def on_progress(progress, total, message):
        seen.append((progress, total))

    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll]}, progress_callback=on_progress)

    assert not result.is_error, result.content
    assert sorted(seen) == [(1, 3), (2, 3), (3, 3)]


async def test_render_image_stats_of_several_images_runs_through_the_bounded_pool(tmp_path, roll):
    many = []
    for n in range(6):
        frame = roll[0].with_name(f"FILM_{n + 10}.ARW")
        frame.write_bytes(b"raw")
        many.append(frame)
    backend = FakeArtBackend(max_workers=2)
    backend.png_source = tmp_path / "pngs" / "FILM_1.png"
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, many)
        backend.intervals.clear()
        backend.verb_delays["preview"] = 0.08
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in many]})

    assert not result.is_error, result.content
    assert result.structured_content["failed"] == 0
    assert len(backend.calls_for("preview")) == 6
    assert peak_overlap(backend.intervals) == 2  # six renders, two at a time: the cap, and in parallel


async def test_render_image_stats_documents_detail_and_paths(render):
    server, _ = render
    async with Client(server) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
    properties = tool.input_schema["properties"]
    assert {"path", "paths", "detail"} <= set(properties)
    assert not tool.input_schema.get("required")  # exactly one of path and paths: checked by the tool
    assert json.dumps(properties["detail"]).count("compact") == 1 and '"full"' in json.dumps(properties["detail"])
    for needle in ('"compact"', '"standard"', '"full"', "`detail`", "`paths`", "`items`", "request order", "default"):
        assert needle in tool.description


async def test_render_image_stats_says_where_the_statistics_are_for_path_and_for_paths(render):
    server, _ = render
    async with Client(server) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
    assert STATS_SHAPE in " ".join(tool.description.split())


async def test_render_image_stats_results_are_small(tmp_path):
    """The default result is about 700 characters, the compact one about 450 (370 with nothing clipped: the
    fractions are not rounded), twelve compact ones about 5 KB."""
    rng = random.Random(7)
    photo = tmp_path / "photo.png"
    img = Image.new("RGB", (97, 61))  # an awkward pixel count: the fractions have all their decimals
    img.putdata([tuple(min(255, max(0, int(rng.gauss(mid, 70)))) for mid in (90, 120, 150)) for _ in range(97 * 61)])
    img.save(photo)
    frames = []
    for n in range(12):
        frame = tmp_path / "roll" / f"FILM_{n}.ARW"
        frame.parent.mkdir(exist_ok=True)
        frame.write_bytes(b"raw")
        frames.append(frame)

    def size(result):
        assert not result.is_error, result.content
        return len(json.dumps(result.structured_content, separators=(",", ":")))

    backend = FakeArtBackend()
    backend.png_source = photo
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, frames)
        standard = size(await client.call_tool("image_stats", {"path": str(frames[0])}))
        compact = size(await client.call_tool("image_stats", {"path": str(frames[0]), "detail": "compact"}))
        twelve = size(await client.call_tool("image_stats", {"paths": [str(f) for f in frames]}))

    assert standard <= 800 and compact <= 560 and compact <= 0.8 * standard
    assert twelve <= 12 * (compact + len(json.dumps(str(frames[0]))) + 30)  # an item adds its path, not more


# -- Live server --------------------------------------------------------------------


@pytest.fixture
def art():
    return FakeGuiBackend()


def requests(art, verb):
    return art.calls_for(verb)


async def test_live_sample_spots_sends_the_op_and_returns_its_result(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    values = {"x": 7, "y": 9, "avg": [100.5, 200, 300], "max": [110, 210, 310]}
    art.verbs["sample-spots"] = answer({"width": 6000, "height": 4000, "spots": [values]})

    async with Client(build_live(art)) as client:
        result = await client.call_tool(
            "sample_spots", {"path": photo, "spots": [{"x": 7, "y": 9}], "size": 16, "space": "input"}
        )

    assert not result.is_error, result.content
    assert result.structured_content == {
        "width": 6000, "height": 4000, "space": "input", "size": 16,
        "stage": "source", "unit": "linear_65535", "spots": [{**values, "size": 16}],
    }  # fmt: skip
    assert requests(art, "sample-spots") == [["16", "input", "7", "9"]]


@pytest.mark.parametrize(
    "arguments",
    [
        {"spots": [{"x": 6000, "y": 0}]},
        {"spots": []},
        {"spots": [{"x": 1, "y": 1}] * 65},
        {"spots": [{"x": 1, "y": 1}], "size": 1},
        {"spots": [{"x": 1, "y": 1}], "space": "srgb"},
    ],
)
async def test_live_sample_spots_validates_before_asking_art(art, tmp_path, arguments):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["sample-spots"] = answer({"width": 1, "height": 1, "spots": []})

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, **arguments})

    assert result.is_error and "out_of_range:" in result.content[0].text
    assert not requests(art, "sample-spots")


async def test_live_sample_spots_skips_the_frame_check_while_size_unknown(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE, width=None, height=None)
    art.verbs["sample-spots"] = answer({"width": 100, "height": 100, "spots": []})

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": [{"x": 99999, "y": 1}]})

    assert not result.is_error, result.content
    assert requests(art, "sample-spots")


async def test_live_sample_spots_art_errors_pass_through(art, tmp_path):
    FakeEditor(art)
    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": str(tmp_path / "a.ARW"), "spots": [{"x": 1, "y": 1}]})
    assert result.is_error and "not_open:" in result.content[0].text


async def test_live_sample_spots_garbled_reply_is_bad_reply(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["sample-spots"] = answer("nonsense")
    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": [{"x": 1, "y": 1}]})
    assert result.is_error and "bad_reply:" in result.content[0].text


@pytest.mark.parametrize("histogram", [False, True])
async def test_live_image_stats_asks_for_a_png_preview(art, tmp_path, known_png, histogram):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    previews = PreviewFolder(tmp_path / "previews")
    art.verbs["preview"] = write_preview(known_png.read_bytes(), width=10, height=10)

    async with Client(build_live(art, previews=previews)) as client:
        result = await client.call_tool(
            "image_stats", {"path": photo, "max_size": 800, "histogram": histogram}
        )

    assert not result.is_error, result.content
    check_known_stats(result.structured_content, histogram)
    [req] = requests(art, "preview")
    assert req[0].endswith(".png") and "--scale" in req
    assert not list((tmp_path / "previews").glob("*.png"))


async def test_live_image_stats_unreadable_preview_is_bad_reply(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    previews = PreviewFolder(tmp_path / "previews")
    art.verbs["preview"] = write_preview(b"not a png", width=1, height=1)
    async with Client(build_live(art, previews=previews)) as client:
        result = await client.call_tool("image_stats", {"path": photo})
    assert result.is_error and "bad_reply:" in result.content[0].text
    assert not list((tmp_path / "previews").glob("*.png"))


async def test_live_image_stats_of_a_region_crops_the_one_preview(art, tmp_path, lamps):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    previews = PreviewFolder(tmp_path / "previews")
    art.verbs["preview"] = write_preview(lamps.read_bytes(), width=20, height=10)

    async with Client(build_live(art, previews=previews)) as client:
        results = {
            name: await client.call_tool("image_stats", {"path": photo, "detail": "full", **arguments})
            for name, arguments in (("whole", {}), ("left", {"region": LEFT}), ("right", {"region": RIGHT}))
        }

    for result in results.values():
        assert not result.is_error, result.content
    left, right = results["left"].structured_content, results["right"].structured_content
    check_lamp_halves(results["whole"].structured_content, left, right)
    assert left["region"] == LEFT_PIXELS and right["region"] == RIGHT_PIXELS
    assert (left["width"], left["height"]) == (20, 10)
    # ART is asked for the whole preview each time: the region is not sent to it
    previews_asked = requests(art, "preview")
    assert len(previews_asked) == 3
    assert all("--crop" not in req for req in previews_asked)
    assert not list((tmp_path / "previews").glob("*.png"))


async def test_live_image_stats_region_and_bins_of_a_part(art, tmp_path, lamps):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["preview"] = write_preview(lamps.read_bytes(), width=20, height=10)
    async with Client(build_live(art, previews=PreviewFolder(tmp_path / "p"))) as client:
        result = await client.call_tool(
            "image_stats", {"path": photo, "region": LEFT, "bins": 8, "detail": "full"}
        )
    assert not result.is_error, result.content
    assert result.structured_content["r"]["bins"] == [0, 0, 0, 0, 0, 0, 0.8, 0.2]
    assert result.structured_content["r"]["std"] == 22.0


@pytest.mark.parametrize(
    "arguments",
    [*({"region": r} for r in OUTSIDE_THE_IMAGE), {"bins": 7}, {"bins": 256}],
)
async def test_live_image_stats_bad_region_or_bins_is_out_of_range_before_asking_art(art, tmp_path, arguments):
    async with Client(build_live(art)) as client:
        result = await client.call_tool("image_stats", {"path": str(tmp_path / "a.ARW"), **arguments})
    assert result.is_error and "out_of_range:" in result.content[0].text
    assert not requests(art, "preview")


async def test_live_image_stats_region_of_a_few_pixels_is_out_of_range(art, tmp_path, lamps):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    previews = PreviewFolder(tmp_path / "previews")
    art.verbs["preview"] = write_preview(lamps.read_bytes(), width=20, height=10)
    async with Client(build_live(art, previews=previews)) as client:
        result = await client.call_tool(
            "image_stats",
            {"path": photo, "region": {"x": 0, "y": 0, "w": 0.1, "h": 0.1}},
        )
    assert result.is_error and "out_of_range:" in result.content[0].text
    assert "at least 16 pixels" in result.content[0].text
    assert not list((tmp_path / "previews").glob("*.png"))


async def test_live_image_stats_says_where_the_statistics_are_for_path_and_for_paths(art):
    async with Client(build_live(art)) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
    assert STATS_SHAPE in " ".join(tool.description.split())


async def test_live_image_stats_documents_region_and_bins(art):
    async with Client(build_live(art)) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
    assert {"region", "bins"} <= set(tool.input_schema["properties"])
    for needle in ("`region`", "fractions", "render_preview", "`bins`", "16", "std"):
        assert needle in tool.description


async def test_live_sample_spots_unknown_op_is_unsupported(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["sample-spots"] = fail("unsupported", "unknown command: sample-spots")

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": [{"x": 1, "y": 1}]})

    assert result.is_error
    assert "unsupported: needs an ART build with spot sampling" in result.content[0].text


def _parse_spot_cmd(args: list[str]) -> tuple[int, str, list[tuple[int, int]]]:
    size = int(args[0])
    space = args[1]
    coords: list[int] = []
    i = 2
    while i < len(args):
        if args[i] == "--stage":
            i += 2
        else:
            coords.append(int(args[i]))
            i += 1
    points = [(coords[j], coords[j + 1]) for j in range(0, len(coords), 2)]
    return size, space, points


def echo_spots(args: list[str], _timeout: float | None):
    """ART's sample-spots verb answering with one value per spot asked for: avg [x, y, size]."""
    size, _space, points = _parse_spot_cmd(args)
    spots = [{"x": x, "y": y, "avg": [x, y, size], "max": [x + 1, y + 1, size + 1]} for x, y in points]
    return {"width": 6000, "height": 4000, "spots": spots}


async def test_live_sample_spots_40_spots_make_3_requests_and_come_back_in_order(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["sample-spots"] = echo_spots
    spots = [{"x": n, "y": 100 + n} for n in range(1, 41)]

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": spots, "size": 8, "space": "input"})

    assert not result.is_error, result.content
    asked = [_parse_spot_cmd(req) for req in requests(art, "sample-spots")]
    assert [[x for x, _ in pts] for _, _, pts in asked] == [
        list(range(1, 17)), list(range(17, 33)), list(range(33, 41))
    ]  # fmt: skip
    assert all(size == 8 and space == "input" for size, space, _ in asked)
    sampled = result.structured_content
    assert (sampled["width"], sampled["height"], sampled["space"], sampled["size"]) == (6000, 4000, "input", 8)
    assert [(s["x"], s["y"]) for s in sampled["spots"]] == [(n, 100 + n) for n in range(1, 41)]
    assert [s["avg"] for s in sampled["spots"]] == [[n, 100 + n, 8] for n in range(1, 41)]


async def test_live_sample_spots_17_spots_take_2_requests_and_64_take_4(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["sample-spots"] = echo_spots
    spots = [{"x": n, "y": 5} for n in range(1, 65)]

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": spots[:17]})
        assert not result.is_error and len(result.structured_content["spots"]) == 17
        assert [len(_parse_spot_cmd(req)[2]) for req in requests(art, "sample-spots")] == [16, 1]
        result = await client.call_tool("sample_spots", {"path": photo, "spots": spots})
        assert not result.is_error and [s["x"] for s in result.structured_content["spots"]] == list(range(1, 65))
        assert [len(_parse_spot_cmd(req)[2]) for req in requests(art, "sample-spots")[2:]] == [16] * 4


async def test_live_sample_spots_a_failing_request_fails_the_call_and_says_which_spots(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    failing = fail("render_failed", "the editor lost the image")
    art.verbs["sample-spots"] = (
        lambda args, t: failing(args, t) if _parse_spot_cmd(args)[2][0][0] == 17 else echo_spots(args, t)
    )
    spots = [{"x": n, "y": 5} for n in range(1, 41)]

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": spots})

    assert result.is_error and not result.structured_content
    text = result.content[0].text
    assert "render_failed: the editor lost the image" in text
    assert text.endswith("(spots 17 to 32 of 40; no result returned)")
    assert len(requests(art, "sample-spots")) == 2  # the third was not asked for


async def test_live_sample_spots_16_spots_keep_the_plain_error(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["sample-spots"] = fail("render_failed", "the editor lost the image")

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": [{"x": 1, "y": 1}] * 16})

    assert result.is_error and result.content[0].text.endswith("render_failed: the editor lost the image")


# -- Live: detail levels and several images ----------------------------------------


def live_stats_server(art, tmp_path):
    return build_live(art, previews=PreviewFolder(tmp_path / "previews"))


def previews_of_the_roll(art, tmp_path, roll):
    """Register `roll` open in the fake editor and answer `preview` with the active frame's PNG."""
    editor = FakeEditor(art)
    pngs = {frame.name: tmp_path / "pngs" / f"{frame.stem}.png" for frame in roll}
    for frame in roll:
        editor.add(str(frame), EDITOR_PROFILE, width=6000, height=4000)

    def reply(args, timeout):
        active = editor._active()["path"]
        png = pngs[Path(active).name]
        return write_preview(png.read_bytes(), width=10, height=10)(args, timeout)

    art.verbs["preview"] = reply
    return editor


async def test_live_image_stats_default_is_standard_detail_without_nulls(art, tmp_path, known_png):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["preview"] = write_preview(known_png.read_bytes(), width=10, height=10)
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"path": photo})

    assert not result.is_error, result.content
    stats = result.structured_content
    assert set(stats) == {"width", "height", "r", "g", "b", "lum"}
    for channel in CHANNELS:
        assert set(stats[channel]) == STANDARD_KEYS
        assert list(stats[channel]["percentiles"]) == STANDARD_PERCENTILES
    assert "null" not in result.content[0].text
    assert json.loads(result.content[0].text) == stats


@pytest.mark.parametrize(
    "detail, keys, percentiles",
    [
        ("compact", {"clipped_high", "clipped_low", "percentiles"}, COMPACT_PERCENTILES),
        ("standard", STANDARD_KEYS, STANDARD_PERCENTILES),
        ("full", FULL_KEYS, STANDARD_PERCENTILES),
    ],
)
async def test_live_image_stats_detail_levels(art, tmp_path, known_png, detail, keys, percentiles):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["preview"] = write_preview(known_png.read_bytes(), width=10, height=10)
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"path": photo, "detail": detail})

    assert not result.is_error, result.content
    for channel in CHANNELS:
        assert set(result.structured_content[channel]) == keys
        assert list(result.structured_content[channel]["percentiles"]) == percentiles
    assert "null" not in result.content[0].text


async def test_live_image_stats_output_schema_keeps_the_omitted_fields_optional(art, tmp_path, lamps):
    jsonschema = pytest.importorskip("jsonschema")
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["preview"] = write_preview(lamps.read_bytes(), width=20, height=10)
    everything = {"detail": "full", "bins": 8, "histogram": True, "region": LEFT}
    async with Client(live_stats_server(art, tmp_path)) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
        results = [
            await client.call_tool("image_stats", {"path": photo, **arguments})
            for arguments in ({}, {"detail": "compact"}, everything)
        ]

    validator = jsonschema.Draft202012Validator(tool.output_schema)
    for result in results:
        assert not result.is_error, result.content
        assert not list(validator.iter_errors(result.structured_content))
    channel = tool.output_schema["$defs"]["ChannelStats"]
    for optional in ("mean", "std", "min", "max", "mode", "histogram", "bins"):
        assert optional not in channel.get("required", [])


async def test_live_image_stats_unknown_detail_is_out_of_range_before_asking_art(art, tmp_path):
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"path": str(tmp_path / "a.ARW"), "detail": "huge"})
        several = await client.call_tool("image_stats", {"paths": [str(tmp_path / "a.ARW")], "detail": "huge"})

    for refused in (result, several):
        assert refused.is_error and "out_of_range:" in refused.content[0].text
        assert "detail must be compact, standard or full" in refused.content[0].text
    assert not requests(art, "preview")


@pytest.mark.parametrize(
    "arguments, words",
    [
        (lambda photo: {}, "path or paths"),
        (lambda photo: {"path": photo, "paths": [photo]}, "not both"),
        (lambda photo: {"paths": []}, "paths is empty"),
        (lambda photo: {"paths": [photo] * 51}, "51 entries"),
        (lambda photo: {"paths": [photo], "max_size": 0}, "max_size"),
        (lambda photo: {"paths": [photo], "bins": 7}, "8, 16, 32 or 64"),
        (lambda photo: {"paths": [photo], "region": {"x": 0.6, "y": 0, "w": 0.5, "h": 0.5}}, "fractions"),
    ],
)
async def test_live_image_stats_refuses_a_bad_call_before_asking_art(art, tmp_path, arguments, words):
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", arguments(str(tmp_path / "a.ARW")))

    assert result.is_error and "out_of_range:" in result.content[0].text and words in result.content[0].text
    assert not requests(art, "preview")


async def test_live_image_stats_of_several_images_asks_art_for_each_in_order_and_is_compact(art, tmp_path, roll):
    previews_of_the_roll(art, tmp_path, roll)
    paths = [str(f) for f in roll]
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"paths": paths, "max_size": 800})

    assert not result.is_error, result.content
    data = result.structured_content
    assert set(data) == {"items", "failed"} and data["failed"] == 0
    assert [item["path"] for item in data["items"]] == paths
    for item in data["items"]:
        assert set(item) == {"path", "stats"} and (item["stats"]["width"], item["stats"]["height"]) == (10, 10)
    check_roll_compact(data["items"])
    asked = requests(art, "preview")
    assert len(asked) == 3
    assert all("--scale" in req for req in asked)
    assert "null" not in result.content[0].text and json.loads(result.content[0].text) == data
    assert not list((tmp_path / "previews").glob("*.png"))


@pytest.mark.parametrize("detail, keys", [("standard", STANDARD_KEYS), ("full", FULL_KEYS)])
async def test_live_image_stats_of_several_images_keeps_a_detail_the_caller_gives(art, tmp_path, roll, detail, keys):
    previews_of_the_roll(art, tmp_path, roll)
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll], "detail": detail})

    assert not result.is_error, result.content
    for item in result.structured_content["items"]:
        for channel in CHANNELS:
            assert set(item["stats"][channel]) == keys


async def test_live_image_stats_of_several_images_gives_each_the_same_options(art, tmp_path, roll):
    previews_of_the_roll(art, tmp_path, roll)
    arguments = {"detail": "standard", "bins": 8, "histogram": True, "region": {"x": 0, "y": 0, "w": 0.5, "h": 1}}
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll], **arguments})

    assert not result.is_error, result.content
    items = result.structured_content["items"]
    for item in items:
        assert item["stats"]["region"] == {"x": 0, "y": 0, "w": 5, "h": 10}
        assert len(item["stats"]["r"]["bins"]) == 8 and len(item["stats"]["lum"]["histogram"]) == 256
    assert items[0]["stats"]["r"]["mean"] == 100
    assert items[1]["stats"]["r"]["clipped_low"] == 0.1 and items[2]["stats"]["r"]["clipped_high"] == 0.1


async def test_live_image_stats_one_image_that_fails_is_its_own_error_and_the_others_come_back(art, tmp_path, roll):
    previews_of_the_roll(art, tmp_path, roll)
    unopened = str(tmp_path / "roll" / "FILM_9.ARW")
    paths = [str(roll[0]), unopened, str(roll[2])]
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"paths": paths})

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["failed"] == 1 and [item["path"] for item in data["items"]] == paths
    first, missing, third = data["items"]
    assert set(first) == {"path", "stats"} and set(third) == {"path", "stats"}
    assert set(missing) == {"path", "error"} and missing["error"].startswith("not_open:")
    assert first["stats"]["r"]["percentiles"]["50"] == 100 and third["stats"]["r"]["clipped_high"] == 0.05
    assert len(requests(art, "preview")) == 2  # the open ones were previewed; the unopened one failed first


async def test_live_image_stats_a_preview_that_is_not_an_image_is_that_images_bad_reply(art, tmp_path, roll):
    editor = previews_of_the_roll(art, tmp_path, roll)
    good = art.verbs["preview"]
    art.verbs["preview"] = lambda args, t: (
        write_preview(b"not a png", width=1, height=1)(args, t)
        if editor._active()["path"] == str(roll[1])
        else good(args, t)
    )
    async with Client(live_stats_server(art, tmp_path)) as client:
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll]})

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["failed"] == 1 and data["items"][1]["error"].startswith("bad_reply:")
    assert "stats" in data["items"][0] and "stats" in data["items"][2]
    assert not list((tmp_path / "previews").glob("*.png"))


async def test_live_image_stats_of_several_images_without_art_fails_the_call(roll):
    async with Client(build_live(FakeGuiBackend(running=False))) as client:
        result = await client.call_tool("image_stats", {"paths": [str(f) for f in roll]})

    assert result.is_error and "art_not_running:" in result.content[0].text


async def test_live_image_stats_documents_detail_and_paths(art):
    async with Client(build_live(art)) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["image_stats"]
    properties = tool.input_schema["properties"]
    assert {"path", "paths", "detail"} <= set(properties)
    assert not tool.input_schema.get("required")
    assert json.dumps(properties["detail"]).count("compact") == 1 and '"full"' in json.dumps(properties["detail"])
    for needle in ('"compact"', '"standard"', '"full"', "`detail`", "`paths`", "`items`", "request order", "default"):
        assert needle in tool.description


# -- a luminance band --------------------------------------------------------------
# `lamps` (grey, so lum = value): 20 pixels at 255, 80 at 200, 90 at 20, 10 at 0.


def test_a_band_below_the_lamps_leaves_them_out_of_every_statistic(lamps):
    stats = image_stats(lamps, histogram=True, detail="full", lum_max=254)
    # by hand: (80 * 200 + 90 * 20) / 180 pixels, nothing at 255, 10 of 180 at 0
    assert stats.r.mean == 98.89 and stats.r.clipped_high == 0 and stats.r.clipped_low == 0.055556
    assert stats.r.max == 200 and sum(stats.r.histogram) == 180 and sum(stats.lum.histogram) == 180
    assert stats.in_band == 0.9
    assert (stats.width, stats.height) == (20, 10) and stats.region is None


def test_a_band_above_the_blacks_leaves_them_out(lamps):
    stats = image_stats(lamps, lum_min=1)
    assert stats.r.clipped_low == 0 and stats.r.clipped_high == 0.105263  # 20 of 190
    assert stats.in_band == 0.95


def test_a_band_with_both_limits_measures_only_the_values_between_them(lamps):
    stats = image_stats(lamps, lum_min=100, lum_max=254, detail="full")
    assert (stats.r.mean, stats.r.std, stats.r.min, stats.r.max) == (200, 0, 200, 200)
    assert stats.lum.percentiles == {"0.1": 200, "1": 200, "5": 200, "50": 200, "95": 200, "99": 200, "99.9": 200}
    assert stats.in_band == 0.4


@pytest.mark.parametrize("value, pixels", [(200, 80), (20, 90), (255, 20)])
def test_the_limits_of_a_band_are_inclusive(lamps, value, pixels):
    stats = image_stats(lamps, lum_min=value, lum_max=value)
    assert stats.in_band == pixels / 200 and stats.r.percentiles["50"] == value


def test_a_band_is_cut_from_the_region_and_in_band_counts_that_part(lamps):
    stats = image_stats(lamps, region=Region(**LEFT), lum_max=254, detail="full")
    assert stats.region.model_dump() == LEFT_PIXELS
    assert stats.r.mean == 200 and stats.r.clipped_high == 0
    assert stats.in_band == 0.8  # 80 of the 100 pixels of the left half


def test_no_band_leaves_in_band_out(lamps):
    assert "in_band" not in image_stats(lamps).model_dump()
    assert image_stats(lamps, lum_max=255).in_band == 1.0  # a band that holds everything still says so


def test_a_band_with_too_few_pixels_is_too_small(lamps):
    with pytest.raises(RegionTooSmall, match="band.*at least 16 pixels"):
        image_stats(lamps, lum_min=21, lum_max=199)  # nothing is there
    with pytest.raises(RegionTooSmall, match="at least 16 pixels"):
        image_stats(lamps, lum_max=0)  # 10 pixels


@pytest.mark.parametrize(
    "lum_min, lum_max", [(None, None), (0, 255), (255, 255), (0, 0), (10, 10), (None, 100), (5, None)]
)
def test_check_stats_band_accepts_a_band_inside_0_to_255(lum_min, lum_max):
    check_stats_band(lum_min, lum_max, lambda code, why: AssertionError(why))


@pytest.mark.parametrize(
    "lum_min, lum_max, why",
    [(-1, None, "0 to 255"), (None, 256, "0 to 255"), (300, None, "0 to 255"), (200, 100, "lum_min is above lum_max")],
)
def test_check_stats_band_rejects_anything_else(lum_min, lum_max, why):
    with pytest.raises(ValueError, match=why) as caught:
        check_stats_band(lum_min, lum_max, lambda code, message: ValueError(f"{code}: {message}"))
    assert str(caught.value).startswith("out_of_range:")


async def test_render_image_stats_with_a_band_leaves_the_lamps_out(render, image, lamps):
    server, backend = render
    backend.png_source = lamps
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        before = len(backend.calls_for("preview"))
        result = await client.call_tool("image_stats", {"path": str(image), "lum_max": 254, "detail": "full"})
        assert len(backend.calls_for("preview")) == before + 1  # one render, the band is cut from it
    assert not result.is_error, result.content
    stats = result.structured_content
    assert stats["r"]["clipped_high"] == 0 and stats["r"]["mean"] == 98.89 and stats["in_band"] == 0.9


async def test_render_image_stats_many_images_share_the_band(render, image, lamps):
    server, backend = render
    backend.png_source = lamps
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("image_stats", {"paths": [str(image)], "lum_min": 100, "lum_max": 254})
    assert not result.is_error, result.content
    [item] = result.structured_content["items"]
    assert item["stats"]["in_band"] == 0.4 and item["stats"]["r"]["clipped_high"] == 0


@pytest.mark.parametrize("arguments", [{"lum_min": -1}, {"lum_max": 256}, {"lum_min": 200, "lum_max": 100}])
async def test_render_image_stats_bad_band_is_out_of_range_before_rendering(render, image, arguments):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        before = len(backend.calls_for("preview"))
        result = await client.call_tool("image_stats", {"path": str(image), **arguments})
        assert len(backend.calls_for("preview")) == before
    assert result.is_error and "out_of_range:" in result.content[0].text


async def test_render_image_stats_an_empty_band_is_out_of_range(render, image, lamps, tmp_path):
    server, backend = render
    backend.png_source = lamps
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("image_stats", {"path": str(image), "lum_min": 21, "lum_max": 199})
    assert result.is_error and "out_of_range:" in result.content[0].text and "band" in result.content[0].text
    assert not list((tmp_path / "previews").glob("stats-*"))


async def test_live_image_stats_with_a_band_leaves_the_lamps_out(art, tmp_path, lamps):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["preview"] = write_preview(lamps.read_bytes(), width=20, height=10)
    async with Client(build_live(art, previews=PreviewFolder(tmp_path / "p"))) as client:
        result = await client.call_tool(
            "image_stats", {"path": photo, "lum_max": 254, "detail": "full"}
        )
        bad = await client.call_tool("image_stats", {"path": photo, "lum_min": 256})
    assert not result.is_error, result.content
    assert result.structured_content["r"]["clipped_high"] == 0 and result.structured_content["in_band"] == 0.9
    assert bad.is_error and "out_of_range:" in bad.content[0].text
    assert len(requests(art, "preview")) == 1  # the bad band was refused before asking ART


def test_the_image_stats_doc_explains_the_band():
    assert "lum_min" in IMAGE_STATS_DOC and "lum_max" in IMAGE_STATS_DOC and "in_band" in IMAGE_STATS_DOC


def check_histogram_chart(result):
    """Known channel peaks must appear at their encoded-value positions."""
    [block] = [c for c in result.content if c.type == "image"]
    assert block.mime_type == "image/png"
    with Image.open(io.BytesIO(base64.b64decode(block.data))) as chart:
        assert chart.format == "PNG"
        # Peaks for (100,150,200), not three identical luminance distributions.
        for channel, value in enumerate((100, 150, 200)):
            x = 70 + round(value / 255 * 744)
            pixel = chart.getpixel((x, 126))
            assert pixel[channel] > max(pixel[i] for i in range(3) if i != channel)
        x = 70 + round(143 / 255 * 744)
        assert min(chart.getpixel((x, 348))) > 200


async def test_render_histogram_chart_preserves_stats_without_an_extra_render(render, image, known_png):
    server, backend = render
    backend.png_source = known_png
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        results = []
        for histogram in (False, True):
            before = len(backend.calls_for("preview"))
            result = await client.call_tool(
                "image_stats", {"path": str(image), "histogram_image": True, "histogram": histogram}
            )
            assert not result.is_error, result.content
            assert len(backend.calls_for("preview")) == before + 1
            check_known_stats(result.structured_content, histogram)
            check_histogram_chart(result)
            results.append(result)
        assert results[0].content[1].data == results[1].content[1].data


async def test_live_histogram_chart_uses_the_same_measured_preview(art, tmp_path, known_png):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["preview"] = write_preview(known_png.read_bytes(), width=10, height=10)
    async with Client(build_live(art)) as client:
        result = await client.call_tool("image_stats", {"path": photo, "histogram_image": True})
    assert not result.is_error, result.content
    check_known_stats(result.structured_content, False)
    check_histogram_chart(result)
    assert len(requests(art, "preview")) == 1


async def test_histogram_chart_batch_skips_errors_and_obeys_region_and_band(render, image, lamps):
    server, backend = render
    backend.png_source = lamps
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "image_stats",
            {
                "paths": [str(image), str(image) + ".missing"],
                "histogram_image": True,
                "histogram": True,
                "region": LEFT,
                "lum_min": 100,
                "lum_max": 220,
            },
        )
    assert not result.is_error, result.content
    assert result.structured_content["failed"] == 1
    stats = result.structured_content["items"][0]["stats"]
    assert stats["r"]["histogram"][200] == 80
    assert sum(stats["r"]["histogram"]) == 80
    [block] = [c for c in result.content if c.type == "image"]
    with Image.open(io.BytesIO(base64.b64decode(block.data))) as chart:
        # A monochromatic selection makes RGB peaks coincide; blue is drawn last.
        x = 70 + round(200 / 255 * 744)
        assert chart.getpixel((x, 126))[2] > 200
        # Its luma must also peak at 200, not at the unfiltered lamp value 255.
        assert min(chart.getpixel((x, 348))) > 200


# -- a size per spot -------------------------------------------------------------


def test_plan_runs_group_spots_by_size_in_order_of_first_appearance():
    assert plan_runs([8, 32, 8, 32, 8]) == [(8, [0, 2, 4]), (32, [1, 3])]
    assert plan_runs([32] * 17) == [(32, list(range(16))), (32, [16])]
    assert plan_runs([]) == []


def test_check_spots_checks_each_spots_own_size():
    with pytest.raises(RuntimeError, match="spot 2: size must be 2 to 256, not 300"):
        check_spots([(1, 1), (2, 2)], 32, "working", None, spot_error, sizes=[None, 300])
    check_spots([(1, 1), (2, 2)], 32, "working", None, spot_error, sizes=[None, 256])


async def test_render_sample_spots_one_run_per_size_and_results_in_request_order(render, image):
    server, backend = render
    spots = [
        {"x": 10, "y": 1}, {"x": 20, "y": 2, "size": 8}, {"x": 30, "y": 3, "size": 64}, {"x": 40, "y": 4, "size": 8}
    ]
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": spots, "size": 16})

    assert not result.is_error, result.content
    runs = backend.calls_for("sample-spots")
    assert sorted((r[0], tuple(r[2:-2])) for r in runs) == [
        ("16", ("10", "1")), ("64", ("30", "3")), ("8", ("20", "2", "40", "4"))
    ]  # fmt: skip
    got = result.structured_content
    assert got["size"] == 16
    assert [(s["x"], s["size"], s["avg"][2]) for s in got["spots"]] == [
        (10, 16, 16), (20, 8, 8), (30, 64, 64), (40, 8, 8)
    ]  # fmt: skip


async def test_render_sample_spots_a_spots_size_out_of_range_is_refused(render, image):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "sample_spots", {"path": str(image), "spots": [{"x": 1, "y": 1}, {"x": 2, "y": 2, "size": 1}]}
        )

    assert result.is_error and "out_of_range" in result.content[0].text and "spot 2" in result.content[0].text
    assert not backend.calls_for("sample-spots")  # nothing was sampled


async def test_live_sample_spots_one_request_per_size_and_results_in_request_order(art, tmp_path):
    photo = str(tmp_path / "a.ARW")
    FakeEditor(art).add(photo, EDITOR_PROFILE)
    art.verbs["sample-spots"] = echo_spots
    spots = [{"x": 1, "y": 1}, {"x": 2, "y": 2, "size": 100}, {"x": 3, "y": 3}]

    async with Client(build_live(art)) as client:
        result = await client.call_tool("sample_spots", {"path": photo, "spots": spots, "size": 8})

    assert not result.is_error, result.content
    asked = [_parse_spot_cmd(req) for req in requests(art, "sample-spots")]
    assert [(size, pts) for size, _, pts in asked] == [(8, [(1, 1), (3, 3)]), (100, [(2, 2)])]
    assert [(s["x"], s["size"], s["avg"][2]) for s in result.structured_content["spots"]] == [
        (1, 8, 8), (2, 100, 100), (3, 8, 8)
    ]  # fmt: skip
