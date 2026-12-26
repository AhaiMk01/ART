"""inspect_images on the Render server: many images in one call via ART get-metadata."""

import json

import pytest
from fake_backend import FakeArtBackend
from mcp.client.client import Client

from art_mcp.backend import BackendCommandError
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server as build_render_server

pytestmark = pytest.mark.anyio

# A negative photographed on a light table: the Sony records no aperture for a manual lens.
SCAN = {
    "Make": "SONY", "Model": "ILCE-7M3", "ISO": 100, "FNumber": 0, "ExposureTime": 0.625,
    "ImageWidth": 6048, "ImageHeight": 4024, "Software": "v1",
}  # fmt: skip
SHUTTERS = (0.625, 0.5, 0.8)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def roll(tmp_path):
    """Three frames, each with its own scan shutter."""
    folder = tmp_path / "roll"
    folder.mkdir()
    frames = []
    for i, shutter in enumerate(SHUTTERS, start=1):
        frame = folder / f"FILM_{i}.ARW"
        frame.write_bytes(b"raw")
        frame.with_name(frame.name + ".exif.json").write_text(json.dumps({**SCAN, "ExposureTime": shutter}))
        frames.append(frame)
    return frames


def paths(frames):
    return [str(f) for f in frames]


# -- Render ------------------------------------------------------------------


def render_server(tmp_path, *, backend=None):
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    return build_render_server(backend or FakeArtBackend(), config, PreviewFolder(tmp_path / "previews"))


async def open_all(client, frames):
    for frame in frames:
        opened = await client.call_tool("open_image", {"path": str(frame)})
        assert not opened.is_error, opened.content


async def test_render_reads_every_open_frame_via_get_metadata(tmp_path, roll):
    backend = FakeArtBackend()
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll)
        backend.reset_calls()
        result = await client.call_tool("inspect_images", {"paths": paths(roll)})

    assert not result.is_error, result.content
    data = result.structured_content
    assert [i["path"] for i in data["items"]] == paths(roll)
    assert [i["metadata"]["shutter_seconds"] for i in data["items"]] == list(SHUTTERS)
    assert all(i["error"] is None for i in data["items"]) and data["failed"] == 0
    assert (data["items"][0]["metadata"]["iso"], data["items"][0]["metadata"]["aperture"]) == (100, None)
    assert len(backend.calls_for("get-metadata")) == 3


async def test_render_returns_the_requested_tags_per_frame(tmp_path, roll):
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool("inspect_images", {"paths": paths(roll), "tags": ["Software"]})

    assert [i["metadata"]["tags"] for i in result.structured_content["items"]] == [{"Software": "v1"}] * 3


async def test_render_a_frame_that_is_not_open_is_its_own_error(tmp_path, roll):
    backend = FakeArtBackend()
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll[:1] + roll[2:])
        backend.reset_calls()
        result = await client.call_tool("inspect_images", {"paths": paths(roll)})

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["failed"] == 1
    assert data["items"][1]["metadata"] is None and data["items"][1]["error"].startswith("not_open:")
    assert [i["metadata"]["shutter_seconds"] for i in (data["items"][0], data["items"][2])] == [0.625, 0.8]
    assert [args[0] for args in backend.calls_for("open")] == [str(roll[0]), str(roll[2])]


async def test_render_a_frame_that_cannot_read_metadata_is_its_own_error(tmp_path, roll):
    roll[1].with_name(roll[1].name + ".exif.json").unlink()
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool("inspect_images", {"paths": paths(roll)})

    assert not result.is_error, result.content
    items = result.structured_content["items"]
    assert items[1]["metadata"] is None and items[1]["error"].startswith("metadata_failed:")
    assert items[0]["metadata"]["shutter_seconds"] == 0.625 and items[2]["metadata"]["shutter_seconds"] == 0.8
    assert result.structured_content["failed"] == 1


async def test_render_a_path_given_twice_is_answered_twice_with_one_read(tmp_path, roll):
    backend = FakeArtBackend()
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll[:1])
        backend.reset_calls()
        result = await client.call_tool("inspect_images", {"paths": paths(roll[:1] * 2)})

    items = result.structured_content["items"]
    assert [i["metadata"]["shutter_seconds"] for i in items] == [0.625, 0.625]
    assert len(backend.calls_for("get-metadata")) == 1


async def test_render_frame_size_is_null_unless_asked(tmp_path, roll):
    backend = FakeArtBackend()
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll)
        backend.reset_calls()
        result = await client.call_tool("inspect_images", {"paths": paths(roll)})

    for item in result.structured_content["items"]:
        assert item["metadata"]["frame_width"] is None and item["metadata"]["frame_height"] is None
        assert (item["metadata"]["width"], item["metadata"]["height"]) == (6048, 4024)
    # Working profile is applied once per image for get-info (not a second time for frame probing).
    assert len(backend.calls_for("apply")) == 3
    assert len(backend.calls_for("get-info")) == 3


async def test_render_frame_true_measures_each_frame(tmp_path, roll):
    seen = []

    async def on_progress(progress, total, message):
        seen.append((progress, total))

    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll)
        result = await client.call_tool(
            "inspect_images", {"paths": paths(roll), "frame": True}, progress_callback=on_progress
        )

    assert not result.is_error, result.content
    for item in result.structured_content["items"]:
        assert (item["metadata"]["frame_width"], item["metadata"]["frame_height"]) == (6000, 4000)
        assert (item["metadata"]["width"], item["metadata"]["height"]) == (6048, 4024)  # what the file records
    assert sorted(seen) == [(1, 3), (2, 3), (3, 3)]


async def test_render_frame_true_probes_only_frames_that_have_metadata(tmp_path, roll):
    backend = FakeArtBackend()
    roll[1].with_name(roll[1].name + ".exif.json").unlink()
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll)
        backend.reset_calls()
        backend.applied.clear()  # opening loads each frame's profile; only the probes count
        result = await client.call_tool("inspect_images", {"paths": paths(roll), "frame": True})

    items = result.structured_content["items"]
    assert items[1]["metadata"] is None and items[0]["metadata"]["frame_width"] == 6000
    applied_images = {img for img, _ in backend.applied if img}
    assert str(roll[1]) not in applied_images
    assert {str(roll[0]), str(roll[2])} <= applied_images


async def test_render_frame_stays_null_when_get_info_cannot_measure_it(tmp_path, roll):
    backend = FakeArtBackend()
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll)
        backend.fail_verbs["get-info"] = BackendCommandError("get-info", "boom")
        result = await client.call_tool("inspect_images", {"paths": paths(roll), "frame": True})

    assert not result.is_error, result.content
    for item in result.structured_content["items"]:
        assert item["error"] is None and item["metadata"]["shutter_seconds"] in SHUTTERS
        assert item["metadata"]["frame_width"] is None and item["metadata"]["frame_height"] is None


@pytest.mark.parametrize("many", [0, 101])
async def test_render_the_list_must_hold_1_to_100_paths(tmp_path, roll, many):
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll[:1])
        result = await client.call_tool("inspect_images", {"paths": paths(roll[:1]) * many})

    assert result.is_error and "out_of_range" in result.content[0].text


async def test_render_100_paths_are_accepted(tmp_path, roll):
    async with Client(render_server(tmp_path)) as client:
        await open_all(client, roll[:1])
        result = await client.call_tool("inspect_images", {"paths": paths(roll[:1]) * 100})

    assert not result.is_error, result.content
    assert len(result.structured_content["items"]) == 100


@pytest.mark.parametrize(
    "bad_tag",
    ["-overwrite_original", "Software*", "EXIF:?", "XMP:Software", "IPTC:Artist", "Xmp.xmp.Software"],
)
async def test_render_a_bad_tag_name_fails_the_call_even_when_no_frame_is_open(tmp_path, roll, bad_tag):
    async with Client(render_server(tmp_path)) as client:
        result = await client.call_tool("inspect_images", {"paths": paths(roll), "tags": [bad_tag]})

    assert result.is_error and "invalid_tag" in result.content[0].text


async def test_render_without_get_metadata_is_metadata_unavailable(tmp_path, roll):
    backend = FakeArtBackend()
    backend.metadata_unsupported = True
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll)
        result = await client.call_tool("inspect_images", {"paths": paths(roll)})

    assert result.is_error and "metadata_unavailable" in result.content[0].text


# -- whose exposure these are ------------------------------------------------


@pytest.mark.parametrize("tool", ["inspect_image", "inspect_images"])
async def test_render_server_says_the_values_are_the_digitising_cameras(tmp_path, tool):
    async with Client(render_server(tmp_path)) as client:
        listed = {t.name: t for t in (await client.list_tools()).tools}

    description = " ".join(listed[tool].description.split())
    assert "digitising camera" in description and "not the original's own exposure" in description
    assert "manual lens" in description


async def test_inspect_image_and_images_surface_embedded_icc_and_resolved_input_trc(tmp_path, roll):
    backend = FakeArtBackend()
    backend.embedded_icc = True
    backend.resolved_input_trc = "embedded_icc"
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll[:2])
        single = await client.call_tool("inspect_image", {"path": str(roll[0])})
        batch = await client.call_tool("inspect_images", {"paths": paths(roll[:2])})

    assert not single.is_error, single.content
    assert single.structured_content["embedded_icc"] is True
    assert single.structured_content["resolved_input_trc"] == "embedded_icc"
    assert not batch.is_error, batch.content
    for item in batch.structured_content["items"]:
        assert item["metadata"]["embedded_icc"] is True
        assert item["metadata"]["resolved_input_trc"] == "embedded_icc"


async def test_inspect_image_and_images_reflect_in_memory_working_profile_edits(tmp_path, roll):
    profile_with_cm = (
        "[Version]\nAppVersion=9.9.9\nVersion=1047\n\n"
        "[Color Management]\nInputProfile=(cameraICC)\nWorkingProfile=Rec2020\n"
    )
    backend = FakeArtBackend(default_profile=profile_with_cm)

    def dynamic_get_info(verb, args, handle):
        if verb != "get-info":
            return None
        inp = handle.params.get("Color Management", {}).get("InputProfile", "(cameraICC)")
        trc = "none" if inp == "(none)" else "srgb_fallback"
        return {
            "file": str(handle.image),
            "is_raw": False,
            "source_width": 6000,
            "source_height": 4000,
            "full_width": 6000,
            "full_height": 4000,
            "make": "",
            "model": "",
            "lens": "",
            "iso": 0,
            "f_number": 0,
            "focal_length_mm": 0,
            "shutter_s": 0,
            "exposure_compensation": 0,
            "orientation": "",
            "embedded_icc": False,
            "resolved_input_trc": trc,
        }

    backend.on_call = dynamic_get_info
    async with Client(render_server(tmp_path, backend=backend)) as client:
        await open_all(client, roll[:2])
        before_single = await client.call_tool("inspect_image", {"path": str(roll[0]), "tags": ["Software"]})
        assert before_single.structured_content["resolved_input_trc"] == "srgb_fallback"

        # Edit InputProfile=(none) in memory on roll[0] only (never saved to disk).
        edited = await client.call_tool(
            "edit_profile",
            {
                "path": str(roll[0]),
                "raw_edits": [{"group": "Color Management", "key": "InputProfile", "value": "(none)"}],
            },
        )
        assert not edited.is_error, edited.content

        after_single = await client.call_tool("inspect_image", {"path": str(roll[0]), "tags": ["Software"]})
        after_batch = await client.call_tool("inspect_images", {"paths": paths(roll[:2]), "tags": ["Software"]})

    assert not after_single.is_error, after_single.content
    assert after_single.structured_content["resolved_input_trc"] == "none"
    # File EXIF metadata stays independent of working-profile edits.
    assert after_single.structured_content["make"] == "SONY"
    assert after_single.structured_content["shutter_seconds"] == 0.625
    assert after_single.structured_content["tags"] == {"Software": "v1"}

    assert not after_batch.is_error, after_batch.content
    items = after_batch.structured_content["items"]
    assert items[0]["metadata"]["resolved_input_trc"] == "none"
    assert items[1]["metadata"]["resolved_input_trc"] == "srgb_fallback"
    assert items[0]["metadata"]["tags"] == {"Software": "v1"}
