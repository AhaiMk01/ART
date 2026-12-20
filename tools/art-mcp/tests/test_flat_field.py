import hashlib
import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

tifffile = pytest.importorskip("tifffile")
SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "film-negative" / "scripts" / "flat_field.py"


def write(root, name, data, **options):
    path = root / f"{name}.tif"
    tifffile.imwrite(path, data, photometric="rgb" if data.ndim == 3 else "minisblack", **options)
    return path


def icc(gamma):
    """A minimal matrix/TRC profile body: three `curv` tags holding one u8Fixed8 gamma."""
    curve = b"curv" + bytes(4) + struct.pack(">IH", 1, round(gamma * 256)) + bytes(2)
    table = b"".join(struct.pack(">4sII", tag, 168 + 16 * i, 14) for i, tag in enumerate((b"rTRC", b"gTRC", b"bTRC")))
    return bytes(128) + struct.pack(">I", 3) + table + curve * 3


def invoke(source, output, *args, prior="none", black="negligible", confirm=True):
    cmd = [sys.executable, SCRIPT, source, "--out", output, "--capture-id", "synthetic-rig",
           "--prior-flat", prior, "--black-level", black, "--stray-light", "untreated", *args]
    if confirm:
        cmd.append("--confirm-matched-linear")
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def success(result):
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def expect_failure(result, match):
    assert result.returncode == 2, result.stderr
    assert match in result.stderr
    return json.loads(result.stderr) if result.stderr.startswith("{") else None


def test_independent_uniform_and_near_base_shadow_stay_distinct(tmp_path):
    y, x = np.mgrid[-20:21, -30:31]
    response = 1 - ((x / 30) ** 2 + (y / 20) ** 2)[..., None] * np.array([0.10, 0.13, 0.16])
    dark = 0.012 + (x + 30)[..., None] * np.array([1e-5, 2e-5, 4e-5])
    bare_level = np.array([0.56, 0.61, 0.65])
    # A separate exposure of a uniform target with a different level and independent measurement noise.
    noise = np.random.default_rng(11).normal(0, 0.00008, size=response.shape)
    uniform = np.array([0.28, 0.35, 0.41]) * response + dark + noise
    # Thin negative with two real shadow levels, identical at two locations of different illumination.
    base = np.array([0.30, 0.22, 0.16])
    truth = np.broadcast_to(base, response.shape).copy()
    truth[3:5, 3:5] = truth[18:20, 33:35] = base * 10 ** (-0.015)
    truth[5:7, 3:5] = truth[20:22, 33:35] = base * 10 ** (-0.045)
    source = write(tmp_path, "negative", (truth * response + dark).astype("float32"))
    flat = write(tmp_path, "bare", (bare_level * response + dark).astype("float32"))
    dark_path = write(tmp_path, "dark", dark.astype("float32"))
    independent = write(tmp_path, "uniform", uniform.astype("float32"))
    output = tmp_path / "corrected.tiff"
    args = ("--flat", flat, "--dark", dark_path, "--uniform", independent,
            "--clip-level", "1", "--region", "30,20,1,1")

    report = success(invoke(source, output, *args, black="subtract-dark"))

    data = tifffile.imread(output)
    assert data.dtype == np.float32
    np.testing.assert_allclose(data, truth, atol=5e-8, rtol=0)
    np.testing.assert_allclose(np.log10(data[0, 0] / data[3, 3]), 0.015, atol=1e-7)
    np.testing.assert_allclose(np.log10(data[3, 3] / data[5, 3]), 0.030, atol=1e-7)
    validation = report["uniform_validation"]
    before = np.array(list(validation["before"]["corner_minus_center_density_d"].values()))
    after = np.array(list(validation["after"]["corner_minus_center_density_d"].values()))
    assert before.min() > 0.075
    assert np.abs(after).max() < 0.0002
    assert report["normalization"]["flat_median_linear"] == pytest.approx(bare_level)
    assert report["output"]["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert report["source"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert json.loads((tmp_path / "corrected.tiff.json").read_text()) == report

    second = write(tmp_path, "negative-lower-exposure", (truth * response * 0.7 + dark).astype("float32"))
    next_output = tmp_path / "next.tif"
    next_report = success(invoke(second, next_output, *args, black="subtract-dark"))
    assert next_report["normalization"] == report["normalization"]
    np.testing.assert_allclose(tifffile.imread(next_output), truth * 0.7, atol=5e-8, rtol=0)


def test_per_band_flats_map_to_native_band_and_preserve_open_domain(tmp_path):
    y, x = np.mgrid[-4:5, -5:6]
    response = np.stack((1 + x * 0.08, 1 - y * 0.1, 1 - x * 0.08), axis=-1)
    truth = np.broadcast_to([-0.013, 0.40, 1.45], response.shape)
    source = write(tmp_path, "bands", (truth * response).astype("float32"))
    flats = [write(tmp_path, band, (response[..., i] * scale).astype("float32"))
             for i, (band, scale) in enumerate(zip("RGB", [0.21, 0.47, 0.65], strict=True))]
    output = tmp_path / "corrected.tif"
    report = success(invoke(source, output, "--flat-rgb", *flats, "--clip-level", "2.5"))
    np.testing.assert_allclose(tifffile.imread(output), truth, atol=2e-7)
    assert list(report["flats"]) == list("RGB")
    assert report["samples"]["after_spatial_correction"]["nonpositive_samples"] == [99, 0, 0]
    assert report["samples"]["after_spatial_correction"]["above_one_samples"] == [0, 0, 99]
    assert report["source_at_or_above_clip_samples"] == [0, 0, 0]


def test_constant_flat_uint16_keeps_source_and_reports_file_endpoint(tmp_path):
    raw = np.arange(25, dtype=np.uint16).reshape(5, 5) * 100
    raw[0, 0] = 65535
    source = write(tmp_path, "negative", raw)
    flat = write(tmp_path, "constant", np.full((5, 5), 29000, dtype=np.uint16))
    output = tmp_path / "corrected.tif"
    report = success(invoke(source, output, "--flat", flat))
    np.testing.assert_array_equal(tifffile.imread(output), (raw / 65535).astype(np.float32))
    assert report["normalization"]["multiplier_min"] == [1.0]
    assert report["source_at_or_above_clip_samples"] == [1]
    assert report["warnings"]

    rerun = tmp_path / "corrected-again.tif"
    expect_failure(invoke(output, rerun, "--flat", flat), "already spatially flat-field corrected")
    assert not rerun.exists()


@pytest.mark.parametrize(("value", "problem"), [(0, "near_zero"), (0.001, "near_zero"),
                                                (np.nan, "nonfinite"), (np.inf, "nonfinite"),
                                                (0.7, "saturated")])
def test_invalid_flat_reports_sample_count_and_location(tmp_path, value, problem):
    source = write(tmp_path, "negative", np.full((8, 9), 0.2, dtype="float32"))
    invalid = np.full((8, 9), 0.5, dtype="float32")
    invalid[1, 4] = value
    flat = write(tmp_path, "flat", invalid)
    output = tmp_path / "corrected.tif"
    error = expect_failure(invoke(source, output, "--flat", flat, "--clip-level", "0.7"), problem)
    assert error["invalid_regions"][problem] == {"samples_per_channel": [1], "bounds_xywh": [4, 1, 1, 1]}
    assert not output.exists()
    assert not output.with_suffix(".tif.json").exists()


def test_controls_reject_missing_evidence_and_duplicate_dark_subtraction(tmp_path):
    data = np.full((8, 9), 0.2, dtype="float32")
    source = write(tmp_path, "source", data)
    flat = write(tmp_path, "flat", data * 2)
    dark = write(tmp_path, "dark", data / 4)
    out = tmp_path / "output.tif"
    args = ("--flat", flat, "--clip-level", "1")
    expect_failure(invoke(source, out, *args, confirm=False), "--confirm-matched-linear")
    expect_failure(invoke(source, out, *args, prior="applied"), "prior spatial correction")
    expect_failure(invoke(source, out, *args, prior="unknown"), "prior spatial correction")
    expect_failure(invoke(source, out, *args, black="subtract-dark"), "--dark is required")
    expect_failure(invoke(source, out, *args, "--dark", dark, black="pre-subtracted"), "forbidden")
    expect_failure(invoke(source, out, "--flat", flat), "float reference requires a known --clip-level")
    expect_failure(invoke(source, out, *args, "--region", "8,7,2,1"), "within the stored image")
    assert not out.exists()


def test_reject_mismatched_storage_capture_tags_and_nonlinear_profile(tmp_path):
    data = np.full((8, 9), 1000, dtype=np.uint16)
    source = write(tmp_path, "source", data, extratags=[(272, "s", 0, "Camera A", False)])
    out = tmp_path / "output.tif"
    candidates = [
        (write(tmp_path, "crop", data[:7] * 2), "does not match expected"),
        (write(tmp_path, "flipped", data * 2, extratags=[(274, "H", 1, 2, False)]), "Orientation"),
        (write(tmp_path, "tagged", data * 2, iccprofile=b"any embedded profile"), "linear transfer"),
        (write(tmp_path, "gamma", data * 2, iccprofile=icc(2.2)), "linear transfer"),
        (write(tmp_path, "other-camera", data * 2, extratags=[(272, "s", 0, "Camera B", False)]),
         "capture metadata mismatch for Model"),
    ]
    for flat, message in candidates:
        expect_failure(invoke(source, out, "--flat", flat), message)
    assert not out.exists()


def test_linear_icc_export_is_accepted_and_recorded(tmp_path):
    # ART embeds a gamma 1.0 profile in a scene-linear export even with OutputProfile=(none).
    data = np.full((8, 9), 0.2, dtype="float32")
    source = write(tmp_path, "source", data, iccprofile=icc(1.0))
    flat = write(tmp_path, "flat", data * 2, iccprofile=icc(1.0))
    out = tmp_path / "output.tif"
    report = success(invoke(source, out, "--flat", flat, "--clip-level", "1"))
    assert report["source"]["embedded_icc"]["transfer"] == "linear"
    assert report["source"]["embedded_icc"]["sha256"] == hashlib.sha256(icc(1.0)).hexdigest()
    with tifffile.TiffFile(out) as written:
        assert 34675 not in written.pages[0].tags


def test_exposure_may_differ_from_the_flat_but_not_from_a_shared_dark(tmp_path):
    def shutter(seconds):
        return [(33434, 5, 1, (1, round(1 / seconds)), True)]

    y, x = np.mgrid[-4:5, -5:6]
    response = 1 - (x / 5) ** 2 * 0.1
    truth = np.full(response.shape, 0.2)
    source = write(tmp_path, "negative", (truth * response * 65535).astype(np.uint16), extratags=shutter(1 / 4))
    flat = write(tmp_path, "bare", (0.6 * response * 65535).astype(np.uint16), extratags=shutter(1 / 15))
    out = tmp_path / "output.tif"
    report = success(invoke(source, out, "--flat", flat, "--region", "5,4,1,1"))
    np.testing.assert_allclose(tifffile.imread(out), truth, atol=2e-5)
    assert report["flats"]["shared"]["capture_tags"]["ExposureTime"] != report["source"]["capture_tags"]["ExposureTime"]

    dark = write(tmp_path, "dark", np.full(response.shape, 60, dtype=np.uint16), extratags=shutter(1 / 4))
    again = tmp_path / "with-dark.tif"
    expect_failure(invoke(source, again, "--flat", flat, "--dark", dark, black="subtract-dark"),
                   "capture metadata mismatch for ExposureTime")
    assert not again.exists()


def test_validation_reference_cannot_be_same_capture_and_outputs_are_exclusive(tmp_path):
    sample = np.full((8, 9), 1000, dtype=np.uint16)
    source = write(tmp_path, "source", sample)
    flat = write(tmp_path, "flat", sample * 2)
    dark = write(tmp_path, "dark", sample * 2 + 5)
    copy = tmp_path / "renamed-flat.tif"
    shutil.copyfile(flat, copy)
    out = tmp_path / "output.tif"
    expect_failure(invoke(source, out, "--flat", flat, "--uniform", copy), "independent capture")
    expect_failure(invoke(source, out, "--flat", flat, "--dark", dark, black="subtract-dark"), "near_zero")
    expect_failure(invoke(flat, out, "--flat", copy), "source must be a different capture")
    assert not out.exists()

    expect_failure(invoke(source, source, "--flat", flat), "output exists")
    report = tmp_path / "existing.json"
    report.write_text("existing")
    expect_failure(invoke(source, out, "--flat", flat, "--report", report), "output exists")
    assert report.read_text() == "existing"
    assert not out.exists()
    np.testing.assert_array_equal(tifffile.imread(source), sample)
