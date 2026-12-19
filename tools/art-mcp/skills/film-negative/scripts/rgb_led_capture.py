# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=1.24", "tifffile>=2023.7.10"]
# ///
"""Camera scans lit by a narrow-band RGB LED: separate the three bands before
the logarithm (reference.md, "Capture sources and RGB LED capture").

    uv run rgb_led_capture.py icc rig.measurements.json --out rig.icc
                                  [--json rig.report.json]
    uv run rgb_led_capture.py merge --r R.tif --g G.tif --b B.tif --out frame.tif
                                    [--channels R,G,B] [--bare R,G,B] [--setup NAME]
                                    [--align | --red-shift DY,DX --blue-shift DY,DX]
                                    [--json frame.report.json]

icc    One exposure with all three LEDs on. From the camera RGB of three bare
       single-LED frames it writes a linear matrix input profile; ART then
       applies the 3x3 separation before -log10 (ColorSpace=working).
merge  Three exposures, one LED each. Takes one camera channel from each
       linear float TIFF and writes one linear float TIFF (ColorSpace=input).

Both print a strict-JSON report on stdout, or {"error": ...} with exit code 2.
Neither fits anything to pictures: the matrix comes only from frames of the
bare light.

The profile is a carrier for a signed matrix that ART (LittleCMS, float) applies
as written. Its colorants can be negative, which the ICC specification does not
allow, so other software may reject or alter it. Its creation date is fixed so
the same measurements always give the same file and digest.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
from pathlib import Path

import numpy as np

LEDS = ("red", "green", "blue")
SETUP_KEYS = {"setup", "unit", *LEDS, "all_on"}

# RGB -> XYZ (D50) of ART's working spaces, src/engine/iccmatrices.h
WORKING_TO_XYZ = {
    "Rec2020": np.array([[0.6734241, 0.1656411, 0.1251286],
                         [0.2790177, 0.6753402, 0.0456377],
                         [-0.0019300, 0.0299784, 0.7973330]]),
}
D50 = (0.9642, 1.0, 0.8249)


class CaptureError(ValueError):
    pass


def _number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CaptureError(f"{name} must be a number")
    v = float(value)
    if not np.isfinite(v):
        raise CaptureError(f"{name} must be finite")
    return v


def _triple(value, name: str) -> np.ndarray:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise CaptureError(f"{name} must be three numbers [R, G, B]")
    return np.array([_number(v, name) for v in value])


def _unit(value) -> float:
    unit = _number(value, "unit")
    if unit <= 0:
        raise CaptureError("unit must be positive")
    return unit


def check_outputs(out: Path, report: Path | None, inputs: list[Path],
                  overwrite: bool) -> None:
    """No output may be an input or the other output, and none is replaced
    without --overwrite."""
    outs = [out] + ([report] if report is not None else [])
    resolved = [p.resolve() for p in outs]
    if len(set(resolved)) != len(resolved):
        raise CaptureError("--out and --json name the same file")
    taken = {p.resolve() for p in inputs}
    for p, r in zip(outs, resolved, strict=True):
        if r in taken:
            raise CaptureError(f"{p} is an input of this command")
        if p.exists() and not overwrite:
            raise CaptureError(f"{p} exists; pass --overwrite to replace it")


# -- separation matrix --------------------------------------------------------

def response_matrix(setup: dict) -> np.ndarray:
    """Camera RGB (rows) of each bare LED (columns R, G, B), as a fraction of
    full scale."""
    unknown = sorted(set(setup) - SETUP_KEYS)
    if unknown:
        raise CaptureError(
            f"unknown setup keys {unknown}; allowed: {sorted(SETUP_KEYS)}. "
            "An offset (ambient light, dark signal) cannot be given here: it "
            "would be removed from these frames but not from the roll")
    unit = _unit(setup.get("unit", 65535.0))
    cols = []
    for led in LEDS:
        if led not in setup:
            raise CaptureError(f"setup needs the camera RGB of the bare {led} LED")
        cols.append(_triple(setup[led], led) / unit)
    return np.stack(cols, axis=1)


def solve_separation(a: np.ndarray, all_on: np.ndarray | None = None) -> dict:
    """M with M @ camera_rgb = band signals relative to the bare light.

    Without `all_on`, unity is the sum of the three bare single-LED frames, so
    it moves with their exposures. With it, each LED column is scaled so the
    bare all-on frame gives (1,1,1). Three independent columns reproduce any
    positive all-on reading exactly, so a perfect fit says nothing about
    whether the LEDs add up.
    """
    for j, led in enumerate(LEDS):
        if not a[j, j] > 0:
            raise CaptureError(
                f"the {led} LED gives no signal in the camera's {led} channel")
    if np.linalg.matrix_rank(a) < 3:
        raise CaptureError("the three LED responses are not independent")
    a_inv = np.linalg.inv(a)
    scale = np.ones(3)
    if all_on is not None:
        scale = a_inv @ all_on
        if not (scale > 0).all():
            raise CaptureError(
                "the all-on frame is not a positive mix of the three LED frames")
    m = a_inv / scale[:, None]
    sv = np.linalg.svd(a * scale[None, :], compute_uv=False)
    return {
        "matrix": m,
        "led_scale": scale,
        # worst-case relative sensitivity of the solve, not a noise measurement
        "condition_number": float(sv[0] / sv[-1]),
        # noise of each separated band relative to reading the LED's own
        # camera channel alone, if the three channels had equal independent noise
        "noise_gain": np.linalg.norm(m, axis=1) * np.diag(a) * scale,
        # camera channel c reading LED j, as a fraction of channel j's reading
        "leak": a / np.diag(a)[None, :],
    }


# -- matrix profile -----------------------------------------------------------

def _s15f16(v: float) -> bytes:
    q = int(round(float(v) * 65536.0))
    if not -(1 << 31) <= q < (1 << 31):
        raise CaptureError("matrix value does not fit the profile")
    return struct.pack(">i", q)


def _xyz(v) -> bytes:
    return b"XYZ " + b"\0" * 4 + b"".join(_s15f16(x) for x in v)


def quantize(colorants: np.ndarray) -> np.ndarray:
    return np.round(colorants * 65536.0) / 65536.0


def build_icc(matrix: np.ndarray, working: str = "Rec2020",
              name: str = "RGB LED separation") -> tuple[bytes, np.ndarray]:
    """A linear matrix input profile that makes ART compute
    working_rgb = matrix @ camera_rgb. Returns the bytes and the matrix the
    stored 16.16 fixed-point colorants stand for."""
    if working not in WORKING_TO_XYZ:
        raise CaptureError(
            f"working profile {working!r} is not supported; use one of "
            f"{sorted(WORKING_TO_XYZ)}")
    p = WORKING_TO_XYZ[working]
    colorants = quantize(p @ matrix)
    ascii_name = name.encode("ascii", "replace") + b"\0"
    desc = (b"desc" + b"\0" * 4 + struct.pack(">I", len(ascii_name)) + ascii_name
            + b"\0" * 8 + b"\0" * 3 + b"\0" * 67)
    curve = b"curv" + b"\0" * 4 + struct.pack(">I", 0)
    tags = [
        (b"desc", desc),
        (b"cprt", b"text" + b"\0" * 4 + b"No copyright\0"),
        (b"wtpt", _xyz(D50)),
        (b"rXYZ", _xyz(colorants[:, 0])),
        (b"gXYZ", _xyz(colorants[:, 1])),
        (b"bXYZ", _xyz(colorants[:, 2])),
        (b"rTRC", curve), (b"gTRC", curve), (b"bTRC", curve),
    ]
    offset = 128 + 4 + 12 * len(tags)
    table = struct.pack(">I", len(tags))
    body = b""
    for sig, data in tags:
        pad = (-len(data)) % 4
        table += sig + struct.pack(">II", offset, len(data))
        body += data + b"\0" * pad
        offset += len(data) + pad
    header = bytearray(128)
    struct.pack_into(">I", header, 0, 128 + len(table) + len(body))
    struct.pack_into(">I", header, 8, 0x02400000)
    header[12:24] = b"scnrRGB XYZ "
    struct.pack_into(">6H", header, 24, 2026, 1, 1, 0, 0, 0)
    header[36:40] = b"acsp"
    struct.pack_into(">I", header, 64, 1)  # relative colorimetric
    header[68:80] = b"".join(_s15f16(x) for x in D50)
    return bytes(header) + table + body, np.linalg.inv(p) @ colorants


def file_uri(path: Path) -> str:
    """The form ART's profiles store a file path in (a plain `file:C:/...` is
    not a URI and makes ART fall back to the camera matrix)."""
    return path.resolve().as_uri()


def cmd_icc(a) -> dict:
    src = Path(a.setup)
    out = Path(a.out)
    check_outputs(out, Path(a.json) if a.json else None, [src], a.overwrite)
    setup = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(setup, dict):
        raise CaptureError("setup must be a JSON object")
    resp = response_matrix(setup)
    all_on = None
    if "all_on" in setup:
        all_on = _triple(setup["all_on"], "all_on") / _unit(setup.get("unit", 65535.0))
    sol = solve_separation(resp, all_on)
    label = str(setup.get("setup", "RGB LED"))
    data, encoded = build_icc(sol["matrix"], a.working, f"{label} separation")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    return {
        "mode": "simultaneous",
        "setup": label,
        "icc": str(out.resolve()),
        "icc_sha256": digest,
        "working_profile": a.working,
        "response": resp.tolist(),
        "leak": sol["leak"].tolist(),
        "led_scale": sol["led_scale"].tolist(),
        "matrix": encoded.tolist(),
        "condition_number": sol["condition_number"],
        "noise_gain": sol["noise_gain"].tolist(),
        "unity": "the bare all-on frame" if all_on is not None
                 else "the sum of the three bare single-LED frames as exposed",
        "set": {
            "Color Management/InputProfile": file_uri(out),
            "Color Management/WorkingProfile": a.working,
            "White Balance/Enabled": "true",
            "White Balance/Setting": "CustomMult",
            "White Balance/Multipliers": "1;1;1",
            "Film Negative/ColorSpace": "1",
            "Film Negative/InputGamma": "1",
        },
        "basis": {"light": label, "mode": "rgb-led-simultaneous-separated",
                  "separation": f"icc:{digest[:16]}",
                  "working": a.working, "color_space": 1, "input_gamma": 1},
    }


# -- sequential merge ---------------------------------------------------------

def pick_planes(frames: dict, channels: tuple[int, int, int]) -> np.ndarray:
    """One camera channel of each single-LED exposure, as the three bands."""
    shape = None
    planes = []
    for led, ch in zip(LEDS, channels, strict=True):
        img = np.asarray(frames[led])
        if img.ndim != 3 or img.shape[2] not in (3, 4):
            raise CaptureError(
                f"the {led} exposure is not an interleaved RGB image "
                f"(shape {img.shape})")
        if shape is None:
            shape = img.shape[:2]
        elif img.shape[:2] != shape:
            raise CaptureError(
                f"the {led} exposure is {img.shape[1]}x{img.shape[0]}, "
                f"not {shape[1]}x{shape[0]} like the red one")
        plane = img[..., ch].astype(np.float32)
        if not np.isfinite(plane).all():
            raise CaptureError(f"the {led} exposure holds non-finite values")
        planes.append(plane)
    return np.stack(planes, axis=-1)


def edge_map(plane: np.ndarray) -> np.ndarray:
    """Gradient magnitude of log signal: the same edges whatever the dye."""
    d = np.log(np.maximum(plane.astype(np.float64), 1e-6))
    gy = np.zeros_like(d)
    gx = np.zeros_like(d)
    gy[1:-1] = d[2:] - d[:-2]
    gx[:, 1:-1] = d[:, 2:] - d[:, :-2]
    return np.hypot(gx, gy)


def window_shift(reference: np.ndarray, moving: np.ndarray):
    """Whole-pixel (dy, dx) that moves `moving` onto `reference`, by phase
    correlation of their edge maps, with the ratio of the correlation peak to
    the next one. None when either window has no edges to correlate."""
    a = edge_map(reference)
    b = edge_map(moving)
    a = a - a.mean()
    b = b - b.mean()
    if not a.any() or not b.any():
        return None
    cross = np.fft.rfft2(a) * np.conj(np.fft.rfft2(b))
    mag = np.abs(cross)
    cross = np.where(mag > 0, cross / np.maximum(mag, 1e-30), 0)
    corr = np.fft.irfft2(cross, s=a.shape)
    n0, n1 = corr.shape
    py, px = np.unravel_index(int(np.argmax(corr)), corr.shape)
    peak = float(corr[py, px])
    rest = corr.copy()
    for oy in (-1, 0, 1):
        for ox in (-1, 0, 1):
            rest[(py + oy) % n0, (px + ox) % n1] = -np.inf
    second = float(rest.max())
    dy = py - n0 if py > n0 // 2 else py
    dx = px - n1 if px > n1 // 2 else px
    return int(dy), int(dx), (peak / second if second > 0 else None)


def measure_shift(reference: np.ndarray, moving: np.ndarray,
                  window: int = 1024) -> dict:
    """Shift of `moving` relative to `reference` in five windows (centre and
    the four quadrant centres). The shift counts as measured only when at least
    two windows have edges and every such window gives the same answer; a
    correlation always has a highest point, so one window alone proves nothing.
    Shifts are found modulo the window size, and a repeating pattern can hide
    a shift of whole periods."""
    h, w = reference.shape
    n = min(window, h // 2, w // 2)
    if n < 8:
        raise CaptureError("the image is too small to measure a shift")
    windows = []
    for name, cy, cx in (("centre", h // 2, w // 2),
                         ("top-left", h // 4, w // 4),
                         ("top-right", h // 4, 3 * w // 4),
                         ("bottom-left", 3 * h // 4, w // 4),
                         ("bottom-right", 3 * h // 4, 3 * w // 4)):
        y0 = min(max(cy - n // 2, 0), h - n)
        x0 = min(max(cx - n // 2, 0), w - n)
        found = window_shift(reference[y0:y0 + n, x0:x0 + n],
                             moving[y0:y0 + n, x0:x0 + n])
        windows.append({
            "window": name,
            "shift": None if found is None else [found[0], found[1]],
            "peak_ratio": None if found is None else found[2],
        })
    shifts = {tuple(x["shift"]) for x in windows if x["shift"] is not None}
    textured = sum(x["shift"] is not None for x in windows)
    agreed = textured >= 2 and len(shifts) == 1
    return {"shift": list(next(iter(shifts))) if agreed else None,
            "agreed": agreed, "window_size": n, "windows": windows}


def apply_shifts(planes: np.ndarray, shifts: list[tuple[int, int]]) -> np.ndarray:
    """Move each band by its whole-pixel shift and keep the common area."""
    h, w, _ = planes.shape
    top = max(0, *(dy for dy, _ in shifts))
    bottom = min(h, *(h + dy for dy, _ in shifts))
    left = max(0, *(dx for _, dx in shifts))
    right = min(w, *(w + dx for _, dx in shifts))
    if bottom - top < 1 or right - left < 1:
        raise CaptureError("the exposures do not overlap after alignment")
    out = np.empty((bottom - top, right - left, 3), dtype=planes.dtype)
    for c, (dy, dx) in enumerate(shifts):
        out[..., c] = planes[top - dy:bottom - dy, left - dx:right - dx, c]
    return out


def read_float_tiff(path: Path) -> np.ndarray:
    import tifffile
    img = tifffile.imread(str(path))
    if img.dtype.kind != "f":
        raise CaptureError(
            f"{path.name} is not a float TIFF; export it with scene_linear intent")
    return img


def write_float_tiff(path: Path, rgb: np.ndarray) -> None:
    import tifffile
    tifffile.imwrite(str(path), np.ascontiguousarray(rgb, dtype=np.float32),
                     photometric="rgb", planarconfig="contig", compression=None)


def parse_channels(text: str) -> tuple[int, int, int]:
    names = [t.strip().upper() for t in text.split(",")]
    if len(names) != 3 or any(n not in ("R", "G", "B") for n in names):
        raise CaptureError("--channels takes three of R, G, B, for the red, "
                           "green and blue LED exposures")
    return tuple("RGB".index(n) for n in names)  # type: ignore[return-value]


def parse_floats(text: str, count: int, name: str) -> list[float]:
    try:
        values = [float(t) for t in text.split(",")]
    except ValueError:
        raise CaptureError(f"{name} takes {count} numbers") from None
    if len(values) != count or not np.isfinite(values).all():
        raise CaptureError(f"{name} takes {count} finite numbers")
    return values


def parse_shift(text: str, name: str) -> tuple[int, int]:
    dy, dx = parse_floats(text, 2, name)
    if dy != int(dy) or dx != int(dx):
        raise CaptureError(f"{name} takes whole pixels DY,DX")
    return int(dy), int(dx)


def cmd_merge(a) -> dict:
    out = Path(a.out)
    sources = {"red": Path(a.r), "green": Path(a.g), "blue": Path(a.b)}
    check_outputs(out, Path(a.json) if a.json else None, list(sources.values()),
                  a.overwrite)
    channels = parse_channels(a.channels)
    manual = {"red": a.red_shift, "blue": a.blue_shift}
    if a.align and any(v is not None for v in manual.values()):
        raise CaptureError("give --align or explicit shifts, not both")
    planes = pick_planes({k: read_float_tiff(p) for k, p in sources.items()},
                         channels)
    unity = "relative: each band keeps its own exposure level"
    if a.bare is not None:
        bare = np.array(parse_floats(a.bare, 3, "--bare")) / _unit(a.unit)
        if not (bare > 0).all():
            raise CaptureError("--bare levels must be positive")
        planes = planes / bare.astype(np.float32)
        unity = "the bare light, from --bare"
    measured = {"red": measure_shift(planes[..., 1], planes[..., 0], a.window),
                "blue": measure_shift(planes[..., 1], planes[..., 2], a.window)}
    applied = {"red": (0, 0), "blue": (0, 0)}
    if a.align:
        for band, m in measured.items():
            if not m["agreed"]:
                raise CaptureError(
                    f"the {band} band's shift is not measured (windows disagree "
                    "or lack edges); inspect the frame and pass explicit shifts, "
                    "or reshoot")
            applied[band] = tuple(m["shift"])
    for band, text in manual.items():
        if text is not None:
            applied[band] = parse_shift(text, f"--{band}-shift")
    if any(applied[b] != (0, 0) for b in applied):
        planes = apply_shifts(planes, [applied["red"], (0, 0), applied["blue"]])
    flat = planes.reshape(-1, 3)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_float_tiff(out, planes)
    label = a.setup or "RGB LED"
    letters = "".join("RGB"[c] for c in channels)
    return {
        "mode": "sequential",
        "setup": label,
        "out": str(out.resolve()),
        "out_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
        "sources": {k: str(p.resolve()) for k, p in sources.items()},
        "channels": dict(zip(LEDS, letters, strict=True)),
        "width": int(planes.shape[1]),
        "height": int(planes.shape[0]),
        "unity": unity,
        # whole pixels each band would move to sit on the green one
        "shift_to_green": measured,
        "applied_shift": {k: list(v) for k, v in applied.items()},
        "min": flat.min(axis=0).tolist(),
        "max": flat.max(axis=0).tolist(),
        "nonpositive_frac": (flat <= 0).mean(axis=0).tolist(),
        "set": {
            "Color Management/InputProfile": "(none)",
            "Color Management/WorkingProfile": "Rec2020",
            "White Balance/Enabled": "true",
            "White Balance/Setting": "CustomMult",
            "White Balance/Multipliers": "1;1;1",
            "Film Negative/ColorSpace": "0",
            "Film Negative/InputGamma": "1",
        },
        "basis": {"light": label, "mode": "rgb-led-sequential",
                  "channels": letters, "input_profile": "(none)",
                  "working": "Rec2020", "color_space": 0, "input_gamma": 1},
    }


# -- CLI ----------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("icc", help="one exposure, all LEDs on: write the "
                                    "separation as an input profile")
    pi.add_argument("setup", help="JSON: camera RGB of the bare red, green and "
                                  "blue LED frames (optional all_on, unit, setup)")
    pi.add_argument("--out", required=True, help="the .icc to write")
    pi.add_argument("--working", default="Rec2020")
    pm = sub.add_parser("merge", help="three exposures, one LED each: write "
                                      "one linear float TIFF")
    for led in "rgb":
        pm.add_argument(f"--{led}", required=True,
                        help=f"linear float TIFF of the {led.upper()} LED exposure")
    pm.add_argument("--out", required=True, help="the float TIFF to write")
    pm.add_argument("--channels", default="R,G,B",
                    help="camera channel read from the R, G, B LED exposures")
    pm.add_argument("--bare", help="R,G,B: the read channel's level in the bare "
                                   "frame of each LED at the roll's exposure; "
                                   "divides each band so unity is the bare light")
    pm.add_argument("--unit", type=float, default=65535.0,
                    help="full scale of the --bare levels (default 65535)")
    pm.add_argument("--setup", help="name of the light and rig, for the basis")
    pm.add_argument("--window", type=int, default=1024,
                    help="side of the windows the shift is measured in")
    pm.add_argument("--align", action="store_true",
                    help="apply the measured shifts; refused unless measured")
    pm.add_argument("--red-shift", help="DY,DX to apply to the red band")
    pm.add_argument("--blue-shift", help="DY,DX to apply to the blue band")
    for p in (pi, pm):
        p.add_argument("--json", help="also write the report here")
        p.add_argument("--overwrite", action="store_true")
    a = ap.parse_args(argv)
    try:
        report = cmd_icc(a) if a.cmd == "icc" else cmd_merge(a)
        text = json.dumps(report, indent=2, allow_nan=False)
        if a.json:
            Path(a.json).write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as e:  # CaptureError, bad JSON, bad TIFF, I/O
        print(json.dumps({"error": str(e)}))
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
