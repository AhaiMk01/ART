"""apply_preset against a real ART install: a frame's crop and a preset's keys
both end up in its working profile. Skipped unless ART is found and
ART_MCP_TEST_RAW names a raw file (copied to a temp folder, never touched)."""

import os
import shutil
from pathlib import Path

import pytest
from mcp.client.client import Client

from art_mcp import artdir
from art_mcp.backend import LibArtBackend
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server

PROGRAM_FILES = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ART"
ART_DIR = artdir.find_art_dir(None, os.environ, PROGRAM_FILES)
LIBART = artdir.find_libart(ART_DIR) if ART_DIR else None
RAW = os.environ.get("ART_MCP_TEST_RAW")

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(LIBART is None, reason="libART not installed"),
    pytest.mark.skipif(not RAW or not Path(RAW).is_file(), reason="ART_MCP_TEST_RAW not set"),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_a_frames_crop_and_the_presets_keys_both_end_up_in_its_working_profile(tmp_path):
    raw = tmp_path / Path(RAW).name
    shutil.copyfile(RAW, raw)
    preset = tmp_path / "group.arp"
    preset.write_text(
        "[Film Negative]\nNamiColorInputGain=0.6\nBlackMode=open_linear\n\n[Exposure]\nCompensation=0.5\n"
    )
    backend = LibArtBackend.from_art_dir(ART_DIR)
    server = build_server(
        backend,
        artdir.user_config_dir(os.environ),
        PreviewFolder(tmp_path / "previews"),
    )

    try:
        async with Client(server) as client:
            opened = await client.call_tool("open_image", {"path": str(raw)})
            assert not opened.is_error, opened.content
            edit = await client.call_tool("edit_profile", {
                "path": str(raw),
                "adjustments": {"crop": {"x": 300, "y": 160, "w": 2400, "h": 1600, "fixed_ratio": False}},
            })  # fmt: skip
            assert not edit.is_error, edit.content
            before = (await client.call_tool("get_profile", {"path": str(raw)})).structured_content["adjustments"]
            applied = await client.call_tool("apply_preset", {"paths": [str(raw)], "profile": str(preset)})
            after = (await client.call_tool("get_profile", {"path": str(raw)})).structured_content["adjustments"]
    finally:
        backend.close()

    assert not applied.is_error, applied.content
    item = applied.structured_content["items"][0]
    # The gain and the compensation: the frame's black mode is the preset's already, and nothing the
    # preset doesn't name counts as changed (not what ART fills in when it loads a profile).
    assert item["error"] is None and item["keys_changed"] == 2
    assert {"Exposure", "Film Negative"} <= set(item["groups"])
    assert after["crop"] == before["crop"]  # the frame's own crop is still there
    assert after["crop"]["enabled"] is True and (after["crop"]["x"], after["crop"]["w"]) == (300, 2400)
    assert after["film_negative"]["namicolor_input_gain"] == 0.6
    assert after["film_negative"]["black_mode"] == "open_linear"
    assert after["exposure"]["compensation"] == 0.5
    # everything the preset doesn't mention is as it was
    unchanged = {k: v for k, v in before.items() if k not in ("film_negative", "exposure")}
    assert {k: v for k, v in after.items() if k not in ("film_negative", "exposure")} == unchanged
