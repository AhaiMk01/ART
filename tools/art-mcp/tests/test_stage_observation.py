"""Staged observation of the film pipeline: sample_spots `stage` and image_stats
`stage` (ServerCore `sample-spots` and `stage-stats`), on the Render server,
against the fake libART backend. The real-engine checks are in
test_integration_stage_observation.py."""

import base64
import io
import json
from pathlib import Path

import pytest
from mcp.client.client import Client
from PIL import Image
from test_sampling import image, render  # noqa: F401

from art_mcp import keyfile
from art_mcp.sampling import (
    STAGE_UNITS,
    check_stage_stats,
    parse_spots_output,
    parse_stage_stats_output,
)

pytestmark = pytest.mark.anyio

SPOT = {"x": 10, "y": 20}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def error_text(result):
    assert result.is_error, result.structured_content
    return result.content[0].text


# -- sample_spots ---------------------------------------------------------------


@pytest.mark.parametrize("stage", ["converted"])
async def test_render_sample_spots_stage_sends_the_stage_as_the_token(render, image, stage):  # noqa: F811
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "sample_spots", {"path": str(image), "spots": [SPOT], "size": 8, "stage": stage}
        )

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["stage"] == stage and data["unit"] == STAGE_UNITS[stage]
    [args] = backend.calls_for("sample-spots")
    assert args == ("8", "working", "10", "20", "--stage", stage)


async def test_render_sample_spots_default_stage_is_source(render, image):  # noqa: F811
    server, _ = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": [SPOT]})
    assert result.structured_content["stage"] == "source"
    assert result.structured_content["unit"] == "linear_65535"


@pytest.mark.parametrize(
    ("arguments", "needle"),
    [
        ({"stage": "converted", "space": "input"}, "space applies to stage source only"),
        ({"stage": "cineon"}, "stage must be one of source, converted"),
        ({"stage": "display"}, "stage must be one of source, converted"),
    ],
)
async def test_render_sample_spots_refuses_a_bad_stage_before_running(render, image, arguments, needle):  # noqa: F811
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        before = len(backend.calls_for("sample-spots"))
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": [SPOT], **arguments})
    assert "out_of_range:" in error_text(result) and needle in error_text(result)
    assert len(backend.calls_for("sample-spots")) == before


async def test_render_sample_spots_staged_runs_come_back_as_one_stage(render, image):  # noqa: F811
    server, backend = render
    spots = [{"x": n, "y": 5} for n in range(1, 21)]
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": spots, "stage": "converted"})
    assert not result.is_error, result.content
    assert result.structured_content["stage"] == "converted" and len(result.structured_content["spots"]) == 20
    assert len(backend.calls_for("sample-spots")) == 2


@pytest.mark.parametrize("mode", ["unsupported", "nostage"])
async def test_render_staged_sampling_on_an_older_build_is_unsupported(render, image, mode):  # noqa: F811
    server, backend = render
    backend.spots_mode = mode
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("sample_spots", {"path": str(image), "spots": [SPOT], "stage": "converted"})
    assert "unsupported:" in error_text(result) and "staged sampling" in error_text(result)


def test_parse_spots_output_labels_the_stage_and_unit():
    line = 'ART-SPOTS {"width":4,"height":3,"stage":"converted","unit":"linear_65535","spots":[]}'
    parsed = parse_spots_output(line, 8, "working", "converted")
    assert (parsed.stage, parsed.unit, parsed.space) == ("converted", "linear_65535", "working")
    assert parsed.film is None and parsed.w is None
    line = 'ART-SPOTS {"stage":"converted","film":"disabled","w":0.9,"width":4,"height":3,"spots":[]}'
    parsed = parse_spots_output(line, 8, "working", "converted")
    assert (parsed.film, parsed.w) == ("disabled", 0.9)
    assert parsed.model_dump()["film"] == "disabled"
    assert "film" not in parse_spots_output('ART-SPOTS {"width":4,"height":3,"spots":[]}', 8, "working").model_dump()
    with pytest.raises(ValueError, match="staged sampling"):
        parse_spots_output('ART-SPOTS {"width":4,"height":3,"spots":[]}', 8, "working", "converted")


# -- image_stats -----------------------------------------------------------------


def stage_line(stage="converted", bins=8):
    channels = []
    for c in range(3):
        hist = [0] * bins
        hist[c + 1] = 50
        channels.append(
            {
                "min": 1.0, "max": 2.0, "mean": 1.5, "p01": 1.0, "p50": 1.5, "p99": 2.0,
                "below": 0, "above": 0, "nonfinite": 0, "hist": hist,
            }
        )  # fmt: skip
    lo, hi = -6553.5, 131070.0
    return "ART-STAGESTATS " + json.dumps(
        {
            "stage": stage, "unit": STAGE_UNITS[stage], "width": 5, "height": 10,
            "source_width": 50, "source_height": 100, "range": [lo, hi], "channels": channels,
        }
    )  # fmt: skip


def test_parse_stage_stats_output_validates_the_line():
    parsed = parse_stage_stats_output("banner\n" + stage_line("converted"), "converted", 8)
    assert parsed.bins == 8 and parsed.range == [-6553.5, 131070.0] and len(parsed.channels) == 3
    assert parse_stage_stats_output("banner", "converted", 8) is None
    with pytest.raises(ValueError, match="unexpected"):
        parse_stage_stats_output(stage_line().replace("converted", "display"), "converted", 8)
    with pytest.raises(ValueError, match="malformed"):
        parse_stage_stats_output("ART-STAGESTATS {nope", "converted", 8)


async def stats(render, image, **arguments):  # noqa: F811
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        return await client.call_tool("image_stats", {"path": str(image), **arguments}), backend


@pytest.mark.parametrize("stage", ["converted"])
async def test_render_image_stats_stage_runs_stage_stats_with_bins_size_and_region(render, image, stage):  # noqa: F811
    result, backend = await stats(
        render, image, stage=stage, bins=64, max_size=500, region={"x": 0.25, "y": 0.5, "w": 0.5, "h": 0.25}
    )
    assert not result.is_error, result.content
    data = result.structured_content
    assert data["stage"] == stage and data["unit"] == STAGE_UNITS[stage]
    assert data["range"] == [-6553.5, 131070.0]
    assert (data["bins"], data["source_width"]) == (64, 6000)
    assert len(data["channels"]) == 3 and "hist" not in data["channels"][0]
    assert {"p01", "p50", "p99", "below", "above", "nonfinite"} <= set(data["channels"][0])
    [args] = backend.calls_for("stage-stats")
    asked, source = args[:-4], args[-4:]
    assert asked == ("--stage", stage, "--bins", "64", "--maxsize", "500", "--region", "0.25,0.5,0.75,0.75")
    assert source[:3] == ("--file", str(image), "--profile")
    assert "--preview" not in args


async def test_render_image_stats_stage_defaults_to_256_bins_and_histogram_returns_counts(render, image):  # noqa: F811
    result, backend = await stats(render, image, stage="converted", histogram=True)
    [args] = backend.calls_for("stage-stats")
    assert args[:4] == ("--stage", "converted", "--bins", "256")
    assert all(len(c["hist"]) == 256 for c in result.structured_content["channels"])


async def test_render_image_stats_stage_histogram_image_is_a_png_chart(render, image):  # noqa: F811
    result, _ = await stats(render, image, stage="converted", bins=64, histogram_image=True)
    assert not result.is_error, result.content
    [chart] = [c for c in result.content if c.type == "image"]
    assert chart.mime_type == "image/png"
    png = Image.open(io.BytesIO(base64.b64decode(chart.data)))
    assert png.size == (840, 400)
    # The 0 / 65535 marks are drawn as vertical lines in the mark colour.
    row = [x for x in range(png.width) if png.getpixel((x, 160)) == (240, 200, 80)]
    assert len(row) == 2


async def test_render_image_stats_display_stage_is_unchanged(render, image, tmp_path):  # noqa: F811
    server, backend = render
    source = tmp_path / "x.png"
    Image.new("RGB", (4, 4), (10, 20, 30)).save(source)
    backend.png_source = source
    plain, _ = await stats(render, image)
    explicit, _ = await stats(render, image, stage="display")
    assert not plain.is_error, plain.content
    assert plain.structured_content == explicit.structured_content
    assert "stage" not in plain.structured_content and plain.structured_content["r"]["percentiles"]


@pytest.mark.parametrize(
    ("arguments", "needle"),
    [
        ({"stage": "converted", "detail": "full"}, "detail apply to stage display only"),
        ({"stage": "converted", "lum_min": 3}, "lum_min apply to stage display only"),
        ({"stage": "converted", "lum_max": 3, "lum_min": 1}, "lum_min, lum_max apply"),
        ({"stage": "converted", "bins": 1}, "bins for stage converted must be 2 to 1024"),
        ({"stage": "converted", "bins": 2000}, "bins for stage converted must be 2 to 1024"),
        ({"stage": "cineon"}, "stage must be one of display, converted"),
        ({"stage": "linear"}, "stage must be one of display, converted"),
        ({"stage": "display", "bins": 100}, "bins must be 8, 16, 32 or 64"),
    ],
)
async def test_render_image_stats_refuses_bad_combinations_before_running(render, image, arguments, needle):  # noqa: F811
    result, backend = await stats(render, image, **arguments)
    assert "out_of_range:" in error_text(result) and needle in error_text(result)
    assert not backend.calls_for("stage-stats")


async def test_render_image_stats_stage_allows_big_bins_and_full_size(render, image):  # noqa: F811
    result, backend = await stats(render, image, stage="converted", bins=1024, max_size=0)
    assert not result.is_error, result.content
    [args] = backend.calls_for("stage-stats")
    assert args[:-4] == ("--stage", "converted", "--bins", "1024", "--maxsize", "0")


async def test_stage_stats_are_taken_from_the_file_without_opening_it(render, image):  # noqa: F811
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool("edit_profile", {"path": str(image), "adjustments": {"exposure": {"black": 0.1}}})
        read = []

        def on_call(verb, args, handle):
            if verb == "stage-stats":
                read.append(keyfile.loads(Path(args[args.index("--profile") + 1]).read_text(encoding="utf-8")))

        backend.on_call = on_call
        backend.reset_calls()
        result = await client.call_tool("image_stats", {"path": str(image), "stage": "converted"})
    assert not result.is_error, result.content
    assert not backend.calls_for("open") and not backend.calls_for("apply")
    # The working profile, unsaved edits and all, in a file that is gone afterwards.
    assert float(read[0]["Exposure"]["Black"]) == 0.1
    [args] = backend.calls_for("stage-stats")
    assert not Path(args[-1]).exists()


async def test_an_art_without_stats_of_a_file_opens_the_image(render, image):  # noqa: F811
    server, backend = render
    backend.stage_stats_file = False
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        backend.reset_calls()
        result = await client.call_tool("image_stats", {"path": str(image), "stage": "converted"})
    assert not result.is_error, result.content
    assert backend.calls_for("open") == [(str(image),)] and len(backend.calls_for("apply")) == 1
    assert backend.calls_for("stage-stats") == [("--stage", "converted", "--bins", "256", "--maxsize", "1024")]


async def test_render_image_stats_several_paths_with_a_stage(render, image, tmp_path):  # noqa: F811
    other = tmp_path / "photos" / "IMG_2.ARW"
    other.write_bytes(b"raw")
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool("open_image", {"path": str(other)})
        result = await client.call_tool(
            "image_stats", {"paths": [str(image), str(other)], "stage": "converted", "bins": 16}
        )
    assert not result.is_error, result.content
    items = result.structured_content["items"]
    assert [i["path"] for i in items] == [str(image), str(other)]
    assert all(i["stats"]["stage"] == "converted" and i["stats"]["bins"] == 16 for i in items)
    assert result.structured_content["failed"] == 0
    assert len(backend.calls_for("stage-stats")) == 2


async def test_render_image_stats_stage_on_an_older_build_is_unsupported(render, image):  # noqa: F811
    _, backend = render
    backend.spots_mode = "unsupported"
    result, _ = await stats(render, image, stage="converted")
    assert "unsupported:" in error_text(result) and "staged sampling" in error_text(result)


def test_check_stage_stats_lets_display_keep_its_arguments():
    check_stage_stats("display", 16, "full", 1, 2, lambda code, msg: ValueError(msg))


async def test_render_image_stats_stage_surfaces_clipping_and_headroom_diagnostics(render, image):  # noqa: F811
    _, backend = render
    backend.stage_stats_overrides = {
        "film": "namicolor",
        "any_above_one_frac": 0.045,
        "all_above_one_frac": 0.012,
        "pre_tone_any_above_one_frac": 0.08,
        "pre_tone_all_above_one_frac": 0.025,
        "channels": [
            {"negative_frac": 0.01, "above_one_frac": 0.04, "floor_hit_frac": 0.001},
            {"negative_frac": 0.0, "above_one_frac": 0.02, "floor_hit_frac": 0.0},
            {"negative_frac": 0.02, "above_one_frac": 0.01, "floor_hit_frac": 0.002},
        ],
    }
    result, _ = await stats(render, image, stage="converted", bins=32)

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["film"] == "namicolor"
    assert data["any_above_one_frac"] == 0.045
    assert data["all_above_one_frac"] == 0.012
    assert data["pre_tone_any_above_one_frac"] == 0.08
    assert data["pre_tone_all_above_one_frac"] == 0.025
    assert [c["negative_frac"] for c in data["channels"]] == [0.01, 0.0, 0.02]
    assert [c["above_one_frac"] for c in data["channels"]] == [0.04, 0.02, 0.01]
    assert [c["floor_hit_frac"] for c in data["channels"]] == [0.001, 0.0, 0.002]
