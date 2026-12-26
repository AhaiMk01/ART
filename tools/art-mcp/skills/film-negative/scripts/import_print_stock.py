#!/usr/bin/env python3
"""Import, calibrate, and validate ART Stage 3 Print Projection stock profiles.

Implements the normative `art.print-stock` v1 JSON format, forward PCHIP print
sensitometry, Pool-Adjacent-Violators (PAV) monotonicity repair, 380..780 nm
trapezoidal spectral integration with Bradford chromatic adaptation, bounded
Gauss-Newton `grayLogH` neutral calibration, and importers for:

  - andreavolpato/spektrafilm profiles (`--from-spektrafilm`)
  - DiVERE curve + colorspace configs (`--from-divere-curve`, `--from-divere-cs`)
  - Strict Section 7 validator & optical verification (`--validate`)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

# ---------------------------------------------------------------------------
# Constants (Section 2, 3, 7 of ART Print Projection specification)
# ---------------------------------------------------------------------------

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_NESTING = 12
MAX_STR_BYTES = 4096
ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")
WAVELENGTH_COUNT = 401
WAVELENGTHS_NM = np.arange(380, 781, dtype=np.float64)

TRAPEZOID_WEIGHTS = np.ones(WAVELENGTH_COUNT, dtype=np.float64)
TRAPEZOID_WEIGHTS[0] = 0.5
TRAPEZOID_WEIGHTS[-1] = 0.5

# Standard ICC D50 PCS white point (Y = 1), matching C++ PCS_D50 in ipprintprojection.cc
PCS_D50_WHITE = np.array([0.96422, 1.0, 0.82521], dtype=np.float64)

# LUT interpolation verification gate thresholds (Section 3.3 / Section 9)
LUT_GATE_MAX_ABS_DY = 0.002
LUT_GATE_P99_DE00 = 0.1
LUT_GATE_MAX_DE00 = 1.0
LUT_GATE_DEFAULT_RANDOM_SAMPLES = 100_000
LUT_GATE_DEFAULT_SEED = 42
DIVERE_DEFAULT_MAX_RESIDUAL_D = 0.005

# Bradford chromatic adaptation matrix (ICC.1:2022)
BRADFORD_H = np.array(
    [
        [0.8951, 0.2664, -0.1614],
        [-0.7502, 1.7135, 0.0367],
        [0.0389, -0.0685, 1.0296],
    ],
    dtype=np.float64,
)
BRADFORD_H_INV = np.linalg.inv(BRADFORD_H)

# Scene black regularizer & gray reference (Section 2.2)
SCENE_REG_R = 2.0**-16
SCENE_GRAY = 0.18
DIVERE_L = math.log10(65536.0)

DEFAULT_SPEKTRAFILM_COMMIT = "3bb2c2d2801ff68b92019cf1dbcbb133d60832bc"

# Canonical built-in stock IDs and metadata overrides for known spektrafilm stocks
KNOWN_SPEKTRAFILM_MAP: dict[str, dict[str, str]] = {
    "kodak_2383": {
        "id": "kodak_2383_v1",
        "name": "Kodak Vision 2383 (Derived)",
        "process": "ECP-2 motion-picture color print film",
    },
    "kodak_2393": {
        "id": "kodak_2393_v1",
        "name": "Kodak Vision Premier 2393 (Derived)",
        "process": "ECP-2 motion-picture color print film",
    },
    "kodak_endura_premier": {
        "id": "kodak_endura_premier_v1",
        "name": "Kodak Professional Endura Premier (Derived)",
        "process": "RA-4 photographic reflection paper",
    },
    "fujifilm_crystal_archive_typeii": {
        "id": "fuji_crystal_archive_typeii_v1",
        "name": "Fujicolor Crystal Archive Type II (Derived)",
        "process": "RA-4 photographic reflection paper",
    },
    "kodak_portra_endura": {
        "id": "kodak_portra_endura_v1",
        "name": "Kodak Professional Portra Endura (Derived)",
        "process": "RA-4 photographic reflection paper",
    },
    "kodak_supra_endura": {
        "id": "kodak_supra_endura_v1",
        "name": "Kodak Professional Supra Endura (Derived)",
        "process": "RA-4 photographic reflection paper",
    },
    "kodak_ultra_endura": {
        "id": "kodak_ultra_endura_v1",
        "name": "Kodak Professional Ultra Endura (Derived)",
        "process": "RA-4 photographic reflection paper",
    },
    "kodak_ektacolor_edge": {
        "id": "kodak_ektacolor_edge_v1",
        "name": "Kodak Ektacolor Edge (Derived)",
        "process": "RA-4 photographic reflection paper",
    },
}


# ---------------------------------------------------------------------------
# Strict JSON parsing helpers (reject duplicates, NaN/Inf, deep nesting)
# ---------------------------------------------------------------------------


def _reject_constant(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant forbidden: {val!r}")


def _has_control_char(s: str) -> int | None:
    """Return code point of first forbidden control char (C0/NUL, DEL, C1), or None."""
    for ch in s:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F:
            return code
    return None


def _no_duplicate_keys_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        ctrl = _has_control_char(k)
        if ctrl is not None:
            raise ValueError(f"JSON object key contains forbidden control character U+{ctrl:04X}")
        if k in out:
            raise ValueError(f"Duplicate JSON object key: {k!r}")
        out[k] = v
    return out


def _check_nesting(obj: Any, depth: int = 0) -> None:
    if depth > MAX_NESTING:
        raise ValueError(f"JSON nesting exceeds maximum depth {MAX_NESTING}")
    if isinstance(obj, dict):
        for v in obj.values():
            _check_nesting(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _check_nesting(v, depth + 1)


def load_strict_json_bytes(raw: bytes) -> tuple[Any, str]:
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError(f"File size {len(raw)} bytes exceeds 4 MiB limit")
    if b"\x00" in raw:
        raise ValueError("Raw NUL byte (U+0000) forbidden in JSON payload")
    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Invalid UTF-8 encoding: {exc}") from exc
    data = json.loads(
        text,
        parse_constant=_reject_constant,
        object_pairs_hook=_no_duplicate_keys_hook,
    )
    _check_nesting(data)
    return data, sha256


def read_source_bytes(path_or_url: str) -> bytes:
    if path_or_url.startswith(("http://", "https://")):
        req = urllib.request.Request(
            path_or_url, headers={"User-Agent": "ART-import-print-stock/1.0"}
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()
    return Path(path_or_url).read_bytes()


def find_default_standards_path() -> Path | None:
    here = Path(__file__).resolve()
    candidates: list[Path] = []
    # Repo layout: <repo>/tools/art-mcp/skills/film-negative/scripts/import_print_stock.py
    if len(here.parents) > 5:
        candidates.append(here.parents[5] / "data" / "print_stocks" / "spectral_standards.json")
    # Walk ancestors as a repo-root / installed-package fallback
    for parent in here.parents:
        candidates.append(parent / "data" / "print_stocks" / "spectral_standards.json")
        candidates.append(parent / "print_stocks" / "spectral_standards.json")
    candidates.append(Path.cwd() / "data" / "print_stocks" / "spectral_standards.json")
    seen: set[Path] = set()
    for p in candidates:
        if p in seen:
            continue
        seen.add(p)
        if p.is_file():
            return p
    return None


def load_spectral_standards(path: Path | str | None = None) -> dict[str, Any]:
    resolved = Path(path) if path is not None else find_default_standards_path()
    if resolved is None or not resolved.is_file():
        raise FileNotFoundError(
            "Could not locate spectral_standards.json; pass --standards <path>."
        )
    data = json.loads(resolved.read_text(encoding="utf-8"))
    cmf = np.column_stack(
        [
            np.asarray(data["cie_1931_2deg"]["x"], dtype=np.float64),
            np.asarray(data["cie_1931_2deg"]["y"], dtype=np.float64),
            np.asarray(data["cie_1931_2deg"]["z"], dtype=np.float64),
        ]
    )
    illuminants = {
        k: np.asarray(v, dtype=np.float64) for k, v in data["illuminants"].items()
    }
    return {
        "path": str(resolved),
        "wavelengths_nm": np.asarray(data["wavelengths_nm"], dtype=np.float64),
        "cmf": cmf,
        "illuminants": illuminants,
    }


# ---------------------------------------------------------------------------
# PCHIP forward sensitometry & PAV isotonic regression (Section 2.3)
# ---------------------------------------------------------------------------


def pav_isotonic_nondecreasing(
    y: np.ndarray, weights: np.ndarray | None = None
) -> tuple[np.ndarray, float, int]:
    """Pool-Adjacent-Violators isotonic regression (nondecreasing).

    Returns (repaired_y, max_abs_delta, num_negative_steps_before).
    """
    y_arr = np.asarray(y, dtype=np.float64)
    n = y_arr.size
    if n <= 1:
        return y_arr.copy(), 0.0, 0
    neg_steps = int(np.sum(np.diff(y_arr) < 0.0))
    w_arr = (
        np.ones(n, dtype=np.float64)
        if weights is None
        else np.asarray(weights, dtype=np.float64)
    )
    # Stack of blocks: [start, end_exclusive, weighted_sum, weight_sum]
    blocks: list[list[float]] = []
    for i in range(n):
        blocks.append([float(i), float(i + 1), float(w_arr[i] * y_arr[i]), float(w_arr[i])])
        while len(blocks) >= 2:
            prev = blocks[-2]
            curr = blocks[-1]
            if prev[2] / prev[3] > curr[2] / curr[3]:
                prev[1] = curr[1]
                prev[2] += curr[2]
                prev[3] += curr[3]
                blocks.pop()
            else:
                break
    out = np.empty(n, dtype=np.float64)
    for start, end, wy, ww in blocks:
        out[int(start) : int(end)] = wy / ww
    # Enforce exact nondecreasing monotonicity against floating-point rounding
    out = np.maximum.accumulate(out)
    max_delta = float(np.max(np.abs(out - y_arr)))
    return out, max_delta, neg_steps


class PchipCurve:
    """Section 2.3 forward monotone PCHIP with C1 zero-derivative flat tails."""

    def __init__(self, knots: list[list[float]] | np.ndarray) -> None:
        arr = np.asarray(knots, dtype=np.float64)
        if arr.ndim != 2 or arr.shape[1] != 2 or arr.shape[0] < 2:
            raise ValueError("Knots must be shape (m, 2) with m >= 2")
        self.h = arr[:, 0].copy()
        self.D = arr[:, 1].copy()
        self.d = np.diff(self.h)
        if np.any(self.d <= 0.0):
            raise ValueError("Knot h values must be strictly increasing")
        self.s = np.diff(self.D) / self.d
        m = np.zeros_like(self.h)
        # Interior slopes (endpoints remain 0 for C1 flat tails, including m==2)
        for i in range(1, len(self.h) - 1):
            s_prev = self.s[i - 1]
            s_next = self.s[i]
            if s_prev <= 0.0 or s_next <= 0.0:
                m[i] = 0.0
            else:
                w1 = 2.0 * self.d[i] + self.d[i - 1]
                w2 = self.d[i] + 2.0 * self.d[i - 1]
                m[i] = (w1 + w2) / (w1 / s_prev + w2 / s_next)
        self.m = m
        self.d_min = float(self.D[0])
        self.d_max = float(self.D[-1])
        self.delta_d = self.d_max - self.d_min

    def eval_density(self, h_val: float) -> float:
        if h_val <= self.h[0]:
            return self.d_min
        if h_val >= self.h[-1]:
            return self.d_max
        idx = int(np.searchsorted(self.h, h_val, side="right")) - 1
        idx = max(0, min(idx, len(self.h) - 2))
        di = self.d[idx]
        t = (h_val - self.h[idx]) / di
        t2 = t * t
        t3 = t2 * t
        val = (
            (2.0 * t3 - 3.0 * t2 + 1.0) * self.D[idx]
            + (t3 - 2.0 * t2 + t) * di * self.m[idx]
            + (-2.0 * t3 + 3.0 * t2) * self.D[idx + 1]
            + (t3 - t2) * di * self.m[idx + 1]
        )
        # Clamp floating-point rounding to neighboring knot densities
        lo = min(self.D[idx], self.D[idx + 1])
        hi = max(self.D[idx], self.D[idx + 1])
        return float(min(max(val, lo), hi))

    def eval_normalized(self, h_val: float) -> float:
        d_val = self.eval_density(h_val)
        n_val = (d_val - self.d_min) / self.delta_d
        return float(min(max(n_val, 0.0), 1.0))


# ---------------------------------------------------------------------------
# Optical forward models (Section 2.2, 3.1, 3.2)
# ---------------------------------------------------------------------------


def bradford_cat_matrix(src_white: np.ndarray, dst_white: np.ndarray) -> np.ndarray:
    if not np.all(np.isfinite(src_white)) or not np.all(np.isfinite(dst_white)):
        raise ValueError(
            f"Non-finite white point for Bradford CAT: src={src_white.tolist()}, dst={dst_white.tolist()}"
        )
    src_lms = BRADFORD_H @ src_white
    dst_lms = BRADFORD_H @ dst_white
    if (
        not np.all(np.isfinite(src_lms))
        or not np.all(np.isfinite(dst_lms))
        or np.any(src_lms <= 0.0)
        or np.any(dst_lms <= 0.0)
    ):
        raise ValueError(
            f"Non-positive or non-finite Bradford cone response: src={src_lms.tolist()}, dst={dst_lms.tolist()}"
        )
    scale = dst_lms / src_lms
    cat = BRADFORD_H_INV @ np.diag(scale) @ BRADFORD_H
    if not np.all(np.isfinite(cat)):
        raise ValueError("Non-finite Bradford CAT matrix")
    return cat


def primaries_rgb_to_xyz_matrix(
    xy: list[list[float]], white_xy: list[float]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    cols = []
    for x, y in xy:
        cols.append([x / y, 1.0, (1.0 - x - y) / y])
    c_mat = np.column_stack(cols).astype(np.float64)
    wx, wy = white_xy
    w_vec = np.array([wx / wy, 1.0, (1.0 - wx - wy) / wy], dtype=np.float64)
    weights = np.linalg.solve(c_mat, w_vec)
    m_mat = c_mat @ np.diag(weights)
    return c_mat, w_vec, m_mat


class PrintOpticalModel:
    """Exact binary64 reference evaluator for an `art.print-stock` v1 profile."""

    def __init__(
        self,
        stock: dict[str, Any],
        standards: dict[str, Any] | None = None,
        view: str | None = None,
    ) -> None:
        self.stock = stock
        self.curves = [PchipCurve(c["knots"]) for c in stock["curves"]]
        coupling = stock["coupling"]
        self.B = np.asarray(coupling["sceneMatrix"], dtype=np.float64)
        self.B = self.B / np.sum(self.B, axis=1, keepdims=True)
        self.beta = np.asarray(coupling["beta"], dtype=np.float64)
        self.K = np.asarray(coupling["layerMix"], dtype=np.float64)
        self.K = self.K / np.sum(self.K, axis=1, keepdims=True)
        self.gray_log_h = np.asarray(coupling["grayLogH"], dtype=np.float64)
        self.flash_ratio = np.asarray(coupling["flashRatio"], dtype=np.float64)

        model = stock["model"]
        self.model_type = model["type"]
        self.view = view or stock["viewing"]["default"]
        if self.view not in stock["viewing"]["allowed"]:
            raise ValueError(
                f"View {self.view!r} not in allowed views {stock['viewing']['allowed']!r}"
            )

        if self.model_type == "primaries":
            _, w_vec, m_mat = primaries_rgb_to_xyz_matrix(model["xy"], model["white"])
            self.primaries_M = m_mat
            self.cat = bradford_cat_matrix(w_vec, PCS_D50_WHITE)
            self.media_white = w_vec
            self.delta_d_curves = np.array([c.delta_d for c in self.curves], dtype=np.float64)
        else:
            if standards is None:
                raise ValueError("spectral_standards.json required for spectral models")
            self.cmf = standards["cmf"]
            if self.view == "embedded":
                self.spd = np.asarray(stock["viewing"]["spd"], dtype=np.float64)
            else:
                self.spd = standards["illuminants"][self.view]
            self.w_spd_cmf = (TRAPEZOID_WEIGHTS * self.spd)[:, None] * self.cmf

            if self.model_type == "transmission":
                self.base_d = np.asarray(model["baseD"], dtype=np.float64)
                self.delta_d = np.asarray(model["deltaD"], dtype=np.float64)
            elif self.model_type == "reflection":
                self.base_r = np.asarray(model["baseR"], dtype=np.float64)
                self.delta_d = np.asarray(model["deltaD"], dtype=np.float64)
            elif self.model_type == "km":
                self.K0 = np.asarray(model["K0"], dtype=np.float64)
                self.S0 = np.asarray(model["S0"], dtype=np.float64)
                self.Km = np.asarray(model["K"], dtype=np.float64)
                self.Sm = np.asarray(model["S"], dtype=np.float64)
                self.k1 = float(model["k1"])
                self.k2 = float(model["k2"])
                self.eta = 1.0 if model["specularIncluded"] else 0.0
            else:
                raise ValueError(f"Unsupported model type: {self.model_type!r}")

            j0 = self._spectral_J(np.zeros(3, dtype=np.float64))
            if not np.isfinite(j0).all() or j0[1] <= 0.0:
                raise ValueError(f"Invalid media reference white J(0)={j0.tolist()}")
            self.j0_y = float(j0[1])
            self.media_white = j0 / self.j0_y
            if not np.isfinite(self.media_white).all() or self.media_white[1] <= 0.0:
                raise ValueError(f"Invalid normalized media white {self.media_white.tolist()}")
            self.cat = bradford_cat_matrix(self.media_white, PCS_D50_WHITE)
            # Precompute combined wavelength weights -> D50 PCS XYZ: (401, 3)
            self.eff_c = (self.w_spd_cmf / self.j0_y) @ self.cat.T
            if self.model_type == "transmission":
                self.eff_c_base = np.power(10.0, -self.base_d)[:, None] * self.eff_c
            elif self.model_type == "reflection":
                self.eff_c_base = self.base_r[:, None] * self.eff_c
            else:
                self.eff_c_base = self.eff_c

    def _spectral_Q(self, n: np.ndarray) -> np.ndarray:
        if self.model_type == "transmission":
            d_spec = self.base_d + n[0] * self.delta_d[0] + n[1] * self.delta_d[1] + n[2] * self.delta_d[2]
            return np.power(10.0, -d_spec)
        if self.model_type == "reflection":
            d_spec = n[0] * self.delta_d[0] + n[1] * self.delta_d[1] + n[2] * self.delta_d[2]
            return self.base_r * np.power(10.0, -d_spec)
        # Kubelka-Munk + Saunderson
        K_tot = self.K0 + n[0] * self.Km[0] + n[1] * self.Km[1] + n[2] * self.Km[2]
        S_tot = self.S0 + n[0] * self.Sm[0] + n[1] * self.Sm[1] + n[2] * self.Sm[2]
        a = K_tot / S_tot
        r_inf = 1.0 / (1.0 + a + np.sqrt(np.maximum(0.0, a * a + 2.0 * a)))
        return self.eta * self.k1 + (1.0 - self.k1) * (1.0 - self.k2) * r_inf / (
            1.0 - self.k2 * r_inf
        )

    def _spectral_J(self, n: np.ndarray) -> np.ndarray:
        q = self._spectral_Q(n)
        return np.sum(q[:, None] * self.w_spd_cmf, axis=0)

    def eval_xyz_from_n(self, n: np.ndarray, viewing_flare: float = 0.0) -> np.ndarray:
        n_c = np.clip(np.asarray(n, dtype=np.float64), 0.0, 1.0)
        if self.model_type == "primaries":
            t = np.power(10.0, -n_c * self.delta_d_curves)
            u = self.cat @ (self.primaries_M @ t)
        else:
            j = self._spectral_J(n_c)
            u = self.cat @ (j / self.j0_y)
        if viewing_flare > 0.0:
            return (u + viewing_flare * PCS_D50_WHITE) / (1.0 + viewing_flare)
        return u

    def eval_xyz_from_h(self, h: np.ndarray, viewing_flare: float = 0.0) -> np.ndarray:
        n = np.array([self.curves[c].eval_normalized(float(h[c])) for c in range(3)], dtype=np.float64)
        return self.eval_xyz_from_n(n, viewing_flare=viewing_flare)

    def eval_xyz_from_rec2020(
        self,
        x_rec2020: np.ndarray,
        print_exposure_ev: float = 0.0,
        lights_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0),
        preflash: float = 0.0,
        print_gamma: float = 1.0,
        viewing_flare: float = 0.0,
    ) -> np.ndarray:
        u = np.maximum(0.0, self.B @ np.asarray(x_rec2020, dtype=np.float64))
        # Accurate near gray via log1p
        z = np.log1p((u / SCENE_GRAY - 1.0) / (1.0 + SCENE_REG_R)) / math.log(10.0)
        lights = np.asarray(lights_rgb, dtype=np.float64)
        a = -print_gamma * self.beta * z + 0.025 * lights
        log10_2 = math.log10(2.0)
        h = np.empty(3, dtype=np.float64)
        for i in range(3):
            terms: list[float] = []
            for j in range(3):
                if self.K[i, j] > 0.0:
                    terms.append(print_exposure_ev * log10_2 + math.log10(self.K[i, j]) + a[j])
            fq = preflash * self.flash_ratio[i]
            if fq > 0.0:
                terms.append(math.log10(fq))
            m_term = max(terms)
            log_r = m_term + math.log10(sum(10.0 ** (t - m_term) for t in terms))
            h[i] = self.gray_log_h[i] + log_r
        return self.eval_xyz_from_h(h, viewing_flare=viewing_flare)

    def eval_n_from_rec2020_batch(
        self,
        x_rec2020: np.ndarray,
        print_exposure_ev: float = 0.0,
        lights_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0),
        preflash: float = 0.0,
        print_gamma: float = 1.0,
    ) -> np.ndarray:
        """Vectorized Section 2.2 + PCHIP mapping from Rec2020 scene RGB to n in [0, 1]^3."""
        x_arr = np.asarray(x_rec2020, dtype=np.float64)
        u = np.maximum(0.0, x_arr @ self.B.T)
        z = np.log1p((u / SCENE_GRAY - 1.0) / (1.0 + SCENE_REG_R)) / math.log(10.0)
        lights = np.asarray(lights_rgb, dtype=np.float64)
        a = -print_gamma * self.beta[None, :] * z + 0.025 * lights[None, :]
        log10_2 = math.log10(2.0)
        m_pts = x_arr.shape[0]
        h = np.empty((m_pts, 3), dtype=np.float64)
        for i in range(3):
            terms: list[np.ndarray] = []
            for j in range(3):
                if self.K[i, j] > 0.0:
                    terms.append(
                        print_exposure_ev * log10_2 + math.log10(self.K[i, j]) + a[:, j]
                    )
            fq = preflash * self.flash_ratio[i]
            if fq > 0.0:
                terms.append(np.full(m_pts, math.log10(fq), dtype=np.float64))
            stacked = np.stack(terms, axis=0)
            m_term = np.max(stacked, axis=0)
            log_r = m_term + np.log10(np.sum(np.power(10.0, stacked - m_term[None, :]), axis=0))
            h[:, i] = self.gray_log_h[i] + log_r
        n_out = np.empty((m_pts, 3), dtype=np.float64)
        for c in range(3):
            curve = self.curves[c]
            n_out[:, c] = [curve.eval_normalized(float(hv)) for hv in h[:, c]]
        return n_out

    def eval_xyz_from_n_batch(
        self,
        n_arr: np.ndarray,
        viewing_flare: float = 0.0,
        chunk_size: int = 8192,
    ) -> np.ndarray:
        """Exact binary64 direct evaluation for an (M, 3) array of normalized densities."""
        n_c = np.clip(np.asarray(n_arr, dtype=np.float64), 0.0, 1.0)
        m_pts = n_c.shape[0]
        if self.model_type == "primaries":
            t = np.power(10.0, -n_c * self.delta_d_curves[None, :])
            u = (t @ self.primaries_M.T) @ self.cat.T
        else:
            u = np.empty((m_pts, 3), dtype=np.float64)
            for start in range(0, m_pts, chunk_size):
                end = min(start + chunk_size, m_pts)
                nc = n_c[start:end]
                if self.model_type in ("transmission", "reflection"):
                    d_spec = nc @ self.delta_d
                    q = np.power(10.0, -d_spec)
                    u[start:end] = q @ self.eff_c_base
                else:
                    K_tot = self.K0[None, :] + nc @ self.Km
                    S_tot = self.S0[None, :] + nc @ self.Sm
                    a = K_tot / S_tot
                    r_inf = 1.0 / (1.0 + a + np.sqrt(np.maximum(0.0, a * a + 2.0 * a)))
                    q = self.eta * self.k1 + (1.0 - self.k1) * (1.0 - self.k2) * r_inf / (
                        1.0 - self.k2 * r_inf
                    )
                    u[start:end] = q @ self.eff_c
        if viewing_flare > 0.0:
            return (u + viewing_flare * PCS_D50_WHITE[None, :]) / (1.0 + viewing_flare)
        return u

    def eval_tetra_lut_from_n_batch(
        self,
        n_arr: np.ndarray,
        grid_size: int,
        viewing_flare: float = 0.0,
    ) -> np.ndarray:
        """Exact Section 3.3 tetrahedral LUT lookup matching C++ PrintLUT3D::evalTetra.

        Evaluates only the unique LUT vertices touched by n_arr in binary64,
        quantizes each node to float32 (matching runtime float storage), and
        blends the four tetrahedral vertices using fixed RGB tie order.
        """
        n_c = np.clip(np.asarray(n_arr, dtype=np.float64), 0.0, 1.0)
        s = grid_size - 1
        p = n_c * s
        i = np.minimum(np.floor(p).astype(np.int64), s - 1)
        f = p - i

        f0, f1, f2 = f[:, 0], f[:, 1], f[:, 2]
        m_pts = n_c.shape[0]
        fa = np.empty(m_pts, dtype=np.float64)
        fb = np.empty(m_pts, dtype=np.float64)
        fc = np.empty(m_pts, dtype=np.float64)
        e_a = np.zeros((m_pts, 3), dtype=np.int64)
        e_b = np.zeros((m_pts, 3), dtype=np.int64)
        e_c = np.zeros((m_pts, 3), dtype=np.int64)

        # Six tetrahedral cases with exact fixed RGB tie order matching ipprintprojection.cc
        c0 = (f0 >= f1) & (f1 >= f2)
        c1 = (f0 >= f1) & (~(f1 >= f2)) & (f0 >= f2)
        c2 = (f0 >= f1) & (~(f1 >= f2)) & (~(f0 >= f2))
        c3 = (~(f0 >= f1)) & (f0 >= f2)
        c4 = (~(f0 >= f1)) & (~(f0 >= f2)) & (f1 >= f2)
        c5 = (~(f0 >= f1)) & (~(f0 >= f2)) & (~(f1 >= f2))

        for mask, (a_idx, b_idx, c_idx) in (
            (c0, (0, 1, 2)),
            (c1, (0, 2, 1)),
            (c2, (2, 0, 1)),
            (c3, (1, 0, 2)),
            (c4, (1, 2, 0)),
            (c5, (2, 1, 0)),
        ):
            if np.any(mask):
                fa[mask] = f[mask, a_idx]
                fb[mask] = f[mask, b_idx]
                fc[mask] = f[mask, c_idx]
                e_a[mask, a_idx] = 1
                e_b[mask, b_idx] = 1
                e_c[mask, c_idx] = 1

        v0 = i
        v1 = v0 + e_a
        v2 = v1 + e_b
        v3 = v2 + e_c

        # Flatten vertex coordinates to integer keys in [0, G^3)
        g2 = grid_size * grid_size
        k0 = v0[:, 0] * g2 + v0[:, 1] * grid_size + v0[:, 2]
        k1 = v1[:, 0] * g2 + v1[:, 1] * grid_size + v1[:, 2]
        k2 = v2[:, 0] * g2 + v2[:, 1] * grid_size + v2[:, 2]
        k3 = v3[:, 0] * g2 + v3[:, 1] * grid_size + v3[:, 2]

        all_keys = np.concatenate([k0, k1, k2, k3])
        uniq_keys, inv = np.unique(all_keys, return_inverse=True)
        u0 = uniq_keys // g2
        rem = uniq_keys - u0 * g2
        u1 = rem // grid_size
        u2 = rem - u1 * grid_size
        uniq_n = np.column_stack([u0, u1, u2]).astype(np.float64) / float(s)

        # Runtime LUT stores U(n) as float32 without clipping
        uniq_xyz = self.eval_xyz_from_n_batch(uniq_n, viewing_flare=0.0).astype(np.float32).astype(np.float64)

        inv0 = inv[:m_pts]
        inv1 = inv[m_pts : 2 * m_pts]
        inv2 = inv[2 * m_pts : 3 * m_pts]
        inv3 = inv[3 * m_pts :]

        w0 = (1.0 - fa)[:, None]
        w1 = (fa - fb)[:, None]
        w2 = (fb - fc)[:, None]
        w3 = fc[:, None]

        u_out = (
            w0 * uniq_xyz[inv0]
            + w1 * uniq_xyz[inv1]
            + w2 * uniq_xyz[inv2]
            + w3 * uniq_xyz[inv3]
        )
        if viewing_flare > 0.0:
            return (u_out + viewing_flare * PCS_D50_WHITE[None, :]) / (1.0 + viewing_flare)
        return u_out


def xyz_to_lab_d50(xyz: np.ndarray) -> np.ndarray:
    """Convert D50 PCS XYZ (..., 3) to CIE L*a*b* using PCS_D50_WHITE."""
    scaled = np.asarray(xyz, dtype=np.float64) / PCS_D50_WHITE[None, :]
    eps = (6.0 / 29.0) ** 3
    kappa = 1.0 / (3.0 * (6.0 / 29.0) ** 2)
    f = np.where(
        scaled > eps,
        np.cbrt(np.maximum(scaled, 0.0)),
        kappa * scaled + 4.0 / 29.0,
    )
    L = 116.0 * f[:, 1] - 16.0
    a = 500.0 * (f[:, 0] - f[:, 1])
    b = 200.0 * (f[:, 1] - f[:, 2])
    return np.column_stack([L, a, b])


def ciede2000(lab1: np.ndarray, lab2: np.ndarray) -> np.ndarray:
    """Vectorized CIEDE2000 color difference (Sharma et al. 2005, kL=kC=kH=1)."""
    L1, a1, b1 = lab1[:, 0], lab1[:, 1], lab1[:, 2]
    L2, a2, b2 = lab2[:, 0], lab2[:, 1], lab2[:, 2]

    C1 = np.hypot(a1, b1)
    C2 = np.hypot(a2, b2)
    C_bar = 0.5 * (C1 + C2)
    C_bar7 = C_bar**7
    G = 0.5 * (1.0 - np.sqrt(C_bar7 / (C_bar7 + 25.0**7)))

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

    dh_raw = h2p - h1p
    dhp = np.where(
        (C1p * C2p) == 0.0,
        0.0,
        np.where(
            np.abs(dh_raw) <= 180.0,
            dh_raw,
            np.where(dh_raw > 180.0, dh_raw - 360.0, dh_raw + 360.0),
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

    d_theta = 30.0 * np.exp(-(((h_bar_p - 275.0) / 25.0) ** 2))
    C_bar_p7 = C_bar_p**7
    R_C = 2.0 * np.sqrt(C_bar_p7 / (C_bar_p7 + 25.0**7))

    L_term = (L_bar_p - 50.0) ** 2
    S_L = 1.0 + (0.015 * L_term) / np.sqrt(20.0 + L_term)
    S_C = 1.0 + 0.045 * C_bar_p
    S_H = 1.0 + 0.015 * C_bar_p * T
    R_T = -np.sin(np.radians(2.0 * d_theta)) * R_C

    term_L = dLp / S_L
    term_C = dCp / S_C
    term_H = dHp / S_H
    return np.sqrt(term_L**2 + term_C**2 + term_H**2 + R_T * term_C * term_H)


def verify_lut_accuracy(
    stock: dict[str, Any],
    standards: dict[str, Any] | None,
    *,
    grid_size: int | None = None,
    num_random: int = LUT_GATE_DEFAULT_RANDOM_SAMPLES,
    seed: int = LUT_GATE_DEFAULT_SEED,
    max_abs_dy_limit: float = LUT_GATE_MAX_ABS_DY,
    p99_de00_limit: float = LUT_GATE_P99_DE00,
    max_de00_limit: float = LUT_GATE_MAX_DE00,
) -> dict[str, Any]:
    """Per-view direct-vs-tetrahedral-LUT verification gate (P1 #4 / Section 3.3).

    Tests every allowed view across:
      1. Neutral scene ramp: 4,096 steps of 0.18 * 2^EV over EV in [-24, +20] + exact 0.18 gray
      2. Deterministic cell midpoints: including (1/128, 1/128, 1/128),
         (1/(2*(G-1)), 1/(2*(G-1)), 1/(2*(G-1))), diagonal midpoints, and 8 corners
      3. Seeded random uniform triples in [0, 1]^3 (default 100,000 samples)

    Enforces max_abs_dY <= 0.002, p99_dE00 <= 0.1, and max_dE00 <= 1.0 across all allowed views.
    """
    model_type = stock["model"]["type"]
    if model_type == "primaries":
        return {
            "skipped": True,
            "reason": "primaries model uses direct evaluation (no 3D LUT)",
            "passed": True,
        }
    if standards is None:
        raise ValueError("spectral_standards.json required for LUT accuracy verification")

    g = int(grid_size if grid_size is not None else stock["model"]["grid"])
    rng = np.random.default_rng(seed)
    n_rand = rng.uniform(0.0, 1.0, size=(num_random, 3))

    # Deterministic midpoints + corners + explicit (1/128, 1/128, 1/128) counterexample
    half_cell = 0.5 / float(g - 1)
    diag_mids = np.repeat(((np.arange(g - 1, dtype=np.float64) + 0.5) / float(g - 1))[:, None], 3, axis=1)
    corners = np.array(
        [[a, b, c] for a in (0.0, 1.0) for b in (0.0, 1.0) for c in (0.0, 1.0)],
        dtype=np.float64,
    )
    special_mids = np.array(
        [
            [1.0 / 128.0, 1.0 / 128.0, 1.0 / 128.0],
            [half_cell, half_cell, half_cell],
            [half_cell, 0.0, 0.0],
            [0.0, half_cell, 0.0],
            [0.0, 0.0, half_cell],
            [1.0 - half_cell, 1.0 - half_cell, 1.0 - half_cell],
        ],
        dtype=np.float64,
    )
    n_midpoints = np.vstack([special_mids, diag_mids, corners])

    evs = np.linspace(-24.0, 20.0, 4096, dtype=np.float64)
    ramp_e = SCENE_GRAY * np.power(2.0, evs)
    ramp_rgb = np.repeat(ramp_e[:, None], 3, axis=1)
    gray_rgb = np.array([[SCENE_GRAY, SCENE_GRAY, SCENE_GRAY]], dtype=np.float64)

    per_view: dict[str, Any] = {}
    worst_p99_de00 = 0.0
    worst_max_de00 = 0.0
    worst_max_abs_dy = 0.0
    all_passed = True

    for v_tag in stock["viewing"]["allowed"]:
        opt = PrintOpticalModel(stock, standards=standards, view=v_tag)

        # 1. Random uniform triples
        rand_dir = opt.eval_xyz_from_n_batch(n_rand)
        rand_lut = opt.eval_tetra_lut_from_n_batch(n_rand, g)
        rand_de00 = ciede2000(xyz_to_lab_d50(rand_dir), xyz_to_lab_d50(rand_lut))
        rand_p99_de00 = float(np.percentile(rand_de00, 99.0))
        rand_max_de00 = float(np.max(rand_de00))
        rand_max_dy = float(np.max(np.abs(rand_lut[:, 1] - rand_dir[:, 1])))

        # 2. Neutral scene ramp [-24, +20] EV
        n_ramp = opt.eval_n_from_rec2020_batch(ramp_rgb)
        ramp_dir = opt.eval_xyz_from_n_batch(n_ramp)
        ramp_lut = opt.eval_tetra_lut_from_n_batch(n_ramp, g)
        ramp_max_dy = float(np.max(np.abs(ramp_lut[:, 1] - ramp_dir[:, 1])))
        ramp_de00 = ciede2000(xyz_to_lab_d50(ramp_dir), xyz_to_lab_d50(ramp_lut))
        ramp_max_de00 = float(np.max(ramp_de00))
        ramp_lut_min_step = float(np.min(np.diff(ramp_lut[:, 1])))

        # Exact 0.18 gray
        n_gray = opt.eval_n_from_rec2020_batch(gray_rgb)
        gray_dir = opt.eval_xyz_from_n_batch(n_gray)[0]
        gray_lut = opt.eval_tetra_lut_from_n_batch(n_gray, g)[0]
        gray_abs_dy = float(abs(gray_lut[1] - gray_dir[1]))

        # 3. Midpoints & corners
        mid_dir = opt.eval_xyz_from_n_batch(n_midpoints)
        mid_lut = opt.eval_tetra_lut_from_n_batch(n_midpoints, g)
        mid_dy = np.abs(mid_lut[:, 1] - mid_dir[:, 1])
        mid_128_dy = float(mid_dy[0])
        mid_first_cell_dy = float(mid_dy[1])
        mid_max_dy = float(np.max(mid_dy))
        mid_de00 = ciede2000(xyz_to_lab_d50(mid_dir), xyz_to_lab_d50(mid_lut))
        mid_max_de00 = float(np.max(mid_de00))

        view_max_dy = max(rand_max_dy, ramp_max_dy, mid_max_dy, gray_abs_dy)
        view_max_de00 = max(rand_max_de00, ramp_max_de00, mid_max_de00)
        view_passed = bool(
            view_max_dy <= max_abs_dy_limit
            and rand_p99_de00 <= p99_de00_limit
            and view_max_de00 <= max_de00_limit
        )
        all_passed = all_passed and view_passed
        worst_p99_de00 = max(worst_p99_de00, rand_p99_de00)
        worst_max_de00 = max(worst_max_de00, view_max_de00)
        worst_max_abs_dy = max(worst_max_abs_dy, view_max_dy)

        per_view[v_tag] = {
            "passed": view_passed,
            "p99_dE00": round(rand_p99_de00, 6),
            "max_dE00": round(view_max_de00, 6),
            "random_max_dE00": round(rand_max_de00, 6),
            "max_abs_dY": round(view_max_dy, 8),
            "random_max_abs_dY": round(rand_max_dy, 8),
            "ramp_max_abs_dY": round(ramp_max_dy, 8),
            "midpoint_max_abs_dY": round(mid_max_dy, 8),
            "midpoint_1_128_abs_dY": round(mid_128_dy, 8),
            "first_cell_midpoint_abs_dY": round(mid_first_cell_dy, 8),
            "gray_direct_Y": round(float(gray_dir[1]), 8),
            "gray_lut_Y": round(float(gray_lut[1]), 8),
            "gray_abs_dY": round(gray_abs_dy, 8),
            "ramp_lut_monotonic": bool(ramp_lut_min_step >= -1e-7),
        }

    return {
        "grid": g,
        "num_random": num_random,
        "seed": seed,
        "limits": {
            "max_abs_dY": max_abs_dy_limit,
            "p99_dE00": p99_de00_limit,
            "max_dE00": max_de00_limit,
        },
        "passed": all_passed,
        "p99_dE00": round(worst_p99_de00, 6),
        "max_dE00": round(worst_max_de00, 6),
        "max_abs_dY": round(worst_max_abs_dy, 8),
        "views": per_view,
    }


# ---------------------------------------------------------------------------
# Bounded Gauss-Newton grayLogH solver (Section 2.2)
# ---------------------------------------------------------------------------


def _invert_curve_for_density(curve: PchipCurve, d_target: float) -> float:
    """Invert monotone curve D(h) at d_target via bisection on interior domain."""
    lo = float(curve.h[0]) + 1e-5
    hi = float(curve.h[-1]) - 1e-5
    d_clamped = min(max(d_target, curve.d_min + 1e-4), curve.d_max - 1e-4)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if curve.eval_density(mid) < d_clamped:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def solve_gray_log_h(
    stock: dict[str, Any],
    standards: dict[str, Any] | None = None,
    target_y: float = SCENE_GRAY,
    tol: float = 1e-11,
    max_iter: int = 80,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Solve grayLogH under default view so U(n(h0)) == target_y * PCS_D50_WHITE.

    Uses bounded Gauss-Newton with Levenberg-Marquardt damping and backtracking
    Armijo line search, initialized from mid-density inverse H&D curves.
    """
    opt = PrintOpticalModel(stock, standards=standards, view=stock["viewing"]["default"])
    target_xyz = target_y * PCS_D50_WHITE

    h_lo = np.array([c.h[0] + 1e-5 for c in opt.curves], dtype=np.float64)
    h_hi = np.array([c.h[-1] - 1e-5 for c in opt.curves], dtype=np.float64)

    # Mid-density initialization (~ -log10(0.18) = 0.74473)
    d_mid = -math.log10(target_y)
    h = np.array(
        [_invert_curve_for_density(opt.curves[c], opt.curves[c].d_min + d_mid) for c in range(3)],
        dtype=np.float64,
    )
    h = np.clip(h, h_lo, h_hi)

    def residual(hv: np.ndarray) -> np.ndarray:
        return opt.eval_xyz_from_h(hv) - target_xyz

    r = residual(h)
    cost = 0.5 * float(np.dot(r, r))
    eps_fd = 1e-6

    for _ in range(max_iter):
        norm_r = float(np.linalg.norm(r))
        if norm_r < tol:
            break
        J = np.empty((3, 3), dtype=np.float64)
        for j in range(3):
            step = eps_fd
            if h[j] + step > h_hi[j]:
                step = -eps_fd
            hp = h.copy()
            hp[j] += step
            J[:, j] = (residual(hp) - r) / step

        jtj = J.T @ J
        jtr = J.T @ r
        accepted = False
        for lam in (0.0, 1e-10, 1e-8, 1e-6, 1e-4, 1e-2, 1e0):
            try:
                delta = -np.linalg.solve(jtj + lam * np.eye(3), jtr)
            except np.linalg.LinAlgError:
                continue
            alpha = 1.0
            for _ in range(25):
                h_try = np.clip(h + alpha * delta, h_lo, h_hi)
                r_try = residual(h_try)
                cost_try = 0.5 * float(np.dot(r_try, r_try))
                if cost_try < cost:
                    h = h_try
                    r = r_try
                    cost = cost_try
                    accepted = True
                    break
                alpha *= 0.5
            if accepted:
                break
        if not accepted:
            break

    achieved_xyz = opt.eval_xyz_from_h(h)
    res_norm = float(np.linalg.norm(achieved_xyz - target_xyz))
    return h, achieved_xyz, res_norm


# ---------------------------------------------------------------------------
# Strict Section 7 validator
# ---------------------------------------------------------------------------


def _is_real_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _check_string(val: Any, path: str, errors: list[str]) -> bool:
    if not isinstance(val, str):
        errors.append(f"{path}: expected string, got {type(val).__name__}")
        return False
    if len(val) == 0:
        errors.append(f"{path}: string must be nonempty")
        return False
    encoded = val.encode("utf-8")
    if len(encoded) > MAX_STR_BYTES:
        errors.append(f"{path}: string exceeds {MAX_STR_BYTES} UTF-8 bytes ({len(encoded)})")
        return False
    ctrl = _has_control_char(val)
    if ctrl is not None:
        errors.append(f"{path}: contains forbidden control character U+{ctrl:04X}")
        return False
    return True


def _check_exact_keys(
    obj: Any, required: set[str], path: str, errors: list[str], optional: set[str] | None = None
) -> bool:
    if not isinstance(obj, dict):
        errors.append(f"{path}: expected object, got {type(obj).__name__}")
        return False
    keys = set(obj.keys())
    allowed = required | (optional or set())
    missing = sorted(required - keys)
    unknown = sorted(keys - allowed)
    if missing:
        errors.append(f"{path}: missing required keys {missing}")
    if unknown:
        errors.append(f"{path}: unknown keys {unknown}")
    return not missing and not unknown


def _check_vec3(
    val: Any, path: str, errors: list[str], lo: float | None = None, hi: float | None = None
) -> list[float] | None:
    if not isinstance(val, list) or len(val) != 3:
        errors.append(f"{path}: expected array of length 3")
        return None
    out: list[float] = []
    ok = True
    for i, item in enumerate(val):
        if not _is_real_number(item):
            errors.append(f"{path}[{i}]: expected finite number")
            ok = False
            continue
        fv = float(item)
        if lo is not None and fv < lo:
            errors.append(f"{path}[{i}]: {fv} < minimum {lo}")
            ok = False
        if hi is not None and fv > hi:
            errors.append(f"{path}[{i}]: {fv} > maximum {hi}")
            ok = False
        out.append(fv)
    return out if ok else None


def _check_spectrum401(
    val: Any,
    path: str,
    errors: list[str],
    lo: float,
    hi: float,
    strict_lo: bool = False,
) -> np.ndarray | None:
    if not isinstance(val, list) or len(val) != WAVELENGTH_COUNT:
        errors.append(f"{path}: expected array of length {WAVELENGTH_COUNT}")
        return None
    out = np.empty(WAVELENGTH_COUNT, dtype=np.float64)
    ok = True
    for i, item in enumerate(val):
        if not _is_real_number(item):
            errors.append(f"{path}[{i}]: expected finite number")
            ok = False
            break
        fv = float(item)
        if (strict_lo and fv <= lo) or (not strict_lo and fv < lo):
            op = "<=" if strict_lo else "<"
            errors.append(f"{path}[{i}]: {fv} {op} lower bound {lo}")
            ok = False
            break
        if fv > hi:
            errors.append(f"{path}[{i}]: {fv} > upper bound {hi}")
            ok = False
            break
        out[i] = fv
    return out if ok else None


def validate_stock_dict(
    data: Any, standards: dict[str, Any] | None = None
) -> list[str]:
    """Validate an already-parsed `art.print-stock` v1 JSON object.

    Returns a list of field-path error strings (empty list means valid).
    """
    errors: list[str] = []
    root_keys = {
        "schema",
        "version",
        "id",
        "name",
        "medium",
        "provenance",
        "coupling",
        "curves",
        "model",
        "viewing",
    }
    if not _check_exact_keys(data, root_keys, "$", errors):
        if not isinstance(data, dict):
            return errors

    if data.get("schema") != "art.print-stock":
        errors.append(f"$.schema: expected 'art.print-stock', got {data.get('schema')!r}")
    ver = data.get("version")
    if isinstance(ver, bool) or ver != 1:
        errors.append(f"$.version: expected integer 1, got {ver!r}")

    if _check_string(data.get("id"), "$.id", errors):
        if not ID_RE.match(data["id"]):
            errors.append(f"$.id: {data['id']!r} does not match ^[a-z0-9_]{{1,64}}$")
    _check_string(data.get("name"), "$.name", errors)

    medium = data.get("medium")
    if medium not in ("film", "paper"):
        errors.append(f"$.medium: expected 'film' or 'paper', got {medium!r}")

    # Provenance
    prov = data.get("provenance")
    prov_keys = {
        "author",
        "source",
        "revision",
        "license",
        "process",
        "geometry",
        "method",
        "notes",
    }
    if _check_exact_keys(prov, prov_keys, "$.provenance", errors):
        for k in prov_keys:
            _check_string(prov[k], f"$.provenance.{k}", errors)
        if prov.get("method") not in ("measured", "derived", "creative"):
            errors.append(
                f"$.provenance.method: expected measured|derived|creative, got {prov.get('method')!r}"
            )

    # Curves
    curves = data.get("curves")
    curve_ranges: list[tuple[float, float] | None] = [None, None, None]
    if not isinstance(curves, list) or len(curves) != 3:
        errors.append("$.curves: expected array of length 3")
    else:
        for c_idx, curve in enumerate(curves):
            cpath = f"$.curves[{c_idx}]"
            if not _check_exact_keys(curve, {"knots"}, cpath, errors):
                continue
            knots = curve["knots"]
            if not isinstance(knots, list) or not (2 <= len(knots) <= 4096):
                errors.append(f"{cpath}.knots: expected 2..4096 knot pairs")
                continue
            prev_h: float | None = None
            prev_d: float | None = None
            first_h: float | None = None
            first_d: float | None = None
            last_h: float | None = None
            last_d: float | None = None
            curve_ok = True
            for k_idx, pair in enumerate(knots):
                kpath = f"{cpath}.knots[{k_idx}]"
                if (
                    not isinstance(pair, list)
                    or len(pair) != 2
                    or not _is_real_number(pair[0])
                    or not _is_real_number(pair[1])
                ):
                    errors.append(f"{kpath}: expected [h, D] finite number pair")
                    curve_ok = False
                    break
                hv, dv = float(pair[0]), float(pair[1])
                if not (-30.0 <= hv <= 30.0):
                    errors.append(f"{kpath}[0]: h={hv} outside [-30, 30]")
                    curve_ok = False
                    break
                if not (0.0 <= dv <= 12.0):
                    errors.append(f"{kpath}[1]: D={dv} outside [0, 12]")
                    curve_ok = False
                    break
                if prev_h is not None:
                    if hv - prev_h < 1e-6:
                        errors.append(
                            f"{kpath}[0]: h spacing {hv - prev_h:.3e} < 1e-6 (must be strictly increasing)"
                        )
                        curve_ok = False
                        break
                    if dv < prev_d:  # type: ignore[operator]
                        errors.append(
                            f"{kpath}[1]: D={dv} < previous D={prev_d} (non-monotonic)"
                        )
                        curve_ok = False
                        break
                else:
                    first_h, first_d = hv, dv
                prev_h, prev_d = hv, dv
                last_h, last_d = hv, dv
            if curve_ok and first_d is not None and last_d is not None:
                if last_d - first_d < 1e-5:
                    errors.append(
                        f"{cpath}.knots: density span ΔD={last_d - first_d:.3e} < 1e-5"
                    )
                else:
                    curve_ranges[c_idx] = (first_h, last_h)  # type: ignore[assignment]

    # Coupling
    coupling = data.get("coupling")
    coupling_keys = {"sceneMatrix", "beta", "layerMix", "grayLogH", "flashRatio"}
    if _check_exact_keys(coupling, coupling_keys, "$.coupling", errors):
        # sceneMatrix
        sm = coupling["sceneMatrix"]
        if not isinstance(sm, list) or len(sm) != 3:
            errors.append("$.coupling.sceneMatrix: expected 3x3 matrix")
        else:
            for r_i, row in enumerate(sm):
                rv = _check_vec3(row, f"$.coupling.sceneMatrix[{r_i}]", errors, lo=-8.0, hi=8.0)
                if rv is not None and abs(sum(rv) - 1.0) > 1e-6:
                    errors.append(
                        f"$.coupling.sceneMatrix[{r_i}]: row sum {sum(rv):.9f} not within 1e-6 of 1.0"
                    )
        # beta
        _check_vec3(coupling["beta"], "$.coupling.beta", errors, lo=0.05, hi=3.0)
        # layerMix
        lm = coupling["layerMix"]
        if not isinstance(lm, list) or len(lm) != 3:
            errors.append("$.coupling.layerMix: expected 3x3 matrix")
        else:
            for r_i, row in enumerate(lm):
                rv = _check_vec3(row, f"$.coupling.layerMix[{r_i}]", errors, lo=0.0, hi=1.0)
                if rv is not None and abs(sum(rv) - 1.0) > 1e-6:
                    errors.append(
                        f"$.coupling.layerMix[{r_i}]: row sum {sum(rv):.9f} not within 1e-6 of 1.0"
                    )
        # grayLogH
        glh = _check_vec3(coupling["grayLogH"], "$.coupling.grayLogH", errors, lo=-30.0, hi=30.0)
        if glh is not None:
            for c_idx in range(3):
                rng = curve_ranges[c_idx]
                if rng is not None and not (rng[0] < glh[c_idx] < rng[1]):
                    errors.append(
                        f"$.coupling.grayLogH[{c_idx}]: {glh[c_idx]} "
                        f"not strictly inside knot range ({rng[0]}, {rng[1]})"
                    )
        # flashRatio
        fr = _check_vec3(coupling["flashRatio"], "$.coupling.flashRatio", errors, lo=0.0, hi=8.0)
        if fr is not None and abs(fr[1] - 1.0) > 1e-9:
            errors.append(
                f"$.coupling.flashRatio[1]: green flashRatio must be 1.0, got {fr[1]}"
            )

    # Model
    model = data.get("model")
    model_type: str | None = None
    if not isinstance(model, dict):
        errors.append("$.model: expected object")
    else:
        model_type = model.get("type")
        if model_type == "primaries":
            if _check_exact_keys(model, {"type", "xy", "white"}, "$.model", errors):
                xy = model["xy"]
                white = model["white"]
                prim_ok = True
                if not isinstance(xy, list) or len(xy) != 3:
                    errors.append("$.model.xy: expected 3 [x, y] pairs")
                    prim_ok = False
                else:
                    for p_i, pair in enumerate(xy):
                        if (
                            not isinstance(pair, list)
                            or len(pair) != 2
                            or not _is_real_number(pair[0])
                            or not _is_real_number(pair[1])
                        ):
                            errors.append(f"$.model.xy[{p_i}]: expected [x, y] finite pair")
                            prim_ok = False
                            continue
                        px, py = float(pair[0]), float(pair[1])
                        if px < 0.0 or py <= 1e-6 or px + py > 1.0:
                            errors.append(
                                f"$.model.xy[{p_i}]: invalid chromaticity ({px}, {py})"
                            )
                            prim_ok = False
                if (
                    not isinstance(white, list)
                    or len(white) != 2
                    or not _is_real_number(white[0])
                    or not _is_real_number(white[1])
                ):
                    errors.append("$.model.white: expected [x, y] finite pair")
                    prim_ok = False
                else:
                    wx, wy = float(white[0]), float(white[1])
                    if wx < 0.0 or wy <= 1e-6 or wx + wy > 1.0:
                        errors.append(f"$.model.white: invalid chromaticity ({wx}, {wy})")
                        prim_ok = False
                if prim_ok:
                    try:
                        c_mat, w_vec, m_mat = primaries_rgb_to_xyz_matrix(xy, white)
                        weights = np.linalg.solve(c_mat, w_vec)
                        if np.any(weights <= 0.0) or not np.all(np.isfinite(m_mat)):
                            errors.append(
                                f"$.model: non-positive primary weights {weights.tolist()}"
                            )
                        cond_c = float(np.linalg.cond(c_mat, 2))
                        cond_m = float(np.linalg.cond(m_mat, 2))
                        if not math.isfinite(cond_c) or cond_c >= 1e5 or cond_m >= 1e5:
                            errors.append(
                                f"$.model: primary matrix ill-conditioned (cond_C={cond_c:.2e}, cond_M={cond_m:.2e})"
                            )
                        bradford_cat_matrix(w_vec, PCS_D50_WHITE)
                    except (np.linalg.LinAlgError, ValueError) as exc:
                        errors.append(f"$.model: singular or invalid primaries ({exc})")
        elif model_type == "transmission":
            if medium != "film":
                errors.append("$.model.type: 'transmission' requires medium == 'film'")
            if _check_exact_keys(model, {"type", "baseD", "deltaD", "grid"}, "$.model", errors):
                _check_spectrum401(model["baseD"], "$.model.baseD", errors, 0.0, 12.0)
                dd = model["deltaD"]
                if not isinstance(dd, list) or len(dd) != 3:
                    errors.append("$.model.deltaD: expected 3 spectra of length 401")
                else:
                    for c_i in range(3):
                        _check_spectrum401(dd[c_i], f"$.model.deltaD[{c_i}]", errors, 0.0, 12.0)
                grid = model["grid"]
                if isinstance(grid, bool) or grid not in (65, 129):
                    errors.append(f"$.model.grid: expected 65 or 129, got {grid!r}")
        elif model_type == "reflection":
            if medium != "paper":
                errors.append("$.model.type: 'reflection' requires medium == 'paper'")
            if _check_exact_keys(model, {"type", "baseR", "deltaD", "grid"}, "$.model", errors):
                _check_spectrum401(
                    model["baseR"], "$.model.baseR", errors, 0.0, 1.0, strict_lo=True
                )
                dd = model["deltaD"]
                if not isinstance(dd, list) or len(dd) != 3:
                    errors.append("$.model.deltaD: expected 3 spectra of length 401")
                else:
                    for c_i in range(3):
                        _check_spectrum401(dd[c_i], f"$.model.deltaD[{c_i}]", errors, 0.0, 12.0)
                grid = model["grid"]
                if isinstance(grid, bool) or grid not in (65, 129):
                    errors.append(f"$.model.grid: expected 65 or 129, got {grid!r}")
        elif model_type == "km":
            if medium != "paper":
                errors.append("$.model.type: 'km' requires medium == 'paper'")
            km_keys = {
                "type",
                "K0",
                "S0",
                "K",
                "S",
                "k1",
                "k2",
                "specularIncluded",
                "grid",
            }
            if _check_exact_keys(model, km_keys, "$.model", errors):
                _check_spectrum401(model["K0"], "$.model.K0", errors, 0.0, 1e6)
                _check_spectrum401(model["S0"], "$.model.S0", errors, 1e-6, 1e6)
                for field_name in ("K", "S"):
                    arr = model[field_name]
                    if not isinstance(arr, list) or len(arr) != 3:
                        errors.append(f"$.model.{field_name}: expected 3 spectra of length 401")
                    else:
                        for c_i in range(3):
                            _check_spectrum401(
                                arr[c_i], f"$.model.{field_name}[{c_i}]", errors, 0.0, 1e6
                            )
                for k_name in ("k1", "k2"):
                    kv = model[k_name]
                    if not _is_real_number(kv) or not (0.0 <= float(kv) <= 0.99):
                        errors.append(f"$.model.{k_name}: expected number in [0, 0.99]")
                if not isinstance(model["specularIncluded"], bool):
                    errors.append("$.model.specularIncluded: expected boolean")
                grid = model["grid"]
                if isinstance(grid, bool) or grid not in (65, 129):
                    errors.append(f"$.model.grid: expected 65 or 129, got {grid!r}")
        else:
            errors.append(
                f"$.model.type: expected primaries|transmission|reflection|km, got {model_type!r}"
            )

    # Viewing
    viewing = data.get("viewing")
    if _check_exact_keys(viewing, {"default", "allowed"}, "$.viewing", errors, optional={"spd"}):
        allowed = viewing["allowed"]
        default_v = viewing["default"]
        if not isinstance(allowed, list) or len(allowed) == 0:
            errors.append("$.viewing.allowed: expected nonempty array")
        else:
            all_strings = all(isinstance(v, str) for v in allowed)
            if not all_strings:
                errors.append("$.viewing.allowed: all entries must be strings")
            else:
                for idx_v, v in enumerate(allowed):
                    ctrl = _has_control_char(v)
                    if ctrl is not None:
                        errors.append(
                            f"$.viewing.allowed[{idx_v}]: contains forbidden control character U+{ctrl:04X}"
                        )
                if len(set(allowed)) != len(allowed):
                    errors.append("$.viewing.allowed: entries must be unique")
                if not isinstance(default_v, str) or default_v not in allowed:
                    errors.append(
                        f"$.viewing.default: {default_v!r} must be listed in $.viewing.allowed"
                    )
                permitted: set[str] = set()
                if model_type == "primaries":
                    permitted = {"fixed"}
                elif model_type == "transmission":
                    permitted = {"xenon", "embedded"}
                elif model_type in ("reflection", "km"):
                    permitted = {"d50", "d65", "embedded"}
                if permitted:
                    bad_views = [v for v in allowed if v not in permitted]
                    if bad_views:
                        errors.append(
                            f"$.viewing.allowed: views {bad_views} not permitted for model.type={model_type!r}"
                        )
            has_embedded = all_strings and ("embedded" in allowed)
            has_spd = "spd" in viewing
            if all_strings and (has_embedded != has_spd):
                errors.append(
                    "$.viewing.spd: must be present if and only if 'embedded' is in $.viewing.allowed"
                )
            if has_spd:
                spd_arr = _check_spectrum401(viewing["spd"], "$.viewing.spd", errors, 0.0, 1e9)
                if spd_arr is not None:
                    peak = float(np.max(spd_arr))
                    if abs(peak - 1.0) > 1e-6:
                        errors.append(
                            f"$.viewing.spd: peak {peak:.9f} not within 1e-6 of 1.0"
                        )

    # Derived optical check (media white & Bradford cone weights > 0 and finite) per allowed view
    if not errors:
        if model_type != "primaries" and standards is None:
            errors.append(
                "$.model: spectral_standards.json required to validate spectral media white and Bradford cone weights"
            )
        else:
            probe_points = [
                [0.0, 0.0, 0.0],
                [1.0, 0.0, 0.0],
                [0.0, 1.0, 0.0],
                [0.0, 0.0, 1.0],
                [0.5, 0.5, 0.5],
                [1.0, 1.0, 1.0],
            ]
            for v_tag in data["viewing"]["allowed"]:
                try:
                    opt = PrintOpticalModel(data, standards=standards, view=v_tag)
                    if not np.all(np.isfinite(opt.media_white)) or opt.media_white[1] <= 0.0:
                        errors.append(
                            f"$.model (view={v_tag}): invalid media white {opt.media_white.tolist()}"
                        )
                        continue
                    src_lms = BRADFORD_H @ opt.media_white
                    if not np.all(np.isfinite(src_lms)) or np.any(src_lms <= 0.0):
                        errors.append(
                            f"$.model (view={v_tag}): non-positive or non-finite "
                            f"Bradford cone weights {src_lms.tolist()}"
                        )
                        continue
                    for n_probe in probe_points:
                        xyz = opt.eval_xyz_from_n(np.asarray(n_probe, dtype=np.float64))
                        if not np.all(np.isfinite(xyz)):
                            errors.append(
                                f"$.model (view={v_tag}): non-finite XYZ at n={n_probe}"
                            )
                            break
                    gray_xyz = opt.eval_xyz_from_h(opt.gray_log_h)
                    if not np.all(np.isfinite(gray_xyz)):
                        errors.append(
                            f"$.model (view={v_tag}): non-finite XYZ at coupling.grayLogH"
                        )
                except Exception as exc:
                    errors.append(f"$.model (view={v_tag}): optical check failed ({exc})")

    return errors


# ---------------------------------------------------------------------------
# Importer 1: andreavolpato/spektrafilm JSON
# ---------------------------------------------------------------------------


def import_from_spektrafilm(
    source: str,
    standards: dict[str, Any],
    *,
    stock_id: str | None = None,
    display_name: str | None = None,
    commit_sha: str = DEFAULT_SPEKTRAFILM_COMMIT,
    grid: int = 65,
    beta_val: float = 0.6,
    auto_promote_grid: bool = True,
    lut_samples: int = LUT_GATE_DEFAULT_RANDOM_SAMPLES,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_bytes = read_source_bytes(source)
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    sf = json.loads(raw_bytes.decode("utf-8"))

    info = sf["info"]
    meta = sf.get("metadata", {})
    data = sf["data"]

    sf_stock = str(info["stock"])
    known = KNOWN_SPEKTRAFILM_MAP.get(sf_stock, {})
    resolved_id = stock_id or known.get("id") or f"{re.sub(r'[^a-z0-9_]', '_', sf_stock.lower())}_v1"
    resolved_name = (
        display_name
        or known.get("name")
        or f"{info.get('name') or sf_stock} (Derived)"
    )
    support = str(info["support"])
    if support not in ("film", "paper"):
        raise ValueError(f"Unsupported spektrafilm support={support!r}")

    wl_src = np.asarray(data["wavelengths"], dtype=np.float64)
    bd_src = np.asarray(
        [np.nan if x is None else float(x) for x in data["base_density"]],
        dtype=np.float64,
    )
    cd_src = np.asarray(
        [
            [np.nan if x is None else float(x) for x in row]
            for row in data["channel_density"]
        ],
        dtype=np.float64,
    )
    le_src = np.asarray(data["log_exposure"], dtype=np.float64)
    dc_src = np.asarray(
        [
            [np.nan if x is None else float(x) for x in row]
            for row in data["density_curves"]
        ],
        dtype=np.float64,
    )

    if np.any(np.isnan(bd_src)):
        valid_bd = ~np.isnan(bd_src)
        base_d_401 = np.interp(WAVELENGTHS_NM, wl_src[valid_bd], bd_src[valid_bd])
    else:
        base_d_401 = np.interp(WAVELENGTHS_NM, wl_src, bd_src)
    base_d_401 = np.clip(base_d_401, 0.0, 12.0)

    # Resample 81-pt (5nm) -> 401-pt (1nm) piecewise-linear with boundary hold for UV/IR NaN tails
    cd_401 = np.empty((3, WAVELENGTH_COUNT), dtype=np.float64)
    valid_ranges: list[tuple[int, int]] = []
    for c in range(3):
        valid = ~np.isnan(cd_src[:, c])
        if np.sum(valid) < 2:
            raise ValueError(f"Insufficient valid spectral samples in channel_density[{c}]")
        w_valid = wl_src[valid]
        valid_ranges.append((int(round(float(w_valid[0]))), int(round(float(w_valid[-1])))))
        cd_401[c] = np.clip(np.interp(WAVELENGTHS_NM, w_valid, cd_src[valid, c]), 0.0, 12.0)

    # Repair density curves: PAV nondecreasing + clamp to [0, 12]
    repaired_curves: list[dict[str, Any]] = []
    pav_stats: list[dict[str, Any]] = []
    d_min_vec = np.empty(3, dtype=np.float64)
    d_max_vec = np.empty(3, dtype=np.float64)

    for c, ch_name in enumerate(("C", "M", "Y")):
        raw_d = dc_src[:, c]
        valid_k = ~np.isnan(raw_d)
        h_ch = le_src[valid_k]
        d_ch = raw_d[valid_k]
        # Clamp tiny negative digitization ripples to 0 before PAV, then enforce nondecreasing
        d_clamped = np.clip(d_ch, 0.0, 12.0)
        d_pav, _, neg_before = pav_isotonic_nondecreasing(d_clamped)
        d_pav = np.clip(d_pav, 0.0, 12.0)
        total_max_delta = float(np.max(np.abs(d_pav - d_ch)))
        d_min_vec[c] = float(d_pav[0])
        d_max_vec[c] = float(d_pav[-1])
        pav_stats.append(
            {
                "channel": ch_name,
                "neg_steps_raw": int(np.sum(np.diff(d_ch) < 0.0)),
                "neg_steps_post_clamp": neg_before,
                "raw_min": float(np.min(d_ch)),
                "repaired_min": float(d_pav[0]),
                "repaired_max": float(d_pav[-1]),
                "max_abs_delta": total_max_delta,
            }
        )
        knots = [
            [round(float(hv), 8), round(float(dv), 8)]
            for hv, dv in zip(h_ch, d_pav, strict=True)
        ]
        repaired_curves.append({"knots": knots})

    # Exact spektrafilm optical density identity:
    # base_density + sum_c D_c * channel_density[c]
    # == (base_density + sum_c Dmin_c * channel_density[c]) + sum_c n_c * ((Dmax_c - Dmin_c) * channel_density[c])
    base_d_eff = base_d_401.copy()
    delta_d_401 = np.empty((3, WAVELENGTH_COUNT), dtype=np.float64)
    for c in range(3):
        base_d_eff += d_min_vec[c] * cd_401[c]
        delta_d_401[c] = (d_max_vec[c] - d_min_vec[c]) * cd_401[c]

    base_d_eff = np.clip(base_d_eff, 0.0, 12.0)
    delta_d_401 = np.clip(delta_d_401, 0.0, 12.0)

    if support == "film":
        model_obj: dict[str, Any] = {
            "type": "transmission",
            "baseD": [round(float(v), 8) for v in base_d_eff],
            "deltaD": [[round(float(v), 8) for v in delta_d_401[c]] for c in range(3)],
            "grid": grid,
        }
        viewing_obj = {
            "default": "xenon",
            "allowed": ["xenon"],
        }
        geometry = "transmission (Status A densitometry, 5nm resampled piecewise-linear to 1nm)"
        license_str = (
            "CC BY-SA 4.0 (see SPEKTRAFILM_LICENSE.txt); "
            "Xenon projector SPD BSD-3-Clause (see COLOUR_BSD3_LICENSE.txt)"
        )
        xenon_note = (
            " Uses Kinoton 75P Xenon projector SPD from colour-science/colour "
            "(BSD-3-Clause, see COLOUR_BSD3_LICENSE.txt)."
        )
    else:
        base_r = np.clip(np.power(10.0, -base_d_eff), 1e-12, 1.0)
        model_obj = {
            "type": "reflection",
            "baseR": [round(float(v), 8) for v in base_r],
            "deltaD": [[round(float(v), 8) for v in delta_d_401[c]] for c in range(3)],
            "grid": grid,
        }
        viewing_obj = {
            "default": "d50",
            "allowed": ["d50", "d65"],
        }
        geometry = "reflection (Status A effective density, 5nm resampled piecewise-linear to 1nm)"
        license_str = "CC BY-SA 4.0 (see SPEKTRAFILM_LICENSE.txt)"
        xenon_note = ""

    sf_version = str(meta.get("version") or "unknown")
    max_pav_all = max(s["max_abs_delta"] for s in pav_stats)
    ranges_str = ", ".join(
        f"{ch}:{lo}-{hi}nm"
        for ch, (lo, hi) in zip(("C", "M", "Y"), valid_ranges, strict=True)
    )
    process_str = known.get("process") or (
        "Motion-picture color print film" if support == "film" else "Photographic color paper"
    )

    stock: dict[str, Any] = {
        "schema": "art.print-stock",
        "version": 1,
        "id": resolved_id,
        "name": resolved_name,
        "medium": support,
        "provenance": {
            "author": "Andrea Volpato (spektrafilm), adapted for ART",
            "source": f"https://github.com/andreavolpato/spektrafilm (src/spektrafilm/data/profiles/{sf_stock}.json)",
            "revision": f"spektrafilm {sf_version} @ {commit_sha}",
            "license": license_str,
            "process": process_str,
            "geometry": geometry,
            "method": "derived",
            "notes": (
                f"Derived approximation from spektrafilm by Andrea Volpato "
                f"(https://github.com/andreavolpato/spektrafilm), "
                f"licensed CC BY-SA 4.0, modified by ART (not independently measured print validation). "
                f"Source SHA-256: {raw_sha256[:16]}. "
                f"Resampled 81-pt 5nm to 401-pt 1nm piecewise linear; "
                f"native dye bands [{ranges_str}] "
                f"with boundary-hold UV/IR extrapolation; "
                f"PAV isotonic monotonicity repair (max |dD|={max_pav_all:.6f}); "
                f"synthetic coupling B=I, beta={beta_val}, K=I; "
                f"grayLogH calibrated to 0.18*PCS_D50 (0.96422, 1.0, 0.82521) under {viewing_obj['default']}."
                f"{xenon_note}"
            ),
        },
        "coupling": {
            "sceneMatrix": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
            "beta": [beta_val, beta_val, beta_val],
            "layerMix": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
            "grayLogH": [0.0, 0.0, 0.0],
            "flashRatio": [1.0, 1.0, 1.0],
        },
        "curves": repaired_curves,
        "model": model_obj,
        "viewing": viewing_obj,
    }

    # Solve exact grayLogH via bounded Gauss-Newton
    h0, achieved_xyz, res_norm = solve_gray_log_h(stock, standards=standards)
    if res_norm >= 1e-4:
        raise RuntimeError(
            f"grayLogH solver did not reach <1e-4 residual for {resolved_id}: residual={res_norm:.3e}"
        )
    stock["coupling"]["grayLogH"] = [round(float(v), 8) for v in h0]

    # Re-evaluate at rounded grayLogH to confirm exact post-rounding direct solve residual
    opt_check = PrintOpticalModel(stock, standards=standards, view=viewing_obj["default"])
    xyz_round = opt_check.eval_xyz_from_rec2020(np.array([SCENE_GRAY, SCENE_GRAY, SCENE_GRAY]))
    res_round = float(np.linalg.norm(xyz_round - SCENE_GRAY * PCS_D50_WHITE))

    # Direct-vs-tetrahedral LUT interpolation gate (P1 #4):
    # Enforce max_abs_dY <= 0.002 and p99_dE00 <= 0.1 across all allowed views,
    # auto-promoting 65 -> 129 or hard-rejecting if 129 still fails.
    initial_grid = int(stock["model"]["grid"])
    lut_initial = verify_lut_accuracy(
        stock, standards, grid_size=initial_grid, num_random=lut_samples
    )
    lut_final = lut_initial
    promoted_from: int | None = None
    if not lut_initial["passed"]:
        if initial_grid == 65 and auto_promote_grid:
            stock["model"]["grid"] = 129
            promoted_from = 65
            lut_final = verify_lut_accuracy(
                stock, standards, grid_size=129, num_random=lut_samples
            )
            if not lut_final["passed"]:
                raise RuntimeError(
                    f"LUT verification gate FAILED for {resolved_id} even after promoting "
                    f"65 -> 129: max_abs_dY={lut_final['max_abs_dY']:.6f} "
                    f"(limit {LUT_GATE_MAX_ABS_DY}), p99_dE00={lut_final['p99_dE00']:.4f} "
                    f"(limit {LUT_GATE_P99_DE00})"
                )
        else:
            raise RuntimeError(
                f"LUT verification gate FAILED for {resolved_id} at grid={initial_grid}: "
                f"max_abs_dY={lut_initial['max_abs_dY']:.6f} (limit {LUT_GATE_MAX_ABS_DY}), "
                f"p99_dE00={lut_initial['p99_dE00']:.4f} (limit {LUT_GATE_P99_DE00})"
            )

    report = {
        "id": resolved_id,
        "name": resolved_name,
        "medium": support,
        "source_stock": sf_stock,
        "source_sha256": raw_sha256,
        "valid_dye_bands_nm": dict(zip(("C", "M", "Y"), valid_ranges, strict=True)),
        "pav": pav_stats,
        "gray_log_h": stock["coupling"]["grayLogH"],
        "direct_gray_xyz": [float(v) for v in xyz_round],
        "direct_gray_residual_l2": res_round,
        "grid": stock["model"]["grid"],
        "grid_promoted_from": promoted_from,
        "lut_verification": lut_final,
    }
    if promoted_from is not None:
        report["lut_verification_before_promotion"] = lut_initial
    return stock, report


# ---------------------------------------------------------------------------
# Importer 2: DiVERE curve + colorspace JSON -> creative primaries (Sec 3.2)
# ---------------------------------------------------------------------------


def _eval_pwl_hold(pts: np.ndarray, x: float) -> float:
    if x <= pts[0, 0]:
        return float(pts[0, 1])
    if x >= pts[-1, 0]:
        return float(pts[-1, 1])
    idx = int(np.searchsorted(pts[:, 0], x, side="right")) - 1
    idx = max(0, min(idx, len(pts) - 2))
    x0, y0 = float(pts[idx, 0]), float(pts[idx, 1])
    x1, y1 = float(pts[idx + 1, 0]), float(pts[idx + 1, 1])
    if x1 <= x0:
        return y0
    t = (x - x0) / (x1 - x0)
    return y0 + t * (y1 - y0)


def _compose_divere_curve(
    master_pts: np.ndarray, channel_pts: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Compose master then channel PWL curves on union of breakpoints + preimages."""
    xs: list[float] = [0.0, 1.0]
    xs.extend(float(x) for x in master_pts[:, 0])
    # Preimages of channel_pts[:, 0] under master_pts
    for xc in channel_pts[:, 0]:
        xc_f = float(xc)
        for i in range(len(master_pts) - 1):
            x0, y0 = float(master_pts[i, 0]), float(master_pts[i, 1])
            x1, y1 = float(master_pts[i + 1, 0]), float(master_pts[i + 1, 1])
            if (y0 <= xc_f <= y1) or (y1 <= xc_f <= y0):
                if abs(y1 - y0) > 1e-12:
                    t = (xc_f - y0) / (y1 - y0)
                    xs.append(x0 + t * (x1 - x0))
                else:
                    xs.append(x0)
                    xs.append(x1)
    xs = sorted(min(max(x, 0.0), 1.0) for x in xs)
    dedup: list[float] = []
    for x in xs:
        if not dedup or x - dedup[-1] > 1e-9:
            dedup.append(x)
    x_arr = np.asarray(dedup, dtype=np.float64)
    y_arr = np.array(
        [_eval_pwl_hold(channel_pts, _eval_pwl_hold(master_pts, float(x))) for x in x_arr],
        dtype=np.float64,
    )
    return x_arr, y_arr


def _divere_points(raw_pts: Any) -> np.ndarray:
    """Curve points in ascending abscissa order (DiVERE ships some lists descending)."""
    pts = np.asarray(raw_pts, dtype=np.float64)
    return pts[np.argsort(pts[:, 0], kind="stable")]


def _divere_h_from_xd(x_d: np.ndarray, beta_val: float) -> np.ndarray:
    """Paper log exposure of a DiVERE curve abscissa.

    DiVERE feeds its curves `10^(negative density - dmax)` (density gamma 1), so
    `L * x_D` is paper log exposure and one unit of it is one unit of `h`. The
    abscissa is not scene log exposure: scaling it by beta would steepen every
    curve by `1/beta`. beta only places the anchor: `x_D = 1` stands for scene
    1.0, whose `h` under ART's coupling is `beta * log10(0.18)`.
    """
    return DIVERE_L * (1.0 - np.asarray(x_d, dtype=np.float64)) + beta_val * math.log10(SCENE_GRAY)


def import_from_divere(
    curve_path: str,
    cs_path: str,
    *,
    repair_monotonicity: bool = False,
    solve_gray: bool = False,
    stock_id: str | None = None,
    display_name: str | None = None,
    medium: str | None = None,
    beta_val: float = 0.6,
    max_pchip_residual: float = DIVERE_DEFAULT_MAX_RESIDUAL_D,
) -> tuple[dict[str, Any], dict[str, Any]]:
    curve_bytes = read_source_bytes(curve_path)
    cs_bytes = read_source_bytes(cs_path)
    curve_sha = hashlib.sha256(curve_bytes).hexdigest()
    cs_sha = hashlib.sha256(cs_bytes).hexdigest()

    c_json = json.loads(curve_bytes.decode("utf-8"))
    cs_json = json.loads(cs_bytes.decode("utf-8"))

    raw_name = str(c_json.get("name") or cs_json.get("name") or Path(curve_path).stem)
    resolved_name = display_name or f"{raw_name} (Creative Primaries)"
    slug = re.sub(r"[^a-z0-9]+", "_", raw_name.lower()).strip("_")
    resolved_id = stock_id or f"{slug}_divere_v1"[:64]

    if medium is None:
        lower = raw_name.lower()
        medium = "film" if ("2383" in lower or "2393" in lower or "film" in lower) else "paper"

    curves_map = c_json["curves"]
    master_pts = _divere_points(curves_map.get("RGB", [[0.0, 0.0], [1.0, 1.0]]))

    xd_eval = np.linspace(0.0, 1.0, 4097, dtype=np.float64)
    h_eval = _divere_h_from_xd(xd_eval, beta_val)

    out_curves: list[dict[str, Any]] = []
    violations_report: list[dict[str, Any]] = []

    for ch in ("R", "G", "B"):
        ch_pts = _divere_points(curves_map[ch])
        x_d, y_d = _compose_divere_curve(master_pts, ch_pts)
        # Convert DiVERE polarity:
        # h = L*(1 - x_D) + beta*log10(0.18), D = L*(1 - y_D)
        h = _divere_h_from_xd(x_d, beta_val)
        d = DIVERE_L * (1.0 - y_d)
        # Reverse into strictly increasing h (decreasing x_d)
        order = np.argsort(h)
        x_d = x_d[order]
        h = h[order]
        d = d[order]

        # Enforce minimum spacing >= 1e-6 if dense breakpoints collided
        keep = [0]
        for i in range(1, len(h)):
            if h[i] - h[keep[-1]] >= 1e-6:
                keep.append(i)
        if keep[-1] != len(h) - 1:
            if h[-1] - h[keep[-1]] >= 1e-6:
                keep.append(len(h) - 1)
            else:
                keep[-1] = len(h) - 1
        x_d = x_d[keep]
        h = h[keep]
        d_raw = d[keep]

        # Record raw & clipped bounds
        raw_d_min = float(np.min(d_raw))
        raw_d_max = float(np.max(d_raw))
        clipped_low_count = int(np.sum(d_raw < 0.0))
        clipped_high_count = int(np.sum(d_raw > 12.0))
        d_clamped = np.clip(d_raw, 0.0, 12.0)
        max_clip_delta = float(np.max(np.abs(d_clamped - d_raw)))

        diffs = np.diff(d_raw)
        neg_idx = np.where(diffs < 0.0)[0]
        if len(neg_idx) > 0:
            if not repair_monotonicity:
                first_i = int(neg_idx[0])
                raise ValueError(
                    f"DiVERE channel {ch} has {len(neg_idx)} monotonicity violation(s) "
                    f"(first at h={h[first_i]:.6f}->{h[first_i+1]:.6f}, "
                    f"D={d_raw[first_i]:.6f}->{d_raw[first_i+1]:.6f}, min step={float(diffs.min()):.6e}). "
                    f"Re-run with --repair-monotonicity to opt in to PAV repair."
                )
            d_rep, pav_delta, n_viol = pav_isotonic_nondecreasing(d_clamped)
            d_rep = np.clip(d_rep, 0.0, 12.0)
            total_pav_clip_delta = float(np.max(np.abs(d_rep - d_raw)))
            d_knots = d_rep
        else:
            n_viol = 0
            pav_delta = 0.0
            total_pav_clip_delta = max_clip_delta
            d_knots = d_clamped

        if float(d_knots[-1] - d_knots[0]) < 1e-5:
            raise ValueError(f"DiVERE channel {ch} has degenerate density range")

        # Original composed PWL density on 4,097 uniform x_D points
        d_orig_eval = np.array(
            [
                DIVERE_L * (1.0 - _eval_pwl_hold(ch_pts, _eval_pwl_hold(master_pts, float(xv))))
                for xv in xd_eval
            ],
            dtype=np.float64,
        )
        # Monotone PWL target in x_D (identical to clipped original when no PAV repair needed)
        xd_inc = x_d[::-1].copy()
        d_target_inc = d_knots[::-1].copy()
        d_target_eval = np.interp(xd_eval, xd_inc, d_target_inc)

        initial_knot_count = int(len(h))
        pchip_init = PchipCurve(np.column_stack([h, d_knots]))
        d_pchip_init_eval = np.array(
            [pchip_init.eval_density(float(hv)) for hv in h_eval], dtype=np.float64
        )
        init_vs_target_max = float(np.max(np.abs(d_pchip_init_eval - d_target_eval)))
        init_vs_orig_max = float(np.max(np.abs(d_pchip_init_eval - d_orig_eval)))

        # Adaptive densification in x_D until PCHIP vs monotone PWL target <= max_pchip_residual
        xd_cur = x_d.copy()
        h_cur = h.copy()
        d_cur = d_knots.copy()
        densify_rounds = 0
        probe_fracs = np.array([1.0 / 6.0, 2.0 / 6.0, 3.0 / 6.0, 4.0 / 6.0, 5.0 / 6.0])

        while len(h_cur) < 4096:
            pchip_cur = PchipCurve(np.column_stack([h_cur, d_cur]))
            # Check worst residual per interval using both interior probes and the 4,097 grid
            failing: list[tuple[float, int]] = []
            for idx_i in range(len(h_cur) - 1):
                if h_cur[idx_i + 1] - h_cur[idx_i] < 2.0e-6:
                    continue
                xd_probes = xd_cur[idx_i] + probe_fracs * (xd_cur[idx_i + 1] - xd_cur[idx_i])
                h_probes = _divere_h_from_xd(xd_probes, beta_val)
                t_probes = np.interp(xd_probes, xd_inc, d_target_inc)
                p_probes = np.array(
                    [pchip_cur.eval_density(float(hv)) for hv in h_probes], dtype=np.float64
                )
                err_i = float(np.max(np.abs(p_probes - t_probes)))
                if err_i > max_pchip_residual:
                    failing.append((err_i, idx_i))
            # Also check 4,097 uniform x_D grid for any missed intervals
            d_grid_cur = np.array(
                [pchip_cur.eval_density(float(hv)) for hv in h_eval], dtype=np.float64
            )
            grid_errs = np.abs(d_grid_cur - d_target_eval)
            worst_grid_err = float(np.max(grid_errs))
            if worst_grid_err > max_pchip_residual:
                bad_pts = np.where(grid_errs > max_pchip_residual)[0]
                seen_iv = {idx_i for _, idx_i in failing}
                for bp in bad_pts:
                    iv = int(np.searchsorted(h_cur, h_eval[bp], side="right")) - 1
                    iv = max(0, min(iv, len(h_cur) - 2))
                    if iv not in seen_iv and (h_cur[iv + 1] - h_cur[iv] >= 2.0e-6):
                        seen_iv.add(iv)
                        failing.append((float(grid_errs[bp]), iv))

            if not failing:
                break

            failing.sort(key=lambda pair: pair[0], reverse=True)
            room = 4096 - len(h_cur)
            new_xd: list[float] = []
            new_h: list[float] = []
            new_d: list[float] = []
            for _, idx_i in failing[:room]:
                xd_mid = 0.5 * (xd_cur[idx_i] + xd_cur[idx_i + 1])
                h_mid = float(_divere_h_from_xd(np.array([xd_mid], dtype=np.float64), beta_val)[0])
                if (h_mid - h_cur[idx_i] >= 1e-6) and (h_cur[idx_i + 1] - h_mid >= 1e-6):
                    d_mid = float(np.interp(xd_mid, xd_inc, d_target_inc))
                    new_xd.append(xd_mid)
                    new_h.append(h_mid)
                    new_d.append(d_mid)
            if not new_h:
                break
            xd_cur = np.concatenate([xd_cur, np.asarray(new_xd, dtype=np.float64)])
            h_cur = np.concatenate([h_cur, np.asarray(new_h, dtype=np.float64)])
            d_cur = np.concatenate([d_cur, np.asarray(new_d, dtype=np.float64)])
            ord_cur = np.argsort(h_cur)
            xd_cur = xd_cur[ord_cur]
            h_cur = h_cur[ord_cur]
            d_cur = np.maximum.accumulate(np.clip(d_cur[ord_cur], 0.0, 12.0))
            densify_rounds += 1

        rounded_knots = [
            [round(float(hv), 8), round(float(dv), 8)]
            for hv, dv in zip(h_cur, d_cur, strict=True)
        ]
        # Ensure rounded densities remain strictly nondecreasing
        for k_i in range(1, len(rounded_knots)):
            if rounded_knots[k_i][1] < rounded_knots[k_i - 1][1]:
                rounded_knots[k_i][1] = rounded_knots[k_i - 1][1]

        pchip_final = PchipCurve(rounded_knots)
        d_pchip_final_eval = np.array(
            [pchip_final.eval_density(float(hv)) for hv in h_eval], dtype=np.float64
        )
        final_vs_target_max = float(np.max(np.abs(d_pchip_final_eval - d_target_eval)))
        final_vs_orig_max = float(np.max(np.abs(d_pchip_final_eval - d_orig_eval)))

        if final_vs_target_max > max_pchip_residual:
            raise ValueError(
                f"DiVERE channel {ch}: PCHIP vs monotone PWL residual {final_vs_target_max:.6f} D "
                f"exceeds declared budget {max_pchip_residual:.6f} D even at {len(rounded_knots)} knots"
            )

        violations_report.append(
            {
                "channel": ch,
                "violations": n_viol,
                "pav_delta": round(pav_delta, 8),
                "max_abs_delta": round(total_pav_clip_delta, 8),
                "raw_d_bounds": [round(raw_d_min, 8), round(raw_d_max, 8)],
                "clipped_d_bounds": [round(float(rounded_knots[0][1]), 8), round(float(rounded_knots[-1][1]), 8)],
                "clipped_low_count": clipped_low_count,
                "clipped_high_count": clipped_high_count,
                "max_clip_delta": round(max_clip_delta, 8),
                "initial_knots": initial_knot_count,
                "final_knots": len(rounded_knots),
                "densify_rounds": densify_rounds,
                "budget_d": max_pchip_residual,
                "initial_pchip_vs_target_pwl_max_d": round(init_vs_target_max, 8),
                "initial_pchip_vs_orig_pwl_max_d": round(init_vs_orig_max, 8),
                "final_pchip_vs_target_pwl_max_d": round(final_vs_target_max, 8),
                "final_pchip_vs_orig_pwl_max_d": round(final_vs_orig_max, 8),
            }
        )

        out_curves.append({"knots": rounded_knots})

    prims = cs_json["primaries"]
    xy = [
        [float(prims["R"][0]), float(prims["R"][1])],
        [float(prims["G"][0]), float(prims["G"][1])],
        [float(prims["B"][0]), float(prims["B"][1])],
    ]
    white = [float(cs_json["white_point"][0]), float(cs_json["white_point"][1])]

    max_corr = max(v["max_abs_delta"] for v in violations_report)
    total_viol = sum(v["violations"] for v in violations_report)
    max_pchip_target = max(v["final_pchip_vs_target_pwl_max_d"] for v in violations_report)
    max_pchip_orig = max(v["final_pchip_vs_orig_pwl_max_d"] for v in violations_report)
    max_clip_all = max(v["max_clip_delta"] for v in violations_report)
    knot_counts_str = "/".join(str(v["final_knots"]) for v in violations_report)

    stock: dict[str, Any] = {
        "schema": "art.print-stock",
        "version": 1,
        "id": resolved_id,
        "name": resolved_name,
        "medium": medium,
        "provenance": {
            "author": "Imported from DiVERE config via ART import_print_stock.py",
            "source": (
                f"curve={Path(curve_path).name} (sha256:{curve_sha[:16]}), "
                f"colorspace={Path(cs_path).name} (sha256:{cs_sha[:16]})"
            ),
            "revision": f"divere-v{c_json.get('version', 1)}",
            "license": "User-imported local config; verify redistribution rights before sharing",
            "process": f"DiVERE creative primaries surrogate ({raw_name})",
            "geometry": "primaries additive density surrogate (non-spectral)",
            "method": "creative",
            "notes": (
                f"Creative primaries profile converted from DiVERE polarity (L=log10(65536), "
                f"abscissa read as paper log exposure, anchor beta={beta_val}). "
                f"Not a physical spectral measurement. PAV monotonicity repair: "
                f"{'enabled' if repair_monotonicity else 'not needed'} "
                f"(violations={total_viol}, max PAV/clip |dD|={max_corr:.6f}, max clip |dD|={max_clip_all:.6f}). "
                f"Adaptive PCHIP densification (budget={max_pchip_residual:.4f} D, knots={knot_counts_str}): "
                f"max |PCHIP-target_PWL|={max_pchip_target:.6f} D, "
                f"max |PCHIP-orig_PWL|={max_pchip_orig:.6f} D on 4097 x_D points."
            ),
        },
        "coupling": {
            "sceneMatrix": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
            "beta": [beta_val, beta_val, beta_val],
            "layerMix": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
            "grayLogH": [0.0, 0.0, 0.0],
            "flashRatio": [1.0, 1.0, 1.0],
        },
        "curves": out_curves,
        "model": {
            "type": "primaries",
            "xy": xy,
            "white": white,
        },
        "viewing": {
            "default": "fixed",
            "allowed": ["fixed"],
        },
    }

    if solve_gray:
        h0, _, res_norm = solve_gray_log_h(stock, standards=None)
        if res_norm >= 1e-4:
            raise RuntimeError(f"grayLogH solver failed for DiVERE import: residual={res_norm:.3e}")
        stock["coupling"]["grayLogH"] = [round(float(v), 8) for v in h0]

    report = {
        "id": resolved_id,
        "curve_sha256": curve_sha,
        "colorspace_sha256": cs_sha,
        "monotonicity_and_pchip": violations_report,
        "max_pchip_vs_target_pwl_d": round(max_pchip_target, 8),
        "max_pchip_vs_orig_pwl_d": round(max_pchip_orig, 8),
        "gray_log_h": stock["coupling"]["grayLogH"],
    }
    return stock, report


# ---------------------------------------------------------------------------
# Optical diagnostics & ramp check
# ---------------------------------------------------------------------------


def verify_stock_optics(
    stock: dict[str, Any], standards: dict[str, Any] | None = None
) -> dict[str, Any]:
    opt = PrintOpticalModel(stock, standards=standards, view=stock["viewing"]["default"])
    gray_xyz = opt.eval_xyz_from_rec2020(np.array([SCENE_GRAY, SCENE_GRAY, SCENE_GRAY]))
    target_xyz = SCENE_GRAY * PCS_D50_WHITE
    target_xy = target_xyz[:2] / np.sum(target_xyz)
    gray_xy = gray_xyz[:2] / np.sum(gray_xyz)

    evs = np.linspace(-6.0, 6.0, 49)
    ramp_y: list[float] = []
    for ev in evs:
        e_val = SCENE_GRAY * (2.0**float(ev))
        xyz = opt.eval_xyz_from_rec2020(np.array([e_val, e_val, e_val]))
        ramp_y.append(float(xyz[1]))
    ramp_diffs = np.diff(np.asarray(ramp_y, dtype=np.float64))
    min_ramp_step = float(np.min(ramp_diffs))

    white_xyz = opt.eval_xyz_from_n(np.zeros(3, dtype=np.float64))
    black_xyz = opt.eval_xyz_from_n(np.ones(3, dtype=np.float64))

    return {
        "id": stock["id"],
        "view": stock["viewing"]["default"],
        "gray_xyz": [round(float(v), 8) for v in gray_xyz],
        "gray_y_error": float(abs(gray_xyz[1] - SCENE_GRAY)),
        "gray_xy_error": float(np.max(np.abs(gray_xy - target_xy))),
        "gray_l2_error": float(np.linalg.norm(gray_xyz - target_xyz)),
        "ramp_y_minus6ev": ramp_y[0],
        "ramp_y_0ev": ramp_y[len(ramp_y) // 2],
        "ramp_y_plus6ev": ramp_y[-1],
        "ramp_min_step": min_ramp_step,
        "ramp_monotonic": bool(min_ramp_step >= -1e-12),
        "media_white_y": float(white_xyz[1]),
        "media_black_y": float(black_xyz[1]),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Import, calibrate, and validate ART art.print-stock v1 JSON profiles."
    )
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--from-spektrafilm",
        metavar="JSON_OR_URL",
        help="Convert an andreavolpato/spektrafilm print profile JSON to art.print-stock v1.",
    )
    mode.add_argument(
        "--from-divere-curve",
        metavar="CURVE_JSON",
        help="Convert a DiVERE curve JSON (paired with --from-divere-cs) to creative primaries v1.",
    )
    mode.add_argument(
        "--validate",
        metavar="STOCK_JSON",
        help="Strictly validate an art.print-stock v1 JSON file against Section 7.",
    )

    p.add_argument(
        "--from-divere-cs",
        metavar="COLORSPACE_JSON",
        help="DiVERE colorspace JSON (required with --from-divere-curve).",
    )
    p.add_argument(
        "--repair-monotonicity",
        action="store_true",
        help="Opt in to Pool-Adjacent-Violators monotonicity repair during DiVERE import.",
    )
    p.add_argument(
        "--solve-gray",
        action="store_true",
        help="Solve grayLogH to 0.18*W_D50 for DiVERE import (default keeps h0=0 alignment).",
    )
    p.add_argument("-o", "--output", metavar="OUT_JSON", help="Output JSON path (stdout if omitted).")
    p.add_argument("--id", dest="stock_id", help="Override profile id.")
    p.add_argument("--name", dest="display_name", help="Override profile display name.")
    p.add_argument("--medium", choices=("film", "paper"), help="Override medium (DiVERE import).")
    p.add_argument(
        "--standards",
        metavar="STANDARDS_JSON",
        help="Path to spectral_standards.json (auto-detected from data/print_stocks/ if omitted).",
    )
    p.add_argument(
        "--commit",
        default=DEFAULT_SPEKTRAFILM_COMMIT,
        help="Upstream spektrafilm commit SHA for provenance metadata.",
    )
    p.add_argument(
        "--grid",
        type=int,
        choices=(65, 129),
        default=65,
        help="Starting spectral 3D LUT grid size (auto-promoted 65->129 if LUT gate fails).",
    )
    p.add_argument(
        "--no-auto-promote",
        action="store_true",
        help="Disable automatic 65->129 grid promotion on LUT verification failure.",
    )
    p.add_argument("--beta", type=float, default=0.6, help="Synthetic negative slope beta (default 0.6).")
    p.add_argument(
        "--divere-max-residual",
        type=float,
        default=DIVERE_DEFAULT_MAX_RESIDUAL_D,
        help="Max allowed PCHIP vs monotone PWL density residual (D) during DiVERE import (default 0.005).",
    )
    p.add_argument(
        "--check-optics",
        action="store_true",
        help="During --validate, also print neutral-gray and -6..+6 EV ramp diagnostics.",
    )
    p.add_argument(
        "--check-lut",
        action="store_true",
        help="During --validate, run per-view direct-vs-tetrahedral LUT gate (max_abs_dY<=0.002, p99_dE00<=0.1).",
    )
    p.add_argument(
        "--lut-samples",
        type=int,
        default=LUT_GATE_DEFAULT_RANDOM_SAMPLES,
        help="Number of seeded uniform random samples per view for LUT verification (default 100000).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    std_path = args.standards
    standards: dict[str, Any] | None = None
    if std_path is not None:
        standards = load_spectral_standards(std_path)
    else:
        auto_std = find_default_standards_path()
        if auto_std is not None:
            standards = load_spectral_standards(auto_std)

    if args.validate:
        raw = Path(args.validate).read_bytes()
        try:
            data, sha256 = load_strict_json_bytes(raw)
        except Exception as exc:
            print(f"INVALID ({args.validate}): {exc}", file=sys.stderr)
            return 1
        errors = validate_stock_dict(data, standards=standards)
        if errors:
            print(f"INVALID ({args.validate}): {len(errors)} error(s):", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1
        out_info: dict[str, Any] = {
            "valid": True,
            "file": args.validate,
            "sha256": sha256,
            "id": data["id"],
            "name": data["name"],
            "medium": data["medium"],
            "model_type": data["model"]["type"],
            "grid": data["model"].get("grid"),
            "default_view": data["viewing"]["default"],
            "allowed_views": data["viewing"]["allowed"],
        }
        if args.check_optics:
            out_info["optics"] = verify_stock_optics(data, standards=standards)
        lut_failed = False
        if args.check_lut:
            lut_res = verify_lut_accuracy(
                data, standards=standards, num_random=args.lut_samples
            )
            out_info["lut_verification"] = lut_res
            if not lut_res["passed"]:
                out_info["valid"] = False
                lut_failed = True
        print(json.dumps(out_info, indent=2))
        return 1 if lut_failed else 0

    if args.from_spektrafilm:
        if standards is None:
            print(
                "ERROR: spectral_standards.json not found; pass --standards <path>.",
                file=sys.stderr,
            )
            return 2
        try:
            stock, report = import_from_spektrafilm(
                args.from_spektrafilm,
                standards,
                stock_id=args.stock_id,
                display_name=args.display_name,
                commit_sha=args.commit,
                grid=args.grid,
                beta_val=args.beta,
                auto_promote_grid=not args.no_auto_promote,
                lut_samples=args.lut_samples,
            )
        except (ValueError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    else:
        if not args.from_divere_cs:
            parser.error("--from-divere-cs is required when using --from-divere-curve")
        try:
            stock, report = import_from_divere(
                args.from_divere_curve,
                args.from_divere_cs,
                repair_monotonicity=args.repair_monotonicity,
                solve_gray=args.solve_gray,
                stock_id=args.stock_id,
                display_name=args.display_name,
                medium=args.medium,
                beta_val=args.beta,
                max_pchip_residual=args.divere_max_residual,
            )
        except (ValueError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    # Always validate generated stock before writing
    errors = validate_stock_dict(stock, standards=standards)
    if errors:
        print(f"INTERNAL VALIDATION FAILED ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    serialized = json.dumps(stock, indent=2, allow_nan=False) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized, encoding="utf-8", newline="\n")
        report["output"] = str(out_path)
        report["sha256"] = hashlib.sha256(out_path.read_bytes()).hexdigest()
        print(json.dumps(report, indent=2), file=sys.stderr)
    else:
        sys.stdout.write(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
