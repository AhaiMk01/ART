"""ART's NamiColor inversion, as src/engine/filmnegativeproc.cc computes it.

The one copy of the engine's equations the scripts work with: pooled_fit.py and
namicolor_fold.py turn a fit into its settings, calibrate_film.py fits through
it. reference.md, "NamiColor and the processing basis", describes the chain;
tests/test_integration_film_fit.py holds it against the engine itself.

A module, not a command. Needs numpy.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

DEFAULT_W = 0.9  # CineonReferenceWhite
DEFAULT_FLOOR = 1.0 / 65535.0  # TransmissionFloor
DENSITY_PIVOT = 0.7  # the digital mask turns about this density
BLACK_MODES = ("open_linear", "luminance_black", "cineon_channel")

CODES = 1023.0
BLACK_CODE, WHITE_CODE = 95.0, 685.0
CODES_PER_DECADE = 300.0
CINEON_SPAN = (WHITE_CODE - BLACK_CODE) / CODES_PER_DECADE
CINEON_B = 10.0 ** (-CINEON_SPAN)
LOG16 = math.log10(16.0)
LN10 = math.log(10.0)

# The Y row of ART's Rec2020 working space, which is D50 (src/engine/iccmatrices.h): what
# BlackMode=luminance_black weighs the channels with (doProcessNamiColor in filmnegativeproc.cc).
LUM_W_REC2020 = np.array([0.2790177, 0.6753402, 0.0456377], dtype=np.float64)
LUM_W_REC2020 = LUM_W_REC2020 / float(np.sum(LUM_W_REC2020))


# ---- density -> h, the log10 exposure relative to the reference white ----


def masked(density: np.ndarray, matrix: np.ndarray | None) -> np.ndarray:
    """Density after the digital mask (`Matrix`); channels on the last axis."""
    if matrix is None:
        return density
    return DENSITY_PIVOT + (density - DENSITY_PIVOT) @ np.asarray(matrix, dtype=np.float64).T


def line(density: Any, input_gain: float, gain: Any, shift: Any) -> Any:
    """`q`, the Cineon code over 1023, of a negative's density on the straight line of
    `NamiColorInputGain`, `NamiColorGain` and the whole shift (master and channel)."""
    return (1.0 + input_gain * (density - LOG16) + shift) / (1.0 - gain)


def exposure(q: Any) -> Any:
    """`h` of a code."""
    return (CODES * q - WHITE_CODE) / CODES_PER_DECADE


def pchip_slopes(xs: Any, ys: Any) -> np.ndarray:
    """Knot derivatives of an `HDCurve`: Fritsch-Carlson, with three-point endpoints."""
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

    def end(h0, h1, d0, d1):
        d = ((2.0 * h0 + h1) * d0 - h0 * d1) / (h0 + h1)
        if d * d0 <= 0.0:
            return 0.0
        if d0 * d1 < 0.0 and abs(d) > 3.0 * abs(d0):
            return 3.0 * d0
        return d

    d = np.zeros(m, dtype=np.float64)
    for k in range(1, m - 1):
        if delta[k - 1] * delta[k] > 0.0:
            w1 = 2.0 * h[k] + h[k - 1]
            w2 = h[k] + 2.0 * h[k - 1]
            d[k] = (w1 + w2) / (w1 / delta[k - 1] + w2 / delta[k])
    d[0] = end(h[0], h[1], delta[0], delta[1])
    d[-1] = end(h[-1], h[-2], delta[-1], delta[-2])
    return d


def pchip_eval(xs: Any, ys: Any, xq: Any) -> Any:
    """An `HDCurve` at density ``xq``, extended by its end slopes."""
    xs = np.asarray(xs, dtype=np.float64)
    ys = np.asarray(ys, dtype=np.float64)
    xq_arr = np.asarray(xq, dtype=np.float64)
    scalar = xq_arr.ndim == 0
    x_flat = xq_arr.reshape(-1)
    d = pchip_slopes(xs, ys)
    h = np.diff(xs)
    out = np.empty_like(x_flat, dtype=np.float64)
    lo = x_flat <= xs[0]
    hi = x_flat >= xs[-1]
    mid = ~(lo | hi)
    if np.any(lo):
        out[lo] = ys[0] + d[0] * (x_flat[lo] - xs[0])
    if np.any(hi):
        out[hi] = ys[-1] + d[-1] * (x_flat[hi] - xs[-1])
    if np.any(mid):
        xm = x_flat[mid]
        idx = np.clip(np.searchsorted(xs, xm, side="right") - 1, 0, len(xs) - 2)
        h_i = h[idx]
        t = (xm - xs[idx]) / h_i
        t2 = t * t
        t3 = t2 * t
        out[mid] = (
            (2.0 * t3 - 3.0 * t2 + 1.0) * ys[idx]
            + (t3 - 2.0 * t2 + t) * h_i * d[idx]
            + (-2.0 * t3 + 3.0 * t2) * ys[idx + 1]
            + (t3 - t2) * h_i * d[idx + 1]
        )
    return float(out[0]) if scalar else out.reshape(xq_arr.shape)


# ---- h -> linear light ----


def black_level(w: float) -> float:
    """`c0`, the light code 95 stands for before it is taken off."""
    return float(w) * CINEON_B / (1.0 - CINEON_B)


def lifted(h: Any, w: float) -> tuple[np.ndarray, np.ndarray, Any]:
    """Light with the black level still in it, the same over the black level less 1 (exact near black),
    and its luminance less the black level."""
    c0 = black_level(w)
    over = np.expm1((np.asarray(h, dtype=np.float64) + CINEON_SPAN) * LN10)
    return c0 * (1.0 + over), over, c0 * (over @ LUM_W_REC2020)


def film_light(h: Any, black_mode: str, w: float) -> np.ndarray:
    """Linear light of `h` under a `BlackMode`; channels on the last axis."""
    if black_mode not in BLACK_MODES:
        raise ValueError(f"Unsupported black_mode {black_mode!r}; expected one of {BLACK_MODES}")
    if black_mode == "open_linear":
        return float(w) * np.power(10.0, np.asarray(h, dtype=np.float64))
    with_black, over, y = lifted(h, w)
    if black_mode == "cineon_channel":
        return black_level(w) * over
    y_lifted = black_level(w) + y
    shown = (y > 0.0) & (y_lifted > 0.0)
    scale = np.where(shown, y / np.where(y_lifted > 0.0, y_lifted, 1.0), 0.0)
    return scale[..., None] * with_black


# ---- the soft toe the scripts put into an HDCurve ----

SOFT_TOE_DEFAULT_P = 2.5
SOFT_TOE_P_RANGE = (0.5, 20.0)
SOFT_TOE_MAX_SLOPE_DEX_PER_D = 12.0  # <= ~0.40 EV per 0.01 D sub-base grain extrapolation cap


def soft_toe_log10(h_raw: Any, h_base: float, p: float) -> np.ndarray:
    """A line `h_raw` run smoothly into no light at the film base's `h_base`:

        E_soft = (10^(p * h_raw) - 10^(p * h_base))^(1/p)
        h_soft = h_raw + log(-expm1(-p * ln(10) * (h_raw - h_base))) / (p * ln(10))

    Far above the base it is the line itself.
    """
    p_val = float(p)
    if not (math.isfinite(p_val) and SOFT_TOE_P_RANGE[0] <= p_val <= SOFT_TOE_P_RANGE[1]):
        raise ValueError(f"soft-toe sharpness p must be finite in [0.5, 20.0] (got {p!r})")
    h_arr = np.asarray(h_raw, dtype=np.float64)
    dh = h_arr - float(h_base)
    if np.any(dh <= 0.0):
        raise ValueError("soft_toe_log10 requires h_raw > h_base")
    x = p_val * LN10 * dh
    neg_expm1 = np.where(x >= 37.0, 1.0, -np.expm1(-x))
    return h_arr + np.log(np.maximum(neg_expm1, 1e-300)) / (p_val * LN10)


def cap_first_slope(ds: np.ndarray, hs: np.ndarray) -> None:
    """Raise the first knot of a curve, in place, until the curve below it, which goes on at the first
    knot's slope, is no steeper than ``SOFT_TOE_MAX_SLOPE_DEX_PER_D``."""
    if len(ds) < 3 or float(pchip_slopes(ds, hs)[0]) <= SOFT_TOE_MAX_SLOPE_DEX_PER_D:
        return
    h0, h1 = ds[1] - ds[0], ds[2] - ds[1]
    delta0, delta1 = (hs[1] - hs[0]) / h0, (hs[2] - hs[1]) / h1
    delta0_cap = (SOFT_TOE_MAX_SLOPE_DEX_PER_D * (h0 + h1) + h0 * delta1) / (2.0 * h0 + h1)
    hs[0] = hs[1] - max(1e-3, min(delta0, delta0_cap)) * h0
