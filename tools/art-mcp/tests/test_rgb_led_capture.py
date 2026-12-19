"""RGB LED capture script: band separation matrix, ICC writer, sequential merge.

Covers tools/art-mcp/skills/film-negative/scripts/rgb_led_capture.py with
synthetic data only. The ART side (a linear matrix ICC applied as an exact 3x3
before -log10) was checked by hand on a real raw; see reference.md,
"RGB LED capture".
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import struct
import sys

import numpy as np
import pytest

ART_MCP_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ART_MCP_ROOT / "skills" / "film-negative" / "scripts" / "rgb_led_capture.py"


def _load():
    spec = importlib.util.spec_from_file_location("film_script_rgb_led_capture", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


led = _load()

# camera RGB (rows) of the bare R, G, B LEDs (columns), fraction of full scale
A = np.array([[0.61, 0.08, 0.011],
              [0.09, 0.58, 0.145],
              [0.014, 0.116, 0.46]])


def _setup(a=A, **extra):
    d = {"setup": "test rig", "unit": 65535,
         "red": (a[:, 0] * 65535).tolist(),
         "green": (a[:, 1] * 65535).tolist(),
         "blue": (a[:, 2] * 65535).tolist()}
    d.update(extra)
    return d


def _icc_colorants(data: bytes) -> np.ndarray:
    count = struct.unpack(">I", data[128:132])[0]
    cols = {}
    for i in range(count):
        sig, off, _size = struct.unpack(">4sII", data[132 + 12 * i:144 + 12 * i])
        if sig in (b"rXYZ", b"gXYZ", b"bXYZ"):
            cols[sig] = np.array(struct.unpack(">3i", data[off + 8:off + 20])) / 65536.0
    return np.stack([cols[b"rXYZ"], cols[b"gXYZ"], cols[b"bXYZ"]], axis=1)


# -- separation ---------------------------------------------------------------

def test_response_matrix_puts_each_led_in_a_column():
    assert led.response_matrix(_setup()) == pytest.approx(A, abs=1e-12)


def test_an_offset_for_the_bare_frames_alone_is_refused():
    # removed from the calibration but not from the roll, it would bias the solve
    with pytest.raises(led.CaptureError, match="dark"):
        led.response_matrix(_setup(dark=[100.0, 120.0, 90.0]))


@pytest.mark.parametrize("change, message", [
    ({"unit": "65535"}, "unit must be a number"),
    ({"unit": 0}, "unit must be positive"),
    ({"red": [1.0, 2.0]}, "red must be three numbers"),
    ({"green": [1.0, "x", 3.0]}, "green must be a number"),
    ({"blue": [1.0, float("nan"), 3.0]}, "blue must be finite"),
])
def test_malformed_setup_values_are_refused(change, message):
    with pytest.raises(led.CaptureError, match=message):
        led.response_matrix(_setup(**change))


def test_separation_recovers_band_transmissions_exactly():
    sol = led.solve_separation(A)
    t = np.array([0.08, 0.35, 0.65])
    assert sol["matrix"] @ (A @ t) == pytest.approx(t, abs=1e-12)
    # unity is the sum of the three bare single-LED frames
    assert sol["matrix"] @ A.sum(axis=1) == pytest.approx([1, 1, 1], abs=1e-12)
    assert sol["led_scale"] == pytest.approx([1, 1, 1])


def test_all_on_frame_sets_unity_and_reports_the_led_scales():
    dose = np.array([0.5, 1.0, 2.0])  # all-on drives the LEDs differently
    all_on = A @ dose
    sol = led.solve_separation(A, all_on)
    assert sol["led_scale"] == pytest.approx(dose)
    assert sol["matrix"] @ all_on == pytest.approx([1, 1, 1], abs=1e-12)
    t = np.array([0.2, 0.1, 0.05])
    assert sol["matrix"] @ ((A * dose) @ t) == pytest.approx(t, abs=1e-12)


def test_a_transposed_response_table_does_not_separate():
    sol = led.solve_separation(A.T)
    t = np.array([0.08, 0.35, 0.65])
    assert not np.allclose(sol["matrix"] @ (A @ t), t, atol=1e-3)


def test_leak_and_noise_gain_describe_the_setup():
    sol = led.solve_separation(A)
    assert np.diag(sol["leak"]) == pytest.approx([1, 1, 1])
    assert sol["leak"][0, 1] == pytest.approx(A[0, 1] / A[1, 1])
    assert sol["condition_number"] > 1
    ident = led.solve_separation(np.diag([0.6, 0.5, 0.4]))
    assert ident["noise_gain"] == pytest.approx([1, 1, 1])
    assert ident["condition_number"] == pytest.approx(0.6 / 0.4)
    assert (sol["noise_gain"] > 1).all()


@pytest.mark.parametrize("bad, message", [
    (np.array([[0.6, 0.6, 0.0], [0.3, 0.3, 0.1], [0.1, 0.1, 0.5]]), "not independent"),
    (np.array([[0.0, 0.1, 0.0], [0.3, 0.5, 0.1], [0.1, 0.1, 0.5]]), "no signal"),
])
def test_unusable_responses_are_refused(bad, message):
    with pytest.raises(led.CaptureError, match=message):
        led.solve_separation(bad)


def test_all_on_that_is_not_a_positive_mix_is_refused():
    with pytest.raises(led.CaptureError, match="positive mix"):
        led.solve_separation(A, A @ np.array([1.0, -0.2, 1.0]))


def test_setup_needs_all_three_leds():
    s = _setup()
    del s["blue"]
    with pytest.raises(led.CaptureError, match="blue"):
        led.response_matrix(s)


# -- ICC ----------------------------------------------------------------------

def test_icc_encodes_working_matrix_times_separation():
    m = led.solve_separation(A)["matrix"]
    data, encoded = led.build_icc(m)
    assert struct.unpack(">I", data[:4])[0] == len(data)
    assert data[12:24] == b"scnrRGB XYZ " and data[36:40] == b"acsp"
    colorants = _icc_colorants(data)
    p = led.WORKING_TO_XYZ["Rec2020"]
    assert colorants == pytest.approx(p @ m, abs=0.5 / 65536 + 1e-12)
    # the reported matrix is what the fixed-point profile really applies
    assert encoded == pytest.approx(np.linalg.inv(p) @ colorants, abs=1e-12)
    assert encoded == pytest.approx(m, abs=1e-4)


def test_icc_opens_as_a_linear_matrix_profile():
    image_cms = pytest.importorskip("PIL.ImageCms")
    import io

    data, _ = led.build_icc(led.solve_separation(A)["matrix"], name="rig")
    prof = image_cms.getOpenProfile(io.BytesIO(data))
    assert prof.profile.is_matrix_shaper
    assert prof.profile.xcolor_space.strip() == "RGB"
    assert image_cms.getProfileDescription(prof).strip() == "rig"


def test_unknown_working_profile_is_refused():
    with pytest.raises(led.CaptureError, match="not supported"):
        led.build_icc(np.eye(3), working="ProPhoto")


def test_icc_command_writes_profile_and_art_settings(tmp_path, capsys):
    setup = tmp_path / "setup.json"
    setup.write_text(json.dumps(_setup(all_on=(A.sum(axis=1) * 65535).tolist())))
    out = tmp_path / "rig.icc"
    assert led.main(["icc", str(setup), "--out", str(out),
                     "--json", str(tmp_path / "r.json")]) == 0
    report = json.loads(capsys.readouterr().out)
    assert json.loads((tmp_path / "r.json").read_text()) == report
    assert out.read_bytes()[36:40] == b"acsp"
    # ART resolves the stored value with g_filename_from_uri: it must be a URI
    assert report["set"]["Color Management/InputProfile"] == out.resolve().as_uri()
    assert report["set"]["Color Management/InputProfile"].startswith("file:///")
    assert report["set"]["Film Negative/ColorSpace"] == "1"
    assert report["set"]["White Balance/Multipliers"] == "1;1;1"
    assert report["unity"] == "the bare all-on frame"
    assert report["basis"]["light"] == "test rig"
    assert report["basis"]["separation"] == "icc:" + report["icc_sha256"][:16]
    assert np.array(report["matrix"]) @ A.sum(axis=1) == pytest.approx([1, 1, 1], abs=1e-4)
    # an existing profile is not replaced silently
    assert led.main(["icc", str(setup), "--out", str(out)]) == 2
    assert "exists" in json.loads(capsys.readouterr().out)["error"]


def test_icc_command_never_writes_over_its_input_or_an_existing_report(tmp_path, capsys):
    setup = tmp_path / "rig.measurements.json"
    text = json.dumps(_setup())
    setup.write_text(text)
    out = tmp_path / "rig.icc"
    # the report may not land on the measurements, even with --overwrite
    assert led.main(["icc", str(setup), "--out", str(out), "--json", str(setup),
                     "--overwrite"]) == 2
    assert "input" in json.loads(capsys.readouterr().out)["error"]
    assert setup.read_text() == text and not out.exists()
    assert led.main(["icc", str(setup), "--out", str(out), "--json", str(out)]) == 2
    assert "same file" in json.loads(capsys.readouterr().out)["error"]
    report = tmp_path / "rig.report.json"
    report.write_text("keep")
    assert led.main(["icc", str(setup), "--out", str(out), "--json", str(report)]) == 2
    assert "exists" in json.loads(capsys.readouterr().out)["error"]
    assert report.read_text() == "keep" and not out.exists()


def test_icc_command_reports_bad_input_as_json(tmp_path, capsys):
    setup = tmp_path / "rig.measurements.json"
    setup.write_text("{not json")
    assert led.main(["icc", str(setup), "--out", str(tmp_path / "rig.icc")]) == 2
    assert "error" in json.loads(capsys.readouterr().out)
    setup.write_text(json.dumps([1, 2, 3]))
    assert led.main(["icc", str(setup), "--out", str(tmp_path / "rig.icc")]) == 2
    assert "object" in json.loads(capsys.readouterr().out)["error"]
    assert not (tmp_path / "rig.icc").exists()


# -- sequential merge ---------------------------------------------------------

def _texture(h=160, w=200, seed=3):
    rng = np.random.default_rng(seed)
    base = rng.random((h // 8, w // 8))
    img = np.kron(base, np.ones((8, 8)))
    return 0.05 + 0.5 * img


def test_pick_planes_takes_one_channel_per_exposure():
    r = np.dstack([np.full((4, 5), v) for v in (0.5, 0.05, 0.01)])
    g = np.dstack([np.full((4, 5), v) for v in (0.04, 0.4, 0.06)])
    b = np.dstack([np.full((4, 5), v) for v in (0.01, 0.07, 0.3)])
    out = led.pick_planes({"red": r, "green": g, "blue": b}, (0, 1, 2))
    assert out.shape == (4, 5, 3) and out.dtype == np.float32
    assert out[0, 0] == pytest.approx([0.5, 0.4, 0.3])
    swapped = led.pick_planes({"red": r, "green": g, "blue": b}, (1, 1, 1))
    assert swapped[0, 0] == pytest.approx([0.05, 0.4, 0.07])


def test_pick_planes_refuses_different_sizes():
    a = np.zeros((4, 5, 3))
    with pytest.raises(led.CaptureError, match="5x4"):
        led.pick_planes({"red": a, "green": np.zeros((4, 6, 3)), "blue": a}, (0, 1, 2))


def test_pick_planes_refuses_planar_and_non_finite_images():
    good = np.full((8, 9, 3), 0.2)
    with pytest.raises(led.CaptureError, match="interleaved"):
        led.pick_planes({"red": np.zeros((3, 8, 9)), "green": good, "blue": good},
                        (0, 1, 2))
    with pytest.raises(led.CaptureError, match="interleaved"):
        led.pick_planes({"red": np.zeros((8, 9)), "green": good, "blue": good},
                        (0, 1, 2))
    bad = good.copy()
    bad[2, 3, 1] = np.nan
    with pytest.raises(led.CaptureError, match="green exposure holds non-finite"):
        led.pick_planes({"red": good, "green": bad, "blue": good}, (0, 1, 2))


def _moved(ref, dy, dx):
    # the moving band shows the same edges with another density (other dye)
    return np.roll(ref ** 1.7 * 0.8, (-dy, -dx), axis=(0, 1))


@pytest.mark.parametrize("dy, dx", [(0, 0), (3, -5), (-2, 7)])
def test_shift_is_measured_in_every_window_and_undone(dy, dx):
    ref = _texture()
    moving = _moved(ref, dy, dx)
    m = led.measure_shift(ref, moving, window=128)
    assert m["agreed"] and m["shift"] == [dy, dx]
    assert [w["shift"] for w in m["windows"]] == [[dy, dx]] * 5
    planes = np.dstack([moving, ref, ref]).astype(np.float32)
    out = led.apply_shifts(planes, [(dy, dx), (0, 0), (0, 0)])
    assert out.shape == (160 - abs(dy), 200 - abs(dx), 3)
    assert out[..., 0] == pytest.approx((out[..., 1].astype(np.float64) ** 1.7 * 0.8),
                                        rel=1e-5)


def test_opposite_red_and_blue_shifts_are_undone_together():
    ref = _texture()
    red, blue = (3, -5), (-2, 7)
    planes = np.dstack([_moved(ref, *red), ref, _moved(ref, *blue)]).astype(np.float32)
    assert led.measure_shift(planes[..., 1], planes[..., 0], 128)["shift"] == list(red)
    assert led.measure_shift(planes[..., 1], planes[..., 2], 128)["shift"] == list(blue)
    out = led.apply_shifts(planes, [red, (0, 0), blue])
    assert out.shape == (160 - 5, 200 - 12, 3)
    want = out[..., 1].astype(np.float64) ** 1.7 * 0.8
    assert out[..., 0] == pytest.approx(want, rel=1e-5)
    assert out[..., 2] == pytest.approx(want, rel=1e-5)


def test_unrelated_noise_gives_no_shift():
    rng = np.random.default_rng(11)
    a = 0.1 + rng.random((160, 200))
    b = 0.1 + rng.random((160, 200))
    m = led.measure_shift(a, b, window=128)
    assert not m["agreed"] and m["shift"] is None
    # every window still has a highest correlation point; they just differ
    assert all(w["shift"] is not None for w in m["windows"])


def test_a_frame_without_edges_gives_no_shift():
    flat = np.full((160, 200), 0.4)
    m = led.measure_shift(flat, flat, window=128)
    assert not m["agreed"] and m["shift"] is None
    assert all(w["shift"] is None for w in m["windows"])


def test_edges_in_one_window_only_are_not_enough():
    ref = np.full((160, 200), 0.4)
    ref[60:100, 80:120] = _texture(40, 40)  # inside the centre window only
    m = led.measure_shift(ref, _moved(ref, 2, 1), window=40)
    assert [w["shift"] is not None for w in m["windows"]] == [True] + [False] * 4
    assert not m["agreed"] and m["shift"] is None


def test_channels_argument():
    assert led.parse_channels("R,G,B") == (0, 1, 2)
    assert led.parse_channels("g, g ,b") == (1, 1, 2)
    with pytest.raises(led.CaptureError):
        led.parse_channels("R,G")


def test_merge_command_round_trips_a_float_tiff(tmp_path, capsys):
    tifffile = pytest.importorskip("tifffile")
    tex = _texture()
    frames = {}
    for i, name in enumerate("rgb"):
        img = np.zeros(tex.shape + (3,), dtype=np.float32)
        img[..., i] = tex * (0.9 - 0.2 * i)
        img[..., (i + 1) % 3] = 0.01  # leak into a neighbour, never read
        frames[name] = tmp_path / f"{name}.tif"
        tifffile.imwrite(str(frames[name]), img, photometric="rgb")
    out = tmp_path / "merged.tif"
    assert led.main(["merge", "--r", str(frames["r"]), "--g", str(frames["g"]),
                     "--b", str(frames["b"]), "--out", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    merged = tifffile.imread(str(out))
    assert merged.dtype == np.float32 and merged.shape == tex.shape + (3,)
    for i in range(3):
        assert merged[..., i] == pytest.approx(tex * (0.9 - 0.2 * i), rel=1e-6)
    for band in ("red", "blue"):
        assert report["shift_to_green"][band]["agreed"]
        assert report["shift_to_green"][band]["shift"] == [0, 0]
    assert report["applied_shift"] == {"red": [0, 0], "blue": [0, 0]}
    assert report["unity"].startswith("relative")
    assert report["set"]["Film Negative/ColorSpace"] == "0"
    assert report["set"]["Color Management/InputProfile"] == "(none)"
    assert report["nonpositive_frac"] == [0.0, 0.0, 0.0]
    # a non-float source is refused rather than read as linear
    eight = tmp_path / "eight.tif"
    tifffile.imwrite(str(eight), np.zeros((8, 8, 3), dtype=np.uint8), photometric="rgb")
    assert led.main(["merge", "--r", str(eight), "--g", str(frames["g"]),
                     "--b", str(frames["b"]), "--out", str(tmp_path / "x.tif")]) == 2
    assert "float" in json.loads(capsys.readouterr().out)["error"]


def _write_frames(tifffile, tmp_path, planes, level=(1.0, 1.0, 1.0)):
    paths = []
    for i, name in enumerate("rgb"):
        img = np.zeros(planes.shape[:2] + (3,), dtype=np.float32)
        img[..., i] = planes[..., i] * level[i]
        paths += [f"--{name}", str(tmp_path / f"{name}.tif")]
        tifffile.imwrite(paths[-1], img, photometric="rgb")
    return paths


def test_merge_command_aligns_only_a_measured_shift(tmp_path, capsys):
    tifffile = pytest.importorskip("tifffile")
    ref = _texture()
    planes = np.dstack([_moved(ref, 3, -5), ref, _moved(ref, -2, 7)])
    args = ["merge", *_write_frames(tifffile, tmp_path, planes)]
    plain, aligned = tmp_path / "plain.tif", tmp_path / "aligned.tif"
    # without --align the shift is reported and nothing moves
    assert led.main([*args, "--out", str(plain)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["shift_to_green"]["red"]["shift"] == [3, -5]
    assert report["applied_shift"] == {"red": [0, 0], "blue": [0, 0]}
    assert tifffile.imread(str(plain)).shape == (160, 200, 3)
    assert led.main([*args, "--out", str(aligned), "--align"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["applied_shift"] == {"red": [3, -5], "blue": [-2, 7]}
    out = tifffile.imread(str(aligned)).astype(np.float64)
    assert out.shape == (155, 188, 3)
    assert out[..., 0] == pytest.approx(out[..., 1] ** 1.7 * 0.8, rel=1e-5)
    assert out[..., 2] == pytest.approx(out[..., 1] ** 1.7 * 0.8, rel=1e-5)
    # the same result from shifts given by hand
    manual = tmp_path / "manual.tif"
    assert led.main([*args, "--out", str(manual), "--red-shift=3,-5",
                     "--blue-shift=-2,7"]) == 0
    capsys.readouterr()
    assert np.array_equal(tifffile.imread(str(manual)), tifffile.imread(str(aligned)))
    assert led.main([*args, "--out", str(tmp_path / "x.tif"), "--align",
                     "--red-shift=1,1"]) == 2
    assert "not both" in json.loads(capsys.readouterr().out)["error"]


def test_merge_command_refuses_to_align_an_unmeasured_shift(tmp_path, capsys):
    tifffile = pytest.importorskip("tifffile")
    rng = np.random.default_rng(5)
    planes = 0.1 + rng.random((160, 200, 3))
    args = ["merge", *_write_frames(tifffile, tmp_path, planes)]
    out = tmp_path / "merged.tif"
    assert led.main([*args, "--out", str(out), "--align"]) == 2
    assert "not measured" in json.loads(capsys.readouterr().out)["error"]
    assert not out.exists()
    # unaligned, the frame is still written and the report says why
    assert led.main([*args, "--out", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["shift_to_green"]["red"]["agreed"] is False
    assert out.exists()


def test_merge_command_scales_bands_to_the_bare_light(tmp_path, capsys):
    tifffile = pytest.importorskip("tifffile")
    t = np.dstack([_texture(seed=s) for s in (1, 2, 3)])  # band transmissions
    bare = (0.8, 0.5, 0.25)
    args = ["merge", *_write_frames(tifffile, tmp_path, t, bare)]
    out = tmp_path / "merged.tif"
    assert led.main([*args, "--out", str(out), "--bare", "0.8,0.5,0.25", "--unit", "1",
                     "--setup", "rig A"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert tifffile.imread(str(out)) == pytest.approx(t, rel=1e-5)
    assert report["unity"] == "the bare light, from --bare"
    assert report["basis"]["light"] == "rig A"
    assert led.main([*args, "--out", str(tmp_path / "x.tif"), "--bare", "0.8,0,0.25"]) == 2
    assert "positive" in json.loads(capsys.readouterr().out)["error"]


def test_merge_command_keeps_inputs_and_reports_bad_frames(tmp_path, capsys):
    tifffile = pytest.importorskip("tifffile")
    planes = np.dstack([_texture()] * 3)
    args = ["merge", *_write_frames(tifffile, tmp_path, planes)]
    red = tmp_path / "r.tif"
    before = red.read_bytes()
    assert led.main([*args, "--out", str(red), "--overwrite"]) == 2
    assert "input" in json.loads(capsys.readouterr().out)["error"]
    assert red.read_bytes() == before
    bad = planes.astype(np.float32)
    bad[4, 4, 1] = np.inf
    args = ["merge", *_write_frames(tifffile, tmp_path, bad)]
    out = tmp_path / "merged.tif"
    assert led.main([*args, "--out", str(out)]) == 2
    assert "non-finite" in json.loads(capsys.readouterr().out)["error"]
    assert not out.exists()
