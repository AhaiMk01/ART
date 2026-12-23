"""Staged observation against the real engine (needs ART_DIR naming a build with
libART ``sample-spots --stage converted`` and ``stage-stats``): a small synthetic
film negative of uniform patches, read at the pre-inversion source, the
recovered linear working-space RGB and the 8-bit display, all through the
Render server.

Skipped without ART_DIR; skipped too when that build has no staged sampling.
"""

import os

import pytest
from mcp.client.client import Client
from PIL import Image

from art_mcp import artdir, keyfile
from art_mcp.backend import BackendUnsupported, LibArtBackend
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server

ART_DIR = artdir.find_art_dir(None, os.environ, None) if os.environ.get("ART_DIR") else None
LIBART = artdir.find_libart(ART_DIR) if ART_DIR else None

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(LIBART is None, reason="ART_DIR does not name an ART build with libART"),
]

PATCHES = [(32, 24, 16), (96, 48, 32), (128, 96, 48), (200, 160, 128)]
SIZE = 32  # one patch is SIZE x SIZE pixels


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def scan(tmp_path):
    path = tmp_path / "patches.png"
    image = Image.new("RGB", (SIZE * len(PATCHES), SIZE))
    for index, colour in enumerate(PATCHES):
        image.paste(colour, (index * SIZE, 0, (index + 1) * SIZE, SIZE))
    image.save(path)
    return path


@pytest.fixture
def server(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    backend = LibArtBackend.from_art_dir(ART_DIR)
    try:
        yield build_server(backend, config, PreviewFolder(tmp_path / "previews"))
    finally:
        backend.close()


async def opened(client, scan):
    result = await client.call_tool("open_image", {"path": str(scan)})
    assert not result.is_error, result.content
    edited = await client.call_tool(
        "edit_profile",
        {
            "path": str(scan),
            "adjustments": {
                "film_negative": {
                    "enabled": True, "color_space": "working", "cineon_reference_white": 1,
                    "namicolor_input_gain": 0.1, "namicolor_master_shift": -0.35,
                }
            },
        },
    )  # fmt: skip
    assert not edited.is_error, edited.content


def centres():
    return [{"x": index * SIZE + SIZE // 2, "y": SIZE // 2} for index in range(len(PATCHES))]


async def spots(client, scan, stage, **extra):
    result = await client.call_tool(
        "sample_spots", {"path": str(scan), "spots": centres(), "size": 8, "stage": stage, **extra}
    )
    if result.is_error and "unsupported" in result.content[0].text:
        pytest.skip(result.content[0].text)
    assert not result.is_error, result.content
    return result.structured_content


async def test_stages_are_labelled_and_differ(server, scan):
    async with Client(server) as client:
        await opened(client, scan)
        source = await spots(client, scan, "source")
        converted = await spots(client, scan, "converted")

    assert (source["stage"], source["unit"]) == ("source", "linear_65535")
    assert (converted["stage"], converted["unit"]) == ("converted", "linear_65535")
    # The stages are different data: the recovered light is not the negative's source.
    assert converted["spots"][0]["avg"] != source["spots"][0]["avg"]


async def test_the_cineon_stage_is_gone(server, scan):
    async with Client(server) as client:
        await opened(client, scan)
        result = await client.call_tool("sample_spots", {"path": str(scan), "spots": centres()[:1], "stage": "cineon"})
    assert result.is_error and "out_of_range:" in result.content[0].text


async def test_source_space_does_not_apply_to_a_staged_read(server, scan):
    async with Client(server) as client:
        await opened(client, scan)
        result = await client.call_tool(
            "sample_spots", {"path": str(scan), "spots": centres()[:1], "stage": "converted", "space": "input"}
        )
    assert result.is_error and "out_of_range:" in result.content[0].text


@pytest.mark.parametrize("stage", ["converted"])
@pytest.mark.parametrize("max_size", [0, 16])
async def test_stage_statistics_of_a_uniform_patch_equal_the_spot(server, scan, stage, max_size):
    # The first patch is a quarter of the frame, so the fractions 0.02 to 0.23 are inside it.
    region = {"x": 0.02, "y": 0.1, "w": 0.21, "h": 0.8}
    async with Client(server) as client:
        await opened(client, scan)
        spot = (await spots(client, scan, stage))["spots"][0]["avg"]
        result = await client.call_tool(
            "image_stats",
            {"path": str(scan), "stage": stage, "bins": 1024, "max_size": max_size, "region": region},
        )
    if result.is_error and "unsupported" in result.content[0].text:
        pytest.skip(result.content[0].text)
    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["stage"], data["bins"]) == (stage, 1024)
    assert data["unit"] == "linear_65535"
    lo, hi = data["range"]
    width = (hi - lo) / 1024
    assert (lo, hi) == (-6553.5, 131070.0)
    assert data["source_width"] == SIZE * len(PATCHES) and data["source_height"] == SIZE
    for channel, stats in enumerate(data["channels"]):
        assert stats["nonfinite"] == 0 and stats["below"] == 0 and stats["above"] == 0
        assert stats["p50"] == pytest.approx(spot[channel], abs=1.5 * width)
        assert stats["mean"] == pytest.approx(spot[channel], abs=0.01 * abs(spot[channel]) + 0.75)
        assert stats["min"] == pytest.approx(stats["max"], abs=0.01 * abs(spot[channel]) + 1.0)


async def test_stage_histogram_chart_and_counts(server, scan):
    async with Client(server) as client:
        await opened(client, scan)
        result = await client.call_tool(
            "image_stats",
            {"path": str(scan), "stage": "converted", "bins": 64, "histogram": True, "histogram_image": True},
        )
    if result.is_error and "unsupported" in result.content[0].text:
        pytest.skip(result.content[0].text)
    assert not result.is_error, result.content
    channels = result.structured_content["channels"]
    pixels = SIZE * len(PATCHES) * SIZE
    for stats in channels:
        assert len(stats["hist"]) == 64
        assert sum(stats["hist"]) == pytest.approx(pixels - stats["below"] - stats["above"], rel=0.01)
    assert any(c.type == "image" for c in result.content)


async def test_display_statistics_are_unchanged(server, scan):
    async with Client(server) as client:
        await opened(client, scan)
        plain = await client.call_tool("image_stats", {"path": str(scan)})
        display = await client.call_tool("image_stats", {"path": str(scan), "stage": "display"})
    assert not plain.is_error, plain.content
    assert plain.structured_content == display.structured_content
    assert "stage" not in plain.structured_content and "channels" not in plain.structured_content
    assert set(plain.structured_content) >= {"r", "g", "b", "lum", "width", "height"}


def test_libart_returns_the_documented_stage_payloads(tmp_path, scan):
    """The raw ServerCore/libART contract: sample-spots stage/unit and stage-stats."""
    profile = tmp_path / "p.arp"
    profile.write_text(keyfile.dumps({}))
    backend = LibArtBackend.from_art_dir(ART_DIR)
    try:
        with backend.session(scan) as eng:
            eng.run("open", str(scan))
            eng.run("apply", str(profile))
            try:
                spots_payload = eng.run("sample-spots", "8", "working", "16", "16", "--stage", "converted")
            except BackendUnsupported as e:
                pytest.skip(f"this ART has no staged sampling: {e}")
            assert (spots_payload["stage"], spots_payload["unit"]) == ("converted", "linear_65535")
            stats_payload = eng.run("stage-stats", "--stage", "converted", "--bins", "64", "--maxsize", "0")
            assert stats_payload["stage"] == "converted" and stats_payload["range"] == [-6553.5, 131070]
            assert len(stats_payload["channels"]) == 3 and len(stats_payload["channels"][0]["hist"]) == 64
            if not eng.run("get-version").get("stage_stats_file"):
                pytest.skip("this ART has no stage-stats --file")
            complete = tmp_path / "complete.arp"
            complete.write_text(eng.run("get-params")["params"], encoding="utf-8")
        with backend.session() as eng:
            one_go = eng.run("stage-stats", "--stage", "converted", "--bins", "64", "--maxsize", "0",
                             "--file", str(scan), "--profile", str(complete))  # fmt: skip
        assert one_go == stats_payload
    finally:
        backend.close()


@pytest.mark.parametrize("stage", ["converted"])
async def test_stage_preview_shows_the_measured_data(server, scan, stage):
    # Each patch's pixel in the stage view is its spot value as the view maps it.
    async with Client(server) as client:
        await opened(client, scan)
        spot = (await spots(client, scan, stage))["spots"]
        result = await client.call_tool("render_preview", {"path": str(scan), "stage": stage, "max_size": 128})
        if result.is_error and "unsupported" in result.content[0].text:
            pytest.skip(result.content[0].text)
        assert not result.is_error, result.content
        # The server removes its previews folder when it stops: read it now.
        with Image.open(result.structured_content["path"]) as view:
            size, pixels = view.size, view.convert("RGB")
    assert size == (SIZE * len(PATCHES), SIZE)
    for index, measured in enumerate(spot):
        pixel = pixels.getpixel((index * SIZE + SIZE // 2, SIZE // 2))
        for channel in range(3):
            v = measured["avg"][channel]
            linear = max(0.0, v / 65535)
            expected = 12.92 * linear if linear <= 0.0031308 else 1.055 * linear ** (1 / 2.4) - 0.055
            assert pixel[channel] == pytest.approx(255 * min(1.0, expected), abs=3)


async def test_stage_preview_refuses_marks_batches_and_unknown_stages(server, scan):
    async with Client(server) as client:
        await opened(client, scan)
        marked = await client.call_tool(
            "render_preview", {"path": str(scan), "stage": "converted", "marks": [{"x": 8, "y": 8}]}
        )
        batch = await client.call_tool("render_preview", {"paths": [str(scan)], "stage": "converted"})
        unknown = await client.call_tool("render_preview", {"path": str(scan), "stage": "source"})
    for result in (marked, batch, unknown):
        assert result.is_error and "out_of_range:" in result.content[0].text
