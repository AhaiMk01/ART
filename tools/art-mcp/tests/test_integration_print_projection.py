"""Stage 3 Print Projection integration tests against the real libART / ART-cli backend.

Skipped unless ``ART_DIR`` names a current ART build with ``libART`` and Print
Projection protocol v1. Run explicitly with:

    pytest -m integration tests/test_integration_print_projection.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp.client.client import Client
from PIL import Image

from art_mcp import artdir, keyfile
from art_mcp.backend import LibArtBackend, ServerBackend
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server

ART_DIR = artdir.find_art_dir(None, os.environ, None) if os.environ.get("ART_DIR") else None
LIBART = artdir.find_libart(ART_DIR) if ART_DIR else None
ART_CLI = artdir.find_cli(ART_DIR) if ART_DIR else None

pytestmark = [
    pytest.mark.integration,
    pytest.mark.anyio,
    pytest.mark.skipif(
        LIBART is None and ART_CLI is None,
        reason="ART_DIR does not name an ART build with libART or ART-cli",
    ),
]

VALID_CUSTOM_STOCK: dict[str, Any] = {
    "schema": "art.print-stock",
    "version": 1,
    "id": "integration_demo_paper",
    "name": "Integration Demo Paper",
    "medium": "paper",
    "provenance": {
        "author": "ART integration test",
        "source": "analytic",
        "revision": "1",
        "license": "CC0-1.0",
        "process": "synthetic",
        "geometry": "ideal",
        "method": "creative",
        "notes": "Synthetic neutral primaries fixture for integration testing",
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


def _negative_bradford_380nm_stock() -> dict[str, Any]:
    """Transmission spectral stock with a single 380 nm spike SPD that passes
    shape checks but yields negative Bradford M cone response."""
    wavelengths = list(range(380, 735, 5))
    n = len(wavelengths)
    spike = [1.0] + [0.0] * (n - 1)
    flat_dye = [0.2] * n
    flat_base = [0.05] * n
    return {
        "schema": "art.print-stock",
        "version": 1,
        "id": "bad_380nm_spike",
        "name": "Negative Bradford 380nm Spike",
        "medium": "film",
        "provenance": {
            "author": "ART test",
            "source": "synthetic",
            "revision": "1",
            "license": "CC0-1.0",
            "process": "synthetic",
            "geometry": "ideal",
            "method": "creative",
            "notes": "Negative Bradford M regression fixture",
        },
        "coupling": {
            "sceneMatrix": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
            "beta": [0.6, 0.6, 0.6],
            "layerMix": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
            "grayLogH": [0, 0, 0],
            "flashRatio": [1, 1, 1],
        },
        "curves": [
            {"knots": [[-2, 0.1], [0, 1.0], [2, 2.5]]},
            {"knots": [[-2, 0.1], [0, 1.0], [2, 2.5]]},
            {"knots": [[-2, 0.1], [0, 1.0], [2, 2.5]]},
        ],
        "model": {
            "type": "transmission",
            "wavelengthsNm": wavelengths,
            "dMin": flat_base,
            "dyes": [flat_dye, flat_dye, flat_dye],
        },
        "viewing": {
            "default": "embedded",
            "allowed": ["embedded"],
            "embeddedSpd": spike,
        },
    }


def _write_stock(path: Path, data: dict[str, Any]) -> tuple[Path, str]:
    raw = json.dumps(data, indent=2).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path, hashlib.sha256(raw).hexdigest()


def _png_decoded_pixels(path: Path) -> bytes:
    """Decompress IDAT pixel rows from a PNG (ignores metadata chunks)."""
    data = path.read_bytes()
    pos, idat = 8, []
    while pos < len(data):
        (length,) = struct.unpack_from(">I", data, pos)
        if data[pos + 4 : pos + 8] == b"IDAT":
            idat.append(data[pos + 8 : pos + 8 + length])
        pos += 12 + length
    return zlib.decompress(b"".join(idat))


def _write_float32_rgb_tiff(path: Path, width: int, height: int, pixels: list[tuple[float, float, float]]) -> Path:
    """Write an uncompressed 32-bit IEEE float RGB TIFF (preserves negative and >1.0 samples)."""
    assert len(pixels) == width * height
    flat = [c for px in pixels for c in px]
    pixel_bytes = struct.pack("<" + "f" * len(flat), *flat)
    header_size = 8
    bps_offset = header_size + len(pixel_bytes)
    sf_offset = bps_offset + 6
    ifd_offset = sf_offset + 6
    if ifd_offset % 2:
        ifd_offset += 1
    entries = [
        (256, 4, 1, width),  # ImageWidth
        (257, 4, 1, height),  # ImageLength
        (258, 3, 3, bps_offset),  # BitsPerSample = (32, 32, 32)
        (259, 3, 1, 1),  # Compression = none
        (262, 3, 1, 2),  # PhotometricInterpretation = RGB
        (273, 4, 1, header_size),  # StripOffsets
        (277, 3, 1, 3),  # SamplesPerPixel = 3
        (278, 4, 1, height),  # RowsPerStrip
        (279, 4, 1, len(pixel_bytes)),  # StripByteCounts
        (284, 3, 1, 1),  # PlanarConfiguration = chunky
        (339, 3, 3, sf_offset),  # SampleFormat = (3, 3, 3) IEEE float
    ]
    out = bytearray()
    out += struct.pack("<2sHI", b"II", 42, ifd_offset)
    out += pixel_bytes
    out += struct.pack("<HHH", 32, 32, 32)
    out += struct.pack("<HHH", 3, 3, 3)
    while len(out) < ifd_offset:
        out += b"\x00"
    out += struct.pack("<H", len(entries))
    for tag, kind, count, val in entries:
        out += struct.pack("<HHII", tag, kind, count, val)
    out += struct.pack("<I", 0)
    path.write_bytes(bytes(out))
    return path


def _make_grayscale_icc() -> bytes:
    """Construct a minimal LCMS2-valid ICC v2.1 Grayscale profile (incompatible with RGB output)."""
    desc_str = b"Test Gray\x00"
    desc_data = b"desc\x00\x00\x00\x00" + struct.pack(">I", len(desc_str)) + desc_str + b"\x00" * 11
    wtpt_data = b"XYZ \x00\x00\x00\x00" + struct.pack(">iii", 0x0000F6D6, 0x00010000, 0x0000D32D)
    ktrc_data = b"curv\x00\x00\x00\x00" + struct.pack(">IH", 1, 0x0233)
    cprt_data = b"text\x00\x00\x00\x00CC0\x00"
    tags = [(b"desc", desc_data), (b"wtpt", wtpt_data), (b"kTRC", ktrc_data), (b"cprt", cprt_data)]
    offset = 128 + 4 + 12 * len(tags)
    table = bytearray(struct.pack(">I", len(tags)))
    body = bytearray()
    for sig, payload in tags:
        table += sig + struct.pack(">II", offset, len(payload))
        body += payload
        pad = (-len(payload)) % 4
        body += b"\x00" * pad
        offset += len(payload) + pad
    hdr = bytearray(128)
    struct.pack_into(">I4sI4s4s4s", hdr, 0, offset, b"lcms", 0x02100000, b"mntr", b"GRAY", b"XYZ ")
    struct.pack_into(">4s", hdr, 36, b"acsp")
    struct.pack_into(">iii", hdr, 68, 0x0000F6D6, 0x00010000, 0x0000D32D)
    return bytes(hdr) + bytes(table) + bytes(body)


def _write_inverting_cube_lut(path: Path) -> Path:
    """Write a valid 2x2x2 .cube 3D LUT that strongly inverts RGB if applied."""
    lines = ["TITLE \"InvertTest\"", "LUT_3D_SIZE 2"]
    for b in (0, 1):
        for g in (0, 1):
            for r in (0, 1):
                lines.append(f"{1.0 - r:.1f} {1.0 - g:.1f} {1.0 - b:.1f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _tiff_float32_rgb(path: Path) -> list[tuple[float, float, float]]:
    """Read uncompressed 32-bit float RGB samples from an exported TIFF."""
    data = path.read_bytes()
    order = "<" if data[:2] == b"II" else ">"
    offset = struct.unpack_from(order + "I", data, 4)[0]
    count = struct.unpack_from(order + "H", data, offset)[0]
    tags: dict[int, tuple[int, ...]] = {}
    for index in range(count):
        entry = offset + 2 + 12 * index
        tag, kind, length, value = struct.unpack_from(order + "HHII", data, entry)
        if kind not in (3, 4):
            continue
        size, code = (2, "H") if kind == 3 else (4, "I")
        start = entry + 8 if size * length <= 4 else value
        tags[tag] = struct.unpack_from(order + code * length, data, start)
    assert tags[259] == (1,), f"expected uncompressed TIFF, got compression {tags.get(259)}"
    assert tags[277] == (3,), f"expected 3 samples/pixel, got {tags.get(277)}"
    assert tags[258][0] == 32, f"expected 32-bit samples, got {tags.get(258)}"
    assert tags.get(339, (1,))[0] == 3, f"expected IEEE float SampleFormat=3, got {tags.get(339)}"
    width, height = tags[256][0], tags[257][0]
    strip_offsets = tags[273]
    strip_counts = tags[279]
    raw_floats = bytearray()
    for off, cnt in zip(strip_offsets, strip_counts, strict=True):
        raw_floats.extend(data[off : off + cnt])
    total = width * height * 3
    values = struct.unpack_from(order + "f" * total, bytes(raw_floats), 0)
    return [(values[i], values[i + 1], values[i + 2]) for i in range(0, total, 3)]


def _extract_low_rail_fracs(pm: dict[str, Any]) -> list[float]:
    if "agx_low_rail_frac" in pm:
        v = pm["agx_low_rail_frac"]
        return [float(x) for x in v] if isinstance(v, list) else [float(v)]
    rail = pm.get("agx_rail_hit_frac")
    if isinstance(rail, dict) and "low" in rail:
        return [float(x) for x in rail["low"]]
    if isinstance(rail, list):
        return [float(x) for x in rail]
    raise AssertionError(f"missing AgX low rail fraction in projection_metrics: {pm!r}")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@contextmanager
def _open_backend(extra_env: dict[str, str] | None = None):
    """Yield a real ART backend.

    On Windows, prefer ``ART-cli --server`` (``ServerBackend``) so Exiv2 calls
    in ``get-metadata`` and ``export`` run in the GCC/UCRT binary instead of
    crossing the MSVC ``python.exe`` / hidden-visibility ``libART.dll`` boundary.
    """
    if sys.platform == "win32" and ART_CLI is not None:
        sock_root = Path(tempfile.mkdtemp(prefix="artpp_", dir=r"C:\Windows\Temp"))
        sock_path = sock_root / "s.sock"
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            [str(ART_CLI), "--socket", str(sock_path), "--server"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 15.0
            while not sock_path.exists() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace")
                    raise RuntimeError(f"ART-cli --server exited early ({proc.returncode}): {err}")
                time.sleep(0.05)
            eng = ServerBackend(sock_path)
            ver = eng.run("get-version")
            proto = ver.get("print_projection_protocol") if isinstance(ver, dict) else None
            if not (isinstance(proto, int) and proto >= 1):
                pytest.skip(f"ART build lacks print_projection_protocol >= 1: {ver!r}")
            yield eng
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            shutil.rmtree(sock_root, ignore_errors=True)
        return

    old_env: dict[str, str | None] = {}
    if extra_env:
        for k, v in extra_env.items():
            old_env[k] = os.environ.get(k)
            os.environ[k] = v
    eng = LibArtBackend.from_art_dir(ART_DIR, max_workers=1)
    try:
        ver = eng.run("get-version")
        proto = ver.get("print_projection_protocol") if isinstance(ver, dict) else None
        if not (isinstance(proto, int) and proto >= 1):
            pytest.skip(f"ART build lacks print_projection_protocol >= 1: {ver!r}")
        yield eng
    finally:
        eng.close()
        for k, prev in old_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


@pytest.fixture
def backend():
    with _open_backend() as eng:
        yield eng


@pytest.fixture
def server(tmp_path: Path, backend):
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    return build_server(backend, config, PreviewFolder(tmp_path / "previews"))


@pytest.fixture
def server_with_env(tmp_path: Path):
    @contextmanager
    def _factory(extra_env: dict[str, str]):
        with _open_backend(extra_env) as eng:
            config = tmp_path / "config_env"
            config.mkdir(exist_ok=True)
            yield build_server(eng, config, PreviewFolder(tmp_path / "previews_env"))

    return _factory


@pytest.fixture
def half_black_gray_tiff(tmp_path: Path) -> Path:
    """64x32 RGB TIFF: left half pure black (0,0,0), right half mid-gray (118,118,118)."""
    path = tmp_path / "half_black_gray.tif"
    img = Image.new("RGB", (64, 32), (0, 0, 0))
    img.paste((118, 118, 118), (32, 0, 64, 32))
    img.save(path)
    return path


@pytest.fixture
def colour_patch_tiff(tmp_path: Path) -> Path:
    """64x32 RGB TIFF with neutral and chromatic patches for DRT/export checks."""
    path = tmp_path / "patches.tif"
    img = Image.new("RGB", (64, 32))
    patches = [(40, 40, 40), (118, 118, 118), (210, 90, 60), (60, 150, 220)]
    for i, col in enumerate(patches):
        img.paste(col, (i * 16, 0, (i + 1) * 16, 32))
    img.save(path)
    return path


# -- 1. Protocol advertisement & built-in stock catalog -----------------------


def test_get_version_advertises_print_projection_protocol(backend: LibArtBackend):
    ver = backend.run("get-version")
    assert ver["print_projection_protocol"] >= 1
    assert set(ver["print_projection_targets"]) >= {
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
    }
    assert set(ver["stage_stats_stages"]) >= {"converted", "projection_input", "projected"}
    assert set(ver["export_intents"]) >= {"display", "scene_linear"}


async def test_list_print_stocks_returns_every_built_in_target(server):
    async with Client(server) as client:
        res = await client.call_tool("list_print_stocks", {})
    assert not res.is_error, res.content
    stocks = res.structured_content["stocks"]
    assert len(stocks) == 9
    by_id = {s["id"]: s for s in stocks}
    assert set(by_id) == {
        "agx_neutral_v1",
        "kodak_2383_v1",
        "kodak_2393_v1",
        "kodak_endura_premier_v1",
        "fuji_crystal_archive_typeii_v1",
        "kodak_portra_endura_v1",
        "kodak_supra_endura_v1",
        "kodak_ultra_endura_v1",
        "kodak_ektacolor_edge_v1",
    }
    for entry in stocks:
        for req_key in (
            "id",
            "name",
            "medium",
            "model_type",
            "default_view",
            "allowed_views",
            "method",
            "approximation",
            "file",
            "sha256",
            "available",
            "unavailable_reason",
            "license",
            "attribution",
        ):
            assert req_key in entry, f"{entry['id']} missing {req_key}"
        assert entry["available"] is True, entry
    assert by_id["agx_neutral_v1"]["allowed_views"] == ["fixed"]
    assert by_id["agx_neutral_v1"]["approximation"] is False
    assert by_id["kodak_2383_v1"]["allowed_views"] == ["xenon"]
    assert by_id["kodak_2393_v1"]["allowed_views"] == ["xenon"]
    assert by_id["kodak_endura_premier_v1"]["allowed_views"] == ["d50", "d65"]
    assert by_id["fuji_crystal_archive_typeii_v1"]["allowed_views"] == ["d50", "d65"]
    for stock_id in set(by_id) - {"agx_neutral_v1"}:
        assert by_id[stock_id]["approximation"] is True
    for stock_id in (
        "kodak_portra_endura_v1",
        "kodak_supra_endura_v1",
        "kodak_ultra_endura_v1",
        "kodak_ektacolor_edge_v1",
    ):
        assert by_id[stock_id]["allowed_views"] == ["d50", "d65"]


# -- 2. validate-print-stock access boundary & semantic validation ------------


async def test_validate_print_stock_boundaries_and_invalid_stocks(server_with_env, tmp_path: Path, monkeypatch):
    auth_dir = tmp_path / "auth_stocks"
    out_dir = tmp_path / "outside_stocks"
    valid_stock, expected_sha = _write_stock(auth_dir / "valid.json", VALID_CUSTOM_STOCK)
    outside_stock, _ = _write_stock(out_dir / "outside.json", VALID_CUSTOM_STOCK)
    spike_stock, _ = _write_stock(auth_dir / "spike380.json", _negative_bradford_380nm_stock())

    nul_json = json.dumps(VALID_CUSTOM_STOCK).replace("Integration Demo Paper", "abc\\u0000def")
    nul_stock = auth_dir / "escaped_nul.json"
    nul_stock.write_text(nul_json, encoding="utf-8")

    monkeypatch.setenv("ART_PRINT_STOCK_ROOTS", str(auth_dir))

    with server_with_env({"ART_PRINT_STOCK_ROOTS": str(auth_dir)}) as srv:
        async with Client(srv) as client:
            ok = await client.call_tool("validate_print_stock", {"path": str(valid_stock)})
            assert not ok.is_error, ok.content
            assert ok.structured_content["valid"] is True
            assert ok.structured_content["sha256"] == expected_sha

            out_res = await client.call_tool("validate_print_stock", {"path": str(outside_stock)})
            assert out_res.is_error

            unc_res = await client.call_tool("validate_print_stock", {"path": r"\\nonexistent-host\share\stock.json"})
            assert unc_res.is_error

            spike_res = await client.call_tool("validate_print_stock", {"path": str(spike_stock)})
            assert spike_res.is_error, f"expected 380 nm negative-Bradford spike to fail, got {spike_res.content}"

            nul_res = await client.call_tool("validate_print_stock", {"path": str(nul_stock)})
            assert nul_res.is_error, f"expected escaped \\u0000 to fail, got {nul_res.content}"


# -- 3. Exact identity when PrintProjection.Enabled=false ---------------------


async def test_disabled_print_projection_matches_baseline_bitwise(server, colour_patch_tiff: Path, tmp_path: Path):
    base_png = tmp_path / "baseline.png"
    off_png = tmp_path / "pp_off.png"
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(colour_patch_tiff)})
        r1 = await client.call_tool(
            "export_image",
            {"path": str(colour_patch_tiff), "output": str(base_png), "format": "png", "bit_depth": 16},
        )
        assert not r1.is_error, r1.content

        # Mutate Print Projection fields while keeping Enabled=false.
        e = await client.call_tool(
            "edit_profile",
            {
                "path": str(colour_patch_tiff),
                "adjustments": {
                    "print_projection": {
                        "enabled": False,
                        "target": "kodak_2383_v1",
                        "print_exposure_ev": 2.5,
                        "print_gamma": 2.0,
                        "lights_rgb": [25.0, -15.0, 10.0],
                    }
                },
            },
        )
        assert not e.is_error, e.content
        r2 = await client.call_tool(
            "export_image",
            {"path": str(colour_patch_tiff), "output": str(off_png), "format": "png", "bit_depth": 16},
        )
        assert not r2.is_error, r2.content

    assert _png_decoded_pixels(base_png) == _png_decoded_pixels(off_png)


# -- 4. Regional stage-stats on half-black / half-midgray TIFF ----------------


@pytest.mark.parametrize(
    ("target", "expected_view"),
    [("agx_neutral_v1", "fixed"), ("kodak_2383_v1", "xenon")],
)
async def test_regional_stage_stats_isolates_gray_half(
    server, half_black_gray_tiff: Path, target: str, expected_view: str
):
    gray_region = {"x": 0.55, "y": 0.05, "w": 0.40, "h": 0.90}
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(half_black_gray_tiff)})
        ed = await client.call_tool(
            "edit_profile",
            {
                "path": str(half_black_gray_tiff),
                "adjustments": {"print_projection": {"enabled": True, "target": target, "view": "stock"}},
            },
        )
        assert not ed.is_error, ed.content

        for stage in ("projection_input", "projected"):
            gray_res = await client.call_tool(
                "image_stats",
                {
                    "path": str(half_black_gray_tiff),
                    "stage": stage,
                    "max_size": 0,
                    "bins": 64,
                    "region": gray_region,
                    "histogram": True,
                },
            )
            assert not gray_res.is_error, gray_res.content
            gdata = gray_res.structured_content
            assert gdata["bins"] == 64
            assert len(gdata["channels"][0]["hist"]) == 64
            pm = gdata["projection_metrics"]
            assert pm["actual_view"] == expected_view and pm["actual_view"] != "stock"
            assert pm["effective_drt"] == target
            assert pm["pixel_count"] > 0 and pm["pixel_count"] < 64 * 32

            if target == "agx_neutral_v1" and stage == "projected":
                # Gray-only half must have zero low-rail hits (not 0.5 from the excluded black half!).
                low_fracs = _extract_low_rail_fracs(pm)
                assert all(f == 0.0 for f in low_fracs), f"expected 0.0 low rail in gray half, got {pm!r}"
                if "agx_low_rail_hits" in pm:
                    assert pm["agx_low_rail_hits"] == [0, 0, 0]

                # Full-frame measurement includes the black half (~50% low-rail hits).
                full_res = await client.call_tool(
                    "image_stats",
                    {"path": str(half_black_gray_tiff), "stage": "projected", "max_size": 0, "bins": 64},
                )
                assert not full_res.is_error, full_res.content
                full_low = _extract_low_rail_fracs(full_res.structured_content["projection_metrics"])
                assert all(f == pytest.approx(0.5, abs=0.05) for f in full_low), full_low


# -- 5. Failure recovery: missing custom stock -> off / relink on SAME session


async def test_failure_recovery_missing_custom_stock_to_off_and_relink(
    server_with_env, colour_patch_tiff: Path, tmp_path: Path, monkeypatch
):
    auth_dir = tmp_path / "stocks"
    valid_stock, valid_sha = _write_stock(auth_dir / "valid.json", VALID_CUSTOM_STOCK)
    missing_stock = auth_dir / "missing.json"
    monkeypatch.setenv("ART_PRINT_STOCK_ROOTS", str(auth_dir))

    with server_with_env({"ART_PRINT_STOCK_ROOTS": str(auth_dir)}) as server:
        async with Client(server) as client:
            await client.call_tool("open_image", {"path": str(colour_patch_tiff)})

            # Point at a missing custom stock -> render must fail cleanly & promptly (no 60s hang).
            await client.call_tool(
                "edit_profile",
                {
                    "path": str(colour_patch_tiff),
                    "adjustments": {
                        "print_projection": {
                            "enabled": True,
                            "target": "custom",
                            "stock_uri": str(missing_stock),
                            "stock_sha256": "a" * 64,
                        }
                    },
                },
            )
            t0 = time.monotonic()
            failed_prev = await client.call_tool("render_preview", {"path": str(colour_patch_tiff), "max_size": 128})
            elapsed = time.monotonic() - t0
            assert failed_prev.is_error, "expected render with missing custom stock to fail"
            assert elapsed < 15.0, f"failed render hung for {elapsed:.1f}s"

            # Switch to Enabled=false on the SAME session -> immediate recovery!
            await client.call_tool(
                "edit_profile",
                {"path": str(colour_patch_tiff), "adjustments": {"print_projection": {"enabled": False}}},
            )
            ok_off = await client.call_tool("render_preview", {"path": str(colour_patch_tiff), "max_size": 128})
            assert not ok_off.is_error, ok_off.content

            # Trigger missing-stock failure again, then relink to valid stock on the SAME session -> immediate recovery!
            await client.call_tool(
                "edit_profile",
                {
                    "path": str(colour_patch_tiff),
                    "adjustments": {
                        "print_projection": {
                            "enabled": True,
                            "target": "custom",
                            "stock_uri": str(missing_stock),
                            "stock_sha256": "a" * 64,
                        }
                    },
                },
            )
            failed_again = await client.call_tool("render_preview", {"path": str(colour_patch_tiff), "max_size": 128})
            assert failed_again.is_error

            await client.call_tool(
                "edit_profile",
                {
                    "path": str(colour_patch_tiff),
                    "adjustments": {
                        "print_projection": {
                            "enabled": True,
                            "target": "custom",
                            "stock_uri": str(valid_stock),
                            "stock_sha256": valid_sha,
                            "view": "fixed",
                        }
                    },
                },
            )
            ok_relinked = await client.call_tool("render_preview", {"path": str(colour_patch_tiff), "max_size": 128})
            assert not ok_relinked.is_error, ok_relinked.content


# -- 6. Suppressed competing DRTs produce identical output --------------------


@pytest.mark.parametrize("target", ["agx_neutral_v1", "kodak_2383_v1"])
async def test_suppressed_drts_produce_identical_output(server, colour_patch_tiff: Path, tmp_path: Path, target: str):
    clean_png = tmp_path / f"clean_{target}.png"
    before_png = tmp_path / f"drts_before_{target}.png"
    after_png = tmp_path / f"drts_after_{target}.png"
    auto_only_png = tmp_path / f"drts_auto_only_{target}.png"
    lut_path = _write_inverting_cube_lut(tmp_path / f"invert_{target}.cube")

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(colour_patch_tiff)})
        # Clean profile: Print Projection on, all competing DRTs off.
        await client.call_tool(
            "edit_profile",
            {
                "path": str(colour_patch_tiff),
                "adjustments": {
                    "print_projection": {"enabled": True, "target": target},
                    "tone_curve": {"enabled": False, "histogram_matching": False, "contrast": 0},
                },
                "raw_edits": [
                    {"group": "LogEncoding", "key": "Enabled", "value": "false"},
                    {"group": "LogEncoding", "key": "Auto", "value": "false"},
                    {"group": "Film Simulation", "key": "Enabled", "value": "false"},
                    {"group": "Film Simulation", "key": "ClutFilename", "value": ""},
                ],
            },
        )
        r_clean = await client.call_tool(
            "export_image",
            {"path": str(colour_patch_tiff), "output": str(clean_png), "format": "png", "bit_depth": 16},
        )
        assert not r_clean.is_error, r_clean.content

        # Enable competing DRTs with Film Simulation in BOTH positions: Before (AfterToneCurve=false) and After (true).
        for out_png, after_tc in ((before_png, "false"), (after_png, "true")):
            await client.call_tool(
                "edit_profile",
                {
                    "path": str(colour_patch_tiff),
                    "adjustments": {
                        "tone_curve": {"enabled": True, "histogram_matching": True, "contrast": 45},
                    },
                    "raw_edits": [
                        {"group": "LogEncoding", "key": "Enabled", "value": "true"},
                        {"group": "LogEncoding", "key": "Auto", "value": "true"},
                        {"group": "Film Simulation", "key": "Enabled", "value": "true"},
                        {"group": "Film Simulation", "key": "ClutFilename", "value": str(lut_path)},
                        {"group": "Film Simulation", "key": "Strength", "value": "100"},
                        {"group": "Film Simulation", "key": "AfterToneCurve", "value": after_tc},
                    ],
                },
            )
            r_drts = await client.call_tool(
                "export_image",
                {"path": str(colour_patch_tiff), "output": str(out_png), "format": "png", "bit_depth": 16},
            )
            assert not r_drts.is_error, r_drts.content

        # Also check auto-activation flags alone (HistogramMatching=true / LogEncoding Auto=true with Enabled=false).
        await client.call_tool(
            "edit_profile",
            {
                "path": str(colour_patch_tiff),
                "adjustments": {
                    "tone_curve": {"enabled": False, "histogram_matching": True, "contrast": 0},
                },
                "raw_edits": [
                    {"group": "LogEncoding", "key": "Enabled", "value": "false"},
                    {"group": "LogEncoding", "key": "Auto", "value": "true"},
                    {"group": "Film Simulation", "key": "Enabled", "value": "false"},
                ],
            },
        )
        r_auto = await client.call_tool(
            "export_image",
            {"path": str(colour_patch_tiff), "output": str(auto_only_png), "format": "png", "bit_depth": 16},
        )
        assert not r_auto.is_error, r_auto.content

    baseline_pixels = _png_decoded_pixels(clean_png)
    assert baseline_pixels == _png_decoded_pixels(before_png)
    assert baseline_pixels == _png_decoded_pixels(after_png)
    assert baseline_pixels == _png_decoded_pixels(auto_only_png)


# -- 7. export --intent scene_linear & display rich metadata ------------------


async def test_export_scene_linear_and_display_metadata(server, colour_patch_tiff: Path, tmp_path: Path):
    scene_tif = tmp_path / "scene_linear.tif"
    scene_tif_default_bits = tmp_path / "scene_linear_default_bits.tif"
    display_jpg = tmp_path / "display.jpg"
    signed_in_tif = tmp_path / "signed_unbounded_in.tif"
    signed_out_tif = tmp_path / "signed_unbounded_out.tif"
    neutral_in_tif = tmp_path / "neutral_only.tif"
    neutral_disp_jpg = tmp_path / "neutral_display.jpg"

    # Synthetic 64x32 float32 TIFF: FilmNegative ColorMatrix produces signed
    # negative left-half R (< 0) and unbounded > 1.0 right-half R/B in converted stage.
    in_left = (0.05, 0.80, 0.50)
    in_right = (1.85, 0.40, 2.25)
    signed_pixels = [in_left if (x < 32) else in_right for _y in range(32) for x in range(64)]
    _write_float32_rgb_tiff(signed_in_tif, 64, 32, signed_pixels)
    Image.new("RGB", (64, 32), (118, 118, 118)).save(neutral_in_tif)

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(colour_patch_tiff)})
        # Enable Print Projection + competing DRTs to test display audit metadata and scene_linear bypass.
        await client.call_tool(
            "edit_profile",
            {
                "path": str(colour_patch_tiff),
                "adjustments": {
                    "print_projection": {"enabled": True, "target": "kodak_2383_v1"},
                    "tone_curve": {"enabled": True, "contrast": 20},
                },
            },
        )

        # Display export surfaces rich honest audit metadata.
        disp = await client.call_tool(
            "export_image",
            {"path": str(colour_patch_tiff), "output": str(display_jpg), "format": "jpeg"},
        )
        assert not disp.is_error, disp.content
        dmeta = disp.structured_content
        assert dmeta["render_intent"] == "display"
        assert dmeta["requested_drt"] == "kodak_2383_v1"
        assert dmeta["effective_drt"] == "kodak_2383_v1"
        assert dmeta["actual_view"] == "xenon"
        assert dmeta["model_type"] == "transmission"
        assert dmeta["working_profile"]
        assert len(dmeta["stock_sha256"]) == 64
        assert dmeta["gamut_compressor_active"] is True
        assert isinstance(dmeta["gamut_affected_frac"], float)
        assert "ToneCurve" in dmeta["suppressed_tools"]

        # Neutral-only display export: compressor active, 0 pixels modified!
        await client.call_tool("open_image", {"path": str(neutral_in_tif)})
        await client.call_tool(
            "edit_profile",
            {
                "path": str(neutral_in_tif),
                "adjustments": {"print_projection": {"enabled": True, "target": "kodak_2383_v1"}},
            },
        )
        ndisp = await client.call_tool(
            "export_image",
            {"path": str(neutral_in_tif), "output": str(neutral_disp_jpg), "format": "jpeg"},
        )
        assert not ndisp.is_error, ndisp.content
        nmeta = ndisp.structured_content
        assert nmeta["gamut_compressor_active"] is True
        assert nmeta["gamut_compressed"] is False
        assert nmeta["gamut_affected_frac"] == 0.0

        # scene_linear rejected when OutputProfile != (none) or bits == 16.
        bad_prof = await client.call_tool(
            "export_image",
            {
                "path": str(colour_patch_tiff),
                "output": str(scene_tif),
                "format": "tiff",
                "bit_depth": 32,
                "render_intent": "scene_linear",
            },
        )
        assert bad_prof.is_error

        await client.call_tool(
            "edit_profile",
            {
                "path": str(colour_patch_tiff),
                "raw_edits": [{"group": "Color Management", "key": "OutputProfile", "value": "(none)"}],
            },
        )
        bad_bits = await client.call_tool(
            "export_image",
            {
                "path": str(colour_patch_tiff),
                "output": str(scene_tif),
                "format": "tiff",
                "bit_depth": 16,
                "render_intent": "scene_linear",
            },
        )
        assert bad_bits.is_error

        # Sample individual patch centers at stage="converted" for per-pixel comparison.
        patch_centers = [{"x": 8 + i * 16, "y": 16, "size": 4} for i in range(4)]
        spots_res = await client.call_tool(
            "sample_spots",
            {
                "path": str(colour_patch_tiff),
                "spots": patch_centers,
                "space": "working",
                "stage": "converted",
            },
        )
        assert not spots_res.is_error, spots_res.content
        expected_patch_rgb = [
            tuple(c / 65535.0 for c in s["avg"]) for s in spots_res.structured_content["spots"]
        ]

        # scene_linear with explicit bit_depth=32 and omitted bit_depth both succeed.
        ok = await client.call_tool(
            "export_image",
            {
                "path": str(colour_patch_tiff),
                "output": str(scene_tif),
                "format": "tiff",
                "bit_depth": 32,
                "render_intent": "scene_linear",
            },
        )
        assert not ok.is_error, ok.content
        assert ok.structured_content["render_intent"] == "scene_linear"

        ok_def = await client.call_tool(
            "export_image",
            {
                "path": str(colour_patch_tiff),
                "output": str(scene_tif_default_bits),
                "format": "tiff",
                "render_intent": "scene_linear",
            },
        )
        assert not ok_def.is_error, ok_def.content

        # Signed negative (<0) & unbounded (>1.0) converted scene-linear pixels survive
        # scene_linear 32-bit float TIFF export intact!
        await client.call_tool("open_image", {"path": str(signed_in_tif)})
        ed_signed = await client.call_tool(
            "edit_profile",
            {
                "path": str(signed_in_tif),
                "adjustments": {
                    "film_negative": {
                        "enabled": True,
                        "film_type": "reversal",
                        "color_space": "working",
                        "black_mode": "open_linear",
                        "color_matrix": [1.5, -0.5, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                    },
                },
                "raw_edits": [
                    {"group": "Color Management", "key": "InputProfile", "value": "(none)"},
                    {"group": "Color Management", "key": "OutputProfile", "value": "(none)"},
                ],
            },
        )
        assert not ed_signed.is_error, ed_signed.content
        signed_spots = await client.call_tool(
            "sample_spots",
            {
                "path": str(signed_in_tif),
                "spots": [{"x": 10, "y": 16, "size": 4}, {"x": 48, "y": 16, "size": 4}],
                "space": "working",
                "stage": "converted",
            },
        )
        assert not signed_spots.is_error, signed_spots.content
        exp_left = tuple(c / 65535.0 for c in signed_spots.structured_content["spots"][0]["avg"])
        exp_right = tuple(c / 65535.0 for c in signed_spots.structured_content["spots"][1]["avg"])
        ok_signed = await client.call_tool(
            "export_image",
            {
                "path": str(signed_in_tif),
                "output": str(signed_out_tif),
                "format": "tiff",
                "bit_depth": 32,
                "render_intent": "scene_linear",
            },
        )
        assert not ok_signed.is_error, ok_signed.content

    # Check individual float32 pixels in each of the 4 patches (not just whole-image means!).
    samples = _tiff_float32_rgb(scene_tif)
    assert len(samples) == 64 * 32
    for patch_idx, exp_rgb in enumerate(expected_patch_rgb):
        for y in (4, 16, 28):
            for x in (patch_idx * 16 + 4, patch_idx * 16 + 8, patch_idx * 16 + 12):
                px = samples[y * 64 + x]
                assert px == pytest.approx(exp_rgb, abs=1e-4), f"patch {patch_idx} ({x},{y}): {px} != {exp_rgb}"

    # Check individual signed negative (<0) and >1.0 float32 samples!
    signed_samples = _tiff_float32_rgb(signed_out_tif)
    assert len(signed_samples) == 64 * 32
    assert exp_left[0] < -0.1, f"expected converted negative red, got {exp_left}"
    assert exp_right[0] > 1.5 and exp_right[2] > 1.5, f"expected converted >1.0, got {exp_right}"
    for y in (4, 16, 28):
        left_px = signed_samples[y * 64 + 10]
        right_px = signed_samples[y * 64 + 48]
        assert left_px[0] < -0.1, f"expected negative red sample, got {left_px}"
        assert left_px == pytest.approx(exp_left, abs=1e-4)
        assert right_px[0] > 1.5 and right_px[2] > 1.5, f"expected >1.0 samples, got {right_px}"
        assert right_px == pytest.approx(exp_right, abs=1e-4)


# -- 8. Unicode + apostrophe custom stock path round trip under PYTHONUTF8=0 --


def test_unicode_apostrophe_custom_stock_roundtrip_under_pythonutf8_zero(tmp_path: Path):
    work_dir = tmp_path / "L'Étoile 照片"
    work_dir.mkdir(parents=True)
    img = work_dir / "frame.tif"
    Image.new("RGB", (32, 32), (118, 118, 118)).save(img)
    stock_path, stock_sha = _write_stock(work_dir / "stock's 膠片.json", VALID_CUSTOM_STOCK)

    probe = f"""
import asyncio
from pathlib import Path
from mcp.client.client import Client
from art_mcp.backend import LibArtBackend
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server

async def run():
    root = Path({str(tmp_path)!r})
    img = Path({str(img)!r})
    stock = Path({str(stock_path)!r})
    expected_sha = {stock_sha!r}
    config = root / "cfg"
    config.mkdir(exist_ok=True)
    backend = LibArtBackend.from_art_dir({str(ART_DIR)!r}, max_workers=1)
    try:
        server = build_server(backend, config, PreviewFolder(root / "prev"))
        async with Client(server) as client:
            o = await client.call_tool("open_image", {{"path": str(img)}})
            assert not o.is_error, o.content
            v = await client.call_tool("validate_print_stock", {{"path": str(stock)}})
            assert not v.is_error and v.structured_content["sha256"] == expected_sha, v.content
            e = await client.call_tool("edit_profile", {{
                "path": str(img),
                "adjustments": {{"print_projection": {{
                    "enabled": True,
                    "target": "custom",
                    "stock_uri": str(stock),
                    "stock_sha256": expected_sha,
                    "view": "fixed",
                }}}},
            }})
            assert not e.is_error, e.content
            s = await client.call_tool("save_sidecar", {{"path": str(img)}})
            assert not s.is_error, s.content
            # Re-open from the saved sidecar (which rebased to file://B/...) and render!
            o2 = await client.call_tool("open_image", {{"path": str(img)}})
            assert not o2.is_error and o2.structured_content["profile_from"] == "sidecar", o2.content
            p = await client.call_tool("render_preview", {{"path": str(img), "max_size": 64}})
            assert not p.is_error, p.content
    finally:
        backend.close()
    print("INTEGRATION_UTF8_OK")

asyncio.run(run())
"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "0"
    env["ART_PRINT_STOCK_ROOTS"] = str(work_dir)
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INTEGRATION_UTF8_OK" in proc.stdout
    # Verify the saved sidecar rebased StockURI to file://B/... cleanly.
    sidecar_text = (work_dir / "frame.tif.arp").read_text(encoding="utf-8")
    loaded = keyfile.loads(sidecar_text)
    assert loaded["Print Projection"]["StockURI"].startswith("file://B/")


@pytest.mark.skipif(LIBART is None, reason="libART not found")
def test_libart_inprocess_print_projection_smoke(half_black_gray_tiff: Path, tmp_path: Path):
    """Exercise the in-process libART.dll directly on Print Projection verbs."""
    eng = LibArtBackend.from_art_dir(ART_DIR, max_workers=1)
    try:
        ver = eng.run("get-version")
        assert ver["print_projection_protocol"] >= 1
        stocks = eng.run("list-print-stocks")["stocks"]
        assert len(stocks) == 9
        eng.run("open", str(half_black_gray_tiff))
        arp = tmp_path / "agx.arp"
        arp.write_text("[Print Projection]\nEnabled=true\nTarget=agx_neutral_v1\nView=fixed\n", encoding="utf-8")
        eng.run("apply", str(arp))
        stats = eng.run("stage-stats", "--stage", "projected", "--region", "0.55,0.05,0.95,0.95", "--bins", "32")
        pm = stats["projection_metrics"]
        assert pm["effective_drt"] == "agx_neutral_v1"
        assert pm["actual_view"] == "fixed"
        assert pm["pixel_count"] > 0
        assert pm["agx_low_rail_hits"] == [0, 0, 0]
        prev = eng.run("preview", str(tmp_path / "prev.jpg"))
        assert Path(prev["file"]).is_file()
    finally:
        eng.close()


# -- 9. R2 P2 K: Cold enabled sidecar on 1-worker backend (no deadlock!) -----


async def test_cold_open_enabled_sidecar_one_worker_no_deadlock(tmp_path: Path):
    """Cold RenderSession opening an image with an enabled Print Projection sidecar
    on a 1-worker backend must negotiate get-version on the leased handle and never deadlock."""
    img = tmp_path / "cold_sidecar.tif"
    Image.new("RGB", (32, 32), (118, 118, 118)).save(img)
    (tmp_path / "cold_sidecar.tif.arp").write_text(
        "[Print Projection]\nVersion=1\nEnabled=true\nTarget=kodak_2383_v1\nView=xenon\n",
        encoding="utf-8",
    )
    with _open_backend() as eng:
        cfg = tmp_path / "cfg_cold"
        cfg.mkdir()
        srv = build_server(eng, cfg, PreviewFolder(tmp_path / "prev_cold"))
        async with Client(srv) as client:
            opened = await asyncio.wait_for(
                client.call_tool("open_image", {"path": str(img)}),
                timeout=15.0,
            )
            assert not opened.is_error, opened.content
            assert opened.structured_content["profile_from"] == "sidecar"
            prev = await asyncio.wait_for(
                client.call_tool("render_preview", {"path": str(img), "max_size": 64}),
                timeout=15.0,
            )
            assert not prev.is_error, prev.content


# -- 10. R2 P2 K: Incompatible grayscale ICC fails cleanly (no crash!) -------


async def test_incompatible_grayscale_icc_fails_cleanly_without_crash(
    server, colour_patch_tiff: Path, tmp_path: Path
):
    """OutputProfile=file:<gray.icc> must return a typed error without crashing,
    and the same session must recover cleanly when switched back to RTv2_sRGB."""
    gray_icc = tmp_path / "gray.icc"
    gray_icc.write_bytes(_make_grayscale_icc())
    bad_out = tmp_path / "gray_fail.jpg"

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(colour_patch_tiff)})
        await client.call_tool(
            "edit_profile",
            {
                "path": str(colour_patch_tiff),
                "adjustments": {"print_projection": {"enabled": True, "target": "agx_neutral_v1"}},
                "raw_edits": [
                    {"group": "Color Management", "key": "OutputProfile", "value": f"file:{gray_icc}"},
                ],
            },
        )
        exp = await client.call_tool(
            "export_image",
            {"path": str(colour_patch_tiff), "output": str(bad_out), "format": "jpeg"},
        )
        assert exp.is_error, f"expected grayscale OutputProfile to fail, got {exp.structured_content}"
        assert not bad_out.exists()

        # Backend stays alive and recovers immediately when switching back to a valid RGB profile.
        await client.call_tool(
            "edit_profile",
            {
                "path": str(colour_patch_tiff),
                "raw_edits": [{"group": "Color Management", "key": "OutputProfile", "value": "RTv2_sRGB"}],
            },
        )
        ok_prev = await client.call_tool("render_preview", {"path": str(colour_patch_tiff), "max_size": 64})
        assert not ok_prev.is_error, ok_prev.content


# -- 11. R2 P2 K: Equal-length timestamp-preserving edit -> stock_changed ----


async def test_equal_length_timestamp_preserving_stock_edit_detected_immediately(
    server_with_env, colour_patch_tiff: Path, tmp_path: Path, monkeypatch
):
    """In-place equal-length custom stock edit with os.utime restored to original
    mtime/atime must be detected immediately as stock_changed (never masked by stat cache)."""
    auth_dir = tmp_path / "mutable_stocks"
    stock_path, orig_sha = _write_stock(auth_dir / "mutable.json", VALID_CUSTOM_STOCK)
    monkeypatch.setenv("ART_PRINT_STOCK_ROOTS", str(auth_dir))

    with server_with_env({"ART_PRINT_STOCK_ROOTS": str(auth_dir)}) as srv:
        async with Client(srv) as client:
            await client.call_tool("open_image", {"path": str(colour_patch_tiff)})
            await client.call_tool(
                "edit_profile",
                {
                    "path": str(colour_patch_tiff),
                    "adjustments": {
                        "print_projection": {
                            "enabled": True,
                            "target": "custom",
                            "stock_uri": str(stock_path),
                            "stock_sha256": orig_sha,
                            "view": "fixed",
                        }
                    },
                },
            )
            # First render succeeds and primes any caches.
            ok_prev = await client.call_tool("render_preview", {"path": str(colour_patch_tiff), "max_size": 64})
            assert not ok_prev.is_error, ok_prev.content

            # Perform an equal-length in-place edit and restore exact atime/mtime!
            orig_st = os.stat(stock_path)
            orig_bytes = stock_path.read_bytes()
            mutated_bytes = orig_bytes.replace(b"Integration Demo Paper", b"Integration Demo Xaper", 1)
            assert len(mutated_bytes) == len(orig_bytes) and mutated_bytes != orig_bytes
            with open(stock_path, "r+b") as f:
                f.write(mutated_bytes)
            os.utime(stock_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            new_st = os.stat(stock_path)
            assert new_st.st_size == orig_st.st_size
            assert new_st.st_mtime_ns == orig_st.st_mtime_ns

            # Next render must immediately detect the mutated bytes as stock_changed!
            failed = await client.call_tool("render_preview", {"path": str(colour_patch_tiff), "max_size": 64})
            assert failed.is_error, "expected timestamp-preserving stock edit to fail with stock_changed"
            assert "stock_changed" in failed.content[0].text, failed.content[0].text
