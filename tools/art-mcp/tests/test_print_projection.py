"""Print Projection schema, suppression warnings, stage-stats (`projection_input`,
`projected`), `render_intent` export, stock discovery/validation, AXI CLI, and
official MCP server tests."""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
from fake_backend import FakeArtBackend
from mcp.client.client import Client
from PIL import Image

from art_mcp import keyfile
from art_mcp.axi import cli
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.layering import overlay
from art_mcp.preview import PreviewFolder
from art_mcp.printprojection import rebase_profile_stock_uris, resolve_profile_stock_uris, suppressed_drt_tools
from art_mcp.profile import WorkingChanges, read_format
from art_mcp.render.server import build_server as build_render
from art_mcp.render.session import RenderSession
from art_mcp.schema import AdjustmentError, RawEdit, describe_adjustments, parse_adjustments

DEMO_STOCK = {
    "schema": "art.print-stock",
    "version": 1,
    "id": "demo",
    "name": "Demo paper",
    "medium": "paper",
    "provenance": {
        "author": "ART example",
        "source": "analytic",
        "revision": "1",
        "license": "CC0-1.0",
        "process": "synthetic",
        "geometry": "ideal",
        "method": "creative",
        "notes": "Neutral regression fixture",
    },
    "coupling": {
        "sceneMatrix": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        "beta": [0.6, 0.6, 0.6],
        "layerMix": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        "grayLogH": [0, 0, 0],
        "flashRatio": [1, 1, 1],
    },
    "curves": [
        {"knots": [[-2, 0.1], [0, 0.844727495], [2, 2.3]]},
        {"knots": [[-2, 0.1], [0, 0.844727495], [2, 2.3]]},
        {"knots": [[-2, 0.1], [0, 0.844727495], [2, 2.3]]},
    ],
    "model": {
        "type": "primaries",
        "xy": [[0.64, 0.33], [0.30, 0.60], [0.15, 0.06]],
        "white": [0.3127, 0.3290],
    },
    "viewing": {"default": "fixed", "allowed": ["fixed"]},
}

PROFILE_WITH_DRTS = """[Version]
AppVersion=9.9.9
Version=1047

[Color Management]
WorkingProfile=Rec2020
OutputProfile=RTv2_sRGB

[Exposure]
Enabled=true
Compensation=0
Black=0

[ToneCurve]
Enabled=true
Contrast=10
HistogramMatching=true

[LogEncoding]
Enabled=true
Auto=true

[Film Simulation]
Enabled=true
ClutFilename=some.clf
Strength=100

[Print Projection]
Version=1
Enabled=false
Target=agx_neutral_v1
StockURI=
StockSHA256=
View=stock
PrintExposureEV=0
LightsRGB=0;0;0;
Preflash=0
PrintGamma=1
ViewingFlare=0
"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def image(tmp_path: Path) -> Path:
    img = tmp_path / "photos" / "IMG_1.ARW"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"raw")
    return img


@pytest.fixture
def stock_file(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "demo_stock.json"
    raw = json.dumps(DEMO_STOCK, indent=2).encode("utf-8")
    path.write_bytes(raw)
    return path, hashlib.sha256(raw).hexdigest()


@pytest.fixture
def render(tmp_path: Path):
    backend = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    config = tmp_path / "config"
    config.mkdir()
    server = build_render(backend, config, PreviewFolder(tmp_path / "previews"))
    return server, backend


@pytest.fixture
def axi(tmp_path: Path, monkeypatch, capsys):
    backend = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    home = tmp_path / "state"
    monkeypatch.setenv("ART_AXI_HOME", str(home))
    config = tmp_path / "config"
    config.mkdir()

    def factory(ctx):
        return RenderSession(
            backend,
            config,
            StatePreviews(ctx.home / "previews"),
            inline_previews=False,
            store=DiskStore(ctx.home),
            locks=FileImageLocks(ctx.home / "locks"),
            open_editor_files=lambda: [],
        )

    def run(*args):
        code = cli.run([str(a) for a in args], factory)
        return code, capsys.readouterr().out

    return run, backend


def _load_official_mcp():
    mcp_path = Path(__file__).resolve().parents[2] / "mcp" / "art_mcp_server.py"
    spec = importlib.util.spec_from_file_location("art_mcp_server_pp_test", mcp_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -- Schema & range guards ----------------------------------------------------


def test_print_projection_schema_in_describe_adjustments():
    described = describe_adjustments().tools["print_projection"]
    assert described.group == "Print Projection"
    expected_keys = {
        "enabled": "Enabled",
        "version": "Version",
        "target": "Target",
        "stock_uri": "StockURI",
        "stock_sha256": "StockSHA256",
        "view": "View",
        "print_exposure_ev": "PrintExposureEV",
        "lights_rgb": "LightsRGB",
        "preflash": "Preflash",
        "print_gamma": "PrintGamma",
        "viewing_flare": "ViewingFlare",
    }
    assert {k: f.key for k, f in described.fields.items()} == expected_keys
    assert described.fields["target"].enum == [
        "agx_neutral_v1",
        "kodak_2383_v1",
        "kodak_2393_v1",
        "kodak_endura_premier_v1",
        "fuji_crystal_archive_typeii_v1",
        "kodak_portra_endura_v1",
        "kodak_supra_endura_v1",
        "kodak_ultra_endura_v1",
        "kodak_ektacolor_edge_v1",
        "custom",
    ]
    assert described.fields["view"].enum == ["stock", "xenon", "d50", "d65", "embedded", "fixed"]


@pytest.mark.parametrize(
    "field, value",
    [
        ("version", 0),
        ("version", 2),
        ("target", "kodak_9999_v1"),
        ("view", "tungsten"),
        ("print_exposure_ev", -8.01),
        ("print_exposure_ev", 8.01),
        ("lights_rgb", [0.0, 0.0]),
        ("lights_rgb", [0.0, 0.0, 0.0, 0.0]),
        ("lights_rgb", [-100.1, 0.0, 0.0]),
        ("lights_rgb", [0.0, 100.1, 0.0]),
        ("preflash", -0.001),
        ("preflash", 1.001),
        ("print_gamma", 0.24),
        ("print_gamma", 4.01),
        ("viewing_flare", -0.001),
        ("viewing_flare", 0.201),
    ],
)
def test_print_projection_range_and_enum_guards(field, value):
    with pytest.raises(AdjustmentError) as exc:
        parse_adjustments({"print_projection": {field: value}})
    assert exc.value.code == "out_of_range"


def test_print_projection_unknown_field_rejected():
    with pytest.raises(AdjustmentError) as exc:
        parse_adjustments({"print_projection": {"bogus": 1}})
    assert exc.value.code == "unknown_key"


def test_print_projection_round_trip_and_implied_enable():
    base = {
        "Version": {"Version": "1047"},
        "Print Projection": {
            "Version": "1",
            "Enabled": "false",
            "Target": "agx_neutral_v1",
            "StockURI": "",
            "StockSHA256": "",
            "View": "stock",
            "PrintExposureEV": "0",
            "LightsRGB": "0;0;0;",
            "Preflash": "0",
            "PrintGamma": "1",
            "ViewingFlare": "0",
        },
    }
    changes = WorkingChanges(base)
    outcome = changes.edit(
        parse_adjustments(
            {
                "print_projection": {
                    "target": "kodak_2383_v1",
                    "view": "xenon",
                    "print_exposure_ev": -0.5,
                    "lights_rgb": [-12.0, 0.0, 6.5],
                    "preflash": 0.02,
                    "print_gamma": 1.15,
                    "viewing_flare": 0.01,
                }
            }
        ),
        [],
    )
    assert any(e.key == "Enabled" and e.value == "true" for e in outcome.implied)
    assert changes.profile["Print Projection"]["LightsRGB"] == "-12;0;6.5"
    typed = read_format(changes.profile).adjustments["print_projection"]
    assert typed == {
        "enabled": True,
        "version": 1,
        "target": "kodak_2383_v1",
        "stock_uri": "",
        "stock_sha256": "",
        "view": "xenon",
        "print_exposure_ev": -0.5,
        "lights_rgb": [-12.0, 0.0, 6.5],
        "preflash": 0.02,
        "print_gamma": 1.15,
        "viewing_flare": 0.01,
    }
    # Re-setting lights_rgb with identical values is a no-op.
    noop = changes.edit(parse_adjustments({"print_projection": {"lights_rgb": [-12.0, 0.0, 6.5]}}), [])
    assert noop.changed == []

    # Switching target from kodak_2383_v1 (xenon) to agx_neutral_v1 resets View to stock.
    switched = changes.edit(parse_adjustments({"print_projection": {"target": "agx_neutral_v1"}}), [])
    assert any(e.key == "View" and e.value == "stock" for e in switched.implied)
    assert changes.profile["Print Projection"]["View"] == "stock"


def test_print_projection_cross_field_view_and_custom_validation():
    base = {"Version": {"Version": "1047"}, "Print Projection": {"Enabled": "false", "Target": "agx_neutral_v1"}}
    # agx_neutral_v1 allows stock and fixed; rejects xenon, d50, d65, embedded.
    for ok_view in ("stock", "fixed"):
        wc = WorkingChanges(base)
        wc.edit(parse_adjustments({"print_projection": {"target": "agx_neutral_v1", "view": ok_view}}), [])
        assert wc.profile["Print Projection"]["View"] == ok_view
    for bad_view in ("xenon", "d50", "d65", "embedded"):
        with pytest.raises(AdjustmentError) as exc:
            WorkingChanges(base).edit(
                parse_adjustments({"print_projection": {"target": "agx_neutral_v1", "view": bad_view}}), []
            )
        assert exc.value.code == "out_of_range"

    # Film stocks (2383 / 2393) allow stock and xenon ONLY; reject d50, d65, embedded, fixed.
    for film_target in ("kodak_2383_v1", "kodak_2393_v1"):
        for ok_view in ("stock", "xenon"):
            wc = WorkingChanges(base)
            wc.edit(parse_adjustments({"print_projection": {"target": film_target, "view": ok_view}}), [])
            assert wc.profile["Print Projection"]["View"] == ok_view
        for bad_view in ("d50", "d65", "embedded", "fixed"):
            with pytest.raises(AdjustmentError) as exc:
                WorkingChanges(base).edit(
                    parse_adjustments({"print_projection": {"target": film_target, "view": bad_view}}), []
                )
            assert exc.value.code == "out_of_range"

    # Paper stocks allow stock, d50, d65; reject xenon, embedded, fixed.
    for paper_target in (
        "kodak_endura_premier_v1",
        "fuji_crystal_archive_typeii_v1",
        "kodak_portra_endura_v1",
        "kodak_supra_endura_v1",
        "kodak_ultra_endura_v1",
        "kodak_ektacolor_edge_v1",
    ):
        for ok_view in ("stock", "d50", "d65"):
            wc = WorkingChanges(base)
            wc.edit(parse_adjustments({"print_projection": {"target": paper_target, "view": ok_view}}), [])
            assert wc.profile["Print Projection"]["View"] == ok_view
        for bad_view in ("xenon", "embedded", "fixed"):
            with pytest.raises(AdjustmentError) as exc:
                WorkingChanges(base).edit(
                    parse_adjustments({"print_projection": {"target": paper_target, "view": bad_view}}), []
                )
            assert exc.value.code == "out_of_range"

    # Raw edit post-merge Target/View compatibility parity.
    raw_wc = WorkingChanges(
        {
            "Version": {"Version": "1047"},
            "Print Projection": {"Enabled": "true", "Target": "kodak_2383_v1", "View": "xenon"},
        }
    )
    raw_out = raw_wc.edit(None, [RawEdit(group="Print Projection", key="Target", value="kodak_endura_premier_v1")])
    assert any(e.key == "View" and e.value == "stock" for e in raw_out.implied)
    assert raw_wc.profile["Print Projection"]["View"] == "stock"
    with pytest.raises(AdjustmentError) as exc:
        WorkingChanges(
            {
                "Version": {"Version": "1047"},
                "Print Projection": {"Enabled": "true", "Target": "kodak_2383_v1", "View": "xenon"},
            }
        ).edit(None, [RawEdit(group="Print Projection", key="View", value="d50")])
    assert exc.value.code == "out_of_range"

    # Custom enabled without stock_uri fails.
    with pytest.raises(AdjustmentError) as exc:
        WorkingChanges(base).edit(
            parse_adjustments({"print_projection": {"enabled": True, "target": "custom"}}), []
        )
    assert exc.value.code == "out_of_range" and "stock_uri" in str(exc.value)

    # Custom enabled with stock_uri but empty or uppercase SHA-256 fails.
    with pytest.raises(AdjustmentError) as exc:
        WorkingChanges(base).edit(
            parse_adjustments({"print_projection": {"enabled": True, "target": "custom", "stock_uri": "file:///a.json"}}),
            [],
        )
    assert exc.value.code == "out_of_range" and "stock_sha256" in str(exc.value)

    with pytest.raises(AdjustmentError) as exc:
        WorkingChanges(base).edit(
            parse_adjustments(
                {
                    "print_projection": {
                        "enabled": True,
                        "target": "custom",
                        "stock_uri": "file:///a.json",
                        "stock_sha256": "A" * 64,
                    }
                }
            ),
            [],
        )
    assert exc.value.code == "out_of_range"

    # Dormant custom fields with enabled=False are preserved cleanly.
    dormant = WorkingChanges(base)
    dormant.edit(
        parse_adjustments({"print_projection": {"enabled": False, "target": "custom", "stock_uri": "file:///a.json"}}),
        [],
    )
    assert dormant.profile["Print Projection"]["StockURI"] == "file:///a.json"
    assert dormant.profile["Print Projection"]["Enabled"] == "false"

    # Valid custom enabled succeeds.
    valid = WorkingChanges(base)
    valid.edit(
        parse_adjustments(
            {
                "print_projection": {
                    "enabled": True,
                    "target": "custom",
                    "stock_uri": "file:///a.json",
                    "stock_sha256": "a" * 64,
                    "view": "embedded",
                }
            }
        ),
        [],
    )
    assert valid.profile["Print Projection"]["Enabled"] == "true"


def test_layering_resets_incompatible_view_on_target_change():
    base = {
        "Version": {"Version": "1047"},
        "Print Projection": {"Enabled": "true", "Target": "kodak_2383_v1", "View": "xenon", "PrintGamma": "1.2"},
    }
    merged = overlay(base, {"Print Projection": {"Target": "agx_neutral_v1"}})
    assert merged["Print Projection"]["Target"] == "agx_neutral_v1"
    assert merged["Print Projection"]["View"] == "stock"
    assert merged["Print Projection"]["PrintGamma"] == "1.2"


# -- Suppressed competing DRT warnings ---------------------------------------


@pytest.mark.anyio
async def test_edit_profile_warns_about_suppressed_drts_and_preserves_settings(render, image):
    server, _ = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        result = await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        assert not result.is_error, result.content
        warnings = result.structured_content["warnings"]
        assert len(warnings) == 1
        assert "ToneCurve" in warnings[0]
        assert "Log Tone Mapping" in warnings[0]
        assert "FilmSimulation" in warnings[0]

        # Original DRT settings are preserved untouched.
        prof = (
            await client.call_tool(
                "get_profile", {"path": str(image), "groups": ["ToneCurve", "LogEncoding", "Film Simulation"]}
            )
        ).structured_content
        assert prof["adjustments"]["tone_curve"]["enabled"] is True
        assert prof["raw"]["LogEncoding"]["Enabled"] == "true"
        assert prof["raw"]["Film Simulation"]["Enabled"] == "true"

        # Disabling print_projection emits no suppression warning.
        off = await client.call_tool(
            "edit_profile", {"path": str(image), "adjustments": {"print_projection": {"enabled": False}}}
        )
        assert off.structured_content["warnings"] == []

        # Turning off Enabled alone still warns because ToneCurve/HistogramMatching=true and LogEncoding/Auto=true.
        await client.call_tool(
            "edit_profile",
            {
                "path": str(image),
                "adjustments": {"tone_curve": {"enabled": False}},
                "raw_edits": [
                    {"group": "LogEncoding", "key": "Enabled", "value": "false"},
                    {"group": "Film Simulation", "key": "Enabled", "value": "false"},
                ],
            },
        )
        still_active = await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "agx_neutral_v1"}}},
        )
        assert len(still_active.structured_content["warnings"]) == 1
        assert "ToneCurve" in still_active.structured_content["warnings"][0]
        assert "Log Tone Mapping" in still_active.structured_content["warnings"][0]
        assert "FilmSimulation" not in still_active.structured_content["warnings"][0]

        # Turning off HistogramMatching and LogEncoding/Auto too clears the suppression warning.
        await client.call_tool(
            "edit_profile",
            {
                "path": str(image),
                "adjustments": {"tone_curve": {"enabled": False, "histogram_matching": False}},
                "raw_edits": [{"group": "LogEncoding", "key": "Auto", "value": "false"}],
            },
        )
        clean = await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        assert clean.structured_content["warnings"] == []


def test_suppressed_drt_tools_matches_cpp_resolver():
    profile = {
        "Print Projection": {"Enabled": "true"},
        "ToneCurve": {"Enabled": "false", "HistogramMatching": "true"},
        "LogEncoding": {"Enabled": "false", "Auto": "true"},
        "Film Simulation": {"Enabled": "false"},
    }
    assert suppressed_drt_tools(profile) == ["ToneCurve", "Log Tone Mapping"]
    profile["ToneCurve"]["HistogramMatching"] = "false"
    profile["LogEncoding"]["Auto"] = "false"
    assert suppressed_drt_tools(profile) == []


# -- Stage stats: projection_input & projected -------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stage", "expected_domain"),
    [("projection_input", "scene_edited"), ("projected", "display_linear")],
)
async def test_render_image_stats_projection_stages(render, image, stage, expected_domain):
    server, backend = render
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        # Fails cleanly when Print Projection is disabled.
        disabled = await client.call_tool("image_stats", {"path": str(image), "stage": stage})
        assert disabled.is_error and "stage_unavailable" in disabled.content[0].text

        await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        result = await client.call_tool(
            "image_stats",
            {
                "path": str(image),
                "stage": stage,
                "max_size": 0,
                "bins": 64,
                "region": {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.5},
                "histogram": True,
                "histogram_image": True,
            },
        )
    assert not result.is_error, result.content
    data = result.structured_content
    assert data["stage"] == stage
    assert data["unit"] == "linear_65535"
    assert data["domain"] == expected_domain
    assert data["working_profile"] == "Rec2020"
    assert data["sampled"] is False
    assert data["bins"] == 64
    assert data["width"] == 6000 and data["height"] == 4000
    assert "floor_hit_frac" not in data["channels"][0]
    assert "pre_tone_any_above_one_frac" not in data
    assert data["channels"][0]["underflow_count"] == 0
    assert data["channels"][0]["overflow_count"] == 0
    assert len(data["channels"][0]["hist"]) == 64
    assert "hd_low_hit_frac" in data["projection_metrics"]
    assert data["projection_metrics"]["pixel_count"] == 6_000_000
    assert data["projection_metrics"]["hd_low_hits"] == [0, 0, 0]
    assert data["projection_metrics"]["actual_view"] == "xenon"
    assert data["projection_metrics"]["effective_drt"] == "kodak_2383_v1"
    assert data["projection_metrics"]["stock_sha256"] == "1" * 64
    assert data["projection_metrics"]["standards_sha256"] == "9" * 64
    [chart] = [c for c in result.content if c.type == "image"]
    assert Image.open(io.BytesIO(base64.b64decode(chart.data))).size == (840, 400)
    assert backend.calls_for("stage-stats")[-1][:-4] == (
        "--stage",
        stage,
        "--bins",
        "64",
        "--maxsize",
        "0",
        "--region",
        "0.1,0.2,0.6,0.7",
    )


def test_axi_stats_projection_stages_single_and_batch_and_size_zero(axi, tmp_path):
    run, backend = axi
    images = []
    for name in ("A.ARW", "B.ARW"):
        p = tmp_path / name
        p.write_bytes(b"raw")
        images.append(p)
    run("open", *images)
    run("edit", *images, "--adjust", '{"print_projection":{"enabled":true,"target":"kodak_2383_v1"}}')

    code, single = run("stats", images[0], "--stage", "projection_input", "--size", "0", "--bins", "32")
    assert code == 0, single
    assert "stage: projection_input" in single
    assert "domain: scene_edited" in single
    assert "underflow_count,overflow_count" in single
    asked = backend.calls_for("stage-stats")[-1][:-4]
    assert asked == ("--stage", "projection_input", "--bins", "32", "--maxsize", "0")

    code, batch = run("stats", "--all", "--stage", "projected", "--size", "0")
    assert code == 0, batch
    assert "underflow_count,overflow_count,nonfinite" in batch
    assert "display_linear" in batch
    assert "failed: 0" in batch


# -- Export render_intent ----------------------------------------------------


@pytest.mark.anyio
async def test_render_export_render_intent_and_rich_metadata(render, image, tmp_path):
    server, backend = render
    out_tif = tmp_path / "linear.tif"
    out_tif_default_bits = tmp_path / "linear_default_bits.tif"
    out_display = tmp_path / "display.jpg"
    out_jpg = tmp_path / "bad.jpg"
    batch_dir = tmp_path / "batch_linear"
    batch_dir.mkdir()
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        bad_fmt = await client.call_tool(
            "export_image",
            {"path": str(image), "output": str(out_jpg), "format": "jpeg", "render_intent": "scene_linear"},
        )
        assert bad_fmt.is_error and "out_of_range" in bad_fmt.content[0].text

        bad_bits = await client.call_tool(
            "export_image",
            {
                "path": str(image),
                "output": str(out_tif),
                "format": "tiff",
                "bit_depth": 16,
                "render_intent": "scene_linear",
            },
        )
        assert bad_bits.is_error and "out_of_range" in bad_bits.content[0].text

        # Missing OutputProfile=(none) is rejected cleanly.
        bad_prof = await client.call_tool(
            "export_image",
            {
                "path": str(image),
                "output": str(out_tif),
                "format": "tiff",
                "bit_depth": 32,
                "render_intent": "scene_linear",
            },
        )
        assert bad_prof.is_error and "OutputProfile" in bad_prof.content[0].text

        # Display export with Print Projection enabled returns rich metadata.
        await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        disp = await client.call_tool(
            "export_image",
            {"path": str(image), "output": str(out_display), "format": "jpeg"},
        )
        assert not disp.is_error, disp.content
        dmeta = disp.structured_content
        assert dmeta["render_intent"] == "display"
        assert dmeta["effective_drt"] == "kodak_2383_v1"
        assert dmeta["actual_view"] == "xenon"
        assert dmeta["stock_sha256"] == "1" * 64
        assert dmeta["standards_sha256"] == "9" * 64
        assert dmeta["output_profile"] == "RTv2_sRGB"
        assert dmeta["gamut_compressed"] is True
        assert set(dmeta["suppressed_tools"]) == {"ToneCurve", "Log Tone Mapping", "FilmSimulation"}

        # Set OutputProfile=(none) for scene_linear export.
        await client.call_tool(
            "edit_profile",
            {
                "path": str(image),
                "raw_edits": [{"group": "Color Management", "key": "OutputProfile", "value": "(none)"}],
            },
        )
        # Omitting bit_depth defaults cleanly to 32-bit float TIFF.
        ok_default = await client.call_tool(
            "export_image",
            {
                "path": str(image),
                "output": str(out_tif_default_bits),
                "format": "tiff",
                "render_intent": "scene_linear",
            },
        )
        assert not ok_default.is_error, ok_default.content
        assert ok_default.structured_content["render_intent"] == "scene_linear"
        assert ok_default.structured_content["effective_drt"] == "none"
        assert ok_default.structured_content["output_profile"] == "(none)"
        assert ok_default.structured_content["gamut_compressed"] is False

        ok = await client.call_tool(
            "export_image",
            {
                "path": str(image),
                "output": str(out_tif),
                "format": "tiff",
                "bit_depth": 32,
                "render_intent": "scene_linear",
            },
        )
        assert not ok.is_error, ok.content

        # Render export_batch supports render_intent="scene_linear" and defaults bit_depth to 32.
        batch_ok = await client.call_tool(
            "export_batch",
            {
                "items": [{"path": str(image)}],
                "folder": str(batch_dir),
                "format": "tiff",
                "render_intent": "scene_linear",
            },
        )
        assert not batch_ok.is_error, batch_ok.content
        bitem = batch_ok.structured_content["items"][0]
        assert bitem["error"] is None
        assert bitem["render_intent"] == "scene_linear"
        assert bitem["effective_drt"] == "none"
        assert Path(bitem["output"]).is_file()
    assert out_tif.is_file() and out_tif_default_bits.is_file()
    scene_calls = [c for c in backend.calls_for("export") if "scene_linear" in c]
    assert len(scene_calls) == 3
    for export_args in scene_calls:
        assert "--intent" in export_args and "scene_linear" in export_args
        assert "--bits" in export_args and "32" in export_args


def test_axi_export_intent_scene_linear(axi, image, tmp_path):
    run, backend = axi
    out_tif = tmp_path / "out_linear.tif"
    run("open", image)
    # Without (none) output profile, scene_linear fails cleanly.
    code, err_out = run("export", image, "--out", out_tif, "--intent", "scene_linear")
    assert code == 1 and "OutputProfile" in err_out

    run("edit", image, "--set", "Color Management/OutputProfile=(none)")
    # Omitting --bit-depth defaults to 32 for scene_linear.
    code, out = run("export", image, "--out", out_tif, "--intent", "scene_linear")
    assert code == 0, out
    assert out_tif.is_file()
    assert "render_intent: scene_linear" in out
    [export_args] = backend.calls_for("export")
    assert "--intent" in export_args and "scene_linear" in export_args
    assert "--bits" in export_args and "32" in export_args


# -- Stock discovery & validation --------------------------------------------


@pytest.mark.anyio
async def test_render_list_and_validate_print_stocks(render, stock_file, tmp_path, monkeypatch):
    server, backend = render
    valid_path, expected_sha = stock_file
    bad_path = tmp_path / "bad_stock.json"
    bad_path.write_text('{"schema": "wrong"}', encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_stock = outside_dir / "outside_stock.json"
    outside_stock.write_bytes(valid_path.read_bytes())

    authorized_dir = tmp_path / "authorized"
    authorized_dir.mkdir()
    auth_stock = authorized_dir / "demo_stock.json"
    auth_stock.write_bytes(valid_path.read_bytes())
    auth_bad = authorized_dir / "bad_stock.json"
    auth_bad.write_text('{"schema": "wrong"}', encoding="utf-8")
    monkeypatch.setenv("ART_PRINT_STOCK_ROOTS", str(authorized_dir))

    async with Client(server) as client:
        listed = await client.call_tool("list_print_stocks", {})
        assert not listed.is_error, listed.content
        stocks = listed.structured_content["stocks"]
        ids = [s["id"] for s in stocks]
        assert ids == [
            "agx_neutral_v1",
            "kodak_2383_v1",
            "kodak_2393_v1",
            "kodak_endura_premier_v1",
            "fuji_crystal_archive_typeii_v1",
            "kodak_portra_endura_v1",
            "kodak_supra_endura_v1",
            "kodak_ultra_endura_v1",
            "kodak_ektacolor_edge_v1",
        ]
        by_id = {s["id"]: s for s in stocks}
        assert by_id["agx_neutral_v1"]["allowed_views"] == ["fixed"]
        assert by_id["kodak_2383_v1"]["allowed_views"] == ["xenon"]
        assert by_id["kodak_2393_v1"]["allowed_views"] == ["xenon"]
        assert by_id["kodak_endura_premier_v1"]["allowed_views"] == ["d50", "d65"]
        assert by_id["fuji_crystal_archive_typeii_v1"]["allowed_views"] == ["d50", "d65"]
        assert by_id["agx_neutral_v1"]["approximation"] is False
        for stock_id in ids[1:]:
            assert by_id[stock_id]["approximation"] is True
        for stock_id in ids[5:]:
            assert by_id[stock_id]["allowed_views"] == ["d50", "d65"]

        # Valid stock inside authorized root succeeds.
        validated = await client.call_tool("validate_print_stock", {"path": str(auth_stock)})
        assert not validated.is_error, validated.content
        vdata = validated.structured_content
        assert vdata["valid"] is True
        assert vdata["id"] == "demo"
        assert vdata["sha256"] == expected_sha

        # Access boundary rejects out-of-root regular file, UNC paths, and directories BEFORE backend.
        out_of_root = await client.call_tool("validate_print_stock", {"path": str(outside_stock)})
        assert out_of_root.is_error and "outside authorized roots" in out_of_root.content[0].text

        unc = await client.call_tool("validate_print_stock", {"path": r"\\server\share\stock.json"})
        assert unc.is_error and "UNC" in unc.content[0].text

        unc_fwd = await client.call_tool("validate_print_stock", {"path": "//server/share/stock.json"})
        assert unc_fwd.is_error and "UNC" in unc_fwd.content[0].text

        non_reg = await client.call_tool("validate_print_stock", {"path": str(authorized_dir)})
        assert non_reg.is_error and "not a regular file" in non_reg.content[0].text

        # Explicitly attached file outside roots is allowed.
        monkeypatch.setenv("ART_PRINT_STOCK_ATTACHED", str(outside_stock))
        attached = await client.call_tool("validate_print_stock", {"path": str(outside_stock)})
        assert not attached.is_error and attached.structured_content["sha256"] == expected_sha
        monkeypatch.delenv("ART_PRINT_STOCK_ATTACHED")

        invalid = await client.call_tool("validate_print_stock", {"path": str(auth_bad)})
        assert invalid.is_error and "stock_invalid" in invalid.content[0].text

        missing = await client.call_tool("validate_print_stock", {"path": str(authorized_dir / "nope.json")})
        assert missing.is_error and "not_found" in missing.content[0].text

        backend.print_stocks_unsupported = True
        unsup = await client.call_tool("list_print_stocks", {})
        assert unsup.is_error and "unsupported" in unsup.content[0].text


def test_axi_stocks_and_validate_stock_with_unicode_and_apostrophe(axi, stock_file, tmp_path, monkeypatch):
    run, _ = axi
    valid_path, expected_sha = stock_file
    fancy_dir = tmp_path / "L'Étoile 照片"
    fancy_dir.mkdir()
    fancy_stock = fancy_dir / "stock's 膠片.json"
    fancy_stock.write_bytes(valid_path.read_bytes())
    monkeypatch.setenv("ART_PRINT_STOCK_ROOTS", str(fancy_dir))

    code, out = run("stocks")
    assert code == 0, out
    assert "kodak_2383_v1" in out and "agx_neutral_v1" in out

    code, out = run("validate-stock", fancy_stock)
    assert code == 0, out
    assert "valid: true" in out
    assert expected_sha in out

    # Extract suggested `art-axi edit` help command and verify shell + JSON round-trip.
    help_lines = [line.strip() for line in out.splitlines() if "art-axi edit" in line]
    assert help_lines, out
    raw_help = help_lines[0]
    if raw_help.startswith("help["):
        raw_help = raw_help.split(":", 1)[1].strip()
    elif raw_help.startswith("- "):
        raw_help = raw_help[2:].strip()
    cmd_line = json.loads(raw_help) if raw_help.startswith('"') else raw_help
    tokens = shlex.split(cmd_line)
    adj_idx = tokens.index("--adjust")
    parsed_adj = json.loads(tokens[adj_idx + 1])
    pp = parsed_adj["print_projection"]
    assert pp["enabled"] is True
    assert pp["target"] == "custom"
    assert pp["stock_sha256"] == expected_sha
    assert "L'Étoile 照片" in pp["stock_uri"]
    assert "stock's 膠片.json" in pp["stock_uri"]


# -- Official tools/mcp/art_mcp_server.py extensions & E2E v2 polish ---------


def test_official_mcp_sample_spots_uniform_size_echo(monkeypatch):
    mod = _load_official_mcp()
    calls: list[tuple[object, ...]] = []

    def fake_run_cmd(*args):
        calls.append(args)
        coords = args[3:]
        if "--stage" in coords:
            coords = coords[: coords.index("--stage")]
        spots = [{"x": coords[i], "y": coords[i + 1], "avg": [1.0, 2.0, 3.0]} for i in range(0, len(coords), 2)]
        # Simulate ART-cli reply that omits per-spot size.
        return {"width": 100, "height": 100, "spots": spots}

    monkeypatch.setattr(mod, "run_cmd", fake_run_cmd)
    res = mod.t_sample_spots(
        {
            "size": 32,
            "spots": [
                {"x": 10, "y": 20, "size": 64},
                {"x": 30, "y": 40, "size": 64},
            ],
        }
    )
    payload = json.loads(res[0]["text"])
    assert len(calls) == 1
    assert payload["size"] == 64
    assert [s["size"] for s in payload["spots"]] == [64, 64]


def test_official_mcp_stage_stats_export_and_stocks(monkeypatch, tmp_path):
    mod = _load_official_mcp()
    seen: list[tuple[object, ...]] = []
    version_reply = {
        "version": "9.9.9",
        "print_projection_protocol": 1,
        "print_projection_targets": [
            "kodak_2383_v1",
            "kodak_2393_v1",
            "kodak_endura_premier_v1",
            "fuji_crystal_archive_typeii_v1",
            "kodak_portra_endura_v1",
            "kodak_supra_endura_v1",
            "kodak_ultra_endura_v1",
            "kodak_ektacolor_edge_v1",
            "agx_neutral_v1",
            "custom",
        ],
        "stage_stats_stages": ["converted", "projection_input", "projected"],
        "export_intents": ["display", "scene_linear"],
    }

    def fake_run_cmd(*args, **kwargs):
        seen.append(args)
        if args[0] == "get-version":
            return dict(version_reply)
        if args[0] == "stage-stats":
            return {"stage": args[2], "unit": "linear_65535", "bins": 128, "channels": []}
        if args[0] == "export":
            return {
                "file": args[1],
                "width": 100,
                "height": 100,
                "render_intent": "scene_linear" if "scene_linear" in args else "display",
                "effective_drt": "none" if "scene_linear" in args else "kodak_2383_v1",
                "actual_view": "" if "scene_linear" in args else "xenon",
                "output_profile": "(none)" if "scene_linear" in args else "RTv2_sRGB",
                "gamut_compressed": "scene_linear" not in args,
            }
        if args[0] == "list-print-stocks":
            return {"stocks": [{"id": "kodak_2383_v1", "available": True}]}
        if args[0] == "validate-print-stock":
            return {"valid": True, "id": "demo", "sha256": "a" * 64}
        raise AssertionError(f"unexpected verb {args}")

    monkeypatch.setattr(mod, "run_cmd", fake_run_cmd)
    monkeypatch.setenv("ART_PRINT_STOCK_ROOTS", str(tmp_path))

    # New stages accepted, preview_path rejected for projection stages.
    res = mod.t_stage_stats({"stage": "projection_input", "bins": 128, "maxsize": 0})
    assert json.loads(res[0]["text"])["stage"] == "projection_input"
    assert seen[-1] == ("stage-stats", "--stage", "projection_input", "--bins", 128, "--maxsize", 0)

    res2 = mod.t_stage_stats({"stage": "projected"})
    assert json.loads(res2[0]["text"])["stage"] == "projected"

    with pytest.raises(mod.ArtError, match="preview_path"):
        mod.t_stage_stats({"stage": "projected", "preview_path": str(tmp_path / "p.jpg")})

    # Export forwards --intent scene_linear and defaults bits=32 when omitted.
    out_tif = str(tmp_path / "out.tif")
    exp_res = mod.t_export({"path": out_tif, "format": "tif", "render_intent": "scene_linear"})
    assert "--intent" in seen[-1] and "scene_linear" in seen[-1]
    assert "--bits" in seen[-1] and 32 in seen[-1]
    assert "render_intent: scene_linear" in exp_res[0]["text"]

    with pytest.raises(mod.ArtError, match="render_intent"):
        mod.t_export({"path": out_tif, "render_intent": "bogus"})

    # Stock discovery & validation inside authorized root.
    stocks_res = mod.t_list_print_stocks({})
    assert json.loads(stocks_res[0]["text"])["stocks"][0]["id"] == "kodak_2383_v1"

    stock_file_path = tmp_path / "demo.json"
    stock_file_path.write_text(json.dumps(DEMO_STOCK), encoding="utf-8")
    val_res = mod.t_validate_print_stock({"path": str(stock_file_path)})
    assert json.loads(val_res[0]["text"])["valid"] is True
    assert seen[-1] == ("validate-print-stock", os.path.realpath(str(stock_file_path)))

    with pytest.raises(mod.ArtError, match="absolute path"):
        mod.t_validate_print_stock({"path": "relative/demo.json"})

    with pytest.raises(mod.ArtError, match="UNC"):
        mod.t_validate_print_stock({"path": r"\\server\share\demo.json"})


# -- P1 #9: Capability negotiation & dropped-group detection -----------------


@pytest.mark.anyio
async def test_legacy_backend_rejected_for_print_projection_edit_stage_and_intent(image, tmp_path):
    legacy_profile = """[Version]
AppVersion=1.24.0
Version=1045

[Color Management]
WorkingProfile=Rec2020
OutputProfile=(none)

[Exposure]
Enabled=true
Compensation=0
Black=0
"""
    backend = FakeArtBackend(version="1.24.0", default_profile=legacy_profile)
    backend.print_projection_protocol = None
    config = tmp_path / "config"
    config.mkdir()
    server = build_render(backend, config, PreviewFolder(tmp_path / "previews"))

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})

        edit_res = await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        assert edit_res.is_error and "unsupported" in edit_res.content[0].text

        stage_res = await client.call_tool("image_stats", {"path": str(image), "stage": "projected"})
        assert stage_res.is_error and "unsupported" in stage_res.content[0].text

        exp_res = await client.call_tool(
            "export_image",
            {
                "path": str(image),
                "output": str(tmp_path / "lin.tif"),
                "format": "tiff",
                "render_intent": "scene_linear",
            },
        )
        assert exp_res.is_error and "unsupported" in exp_res.content[0].text


@pytest.mark.anyio
async def test_stub_backend_that_discards_print_projection_on_apply_fails_loudly(image, tmp_path):
    """P1 #9: A backend that accepts `apply` while silently discarding `[Print Projection]`
    must trigger an explicit `unsupported` error instead of returning a silent legacy render."""
    backend = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    config = tmp_path / "config"
    config.mkdir()
    server = build_render(backend, config, PreviewFolder(tmp_path / "previews"))

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        backend.drop_print_projection_on_apply = True
        await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        prev = await client.call_tool("render_preview", {"path": str(image)})
        assert prev.is_error and "unsupported" in prev.content[0].text
        assert "discarded" in prev.content[0].text

        exp = await client.call_tool(
            "export_image",
            {"path": str(image), "output": str(tmp_path / "out.jpg"), "format": "jpeg"},
        )
        assert exp.is_error and "unsupported" in exp.content[0].text
        assert not (tmp_path / "out.jpg").exists()


@pytest.mark.anyio
async def test_a_backend_that_discards_print_projection_from_the_start_refuses_the_edit(image, tmp_path):
    """Opening loads the default profile back through ART, so the profile of such a backend has no
    `[Print Projection]` group: asking for one is refused there, before anything is rendered."""
    backend = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    backend.drop_print_projection_on_apply = True
    config = tmp_path / "config"
    config.mkdir()
    server = build_render(backend, config, PreviewFolder(tmp_path / "previews"))

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        edited = await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        assert edited.is_error and "unsupported" in edited.content[0].text


def test_official_mcp_rejects_backend_that_discards_print_projection(monkeypatch):
    mod = _load_official_mcp()

    def fake_run_cmd(*args, **kwargs):
        if args[0] == "get-version":
            return {
                "version": "9.9.9",
                "print_projection_protocol": 1,
                "print_projection_targets": ["kodak_2383_v1", "agx_neutral_v1"],
                "stage_stats_stages": ["converted", "projection_input", "projected"],
                "export_intents": ["display", "scene_linear"],
            }
        if args[0] == "apply":
            return {}
        if args[0] == "get-params":
            # Silently discarded [Print Projection]!
            return {"params": "[Exposure]\nEnabled=true\n"}
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", fake_run_cmd)
    with pytest.raises(mod.ArtError, match="silently discarded"):
        mod.t_apply_edit({"edit": {"Print Projection": {"Enabled": True, "Target": "kodak_2383_v1"}}})


# -- P2 #17: Relative file:// resolution, save rebasing & UTF-8 under PYTHONUTF8=0 --


@pytest.mark.anyio
async def test_relative_file_b_stock_uri_resolved_before_temp_apply_and_rebased_on_save(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    img = photos / "IMG_1.ARW"
    img.write_bytes(b"raw")
    stock = photos / "L'Étoile 照片.json"
    raw = json.dumps(DEMO_STOCK).encode("utf-8")
    stock.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    # Sidecar uses ART's relative file://B/ URI beside the image.
    sidecar_arp = photos / "IMG_1.ARW.arp"
    sidecar_text = PROFILE_WITH_DRTS.replace("Enabled=false", "Enabled=true").replace(
        "Target=agx_neutral_v1", "Target=custom"
    ).replace(
        "StockURI=", "StockURI=file://B/L%27%C3%89toile%20%E7%85%A7%E7%89%87.json"
    ).replace(
        "StockSHA256=", f"StockSHA256={sha}"
    )
    sidecar_arp.write_text(sidecar_text, encoding="utf-8")

    backend = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    config = tmp_path / "config"
    config.mkdir()
    server = build_render(backend, config, PreviewFolder(tmp_path / "previews"))

    async with Client(server) as client:
        opened = await client.call_tool("open_image", {"path": str(img)})
        assert not opened.is_error, opened.content
        # The temp copy handed to ART must have the resolved absolute path, NOT file://B/...!
        applied_uri = keyfile.unescape(backend.applied[-1][1]["Print Projection"]["StockURI"])
        assert Path(applied_uri) == stock.resolve()

        # Saving sidecar beside the stock rebases cleanly back to file://B/...
        await client.call_tool("edit_profile", {"path": str(img), "adjustments": {"exposure": {"compensation": 0.25}}})
        saved = await client.call_tool("save_sidecar", {"path": str(img)})
        assert not saved.is_error, saved.content
        saved_kf = keyfile.loads(sidecar_arp.read_text(encoding="utf-8"))
        assert saved_kf["Print Projection"]["StockURI"] == "file://B/L%27%C3%89toile%20%E7%85%A7%E7%89%87.json"

        # Pure helper round-trip check.
        resolved = resolve_profile_stock_uris(saved_kf, photos)
        assert Path(keyfile.unescape(resolved["Print Projection"]["StockURI"])) == stock.resolve()
        rebased_elsewhere = rebase_profile_stock_uris(resolved, tmp_path / "other")
        assert Path(keyfile.unescape(rebased_elsewhere["Print Projection"]["StockURI"])) == stock.resolve()


def test_official_mcp_utf8_temp_arp_write_under_pythonutf8_zero(tmp_path):
    """P2 #17: Writing non-ASCII + apostrophe StockURI to temp .arp succeeds under PYTHONUTF8=0."""
    mcp_path = Path(__file__).resolve().parents[2] / "mcp" / "art_mcp_server.py"
    unicode_stock = str(tmp_path / "L'Étoile 照片" / "stock's 膠片.json")
    probe = f"""
import importlib.util, pathlib
spec = importlib.util.spec_from_file_location("mcp_utf8_probe", r"{mcp_path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
captured = []
def fake_run_cmd(*args, **kwargs):
    if args[0] == "get-version":
        return {{"version": "9.9.9", "print_projection_protocol": 1, "print_projection_targets": ["custom"]}}
    if args[0] == "apply":
        captured.append(pathlib.Path(args[-1]).read_text(encoding="utf-8"))
        return {{}}
    if args[0] == "get-params":
        return {{"params": captured[-1]}}
    raise AssertionError(args)
mod.run_cmd = fake_run_cmd
mod.t_apply_edit({{"edit": {{"Print Projection": {{
    "Enabled": True, "Target": "custom", "StockURI": {unicode_stock!r}, "StockSHA256": "a" * 64
}}}}}})
assert "L'Étoile 照片" in captured[-1]
assert "stock's 膠片.json" in captured[-1]
print("UTF8_OK")
"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "0"
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UTF8_OK" in proc.stdout


def test_skill_md_avoids_white_balance_equal_set_pitfall():
    skill_path = Path(__file__).resolve().parents[1] / "skills" / "film-negative" / "SKILL.md"
    text = skill_path.read_text(encoding="utf-8")
    assert "Equal=1" not in text
    assert "agx_neutral_v1" in text
    assert "kodak_2383_v1" in text
    assert "kodak_endura_premier_v1" in text
    assert "projection_input" in text and "projected" in text
    assert "scene_linear" in text


# -- R2 P1 A: Nested-lease & cold-session deadlock regression tests ----------


class _NestedLeaseProbeBackend:
    """Fail-fast ArtBackend proxy that rejects any nested lease on the same
    thread and enforces a non-recursive exclusive lock (matching ServerBackend
    and 1-worker LibArtBackend)."""

    def __init__(self, inner: FakeArtBackend) -> None:
        self._inner = inner
        self.max_workers = 1
        self._lock = threading.Lock()
        self._tls = threading.local()

    @contextmanager
    def session(self, image: Path | None = None):
        depth = getattr(self._tls, "depth", 0)
        if depth > 0:
            raise AssertionError("nested backend lease detected while current thread already holds a lease")
        acquired = self._lock.acquire(timeout=5.0)
        if not acquired:
            raise AssertionError("deadlock detected waiting for non-recursive backend lock")
        self._tls.depth = depth + 1
        try:
            with self._inner.session(image) as eng:
                yield eng
        finally:
            self._tls.depth -= 1
            self._lock.release()

    def run(self, verb: str, *args):
        with self.session() as eng:
            return eng.run(verb, *args)

    def close(self) -> None:
        self._inner.close()


def test_cold_open_enabled_preset_sidecar_and_concurrent_no_nested_lease(tmp_path):
    """R2 P1 A: Cold opens with enabled Print Projection preset, enabled sidecar,
    and concurrent cold requests must never nest leases or deadlock."""
    photos = tmp_path / "photos"
    photos.mkdir()
    img_preset = photos / "IMG_PRESET.ARW"
    img_sidecar = photos / "IMG_SIDECAR.ARW"
    img_c1 = photos / "IMG_C1.ARW"
    img_c2 = photos / "IMG_C2.ARW"
    for p in (img_preset, img_sidecar, img_c1, img_c2):
        p.write_bytes(b"raw")

    enabled_arp_text = (
        "[Print Projection]\n"
        "Version=1\n"
        "Enabled=true\n"
        "Target=kodak_2383_v1\n"
        "View=xenon\n"
    )
    preset_file = tmp_path / "kodak2383.arp"
    preset_file.write_text(enabled_arp_text, encoding="utf-8")

    # (a) Cold open with enabled preset on fail-fast nested-lease probe backend.
    inner_a = FakeArtBackend(default_profile=PROFILE_WITH_DRTS, max_workers=1)
    probe_a = _NestedLeaseProbeBackend(inner_a)
    cfg_a = tmp_path / "cfg_a"
    cfg_a.mkdir()
    sess_a = RenderSession(probe_a, cfg_a, PreviewFolder(tmp_path / "prev_a"))
    assert sess_a.open(img_preset, preset_file) == "profile"
    assert len(inner_a.calls_for("get-version")) == 1

    # (b) Cold open with enabled sidecar on fail-fast nested-lease probe backend.
    (photos / "IMG_SIDECAR.ARW.arp").write_text(
        PROFILE_WITH_DRTS.replace("Enabled=false", "Enabled=true").replace(
            "Target=agx_neutral_v1", "Target=kodak_2393_v1"
        ),
        encoding="utf-8",
    )
    inner_b = FakeArtBackend(default_profile=PROFILE_WITH_DRTS, max_workers=1)
    probe_b = _NestedLeaseProbeBackend(inner_b)
    cfg_b = tmp_path / "cfg_b"
    cfg_b.mkdir()
    sess_b = RenderSession(probe_b, cfg_b, PreviewFolder(tmp_path / "prev_b"))
    assert sess_b.open(img_sidecar) == "sidecar"
    assert len(inner_b.calls_for("get-version")) == 1

    # (c) Two concurrent cold opens + concurrent cold art_version() (tests AB-BA lock ordering).
    inner_c = FakeArtBackend(default_profile=PROFILE_WITH_DRTS, max_workers=1)
    inner_c.verb_delays["get-version"] = 0.03
    inner_c.verb_delays["open"] = 0.02
    probe_c = _NestedLeaseProbeBackend(inner_c)
    cfg_c = tmp_path / "cfg_c"
    cfg_c.mkdir()
    sess_c = RenderSession(probe_c, cfg_c, PreviewFolder(tmp_path / "prev_c"))

    barrier = threading.Barrier(3)

    def _open_c(target: Path) -> str:
        barrier.wait(timeout=5.0)
        return sess_c.open(target, preset_file)

    def _ver_c() -> str:
        barrier.wait(timeout=5.0)
        return sess_c.art_version()

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(_open_c, img_c1)
        f2 = pool.submit(_open_c, img_c2)
        f3 = pool.submit(_ver_c)
        assert f1.result(timeout=10.0) == "profile"
        assert f2.result(timeout=10.0) == "profile"
        assert f3.result(timeout=10.0) == "9.9.9"


# -- R2 P1 D: Protocol bypasses, stronger retention, GUI-style get-version ---


def test_official_mcp_apply_profile_file_enforces_capability_and_retention(monkeypatch, tmp_path):
    mod = _load_official_mcp()
    enabled_arp = tmp_path / "proj.arp"
    enabled_arp.write_text(
        "[Print Projection]\nEnabled=true\nTarget=kodak_2383_v1\nView=xenon\n",
        encoding="utf-8",
    )
    disabled_arp = tmp_path / "disabled.arp"
    disabled_arp.write_text(
        "[Print Projection]\nEnabled=false\nTarget=agx_neutral_v1\n",
        encoding="utf-8",
    )

    # (1) Legacy backend missing print_projection_protocol rejects enabled profile BEFORE apply.
    seen: list[tuple[object, ...]] = []

    def legacy_run_cmd(*args, **kwargs):
        seen.append(args)
        if args[0] == "get-version":
            return {"version": "1.24.0"}
        if args[0] == "apply":
            return {}
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", legacy_run_cmd)
    with pytest.raises(mod.ArtError, match="print_projection_protocol"):
        mod.t_apply_profile({"path": str(enabled_arp)})
    assert all(call[0] != "apply" for call in seen)

    # Disabled Print Projection in a normal .arp still applies cleanly on a legacy backend.
    seen.clear()
    mod.t_apply_profile({"path": str(disabled_arp)})
    assert seen == [("apply", str(disabled_arp))]

    # (2) Stub backend that accepts apply (passing original path to preserve file:// base dir!)
    # but keeps Enabled=true while dropping Target must fail loudly!
    seen.clear()

    def drop_target_run_cmd(*args, **kwargs):
        seen.append(args)
        if args[0] == "get-version":
            return {
                "version": "9.9.9",
                "print_projection_protocol": 1,
                "print_projection_targets": ["kodak_2383_v1", "agx_neutral_v1"],
            }
        if args[0] == "apply":
            return {}
        if args[0] == "get-params":
            return {"params": "[Print Projection]\nEnabled=true\nTarget=agx_neutral_v1\nView=stock\n"}
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", drop_target_run_cmd)
    with pytest.raises(mod.ArtError, match="Target='kodak_2383_v1'"):
        mod.t_apply_profile({"path": str(enabled_arp)})
    # Original file path was passed directly (not copied to temp dir).
    assert ("apply", str(enabled_arp)) in seen


def test_official_mcp_export_profile_override_rejects_legacy_fallback(monkeypatch, tmp_path):
    mod = _load_official_mcp()
    override_arp = tmp_path / "override_2383.arp"
    override_arp.write_text(
        "[Print Projection]\nEnabled=true\nTarget=kodak_2383_v1\nView=xenon\n",
        encoding="utf-8",
    )
    out_jpg = str(tmp_path / "out.jpg")

    # (1) Legacy backend missing print_projection_protocol rejected BEFORE export runs.
    calls: list[tuple[object, ...]] = []

    def legacy_run_cmd(*args, **kwargs):
        calls.append(args)
        if args[0] == "get-version":
            return {"version": "1.24.0"}
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", legacy_run_cmd)
    with pytest.raises(mod.ArtError, match="print_projection_protocol"):
        mod.t_export({"path": out_jpg, "profile": str(override_arp)})
    assert all(c[0] != "export" for c in calls)

    # (2) Stub backend that silently falls back to legacy on export --profile is rejected.
    def fallback_run_cmd(*args, **kwargs):
        if args[0] == "get-version":
            return {
                "version": "9.9.9",
                "print_projection_protocol": 1,
                "print_projection_targets": ["kodak_2383_v1"],
                "export_intents": ["display", "scene_linear"],
            }
        if args[0] == "export":
            return {"file": out_jpg, "width": 64, "height": 48, "effective_drt": "legacy"}
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", fallback_run_cmd)
    with pytest.raises(mod.ArtError, match="refusing silent legacy export"):
        mod.t_export({"path": out_jpg, "profile": str(override_arp)})

    # (3) Honest backend returning full R2 audit fields succeeds and surfaces them.
    def honest_run_cmd(*args, **kwargs):
        if args[0] == "get-version":
            return {
                "version": "9.9.9",
                "print_projection_protocol": 1,
                "print_projection_targets": ["kodak_2383_v1"],
                "export_intents": ["display", "scene_linear"],
            }
        if args[0] == "export":
            return {
                "file": out_jpg,
                "width": 64,
                "height": 48,
                "render_intent": "display",
                "requested_drt": "kodak_2383_v1",
                "effective_drt": "kodak_2383_v1",
                "model_type": "transmission",
                "quality": "lut",
                "working_profile": "Rec2020",
                "output_profile": "RTv2_sRGB",
                "actual_view": "xenon",
                "gamut_compressor_active": True,
                "gamut_compressed": False,
                "gamut_affected_frac": 0.0,
                "gamut_path": "dest_gamut_compressed",
            }
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", honest_run_cmd)
    res = mod.t_export({"path": out_jpg, "profile": str(override_arp)})
    txt = res[0]["text"]
    assert "requested_drt: kodak_2383_v1" in txt
    assert "effective_drt: kodak_2383_v1" in txt
    assert "model_type: transmission" in txt
    assert "quality: lut" in txt
    assert "working_profile: Rec2020" in txt
    assert "gamut_compressor_active: true" in txt
    assert "gamut_compressed: false" in txt
    assert "gamut_affected_frac: 0.0" in txt
    assert "gamut_path: dest_gamut_compressed" in txt


@pytest.mark.anyio
async def test_render_rejects_backend_keeping_enabled_while_dropping_target_sha_or_view(image, tmp_path):
    """R2 P1 D: Backend keeping Enabled=true while dropping Target, StockSHA256,
    or non-default View must fail retention verification."""
    # Case 1: drops Target
    backend = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    backend.drop_print_projection_keys_on_apply = {"Target"}
    cfg = tmp_path / "cfg_target"
    cfg.mkdir()
    server = build_render(backend, cfg, PreviewFolder(tmp_path / "prev_target"))
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        prev = await client.call_tool("render_preview", {"path": str(image)})
        assert prev.is_error and "Target='kodak_2383_v1'" in prev.content[0].text

    # Case 2: drops StockSHA256 on custom target
    backend2 = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    backend2.drop_print_projection_keys_on_apply = {"StockSHA256"}
    cfg2 = tmp_path / "cfg_sha"
    cfg2.mkdir()
    server2 = build_render(backend2, cfg2, PreviewFolder(tmp_path / "prev_sha"))
    async with Client(server2) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool(
            "edit_profile",
            {
                "path": str(image),
                "adjustments": {
                    "print_projection": {
                        "enabled": True,
                        "target": "custom",
                        "stock_uri": str(tmp_path / "demo.json"),
                        "stock_sha256": "a" * 64,
                        "view": "fixed",
                    }
                },
            },
        )
        prev2 = await client.call_tool("render_preview", {"path": str(image)})
        assert prev2.is_error and "StockSHA256" in prev2.content[0].text

    # Case 3: drops non-default View
    backend3 = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    backend3.drop_print_projection_keys_on_apply = {"View"}
    cfg3 = tmp_path / "cfg_view"
    cfg3.mkdir()
    server3 = build_render(backend3, cfg3, PreviewFolder(tmp_path / "prev_view"))
    async with Client(server3) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool(
            "edit_profile",
            {
                "path": str(image),
                "adjustments": {
                    "print_projection": {
                        "enabled": True,
                        "target": "kodak_endura_premier_v1",
                        "view": "d65",
                    }
                },
            },
        )
        prev3 = await client.call_tool("render_preview", {"path": str(image)})
        assert prev3.is_error and "View='d65'" in prev3.content[0].text


@pytest.mark.anyio
async def test_gui_style_get_version_rejects_scene_linear_and_projection_stages(image, tmp_path, monkeypatch):
    """R2 P1 D: GUI-style get-version advertising only export_intents=['display']
    and stage_stats_stages=['converted'] rejects scene_linear and projection stages."""
    backend = FakeArtBackend(default_profile=PROFILE_WITH_DRTS)
    backend.export_intents = ["display"]
    backend.stage_stats_stages = ["converted"]
    cfg = tmp_path / "cfg_gui"
    cfg.mkdir()
    server = build_render(backend, cfg, PreviewFolder(tmp_path / "prev_gui"))

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool(
            "edit_profile",
            {
                "path": str(image),
                "raw_edits": [{"group": "Color Management", "key": "OutputProfile", "value": "(none)"}],
            },
        )
        exp_lin = await client.call_tool(
            "export_image",
            {
                "path": str(image),
                "output": str(tmp_path / "lin.tif"),
                "format": "tiff",
                "bit_depth": 32,
                "render_intent": "scene_linear",
            },
        )
        assert exp_lin.is_error and "unsupported" in exp_lin.content[0].text

        for stage in ("projection_input", "projected"):
            st = await client.call_tool("image_stats", {"path": str(image), "stage": stage})
            assert st.is_error and "unsupported" in st.content[0].text

        # Display export and converted stage still succeed.
        ok_conv = await client.call_tool("image_stats", {"path": str(image), "stage": "converted"})
        assert not ok_conv.is_error, ok_conv.content
        ok_disp = await client.call_tool(
            "export_image",
            {"path": str(image), "output": str(tmp_path / "disp.jpg"), "format": "jpeg"},
        )
        assert not ok_disp.is_error, ok_disp.content

    # Official MCP server also enforces GUI-style capabilities.
    mod = _load_official_mcp()

    def gui_run_cmd(*args, **kwargs):
        if args[0] == "get-version":
            return {
                "version": "9.9.9",
                "print_projection_protocol": 1,
                "print_projection_targets": ["kodak_2383_v1"],
                "export_intents": ["display"],
                "stage_stats_stages": ["converted"],
            }
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", gui_run_cmd)
    with pytest.raises(mod.ArtError, match="export intent 'scene_linear'"):
        mod.t_export({"path": str(tmp_path / "lin2.tif"), "format": "tif", "render_intent": "scene_linear"})
    with pytest.raises(mod.ArtError, match="stage-stats stage 'projected'"):
        mod.t_stage_stats({"stage": "projected"})
    with pytest.raises(mod.ArtError, match="stage-stats stage 'projection_input'"):
        mod.t_stage_stats({"stage": "projection_input"})


# -- R2 P2 F: Deterministic image context & exact-file grants ----------------


class _PooledSlotOrderBackend:
    """Two-slot pooled ArtBackend whose idle slot order can be explicitly
    reversed to verify validate-print-stock never depends on which slot is leased."""

    def __init__(self) -> None:
        self.max_workers = 2
        self._inner = FakeArtBackend(default_profile=PROFILE_WITH_DRTS, max_workers=2)
        from fake_backend import _FakeSessionHandle

        self._slots = [_FakeSessionHandle(self._inner), _FakeSessionHandle(self._inner)]
        self.validate_calls: list[tuple[str, ...]] = []

    def reverse_idle_pool(self) -> None:
        self._slots.reverse()

    @contextmanager
    def session(self, image: Path | None = None):
        # Always pop from the front (ignoring image hint!) so reversed pool order
        # would lease the WRONG slot if validate-print-stock did not pass --image.
        slot = self._slots.pop(0)

        class _Proxy:
            max_workers = 2

            def run(_self, verb: str, *args):
                if verb == "validate-print-stock":
                    self.validate_calls.append(tuple(str(a) for a in args))
                return slot.run(verb, *args)

            @contextmanager
            def session(_self, image: Path | None = None):
                yield _self

            def close(_self) -> None:
                pass

        try:
            yield _Proxy()
        finally:
            self._slots.append(slot)

    def run(self, verb: str, *args):
        with self.session() as eng:
            return eng.run(verb, *args)

    def close(self) -> None:
        self._inner.close()


@pytest.mark.anyio
async def test_validate_print_stock_deterministic_with_two_images_in_reversed_pool_order(
    tmp_path, stock_file, monkeypatch
):
    """R2 P2 F: Two open images in different folders with reversed idle pool order
    must yield identical deterministic authorization via explicit `--image` and
    exact-file `--attach` grants (never widening attached files to parent dirs)."""
    monkeypatch.delenv("ART_PRINT_STOCK_ROOTS", raising=False)
    monkeypatch.delenv("ART_PRINT_STOCK_ATTACHED", raising=False)
    raw_bytes = stock_file[0].read_bytes()
    expected_sha = stock_file[1]

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_ext = tmp_path / "dir_ext"
    for d in (dir_a, dir_b, dir_ext):
        d.mkdir()
    img_a = dir_a / "a.arw"
    img_b = dir_b / "b.arw"
    img_a.write_bytes(b"raw-a")
    img_b.write_bytes(b"raw-b")
    stock_a = dir_a / "stock_a.json"
    stock_b = dir_b / "stock_b.json"
    attached_stock = dir_ext / "attached.json"
    sibling_stock = dir_ext / "sibling.json"
    for target in (stock_a, stock_b, attached_stock, sibling_stock):
        target.write_bytes(raw_bytes)

    backend = _PooledSlotOrderBackend()
    cfg = tmp_path / "cfg_pool"
    cfg.mkdir()
    server = build_render(backend, cfg, PreviewFolder(tmp_path / "prev_pool"))

    async with Client(server) as client:
        assert not (await client.call_tool("open_image", {"path": str(img_a)})).is_error
        assert not (await client.call_tool("open_image", {"path": str(img_b)})).is_error

        # Test both natural pool order and explicitly reversed pool order.
        for _pass in range(2):
            ok_a = await client.call_tool("validate_print_stock", {"path": str(stock_a), "image": str(img_a)})
            assert not ok_a.is_error and ok_a.structured_content["sha256"] == expected_sha
            assert "--image" in backend.validate_calls[-1]
            assert str(img_a.resolve()) in backend.validate_calls[-1]

            deny_b_with_a = await client.call_tool("validate_print_stock", {"path": str(stock_b), "image": str(img_a)})
            assert deny_b_with_a.is_error and "outside authorized roots" in deny_b_with_a.content[0].text

            ok_b = await client.call_tool("validate_print_stock", {"path": str(stock_b), "image": str(img_b)})
            assert not ok_b.is_error and ok_b.structured_content["sha256"] == expected_sha
            assert "--image" in backend.validate_calls[-1]
            assert str(img_b.resolve()) in backend.validate_calls[-1]

            deny_a_with_b = await client.call_tool("validate_print_stock", {"path": str(stock_a), "image": str(img_b)})
            assert deny_a_with_b.is_error and "outside authorized roots" in deny_a_with_b.content[0].text

            # Without explicit image when two images are open, neither folder is implicitly guessed.
            ambiguous = await client.call_tool("validate_print_stock", {"path": str(stock_a)})
            assert ambiguous.is_error and "outside authorized roots" in ambiguous.content[0].text

            backend.reverse_idle_pool()

        # Exact-file attachment allows ONLY attached.json (forwards --attach) and rejects sibling.json!
        monkeypatch.setenv("ART_PRINT_STOCK_ATTACHED", str(attached_stock))
        ok_att = await client.call_tool("validate_print_stock", {"path": str(attached_stock)})
        assert not ok_att.is_error and ok_att.structured_content["sha256"] == expected_sha
        assert "--attach" in backend.validate_calls[-1]
        assert os.path.realpath(str(attached_stock)) in backend.validate_calls[-1]

        deny_sib = await client.call_tool("validate_print_stock", {"path": str(sibling_stock)})
        assert deny_sib.is_error and "outside authorized roots" in deny_sib.content[0].text


def test_official_mcp_validate_print_stock_exact_attach_and_image_context(monkeypatch, tmp_path):
    mod = _load_official_mcp()
    monkeypatch.delenv("ART_PRINT_STOCK_ROOTS", raising=False)
    monkeypatch.delenv("ART_PRINT_STOCK_ATTACHED", raising=False)

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_ext = tmp_path / "dir_ext"
    for d in (dir_a, dir_b, dir_ext):
        d.mkdir()
    img_a = dir_a / "a.arw"
    img_b = dir_b / "b.arw"
    img_a.write_bytes(b"a")
    img_b.write_bytes(b"b")
    stock_a = dir_a / "stock_a.json"
    stock_b = dir_b / "stock_b.json"
    att = dir_ext / "attached.json"
    sib = dir_ext / "sibling.json"
    for f in (stock_a, stock_b, att, sib):
        f.write_text(json.dumps(DEMO_STOCK), encoding="utf-8")

    seen: list[tuple[object, ...]] = []

    def fake_run_cmd(*args, **kwargs):
        seen.append(args)
        if args[0] == "get-files":
            return [str(img_a), str(img_b)]
        if args[0] == "validate-print-stock":
            return {"valid": True, "id": "demo", "sha256": "a" * 64}
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(mod, "run_cmd", fake_run_cmd)

    # Active visible image (files[0] = img_a) authorizes stock_a and forwards --image, rejects stock_b!
    res_a = mod.t_validate_print_stock({"path": str(stock_a)})
    assert json.loads(res_a[0]["text"])["valid"] is True
    assert seen[-1] == ("validate-print-stock", os.path.realpath(str(stock_a)), "--image", os.path.realpath(str(img_a)))

    with pytest.raises(mod.ArtError, match="outside authorized roots"):
        mod.t_validate_print_stock({"path": str(stock_b)})

    # Explicit image=img_b authorizes stock_b and forwards --image img_b.
    res_b = mod.t_validate_print_stock({"path": str(stock_b), "image": str(img_b)})
    assert json.loads(res_b[0]["text"])["valid"] is True
    assert seen[-1] == ("validate-print-stock", os.path.realpath(str(stock_b)), "--image", os.path.realpath(str(img_b)))

    # Exact attachment authorizes ONLY att (forwards --attach), rejects sibling!
    monkeypatch.setenv("ART_PRINT_STOCK_ATTACHED", str(att))
    res_att = mod.t_validate_print_stock({"path": str(att)})
    assert json.loads(res_att[0]["text"])["valid"] is True
    assert seen[-1] == ("validate-print-stock", os.path.realpath(str(att)), "--attach", os.path.realpath(str(att)))

    with pytest.raises(mod.ArtError, match="outside authorized roots"):
        mod.t_validate_print_stock({"path": str(sib)})


# -- R2 P2 J: Honest export audit fields pass-through ------------------------


@pytest.mark.anyio
async def test_export_forwards_honest_audit_fields_in_render(render, image, tmp_path):
    server, backend = render
    backend.gamut_affected_frac_override = 0.0
    out_jpg = tmp_path / "neutral_display.jpg"

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        await client.call_tool(
            "edit_profile",
            {"path": str(image), "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}}},
        )
        res = await client.call_tool(
            "export_image",
            {"path": str(image), "output": str(out_jpg), "format": "jpeg"},
        )
        assert not res.is_error, res.content
        meta = res.structured_content
        assert meta["requested_drt"] == "kodak_2383_v1"
        assert meta["effective_drt"] == "kodak_2383_v1"
        assert meta["model_type"] == "transmission"
        assert meta["quality"] == "lut"
        assert meta["working_profile"] == "Rec2020"
        assert meta["gamut_compressor_active"] is True
        assert meta["gamut_compressed"] is False
        assert meta["gamut_affected_frac"] == 0.0
        assert meta["gamut_path"] == "dest_gamut_compressed"


def test_export_forwards_honest_audit_fields_in_axi(axi, image, tmp_path):
    run, axi_backend = axi
    axi_backend.gamut_affected_frac_override = 0.0
    axi_out = tmp_path / "axi_neutral.jpg"
    assert run("open", image)[0] == 0
    assert run("edit", image, "--adjust", '{"print_projection":{"enabled":true,"target":"kodak_2383_v1"}}')[0] == 0
    code, out = run("export", image, "--out", axi_out)
    assert code == 0, out
    assert "requested_drt: kodak_2383_v1" in out
    assert "model_type: transmission" in out
    assert "quality: lut" in out
    assert "working_profile: Rec2020" in out
    assert "gamut_compressor_active: true" in out
    assert "gamut_compressed: false" in out
    assert "gamut_affected_frac: 0" in out
    assert "gamut_path: dest_gamut_compressed" in out
