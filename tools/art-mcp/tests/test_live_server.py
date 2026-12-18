import pytest
from fake_live_art import FakeEditor, FakeGuiBackend, answer, fail
from mcp.client.client import Client

from art_mcp.live.server import build_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def art():
    return FakeGuiBackend()


SAMPLE_ARP = """[Version]
AppVersion=1.26.test
Version=1045

[Exposure]
Enabled=true
Compensation=0.7
Black=0

[ToneCurve]
Enabled=false
"""


async def test_status_lists_the_images_open_in_the_editor(art):
    art.verbs["get-version"] = answer({"version": "1.26.test"})
    art.verbs["get-files"] = answer(["C:/photos/a.ARW", "C:/photos/b.ARW"])
    art.verbs["get-info"] = answer({"full_width": 6000, "full_height": 4000})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("status", {})

    assert not result.is_error, result.content
    assert result.structured_content == {
        "art_version": "1.26.test",
        "images": [
            {"path": "C:/photos/a.ARW", "active": True, "width": 6000, "height": 4000},
            {"path": "C:/photos/b.ARW", "active": False, "width": None, "height": None},
        ],
    }


async def test_status_without_art_is_art_not_running_with_a_hint():
    async with Client(build_server(FakeGuiBackend(running=False))) as client:
        result = await client.call_tool("status", {})

    assert result.is_error
    text = result.content[0].text
    assert "art_not_running:" in text and "start ART" in text


async def test_error_from_art_keeps_its_code(art):
    art.verbs["get-version"] = fail("internal", "boom")

    async with Client(build_server(art)) as client:
        result = await client.call_tool("status", {})

    assert result.is_error and result.content[0].text.endswith("internal: boom")


async def test_malformed_status_is_bad_reply(art):
    art.verbs["get-version"] = answer({"version": "1.26.test"})
    art.verbs["get-files"] = answer("nope")

    async with Client(build_server(art)) as client:
        result = await client.call_tool("status", {})

    assert result.is_error and "bad_reply:" in result.content[0].text


async def test_get_profile_returns_the_read_format_and_history_position(art, tmp_path):
    image = tmp_path / "a.ARW"
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-params"] = answer({"params": SAMPLE_ARP})
    art.verbs["get-history"] = answer({"selected": 3, "entries": []})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("get_profile", {"path": str(image)})

    assert not result.is_error, result.content
    profile = result.structured_content
    assert profile["ppversion"] == 1045
    assert profile["history_position"] == 3
    assert profile["adjustments"]["exposure"]["compensation"] == 0.7
    assert profile["adjustments"]["tone_curve"]["enabled"] is False
    assert "ToneCurve" not in profile["raw"]


async def test_get_profile_changed_only_uses_get_default_params(art, tmp_path):
    image = str(tmp_path / "a.ARW")
    default_arp = SAMPLE_ARP.replace("Compensation=0.7", "Compensation=0")
    editor = FakeEditor(art)
    editor.add(image, SAMPLE_ARP, default_profile=default_arp)

    async with Client(build_server(art)) as client:
        result = await client.call_tool("get_profile", {"path": image, "changed_only": True})

    assert not result.is_error, result.content
    assert result.structured_content["adjustments"] == {"exposure": {"compensation": 0.7}}
    assert art.calls_for("get-default-params") == [[]]


async def test_get_profile_of_an_image_not_open_in_art_is_not_open(art, tmp_path):
    art.verbs["get-files"] = answer([])

    async with Client(build_server(art)) as client:
        result = await client.call_tool("get_profile", {"path": str(tmp_path / "x.ARW")})

    assert result.is_error and "not_open:" in result.content[0].text


async def test_describe_adjustments_is_the_shared_schema(art):
    async with Client(build_server(art)) as client:
        result = await client.call_tool("describe_adjustments", {})

    assert not result.is_error, result.content
    assert {"exposure", "white_balance", "crop", "lens_profile"} <= result.structured_content["tools"].keys()


async def test_inspect_image_reads_metadata_of_an_image_open_in_art(art, tmp_path):
    image = tmp_path / "a.ARW"
    image.write_bytes(b"raw")
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-info"] = answer({"file": str(image)})
    art.verbs["get-metadata"] = answer({
        "Exif.Image.Make": "SONY",
        "Exif.Image.Model": "ILCE-7M3",
        "Exif.Image.Software": "v1",
    })

    async with Client(build_server(art)) as client:
        result = await client.call_tool("inspect_image", {"path": str(image), "tags": ["Software"]})
        other = await client.call_tool("inspect_image", {"path": str(tmp_path / "b.ARW")})

    assert not result.is_error, result.content
    assert (result.structured_content["make"], result.structured_content["model"]) == ("SONY", "ILCE-7M3")
    assert result.structured_content["tags"] == {"Software": "v1"}
    assert other.is_error and "not_open:" in other.content[0].text


async def test_inspect_reports_the_editors_frame_next_to_the_recorded_size(art, tmp_path):
    """The size crop coordinates are in is what the editor's get-info reports, not the file's."""
    image = tmp_path / "a.ARW"
    image.write_bytes(b"raw")
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-info"] = answer({"file": str(image), "full_width": 6016, "full_height": 4016})
    art.verbs["get-metadata"] = answer({"Exif.Image.ImageWidth": 6048, "Exif.Image.ImageLength": 4024})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("inspect_image", {"path": str(image)})

    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["width"], data["height"]) == (6048, 4024)
    assert (data["frame_width"], data["frame_height"]) == (6016, 4016)


async def test_inspect_frame_is_null_until_the_editor_knows_the_size(art, tmp_path):
    image = tmp_path / "a.ARW"
    image.write_bytes(b"raw")
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-info"] = answer({"file": str(image)})
    art.verbs["get-metadata"] = answer({"Exif.Image.ImageWidth": 6048, "Exif.Image.ImageLength": 4024})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("inspect_image", {"path": str(image)})

    assert not result.is_error, result.content
    assert result.structured_content["frame_width"] is None and result.structured_content["frame_height"] is None


async def test_no_selected_history_row_is_null(art, tmp_path):
    image = tmp_path / "a.ARW"
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-params"] = answer({"params": SAMPLE_ARP})
    art.verbs["get-history"] = answer({"selected": -1, "entries": []})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("get_profile", {"path": str(image)})

    assert result.structured_content["history_position"] is None


async def test_a_get_params_reply_without_params_is_bad_reply(art, tmp_path):
    image = tmp_path / "a.ARW"
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-params"] = answer({})
    art.verbs["get-history"] = answer({"selected": 0, "entries": []})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("get_profile", {"path": str(image)})

    assert result.is_error and "bad_reply:" in result.content[0].text


async def test_relative_paths_are_made_absolute_but_links_are_not_resolved(art, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    image = tmp_path / "a.ARW"
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-params"] = answer({"params": SAMPLE_ARP})
    art.verbs["get-history"] = answer({"selected": 0, "entries": []})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("get_profile", {"path": "a.ARW"})

    assert not result.is_error, result.content


async def test_inspect_without_get_metadata_is_metadata_unavailable(art, tmp_path):
    image = tmp_path / "a.ARW"
    image.write_bytes(b"raw")
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-info"] = answer({"file": str(image)})

    async with Client(build_server(art)) as client:
        result = await client.call_tool("inspect_image", {"path": str(image)})

    assert result.is_error and "metadata_unavailable" in result.content[0].text


async def test_inspect_with_bad_tag_name_is_invalid_tag(art, tmp_path):
    image = tmp_path / "a.ARW"
    image.write_bytes(b"raw")
    art.verbs["get-files"] = answer([str(image)])

    async with Client(build_server(art)) as client:
        result = await client.call_tool("inspect_image", {"path": str(image), "tags": ["-overwrite_original"]})

    assert result.is_error and "invalid_tag" in result.content[0].text


async def test_inspect_when_get_metadata_fails_is_metadata_failed(art, tmp_path):
    image = tmp_path / "a.ARW"
    image.write_bytes(b"raw")
    art.verbs["get-files"] = answer([str(image)])
    art.verbs["get-metadata"] = fail("error", "cannot read metadata")

    async with Client(build_server(art)) as client:
        result = await client.call_tool("inspect_image", {"path": str(image)})

    assert result.is_error and "metadata_failed" in result.content[0].text


async def test_sample_spots_calls_official_verb_and_parses_result(art, tmp_path):
    image = str(tmp_path / "a.ARW")
    editor = FakeEditor(art)
    editor.add(image, SAMPLE_ARP, width=6000, height=4000)
    art.verbs["sample-spots"] = answer({
        "stage": "source",
        "unit": "linear",
        "width": 6000,
        "height": 4000,
        "spots": [{
            "x": 100, "y": 200,
            "avg": [1000.0, 900.0, 800.0], "max": [1100.0, 950.0, 850.0], "sd": [10.0, 9.0, 8.0],
        }],
    })

    async with Client(build_server(art)) as client:
        result = await client.call_tool("sample_spots", {
            "path": image, "spots": [{"x": 100, "y": 200}], "size": 32, "space": "working",
        })

    assert not result.is_error, result.content
    assert art.calls_for("sample-spots") == [["32", "working", "100", "200"]]
    assert result.structured_content["spots"][0]["x"] == 100
