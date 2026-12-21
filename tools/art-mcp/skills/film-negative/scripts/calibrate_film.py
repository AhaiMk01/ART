# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=1.24", "pillow>=10.0"]
# ///
"""Physical ColorChecker calibration solver for upgraded ART NamiColor.

    uv run calibrate_film.py --scans CC-2.tif:-2 CC-1.tif:-1 CC0.tif:0 CC+1.tif:+1 CC+2.tif:+2 \
        --corners x1,y1,x2,y2,x3,y3,x4,y4 [--ref-bracket 0] [--val-brackets -1,+1] \
        [--illuminant D65|D50] [--trc linear|srgb|auto|gamma_1.8|gamma_2.2|<gamma>] \
        [--black-mode open_linear|luminance_black|cineon_channel] [--w 0.9] \
        [--out calibration.filmcal.json]

Fits the physically decoupled ART NamiColor forward model:
    1. Scanner TRC linearization & flare subtraction:
         t_c = max(linearize(I_c / 65535) - flare_c, floor)
         D_c = -log10(t_c)
    2. Density decoupling matrix M_D (pivot 0.7, diag = 1):
         D_ana = 0.7 + M_D @ (D - 0.7)
    3. Per-channel monotonic Fritsch-Carlson PCHIP H&D curves (D_ana -> log10_H):
         h_c = pchip_c(D_ana_c)
    4. Exact selected exposure recovery (`BlackMode`: open_linear | luminance_black | cineon_channel)
    5. Scene-referred linear 3x3 colorimetric matrix M_RGB (row sums = 1):
         E_scene = M_RGB @ E_film

Verifies scanner TRC on the 6 neutral grey patches across exposure brackets in
common EV units, performs leak-free EV-grouped cross-validation in full CIE
Delta E 2000 (separating fixed-EV and neutral-only-gain-aligned chromatic
errors), compares against a naive identity/linear NamiColor baseline, verifies
serialized `.arp` snippet parity, and writes a reusable `.filmcal.json` with a
complete ART `.arp` snippet (`[Color Management]`, `[White Balance]`, and
`[Film Negative]` with valid `MatrixBasis`).
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import struct
import sys
import zlib
from typing import Any

import numpy as np

# ---------------------------------------------------------------------------
# Colorimetry constants: CIE D50/D65, Rec.2020, Bradford CAT, BabelColor CC24
# ---------------------------------------------------------------------------

XYZ_D50 = np.array([0.96422, 1.00000, 0.82521], dtype=np.float64)
XYZ_D65 = np.array([0.95047, 1.00000, 1.08883], dtype=np.float64)

# ITU-R BT.2020 (Rec.2020) primaries + D65 white point
REC2020_PRIMARIES = np.array([
    [0.708, 0.292],
    [0.170, 0.797],
    [0.131, 0.046],
], dtype=np.float64)
REC2020_WHITE_XY = np.array([0.3127, 0.3290], dtype=np.float64)

# Bradford chromatic adaptation matrix
M_BRADFORD = np.array([
    [0.8951000, 0.2664000, -0.1614000],
    [-0.7502000, 1.7135000, 0.0367000],
    [0.0389000, -0.0685000, 1.0296000],
], dtype=np.float64)

PATCH_NAMES = [
    "Dark Skin", "Light Skin", "Blue Sky", "Foliage", "Blue Flower", "Bluish Green",
    "Orange", "Purplish Blue", "Moderate Red", "Purple", "Yellow Green", "Orange Yellow",
    "Blue", "Green", "Red", "Yellow", "Magenta", "Cyan",
    "White 9.5", "Neutral 8", "Neutral 6.5", "Neutral 5", "Neutral 3.5", "Black 2",
]
NEUTRAL_INDICES = [18, 19, 20, 21, 22, 23]  # 0-based indices for patches 19..24
CHROMATIC_INDICES = list(range(18))  # 0-based indices for patches 1..18

# BabelColor ColorChecker Classic 24-patch reference CIE L*a*b* (CIE 1931 2 deg, D50)
CC24_LAB_D50 = np.array([
    [37.986, 13.555, 14.059],   # 1  Dark Skin
    [65.711, 18.130, 17.810],   # 2  Light Skin
    [49.927, -4.880, -21.925],  # 3  Blue Sky
    [43.139, -13.095, 21.905],  # 4  Foliage
    [55.112, 8.844, -25.399],   # 5  Blue Flower
    [70.719, -33.397, -0.199],  # 6  Bluish Green
    [62.661, 36.067, 57.096],   # 7  Orange
    [40.020, 10.410, -45.964],  # 8  Purplish Blue
    [51.124, 48.239, 16.248],   # 9  Moderate Red
    [30.325, 22.976, -21.587],  # 10 Purple
    [72.532, -23.709, 57.255],  # 11 Yellow Green
    [71.941, 19.363, 67.857],   # 12 Orange Yellow
    [28.778, 14.179, -50.297],  # 13 Blue
    [55.261, -38.342, 31.370],  # 14 Green
    [42.101, 53.378, 28.190],   # 15 Red
    [81.733, 4.039, 79.819],    # 16 Yellow
    [51.935, 49.986, -14.574],  # 17 Magenta
    [51.038, -28.631, -28.638], # 18 Cyan
    [96.539, -0.425, 1.186],    # 19 White 9.5
    [81.257, -0.638, -0.335],   # 20 Neutral 8
    [66.766, -0.734, -0.504],   # 21 Neutral 6.5
    [50.867, -0.153, -0.270],   # 22 Neutral 5
    [35.656, -0.421, -1.231],   # 23 Neutral 3.5
    [20.461, -0.079, -0.973],   # 24 Black 2
], dtype=np.float64)

DEFAULT_W = 0.9
DEFAULT_FLOOR = 1.0 / 65535.0
DENSITY_PIVOT = 0.7
BLACK_MODES = ("open_linear", "luminance_black", "cineon_channel")
SOFT_TOE_DEFAULT_P = 2.5
SOFT_TOE_FRACS = (0.06, 0.15, 0.28, 0.46, 0.70)  # up to 5 interior knots + 1 base knot = <=6 added knots
SOFT_TOE_MIN_STEP_D = 0.012
SOFT_TOE_MAX_SLOPE_DEX_PER_D = 12.0  # <= ~0.40 EV per 0.01 D sub-base grain extrapolation cap
SOFT_TOE_MAX_ADDED_KNOTS = len(SOFT_TOE_FRACS) + 1

# Exact ART Cineon black-mode constants (matching src/engine/filmnegativeproc.cc)
CINEON_SPAN = (685.0 - 95.0) / 300.0
CINEON_B = 10.0 ** (-CINEON_SPAN)
LN10 = math.log(10.0)

# ART company simplification list (matching src/engine/imagedata.cc:146-154)
_ART_CAMERA_CORPS = (
    "Canon", "NIKON", "EPSON", "KODAK", "Kodak", "OLYMPUS",
    "PENTAX", "RICOH", "MINOLTA", "Minolta", "Konica", "CASIO",
    "Sinar", "Phase One", "SAMSUNG", "Mamiya", "MOTOROLA", "Leaf",
    "Panasonic",
)


def _rgb_to_xyz_matrix(primaries_xy: np.ndarray, white_xy: np.ndarray) -> np.ndarray:
    """Derive 3x3 linear RGB -> CIE XYZ matrix from chromaticity primaries and white."""
    wx, wy = float(white_xy[0]), float(white_xy[1])
    W = np.array([wx / wy, 1.0, (1.0 - wx - wy) / wy], dtype=np.float64)
    M = np.zeros((3, 3), dtype=np.float64)
    for j in range(3):
        x, y = float(primaries_xy[j, 0]), float(primaries_xy[j, 1])
        M[:, j] = [x / y, 1.0, (1.0 - x - y) / y]
    S = np.linalg.solve(M, W)
    return M * S[None, :]


def bradford_adapt_matrix(src_white: np.ndarray, dst_white: np.ndarray) -> np.ndarray:
    src_cone = M_BRADFORD @ src_white
    dst_cone = M_BRADFORD @ dst_white
    scale = np.diag(dst_cone / src_cone)
    return np.linalg.inv(M_BRADFORD) @ scale @ M_BRADFORD


M_REC2020_TO_XYZ_D65 = _rgb_to_xyz_matrix(REC2020_PRIMARIES, REC2020_WHITE_XY)
M_XYZ_D65_TO_REC2020 = np.linalg.inv(M_REC2020_TO_XYZ_D65)
M_D50_TO_D65 = bradford_adapt_matrix(XYZ_D50, XYZ_D65)
M_D65_TO_D50 = bradford_adapt_matrix(XYZ_D65, XYZ_D50)

# The Y row of ART's Rec2020 working space, which is D50 (src/engine/iccmatrices.h): what
# BlackMode=luminance_black weighs the channels with (doProcessNamiColor in filmnegativeproc.cc).
LUM_W_REC2020 = np.array([0.2790177, 0.6753402, 0.0456377], dtype=np.float64)
LUM_W_REC2020 = LUM_W_REC2020 / float(np.sum(LUM_W_REC2020))


def lab_to_xyz(lab: np.ndarray, white: np.ndarray = XYZ_D50) -> np.ndarray:
    lab = np.asarray(lab, dtype=np.float64)
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    fy = (L + 16.0) / 116.0
    fx = fy + a / 500.0
    fz = fy - b / 200.0
    delta = 6.0 / 29.0

    def finv(t):
        return np.where(t > delta, t ** 3, 3.0 * (delta ** 2) * (t - 4.0 / 29.0))

    X = white[0] * finv(fx)
    Y = white[1] * finv(fy)
    Z = white[2] * finv(fz)
    return np.stack([X, Y, Z], axis=-1)


def xyz_to_lab(xyz: np.ndarray, white: np.ndarray = XYZ_D65) -> np.ndarray:
    xyz = np.asarray(xyz, dtype=np.float64)
    # Clamp tiny negative linear excursions to 0 for Lab cube root
    rel = np.maximum(xyz / white, 0.0)
    eps = (6.0 / 29.0) ** 3
    kappa = (29.0 / 3.0) ** 3
    f = np.where(rel > eps, np.cbrt(rel), (kappa * rel + 16.0) / 116.0)
    L = 116.0 * f[..., 1] - 16.0
    a = 500.0 * (f[..., 0] - f[..., 1])
    b = 200.0 * (f[..., 1] - f[..., 2])
    return np.stack([L, a, b], axis=-1)


def rec2020_to_lab(rgb: np.ndarray, illuminant: str = "D65") -> np.ndarray:
    rgb = np.asarray(rgb, dtype=np.float64)
    xyz_d65 = rgb @ M_REC2020_TO_XYZ_D65.T
    if illuminant.upper() == "D50":
        xyz_d50 = xyz_d65 @ M_D65_TO_D50.T
        return xyz_to_lab(xyz_d50, XYZ_D50)
    return xyz_to_lab(xyz_d65, XYZ_D65)


def cc24_reference_rec2020(illuminant: str = "D65") -> tuple[np.ndarray, np.ndarray]:
    """Return (rgb_rec2020 [24, 3], lab [24, 3]) for ColorChecker Classic under D65 or D50."""
    xyz_d50 = lab_to_xyz(CC24_LAB_D50, XYZ_D50)
    xyz_d65 = xyz_d50 @ M_D50_TO_D65.T
    rgb_rec2020 = xyz_d65 @ M_XYZ_D65_TO_REC2020.T
    if illuminant.upper() == "D50":
        return rgb_rec2020, CC24_LAB_D50.copy()
    return rgb_rec2020, xyz_to_lab(xyz_d65, XYZ_D65)


def ciede2000(lab1: np.ndarray, lab2: np.ndarray, kL: float = 1.0, kC: float = 1.0, kH: float = 1.0) -> np.ndarray:
    """Exact CIE Delta E 2000 (Sharma, Wu, Dalal 2005). Vectorized NumPy."""
    lab1 = np.asarray(lab1, dtype=np.float64)
    lab2 = np.asarray(lab2, dtype=np.float64)
    L1, a1, b1 = lab1[..., 0], lab1[..., 1], lab1[..., 2]
    L2, a2, b2 = lab2[..., 0], lab2[..., 1], lab2[..., 2]

    C1 = np.hypot(a1, b1)
    C2 = np.hypot(a2, b2)
    C_bar = 0.5 * (C1 + C2)
    C_bar7 = C_bar ** 7
    G = 0.5 * (1.0 - np.sqrt(C_bar7 / (C_bar7 + 25.0 ** 7)))

    a1p = (1.0 + G) * a1
    a2p = (1.0 + G) * a2
    C1p = np.hypot(a1p, b1)
    C2p = np.hypot(a2p, b2)

    h1p = np.degrees(np.arctan2(b1, a1p)) % 360.0
    h2p = np.degrees(np.arctan2(b2, a2p)) % 360.0
    h1p = np.where((C1p == 0.0), 0.0, h1p)
    h2p = np.where((C2p == 0.0), 0.0, h2p)

    dLp = L2 - L1
    dCp = C2p - C1p

    dhp_raw = h2p - h1p
    dhp = np.where(
        (C1p * C2p) == 0.0,
        0.0,
        np.where(
            np.abs(dhp_raw) <= 180.0,
            dhp_raw,
            np.where(dhp_raw > 180.0, dhp_raw - 360.0, dhp_raw + 360.0),
        ),
    )
    dHp = 2.0 * np.sqrt(C1p * C2p) * np.sin(np.radians(0.5 * dhp))

    L_bar_p = 0.5 * (L1 + L2)
    C_bar_p = 0.5 * (C1p + C2p)

    h_sum = h1p + h2p
    h_diff = np.abs(h1p - h2p)
    h_bar_p = np.where(
        (C1p * C2p) == 0.0,
        h_sum,
        np.where(
            h_diff <= 180.0,
            0.5 * h_sum,
            np.where(h_sum < 360.0, 0.5 * (h_sum + 360.0), 0.5 * (h_sum - 360.0)),
        ),
    )

    T = (
        1.0
        - 0.17 * np.cos(np.radians(h_bar_p - 30.0))
        + 0.24 * np.cos(np.radians(2.0 * h_bar_p))
        + 0.32 * np.cos(np.radians(3.0 * h_bar_p + 6.0))
        - 0.20 * np.cos(np.radians(4.0 * h_bar_p - 63.0))
    )

    dtheta = 30.0 * np.exp(-(((h_bar_p - 275.0) / 25.0) ** 2))
    C_bar_p7 = C_bar_p ** 7
    RC = 2.0 * np.sqrt(C_bar_p7 / (C_bar_p7 + 25.0 ** 7))

    L_term = (L_bar_p - 50.0) ** 2
    SL = 1.0 + (0.015 * L_term) / np.sqrt(20.0 + L_term)
    SC = 1.0 + 0.045 * C_bar_p
    SH = 1.0 + 0.015 * C_bar_p * T
    RT = -np.sin(np.radians(2.0 * dtheta)) * RC

    termL = dLp / (kL * SL)
    termC = dCp / (kC * SC)
    termH = dHp / (kH * SH)
    return np.sqrt(np.maximum(termL ** 2 + termC ** 2 + termH ** 2 + RT * termC * termH, 0.0))


# ---------------------------------------------------------------------------
# Fritsch-Carlson PCHIP (exact match to ART's C++ HDCurve evaluator)
# ---------------------------------------------------------------------------

def pchip_slopes(xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Compute Fritsch-Carlson shape-preserving cubic Hermite knot derivatives."""
    xs = np.asarray(xs, dtype=np.float64)
    ys = np.asarray(ys, dtype=np.float64)
    m = len(xs)
    if m < 2:
        raise ValueError("PCHIP requires at least 2 knots")
    h = np.diff(xs)
    if np.any(h <= 0.0):
        raise ValueError("PCHIP knot abscissae must be strictly increasing")
    delta = np.diff(ys) / h
    if m == 2:
        return np.array([delta[0], delta[0]], dtype=np.float64)

    d = np.zeros(m, dtype=np.float64)
    for k in range(1, m - 1):
        if delta[k - 1] * delta[k] > 0.0:
            w1 = 2.0 * h[k] + h[k - 1]
            w2 = h[k] + 2.0 * h[k - 1]
            d[k] = (w1 + w2) / (w1 / delta[k - 1] + w2 / delta[k])
        else:
            d[k] = 0.0

    # Non-centered three-point shape-preserving endpoints
    d0 = ((2.0 * h[0] + h[1]) * delta[0] - h[0] * delta[1]) / (h[0] + h[1])
    if np.sign(d0) != np.sign(delta[0]):
        d0 = 0.0
    elif np.sign(delta[0]) != np.sign(delta[1]) and abs(d0) > 3.0 * abs(delta[0]):
        d0 = 3.0 * delta[0]
    d[0] = d0

    dn = ((2.0 * h[-1] + h[-2]) * delta[-1] - h[-1] * delta[-2]) / (h[-1] + h[-2])
    if np.sign(dn) != np.sign(delta[-1]):
        dn = 0.0
    elif np.sign(delta[-1]) != np.sign(delta[-2]) and abs(dn) > 3.0 * abs(delta[-1]):
        dn = 3.0 * delta[-1]
    d[-1] = dn
    return d


def pchip_eval(xs: np.ndarray, ys: np.ndarray, xq: np.ndarray) -> np.ndarray:
    """Evaluate Fritsch-Carlson PCHIP with linear endpoint extrapolation."""
    xs = np.asarray(xs, dtype=np.float64)
    ys = np.asarray(ys, dtype=np.float64)
    xq_arr = np.asarray(xq, dtype=np.float64)
    scalar = xq_arr.ndim == 0
    x_flat = xq_arr.reshape(-1)
    d = pchip_slopes(xs, ys)
    h = np.diff(xs)

    out = np.empty_like(x_flat, dtype=np.float64)
    lo_mask = x_flat <= xs[0]
    hi_mask = x_flat >= xs[-1]
    mid_mask = ~(lo_mask | hi_mask)

    if np.any(lo_mask):
        out[lo_mask] = ys[0] + d[0] * (x_flat[lo_mask] - xs[0])
    if np.any(hi_mask):
        out[hi_mask] = ys[-1] + d[-1] * (x_flat[hi_mask] - xs[-1])
    if np.any(mid_mask):
        xm = x_flat[mid_mask]
        idx = np.clip(np.searchsorted(xs, xm, side="right") - 1, 0, len(xs) - 2)
        hi_k = h[idx]
        t = (xm - xs[idx]) / hi_k
        t2 = t * t
        t3 = t2 * t
        out[mid_mask] = (
            (2.0 * t3 - 3.0 * t2 + 1.0) * ys[idx]
            + (t3 - 2.0 * t2 + t) * hi_k * d[idx]
            + (-2.0 * t3 + 3.0 * t2) * ys[idx + 1]
            + (t3 - t2) * hi_k * d[idx + 1]
        )
    return float(out[0]) if scalar else out.reshape(xq_arr.shape)


# ---------------------------------------------------------------------------
# Lossless 16-bit image loader (TIFF strips/tiles/Deflate/PackBits, 16-bit PNG)
# ---------------------------------------------------------------------------

def _decode_packbits(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        hdr = data[i]
        i += 1
        if hdr <= 127:
            cnt = hdr + 1
            out.extend(data[i:i + cnt])
            i += cnt
        elif hdr >= 129:
            cnt = 257 - hdr
            if i < n:
                out.extend(bytes([data[i]]) * cnt)
                i += 1
        # hdr == 128 is a no-op
    return bytes(out)


def _decompress_tiff_chunk(raw: bytes, compression: int) -> bytes:
    if compression == 1:
        return raw
    if compression in (8, 32946):
        return zlib.decompress(raw)
    if compression == 32773:
        return _decode_packbits(raw)
    raise ValueError(f"Unsupported TIFF compression={compression} for lossless >8-bit decode")


def _apply_tiff_predictor_u16(block: np.ndarray, predictor: int) -> np.ndarray:
    """Undo TIFF Horizontal Differencing Predictor=2 on uint16 block [rows, cols, ...]."""
    if predictor == 1:
        return block
    if predictor == 2:
        # Mod-65536 cumulative sum across pixel columns
        return np.cumsum(block, axis=1, dtype=np.uint16)
    raise ValueError(f"Unsupported TIFF predictor={predictor} for lossless 16-bit decode")


def _load_uint16_tiff(p: pathlib.Path, im: Any, tags: Any) -> np.ndarray:
    """Decode 16-bit unsigned integer RGB/RGBA TIFF losslessly (strip or tiled, chunky or planar)."""
    w, h = im.size
    bps = tags.get(258)
    bps_tuple = (bps,) if isinstance(bps, int) else tuple(bps)
    spp = int(tags.get(277, len(bps_tuple)))
    comp = int(tags.get(259, 1))
    planar = int(tags.get(284, 1))
    predictor = int(tags.get(317, 1))
    sample_fmt = tags.get(339, 1)
    sample_fmt_tuple = (sample_fmt,) if isinstance(sample_fmt, int) else tuple(sample_fmt)

    if any(sf != 1 for sf in sample_fmt_tuple) or spp not in (1, 3, 4) or any(b != 16 for b in bps_tuple):
        raise ValueError(
            f"Unsupported >8-bit TIFF pixel layout in {p.name}: "
            f"BitsPerSample={bps_tuple}, SamplesPerPixel={spp}, SampleFormat={sample_fmt_tuple}"
        )
    if comp not in (1, 8, 32946, 32773) or planar not in (1, 2) or predictor not in (1, 2):
        raise ValueError(
            f"Unsupported >8-bit TIFF encoding in {p.name}: "
            f"compression={comp}, planar={planar}, predictor={predictor}"
        )

    is_tiled = (324 in tags and 325 in tags)
    is_strip = (273 in tags and 279 in tags)
    if not is_tiled and not is_strip:
        raise ValueError(f"TIFF {p.name} has neither strip nor tile offsets")

    with open(p, "rb") as fh:
        magic = fh.read(2)
        if magic not in (b"II", b"MM"):
            raise ValueError(f"Unrecognized TIFF byte order header in {p.name}")
        endian = "<" if magic == b"II" else ">"
        dtype_u2 = np.dtype(endian + "u2")

        if is_tiled:
            tw = int(tags[322])
            tl = int(tags[323])
            offsets = tags[324]
            counts = tags[325]
            if isinstance(offsets, int):
                offsets = (offsets,)
                counts = (counts,)
            tiles_x = (w + tw - 1) // tw
            tiles_y = (h + tl - 1) // tl
            out = np.zeros((h, w, spp), dtype=np.uint16)
            if planar == 1:
                idx = 0
                for ty in range(tiles_y):
                    for tx in range(tiles_x):
                        fh.seek(int(offsets[idx]))
                        chunk = _decompress_tiff_chunk(fh.read(int(counts[idx])), comp)
                        idx += 1
                        tile = np.frombuffer(chunk, dtype=dtype_u2).reshape(tl, tw, spp)
                        tile = _apply_tiff_predictor_u16(tile, predictor)
                        y0, x0 = ty * tl, tx * tw
                        y1, x1 = min(y0 + tl, h), min(x0 + tw, w)
                        out[y0:y1, x0:x1, :] = tile[:y1 - y0, :x1 - x0, :]
            else:
                idx = 0
                for ch in range(spp):
                    for ty in range(tiles_y):
                        for tx in range(tiles_x):
                            fh.seek(int(offsets[idx]))
                            chunk = _decompress_tiff_chunk(fh.read(int(counts[idx])), comp)
                            idx += 1
                            tile = np.frombuffer(chunk, dtype=dtype_u2).reshape(tl, tw)
                            tile = _apply_tiff_predictor_u16(tile, predictor)
                            y0, x0 = ty * tl, tx * tw
                            y1, x1 = min(y0 + tl, h), min(x0 + tw, w)
                            out[y0:y1, x0:x1, ch] = tile[:y1 - y0, :x1 - x0]
        else:
            offsets = tags[273]
            counts = tags[279]
            if isinstance(offsets, int):
                offsets = (offsets,)
                counts = (counts,)
            rps = int(tags.get(278, h))
            strips_per_plane = (h + rps - 1) // rps
            out = np.zeros((h, w, spp), dtype=np.uint16)
            if planar == 1:
                y0 = 0
                for off, cnt in zip(offsets, counts, strict=True):
                    rows = min(rps, h - y0)
                    if rows <= 0:
                        break
                    fh.seek(int(off))
                    chunk = _decompress_tiff_chunk(fh.read(int(cnt)), comp)
                    strip = np.frombuffer(chunk, dtype=dtype_u2, count=rows * w * spp).reshape(rows, w, spp)
                    strip = _apply_tiff_predictor_u16(strip, predictor)
                    out[y0:y0 + rows, :, :] = strip
                    y0 += rows
            else:
                for ch in range(spp):
                    y0 = 0
                    for si in range(strips_per_plane):
                        rows = min(rps, h - y0)
                        if rows <= 0:
                            break
                        idx = ch * strips_per_plane + si
                        fh.seek(int(offsets[idx]))
                        chunk = _decompress_tiff_chunk(fh.read(int(counts[idx])), comp)
                        strip = np.frombuffer(chunk, dtype=dtype_u2, count=rows * w).reshape(rows, w)
                        strip = _apply_tiff_predictor_u16(strip, predictor)
                        out[y0:y0 + rows, :, ch] = strip
                        y0 += rows

    if spp == 1:
        out = np.repeat(out, 3, axis=2)
    elif spp == 4:
        out = out[:, :, :3]
    return out.astype(np.float64) / 65535.0


def _png_paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _load_uint16_png(p: pathlib.Path) -> np.ndarray | None:
    """If `p` is a 16-bit PNG, decode it losslessly as float64 RGB [0, 1]; return None for 8-bit PNG."""
    raw_file = p.read_bytes()
    if len(raw_file) < 33 or raw_file[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = -1
    idat_parts: list[bytes] = []
    while pos + 12 <= len(raw_file):
        length = struct.unpack(">I", raw_file[pos:pos + 4])[0]
        ctype = raw_file[pos + 4:pos + 8]
        cdata = raw_file[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", cdata)
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break
    if bit_depth <= 8:
        return None
    if bit_depth != 16 or interlace != 0 or color_type not in (0, 2, 6):
        raise ValueError(
            f"Unsupported high-bit-depth PNG {p.name}: "
            f"bit_depth={bit_depth}, color_type={color_type}, interlace={interlace}"
        )
    channels = {0: 1, 2: 3, 6: 4}[color_type]
    bpp = channels * 2
    stride = width * bpp
    decomp = zlib.decompress(b"".join(idat_parts))
    if len(decomp) < height * (stride + 1):
        raise ValueError(f"Truncated 16-bit PNG IDAT payload in {p.name}")

    # Unfilter scanlines byte-by-byte according to PNG specification
    recon = bytearray(height * stride)
    src_off = 0
    for y in range(height):
        ftype = decomp[src_off]
        src_off += 1
        row_src = decomp[src_off:src_off + stride]
        src_off += stride
        dst_row = y * stride
        if ftype == 0:
            recon[dst_row:dst_row + stride] = row_src
        elif ftype == 1:
            for i in range(stride):
                left = recon[dst_row + i - bpp] if i >= bpp else 0
                recon[dst_row + i] = (row_src[i] + left) & 0xFF
        elif ftype == 2:
            prev_row = dst_row - stride
            for i in range(stride):
                up = recon[prev_row + i] if y > 0 else 0
                recon[dst_row + i] = (row_src[i] + up) & 0xFF
        elif ftype == 3:
            prev_row = dst_row - stride
            for i in range(stride):
                left = recon[dst_row + i - bpp] if i >= bpp else 0
                up = recon[prev_row + i] if y > 0 else 0
                recon[dst_row + i] = (row_src[i] + ((left + up) >> 1)) & 0xFF
        elif ftype == 4:
            prev_row = dst_row - stride
            for i in range(stride):
                left = recon[dst_row + i - bpp] if i >= bpp else 0
                up = recon[prev_row + i] if y > 0 else 0
                up_left = recon[prev_row + i - bpp] if (y > 0 and i >= bpp) else 0
                recon[dst_row + i] = (row_src[i] + _png_paeth(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Invalid PNG scanline filter type {ftype} in {p.name}")

    arr = np.frombuffer(bytes(recon), dtype=">u2").reshape(height, width, channels)
    if channels == 1:
        arr = np.repeat(arr, 3, axis=2)
    elif channels == 4:
        arr = arr[:, :, :3]
    return arr.astype(np.float64) / 65535.0


def load_scan_image(path: str | pathlib.Path) -> np.ndarray:
    """Load an RGB scan as float64 normalized to [0, 1], preserving full 16-bit precision.

    Never silently downgrades >8-bit scans to 8-bit:
      - Decodes uncompressed, Deflate/ZIP, PackBits, strip, tiled, chunky, and planar
        16-bit TIFFs losslessly, plus 16-bit RGB/RGBA/grayscale PNGs.
      - Uses `tifffile` if installed for other >8-bit TIFF compressions (e.g. LZW, float32).
      - Raises `ValueError` on unsupported >8-bit formats rather than truncating to 8-bit.
    """
    from PIL import Image

    p = pathlib.Path(path)
    # 1. Check 16-bit PNG before Pillow (Pillow silently truncates 16-bit RGB PNG to 8-bit!)
    with open(p, "rb") as fh:
        sig = fh.read(8)
    if sig == b"\x89PNG\r\n\x1a\n":
        png16 = _load_uint16_png(p)
        if png16 is not None:
            return png16

    with Image.open(p) as im:
        tags = getattr(im, "tag_v2", None)
        if tags is not None:
            bps = tags.get(258)
            bps_tuple = (bps,) if isinstance(bps, int) else (tuple(bps) if bps is not None else ())
            sample_fmt = tags.get(339, 1)
            sf_tuple = (sample_fmt,) if isinstance(sample_fmt, int) else tuple(sample_fmt)
            is_high_depth = any(b > 8 for b in bps_tuple) or any(sf == 3 for sf in sf_tuple)
            if is_high_depth:
                try:
                    return _load_uint16_tiff(p, im, tags)
                except ValueError as err:
                    # Optional lossless fallback if tifffile is installed
                    try:
                        import tifffile  # type: ignore[import-not-found]
                    except ImportError:
                        raise ValueError(
                            f"{err}. Refusing silent 8-bit downgrade; re-save as uncompressed/Deflate "
                            "16-bit TIFF or 16-bit PNG, or install `tifffile`."
                        ) from err
                    arr = tifffile.imread(str(p))
                    if arr.ndim == 2:
                        arr = np.repeat(arr[:, :, None], 3, axis=2)
                    elif arr.ndim == 3 and arr.shape[2] >= 3:
                        arr = arr[:, :, :3]
                    else:
                        raise ValueError(f"Unsupported TIFF array shape {arr.shape} in {p.name}") from err
                    if arr.dtype == np.uint16:
                        return arr.astype(np.float64) / 65535.0
                    if np.issubdtype(arr.dtype, np.floating):
                        return arr.astype(np.float64)
                    raise ValueError(
                        f"Unsupported high-bit-depth TIFF dtype {arr.dtype} in {p.name}"
                    ) from err

        # Never silently truncate 16-bit / integer / float Pillow modes
        if im.mode.startswith("I;16"):
            arr = np.asarray(im, dtype=np.uint16).astype(np.float64) / 65535.0
            return np.repeat(arr[:, :, None], 3, axis=2)
        if im.mode == "F":
            arr = np.asarray(im, dtype=np.float64)
            return np.repeat(arr[:, :, None], 3, axis=2)
        if im.mode == "I":
            raise ValueError(f"Unsupported 32-bit integer image mode {im.mode!r} in {p.name}")

        # Genuine 8-bit image
        rgb = im.convert("RGB")
        return np.asarray(rgb, dtype=np.float64) / 255.0


def extract_source_id(path: str | pathlib.Path) -> str:
    """Extract ART's `sourceId` (`FramesMetaData::getCamera()`) from EXIF Make/Model tags."""
    from PIL import Image

    make = ""
    model = ""
    try:
        with Image.open(path) as im:
            tags = getattr(im, "tag_v2", None)
            if tags is not None:
                raw_make = tags.get(271)
                raw_model = tags.get(272)
                if isinstance(raw_make, str):
                    make = raw_make
                if isinstance(raw_model, str):
                    model = raw_model
            if not make and not model:
                exif = im.getexif()
                if exif:
                    raw_make = exif.get(271)
                    raw_model = exif.get(272)
                    if isinstance(raw_make, str):
                        make = raw_make
                    if isinstance(raw_model, str):
                        model = raw_model
    except Exception:
        return "Unknown"

    make = make.replace("\x00", "").strip()
    model = model.replace("\x00", "").strip()
    if make:
        for corp in _ART_CAMERA_CORPS:
            if corp in make:
                make = corp
                break
    make = make.rstrip(" ")
    model = model.rstrip(" ")
    if make and model.startswith(make + " "):
        model = model[len(make) + 1:]
    combined = f"{make} {model}"
    if combined == " ":
        return "Unknown"
    return combined


def compute_homography(src_pts: np.ndarray, dst_pts: np.ndarray) -> np.ndarray:
    """Compute 3x3 homography H mapping src_pts [4, 2] -> dst_pts [4, 2]."""
    A = []
    for (x, y), (u, v) in zip(src_pts, dst_pts, strict=True):
        A.append([-x, -y, -1.0, 0.0, 0.0, 0.0, u * x, u * y, u])
        A.append([0.0, 0.0, 0.0, -x, -y, -1.0, v * x, v * y, v])
    _, _, vt = np.linalg.svd(np.asarray(A, dtype=np.float64))
    H = vt[-1].reshape(3, 3)
    if abs(H[2, 2]) < 1e-12:
        raise ValueError("Degenerate homography (collinear chart corners)")
    return H / H[2, 2]


def align_bracket_translation(
    ref_img: np.ndarray,
    target_img: np.ndarray,
    corners: np.ndarray,
    max_shift: int = 24,
) -> tuple[int, int, float]:
    """Refine integer (dx, dy) translation of a chart region via green-channel NCC.

    Returns `(0, 0, nan)` when the ROI is degenerate, too small, or constant
    (never returns a misleading `1.0` for unusable/constant ROIs).
    """
    h, w = ref_img.shape[:2]
    ht, wt = target_img.shape[:2]
    if (ht, wt) != (h, w):
        return 0, 0, float("nan")
    xs, ys = corners[:, 0], corners[:, 1]
    pad = 12
    x0 = max(max_shift, int(math.floor(xs.min())) - pad)
    x1 = min(w - max_shift, int(math.ceil(xs.max())) + pad)
    y0 = max(max_shift, int(math.floor(ys.min())) - pad)
    y1 = min(h - max_shift, int(math.ceil(ys.max())) + pad)
    if x1 <= x0 + 8 or y1 <= y0 + 8:
        return 0, 0, float("nan")

    ref_patch = ref_img[y0:y1, x0:x1, 1]
    r0 = ref_patch - ref_patch.mean()
    rn = float(np.linalg.norm(r0))
    if not math.isfinite(rn) or rn < 1e-9:
        return 0, 0, float("nan")

    best_score, best_dx, best_dy = float("-inf"), 0, 0
    # Coarse-to-fine search for speed
    for dy in range(-max_shift, max_shift + 1, 2):
        for dx in range(-max_shift, max_shift + 1, 2):
            sub = target_img[y0 + dy:y1 + dy, x0 + dx:x1 + dx, 1]
            s0 = sub - sub.mean()
            sn = float(np.linalg.norm(s0))
            if not math.isfinite(sn) or sn < 1e-9:
                continue
            score = float(np.sum(r0 * s0) / (rn * sn))
            if score > best_score:
                best_score, best_dx, best_dy = score, dx, dy
    if not math.isfinite(best_score):
        return 0, 0, float("nan")
    cx, cy = best_dx, best_dy
    for dy in range(max(-max_shift, cy - 2), min(max_shift, cy + 2) + 1):
        for dx in range(max(-max_shift, cx - 2), min(max_shift, cx + 2) + 1):
            sub = target_img[y0 + dy:y1 + dy, x0 + dx:x1 + dx, 1]
            s0 = sub - sub.mean()
            sn = float(np.linalg.norm(s0))
            if not math.isfinite(sn) or sn < 1e-9:
                continue
            score = float(np.sum(r0 * s0) / (rn * sn))
            if score > best_score:
                best_score, best_dx, best_dy = score, dx, dy
    return best_dx, best_dy, best_score


def extract_patches(
    img: np.ndarray,
    corners: np.ndarray,
    inner_frac: float = 0.35,
) -> tuple[np.ndarray, np.ndarray]:
    """Extract median RGB [24, 3] and per-patch std [24, 3] from a 4x6 ColorChecker grid.

    `corners` is a [4, 2] array ordered:
        [outer corner of patch 1 (Dark Skin),
         outer corner of patch 6 (Bluish Green),
         outer corner of patch 24 (Black 2),
         outer corner of patch 19 (White 9.5)]
    """
    corners = np.asarray(corners, dtype=np.float64)
    if corners.shape != (4, 2) or not np.all(np.isfinite(corners)):
        raise ValueError("Chart corners must be a finite [4, 2] array")
    # Signed polygon area check (reject collinear / zero-area quads)
    x_c, y_c = corners[:, 0], corners[:, 1]
    area = 0.5 * abs(float(np.dot(x_c, np.roll(y_c, -1)) - np.dot(y_c, np.roll(x_c, -1))))
    if area < 100.0:
        raise ValueError(f"Degenerate chart quadrilateral (area={area:.1f} px^2)")

    unit_quad = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]], dtype=np.float64)
    H = compute_homography(unit_quad, corners)
    h_img, w_img = img.shape[:2]

    top_len = float(np.linalg.norm(corners[1] - corners[0]))
    left_len = float(np.linalg.norm(corners[3] - corners[0]))
    rad = max(2, int(round(0.5 * inner_frac * min(top_len / 6.0, left_len / 4.0))))

    medians = np.zeros((24, 3), dtype=np.float64)
    stds = np.zeros((24, 3), dtype=np.float64)
    for row in range(4):
        for col in range(6):
            u = (col + 0.5) / 6.0
            v = (row + 0.5) / 4.0
            p_h = H @ np.array([u, v, 1.0], dtype=np.float64)
            cx = int(round(p_h[0] / p_h[2]))
            cy = int(round(p_h[1] / p_h[2]))
            x0, x1 = max(0, cx - rad), min(w_img, cx + rad + 1)
            y0, y1 = max(0, cy - rad), min(h_img, cy + rad + 1)
            if x1 <= x0 or y1 <= y0:
                raise ValueError(f"Patch {row * 6 + col + 1} center ({cx}, {cy}) outside image")
            crop = img[y0:y1, x0:x1].reshape(-1, 3)
            idx = row * 6 + col
            medians[idx] = np.median(crop, axis=0)
            stds[idx] = np.std(crop, axis=0)
    return medians, stds


def validate_bracket_patches(
    name: str,
    medians: np.ndarray,
    stds: np.ndarray | None = None,
    *,
    max_patch_std: float = 0.25,
) -> dict[str, Any]:
    """Reject degenerate, clipped/flat, non-finite, or grossly misaligned bracket patches."""
    med = np.asarray(medians, dtype=np.float64)
    if med.shape != (24, 3) or not np.all(np.isfinite(med)):
        raise ValueError(f"Bracket {name!r}: patch medians must be finite [24, 3]")
    ranges = [float(med[:, c].max() - med[:, c].min()) for c in range(3)]
    for c, ch in enumerate(("R", "G", "B")):
        if ranges[c] < 1e-4:
            raise ValueError(
                f"Bracket {name!r}: channel {ch} is flat/degenerate across all 24 patches "
                f"(range={ranges[c]:.3e})"
            )
    neut_ranges = [float(med[NEUTRAL_INDICES, c].max() - med[NEUTRAL_INDICES, c].min()) for c in range(3)]
    if min(neut_ranges) < 1e-4:
        raise ValueError(
            f"Bracket {name!r}: neutral patches are flat/clipped in at least one channel "
            f"(neutral ranges={neut_ranges})"
        )
    clipped_hi = float(np.mean(med >= 1.0 - 1e-6))
    clipped_lo = float(np.mean(med <= 1e-6))
    if clipped_hi > 0.5 or clipped_lo > 0.5:
        raise ValueError(
            f"Bracket {name!r}: over 50% of patch channels are hard-clipped "
            f"(lo={clipped_lo:.2f}, hi={clipped_hi:.2f})"
        )
    max_std = 0.0
    if stds is not None:
        st = np.asarray(stds, dtype=np.float64)
        if st.shape != (24, 3) or not np.all(np.isfinite(st)):
            raise ValueError(f"Bracket {name!r}: patch stds must be finite [24, 3]")
        max_std = float(np.max(st))
        if max_std > max_patch_std:
            raise ValueError(
                f"Bracket {name!r}: excessive within-patch spread (max std={max_std:.4f} > {max_patch_std}); "
                "check chart corners or alignment"
            )
    return {
        "channel_ranges": ranges,
        "neutral_ranges": neut_ranges,
        "clipped_lo_frac": clipped_lo,
        "clipped_hi_frac": clipped_hi,
        "max_patch_std": max_std,
    }


# ---------------------------------------------------------------------------
# Scanner TRC parsing, decoding & unbiased multi-bracket neutral verification
# ---------------------------------------------------------------------------

def parse_trc_spec(
    trc: str | float,
    *,
    validate_art_range: bool = False,
) -> tuple[str, str | float, float]:
    """Normalize a TRC specification into `(canonical_label, decode_spec, input_gamma_arp)`.

    Accepts `"linear"`, `"srgb"`, `"gamma_1.8"`, `"gamma_2.2"`, `"gamma_<x>"`,
    numeric strings (e.g. `"2.2"`), or floats (`1.8`). Never fails on `gamma_*`
    recommendation labels.
    """
    if isinstance(trc, (int, float)):
        g = float(trc)
        if not math.isfinite(g) or g <= 0.0:
            raise ValueError(f"TRC gamma must be finite and > 0 (got {trc!r})")
        if validate_art_range and not (0.5 <= g <= 2.8):
            raise ValueError(f"ART InputGamma must be in [0.5, 2.8] (got {g!r})")
        if abs(g - 1.0) <= 1e-12:
            return "linear", "linear", 1.0
        return f"gamma_{g:g}", g, g

    raw = str(trc).strip().lower()
    if not raw:
        raise ValueError("TRC specification cannot be empty")
    if raw in ("linear", "1", "1.0"):
        return "linear", "linear", 1.0
    if raw == "srgb":
        return "srgb", "srgb", 1.0
    num_str = raw[6:] if raw.startswith("gamma_") else raw
    try:
        g = float(num_str)
    except ValueError:
        raise ValueError(
            f"Unsupported TRC specification {trc!r}; expected 'linear', 'srgb', 'auto', "
            "'gamma_<float>', or numeric gamma"
        ) from None
    if not math.isfinite(g) or g <= 0.0:
        raise ValueError(f"TRC gamma must be finite and > 0 (got {trc!r})")
    if validate_art_range and not (0.5 <= g <= 2.8):
        raise ValueError(f"ART InputGamma must be in [0.5, 2.8] (got {g!r})")
    if abs(g - 1.0) <= 1e-12:
        return "linear", "linear", 1.0
    return f"gamma_{g:g}", g, g


def apply_trc_decode(t: np.ndarray, trc: str | float) -> np.ndarray:
    """Decode raw normalized scan values [0, 1] according to scanner TRC."""
    t_arr = np.clip(np.asarray(t, dtype=np.float64), 0.0, 1.0)
    _, spec, _ = parse_trc_spec(trc)
    if spec == "linear":
        return t_arr
    if spec == "srgb":
        return np.where(t_arr <= 0.04045, t_arr / 12.92, np.power((t_arr + 0.055) / 1.055, 2.4))
    return np.power(t_arr, float(spec))


def verify_scanner_trc(
    bracket_patches: dict[str, np.ndarray],
    bracket_evs: dict[str, float],
    illuminant: str = "D65",
    floor: float = DEFAULT_FLOOR,
    flare: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> dict[str, Any]:
    """Verify scanner TRC on the 6 neutral grey patches across exposure brackets.

    Evaluates candidate decodes (`linear`, `srgb`, `gamma_1.8`, `gamma_2.2`) with
    configured `flare` subtracted after TRC decode and before `-log10`.
    Compares candidates in **common normalized exposure (EV) units** by dividing
    each channel's density collapse RMS by its fitted mid-scale slope `dD/d(log10 H)`
    so lower power exponents cannot artificially win on raw density RMS.
    Reports tied/indistinguishable plausible candidates as `unverified_ambiguous_trc`.
    """
    ref_rgb, _ = cc24_reference_rec2020(illuminant)
    log_ref = np.log10(np.maximum(ref_rgb[NEUTRAL_INDICES], 1e-6))  # [6, 3] exact per-channel target log10(E)
    log_y = log_ref[:, 1]
    fl = np.asarray(flare, dtype=np.float64)

    names = sorted(bracket_patches.keys(), key=lambda n: bracket_evs[n])
    ref_name = min(names, key=lambda n: abs(bracket_evs[n]))

    candidates = [
        ("linear", "linear", 1.0),
        ("srgb", "srgb", 1.0),
        ("gamma_1.8", 1.8, 1.8),
        ("gamma_2.2", 2.2, 2.2),
    ]
    report_cands: dict[str, Any] = {}
    for label, spec, input_gamma_val in candidates:
        D_list = []
        for n in names:
            t_lin = apply_trc_decode(bracket_patches[n][NEUTRAL_INDICES], spec)
            D_list.append(-np.log10(np.maximum(t_lin - fl, floor)))
        D_arr = np.stack(D_list, axis=0)  # [B, 6, 3]

        # Within-frame mid-scale slope on patches 20..23 (N8..N3.5)
        mid_slopes = []
        for c in range(3):
            sl_c = []
            for bi in range(len(names)):
                x = log_ref[1:5, c]
                y = D_arr[bi, 1:5, c]
                coef = np.polyfit(x, y, 1)
                sl_c.append(float(coef[0]))
            mid_slopes.append(float(np.median(sl_c)))

        # Cross-bracket collapse on green channel: degree-3 polynomial D_G(log10_H)
        # jointly with per-bracket exposure shifts (anchored at ref_name = 0)
        ref_idx = names.index(ref_name)
        ev_shifts = np.array(
            [(bracket_evs[n] - bracket_evs[ref_name]) * math.log10(2.0) for n in names],
            dtype=np.float64,
        )
        poly = np.polyfit(log_y, D_arr[ref_idx, :, 1], 2)
        for _ in range(15):
            all_h = np.concatenate([log_y + ev_shifts[bi] for bi in range(len(names))])
            all_d = np.concatenate([D_arr[bi, :, 1] for bi in range(len(names))])
            deg = min(3, max(1, len(all_h) - 2))
            poly = np.polyfit(all_h, all_d, deg)
            dpoly = np.polyder(poly)
            for bi in range(len(names)):
                if bi == ref_idx:
                    continue
                h_b = log_y + ev_shifts[bi]
                res = np.polyval(poly, h_b) - D_arr[bi, :, 1]
                jac = np.polyval(dpoly, h_b)
                step = float(np.dot(jac, res) / (np.dot(jac, jac) + 1e-9))
                ev_shifts[bi] -= np.clip(step, -0.3, 0.3)

        all_h = np.concatenate([log_y + ev_shifts[bi] for bi in range(len(names))])
        all_d = np.concatenate([D_arr[bi, :, 1] for bi in range(len(names))])
        collapse_rms_g = float(np.sqrt(np.mean((np.polyval(poly, all_h) - all_d) ** 2)))

        rms_rgb = []
        rms_ev_rgb = []
        log10_2 = math.log10(2.0)
        for c in range(3):
            all_hc = np.concatenate([log_ref[:, c] + ev_shifts[bi] for bi in range(len(names))])
            all_dc = np.concatenate([D_arr[bi, :, c] for bi in range(len(names))])
            pc = np.polyfit(all_hc, all_dc, min(3, max(1, len(all_hc) - 2)))
            rms_c = float(np.sqrt(np.mean((np.polyval(pc, all_hc) - all_dc) ** 2)))
            rms_rgb.append(rms_c)
            # Common normalized exposure (EV stops) unit: removes pure-power gamma scaling bias
            slope_abs = max(abs(mid_slopes[c]), 1e-6)
            rms_ev_rgb.append(float(rms_c / (slope_abs * log10_2)))

        fitted_evs = {
            names[bi]: float(ev_shifts[bi] / log10_2 + bracket_evs[ref_name])
            for bi in range(len(names))
        }
        ev_diffs = [abs(fitted_evs[n] - bracket_evs[n]) for n in names]
        report_cands[label] = {
            "input_gamma": float(input_gamma_val),
            "mid_slopes_rgb": mid_slopes,
            "mid_slope_g": mid_slopes[1],
            "collapse_rms_d_g": collapse_rms_g,
            "collapse_rms_d_rgb": rms_rgb,
            "collapse_rms_ev_rgb": rms_ev_rgb,
            "collapse_rms_ev": float(np.mean(rms_ev_rgb)),
            "fitted_bracket_evs": fitted_evs,
            "max_ev_deviation_from_nominal": float(max(ev_diffs)) if ev_diffs else 0.0,
            "physically_plausible_c41": bool(0.42 <= mid_slopes[1] <= 0.90),
        }

    # Decide recommended TRC in common EV units, reporting ties as unverified_ambiguous_trc
    plausible = [k for k, v in report_cands.items() if v["physically_plausible_c41"]]
    ambiguous = False
    ambiguous_candidates: list[str] = []
    if not plausible:
        best = "linear"
        ambiguous = True
        verdict = "unverified_slope_out_of_c41_range"
    elif len(plausible) == 1:
        best = plausible[0]
        verdict = "verified_linear" if best == "linear" else f"likely_{best}_encoded"
    else:
        ranked = sorted(plausible, key=lambda k: report_cands[k]["collapse_rms_ev"])
        best = ranked[0]
        e_best = report_cands[best]["collapse_rms_ev"]
        # Candidates within 15% relative OR 0.002 EV absolute of the best are indistinguishable
        tie_thresh = max(e_best * 1.15, e_best + 0.002)
        tied = [k for k in ranked if report_cands[k]["collapse_rms_ev"] <= tie_thresh]
        if len(tied) > 1:
            ambiguous = True
            ambiguous_candidates = tied
            verdict = "unverified_ambiguous_trc"
        else:
            verdict = "verified_linear" if best == "linear" else f"likely_{best}_encoded"

    _, _, rec_gamma = parse_trc_spec(best)
    return {
        "recommended_trc": best,
        "recommended_input_gamma": float(rec_gamma),
        "verdict": verdict,
        "ambiguous": ambiguous,
        "ambiguous_candidates": ambiguous_candidates,
        "reference_bracket": ref_name,
        "candidates": report_cands,
    }


# ---------------------------------------------------------------------------
# Physical NamiColor forward model & joint Levenberg-Marquardt solver
# ---------------------------------------------------------------------------

def _unpack_md(md_off: np.ndarray) -> np.ndarray:
    """Unpack 6 off-diagonal params into 3x3 M_D with unit diagonal."""
    return np.array([
        [1.0, md_off[0], md_off[1]],
        [md_off[2], 1.0, md_off[3]],
        [md_off[4], md_off[5], 1.0],
    ], dtype=np.float64)


def _pack_md(M_D: np.ndarray) -> np.ndarray:
    return np.array([M_D[0, 1], M_D[0, 2], M_D[1, 0], M_D[1, 2], M_D[2, 0], M_D[2, 1]], dtype=np.float64)


def _unpack_mrgb(mrgb_off: np.ndarray) -> np.ndarray:
    """Unpack 6 off-diagonal params into 3x3 M_RGB with unit row sums (exact neutral preservation)."""
    r01, r02, r10, r12, r20, r21 = mrgb_off
    return np.array([
        [1.0 - r01 - r02, r01, r02],
        [r10, 1.0 - r10 - r12, r12],
        [r20, r21, 1.0 - r20 - r21],
    ], dtype=np.float64)


def _pack_mrgb(M_RGB: np.ndarray) -> np.ndarray:
    return np.array([M_RGB[0, 1], M_RGB[0, 2], M_RGB[1, 0], M_RGB[1, 2], M_RGB[2, 0], M_RGB[2, 1]], dtype=np.float64)


def apply_film_model(
    t_lin: np.ndarray,
    density_matrix: np.ndarray,
    hd_knots_d: list[np.ndarray],
    hd_knots_h: list[np.ndarray],
    color_matrix: np.ndarray,
    *,
    W: float = DEFAULT_W,
    floor: float = DEFAULT_FLOOR,
    flare: tuple[float, float, float] = (0.0, 0.0, 0.0),
    exposure_scale: float = 1.0,
    black_mode: str = "open_linear",
) -> np.ndarray:
    """Apply exact upgraded ART NamiColor forward model matching `src/engine/filmnegativeproc.cc`.

      1. D_c = -log10(max(t_c - flare_c, floor))
      2. D_ana = 0.7 + M_D @ (D - 0.7)
      3. h_c = pchip_c(D_ana_c)  (no artificial +/-8 clamp)
      4. Exact `black_mode` recovery:
           - open_linear:     E_film_c = W * 10^(h_c)
           - luminance_black: E_lifted_c = c0 * (1 + expm1((h_c + 590/300) * ln 10)),
                              Y = lumW @ E_lifted, scale = max(Y - c0, 0) / Y,
                              E_film = scale * E_lifted
           - cineon_channel:  E_film_c = c0 * expm1((h_c + 590/300) * ln 10)
      5. E_scene = exposure_scale * (M_RGB @ E_film)
    """
    if black_mode not in BLACK_MODES:
        raise ValueError(f"Unsupported black_mode {black_mode!r}; expected one of {BLACK_MODES}")
    t = np.asarray(t_lin, dtype=np.float64)
    fl = np.asarray(flare, dtype=np.float64)
    D = -np.log10(np.maximum(t - fl, float(floor)))
    D_ana = DENSITY_PIVOT + (D - DENSITY_PIVOT) @ np.asarray(density_matrix, dtype=np.float64).T
    H = np.empty_like(D_ana)
    for c in range(3):
        H[..., c] = pchip_eval(hd_knots_d[c], hd_knots_h[c], D_ana[..., c])

    # Guard float64 overflow cleanly (mirrors ART's non-finite check without silently clamping to +/-8)
    with np.errstate(over="ignore", invalid="ignore"):
        w_val = float(W)
        if black_mode == "open_linear":
            E_film = w_val * np.power(10.0, H)
        else:
            c0 = w_val * CINEON_B / (1.0 - CINEON_B)
            ex = np.expm1((H + CINEON_SPAN) * LN10)
            if black_mode == "luminance_black":
                e_lifted = c0 * (1.0 + ex)
                y_minus_c0 = c0 * (
                    LUM_W_REC2020[0] * ex[..., 0]
                    + LUM_W_REC2020[1] * ex[..., 1]
                    + LUM_W_REC2020[2] * ex[..., 2]
                )
                Y = c0 + y_minus_c0
                safe_Y = np.where(Y > 0.0, Y, 1.0)
                scale = np.where((y_minus_c0 > 0.0) & (Y > 0.0), y_minus_c0 / safe_Y, 0.0)
                E_film = scale[..., None] * e_lifted
            else:  # cineon_channel
                E_film = c0 * ex

    E_scene = E_film @ np.asarray(color_matrix, dtype=np.float64).T
    return float(exposure_scale) * E_scene


def fit_scalar_exposure(
    pred_rgb: np.ndarray,
    ref_rgb: np.ndarray,
    illuminant: str = "D65",
    indices: list[int] | None = None,
) -> float:
    """Find the single scalar Exposure multiplier `g > 0` minimizing CIEDE2000 on `indices` ONLY.

    Defaults strictly to `NEUTRAL_INDICES` (the 6 neutral patches) so chromatic
    patches are NEVER leaked into per-bracket gain alignment.
    """
    idx = list(indices) if indices is not None else list(NEUTRAL_INDICES)
    pred_sub = np.asarray(pred_rgb, dtype=np.float64)[idx]
    ref_sub = np.asarray(ref_rgb, dtype=np.float64)[idx]
    y_pred = np.maximum(pred_sub @ M_REC2020_TO_XYZ_D65[1, :], 1e-7)
    y_ref = np.maximum(ref_sub @ M_REC2020_TO_XYZ_D65[1, :], 1e-7)
    g0 = float(np.exp(np.mean(np.log(y_ref / y_pred))))
    ref_lab_sub = rec2020_to_lab(ref_sub, illuminant)
    lo, hi = math.log(g0) - 0.5, math.log(g0) + 0.5
    phi = (math.sqrt(5.0) - 1.0) / 2.0

    def obj(lg: float) -> float:
        g = math.exp(lg)
        lab = rec2020_to_lab(g * pred_sub, illuminant)
        return float(np.mean(ciede2000(lab, ref_lab_sub) ** 2))

    c_pt = hi - phi * (hi - lo)
    d_pt = lo + phi * (hi - lo)
    fc, fd = obj(c_pt), obj(d_pt)
    for _ in range(32):
        if fc < fd:
            hi, d_pt, fd = d_pt, c_pt, fc
            c_pt = hi - phi * (hi - lo)
            fc = obj(c_pt)
        else:
            lo, c_pt, fc = c_pt, d_pt, fd
            d_pt = lo + phi * (hi - lo)
            fd = obj(d_pt)
    return math.exp(0.5 * (lo + hi))


def evaluate_predictions(
    pred_rgb: np.ndarray,
    ref_rgb: np.ndarray,
    illuminant: str = "D65",
) -> dict[str, Any]:
    """Compute full CIE Delta E 2000 statistics (all 24, independent 18 chromatic, 6 neutral)."""
    pred_lab = rec2020_to_lab(pred_rgb, illuminant)
    ref_lab = rec2020_to_lab(ref_rgb, illuminant)
    de = ciede2000(pred_lab, ref_lab)
    de_chr = de[CHROMATIC_INDICES]
    de_neu = de[NEUTRAL_INDICES]
    return {
        "median": float(np.median(de)),
        "mean": float(np.mean(de)),
        "p95": float(np.percentile(de, 95)),
        "max": float(np.max(de)),
        "neutral_median": float(np.median(de_neu)),
        "neutral_mean": float(np.mean(de_neu)),
        "chromatic_median": float(np.median(de_chr)),
        "chromatic_mean": float(np.mean(de_chr)),
        "chromatic_p95": float(np.percentile(de_chr, 95)),
        "chromatic_max": float(np.max(de_chr)),
        "per_patch": [
            {"patch": i + 1, "name": PATCH_NAMES[i], "de2000": float(de[i])}
            for i in range(24)
        ],
    }


def _target_neutral_h(ref_y: np.ndarray, W: float, black_mode: str) -> np.ndarray:
    """Invert exposure recovery on neutral luminance Y_ref for warm-start H&D initialization."""
    y = np.maximum(np.asarray(ref_y, dtype=np.float64), 1e-6)
    if black_mode == "open_linear":
        return np.log10(np.maximum(y / float(W), 1e-6))
    c0 = float(W) * CINEON_B / (1.0 - CINEON_B)
    # Neutral Y_lifted - c0 = y  =>  c0 * (10^(h + CINEON_SPAN) - 1) = y
    return np.log10(1.0 + y / c0) - CINEON_SPAN


def fit_naive_linear_namicolor(
    train_patches: dict[str, np.ndarray],
    train_evs: dict[str, float],
    illuminant: str = "D65",
    *,
    W: float = DEFAULT_W,
    floor: float = DEFAULT_FLOOR,
    flare: tuple[float, float, float] = (0.0, 0.0, 0.0),
    black_mode: str = "open_linear",
) -> dict[str, Any]:
    """Fit naive identity/linear NamiColor baseline on training brackets (M_D=I, M_RGB=I, linear H&D)."""
    ref_rgb, _ = cc24_reference_rec2020(illuminant)
    ref_y = ref_rgb[NEUTRAL_INDICES] @ M_REC2020_TO_XYZ_D65[1, :]

    names = sorted(train_patches.keys(), key=lambda n: (train_evs[n], n))
    ref_name = min(names, key=lambda n: abs(train_evs[n]))
    fl = np.asarray(flare, dtype=np.float64)

    D_neut = {n: -np.log10(np.maximum(train_patches[n][NEUTRAL_INDICES] - fl, floor)) for n in names}
    ev_shift = {n: (train_evs[n] - train_evs[ref_name]) * math.log10(2.0) for n in names}
    other = [n for n in names if n != ref_name]

    # Target h for each bracket under the exact selected black_mode
    hd_d, hd_h = [], []
    slopes, intercepts = [], []
    for c in range(3):
        A_rows, y_rows = [], []
        for n in names:
            if black_mode == "open_linear":
                # In open_linear, bracket shift is purely additive in h
                h_t = _target_neutral_h(ref_y, W, black_mode)
                for p_i in range(6):
                    row = [D_neut[n][p_i, c], 1.0] + [1.0 if n == o else 0.0 for o in other]
                    A_rows.append(row)
                    y_rows.append(float(h_t[p_i]))
            else:
                # In black-subtracted modes, exposure scales E_scene by 2^(EV - EV_ref)
                y_b = ref_y * (2.0 ** (train_evs[n] - train_evs[ref_name]))
                h_t = _target_neutral_h(y_b, W, black_mode)
                for p_i in range(6):
                    A_rows.append([D_neut[n][p_i, c], 1.0])
                    y_rows.append(float(h_t[p_i]))
        beta, *_ = np.linalg.lstsq(np.asarray(A_rows), np.asarray(y_rows), rcond=None)
        sl = max(float(beta[0]), 0.1)
        ic = float(beta[1])
        slopes.append(sl)
        intercepts.append(ic)
        all_d = np.concatenate([D_neut[n][:, c] for n in names])
        d0, d1 = float(all_d.min()), float(all_d.max())
        if d1 - d0 < 1e-3:
            d1 = d0 + 0.1
        hd_d.append(np.array([d0, d1], dtype=np.float64))
        hd_h.append(np.array([sl * d0 + ic, sl * d1 + ic], dtype=np.float64))

    return {
        "density_matrix": np.eye(3, dtype=np.float64),
        "color_matrix": np.eye(3, dtype=np.float64),
        "hd_knots_d": hd_d,
        "hd_knots_h": hd_h,
        "linear_slopes": slopes,
        "linear_intercepts": intercepts,
        "ev_shifts_nominal": ev_shift,
        "reference_bracket": ref_name,
        "reference_ev": float(train_evs[ref_name]),
        "black_mode": black_mode,
        "W": float(W),
        "floor": float(floor),
        "flare": [float(v) for v in flare],
    }


def _levenberg_marquardt(
    res_fn,
    p0: np.ndarray,
    max_iter: int = 80,
    eps_fd: float = 1e-5,
    tol: float = 1e-7,
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Pure-NumPy damped Levenberg-Marquardt nonlinear least-squares solver."""
    p = np.array(p0, dtype=np.float64)
    if not np.all(np.isfinite(p)):
        raise ValueError("Initial parameter vector contains non-finite values")
    r = res_fn(p)
    if not np.all(np.isfinite(r)):
        raise ValueError("Initial calibration residual contains non-finite values")
    initial_cost = 0.5 * float(np.dot(r, r))
    cost = initial_cost
    lam = 1e-2
    n_p = len(p)
    accepted_steps = 0
    iters = 0
    grad_inf = float("inf")
    converged = False

    for it in range(max_iter):
        iters = it + 1
        J = np.empty((len(r), n_p), dtype=np.float64)
        jac_ok = True
        for j in range(n_p):
            step = eps_fd * max(1.0, abs(p[j]))
            p_plus = p.copy()
            p_plus[j] += step
            r_plus = res_fn(p_plus)
            if not np.all(np.isfinite(r_plus)):
                jac_ok = False
                break
            J[:, j] = (r_plus - r) / step
        if not jac_ok:
            break

        JTJ = J.T @ J
        g = J.T @ r
        grad_inf = float(np.max(np.abs(g))) if len(g) else 0.0
        if grad_inf < tol:
            converged = True
            break

        diag = np.maximum(np.diag(JTJ), 1e-6)
        accepted = False
        for _ in range(12):
            A = JTJ + lam * np.diag(diag)
            try:
                dp = -np.linalg.solve(A, g)
            except np.linalg.LinAlgError:
                lam *= 10.0
                continue
            if not np.all(np.isfinite(dp)):
                lam *= 10.0
                continue
            p_new = p + dp
            r_new = res_fn(p_new)
            if not np.all(np.isfinite(r_new)):
                lam = min(lam * 10.0, 1e10)
                continue
            cost_new = 0.5 * float(np.dot(r_new, r_new))
            if cost_new < cost:
                rel_imp = (cost - cost_new) / max(cost, 1e-12)
                p, r, cost = p_new, r_new, cost_new
                lam = max(lam * 0.35, 1e-7)
                accepted = True
                accepted_steps += 1
                if rel_imp < tol and float(np.linalg.norm(dp)) < tol:
                    converged = True
                    return p, r, {
                        "converged": True,
                        "iterations": iters,
                        "accepted_steps": accepted_steps,
                        "initial_cost": initial_cost,
                        "final_cost": cost,
                        "grad_inf": grad_inf,
                    }
                break
            lam = min(lam * 4.0, 1e10)
        if not accepted:
            converged = (accepted_steps > 0) or (cost < 1e-6) or (grad_inf < 1e-3)
            break
    else:
        converged = (accepted_steps > 0) or (cost < 1e-6) or (grad_inf < 1e-3)

    return p, r, {
        "converged": bool(converged),
        "iterations": iters,
        "accepted_steps": accepted_steps,
        "initial_cost": initial_cost,
        "final_cost": cost,
        "grad_inf": grad_inf,
    }


def fit_calibration(
    train_patches: dict[str, np.ndarray],
    train_evs: dict[str, float],
    illuminant: str = "D65",
    *,
    n_knots: int = 7,
    W: float = DEFAULT_W,
    floor: float = DEFAULT_FLOOR,
    flare: tuple[float, float, float] = (0.0, 0.0, 0.0),
    black_mode: str = "open_linear",
    reg_hd_smooth: float = 0.03,
    reg_md: float = 0.02,
    reg_mrgb: float = 0.01,
    max_iter: int = 100,
    base_density: np.ndarray | list[float] | tuple[float, float, float] | None = None,
    soft_toe_p: float | None = None,
) -> dict[str, Any]:
    """Jointly fit (M_D, monotonic PCHIP H&D curves R/G/B, M_RGB) under exact `black_mode`."""
    if black_mode not in BLACK_MODES:
        raise ValueError(f"Unsupported black_mode {black_mode!r}")
    if n_knots < 2 or n_knots > 32:
        raise ValueError(f"n_knots must be in [2, 32] (got {n_knots!r})")
    if not (math.isfinite(W) and 1e-6 <= W <= 1e6):
        raise ValueError(f"W must be finite in [1e-6, 1e6] (got {W!r})")
    if not (math.isfinite(floor) and 0.0 < floor <= 0.5):
        raise ValueError(f"floor must be finite in (0, 0.5] (got {floor!r})")

    ref_rgb, ref_lab = cc24_reference_rec2020(illuminant)
    names = sorted(train_patches.keys(), key=lambda n: (train_evs[n], n))
    if not names:
        raise ValueError("No training brackets provided")
    ref_name = min(names, key=lambda n: abs(train_evs[n]))
    other_names = [n for n in names if n != ref_name]
    fl = np.asarray(flare, dtype=np.float64)

    D_all = {n: -np.log10(np.maximum(train_patches[n] - fl, floor)) for n in names}

    hd_knots_d: list[np.ndarray] = []
    for c in range(3):
        vals = np.concatenate([D_all[n][:, c] for n in names])
        d_lo = float(np.percentile(vals, 1))
        d_hi = float(np.percentile(vals, 99))
        if d_hi - d_lo < 0.05:
            d_lo, d_hi = float(vals.min()), float(vals.max()) + 0.05
        hd_knots_d.append(np.linspace(d_lo, d_hi, n_knots, dtype=np.float64))

    baseline = fit_naive_linear_namicolor(
        train_patches, train_evs, illuminant, W=W, floor=floor, flare=flare, black_mode=black_mode,
    )
    h0_init = []
    u_init = []
    for c in range(3):
        sl = baseline["linear_slopes"][c]
        ic = baseline["linear_intercepts"][c]
        hk = sl * hd_knots_d[c] + ic
        h0_init.append(float(hk[0]))
        dh = np.maximum(np.diff(hk), 0.02)
        u_init.append(np.log(dh))

    b_shifts_init = np.array(
        [(train_evs[n] - train_evs[ref_name]) * math.log10(2.0) for n in other_names],
        dtype=np.float64,
    )

    E_init_list, R_targ_list = [], []
    for n in names:
        sh = 0.0 if n == ref_name else b_shifts_init[other_names.index(n)]
        E_b = apply_film_model(
            train_patches[n], np.eye(3), baseline["hd_knots_d"], baseline["hd_knots_h"], np.eye(3),
            W=W, floor=floor, flare=flare, exposure_scale=10.0 ** (-sh), black_mode=black_mode,
        )
        E_init_list.append(E_b)
        R_targ_list.append(ref_rgb)
    E_mat = np.vstack(E_init_list)
    R_mat = np.vstack(R_targ_list)
    mrgb_off_init = np.zeros(6, dtype=np.float64)
    off_pairs = [(1, 2), (0, 2), (0, 1)]
    for c, (j1, j2) in enumerate(off_pairs):
        A_c = np.column_stack([E_mat[:, j1] - E_mat[:, c], E_mat[:, j2] - E_mat[:, c]])
        y_c = R_mat[:, c] - E_mat[:, c]
        sol = np.linalg.solve(A_c.T @ A_c + 1e-2 * np.eye(2), A_c.T @ y_c)
        mrgb_off_init[2 * c:2 * c + 2] = np.clip(sol, -0.8, 0.8)

    def pack(md_off, mrgb_off, h0s, us, b_shifts):
        parts = [md_off, mrgb_off]
        for c in range(3):
            parts.append(np.array([h0s[c]], dtype=np.float64))
            parts.append(us[c])
        if len(b_shifts):
            parts.append(b_shifts)
        return np.concatenate(parts)

    def unpack(p):
        md_off = p[0:6]
        mrgb_off = p[6:12]
        idx = 12
        hd_h = []
        for _ in range(3):
            h0 = p[idx]
            u = np.clip(p[idx + 1:idx + n_knots], -6.0, 2.0)
            idx += n_knots
            dh = np.exp(u)
            hk = np.concatenate([[h0], h0 + np.cumsum(dh)])
            hd_h.append(hk)
        b_shifts = p[idx:]
        return md_off, mrgb_off, hd_h, b_shifts

    def residual_vector(p: np.ndarray) -> np.ndarray:
        md_off, mrgb_off, hd_h, b_shifts = unpack(p)
        M_D = _unpack_md(md_off)
        M_RGB = _unpack_mrgb(mrgb_off)

        res_parts = []
        for n in names:
            sh = 0.0 if n == ref_name else float(b_shifts[other_names.index(n)])
            pred_rgb = apply_film_model(
                train_patches[n], M_D, hd_knots_d, hd_h, M_RGB,
                W=W, floor=floor, flare=flare, exposure_scale=10.0 ** (-sh),
                black_mode=black_mode,
            )
            if not np.all(np.isfinite(pred_rgb)):
                return np.full(24 * 3 * len(names), np.nan)
            pred_lab = rec2020_to_lab(pred_rgb, illuminant)
            de = ciede2000(pred_lab, ref_lab)
            dlab = pred_lab - ref_lab
            dlab_norm = np.sqrt(np.sum(dlab ** 2, axis=-1) + 1e-8)
            scaled_lab = dlab * (de / dlab_norm)[:, None]
            res_parts.append(scaled_lab.reshape(-1))

            neg_pen = 50.0 * np.minimum(pred_rgb, 0.0).reshape(-1)
            res_parts.append(neg_pen)

        if reg_hd_smooth > 0.0 and n_knots >= 3:
            for c in range(3):
                slopes_c = np.diff(hd_h[c]) / np.diff(hd_knots_d[c])
                d2 = np.diff(slopes_c)
                res_parts.append(reg_hd_smooth * d2)

        if reg_md > 0.0:
            res_parts.append(reg_md * md_off)
        if reg_mrgb > 0.0:
            res_parts.append(reg_mrgb * mrgb_off)

        return np.concatenate(res_parts)

    p0 = pack(np.zeros(6), mrgb_off_init, h0_init, u_init, b_shifts_init)
    p_opt, _, conv1 = _levenberg_marquardt(residual_vector, p0, max_iter=max_iter)

    # Re-center knot grid on actual D_ana coverage under fitted M_D and polish
    md_off, mrgb_off, hd_h_mid, b_shifts_mid = unpack(p_opt)
    M_D_mid = _unpack_md(md_off)
    hd_knots_d_refit = []
    h0_refit, u_refit = [], []
    for c in range(3):
        vals = np.concatenate([
            (DENSITY_PIVOT + (D_all[n] - DENSITY_PIVOT) @ M_D_mid.T)[:, c]
            for n in names
        ])
        d_lo = float(vals.min())
        d_hi = float(vals.max())
        if d_hi - d_lo < 0.05:
            d_hi = d_lo + 0.05
        new_d = np.linspace(d_lo, d_hi, n_knots, dtype=np.float64)
        new_h = pchip_eval(hd_knots_d[c], hd_h_mid[c], new_d)
        hd_knots_d_refit.append(new_d)
        h0_refit.append(float(new_h[0]))
        u_refit.append(np.log(np.maximum(np.diff(new_h), 1e-3)))

    hd_knots_d = hd_knots_d_refit
    p1 = pack(md_off, mrgb_off, h0_refit, u_refit, b_shifts_mid)
    p_final, _, conv2 = _levenberg_marquardt(residual_vector, p1, max_iter=max_iter)
    md_off, mrgb_off, hd_h_final, b_shifts_final = unpack(p_final)

    if not (conv1["converged"] or conv2["converged"]):
        raise RuntimeError(
            f"Calibration optimizer failed to converge "
            f"(pass1={conv1}, pass2={conv2})"
        )

    M_D = _unpack_md(md_off)
    M_RGB = _unpack_mrgb(mrgb_off)
    if not (np.all(np.isfinite(M_D)) and np.all(np.isfinite(M_RGB))):
        raise RuntimeError("Fitted density or color matrix contains non-finite values")
    for c in range(3):
        if not (np.all(np.isfinite(hd_knots_d[c])) and np.all(np.isfinite(hd_h_final[c]))):
            raise RuntimeError(f"Fitted H&D curve {c} contains non-finite values")
        if np.any(np.diff(hd_knots_d[c]) <= 0.0):
            raise RuntimeError(f"Fitted H&D curve {c} density knots are not strictly increasing")

    fitted_shifts = {ref_name: 0.0}
    for i, n in enumerate(other_names):
        fitted_shifts[n] = float(b_shifts_final[i])

    model_out = {
        "density_matrix": M_D,
        "color_matrix": M_RGB,
        "hd_knots_d": hd_knots_d,
        "hd_knots_h": hd_h_final,
        "reference_bracket": ref_name,
        "reference_ev": float(train_evs[ref_name]),
        "fitted_train_log10_shifts": fitted_shifts,
        "W": float(W),
        "floor": float(floor),
        "flare": [float(v) for v in flare],
        "black_mode": black_mode,
        "convergence": {
            "pass1": conv1,
            "pass2": conv2,
        },
    }
    if base_density is not None:
        p_val = SOFT_TOE_DEFAULT_P if soft_toe_p is None else float(soft_toe_p)
        model_out = apply_soft_toe_to_model(model_out, base_density, p=p_val)
    return model_out


def soft_toe_log10(h_raw: np.ndarray, h_base: float, p: float) -> np.ndarray:
    """Apply smooth 1-parameter H&D soft-toe anchored at `h_base`:

        h_soft = h_raw + log(-expm1(-p * ln(10) * (h_raw - h_base))) / (p * ln(10))
    """
    p_val = float(p)
    if not (math.isfinite(p_val) and 0.5 <= p_val <= 20.0):
        raise ValueError(f"soft-toe sharpness p must be finite in [0.5, 20.0] (got {p!r})")
    h_arr = np.asarray(h_raw, dtype=np.float64)
    dh = h_arr - float(h_base)
    if np.any(dh <= 0.0):
        raise ValueError("soft_toe_log10 requires h_raw > h_base")
    x = p_val * LN10 * dh
    neg_expm1 = np.where(x >= 37.0, 1.0, -np.expm1(-x))
    return h_arr + np.log(np.maximum(neg_expm1, 1e-300)) / (p_val * LN10)


def apply_soft_toe_to_model(
    model: dict[str, Any],
    base_density: np.ndarray | list[float] | tuple[float, float, float],
    p: float = SOFT_TOE_DEFAULT_P,
) -> dict[str, Any]:
    """Extend a fitted calibration model's `HDCurve{R,G,B}` downward to a
    measured unexposed film-base scan density `base_density` using a smooth
    1-parameter soft-toe tail under `BlackMode=open_linear`.

    Eliminates linear PCHIP extrapolation color casts in deep shadows below the
    darkest ColorChecker bracket while preserving midtone/highlight accuracy.
    """
    if model.get("black_mode", "open_linear") != "open_linear":
        raise ValueError(
            f"soft-toe extension requires black_mode='open_linear' (got {model.get('black_mode')!r}); "
            "combining soft-toe HDCurve with luminance_black or cineon_channel double-subtracts shadows"
        )
    p_val = float(p)
    if not (math.isfinite(p_val) and 0.5 <= p_val <= 20.0):
        raise ValueError(f"soft-toe sharpness p must be finite in [0.5, 20.0] (got {p!r})")
    d_base_scan = np.asarray(base_density, dtype=np.float64).reshape(3)
    if not np.all(np.isfinite(d_base_scan)) or np.any(d_base_scan < 0.0):
        raise ValueError(f"base_density must be 3 finite non-negative densities (got {base_density!r})")

    M_D = np.asarray(model["density_matrix"], dtype=np.float64).reshape(3, 3)
    d_base_ana = 0.7 + M_D @ (d_base_scan - 0.7)

    new_d: list[np.ndarray] = []
    new_h: list[np.ndarray] = []
    for c in range(3):
        xs = np.asarray(model["hd_knots_d"][c], dtype=np.float64)
        ys = np.asarray(model["hd_knots_h"][c], dtype=np.float64)
        if len(xs) + SOFT_TOE_MAX_ADDED_KNOTS > 32:
            raise ValueError(
                f"soft-toe adds up to {SOFT_TOE_MAX_ADDED_KNOTS} knots to {len(xs)} fitted knots "
                "(exceeds ART 32-knot limit)"
            )
        d0 = float(d_base_ana[c])
        x0 = float(xs[0])
        y0 = float(ys[0])
        gap = float(x0 - d0)
        if gap <= 0.01:
            raise ValueError(
                f"channel {c} analytical base density ({d0:.4f}) is not strictly below "
                f"lowest fitted H&D knot ({x0:.4f}); verify --base matches this scan basis"
            )
        s0 = float(pchip_slopes(xs, ys)[0])
        if not math.isfinite(s0) or s0 <= 1e-6:
            s0 = float((ys[1] - ys[0]) / (xs[1] - xs[0]))

        # Keep ALL fitted ColorChecker knots `(xs, ys)` verbatim and splice a C1-at-x0,
        # continuous-in-gap, slope-bounded soft-toe tail on `[d0, x0)`:
        #   - All adjacent tail intervals satisfy `>= SOFT_TOE_MIN_STEP_D` (0.012 D)
        #   - Regularization `eps_d` caps analytical derivative at `d0` <= MAX_SLOPE
        #   - Smooth gap ramp `w_gap = (gap / (gap + 0.04))^2` prevents chart first-interval
        #     bow on tight gaps while preserving full soft-toe rolloff on normal CC gaps
        s_eff = min(s0, SOFT_TOE_MAX_SLOPE_DEX_PER_D * 0.95)
        eps_d = max(
            SOFT_TOE_MIN_STEP_D,
            -math.log(max(1.0 - s_eff / SOFT_TOE_MAX_SLOPE_DEX_PER_D, 1e-6)) / (p_val * LN10 * s_eff),
        )
        w_gap = (gap / (gap + 0.04)) ** 2

        n_int = min(SOFT_TOE_MAX_ADDED_KNOTS, max(1, int(math.floor(gap / SOFT_TOE_MIN_STEP_D))))
        if n_int == 1:
            t_knots = np.array([0.0], dtype=np.float64)
        else:
            raw_t = np.linspace(0.0, 1.0, n_int + 1, dtype=np.float64)[:-1]
            t_pow = raw_t ** 1.35
            t_full = np.append(t_pow, 1.0)
            t_knots = t_pow if (float(np.min(np.diff(t_full))) * gap >= SOFT_TOE_MIN_STEP_D) else raw_t

        d_tail = d0 + gap * t_knots
        z_tail = s_eff * (d_tail - d0 + eps_d)
        z_x0 = s_eff * (gap + eps_d)
        phi_tail = soft_toe_log10(z_tail, 0.0, p_val) - z_tail
        phi_x0 = float(soft_toe_log10(np.array([z_x0]), 0.0, p_val)[0] - z_x0)
        h_tail = y0 + s_eff * (d_tail - x0) + w_gap * ((1.0 - t_knots) ** 2) * (phi_tail - phi_x0)

        all_xs = np.concatenate([d_tail, xs])
        all_ys = np.concatenate([h_tail, ys])

        # Enforce actual Fritsch-Carlson endpoint derivative <= SOFT_TOE_MAX_SLOPE_DEX_PER_D
        if len(all_xs) >= 3 and float(pchip_slopes(all_xs, all_ys)[0]) > SOFT_TOE_MAX_SLOPE_DEX_PER_D:
            h0 = all_xs[1] - all_xs[0]
            h1 = all_xs[2] - all_xs[1]
            delta0 = (all_ys[1] - all_ys[0]) / h0
            delta1 = (all_ys[2] - all_ys[1]) / h1
            delta0_cap = (SOFT_TOE_MAX_SLOPE_DEX_PER_D * (h0 + h1) + h0 * delta1) / (2.0 * h0 + h1)
            all_ys[0] = all_ys[1] - max(1e-3, min(delta0, delta0_cap)) * h0

        if not (np.all(np.isfinite(all_xs)) and np.all(np.isfinite(all_ys))):
            raise RuntimeError(f"non-finite values in soft-toe H&D curve {c}")
        if np.any(np.diff(all_xs) <= 0.0) or np.any(np.diff(all_ys) <= 0.0):
            raise RuntimeError(f"soft-toe H&D curve {c} is not strictly increasing")
        new_d.append(all_xs)
        new_h.append(all_ys)

    out = dict(model)
    out["hd_knots_d"] = new_d
    out["hd_knots_h"] = new_h
    out["soft_toe_p"] = p_val
    out["base_density"] = [float(v) for v in d_base_scan]
    out["base_density_analytical"] = [float(v) for v in d_base_ana]
    return out


def _aggregate_eval_metrics(per_bracket: dict[str, dict[str, Any]]) -> dict[str, Any]:
    all_de = [p["de2000"] for m in per_bracket.values() for p in m["per_patch"]]
    chr_de = [p["de2000"] for m in per_bracket.values() for p in m["per_patch"][:18]]
    neu_de = [p["de2000"] for m in per_bracket.values() for p in m["per_patch"][18:]]
    arr = np.asarray(all_de, dtype=np.float64)
    chr_arr = np.asarray(chr_de, dtype=np.float64)
    neu_arr = np.asarray(neu_de, dtype=np.float64)
    return {
        "median": float(np.median(arr)),
        "mean": float(np.mean(arr)),
        "p95": float(np.percentile(arr, 95)),
        "max": float(np.max(arr)),
        "chromatic_median": float(np.median(chr_arr)),
        "chromatic_mean": float(np.mean(chr_arr)),
        "chromatic_p95": float(np.percentile(chr_arr, 95)),
        "chromatic_max": float(np.max(chr_arr)),
        "neutral_median": float(np.median(neu_arr)),
        "per_bracket": per_bracket,
    }


def cross_validate(
    bracket_patches: dict[str, np.ndarray],
    bracket_evs: dict[str, float],
    train_names: list[str],
    val_names: list[str],
    illuminant: str = "D65",
    *,
    n_knots: int = 7,
    W: float = DEFAULT_W,
    floor: float = DEFAULT_FLOOR,
    flare: tuple[float, float, float] = (0.0, 0.0, 0.0),
    black_mode: str = "open_linear",
    trc: str | float = "linear",
    base_raw: np.ndarray | list[float] | tuple[float, float, float] | None = None,
    base_density: np.ndarray | list[float] | tuple[float, float, float] | None = None,
    soft_toe_p: float | None = None,
) -> dict[str, Any]:
    """Leak-free cross-validation on `train_names` -> held-out `val_names`.

    - Runs auto-TRC selection strictly INSIDE `train_names` when `trc == "auto"`.
    - Fits and evaluates under the EXACT selected `black_mode`.
    - Reports BOTH:
        1. `calibrated_val` / `naive_linear_val`: neutral-only 1-DOF gain alignment
           (fitting scalar Exposure on ONLY the 6 neutral patches, leaving the 18
           chromatic patches strictly out-of-sample!).
        2. `calibrated_val_fixed_ev` / `naive_linear_val_fixed_ev`: strict 0-DOF
           fixed-EV prediction using nominal bracket EV relative to the training
           reference bracket.
    """
    ref_rgb, _ = cc24_reference_rec2020(illuminant)

    # Ensure zero EV leakage between train and validation splits
    for vn in val_names:
        for tn in train_names:
            if abs(bracket_evs[vn] - bracket_evs[tn]) < 1e-6:
                raise ValueError(
                    f"EV leakage detected: held-out scan {vn!r} (EV={bracket_evs[vn]}) "
                    f"shares EV with training scan {tn!r} (EV={bracket_evs[tn]})"
                )

    fold_trc_report: dict[str, Any] | None = None
    if isinstance(trc, str) and trc.strip().lower() == "auto":
        train_raw = {n: bracket_patches[n] for n in train_names}
        train_ev_map = {n: bracket_evs[n] for n in train_names}
        fold_trc_report = verify_scanner_trc(
            train_raw, train_ev_map, illuminant=illuminant, floor=floor, flare=flare,
        )
        applied_trc: str | float = fold_trc_report["recommended_trc"]
    else:
        applied_trc, _, _ = parse_trc_spec(trc)

    decoded = {
        n: apply_trc_decode(bracket_patches[n], applied_trc)
        for n in list(train_names) + list(val_names)
    }
    train_p = {n: decoded[n] for n in train_names}
    train_e = {n: bracket_evs[n] for n in train_names}

    fold_base_density = None
    if base_density is not None:
        fold_base_density = np.asarray(base_density, dtype=np.float64).reshape(3)
    elif base_raw is not None:
        b_lin = apply_trc_decode(np.asarray(base_raw, dtype=np.float64).reshape(1, 3), applied_trc)[0]
        fl_arr = np.asarray(flare, dtype=np.float64)
        fold_base_density = -np.log10(np.maximum(b_lin - fl_arr, floor))

    cal = fit_calibration(
        train_p, train_e, illuminant,
        n_knots=n_knots, W=W, floor=floor, flare=flare, black_mode=black_mode,
        base_density=fold_base_density, soft_toe_p=soft_toe_p,
    )
    naive = fit_naive_linear_namicolor(
        train_p, train_e, illuminant,
        W=W, floor=floor, flare=flare, black_mode=black_mode,
    )

    def eval_split(model: dict[str, Any], eval_names: list[str], mode: str) -> dict[str, Any]:
        per_bracket: dict[str, dict[str, Any]] = {}
        ref_ev = float(model["reference_ev"])
        for n in eval_names:
            if mode == "fixed_ev":
                ev_delta = float(bracket_evs[n]) - ref_ev
                g_exp = 2.0 ** (-ev_delta)
                pred = apply_film_model(
                    decoded[n],
                    model["density_matrix"],
                    model["hd_knots_d"],
                    model["hd_knots_h"],
                    model["color_matrix"],
                    W=W,
                    floor=floor,
                    flare=flare,
                    exposure_scale=g_exp,
                    black_mode=black_mode,
                )
            else:
                raw_pred = apply_film_model(
                    decoded[n],
                    model["density_matrix"],
                    model["hd_knots_d"],
                    model["hd_knots_h"],
                    model["color_matrix"],
                    W=W,
                    floor=floor,
                    flare=flare,
                    exposure_scale=1.0,
                    black_mode=black_mode,
                )
                # Fit scalar exposure gain on ONLY the 6 neutral patches (zero chromatic leakage)
                g_exp = fit_scalar_exposure(raw_pred, ref_rgb, illuminant, indices=NEUTRAL_INDICES)
                pred = g_exp * raw_pred
            metrics = evaluate_predictions(pred, ref_rgb, illuminant)
            metrics["exposure_ev"] = float(math.log2(g_exp))
            metrics["gain_fit_mode"] = mode
            per_bracket[n] = metrics
        return _aggregate_eval_metrics(per_bracket)

    return {
        "train_brackets": list(train_names),
        "val_brackets": list(val_names),
        "applied_trc": str(applied_trc),
        "train_trc_report": fold_trc_report,
        "black_mode": black_mode,
        "calibrated_val": eval_split(cal, val_names, "neutral_gain_aligned"),
        "naive_linear_val": eval_split(naive, val_names, "neutral_gain_aligned"),
        "calibrated_val_fixed_ev": eval_split(cal, val_names, "fixed_ev"),
        "naive_linear_val_fixed_ev": eval_split(naive, val_names, "fixed_ev"),
        "calibrated_train": eval_split(cal, train_names, "neutral_gain_aligned"),
        "naive_linear_train": eval_split(naive, train_names, "neutral_gain_aligned"),
        "train_model": cal,
    }


# ---------------------------------------------------------------------------
# ART `.arp` emission (complete Color Management + WB + Film Negative + MatrixBasis)
# ---------------------------------------------------------------------------

def _keyfile_escape(text: str) -> str:
    """GLib KeyFile string escaping (matching tools/art-mcp/art_mcp/keyfile.py)."""
    body = text.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")
    bare = body.lstrip(" ")
    return "\\s" * (len(body) - len(bare)) + bare


def _fnv1a_64_hex(data: bytes) -> str:
    """Exact 64-bit FNV-1a hex hash matching `profileContentId` in `src/engine/procparams.cc`."""
    h = 14695981039346656037
    for b in data:
        h ^= b
        h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return f"{h:x}"


def make_matrix_basis(
    *,
    color_space: int | str = 0,
    profile: str = "(none)",
    input_gamma: float = 1.0,
    source: str = "Unknown",
    content: str = "",
) -> str:
    """Build exact ART `FilmNegativeParams::makeMatrixBasis` JSON string.

    Schema (matching `src/engine/procparams.cc:2831-2849` & `art_mcp/filmnegative.py:210-239`):
      {"v":1,"color_space":"input"|"working","profile":...,"input_gamma":"<g>","source":...[,"content":...]}
    """
    cs = "input" if color_space in (0, "0", "input") else "working"
    src = str(source).strip() or "Unknown"
    if not content and profile not in ("", "(none)", "(camera)", "(cameraICC)", "(embedded)"):
        p_str = profile[5:] if profile.startswith("file:") else profile
        p_path = pathlib.Path(p_str)
        if p_path.is_file():
            content = _fnv1a_64_hex(p_path.read_bytes())
    payload: dict[str, Any] = {
        "v": 1,
        "color_space": cs,
        "profile": str(profile),
        "input_gamma": f"{float(input_gamma):.9g}",
        "source": src,
    }
    if content:
        payload["content"] = content
    return json.dumps(payload, separators=(",", ":"), allow_nan=False)


def build_arp_snippet(
    model: dict[str, Any],
    *,
    black_mode: str = "open_linear",
    color_space: int = 0,
    input_gamma: float = 1.0,
    input_profile: str = "(none)",
    working_profile: str = "Rec2020",
    source_id: str = "Unknown",
    matrix_basis: str = "",
    calibration_note: str = "",
) -> str:
    """Format a complete, ART-loadable `.arp` snippet (`[Color Management]`,
    `[White Balance]`, and `[Film Negative]`) with valid `MatrixBasis`."""
    if black_mode not in BLACK_MODES:
        raise ValueError(f"Unsupported black_mode {black_mode!r}")

    def fmt_vec(vals):
        return ";".join(f"{float(v):.17g}" for v in vals)

    def fmt_curve(ds, hs):
        flat = []
        for d, h in zip(ds, hs, strict=True):
            flat.extend([f"{float(d):.17g}", f"{float(h):.17g}"])
        return ";".join(flat)

    M_D_mat = np.asarray(model["density_matrix"], dtype=np.float64).reshape(3, 3)
    M_RGB = np.asarray(model["color_matrix"], dtype=np.float64).reshape(-1)
    hd_d = model["hd_knots_d"]
    hd_h = model["hd_knots_h"]

    is_identity_md = bool(np.allclose(M_D_mat, np.eye(3, dtype=np.float64), atol=1e-9))
    matrix_preset = "identity" if is_identity_md else "custom"
    active_basis_profile = input_profile if color_space == 0 else working_profile
    if matrix_preset == "custom" and not matrix_basis:
        matrix_basis = make_matrix_basis(
            color_space=color_space,
            profile=active_basis_profile,
            input_gamma=input_gamma,
            source=source_id,
        )

    lines = [
        "[Color Management]",
        f"InputProfile={_keyfile_escape(input_profile)}",
        f"WorkingProfile={_keyfile_escape(working_profile)}",
        "",
        "[White Balance]",
        "Enabled=true",
        "Setting=CustomMult",
        "Multipliers=1;1;1",
        "Equal=1",
        "",
        "[Film Negative]",
        "Enabled=true",
        "FilmType=negative",
        f"ColorSpace={int(color_space)}",
        f"InputGamma={float(input_gamma):.9g}",
        f"BlackMode={black_mode}",
        f"CineonReferenceWhite={float(model.get('W', DEFAULT_W)):.17g}",
        f"TransmissionFloor={float(model.get('floor', DEFAULT_FLOOR)):.17g}",
        f"Flare={fmt_vec(model.get('flare', [0.0, 0.0, 0.0]))}",
        f"MatrixPreset={matrix_preset}",
    ]
    if matrix_preset == "custom":
        lines.append(f"Matrix={fmt_vec(M_D_mat.reshape(-1))}")
        lines.append(f"MatrixBasis={_keyfile_escape(matrix_basis)}")
    lines.extend([
        f"ColorMatrix={fmt_vec(M_RGB)}",
        f"HDCurveR={fmt_curve(hd_d[0], hd_h[0])}",
        f"HDCurveG={fmt_curve(hd_d[1], hd_h[1])}",
        f"HDCurveB={fmt_curve(hd_d[2], hd_h[2])}",
        "NamiColorInputGain=0.4888",
        "NamiColorGain=0;0;0",
        "NamiColorShift=0;0;0",
        "NamiColorMasterGain=0",
        "NamiColorMasterShift=0",
        "NamiColorBlack=0;0;0",
        "NamiColorFitBase=false",
    ])
    if calibration_note:
        lines.append(f"CalibrationNote={_keyfile_escape(calibration_note)}")
    return "\n".join(lines) + "\n"


def parse_arp_film_model(arp_text: str) -> dict[str, Any]:
    """Parse `[Film Negative]` parameters back out of an `.arp` snippet for parity verification."""
    groups: dict[str, dict[str, str]] = {}
    cur: dict[str, str] | None = None
    for line in arp_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[") and s.endswith("]"):
            cur = groups.setdefault(s[1:-1], {})
            continue
        if "=" in line and cur is not None:
            k, _, v = line.partition("=")
            cur[k.strip()] = v.lstrip()

    fn = groups.get("Film Negative", {})
    if fn.get("MatrixPreset", "identity") == "custom":
        M_D = np.array([float(x) for x in fn["Matrix"].split(";")], dtype=np.float64).reshape(3, 3)
    else:
        M_D = np.eye(3, dtype=np.float64)
    M_RGB = np.array([float(x) for x in fn["ColorMatrix"].split(";")], dtype=np.float64).reshape(3, 3)

    hd_d, hd_h = [], []
    for key in ("HDCurveR", "HDCurveG", "HDCurveB"):
        vals = [float(x) for x in fn[key].split(";") if x != ""]
        hd_d.append(np.array(vals[0::2], dtype=np.float64))
        hd_h.append(np.array(vals[1::2], dtype=np.float64))

    return {
        "density_matrix": M_D,
        "color_matrix": M_RGB,
        "hd_knots_d": hd_d,
        "hd_knots_h": hd_h,
        "W": float(fn["CineonReferenceWhite"]),
        "floor": float(fn["TransmissionFloor"]),
        "flare": tuple(float(x) for x in fn["Flare"].split(";")),
        "black_mode": fn["BlackMode"],
        "input_gamma": float(fn["InputGamma"]),
        "matrix_preset": fn.get("MatrixPreset", "identity"),
        "matrix_basis": fn.get("MatrixBasis", ""),
        "color_management": groups.get("Color Management", {}),
        "white_balance": groups.get("White Balance", {}),
    }


def verify_serialized_model_parity(
    model: dict[str, Any],
    arp_text: str,
    sample_patches: dict[str, np.ndarray],
    *,
    black_mode: str = "open_linear",
    atol: float = 1e-9,
) -> float:
    """Verify the serialized `.arp` snippet reproduces the scored model predictions."""
    parsed = parse_arp_film_model(arp_text)
    if parsed["black_mode"] != black_mode:
        raise RuntimeError(
            f"Serialized BlackMode={parsed['black_mode']!r} != scored black_mode={black_mode!r}"
        )
    max_err = 0.0
    for arr in sample_patches.values():
        pred_mem = apply_film_model(
            arr,
            model["density_matrix"],
            model["hd_knots_d"],
            model["hd_knots_h"],
            model["color_matrix"],
            W=model["W"],
            floor=model["floor"],
            flare=tuple(model["flare"]),
            black_mode=black_mode,
        )
        pred_arp = apply_film_model(
            arr,
            parsed["density_matrix"],
            parsed["hd_knots_d"],
            parsed["hd_knots_h"],
            parsed["color_matrix"],
            W=parsed["W"],
            floor=parsed["floor"],
            flare=parsed["flare"],
            black_mode=parsed["black_mode"],
        )
        err = float(np.max(np.abs(pred_mem - pred_arp)))
        max_err = max(max_err, err)
    if not math.isfinite(max_err) or max_err > atol:
        raise RuntimeError(
            f"Serialized .arp snippet diverged from scored model (max_rgb_err={max_err:.3e} > {atol})"
        )
    return max_err


def _parse_corners(text: str) -> np.ndarray:
    vals = [float(v) for v in text.split(",")]
    if len(vals) != 8 or any(not math.isfinite(v) for v in vals):
        raise ValueError("--corners requires 8 finite comma-separated floats: x1,y1,x2,y2,x3,y3,x4,y4")
    return np.asarray(vals, dtype=np.float64).reshape(4, 2)


def _assign_scan_ids(raw_scans: list[tuple[pathlib.Path, float]]) -> list[tuple[str, pathlib.Path, float]]:
    """Assign unique scan IDs even when multiple scans share a basename across directories."""
    base_counts: dict[str, int] = {}
    for p, _ in raw_scans:
        base_counts[p.name] = base_counts.get(p.name, 0) + 1

    used: set[str] = set()
    out: list[tuple[str, pathlib.Path, float]] = []
    for idx, (p, ev) in enumerate(raw_scans):
        if base_counts[p.name] == 1:
            sid = p.name
        else:
            cand = f"{p.parent.name}/{p.name}" if p.parent.name else str(p)
            sid = cand if cand not in used else f"{str(p)}#{idx}"
        if sid in used:
            sid = f"{sid}#{idx}"
        used.add(sid)
        out.append((sid, p, ev))
    return out


def _group_scans_by_ev(scan_ids: list[str], evs: dict[str, float]) -> list[tuple[float, list[str]]]:
    """Group scan IDs by exposure EV (within 1e-6) so repeat captures stay in one CV fold."""
    groups: list[tuple[float, list[str]]] = []
    for sid in sorted(scan_ids, key=lambda n: (evs[n], n)):
        ev = evs[sid]
        placed = False
        for g_ev, members in groups:
            if abs(ev - g_ev) < 1e-6:
                members.append(sid)
                placed = True
                break
        if not placed:
            groups.append((ev, [sid]))
    return groups


def main(argv: list[str] | None = None) -> dict[str, Any]:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--scans", nargs="+", required=True,
        help="Bracketed ColorChecker scans as PATH:EV (e.g. CC-2.tif:-2 CC0.tif:0 CC+2.tif:+2)",
    )
    ap.add_argument(
        "--corners",
        help="4 outer grid corners on the reference bracket: x1,y1,x2,y2,x3,y3,x4,y4 "
             "(ordered: Patch 1 Dark Skin, Patch 6 Bluish Green, Patch 24 Black, Patch 19 White)",
    )
    ap.add_argument(
        "--corners-json",
        help="JSON file mapping scan path / scan ID / basename to [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]",
    )
    ap.add_argument("--ref-bracket", type=float, default=0.0, help="EV of reference bracket for --corners")
    ap.add_argument(
        "--val-brackets", default="-1,1",
        help="Comma-separated EVs held out for cross-validation (default: -1,1; use 'loo' for EV-grouped LOO)",
    )
    ap.add_argument("--illuminant", choices=["D65", "D50"], default="D65")
    ap.add_argument(
        "--trc", default="linear",
        help="Scanner TRC decode: linear, srgb, auto, gamma_1.8, gamma_2.2, or numeric gamma in [0.5, 2.8]",
    )
    ap.add_argument("--knots", type=int, default=7, help="PCHIP H&D knots per channel (default 7, range 2..32)")
    ap.add_argument("--w", type=float, default=DEFAULT_W, help=f"CineonReferenceWhite W (default {DEFAULT_W})")
    ap.add_argument("--floor", type=float, default=DEFAULT_FLOOR, help="TransmissionFloor in (0, 0.5]")
    ap.add_argument("--flare", default="0,0,0", help="Linear flare fraction r,g,b in [0, 0.5] (default 0,0,0)")
    ap.add_argument("--black-mode", choices=BLACK_MODES, default="open_linear")
    ap.add_argument(
        "--base", default=None,
        help="Optional unexposed film-base raw transmittance R,G,B in (0, 1] (decoded with --trc) "
             "to anchor a smooth soft-toe H&D tail below the darkest ColorChecker bracket",
    )
    ap.add_argument(
        "--base-density", default=None,
        help="Optional unexposed film-base linearized scan density R,G,B (>= 0, mutually exclusive with --base) "
             "for the soft-toe H&D tail",
    )
    ap.add_argument(
        "--soft-toe", nargs="?", const=SOFT_TOE_DEFAULT_P, default=None, type=float, metavar="P",
        help=f"Soft-toe sharpness P in [0.5, 20.0] (default {SOFT_TOE_DEFAULT_P} when --base/--base-density is given); "
             "requires --base or --base-density and --black-mode open_linear",
    )
    ap.add_argument(
        "--input-profile", default=None,
        help="Explicit ART InputProfile for .arp snippet (default: '(none)' for linear/power, '(cameraICC)' for srgb)",
    )
    ap.add_argument(
        "--source-id", default=None,
        help="Optional ART MatrixBasis source ID (default: extracted from reference scan EXIF Make/Model or 'Unknown')",
    )
    ap.add_argument(
        "--min-align-ncc", type=float, default=0.5,
        help="Minimum acceptable green-channel NCC for automatic cross-bracket alignment (default 0.5)",
    )
    ap.add_argument(
        "--no-align", action="store_true",
        help="Disable automatic NCC translation alignment across brackets",
    )
    ap.add_argument("--film", default="", help="Film stock label for metadata")
    ap.add_argument("--scanner", default="", help="Scanner/camera label for metadata")
    ap.add_argument("--out", help="Write reusable .filmcal.json here")
    a = ap.parse_args(argv)

    if not a.corners and not a.corners_json:
        sys.exit("provide --corners or --corners-json")

    try:
        flare_list = [float(v) for v in a.flare.split(",")]
        if len(flare_list) != 3 or any(not math.isfinite(v) or v < 0.0 or v > 0.5 for v in flare_list):
            raise ValueError("--flare must be 3 finite floats in [0, 0.5]")
        flare = (flare_list[0], flare_list[1], flare_list[2])
        if not (math.isfinite(a.w) and 1e-6 <= a.w <= 1e6):
            raise ValueError(f"--w must be finite in [1e-6, 1e6] (got {a.w!r})")
        if not (math.isfinite(a.floor) and 0.0 < a.floor <= 0.5):
            raise ValueError(f"--floor must be finite in (0, 0.5] (got {a.floor!r})")
        if not (2 <= a.knots <= 32):
            raise ValueError(f"--knots must be an integer in [2, 32] (got {a.knots!r})")
        if not (math.isfinite(a.min_align_ncc) and -1.0 <= a.min_align_ncc <= 1.0):
            raise ValueError(f"--min-align-ncc must be finite in [-1, 1] (got {a.min_align_ncc!r})")
        if not math.isfinite(a.ref_bracket):
            raise ValueError(f"--ref-bracket must be finite (got {a.ref_bracket!r})")
        if a.trc.strip().lower() != "auto":
            parse_trc_spec(a.trc, validate_art_range=True)
        if a.base is not None and a.base_density is not None:
            raise ValueError("specify --base or --base-density, not both")
        base_raw_arr: np.ndarray | None = None
        base_density_arg: np.ndarray | None = None
        if a.base is not None:
            bv = [float(v) for v in a.base.split(",")]
            if len(bv) != 3 or any(not math.isfinite(v) or v <= 0.0 or v > 1.0 for v in bv):
                raise ValueError("--base must be 3 finite floats in (0, 1] (normalized transmittance)")
            base_raw_arr = np.asarray(bv, dtype=np.float64)
        if a.base_density is not None:
            bdv = [float(v) for v in a.base_density.split(",")]
            if len(bdv) != 3 or any(not math.isfinite(v) or v < 0.0 for v in bdv):
                raise ValueError("--base-density must be 3 finite non-negative densities")
            base_density_arg = np.asarray(bdv, dtype=np.float64)
        soft_toe_p: float | None = None
        if a.soft_toe is not None:
            if base_raw_arr is None and base_density_arg is None:
                raise ValueError("--soft-toe requires --base or --base-density to anchor the film base")
            soft_toe_p = float(a.soft_toe)
        elif base_raw_arr is not None or base_density_arg is not None:
            soft_toe_p = SOFT_TOE_DEFAULT_P
        if soft_toe_p is not None:
            if not (math.isfinite(soft_toe_p) and 0.5 <= soft_toe_p <= 20.0):
                raise ValueError(f"--soft-toe sharpness P must be finite in [0.5, 20.0] (got {soft_toe_p!r})")
            if a.black_mode != "open_linear":
                raise ValueError(
                    f"--soft-toe / --base requires --black-mode open_linear (got {a.black_mode!r})"
                )
            if a.knots + SOFT_TOE_MAX_ADDED_KNOTS > 32:
                raise ValueError(
                    f"--knots {a.knots} + {SOFT_TOE_MAX_ADDED_KNOTS} soft-toe knots exceeds ART 32-knot limit"
                )
    except ValueError as exc:
        sys.exit(f"invalid parameter: {exc}")

    raw_scans: list[tuple[pathlib.Path, float]] = []
    for item in a.scans:
        if ":" not in item:
            sys.exit(f"scan spec {item!r} must be PATH:EV")
        path_part, ev_part = item.rsplit(":", 1)
        try:
            ev_val = float(ev_part)
            if not math.isfinite(ev_val):
                raise ValueError("non-finite EV")
        except ValueError:
            sys.exit(f"invalid EV in scan spec {item!r}")
        raw_scans.append((pathlib.Path(path_part), ev_val))

    scans = _assign_scan_ids(raw_scans)
    scan_paths = {sid: str(p) for sid, p, _ in scans}
    evs = {sid: ev for sid, _, ev in scans}
    ref_name = min(evs.keys(), key=lambda n: (abs(evs[n] - a.ref_bracket), n))
    ref_path = dict((sid, p) for sid, p, _ in scans)[ref_name]

    try:
        imgs = {sid: load_scan_image(p) for sid, p, _ in scans}
    except (OSError, ValueError) as exc:
        sys.exit(f"failed to load scan image: {exc}")

    per_frame_corners: dict[str, np.ndarray] = {}
    align_scores: dict[str, float] = {ref_name: 1.0}
    if a.corners_json:
        raw_c = json.loads(pathlib.Path(a.corners_json).read_text(encoding="utf-8"))
        for sid, p, _ in scans:
            c = raw_c.get(str(p)) or raw_c.get(str(p.resolve())) or raw_c.get(sid) or raw_c.get(p.name)
            if c is None:
                sys.exit(f"missing corners for {sid} ({p}) in {a.corners_json}")
            per_frame_corners[sid] = np.asarray(c, dtype=np.float64).reshape(4, 2)
    else:
        try:
            base_corners = _parse_corners(a.corners)
        except ValueError as exc:
            sys.exit(f"invalid --corners: {exc}")
        per_frame_corners[ref_name] = base_corners
        for sid in imgs:
            if sid == ref_name:
                continue
            if a.no_align:
                per_frame_corners[sid] = base_corners.copy()
                align_scores[sid] = 1.0
            else:
                dx, dy, score = align_bracket_translation(imgs[ref_name], imgs[sid], base_corners)
                if not math.isfinite(score) or score < a.min_align_ncc:
                    sys.exit(
                        f"alignment failed for {sid} vs {ref_name}: NCC={score} "
                        f"< min_align_ncc={a.min_align_ncc} (degenerate/mismatched ROI)"
                    )
                align_scores[sid] = float(score)
                per_frame_corners[sid] = base_corners + np.array([[dx, dy]], dtype=np.float64)
                print(f"align {sid} vs {ref_name}: shift=({dx:+d}, {dy:+d}) px (NCC={score:.4f})")

    raw_patches: dict[str, np.ndarray] = {}
    patch_qc: dict[str, dict[str, Any]] = {}
    try:
        for sid, img in imgs.items():
            med, std = extract_patches(img, per_frame_corners[sid])
            patch_qc[sid] = validate_bracket_patches(sid, med, std)
            raw_patches[sid] = med
    except ValueError as exc:
        sys.exit(f"bracket patch validation failed: {exc}")

    # 1. Production scanner TRC report on all brackets (CV runs its OWN leak-free check inside each fold!)
    trc_report = verify_scanner_trc(raw_patches, evs, illuminant=a.illuminant, floor=a.floor, flare=flare)
    if a.trc.strip().lower() == "auto":
        chosen_trc_label = trc_report["recommended_trc"]
    else:
        chosen_trc_label, _, _ = parse_trc_spec(a.trc, validate_art_range=True)
    _, _, input_gamma_arp = parse_trc_spec(chosen_trc_label, validate_art_range=True)
    trc_report["applied_trc"] = chosen_trc_label
    trc_report["applied_input_gamma"] = float(input_gamma_arp)
    print(
        f"Scanner TRC verification: verdict={trc_report['verdict']}, "
        f"recommended={trc_report['recommended_trc']}, applied={chosen_trc_label} "
        f"(InputGamma={input_gamma_arp:g})"
    )
    if trc_report["ambiguous"]:
        print(
            f"  WARNING: TRC comparison is ambiguous among {trc_report['ambiguous_candidates']}; "
            "specify --trc explicitly when known."
        )
    lin_cand = trc_report["candidates"]["linear"]
    print(
        f"  linear mid-scale slopes RGB={[round(v, 3) for v in lin_cand['mid_slopes_rgb']]}, "
        f"collapse RMS EV={lin_cand['collapse_rms_ev']:.4f}"
    )

    lin_patches = {n: apply_trc_decode(arr, chosen_trc_label) for n, arr in raw_patches.items()}

    # 2. Leak-free EV-grouped cross-validation (auto-TRC selected strictly inside each training fold!)
    all_ids = sorted(evs.keys(), key=lambda n: (evs[n], n))
    ev_groups = _group_scans_by_ev(all_ids, evs)
    cv_trc_arg: str | float = "auto" if a.trc.strip().lower() == "auto" else chosen_trc_label

    try:
        if a.val_brackets.strip().lower() == "loo":
            if len(ev_groups) < 2:
                sys.exit("EV-grouped leave-one-out CV requires at least 2 distinct exposure EV groups")
            folds = []
            per_bracket_cal, per_bracket_naive = {}, {}
            per_bracket_cal_fev, per_bracket_naive_fev = {}, {}
            for g_ev, val_group in ev_groups:
                tr_ids = [n for n in all_ids if n not in val_group]
                cv = cross_validate(
                    raw_patches, evs, tr_ids, val_group, a.illuminant,
                    n_knots=a.knots, W=a.w, floor=a.floor, flare=flare,
                    black_mode=a.black_mode, trc=cv_trc_arg,
                    base_raw=base_raw_arr, base_density=base_density_arg, soft_toe_p=soft_toe_p,
                )
                folds.append({
                    "val_ev": float(g_ev),
                    "val_brackets": list(val_group),
                    "fold_trc": cv["applied_trc"],
                    "calibrated_median": cv["calibrated_val"]["median"],
                    "calibrated_chromatic_median": cv["calibrated_val"]["chromatic_median"],
                    "calibrated_fixed_ev_median": cv["calibrated_val_fixed_ev"]["median"],
                    "naive_median": cv["naive_linear_val"]["median"],
                })
                for vn in val_group:
                    per_bracket_cal[vn] = cv["calibrated_val"]["per_bracket"][vn]
                    per_bracket_naive[vn] = cv["naive_linear_val"]["per_bracket"][vn]
                    per_bracket_cal_fev[vn] = cv["calibrated_val_fixed_ev"]["per_bracket"][vn]
                    per_bracket_naive_fev[vn] = cv["naive_linear_val_fixed_ev"]["per_bracket"][vn]
            val_summary: dict[str, Any] = {
                "mode": "leave_one_ev_group_out",
                "black_mode": a.black_mode,
                "gain_fit_scope": "neutral_patches_only",
                "folds": folds,
                "calibrated": _aggregate_eval_metrics(per_bracket_cal),
                "naive_linear_namicolor": _aggregate_eval_metrics(per_bracket_naive),
                "calibrated_fixed_ev": _aggregate_eval_metrics(per_bracket_cal_fev),
                "naive_linear_fixed_ev": _aggregate_eval_metrics(per_bracket_naive_fev),
            }
        else:
            val_ev_set = {float(v) for v in a.val_brackets.split(",") if v.strip()}
            val_ids = [n for n in all_ids if any(abs(evs[n] - ve) < 1e-6 for ve in val_ev_set)]
            train_ids = [n for n in all_ids if n not in val_ids]
            if not train_ids or not val_ids:
                sys.exit(f"invalid --val-brackets {a.val_brackets!r} for available EVs {list(evs.values())}")
            cv = cross_validate(
                raw_patches, evs, train_ids, val_ids, a.illuminant,
                n_knots=a.knots, W=a.w, floor=a.floor, flare=flare,
                black_mode=a.black_mode, trc=cv_trc_arg,
                base_raw=base_raw_arr, base_density=base_density_arg, soft_toe_p=soft_toe_p,
            )
            val_summary = {
                "mode": "holdout_ev_groups",
                "black_mode": a.black_mode,
                "gain_fit_scope": "neutral_patches_only",
                "train_brackets": train_ids,
                "val_brackets": val_ids,
                "fold_trc": cv["applied_trc"],
                "calibrated": cv["calibrated_val"],
                "naive_linear_namicolor": cv["naive_linear_val"],
                "calibrated_fixed_ev": cv["calibrated_val_fixed_ev"],
                "naive_linear_fixed_ev": cv["naive_linear_val_fixed_ev"],
                "calibrated_train": cv["calibrated_train"],
                "naive_linear_train": cv["naive_linear_train"],
            }

        # 3. Final production calibration fit on ALL brackets under exact selected black_mode
        final_base_density: np.ndarray | None = None
        if base_density_arg is not None:
            final_base_density = base_density_arg
        elif base_raw_arr is not None:
            b_lin = apply_trc_decode(base_raw_arr.reshape(1, 3), chosen_trc_label)[0]
            final_base_density = -np.log10(np.maximum(b_lin - np.asarray(flare, dtype=np.float64), a.floor))

        final_model = fit_calibration(
            lin_patches, evs, a.illuminant,
            n_knots=a.knots, W=a.w, floor=a.floor, flare=flare, black_mode=a.black_mode,
            base_density=final_base_density, soft_toe_p=soft_toe_p,
        )
    except (ValueError, RuntimeError) as exc:
        sys.exit(f"calibration failed: {exc}")

    # 4. Build complete ART-loadable .arp snippet with valid MatrixBasis & verify parity
    if a.input_profile is not None:
        arp_input_profile = a.input_profile
    elif chosen_trc_label == "srgb":
        arp_input_profile = "(cameraICC)"
    else:
        arp_input_profile = "(none)"

    if input_gamma_arp != 1.0 and arp_input_profile != "(none)":
        sys.exit(
            f"ART requires InputProfile=(none) when InputGamma={input_gamma_arp:g} != 1 "
            f"(got --input-profile {arp_input_profile!r})"
        )

    source_id = a.source_id.strip() if a.source_id else extract_source_id(ref_path)
    if not source_id:
        source_id = "Unknown"

    arp = build_arp_snippet(
        final_model,
        black_mode=a.black_mode,
        color_space=0,
        input_gamma=input_gamma_arp,
        input_profile=arp_input_profile,
        working_profile="Rec2020",
        source_id=source_id,
        calibration_note=f"ColorChecker {a.illuminant} calibrated ({a.film or 'film'} / {a.scanner or 'scanner'})",
    )

    try:
        parity_err = verify_serialized_model_parity(
            final_model, arp, lin_patches, black_mode=a.black_mode,
        )
    except RuntimeError as exc:
        sys.exit(f"serialized .arp verification failed: {exc}")

    cal_val = val_summary["calibrated"]
    naive_val = val_summary["naive_linear_namicolor"]
    cal_fev = val_summary["calibrated_fixed_ev"]
    print(f"\nCross-validation ({val_summary['mode']}, BlackMode={a.black_mode}) CIE dE2000 ({a.illuminant} Rec2020):")
    print(
        f"  Naive linear (neutral-gain): median={naive_val['median']:.2f}  "
        f"chr_med={naive_val['chromatic_median']:.2f}  p95={naive_val['p95']:.2f}  max={naive_val['max']:.2f}"
    )
    print(
        f"  Calibrated   (neutral-gain): median={cal_val['median']:.2f}  "
        f"chr_med={cal_val['chromatic_median']:.2f}  p95={cal_val['p95']:.2f}  max={cal_val['max']:.2f}"
    )
    print(
        f"  Calibrated   (fixed-EV 0DOF): median={cal_fev['median']:.2f}  "
        f"chr_med={cal_fev['chromatic_median']:.2f}  p95={cal_fev['p95']:.2f}  max={cal_fev['max']:.2f}"
    )

    hd_curves_json = {
        ch: [
            [float(d), float(h)]
            for d, h in zip(final_model["hd_knots_d"][i], final_model["hd_knots_h"][i], strict=True)
        ]
        for i, ch in enumerate(("R", "G", "B"))
    }
    parsed_arp = parse_arp_film_model(arp)
    output = {
        "version": 1,
        "film": a.film,
        "scanner": a.scanner,
        "source_id": source_id,
        "illuminant": a.illuminant,
        "working_space": "Rec2020",
        "input_profile": arp_input_profile,
        "input_gamma": float(input_gamma_arp),
        "W": float(a.w),
        "floor": float(a.floor),
        "flare": list(flare),
        "black_mode": a.black_mode,
        "soft_toe_p": final_model.get("soft_toe_p"),
        "base_density": final_model.get("base_density"),
        "base_density_analytical": final_model.get("base_density_analytical"),
        "scan_paths": scan_paths,
        "align_ncc": align_scores,
        "patch_qc": patch_qc,
        "scanner_trc": trc_report,
        "matrix_preset": parsed_arp["matrix_preset"],
        "matrix_basis": parsed_arp["matrix_basis"],
        "density_matrix": final_model["density_matrix"].tolist(),
        "color_matrix": final_model["color_matrix"].tolist(),
        "hd_curves": hd_curves_json,
        "serialization_parity_max_rgb_err": parity_err,
        "validation_de2000": val_summary,
        "arp_snippet": arp,
    }
    if a.out:
        out_p = pathlib.Path(a.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(output, indent=2, allow_nan=False), encoding="utf-8")
        print(f"\nWrote calibration to {out_p}")
    return output


if __name__ == "__main__":
    main()
