"""Comprehensive unit and regression tests for film-negative mathematical solvers
and ColorChecker calibration.

Covers:
  - tools/art-mcp/skills/film-negative/scripts/pooled_fit.py
  - tools/art-mcp/skills/film-negative/scripts/calibrate_film.py
  - tools/art-mcp/skills/film-negative/scripts/black_curve.py (legacy deprecation check)
  - Live schema / MatrixBasis / profile round-trip compatibility with `art_mcp`
"""

from __future__ import annotations

import builtins
import importlib.util
import json
import math
import pathlib
import struct
import sys
import zlib

import numpy as np
import pytest

ART_MCP_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ART_MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(ART_MCP_ROOT))

from art_mcp import filmnegative as art_fn  # noqa: E402
from art_mcp import keyfile as art_kf  # noqa: E402
from art_mcp import profile as art_profile  # noqa: E402
from art_mcp.schema import Adjustments, FilmNegative  # noqa: E402

SCRIPTS_DIR = ART_MCP_ROOT / "skills" / "film-negative" / "scripts"


def _load_script(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"film_script_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


pooled_fit = _load_script("pooled_fit")
calibrate_film = _load_script("calibrate_film")
black_curve = _load_script("black_curve")


def _square(avg, basis="material", material="paint", obj="obj1", sd=(20.0, 20.0, 20.0), size=32):
    return {
        "material": material,
        "object_id": obj,
        "basis": basis,
        "avg": [float(v) for v in avg],
        "sd": [float(v) for v in sd],
        "size": size,
    }


def _rgb_from_density(D, s=1.0, flare=(0.0, 0.0, 0.0), matrix=None):
    """Inverse of scan_density + exposure_comp_density: raw source avg [0..65535] for target masked D."""
    D = np.asarray(D, dtype=np.float64)
    if matrix is not None:
        D_raw_ref = 0.7 + np.linalg.solve(matrix, D - 0.7)
    else:
        D_raw_ref = D
    D_raw_frame = D_raw_ref - math.log10(s)
    t_lin = 10.0 ** (-D_raw_frame)
    return [float(65535.0 * t_lin[c] + flare[c]) for c in range(3)]


def _write_uint16_tiff(
    path: pathlib.Path,
    arr: np.ndarray,
    *,
    compression: int = 1,
    tiled: bool = False,
    tile_size: int = 32,
    planar: int = 1,
    predictor: int = 1,
    make: str = "",
    model: str = "",
) -> None:
    """Minimal deterministic 16-bit RGB TIFF writer supporting strip/tiled, chunky/planar,
    uncompressed/Deflate/PackBits/fake-LZW, Predictor=2, and optional Make/Model tags."""
    h, w, spp = arr.shape
    assert arr.dtype == np.uint16 and spp == 3

    def apply_pred(block: np.ndarray) -> np.ndarray:
        if predictor == 1:
            return block
        out = block.copy()
        out[:, 1:] = (block[:, 1:].astype(np.int32) - block[:, :-1].astype(np.int32)) & 0xFFFF
        return out

    def compress_chunk(raw: bytes) -> bytes:
        if compression == 1:
            return raw
        if compression in (8, 32946):
            return zlib.compress(raw)
        if compression == 5:
            # Dummy bytes for unsupported LZW rejection test
            return b"\x80\x00" + raw[:16]
        raise ValueError(f"test writer unsupported compression {compression}")

    chunks: list[bytes] = []
    if tiled:
        tw = tl = tile_size
        tx_n = (w + tw - 1) // tw
        ty_n = (h + tl - 1) // tl
        if planar == 1:
            for ty in range(ty_n):
                for tx in range(tx_n):
                    tile = np.zeros((tl, tw, spp), dtype=np.uint16)
                    y0, x0 = ty * tl, tx * tw
                    y1, x1 = min(y0 + tl, h), min(x0 + tw, w)
                    tile[:y1 - y0, :x1 - x0, :] = arr[y0:y1, x0:x1, :]
                    chunks.append(compress_chunk(apply_pred(tile).astype("<u2").tobytes()))
        else:
            for ch in range(spp):
                for ty in range(ty_n):
                    for tx in range(tx_n):
                        tile = np.zeros((tl, tw), dtype=np.uint16)
                        y0, x0 = ty * tl, tx * tw
                        y1, x1 = min(y0 + tl, h), min(x0 + tw, w)
                        tile[:y1 - y0, :x1 - x0] = arr[y0:y1, x0:x1, ch]
                        chunks.append(compress_chunk(apply_pred(tile).astype("<u2").tobytes()))
    else:
        rps = h
        if planar == 1:
            chunks.append(compress_chunk(apply_pred(arr).astype("<u2").tobytes()))
        else:
            for ch in range(spp):
                chunks.append(compress_chunk(apply_pred(arr[:, :, ch]).astype("<u2").tobytes()))

    # Build TIFF IFD
    # Header: 8 bytes; pixel data starts at offset 8; IFD after data
    data_buf = bytearray()
    offsets: list[int] = []
    counts: list[int] = []
    cursor = 8
    for c in chunks:
        offsets.append(cursor)
        counts.append(len(c))
        data_buf.extend(c)
        cursor += len(c)

    # Extra value buffer after IFD
    entries: list[tuple[int, int, int, bytes]] = []
    extra = bytearray()

    def add_short(tag: int, vals: list[int]):
        raw = b"".join(struct.pack("<H", v) for v in vals)
        entries.append((tag, 3, len(vals), raw))

    def add_long(tag: int, vals: list[int]):
        raw = b"".join(struct.pack("<I", v) for v in vals)
        entries.append((tag, 4, len(vals), raw))

    def add_ascii(tag: int, text: str):
        raw = text.encode("ascii") + b"\x00"
        entries.append((tag, 2, len(raw), raw))

    add_long(256, [w])
    add_long(257, [h])
    add_short(258, [16, 16, 16])
    add_short(259, [compression])
    add_short(262, [2])  # Photometric=RGB
    if make:
        add_ascii(271, make)
    if model:
        add_ascii(272, model)
    add_short(277, [3])
    add_short(284, [planar])
    if predictor != 1:
        add_short(317, [predictor])
    if tiled:
        add_long(322, [tile_size])
        add_long(323, [tile_size])
        add_long(324, offsets)
        add_long(325, counts)
    else:
        add_long(273, offsets)
        add_long(278, [rps])
        add_long(279, counts)

    entries.sort(key=lambda e: e[0])
    ifd_offset = cursor
    ifd_size = 2 + 12 * len(entries) + 4
    extra_base = ifd_offset + ifd_size
    ifd = bytearray(struct.pack("<H", len(entries)))
    for tag, typ, cnt, raw in entries:
        if len(raw) <= 4:
            val_field = raw.ljust(4, b"\x00")
        else:
            off = extra_base + len(extra)
            extra.extend(raw)
            val_field = struct.pack("<I", off)
        ifd.extend(struct.pack("<HHI", tag, typ, cnt) + val_field)
    ifd.extend(struct.pack("<I", 0))

    header = b"II" + struct.pack("<HI", 42, ifd_offset)
    path.write_bytes(header + bytes(data_buf) + bytes(ifd) + bytes(extra))


def _write_uint16_png(path: pathlib.Path, arr: np.ndarray, *, filter_type: int = 4) -> None:
    """Minimal lossless 16-bit RGB PNG writer (big-endian uint16 with configurable PNG filter)."""
    h, w, ch = arr.shape
    assert arr.dtype == np.uint16 and ch == 3
    be = arr.astype(">u2").tobytes()
    bpp = 6
    stride = w * bpp

    def paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        return a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)

    filtered = bytearray()
    for y in range(h):
        row = be[y * stride:(y + 1) * stride]
        prev = be[(y - 1) * stride:y * stride] if y > 0 else bytes(stride)
        filtered.append(filter_type)
        if filter_type == 0:
            filtered.extend(row)
        elif filter_type == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                ul = prev[i - bpp] if i >= bpp else 0
                filtered.append((row[i] - paeth(left, up, ul)) & 0xFF)
        else:
            raise ValueError(f"unsupported filter_type {filter_type}")

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 16, 2, 0, 0, 0)
    idat = zlib.compress(bytes(filtered))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def _render_synthetic_chart(patch_rgb: np.ndarray, *, w: int = 240, h: int = 160, shift=(0, 0)) -> np.ndarray:
    """Render a synthetic 4x6 ColorChecker chart into a uint16 [h, w, 3] image."""
    img = np.full((h, w, 3), 5000, dtype=np.uint16)
    x0, y0 = 30 + shift[0], 20 + shift[1]
    cw, ch = 30, 30
    for row in range(4):
        for col in range(6):
            val = np.clip(np.round(patch_rgb[row * 6 + col] * 65535.0), 0, 65535).astype(np.uint16)
            img[y0 + row * ch:y0 + (row + 1) * ch, x0 + col * cw:x0 + (col + 1) * cw] = val
    return img


# ===========================================================================
# 1. pooled_fit.py tests
# ===========================================================================

class TestPooledFitBootstrap:
    def test_bootstrap_counterexample_single_informative_frame(self, tmp_path):
        """Exact audit counterexample: Frame A has 2 material points (span >= 0.3),
        Frames B and C have 1 material point each (total n_fr == 3, informative == 1).
        Bootstrap MUST yield data_se == inf internally, JSON null + reason on disk,
        strict RFC-8259 JSON (no NaN/Infinity tokens), and posterior == prior cleanly.
        """
        kR_true, kB_true = 0.80, 1.05
        oA_R, oA_B = -0.10, 0.15
        picks = {
            "frames": {
                "A": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [
                        _square(_rgb_from_density([kR_true * 0.6 + oA_R, 0.6, kB_true * 0.6 + oA_B]), obj="dark"),
                        _square(_rgb_from_density([kR_true * 1.2 + oA_R, 1.2, kB_true * 1.2 + oA_B]), obj="white"),
                    ],
                },
                "B": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [
                        _square(_rgb_from_density([kR_true * 0.9 + oA_R, 0.9, kB_true * 0.9 + oA_B]), obj="midB"),
                    ],
                },
                "C": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [
                        _square(_rgb_from_density([kR_true * 1.0 + oA_R, 1.0, kB_true * 1.0 + oA_B]), obj="midC"),
                    ],
                },
            }
        }
        picks_path = tmp_path / "picks.json"
        out_path = tmp_path / "out.json"
        picks_path.write_text(json.dumps(picks), encoding="utf-8")

        rows, _ = pooled_fit.load(str(picks_path), [0.0, 0.0, 0.0])
        bR = pooled_fit.bootstrap(rows["material"], 0)
        bB = pooled_fit.bootstrap(rows["material"], 2)
        assert bR["n_informative"] == 1
        assert bB["n_informative"] == 1
        assert math.isinf(bR["data_se"])
        assert math.isinf(bB["data_se"])

        pooled_fit.main([
            str(picks_path),
            "--prior", "0.92,1.18,0.05",
            "--green", "1,0.0",
            "--json", str(out_path),
        ])
        raw_text = out_path.read_text(encoding="utf-8")
        assert "Infinity" not in raw_text and "NaN" not in raw_text
        res = json.loads(raw_text)
        # Re-serialize strictly with allow_nan=False
        json.dumps(res, allow_nan=False)
        assert res["slopes"]["R"]["data_se"] is None
        assert res["slopes"]["B"]["data_se"] is None
        assert "informative" in res["slopes"]["R"]["data_se_reason"]
        assert res["slopes"]["R"]["posterior"] == pytest.approx(0.92, abs=1e-9)
        assert res["slopes"]["B"]["posterior"] == pytest.approx(1.18, abs=1e-9)
        assert res["slopes"]["R"]["posterior_applied"] is True

    def test_bootstrap_high_failure_rate_gives_inf(self):
        sd0 = np.full(3, 0.002)
        rows = [
            {"frame": "F1", "obj": "a", "material": "p", "n": 1, "D": np.array([0.8, 0.9, 1.0]), "sd": sd0},
            {"frame": "F1", "obj": "b", "material": "p", "n": 1, "D": np.array([0.81, 0.9, 1.01]), "sd": sd0},
            {"frame": "F2", "obj": "a", "material": "p", "n": 1, "D": np.array([0.8, 0.9, 1.0]), "sd": sd0},
            {"frame": "F3", "obj": "a", "material": "p", "n": 1, "D": np.array([0.8, 0.9, 1.0]), "sd": sd0},
        ]
        b = pooled_fit.bootstrap(rows, 0, n=60)
        assert b["valid_frac"] == 0.0
        assert b["failed_frac"] == 1.0
        assert math.isinf(b["data_se"])

    def test_bootstrap_three_informative_frames_finite_se(self):
        rows = []
        for idx, (fr, k_local) in enumerate([("F1", 0.78), ("F2", 0.80), ("F3", 0.82), ("F4", 0.79)]):
            for dg in (0.6, 1.1):
                rows.append({
                    "frame": fr, "obj": f"o{dg}", "material": "paint", "n": 1,
                    "D": np.array([k_local * dg - 0.1 + 0.01 * idx, dg, 1.04 * dg + 0.1]),
                    "sd": np.full(3, 0.002),
                })
        b = pooled_fit.bootstrap(rows, 0, n=120)
        assert b["n_informative"] == 4
        assert b["valid_frac"] >= 0.95
        assert math.isfinite(b["data_se"]) and b["data_se"] > 0.0


class TestPooledFitSparseRankStrictTyped:
    def test_sparse_roll_one_object_per_frame_no_index_error(self, tmp_path):
        """Codex exact P1 counterexample: 1 material object per frame at
        D_G = 0.5, 1.5, 2.5, 3.5 with `--prior 1,1,0.15 --green 1,0`.
        Must NOT crash with IndexError on X.shape[1] and must write strict JSON.
        """
        picks = {
            "frames": {
                f"F{i}": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [_square(_rgb_from_density([dg, dg, dg]), obj=f"obj{i}")],
                }
                for i, dg in enumerate([0.5, 1.5, 2.5, 3.5], 1)
            }
        }
        picks_path = tmp_path / "sparse.json"
        out_path = tmp_path / "sparse_out.json"
        picks_path.write_text(json.dumps(picks), encoding="utf-8")

        pooled_fit.main([
            str(picks_path),
            "--prior", "1,1,0.15",
            "--green", "1,0",
            "--json", str(out_path),
        ])
        raw = out_path.read_text(encoding="utf-8")
        assert "Infinity" not in raw and "NaN" not in raw
        res = json.loads(raw)
        assert res["curvature"]["R"]["tested"] is False
        assert res["curvature"]["B"]["tested"] is False
        assert res["slopes"]["R"]["boot90"] is None
        assert res["slopes"]["R"]["data_se"] is None
        assert "boot_reason" in res["slopes"]["R"]
        assert "edit_profile" in res["frames"]["F1"]

    def test_rank_deficient_two_level_five_frame_curvature_not_bent(self, tmp_path):
        """Codex exact P2 counterexample: 5 frames each with 2 exactly neutral levels
        D_R=D_G=D_B=0.4, 1.2. Quadratic column is collinear with intercepts + D_G;
        must return untested (NOT q=-0.128, SE~1e-16, bent=True!).
        """
        picks = {
            "frames": {
                f"F{i}": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [
                        _square(_rgb_from_density([0.4, 0.4, 0.4]), obj="low"),
                        _square(_rgb_from_density([1.2, 1.2, 1.2]), obj="high"),
                    ],
                }
                for i in range(1, 6)
            }
        }
        picks_path = tmp_path / "rank_def.json"
        out_path = tmp_path / "rank_def_out.json"
        picks_path.write_text(json.dumps(picks), encoding="utf-8")

        rows, _ = pooled_fit.load(str(picks_path), [0.0, 0.0, 0.0])
        assert pooled_fit.curvature(rows["material"], 0, [0.0, 0.0, 0.0]) is None
        assert pooled_fit.curvature(rows["material"], 2, [0.0, 0.0, 0.0]) is None

        pooled_fit.main([str(picks_path), "--green", "1,0", "--json", str(out_path)])
        res = json.loads(out_path.read_text(encoding="utf-8"))
        assert res["curvature"]["R"]["tested"] is False
        assert res["curvature"]["B"]["tested"] is False

    def test_uncertain_only_fallback_does_not_run_curvature(self, tmp_path):
        """Uncertain-only fallback must never run curvature on pseudo-material rows."""
        picks = {
            "frames": {
                f"F{i}": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [
                        _square(
                            _rgb_from_density([0.4 + 0.15 * (0.4 - 1.2) ** 2, 0.4, 0.4]),
                            basis="uncertain", obj="a",
                        ),
                        _square(
                            _rgb_from_density([0.8 + 0.15 * (0.8 - 1.2) ** 2, 0.8, 0.8]),
                            basis="uncertain", obj="b",
                        ),
                        _square(_rgb_from_density([1.2, 1.2, 1.2]), basis="uncertain", obj="c"),
                        _square(
                            _rgb_from_density([1.6 + 0.15 * (1.6 - 1.2) ** 2, 1.6, 1.6]),
                            basis="uncertain", obj="d",
                        ),
                    ],
                }
                for i in range(1, 4)
            }
        }
        p = tmp_path / "unc_only.json"
        out = tmp_path / "unc_out.json"
        p.write_text(json.dumps(picks), encoding="utf-8")
        pooled_fit.main([str(p), "--prior", "1,1,0.1", "--green", "1,0", "--json", str(out)])
        res = json.loads(out.read_text(encoding="utf-8"))
        assert res["curvature"]["R"]["tested"] is False
        assert res["curvature"]["B"]["tested"] is False

    def test_typed_edit_profile_roundtrips_over_calibrated_profile(self, tmp_path):
        """Clean `edit_profile` payload validates strictly against `art_mcp.schema.Adjustments`
        (including `transmission_floor`, `input_gamma`, explicit `hd_curve_r/g/b: []` and
        identity `color_matrix`/`matrix_preset` resets) and clears calibrated state when applied
        over a previously calibrated profile.
        """
        picks = {
            "frames": {
                f"F{i}": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [
                        _square(_rgb_from_density([0.82 * dg - 0.05, dg, 1.05 * dg + 0.08]), obj=f"o{j}")
                        for j, dg in enumerate([0.55, 0.95, 1.35])
                    ],
                }
                for i in range(1, 4)
            }
        }
        p = tmp_path / "typed.json"
        out = tmp_path / "typed_out.json"
        p.write_text(json.dumps(picks), encoding="utf-8")
        pooled_fit.main([
            str(p),
            "--green", "1,0.0",
            "--floor", "0.0002",
            "--input-gamma", "1.8",
            "--json", str(out),
        ])
        res = json.loads(out.read_text(encoding="utf-8"))
        fr = res["frames"]["F1"]
        ep = fr["edit_profile"]
        fn_dict = ep["adjustments"]["film_negative"]

        # Zero diagnostic aliases in typed payload; diagnostics live separately
        for diag_key in ("gain", "shift", "s_G", "den_G", "exponent"):
            assert diag_key not in fn_dict
            assert diag_key in fr["diagnostics"]

        assert fn_dict["transmission_floor"] == pytest.approx(0.0002)
        assert fn_dict["input_gamma"] == pytest.approx(1.8)
        assert fn_dict["hd_curve_r"] == []
        assert fn_dict["hd_curve_g"] == []
        assert fn_dict["hd_curve_b"] == []
        assert fn_dict["matrix_preset"] == "identity"
        assert fn_dict["color_matrix"] == [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]

        # Validate strictly with art_mcp's Pydantic Adjustments schema
        adj = Adjustments.model_validate(ep["adjustments"])
        assert adj.film_negative is not None
        assert adj.film_negative.transmission_floor == pytest.approx(0.0002)

        # Round-trip apply over a previously calibrated profile containing custom matrix & HD curves
        cal_arp = (
            "[Color Management]\nInputProfile=(none)\nWorkingProfile=Rec2020\n\n"
            "[Film Negative]\nEnabled=true\nFilmType=negative\nColorSpace=0\n"
            "InputGamma=1\nBlackMode=open_linear\nMatrixPreset=custom\n"
            "Matrix=1;0.2;0;0;1;0;0;0;1\n"
            'MatrixBasis={"v":1,"color_space":"input","profile":"(none)","input_gamma":"1","source":"Unknown"}\n'
            "ColorMatrix=1.1;-0.1;0;0;1;0;0;0;1\n"
            "HDCurveR=0.2;-2;1.5;0.2\nHDCurveG=0.2;-2;1.5;0.2\nHDCurveB=0.2;-2;1.5;0.2\n"
        )
        kf = art_kf.loads(cal_arp)
        wc = art_profile.WorkingChanges(kf)
        wc.edit(adj, [])
        fn_after = wc.profile["Film Negative"]
        assert fn_after["MatrixPreset"] == "identity"
        assert fn_after["HDCurveR"] == ""
        assert fn_after["HDCurveG"] == ""
        assert fn_after["HDCurveB"] == ""
        assert float(fn_after["TransmissionFloor"]) == pytest.approx(0.0002)
        assert float(fn_after["InputGamma"]) == pytest.approx(1.8)

    def test_luminance_black_three_channel_base_check_warns_when_off_neutral(self, tmp_path, capsys):
        """Under luminance_black, green at code 95 does NOT guarantee black when base R
        deviates by +0.1 D above the neutral line: predicted Y/c0 > 1.1 and warning fires!
        """
        picks = {
            "frames": {
                f"F{i}": {
                    "light": "daylight",
                    "s": 1.0,
                    "searches": 2,
                    "squares": [
                        _square(_rgb_from_density([dg, dg, dg]), obj=f"o{j}")
                        for j, dg in enumerate([0.6, 1.0, 1.4])
                    ],
                }
                for i in range(1, 4)
            }
        }
        p = tmp_path / "base_check.json"
        out_bad = tmp_path / "out_bad.json"
        out_ok = tmp_path / "out_ok.json"
        p.write_text(json.dumps(picks), encoding="utf-8")

        # Off-neutral base: R is +0.1 D above the neutral line (D_R=0.5, D_G=0.4, D_B=0.4)
        off_base = _rgb_from_density([0.5, 0.4, 0.4])
        pooled_fit.main([
            str(p),
            "--base", ",".join(f"{v:.8f}" for v in off_base),
            "--json", str(out_bad),
        ])
        captured = capsys.readouterr().out
        res_bad = json.loads(out_bad.read_text(encoding="utf-8"))
        bcheck = res_bad["frames"]["F1"]["diagnostics"]["base_anchor_check"]
        assert bcheck["cineon_code"][1] == pytest.approx(95.0, abs=1e-6)
        expected_r_lifted = 10.0 ** (1023.0 / 300.0 * pooled_fit.G_CINEON * 0.1)
        assert bcheck["e_lifted_over_c0"][0] == pytest.approx(expected_r_lifted, rel=1e-3)
        assert bcheck["predicted_Y_over_c0"] > 1.10
        assert bcheck["decodes_black"] is False
        assert "does NOT decode to black" in captured

        # On-neutral-line base: D_R=D_G=D_B=0.4 -> Y/c0 == 1.0 and decodes_black is True
        ok_base = _rgb_from_density([0.4, 0.4, 0.4])
        pooled_fit.main([
            str(p),
            "--base", ",".join(f"{v:.8f}" for v in ok_base),
            "--json", str(out_ok),
        ])
        res_ok = json.loads(out_ok.read_text(encoding="utf-8"))
        bcheck_ok = res_ok["frames"]["F1"]["diagnostics"]["base_anchor_check"]
        assert bcheck_ok["predicted_Y_over_c0"] == pytest.approx(1.0, abs=1e-9)
        assert bcheck_ok["decodes_black"] is True

    def test_covariance_propagation_and_object_mean_variance(self, tmp_path):
        """Non-diagonal M induces Cov(D_R, D_G) used in var(r, 0, k), and multiple squares
        on one object average variance properly instead of taking min(sd).
        """
        M = np.array([[1.0, 0.5, 0.0], [0.5, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        picks = {
            "frames": {
                "F1": {
                    "light": "daylight",
                    "s": 1.0,
                    "squares": [
                        _square([20000, 20000, 20000], obj="wall", sd=(10.0, 10.0, 10.0), size=32),
                        _square([20000, 20000, 20000], obj="wall", sd=(500.0, 500.0, 500.0), size=32),
                    ],
                }
            }
        }
        p = tmp_path / "cov.json"
        p.write_text(json.dumps(picks), encoding="utf-8")
        rows, _ = pooled_fit.load(str(p), [0.0, 0.0, 0.0], matrix=M)
        r = rows["material"][0]
        # Off-diagonal covariance must be positive because M[0,1]=0.5 and M[1,0]=0.5
        assert r["cov"][0, 1] > 0.0
        # Because Cov(R, G) > 0, Var(D_R - 1.0 * D_G) < Var(D_R) + Var(D_G)
        diag_only = r["sd"][0] ** 2 + r["sd"][1] ** 2 + pooled_fit.SIG_MODEL ** 2
        assert pooled_fit.var(r, 0, 1.0) < diag_only
        # Object mean SD must reflect the noisy 500-SD square (not collapse to the 10-SD square!)
        rows_clean_only = dict(picks)
        rows_clean_only["frames"] = {
            "F1": {
                "light": "daylight",
                "s": 1.0,
                "squares": [_square([20000, 20000, 20000], obj="wall", sd=(10.0, 10.0, 10.0), size=32)],
            }
        }
        p2 = tmp_path / "cov_clean.json"
        p2.write_text(json.dumps(rows_clean_only), encoding="utf-8")
        r_clean = pooled_fit.load(str(p2), [0.0, 0.0, 0.0], matrix=M)[0]["material"][0]
        assert r["sd"][0] > 5.0 * r_clean["sd"][0]


class TestPooledFitSearchGate:
    def test_search_gate_not_bypassed_by_prior_with_no_material_rows(self, tmp_path):
        picks = {
            "frames": {
                "F1": {
                    "light": "daylight", "s": 1.0, "searches": 1,
                    "squares": [_square(_rgb_from_density([0.7, 0.9, 1.1]), basis="uncertain", obj="wall1")],
                },
                "F2": {
                    "light": "daylight", "s": 1.0, "searches": 1,
                    "squares": [_square(_rgb_from_density([0.72, 0.92, 1.12]), basis="uncertain", obj="wall2")],
                },
            }
        }
        picks_path = tmp_path / "picks.json"
        out_path = tmp_path / "out.json"
        picks_path.write_text(json.dumps(picks), encoding="utf-8")

        pooled_fit.main([
            str(picks_path),
            "--prior", "0.82,1.04,0.05",
            "--green", "1,0.0",
            "--json", str(out_path),
        ])
        res = json.loads(out_path.read_text(encoding="utf-8"))
        assert res["search_again"] == ["F1", "F2"]
        assert "no material rows" in res["checks"]
        assert "namicolor" not in res["frames"]["F1"]
        assert "edit_profile" not in res["frames"]["F1"]

    def test_search_gate_not_bypassed_when_single_material_per_frame(self, tmp_path):
        picks = {
            "frames": {
                "F1": {
                    "light": "daylight", "s": 1.0, "searches": 1,
                    "squares": [_square(_rgb_from_density([0.7, 0.9, 1.1]), basis="material", obj="sign")],
                },
                "F2": {
                    "light": "daylight", "s": 1.0, "searches": 1,
                    "squares": [_square(_rgb_from_density([0.75, 0.95, 1.15]), basis="uncertain", obj="road")],
                },
            }
        }
        picks_path = tmp_path / "picks.json"
        out_path = tmp_path / "out.json"
        picks_path.write_text(json.dumps(picks), encoding="utf-8")

        pooled_fit.main([
            str(picks_path),
            "--prior", "0.82,1.04,0.05",
            "--green", "1,0.0",
            "--json", str(out_path),
        ])
        res = json.loads(out_path.read_text(encoding="utf-8"))
        assert res["search_again"] == ["F2"]
        assert "namicolor" not in res["frames"]["F1"]

    def test_search_gate_passes_after_second_search_or_preset(self, tmp_path):
        picks = {
            "frames": {
                "F1": {
                    "light": "daylight", "s": 1.0, "searches": 2,
                    "squares": [_square(_rgb_from_density([0.7, 0.9, 1.1]), basis="uncertain", obj="wall1")],
                },
                "F2": {
                    "light": "daylight", "s": 1.0, "searches": 2,
                    "squares": [_square(_rgb_from_density([0.72, 0.92, 1.12]), basis="uncertain", obj="wall2")],
                },
            }
        }
        picks_path = tmp_path / "picks.json"
        out_path = tmp_path / "out.json"
        picks_path.write_text(json.dumps(picks), encoding="utf-8")

        pooled_fit.main([
            str(picks_path),
            "--prior", "0.82,1.04,0.05",
            "--green", "1,0.0",
            "--json", str(out_path),
        ])
        res = json.loads(out_path.read_text(encoding="utf-8"))
        assert res["search_again"] == []
        assert "edit_profile" in res["frames"]["F1"]

        picks["frames"]["F1"]["searches"] = 1
        picks["frames"]["F2"]["searches"] = 1
        picks_path.write_text(json.dumps(picks), encoding="utf-8")
        pooled_fit.main([
            str(picks_path),
            "--slopes", "0.82,1.04",
            "--green", "1,0.0",
            "--json", str(out_path),
        ])
        res2 = json.loads(out_path.read_text(encoding="utf-8"))
        assert res2["search_again"] == []
        assert "edit_profile" in res2["frames"]["F1"]


class TestPooledFitMatrixExposureCompensation:
    def test_status_m_non_unit_row_sum_s2_roundtrip(self, tmp_path):
        M = np.array([
            [1.15, -0.22, -0.05],
            [-0.10, 1.24, -0.18],
            [-0.04, -0.19, 1.35],
        ], dtype=np.float64)
        M_str = ",".join(str(v) for v in M.reshape(-1))
        kR_true, kB_true = 0.84, 1.06
        off_R, off_B = -0.08, 0.12

        def make_frame_squares(s):
            return [
                _square(_rgb_from_density([kR_true * dg + off_R, dg, kB_true * dg + off_B], s=s, matrix=M),
                        obj=f"patch_{i}")
                for i, dg in enumerate([0.65, 1.00, 1.35])
            ]

        picks = {
            "frames": {
                "F1": {"light": "daylight", "s": 1.0, "searches": 2, "squares": make_frame_squares(1.0)},
                "F2": {"light": "daylight", "s": 2.0, "searches": 2, "squares": make_frame_squares(2.0)},
                "F3": {"light": "daylight", "s": 0.5, "searches": 2, "squares": make_frame_squares(0.5)},
            }
        }
        picks_path = tmp_path / "picks.json"
        out1 = tmp_path / "out1.json"
        out2 = tmp_path / "out2.json"
        picks_path.write_text(json.dumps(picks), encoding="utf-8")

        rows, _ = pooled_fit.load(str(picks_path), [0.0, 0.0, 0.0], matrix=M)
        by_f = {f: [r["D"] for r in rows["material"] if r["frame"] == f] for f in ("F1", "F2", "F3")}
        for i in range(3):
            np.testing.assert_allclose(by_f["F1"][i], by_f["F2"][i], atol=1e-12)
            np.testing.assert_allclose(by_f["F1"][i], by_f["F3"][i], atol=1e-12)

        base_D = np.array([0.45, 0.50, 0.58])
        base_f1 = _rgb_from_density(base_D, s=1.0, matrix=M)
        base_f2 = _rgb_from_density(base_D, s=2.0, matrix=M)
        pooled_fit.main([
            str(picks_path), "--matrix", M_str,
            "--base", ",".join(f"{v:.10f}" for v in base_f1), "--base-frame", "F1",
            "--json", str(out1),
        ])
        pooled_fit.main([
            str(picks_path), "--matrix", M_str,
            "--base", ",".join(f"{v:.10f}" for v in base_f2), "--base-frame", "F2",
            "--json", str(out2),
        ])
        r1 = json.loads(out1.read_text(encoding="utf-8"))
        r2 = json.loads(out2.read_text(encoding="utf-8"))
        assert r1["frames"]["F1"]["diagnostics"]["s_G"] == pytest.approx(
            r2["frames"]["F1"]["diagnostics"]["s_G"], abs=1e-11
        )
        assert r1["frames"]["F1"]["namicolor"]["black_mode"] == "luminance_black"

        test_D = np.array([0.85, 1.05, 1.28])

        def art_q(nc, avg_frame):
            D_mask = pooled_fit.scan_density(avg_frame, [0.0, 0.0, 0.0], matrix=M)
            g = nc["namicolor_input_gain"]
            q0 = 1.0 + g * (D_mask - math.log10(16.0))
            den = 1.0 - np.array(nc["namicolor_gain"])
            return (q0 + np.array(nc["namicolor_shift"]) + nc["namicolor_master_shift"]) / den

        q_f1 = art_q(r1["frames"]["F1"]["namicolor"], _rgb_from_density(test_D, s=1.0, matrix=M))
        q_f2 = art_q(r1["frames"]["F2"]["namicolor"], _rgb_from_density(test_D, s=2.0, matrix=M))
        q_f3 = art_q(r1["frames"]["F3"]["namicolor"], _rgb_from_density(test_D, s=0.5, matrix=M))
        np.testing.assert_allclose(q_f1, q_f2, atol=1e-11)
        np.testing.assert_allclose(q_f1, q_f3, atol=1e-11)


class TestPooledFitValidationManifestCurvature:
    @pytest.mark.parametrize("bad_args", [
        ["--flare", "-1,0,0"],
        ["--flare", "40000,0,0"],
        ["--slopes", "0,1"],
        ["--prior", "-0.5,1.0,0.05"],
        ["--floor", "0"],
        ["--input-gamma", "-1"],
        ["--w", "0"],
        ["--input-gain", "0"],
    ])
    def test_invalid_numeric_inputs_rejected(self, tmp_path, bad_args):
        picks = {
            "frames": {
                "F1": {
                    "light": "daylight", "s": 1.0, "searches": 2,
                    "squares": [_square([10000, 10000, 10000], obj="a")],
                }
            }
        }
        p = tmp_path / "picks.json"
        p.write_text(json.dumps(picks), encoding="utf-8")
        with pytest.raises(SystemExit):
            pooled_fit.main([str(p)] + bad_args)

    def test_invalid_s_rejected(self, tmp_path):
        picks = {
            "frames": {
                "F1": {"light": "daylight", "s": -1.0, "squares": [_square([10000, 10000, 10000])]}
            }
        }
        p = tmp_path / "picks.json"
        p.write_text(json.dumps(picks), encoding="utf-8")
        with pytest.raises(SystemExit):
            pooled_fit.main([str(p), "--slopes", "0.8,1.0"])

    def test_manifest_precision_final_residuals_and_nonlinearity_warning(self, tmp_path, capsys):
        frames = {}
        for fi, (fname, off_r) in enumerate([("F1", -0.05), ("F2", 0.00), ("F3", 0.08)]):
            sqs = []
            for j, dg in enumerate([0.50, 0.85, 1.20, 1.55]):
                dr = 0.85 * dg + 0.18 * ((dg - 1.2) ** 2) + off_r
                db = 1.02 * dg + 0.05 + 0.01 * fi
                sqs.append(_square(_rgb_from_density([dr, dg, db], flare=(123.4567, 89.1234, 45.6789)), obj=f"o{j}"))
            frames[fname] = {"light": "daylight", "s": 1.0, "searches": 2, "squares": sqs}
        p = tmp_path / "picks.json"
        out = tmp_path / "out.json"
        p.write_text(json.dumps({"frames": frames}), encoding="utf-8")

        pooled_fit.main([
            str(p),
            "--flare", "123.4567,89.1234,45.6789",
            "--green", "1,0.0",
            "--basis", "Rec2020/raw_linear",
            "--json", str(out),
        ])
        captured = capsys.readouterr().out
        res = json.loads(out.read_text(encoding="utf-8"))

        m = res["manifest"]
        for key in ("basis", "matrix", "color_matrix", "floor", "gamma", "W", "black_mode", "flare"):
            assert key in m
        assert m["basis"] == "Rec2020/raw_linear"
        assert m["black_mode"] == "open_linear"
        assert m["flare"][0] == pytest.approx(123.4567 / 65535.0, abs=1e-12)
        assert res["frames"]["F1"]["namicolor"]["flare"][0] == pytest.approx(123.4567 / 65535.0, abs=1e-12)

        assert len(res["material"]) == 12
        assert "resid_fit" in res["material"][0] and "resid_final" in res["material"][0]
        assert "fit_rms_mD" in res["residual_summary"]["R"]
        assert "final_rms_mD" in res["residual_summary"]["R"]
        assert any(
            abs(row["resid_final"][0] - row["resid_fit"][0]) > 0.1
            for row in res["material"]
        )

        curv_r = res["curvature"]["R"]
        assert curv_r["tested"] is True
        assert curv_r["bent"] is True
        assert curv_r["warning"] == "nonlinearity"
        assert len(curv_r["possible_causes"]) >= 4
        assert "TransmissionFloor" in curv_r["flare_caveat"]
        assert "do not blindly refit with --flare" in captured.lower()
        assert ": refit with --flare" not in captured.lower()
        assert "WARNING: axis R nonlinearity" in captured


# ===========================================================================
# 2. calibrate_film.py tests
# ===========================================================================

class TestCalibrateFilmPrimitives:
    def test_ciede2000_sharma2005_reference_pairs(self):
        pairs = [
            ([50.0, 2.6772, -79.7751], [50.0, 0.0, -82.7485], 2.0425),
            ([50.0, 3.1571, -77.2803], [50.0, 0.0, -82.7485], 2.8615),
            ([50.0, -1.3802, -84.2814], [50.0, 0.0, -82.7485], 1.0000),
            ([50.0, 0.0, 0.0], [50.0, -1.0, 2.0], 2.3669),
            ([60.2574, -34.0099, 36.2677], [60.4626, -34.1751, 39.4387], 1.2644),
            ([63.0109, -31.0961, -5.8663], [62.8187, -29.7946, -4.0864], 1.2630),
            ([50.0, 2.5, 0.0], [73.0, 25.0, -18.0], 27.1492),
        ]
        for l1, l2, exp in pairs:
            got = float(calibrate_film.ciede2000(np.array(l1), np.array(l2)))
            assert got == pytest.approx(exp, abs=1e-4)

    def test_pchip_monotonic_and_linear_extrapolation(self):
        xs = np.array([0.2, 0.5, 0.9, 1.3, 1.8])
        ys = np.array([-2.0, -1.3, -0.6, -0.1, 0.2])
        grid = np.linspace(-0.2, 2.3, 200)
        vals = calibrate_film.pchip_eval(xs, ys, grid)
        assert np.all(np.diff(vals) > 0.0)
        np.testing.assert_allclose(calibrate_film.pchip_eval(xs, ys, xs), ys, atol=1e-12)
        d = calibrate_film.pchip_slopes(xs, ys)
        assert calibrate_film.pchip_eval(xs, ys, 0.0) == pytest.approx(ys[0] + d[0] * (0.0 - xs[0]), abs=1e-12)
        assert calibrate_film.pchip_eval(xs, ys, 2.2) == pytest.approx(ys[-1] + d[-1] * (2.2 - xs[-1]), abs=1e-12)

    def test_verify_scanner_trc_linear_vs_srgb(self):
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")
        evs = {"B-2": -2.0, "B-1": -1.0, "B0": 0.0, "B+1": 1.0, "B+2": 2.0}
        lin_patches = {}
        srgb_patches = {}
        for name, ev in evs.items():
            E = np.clip(ref_rgb * (2.0 ** ev), 1e-5, 100.0)
            D = np.stack([
                0.30 + 0.58 * (np.log10(E[:, 0]) + 1.8),
                0.45 + 0.63 * (np.log10(E[:, 1]) + 1.8),
                0.60 + 0.66 * (np.log10(E[:, 2]) + 1.8),
            ], axis=-1)
            t = 10.0 ** (-D)
            lin_patches[name] = t
            srgb_patches[name] = np.where(t <= 0.0031308, 12.92 * t, 1.055 * np.power(t, 1.0 / 2.4) - 0.055)

        rep_lin = calibrate_film.verify_scanner_trc(lin_patches, evs, "D65")
        assert rep_lin["verdict"] == "verified_linear"
        assert rep_lin["recommended_trc"] == "linear"
        assert rep_lin["ambiguous"] is False
        assert 0.55 <= rep_lin["candidates"]["linear"]["mid_slope_g"] <= 0.70

        rep_srgb = calibrate_film.verify_scanner_trc(srgb_patches, evs, "D65")
        assert rep_srgb["recommended_trc"] == "srgb"
        assert rep_srgb["verdict"] == "likely_srgb_encoded"
        assert not rep_srgb["candidates"]["linear"]["physically_plausible_c41"]

    def test_verify_scanner_trc_pure_power_unbiased_and_flare_aware(self):
        """Codex exact P1 counterexample: t = 10^(-(1.6 + 0.63*log10(refRGB*2^EV))/gamma).
        Must compare in common EV units (NOT favor gamma_1.8 on raw density RMS!) and
        report tied plausible power exponents as `unverified_ambiguous_trc`. Also verifies
        that non-zero flare is accounted for cleanly.
        """
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")
        evs = {"B-2": -2.0, "B-1": -1.0, "B0": 0.0, "B+1": 1.0, "B+2": 2.0}
        for true_gamma in (1.8, 2.2):
            patches = {}
            for name, ev in evs.items():
                E = np.maximum(ref_rgb * (2.0 ** ev), 1e-6)
                D_lin = 1.6 + 0.63 * np.log10(E)
                patches[name] = np.clip(10.0 ** (-D_lin / true_gamma), 1e-5, 1.0)
            rep = calibrate_film.verify_scanner_trc(patches, evs, "D65")
            # Both gamma_1.8 and gamma_2.2 are plausible and mathematically tied in EV units!
            assert rep["verdict"] == "unverified_ambiguous_trc"
            assert rep["ambiguous"] is True
            assert "gamma_1.8" in rep["ambiguous_candidates"]
            assert "gamma_2.2" in rep["ambiguous_candidates"]
            # Must decode the recommended label without ValueError!
            dec = calibrate_film.apply_trc_decode(patches["B0"], rep["recommended_trc"])
            assert dec.shape == (24, 3) and np.all(np.isfinite(dec))

        # Flare-aware TRC verification: linear scan with flare=0.02 (unclipped densities)
        flare = (0.02, 0.02, 0.02)
        fl_patches = {}
        for name, ev in evs.items():
            E = np.maximum(ref_rgb * (2.0 ** ev), 1e-6)
            D = 1.6 + 0.63 * np.log10(E)
            fl_patches[name] = np.clip(10.0 ** (-D) + 0.02, 1e-5, 1.0)
        rep_with_flare = calibrate_film.verify_scanner_trc(fl_patches, evs, "D65", flare=flare)
        rep_no_flare = calibrate_film.verify_scanner_trc(fl_patches, evs, "D65", flare=(0.0, 0.0, 0.0))
        assert rep_with_flare["verdict"] == "verified_linear"
        ev_with_fl = rep_with_flare["candidates"]["linear"]["collapse_rms_ev"]
        ev_no_fl = rep_no_flare["candidates"]["linear"]["collapse_rms_ev"]
        assert ev_with_fl < 1e-4
        assert ev_with_fl < ev_no_fl


class TestCalibrateFilmBlackModesAndMatrixBasis:
    def test_black_mode_code95_and_no_8_clamp_exact_engine_parity(self):
        """Codex exact P1 counterexample: at neutral code 95 (h = -590/300) with W=0.9,
        open_linear predicts ~0.009718 while luminance_black and cineon_channel yield 0.0.
        Also verify no artificial +/-8 clamp on h.
        """
        W = 0.9
        h95 = -(685.0 - 95.0) / 300.0
        # Identity D -> h curve passing through (D=1.0, h=h95) and (D=2.0, h=9.0)
        hd_d = [np.array([1.0, 2.0]) for _ in range(3)]
        hd_h = [np.array([h95, 9.0]) for _ in range(3)]
        t_code95 = np.array([[0.1, 0.1, 0.1]])  # D = 1.0 -> h = h95
        t_high = np.array([[0.01, 0.01, 0.01]])  # D = 2.0 -> h = 9.0 (> 8.0!)

        e_open = calibrate_film.apply_film_model(
            t_code95, np.eye(3), hd_d, hd_h, np.eye(3), W=W, black_mode="open_linear",
        )
        e_lum = calibrate_film.apply_film_model(
            t_code95, np.eye(3), hd_d, hd_h, np.eye(3), W=W, black_mode="luminance_black",
        )
        e_cin = calibrate_film.apply_film_model(
            t_code95, np.eye(3), hd_d, hd_h, np.eye(3), W=W, black_mode="cineon_channel",
        )
        np.testing.assert_allclose(e_open[0], W * (10.0 ** h95), rtol=1e-6)
        assert e_open[0, 1] == pytest.approx(0.009718, abs=1e-5)
        np.testing.assert_allclose(e_lum[0], 0.0, atol=1e-15)
        np.testing.assert_allclose(e_cin[0], 0.0, atol=1e-15)

        # No artificial +/-8 clamp: h=9.0 -> W * 10^9
        e_hi = calibrate_film.apply_film_model(
            t_high, np.eye(3), hd_d, hd_h, np.eye(3), W=W, black_mode="open_linear",
        )
        np.testing.assert_allclose(e_hi[0], W * 1e9, rtol=1e-9)

    @pytest.mark.parametrize("black_mode", ["open_linear", "luminance_black", "cineon_channel"])
    def test_fit_score_and_arp_parity_under_selected_black_mode(self, black_mode):
        """Train, evaluate, serialize, and verify exact prediction parity under EVERY black_mode."""
        W = 0.9
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")
        M_D_true = np.array([[1.0, 0.12, -0.04], [0.05, 1.0, -0.08], [0.03, -0.06, 1.0]], dtype=np.float64)
        M_RGB_true = np.array([[1.08, -0.06, -0.02], [-0.03, 1.07, -0.04], [-0.02, 0.05, 0.97]], dtype=np.float64)
        M_D_inv = np.linalg.inv(M_D_true)
        M_RGB_inv = np.linalg.inv(M_RGB_true)

        # Invert exact target black_mode forward equations to synthesize clean brackets
        c0 = W * calibrate_film.CINEON_B / (1.0 - calibrate_film.CINEON_B)
        evs = {"B-1": -1.0, "B0": 0.0, "B+1": 1.0}
        patches = {}
        for name, ev in evs.items():
            E_scene = ref_rgb * (2.0 ** ev)
            E_film = np.maximum(E_scene @ M_RGB_inv.T, 1e-5)
            if black_mode == "open_linear":
                H = np.log10(E_film / W)
            elif black_mode == "cineon_channel":
                H = np.log10(1.0 + E_film / c0) - calibrate_film.CINEON_SPAN
            else:
                # For luminance_black: Y_film = lumW @ E_film, Y_lifted = Y_film + c0,
                # scale = Y_film / (Y_film + c0), so E_lifted = E_film * (Y_film + c0) / Y_film
                Y_f = E_film @ calibrate_film.LUM_W_REC2020
                E_lifted = E_film * ((Y_f + c0) / np.maximum(Y_f, 1e-9))[:, None]
                H = np.log10(np.maximum(E_lifted / c0, 1e-9)) - calibrate_film.CINEON_SPAN
            D_ana = 1.2 + 0.62 * H
            D_scan = 0.7 + (D_ana - 0.7) @ M_D_inv.T
            patches[name] = np.clip(10.0 ** (-D_scan), 1e-5, 1.0)

        model = calibrate_film.fit_calibration(
            patches, evs, "D65", n_knots=5, W=W, black_mode=black_mode, max_iter=60,
        )
        arp = calibrate_film.build_arp_snippet(
            model, black_mode=black_mode, input_profile="(none)", source_id="Nikon LS-5000",
        )
        parity_err = calibrate_film.verify_serialized_model_parity(
            model, arp, patches, black_mode=black_mode,
        )
        assert parity_err < 1e-12

        # Verify art_mcp loads & validates MatrixBasis cleanly!
        kf = art_kf.loads(arp)
        assert kf["Color Management"]["InputProfile"] == "(none)"
        assert kf["Color Management"]["WorkingProfile"] == "Rec2020"
        assert kf["White Balance"]["Enabled"] == "true"
        assert kf["White Balance"]["Setting"] == "CustomMult"
        assert kf["White Balance"]["Multipliers"] == "1;1;1"
        assert kf["Film Negative"]["BlackMode"] == black_mode
        art_fn.check_namicolor_matrix_basis(FilmNegative(), kf)

    def test_identity_md_emits_identity_preset_and_validates(self):
        model = {
            "density_matrix": np.eye(3, dtype=np.float64),
            "color_matrix": np.eye(3, dtype=np.float64),
            "hd_knots_d": [np.array([0.2, 1.5]) for _ in range(3)],
            "hd_knots_h": [np.array([-1.5, 0.2]) for _ in range(3)],
            "W": 0.9,
            "floor": calibrate_film.DEFAULT_FLOOR,
            "flare": [0.0, 0.0, 0.0],
        }
        arp = calibrate_film.build_arp_snippet(model)
        kf = art_kf.loads(arp)
        assert kf["Film Negative"]["MatrixPreset"] == "identity"
        assert "MatrixBasis" not in kf["Film Negative"]
        art_fn.check_namicolor_matrix_basis(FilmNegative(), kf)


class TestCalibrateFilmLeakFreeCVAndCLI:
    def test_neutral_only_gain_fit_has_zero_chromatic_leakage(self):
        """Perturbing ONLY chromatic patches (indices 0..17) MUST leave fit_scalar_exposure
        100% unchanged, proving zero chromatic leakage into per-bracket gain alignment.
        """
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")
        pred_a = 0.65 * ref_rgb.copy()
        pred_b = pred_a.copy()
        pred_b[:18] *= 3.5  # huge chromatic perturbation!
        g_a = calibrate_film.fit_scalar_exposure(pred_a, ref_rgb, "D65")
        g_b = calibrate_film.fit_scalar_exposure(pred_b, ref_rgb, "D65")
        assert g_a == pytest.approx(1.0 / 0.65, rel=1e-4)
        assert g_a == pytest.approx(g_b, abs=1e-15)

    def test_duplicate_basenames_ev_grouped_loo_and_train_only_auto_trc(self, tmp_path):
        """Duplicate basenames (`dirA/CC0.tif:0`, `dirB/CC0.tif:0`) must stay distinct,
        EV-grouped LOO must hold out BOTH EV=0 scans together, auto-TRC must run strictly
        inside each training split, and both neutral-gain and fixed-EV metrics are reported.
        """
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")
        dirs = [tmp_path / "dirA", tmp_path / "dirB"]
        for d in dirs:
            d.mkdir()
        corners = np.array([[30, 20], [210, 20], [210, 140], [30, 140]], dtype=np.float64)

        def make_scan(path: pathlib.Path, ev: float):
            E = np.maximum(ref_rgb * (2.0 ** ev), 1e-6)
            D = 1.4 + 0.62 * np.log10(E)
            t = np.clip(10.0 ** (-D), 1e-4, 0.99)
            _write_uint16_tiff(path, _render_synthetic_chart(t), make="Nikon", model="LS-5000")

        p_m1 = dirs[0] / "CC-1.tif"
        p_0a = dirs[0] / "CC0.tif"
        p_0b = dirs[1] / "CC0.tif"  # duplicate basename at same EV!
        p_p1 = dirs[0] / "CC+1.tif"
        make_scan(p_m1, -1.0)
        make_scan(p_0a, 0.0)
        make_scan(p_0b, 0.0)
        make_scan(p_p1, 1.0)

        out_json = tmp_path / "cal.filmcal.json"
        res = calibrate_film.main([
            "--scans", f"{p_m1}:-1", f"{p_0a}:0", f"{p_0b}:0", f"{p_p1}:1",
            "--corners", "30,20,210,20,210,140,30,140",
            "--val-brackets", "loo",
            "--trc", "auto",
            "--knots", "5",
            "--out", str(out_json),
        ])
        assert len(res["scan_paths"]) == 4  # neither duplicate basename overwritten!
        assert res["source_id"] == "Nikon LS-5000"
        val = res["validation_de2000"]
        assert val["mode"] == "leave_one_ev_group_out"
        assert val["gain_fit_scope"] == "neutral_patches_only"
        # 3 EV groups (-1, 0, +1); the EV=0 fold must hold out BOTH dirA/CC0.tif and dirB/CC0.tif!
        assert len(val["folds"]) == 3
        ev0_fold = [f for f in val["folds"] if abs(f["val_ev"]) < 1e-6][0]
        assert len(ev0_fold["val_brackets"]) == 2
        assert "calibrated_fixed_ev" in val
        assert "chromatic_median" in val["calibrated"]
        assert val["calibrated"]["chromatic_median"] < 0.5
        assert val["calibrated_fixed_ev"]["median"] < 0.5

        # Also directly verify cross_validate refuses same-EV leakage and runs auto-TRC only on train
        raw_p = {
            sid: calibrate_film.extract_patches(calibrate_film.load_scan_image(path), corners)[0]
            for sid, path in res["scan_paths"].items()
        }
        evs_map = {sid: (0.0 if "CC0" in sid else (-1.0 if "CC-1" in sid else 1.0)) for sid in raw_p}
        tr_ids = [s for s in raw_p if evs_map[s] != 0.0]
        va_ids = [s for s in raw_p if evs_map[s] == 0.0]
        cv = calibrate_film.cross_validate(raw_p, evs_map, tr_ids, va_ids, trc="auto", n_knots=5)
        assert set(cv["train_trc_report"]["candidates"]["linear"]["fitted_bracket_evs"].keys()) == set(tr_ids)
        # Passing one EV=0 scan in train and one in val MUST raise ValueError!
        with pytest.raises(ValueError, match="EV leakage"):
            calibrate_film.cross_validate(raw_p, evs_map, tr_ids + [va_ids[0]], [va_ids[1]], n_knots=5)

    @pytest.mark.parametrize("true_gamma,film_slope,expected_label", [
        # linear=0.411 < 0.42, gamma_2.2=0.904 > 0.90 -> gamma_1.8 unambiguously recommended
        (1.8, 0.74, "gamma_1.8"),
        # linear=0.218 < 0.42, gamma_1.8=0.393 < 0.42 -> gamma_2.2 unambiguously recommended
        (2.2, 0.48, "gamma_2.2"),
    ])
    def test_cli_auto_and_explicit_gamma_18_and_22_no_crash(
        self, tmp_path, true_gamma, film_slope, expected_label,
    ):
        """Exercise the CLI with BOTH gamma_1.8 and gamma_2.2 auto-recommendations and
        explicit `--trc gamma_1.8` / `--trc gamma_2.2` without raising ValueError!
        """
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")
        scan_args = []
        for ev in (-2.0, -1.0, 0.0, 1.0, 2.0):
            E = np.maximum(ref_rgb * (2.0 ** ev), 1e-6)
            D_lin = 1.5 + film_slope * np.log10(E)
            t_enc = np.clip(10.0 ** (-D_lin / true_gamma), 1e-4, 0.99)
            p = tmp_path / f"scan_{ev:+.0f}.tif"
            _write_uint16_tiff(p, _render_synthetic_chart(t_enc))
            scan_args.append(f"{p}:{ev}")

        for trc_flag in ("auto", expected_label):
            out = tmp_path / f"out_{expected_label}_{trc_flag}.filmcal.json"
            res = calibrate_film.main([
                "--scans", *scan_args,
                "--corners", "30,20,210,20,210,140,30,140",
                "--val-brackets=-1,1",
                "--trc", trc_flag,
                "--knots", "5",
                "--out", str(out),
            ])
            assert res["scanner_trc"]["applied_trc"] == expected_label
            assert res["input_gamma"] == pytest.approx(true_gamma)
            kf = art_kf.loads(res["arp_snippet"])
            assert float(kf["Film Negative"]["InputGamma"]) == pytest.approx(true_gamma)
            assert kf["Color Management"]["InputProfile"] == "(none)"
            art_fn.check_namicolor_matrix_basis(FilmNegative(), kf)


class TestCalibrateFilmLoaderAndFailureGates:
    def test_lossless_16bit_loader_parity_across_strip_deflate_tiled_planar_png(self, tmp_path, monkeypatch):
        """Identical 16-bit samples with subtle low-level codes (1, 2, 3, 257, 513) must
        decode BIT-FOR-BIT IDENTICALLY across uncompressed strip, Deflate+Predictor=2 strip,
        tiled Deflate, planar 16-bit TIFF, and 16-bit RGB PNG; unsupported LZW 16-bit TIFF
        must raise ValueError instead of silently truncating to 8-bit.
        """
        rng = np.random.default_rng(42)
        arr = rng.integers(0, 65536, size=(40, 48, 3), dtype=np.uint16)
        # Embed low-level 16-bit codes that 8-bit truncation destroys!
        arr[0, 0] = [1, 2, 3]
        arr[0, 1] = [257, 513, 770]
        expected = arr.astype(np.float64) / 65535.0

        p_strip = tmp_path / "strip_uncomp.tif"
        p_deflate = tmp_path / "strip_deflate_pred2.tif"
        p_tiled = tmp_path / "tiled_deflate.tif"
        p_planar = tmp_path / "planar_uncomp.tif"
        p_png16 = tmp_path / "scan_16bit.png"
        p_lzw = tmp_path / "strip_lzw_unsupported.tif"

        _write_uint16_tiff(p_strip, arr, compression=1)
        _write_uint16_tiff(p_deflate, arr, compression=8, predictor=2)
        _write_uint16_tiff(p_tiled, arr, compression=8, tiled=True, tile_size=16, predictor=2)
        _write_uint16_tiff(p_planar, arr, compression=1, planar=2)
        _write_uint16_png(p_png16, arr, filter_type=4)
        _write_uint16_tiff(p_lzw, arr, compression=5)

        for p in (p_strip, p_deflate, p_tiled, p_planar, p_png16):
            loaded = calibrate_film.load_scan_image(p)
            np.testing.assert_array_equal(loaded, expected)

        # Simulate absent tifffile -> unsupported LZW 16-bit TIFF MUST raise ValueError (never 8-bit fallback!)
        real_import = builtins.__import__

        def block_tifffile(name, *args, **kwargs):
            if name == "tifffile":
                raise ImportError("blocked for test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_tifffile)
        with pytest.raises(ValueError, match="Refusing silent 8-bit downgrade"):
            calibrate_film.load_scan_image(p_lzw)

    def test_constant_roi_ncc_and_failure_gates(self, tmp_path):
        """Constant/unusable ROI must NOT return NCC=1.0; failed alignment, clipped flat
        channel, and invalid CLI parameters must be rejected explicitly.
        """
        corners = np.array([[30, 20], [210, 20], [210, 140], [30, 140]], dtype=np.float64)
        flat = np.full((160, 240, 3), 0.5, dtype=np.float64)
        _, _, score = calibrate_film.align_bracket_translation(flat, flat, corners)
        assert math.isnan(score)

        # Tiny ROI
        tiny_corners = np.array([[5, 5], [10, 5], [10, 10], [5, 10]], dtype=np.float64)
        _, _, score_tiny = calibrate_film.align_bracket_translation(flat, flat, tiny_corners)
        assert math.isnan(score_tiny)

        # Clipped flat channel rejected by validate_bracket_patches
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")
        bad_med = ref_rgb.copy()
        bad_med[:, 0] = 0.5  # completely flat red channel
        with pytest.raises(ValueError, match="flat/degenerate"):
            calibrate_film.validate_bracket_patches("flat_r", bad_med)

        # Failed alignment rejected by CLI
        good_img = _render_synthetic_chart(np.clip(ref_rgb, 0.05, 0.95))
        flat_img = np.full_like(good_img, 30000)
        p1 = tmp_path / "ref.tif"
        p2 = tmp_path / "flat.tif"
        _write_uint16_tiff(p1, good_img)
        _write_uint16_tiff(p2, flat_img)
        with pytest.raises(SystemExit):
            calibrate_film.main([
                "--scans", f"{p1}:0", f"{p2}:1",
                "--corners", "30,20,210,20,210,140,30,140",
                "--val-brackets", "1",
            ])

        # Invalid CLI parameters rejected
        for bad_flag in (
            ["--floor", "0"],
            ["--floor", "0.9"],
            ["--w", "0"],
            ["--knots", "1"],
            ["--trc", "-1.5"],
            ["--trc", "bogus_trc"],
        ):
            with pytest.raises(SystemExit):
                calibrate_film.main([
                    "--scans", f"{p1}:0", f"{p2}:1",
                    "--corners", "30,20,210,20,210,140,30,140",
                    *bad_flag,
                ])


class TestCalibrateFilmSyntheticRecovery:
    def test_synthetic_end_to_end_recovery_under_half_de2000(self):
        W = 0.9
        ref_rgb, _ = calibrate_film.cc24_reference_rec2020("D65")

        M_D_true = np.array([
            [1.00, 0.22, -0.06],
            [0.10, 1.00, -0.14],
            [0.05, -0.11, 1.00],
        ], dtype=np.float64)
        M_RGB_true = np.array([
            [1.14, -0.11, -0.03],
            [-0.04, 1.12, -0.08],
            [-0.03, 0.09, 0.94],
        ], dtype=np.float64)

        d_true = [
            np.array([0.20, 0.45, 0.72, 1.00, 1.28, 1.54, 1.75]),
            np.array([0.35, 0.62, 0.92, 1.23, 1.54, 1.82, 2.04]),
            np.array([0.50, 0.78, 1.10, 1.42, 1.74, 2.02, 2.25]),
        ]
        h_true = [
            np.array([-2.30, -1.70, -1.20, -0.73, -0.25, 0.25, 0.80]),
            np.array([-2.30, -1.72, -1.22, -0.73, -0.24, 0.26, 0.80]),
            np.array([-2.30, -1.74, -1.23, -0.73, -0.23, 0.27, 0.80]),
        ]

        M_RGB_inv = np.linalg.inv(M_RGB_true)
        M_D_inv = np.linalg.inv(M_D_true)

        evs = {"CC-2": -2.0, "CC-1": -1.0, "CC0": 0.0, "CC+1": 1.0, "CC+2": 2.0}
        patches = {}
        for name, ev in evs.items():
            E_scene = ref_rgb * (2.0 ** ev)
            E_film = np.maximum(E_scene @ M_RGB_inv.T, 1e-6)
            H = np.log10(E_film / W)
            D_ana = np.empty_like(H)
            for c in range(3):
                D_ana[:, c] = calibrate_film.pchip_eval(h_true[c], d_true[c], H[:, c])
            D_scan = 0.7 + (D_ana - 0.7) @ M_D_inv.T
            patches[name] = np.clip(10.0 ** (-D_scan), 1e-5, 1.0)

        cv = calibrate_film.cross_validate(
            patches, evs,
            train_names=["CC-2", "CC0", "CC+2"],
            val_names=["CC-1", "CC+1"],
            illuminant="D65",
            n_knots=7,
            W=W,
        )
        cal = cv["calibrated_val"]
        naive = cv["naive_linear_val"]

        assert cal["median"] < 0.5, f"expected calibrated median dE2000 < 0.5, got {cal['median']}"
        assert cal["chromatic_median"] < 0.5
        assert cal["p95"] < 0.5
        assert cv["calibrated_val_fixed_ev"]["median"] < 0.5
        assert naive["median"] > 3.0
        assert cal["median"] < 0.10 * naive["median"]
        np.testing.assert_allclose(cv["train_model"]["density_matrix"], M_D_true, atol=0.05)
        np.testing.assert_allclose(cv["train_model"]["color_matrix"], M_RGB_true, atol=0.05)

        arp = calibrate_film.build_arp_snippet(cv["train_model"], black_mode="open_linear")
        kf = art_kf.loads(arp)
        assert kf["Color Management"]["InputProfile"] == "(none)"
        assert kf["Color Management"]["WorkingProfile"] == "Rec2020"
        assert kf["White Balance"]["Setting"] == "CustomMult"
        assert kf["Film Negative"]["MatrixPreset"] == "custom"
        assert "MatrixBasis" in kf["Film Negative"]
        art_fn.check_namicolor_matrix_basis(FilmNegative(), kf)
        for forbidden in ("Method=", "RedRatio=", "GreenExponent=", "BlueRatio=", "BackCompat="):
            assert forbidden not in arp


class TestCalibrateFilmSoftToe:
    def _dummy_model(self, black_mode="open_linear"):
        M_D = np.array([
            [1.00, 0.25, -0.05],
            [0.10, 1.00, -0.10],
            [0.05, -0.10, 1.00],
        ], dtype=np.float64)
        M_RGB = np.eye(3, dtype=np.float64)
        d_knots = [
            np.linspace(0.35, 1.55, 7),
            np.linspace(0.45, 1.65, 7),
            np.linspace(0.55, 1.75, 7),
        ]
        h_knots = [
            np.linspace(-1.85, 0.45, 7),
            np.linspace(-1.85, 0.45, 7),
            np.linspace(-1.85, 0.45, 7),
        ]
        return {
            "density_matrix": M_D,
            "color_matrix": M_RGB,
            "hd_knots_d": d_knots,
            "hd_knots_h": h_knots,
            "reference_bracket": "CC0",
            "reference_ev": 0.0,
            "W": 0.9,
            "floor": calibrate_film.DEFAULT_FLOOR,
            "flare": [0.0, 0.0, 0.0],
            "black_mode": black_mode,
        }

    def test_apply_soft_toe_extends_knots_preserves_chart_support_and_roundtrips(self):
        model = self._dummy_model()
        base_d_scan = np.array([0.16, 0.22, 0.29], dtype=np.float64)
        st = calibrate_film.apply_soft_toe_to_model(model, base_d_scan, p=2.5)

        assert st["soft_toe_p"] == pytest.approx(2.5)
        assert st["base_density"] == pytest.approx(base_d_scan.tolist())
        for c in range(3):
            ds = st["hd_knots_d"][c]
            hs = st["hd_knots_h"][c]
            n_added = len(ds) - 7
            assert 1 <= n_added <= calibrate_film.SOFT_TOE_MAX_ADDED_KNOTS
            assert np.all(np.diff(ds) > 0.0)
            assert np.all(np.diff(hs) > 0.0)
            # ALL 7 fitted ColorChecker knots must be preserved verbatim (zero chart distortion!)
            np.testing.assert_allclose(ds[n_added:], model["hd_knots_d"][c], atol=1e-12)
            np.testing.assert_allclose(hs[n_added:], model["hd_knots_h"][c], atol=1e-12)
            # Base knot bends strictly below linear tangent extrapolation with bounded sub-base slope
            s0 = float(calibrate_film.pchip_slopes(model["hd_knots_d"][c], model["hd_knots_h"][c])[0])
            h_extrap = model["hd_knots_h"][c][0] + s0 * (ds[0] - model["hd_knots_d"][c][0])
            assert hs[0] < h_extrap - 0.15
            sub_slope_ev = float(calibrate_film.pchip_slopes(ds, hs)[0]) * 0.01 / math.log10(2.0)
            assert 0.0 < sub_slope_ev <= 0.45

        arp = calibrate_film.build_arp_snippet(st, black_mode="open_linear")
        test_patches = {"CC0": np.clip(10.0 ** (-np.linspace([0.20, 0.26, 0.33], [1.4, 1.5, 1.6], 24)), 1e-5, 1.0)}
        err = calibrate_film.verify_serialized_model_parity(st, arp, test_patches, black_mode="open_linear")
        assert err < 1e-6

    def test_apply_soft_toe_narrow_gap_preserves_first_knot_and_bounds_extrapolation(self):
        # Codex P1-4 regressions:
        # 1) 7 linear knots, gap = 0.02 D: adjacent spacing >= 0.012 D, first chart interval
        #    interior PCHIP drift < 0.05 EV, fitted knots exact (0 EV shift).
        model = self._dummy_model()
        model["density_matrix"] = np.eye(3, dtype=np.float64)
        xs_lin = 0.4 + 0.2 * np.arange(7, dtype=np.float64)
        ys_lin = 1.65 * (xs_lin - 0.4)
        model["hd_knots_d"] = [xs_lin.copy() for _ in range(3)]
        model["hd_knots_h"] = [ys_lin.copy() for _ in range(3)]
        st = calibrate_film.apply_soft_toe_to_model(model, [0.38, 0.38, 0.38], p=2.5)
        grid = np.linspace(xs_lin[0], xs_lin[1], 101)
        orig_eval = calibrate_film.pchip_eval(xs_lin, ys_lin, grid)
        for c in range(3):
            ds = st["hd_knots_d"][c]
            hs = st["hd_knots_h"][c]
            n_added = len(ds) - 7
            assert float(np.min(np.diff(ds))) >= calibrate_film.SOFT_TOE_MIN_STEP_D - 1e-12
            np.testing.assert_allclose(ds[n_added:], xs_lin, atol=1e-12)
            np.testing.assert_allclose(hs[n_added:], ys_lin, atol=1e-12)
            drift_ev = float(np.max(np.abs(calibrate_film.pchip_eval(ds, hs, grid) - orig_eval))) / math.log10(2.0)
            assert drift_ev < 0.05
            assert float(calibrate_film.pchip_slopes(ds, hs)[0]) <= calibrate_film.SOFT_TOE_MAX_SLOPE_DEX_PER_D + 1e-9

        # 2) Continuity across gap 0.017142 -> 0.017143 (and 0.012..0.050): no base jump
        st_a = calibrate_film.apply_soft_toe_to_model(model, [0.4 - 0.017142] * 3, p=2.5)
        st_b = calibrate_film.apply_soft_toe_to_model(model, [0.4 - 0.017143] * 3, p=2.5)
        jump_ev = abs(st_a["hd_knots_h"][0][0] - st_b["hd_knots_h"][0][0]) / math.log10(2.0)
        assert jump_ev < 0.01

        # 3) Steep first chart interval (gap=0.016, 0.04-spaced knots): actual PCHIP end derivative <= 12.0
        xs_s = 0.4 + 0.04 * np.arange(7, dtype=np.float64)
        ys_s = np.array([0.0, 0.36, 0.4, 0.5, 0.6, 0.7, 0.8], dtype=np.float64)
        model["hd_knots_d"] = [xs_s.copy() for _ in range(3)]
        model["hd_knots_h"] = [ys_s.copy() for _ in range(3)]
        st_s = calibrate_film.apply_soft_toe_to_model(model, [0.4 - 0.016] * 3, p=2.5)
        for c in range(3):
            ds = st_s["hd_knots_d"][c]
            hs = st_s["hd_knots_h"][c]
            assert float(calibrate_film.pchip_slopes(ds, hs)[0]) <= calibrate_film.SOFT_TOE_MAX_SLOPE_DEX_PER_D + 1e-9

    def test_apply_soft_toe_rejects_non_open_linear_and_invalid_base(self):
        with pytest.raises(ValueError, match="open_linear"):
            calibrate_film.apply_soft_toe_to_model(self._dummy_model("luminance_black"), [0.16, 0.22, 0.29])
        with pytest.raises(ValueError, match="not strictly below"):
            calibrate_film.apply_soft_toe_to_model(self._dummy_model(), [0.50, 0.55, 0.65])
        with pytest.raises(ValueError, match="sharpness p"):
            calibrate_film.apply_soft_toe_to_model(self._dummy_model(), [0.16, 0.22, 0.29], p=0.2)


# ===========================================================================
# 3. black_curve.py legacy deprecation test
# ===========================================================================

class TestBlackCurveDeprecated:
    def test_black_curve_deprecated_but_still_works(self, capsys):
        black_curve.main(["--ev", "1.0", "--w", "0.9"])
        cap = capsys.readouterr()
        assert "deprecated" in cap.err.lower()
        data = json.loads(cap.out)
        assert data["deprecated"] is True
        assert data["legacy_mode"] == "cineon_channel"
        assert data["exposure"]["black"] < 0.0
        assert data["tone_curve"]["mode"] == "Luminance"
