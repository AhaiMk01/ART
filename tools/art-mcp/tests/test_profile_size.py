"""Smaller profile reads and edit echoes: get_profile's `groups` and
`changed_only`, edit_profile's change-set result and its `full` echo, on the
Render server, against a complete ART profile (``data/art_profile.arp``: 640
lines, as ART writes them, with the tools at their defaults)."""

import re
from pathlib import Path

import pytest
from fake_backend import FakeArtBackend
from mcp.client.client import Client

from art_mcp.backend import BackendCommandError
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server as build_render

PROFILE = Path(__file__).with_name("data") / "art_profile.arp"
pytestmark = pytest.mark.anyio

FILM_BASE = {
    "exposure": {"enabled": False},
    "tone_curve": {
        "mode": "Standard", "histogram_matching": False,
        "curve1": {"type": "linear"}, "curve2": {"type": "linear"},
    },
    "sharpening": {"enabled": False},
    "film_negative": {
        "enabled": True, "color_space": "working", "black_mode": "luminance_black", "namicolor_master_shift": -0.35,
    },
}  # fmt: skip
"""The film-negative skill's base settings (its step 2)."""
FILM_RAW = [
    {"group": "RAW Bayer", "key": "Method", "value": "amaze"},
    {"group": "RAW", "key": "CAEnabled", "value": "false"},
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def tokens(result) -> int:
    """A rough token count of the text a client reads: its words, numbers and
    punctuation (the ratio between two results is what the tests use)."""
    return len(re.findall(r"\w+|[^\w\s]", result.content[0].text))


def edit_request(path, **more):
    return {"path": path, "adjustments": FILM_BASE, "raw_edits": FILM_RAW, **more}


# -- Render -------------------------------------------------------------------


@pytest.fixture
def image(tmp_path):
    img = tmp_path / "photos" / "IMG_1.ARW"
    img.parent.mkdir()
    img.write_bytes(b"raw")
    return img


@pytest.fixture
def backend():
    return FakeArtBackend(default_profile=PROFILE.read_text())


@pytest.fixture
def render(tmp_path, backend):
    config = tmp_path / "config"
    config.mkdir()
    return build_render(backend, config, PreviewFolder(tmp_path / "previews"))


def default_runs(backend):
    """How many times the backend was asked for ART's default profile."""
    return sum(args == (":default",) for args in backend.calls_for("apply"))


async def test_get_profile_of_chosen_groups_holds_only_those(render, image):
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        whole = await client.call_tool("get_profile", {"path": str(image)})
        chosen = await client.call_tool("get_profile", {"path": str(image), "groups": ["Film Negative", "ToneCurve"]})

    assert not chosen.is_error, chosen.content
    view = chosen.structured_content
    assert set(view["adjustments"]) == {"film_negative", "tone_curve"}
    assert set(view["raw"]) == {"ToneCurve"}  # what the tool doesn't type
    assert view["adjustments"]["film_negative"]["black_mode"] == "open_linear"
    assert view["ppversion"] == 1045
    assert tokens(chosen) * 9.5 < tokens(whole)


async def test_an_unknown_group_is_unknown_key_and_lists_the_valid_ones(render, image):
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("get_profile", {"path": str(image), "groups": ["Film negative"]})

    assert result.is_error
    text = result.content[0].text
    assert text.split("Error executing tool get_profile: ")[-1].startswith("unknown_key")
    assert "Film negative" in text and "Film Negative" in text and "RAW Bayer" in text


async def test_changed_only_holds_what_differs_from_arts_default_profile(render, image):
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        untouched = await client.call_tool("get_profile", {"path": str(image), "changed_only": True})
        await client.call_tool("edit_profile", edit_request(str(image)))
        whole = await client.call_tool("get_profile", {"path": str(image)})
        changed = await client.call_tool("get_profile", {"path": str(image), "changed_only": True})

    assert untouched.structured_content["adjustments"] == {} and untouched.structured_content["raw"] == {}
    view = changed.structured_content
    assert view["adjustments"]["film_negative"] == {
        "enabled": True, "color_space": "working", "black_mode": "luminance_black", "namicolor_master_shift": -0.35,
    }  # fmt: skip
    assert view["adjustments"]["exposure"] == {"enabled": False}
    assert view["raw"]["RAW Bayer"] == {"Method": "amaze"} and view["raw"]["RAW"] == {"CAEnabled": "false"}
    assert view["adjustments"]["sharpening"] == {"enabled": False}
    assert "local_contrast" not in view["adjustments"]
    assert tokens(changed) * 10 < tokens(whole)


async def test_changed_only_compares_with_the_default_not_the_sidecar(render, image):
    sidecar = PROFILE.read_text().replace("BlackMode=open_linear", "BlackMode=luminance_black")
    image.with_name(image.name + ".arp").write_text(sidecar)
    async with Client(render) as client:
        opened = await client.call_tool("open_image", {"path": str(image)})
        changed = await client.call_tool("get_profile", {"path": str(image), "changed_only": True})

    assert opened.structured_content["profile_from"] == "sidecar"
    assert changed.structured_content["adjustments"] == {"film_negative": {"black_mode": "luminance_black"}}


async def test_the_default_profile_is_resolved_once_per_opened_image(render, backend, image):
    image.with_name(image.name + ".arp").write_text(PROFILE.read_text())
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool("get_profile", {"path": str(image), "changed_only": True})
        resolved = default_runs(backend)
        assert resolved == 1
        await client.call_tool("get_profile", {"path": str(image), "changed_only": True})
        await client.call_tool("get_profile", {"path": str(image)})

        assert default_runs(backend) == resolved

        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool("get_profile", {"path": str(image), "changed_only": True})

    assert default_runs(backend) > resolved


async def test_changed_only_is_render_failed_when_art_cli_cannot_resolve_the_default(tmp_path, image):
    image.with_name(image.name + ".arp").write_text(PROFILE.read_text())
    backend = FakeArtBackend(default_profile=PROFILE.read_text())
    fail_default = False

    def on_call(verb, args, handle):
        if fail_default and verb == "apply" and args == (":default",):
            raise BackendCommandError("apply", "cannot load the default profile")
        return None

    backend.on_call = on_call
    config = tmp_path / "config"
    config.mkdir()
    server = build_render(backend, config, PreviewFolder(tmp_path / "p"))
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        fail_default = True
        result = await client.call_tool("get_profile", {"path": str(image), "changed_only": True})
        plain = await client.call_tool("get_profile", {"path": str(image)})

    assert result.is_error and "render_failed" in result.content[0].text
    assert not plain.is_error  # only the read that needs the default fails


async def test_edit_profile_reports_the_change_set_and_nothing_else(render, image):
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("edit_profile", edit_request(str(image)))

    assert not result.is_error, result.content
    out = result.structured_content
    assert out["changed"] == {
        "Exposure": {"Enabled": "false"},
        "ToneCurve": {"HistogramMatching": "false"},
        "Sharpening": {"Enabled": "false"},
        "Film Negative": {
            "Enabled": "true",
            "ColorSpace": "1",
            "BlackMode": "luminance_black",
            "NamiColorMasterShift": "-0.35",
        },
        "RAW Bayer": {"Method": "amaze"},
        "RAW": {"CAEnabled": "false"},
    }
    assert out["implied"] == {} and out["drawn"] == {} and out["warnings"] == []
    assert "profile" not in out  # only with `full`


async def test_implied_changes_are_listed_apart_with_their_values(render, image):
    adjustments = {"local_contrast": {"contrast": 20}, "white_balance": {"temperature": 6500}}
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("edit_profile", {"path": str(image), "adjustments": adjustments})

    out = result.structured_content
    assert out["changed"] == {"Local Contrast": {"Contrast": "20"}, "White Balance": {"Temperature": "6500"}}
    assert out["implied"] == {"Local Contrast": {"Enabled": "true"}, "White Balance": {"Setting": "CustomTemp"}}


async def test_edit_profile_reads_back_the_curves_it_set(render, image):
    spline = {"type": "spline", "points": [[0.25, 0], [0.6, 0.6], [1, 1]]}
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "edit_profile", {"path": str(image), "adjustments": {"tone_curve": {"curve1": spline}}}
        )
        profile = await client.call_tool("get_profile", {"path": str(image), "groups": ["ToneCurve"]})

    out = result.structured_content
    assert list(out["drawn"]) == ["curve1"] and len(out["drawn"]["curve1"]) == 9
    assert out["drawn"]["curve1"] == profile.structured_content["adjustments"]["tone_curve"]["curve1"]["drawn"]


async def test_full_echo_returns_the_touched_groups_in_the_read_format(render, image):
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool("edit_profile", edit_request(str(image), full=True))
        touched = ["Exposure", "ToneCurve", "Sharpening", "Film Negative", "RAW Bayer", "RAW"]
        profile = await client.call_tool("get_profile", {"path": str(image), "groups": touched})

    out = result.structured_content
    assert out["changed"]["Film Negative"]["BlackMode"] == "luminance_black"
    assert out["profile"] == profile.structured_content
    assert out["profile"]["adjustments"]["film_negative"]["black_mode"] == "luminance_black"


async def test_a_film_negative_edit_result_is_over_five_times_smaller_than_its_full_echo(render, image):
    async with Client(render) as client:
        await client.call_tool("open_image", {"path": str(image)})
        full = await client.call_tool("edit_profile", edit_request(str(image), full=True))
        await client.call_tool("open_image", {"path": str(image)})
        brief = await client.call_tool("edit_profile", edit_request(str(image)))

    assert tokens(full) > 5 * tokens(brief), (tokens(full), tokens(brief))
