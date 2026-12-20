import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest
from fake_backend import FakeArtBackend
from PIL import Image

from art_mcp.axi import cli
from art_mcp.axi.core import cli_errors
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "film-negative" / "scripts" / "preflight.py"
spec = importlib.util.spec_from_file_location("film_preflight", SCRIPT)
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)
tiff_endpoints = preflight.tiff_endpoints


@pytest.fixture
def backend():
    return FakeArtBackend(frame_size=(128, 64))


@pytest.fixture
def axi(tmp_path, monkeypatch, backend):
    reports = []
    monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "axi"))
    monkeypatch.setattr(cli, "emit", reports.append)
    monkeypatch.setattr(preflight, "emit", reports.append)

    def factory(ctx):
        return RenderSession(
            backend, tmp_path, StatePreviews(ctx.home / "previews"),
            store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
        )  # fmt: skip

    def run(command, *args):
        """`preflight` is the skill script; any other command is art-axi's."""
        argv = [str(a) for a in args]
        code = preflight.main(argv, factory) if command == "preflight" else cli.run([command, *argv], factory)
        return code, reports.pop()

    return run


@pytest.fixture
def scan(tmp_path, backend):
    path = tmp_path / "scan.tif"
    image = Image.new("RGB", (128, 64), (100, 110, 120))
    image.paste((255, 200, 190), (0, 0, 8, 64))
    image.save(path)
    backend.metadata_by_path[str(path)] = {}
    return path


def codes(stage):
    return {warning["code"] for warning in stage.get("warnings", [])}


def test_unlabelled_scan_keeps_file_endpoints_and_source_trc_separate(axi, scan, backend, tmp_path):
    backend.resolved_input_trc = "srgb_fallback"
    backend.embedded_icc = False
    original = hashlib.sha256(scan.read_bytes()).digest()
    code, out = axi("preflight", scan, "--spot", "32,32,8")
    assert code == 0
    [frame] = out["frames"]
    assert frame["profile_from"] == "default"
    assert frame["snr"] == "unknown"
    stages = frame["stages"]
    assert stages["raw"]["status"] == "unknown"
    assert stages["file"]["sample_count"] == 128 * 64
    assert [c["high_frac"] for c in stages["file"]["channels"]] == [1 / 16, 0, 0]
    assert stages["file"]["warnings"][0]["channels"] == ["r"]
    assert stages["input_trc"]["resolved_input_trc"] == "srgb_fallback"
    assert stages["input_trc"]["embedded_icc"] is False
    assert "srgb_fallback" in codes(stages["input_trc"])
    assert stages["source"]["space"] == "input"
    assert stages["source"]["unit"] == "linear_65535"
    assert stages["source"]["spots"][0]["size"] == 8
    assert stages["source"]["uniformity"]["status"] == "unknown"
    assert not (tmp_path / "scan.tif.arp").exists()
    assert not DiskStore(tmp_path / "axi").all()
    assert hashlib.sha256(scan.read_bytes()).digest() == original


def test_image_roi_excludes_highlight_at_perforation(axi, scan):
    code, out = axi("preflight", scan, "--file-region", "8,0,120,64", "--display", "--size", "64")
    assert code == 0
    stages = out["frames"][0]["stages"]
    assert stages["file"]["region"]["xywh"] == [8, 0, 120, 64]
    assert stages["file"]["sample_count"] == 120 * 64
    assert all(c["high_count"] == 0 for c in stages["file"]["channels"])
    assert not codes(stages["file"])
    assert stages["display"]["unit"] == "display_code"
    assert stages["display"]["region"] == "whole working crop"
    assert stages["converted"]["status"] == "not_requested"


def test_uniform_reference_estimates_density_span_only_for_marked_spots(axi, scan):
    code, out = axi("preflight", scan, "--spot", "100,40,8", "--uniform-spot", "40,32,8", "--uniform-spot", "32,32,8")
    assert code == 0
    source = out["frames"][0]["stages"]["source"]
    assert [row["uniform_reference"] for row in source["spots"]] == [False, True, True]
    channels = source["uniformity"]["channels"]
    assert channels[0]["density_span"] == pytest.approx(-math.log10(0.8))
    assert channels[1]["density_span"] == channels[2]["density_span"] == 0
    # The span is a measurement; only a tolerance the caller gives turns it into a warning.
    assert "tolerance" not in source["uniformity"] and "warnings" not in source
    _, out = axi("preflight", scan, "--uniform-spot", "40,32,8", "--uniform-spot", "32,32,8",
                 "--density-tolerance", "0.05")
    source = out["frames"][0]["stages"]["source"]
    assert source["uniformity"]["tolerance"] == 0.05
    assert source["warnings"][0]["channels"] == ["r"]


def test_float_tiff_and_open_domain_highlights_have_no_clip_warning(axi, tmp_path, backend):
    path = tmp_path / "open.tif"
    Image.new("F", (128, 64), 1.5).save(path)
    backend.metadata_by_path[str(path)] = {}
    backend.stage_stats_overrides = {
        "film": "namicolor",
        "any_above_one_frac": 0.5,
        "channels": [{"max": 98000, "above_one_frac": 0.5}, {}, {}],
    }
    code, out = axi("preflight", path, "--converted", "--size", "0", "--region", "0.1,0.2,0.3,0.4")
    assert code == 0
    stages = out["frames"][0]["stages"]
    assert stages["file"]["status"] == "unknown"
    assert "Floating-point" in stages["file"]["reason"]
    stage = stages["converted"]
    assert stage["max_size"] == 0
    assert stage["region"] == {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4}
    assert stage["channels"][0]["above_one_frac"] == 0.5
    assert stage["channels"][0]["floor_hit_frac"] == 0
    assert not codes(stage)


def test_converted_floor_and_nonfinite_use_stage_evidence(axi, scan, backend):
    backend.stage_stats_overrides = {
        "film": "namicolor",
        "channels": [{}, {"floor_hit_frac": 0.25}, {"nonfinite": 9}],
    }
    code, out = axi("preflight", scan, "--converted")
    assert code == 0
    stage = out["frames"][0]["stages"]["converted"]
    assert stage["channels"][1]["floor_hit_frac"] == 0.25
    assert stage["channels"][2]["nonfinite"] == 9
    assert {w["code"]: w["channels"] for w in stage["warnings"]} == {
        "converted_floor_hit_frac": ["g"],
        "converted_nonfinite": ["b"],
    }
    backend.stage_stats_overrides["film"] = "disabled"
    _, out = axi("preflight", scan, "--converted")
    stage = out["frames"][0]["stages"]["converted"]
    assert stage["floor_status"] == "not_applicable"
    assert all(c["floor_hit_frac"] is None for c in stage["channels"])


def test_missing_optional_stats_remain_unknown(axi, scan, backend):
    backend.stage_stats_stages = []
    backend.spots_mode = "unsupported"
    code, out = axi("preflight", scan, "--converted", "--spot", "32,32,8")
    assert code == 0
    stages = out["frames"][0]["stages"]
    assert (stages["source"]["status"], stages["source"]["code"]) == ("unknown", "unsupported")
    assert (stages["converted"]["status"], stages["converted"]["code"]) == ("unknown", "unsupported")
    assert stages["file"]["status"] == "measured"


def test_roll_preserves_per_frame_and_stage_failures(axi, tmp_path, scan, backend):
    roll = tmp_path / "roll"
    roll.mkdir()
    ready = scan.rename(roll / "02.tif")
    backend.metadata_by_path[str(ready)] = {}
    (roll / "01.tif").write_bytes(b"not a TIFF")
    (roll / "02.tif.arp.bak").write_text("old sidecar")
    code, out = axi("preflight", roll, roll / "03.ARW", "--spot", "2,2,8", "--display")
    assert code == 1
    assert out["failed"] == 3
    bad, good, missing = out["frames"]
    assert [f["path"].rsplit("/", 1)[1] for f in (bad, good, missing)] == ["01.tif", ready.name, "03.ARW"]
    assert bad["stages"]["file"]["status"] == "error"
    assert good["stages"]["source"]["code"] == "out_of_range"
    assert good["stages"]["file"]["status"] == good["stages"]["display"]["status"] == "measured"
    assert missing["stages"]["file"]["code"] == "not_found"
    code, out = axi("preflight", roll, roll / "03.ARW")
    assert code == 1 and out["failed"] == 2
    assert out["frames"][1]["status"] == "ok"


def test_uses_working_snapshot_without_modifying_sidecar_or_state(axi, scan, tmp_path):
    sidecar = scan.with_suffix(".tif.arp")
    sidecar.write_text("[Color Management]\nInputProfile=(none)\n")
    original = sidecar.read_bytes()
    code, out = axi("preflight", scan)
    assert code == 0
    assert out["frames"][0]["profile_from"] == "sidecar"
    assert axi("open", scan)[0] == 0
    assert axi("edit", scan, "--set", "Color Management/InputProfile=(embedded)")[0] == 0
    state = DiskStore(tmp_path / "axi")
    before = state.get(scan)
    code, out = axi("preflight", "--all")
    assert code == 0
    [frame] = out["frames"]
    assert frame["profile_from"] == "working"
    assert frame["stages"]["input_trc"]["input_profile"] == "(embedded)"
    assert state.get(scan).changes.profile == before.changes.profile
    assert sidecar.read_bytes() == original


@pytest.mark.parametrize(
    "args",
    [
        ("--file-region", "0,0,8,0"),
        ("--spot", "32,32,1"),
        ("--density-tolerance", "nan"),
        ("--display", "--size", "0"),
        ("--region", "0.1,0.2,0.3,0.4"),
    ],
)
def test_usage_errors(axi, scan, args):
    code, out = axi("preflight", scan, *args)
    assert code == 2
    assert out["code"] == "usage"


def test_art_axi_has_no_preflight_command():
    assert "preflight" not in cli.COMMANDS


def test_grayscale_tiff_preserves_16bit_endpoints(tmp_path):
    path = tmp_path / "gray16.tif"
    image = Image.new("I;16", (4, 1))
    image.putdata([0, 1, 65534, 65535])
    image.save(path)
    data = tiff_endpoints(path, None)
    assert data["high_code"] == 65535
    assert data["channels"] == [{"ch": "gray", "low_count": 1, "high_count": 1, "low_frac": 0.25, "high_frac": 0.25}]


def test_rgb16_tiff_with_and_without_optional_decoder(tmp_path, monkeypatch):
    tifffile = pytest.importorskip("tifffile")
    np = pytest.importorskip("numpy")
    path = tmp_path / "rgb16.tif"
    tifffile.imwrite(path, np.array([[[65535, 65534, 0], [65534, 65534, 1]]], dtype="uint16"), photometric="rgb")
    data = tiff_endpoints(path, None)
    assert [c["high_count"] for c in data["channels"]] == [1, 0, 0]
    assert [c["low_count"] for c in data["channels"]] == [0, 0, 1]
    monkeypatch.setitem(sys.modules, "tifffile", None)
    data = tiff_endpoints(path, None)
    assert data["status"] == "unknown"
    assert "tifffile" in data["reason"]


def test_float_rgb_tiff_reports_unknown_instead_of_a_decoder_error(tmp_path):
    tifffile = pytest.importorskip("tifffile")
    np = pytest.importorskip("numpy")
    path = tmp_path / "float-rgb.tif"
    tifffile.imwrite(path, np.full((8, 8, 3), 1.5, dtype="float32"), photometric="rgb")
    data = tiff_endpoints(path, None)
    assert data["bits_per_sample"] == [32, 32, 32]
    assert data["status"] == "unknown"
    assert "Floating-point" in data["reason"]
    assert "channels" not in data


def test_report_json_contains_complete_result_with_per_frame_failures(axi, scan, tmp_path):
    missing = tmp_path / "missing.ARW"
    sidecar_arg = tmp_path / "skip.arp"
    args = ("preflight", scan, missing, sidecar_arg, "--converted")
    default_code, default = axi(*args)
    assert default_code == 1
    assert not list(tmp_path.glob("*.json"))
    report = tmp_path / "preflight.json"
    code, emitted = axi(*args, "--report-json", report)
    assert code == default_code and emitted == default
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result == cli_errors(default)
    assert result["failed"] == 1 and result["skipped"]
    assert [frame["status"] for frame in result["frames"]] == ["ok", "error"]
    assert result["frames"][1]["stages"]["file"]["code"] == "not_found"


def test_report_json_serializes_unavailable_nan_as_null(axi, scan, tmp_path, backend):
    backend.stage_stats_overrides = {"channels": [{"max": math.nan, "nonfinite": 2}]}
    report = tmp_path / "preflight.json"
    code, _ = axi("preflight", scan, "--converted", "--report-json", report)
    assert code == 0
    result = json.loads(report.read_text(encoding="utf-8"))
    channel = result["frames"][0]["stages"]["converted"]["channels"][0]
    assert channel["max"] is None and channel["nonfinite"] == 2


def test_report_json_protects_inputs_sidecars_and_existing_files(axi, scan, tmp_path):
    sidecar = scan.with_suffix(".tif.arp")
    sidecar.write_text("[Color Management]\nInputProfile=(none)\n")
    report = tmp_path / "preflight.json"
    report.write_bytes(b"existing report")
    for target in (scan, sidecar, report):
        previous = target.read_bytes()
        code, error = axi("preflight", scan, "--report-json", target)
        assert code == 1 and error["code"] == "exists"
        assert target.read_bytes() == previous
    missing = tmp_path / "missing.tif"
    code, error = axi("preflight", scan, missing, "--report-json", missing)
    assert code == 1 and error["code"] == "exists"
    assert not missing.exists()
    assert not list(tmp_path.glob(".art-preflight-*"))


def test_report_json_rejects_dangling_symlink(axi, scan, tmp_path):
    target = tmp_path / "target.json"
    link = tmp_path / "link.json"
    try:
        link.symlink_to(target)
    except OSError as e:
        pytest.skip(f"symlink creation unavailable: {e}")
    code, error = axi("preflight", scan, "--report-json", link)
    assert code == 1 and "error" in error
    assert link.is_symlink()
    assert not target.exists()


def test_failed_report_write_leaves_no_partial_result(axi, scan, tmp_path, monkeypatch):
    report = tmp_path / "preflight.json"
    code, error = axi("preflight", scan, "--report-json", tmp_path / "absent" / report.name)
    assert code == 1 and error["code"] == "report_write_failed"

    def fail_after_write(staged, data):
        with staged.open("wb") as stream:
            stream.write(data[:20])
        raise OSError("simulated disk full")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", fail_after_write)
        code, error = axi("preflight", scan, "--report-json", report)
    assert code == 1 and error["code"] == "report_write_failed"
    assert "simulated disk full" in error["error"]
    assert not report.exists()
    assert not list(tmp_path.glob(".art-preflight-*"))
    assert axi("preflight", scan, "--report-json", report)[0] == 0
