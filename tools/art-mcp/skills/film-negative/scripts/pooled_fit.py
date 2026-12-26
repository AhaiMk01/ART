# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=1.24"]
# ///
"""Pooled roll fit (NamiColor) of reference.md, "Pooled roll fit", steps 2-7.

    uv run pooled_fit.py picks.json [--flare R,G,B] [--slopes kR,kB]
                         [--prior kR,kB[,SD]] [--keep-light]
                         [--green DEN_G[,S_G]]
                         [--base R,G,B [--base-frame F] [--soft-toe [P]]]
                         [--matrix 9 values] [--color-matrix 9 values]
                         [--input-gain G] [--floor F] [--input-gamma GAMMA]
                         [--w W] [--black-mode open_linear|luminance_black|cineon_channel]
                         [--basis TEXT] [--json out.json]

picks.json:
    {"frames": {"<frame>": {
        "light": "sun",               # the scene light as the picture shows it; "sun" is read, see below
        "s": 1.0,                     # capture multiplier vs the reference scan exposure
        "searches": 1,                # times the frame was searched for neutrals (default 1)
        "squares": [{"material": "white paint", "object_id": "van",
                     "basis": "material" | "uniform_surface" | "uncertain" | "C",
                     "avg": [r, g, b], "sd": [r, g, b], "size": 32}, ...]}}}

`uniform_surface` spots (multiple brightness levels on one uniform matte
low-to-moderate saturation surface under one illuminant, sharing `object_id`
and optional `level`) contribute within-surface slope evidence via an
object-level nuisance intercept without affecting frame neutral offsets.

avg/sd: sample_spots at stage "source", in the processing basis.
--flare: veiling offset in source units (0..32767.5), subtracted before the log
(NamiColor Flare = value / 65535). --slopes: a preset for the same film and
basis; only offsets are fitted. --prior: when the slope is not set, weight the
roll's own slope, however few frames it comes from, by its error (`slope_error`)
against this prior and refit the offsets with the result.
Without --slopes or --prior an unset slope stops the run after the
checks: offsets, residuals and comparisons all depend on it. --green: green's
den_G (default 1) and shift s_G, to fold the result into NamiColor gains and
shifts (the master shift is green's, the channel shifts what red and blue differ
from it by; master gain and black 0, FitBase off); --base sets s_G instead,
anchoring green of the film base (or thinnest on-film area) at code 95 and
checking all 3 channels. It also says how much light a reading stands for: a
neutral close to the base shows the base's colour whatever lit it. Its offset is
read through the soft toe the frame is given, and it counts by the error it has
in light (`FilmBase.read`).

A frame's offset is its scene light, and the frames of a roll share film and
capture, not light: a frame with neutrals keeps the offset they give, with its
error, and no other frame moves it. `light` describes; only "sun" is read: the
subject lit by direct sun, known by its shadows, not by its colour. The
`material` neutrals of those frames give the film's offset in the light it is
made for (`sun_offset`). A frame without neutrals takes that, which is no evidence
about its own light; with no such frame in the roll its offset is unknown.
With --base, a frame whose neutrals all lie so close to the base that they tell
its light worse than the sun offset does takes it too (`FilmBase.tells_light`).
--keep-light: every frame takes the sun offset, so all scene light keeps its
colour.

With --base each channel runs into the base through a soft toe, as film does
(--soft-toe, a curve under open_linear); --black-mode luminance_black takes the
base's light off instead, --black-mode open_linear neither. Without --base:
open_linear.
The JSON carries strict RFC-8259 numbers (no NaN/Infinity), a reproducibility
manifest, clean typed `edit_profile` payloads (`adjustments.film_negative` with
explicit curve and matrix resets), and separate `diagnostics`.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from namicolor import (
    BLACK_MODES,
    CODES,
    CODES_PER_DECADE,
    DEFAULT_FLOOR,
    DEFAULT_W,
    SOFT_TOE_DEFAULT_P,
    SOFT_TOE_P_RANGE,
)
from namicolor_fold import (
    G_CINEON,
    NAME,
    Processing,
    Target,
    anchor,
    fold,
    require_finite,
    require_positive,
)

SIG_MODEL = 0.008  # model floor, D
N_CAP = 64  # cap on independent pixels per square (texture is correlated)
C_HUBER = 1.345
SPAN = 0.3  # "two levels well apart" in D_G
SPAN_CURV = 0.5  # material span needed for the nonlinearity check
TOL, TOL_SAME = 25.0, 15.0  # mD: different materials / one material, similar D_G
MIN_BOOT_VALID_FRAC = 0.5
RB = (0, 2)  # the channels a fit has: red and blue against green

NONLINEARITY_CAUSES = [
    "H&D toe/shoulder nonlinearity",
    "unverified scanner TRC",
    "mixed or non-neutral materials",
    "optical veiling flare",
]
FLARE_CAVEAT = (
    "Do not blindly refit with --flare: subtracting excess flare pushes "
    "dense-negative pixels (positive highlights) toward TransmissionFloor, "
    "brightening and distorting highlights."
)

SUN = "sun"
"""The `light` of a frame whose subject is lit by direct sun."""
NEUTRAL_SD = {0: 0.008, 2: 0.013}
"""How far, in D of red and blue, one well exposed neutral lies from the others of its frame: measured on 8 pick
sets of 5 rolls. Closer to the base it means `light_error` times as much."""
SLOPE_SD = {0: (0.011, 0.042), 2: (0.021, 0.065)}
"""Red's and blue's two sources of error in a slope (`slope_error`): one neutral off its frame's line, in D, and one
frame's slope off the film's. Measured on 10 pick sets of 5 rolls, as what the slope of 1-4 of a roll's frames misses
that of its other frames by."""
PRIOR_SD = 0.15
"""How far a prior from another film may lie from this one's slope, unless --prior says otherwise."""
SUN_SD = {0: 0.030, 2: 0.047}
"""How far the sun offset lies from what a frame in any other light gets from its own well exposed neutrals: measured
on the same rolls. A frame's own offset has to be better than this to be worth having."""


class FitError(ValueError):
    """The picks do not carry a fit as asked for."""


# ---- the evidence (step 2) ----


def load(path, proc: Processing | None = None):
    """Load observations with full 3x3 covariance (step 2), as densities under ``proc``.

    - `material`, `uncertain`, `C`: squares sharing `(basis, frame, object_id)`
      collapse to one object observation.
    - `uniform_surface`: multiple brightness levels on one uniform surface
      `(frame, object_id)` stay distinct observations (grouped by optional
      `level` if provided, otherwise one observation per square) so each
      surface contributes within-surface slope evidence via its own intercept.
    """
    proc = proc or Processing()
    with open(path, encoding="utf-8") as fh:
        frames = json.load(fh)["frames"]
    groups, meta = {}, {}
    for f, fr in frames.items():
        s = require_positive(fr.get("s", 1.0), f"frames[{f}].s")
        searches = int(fr.get("searches", 1))
        if searches < 0:
            raise ValueError(f"frames[{f}].searches must be >= 0 (got {searches!r})")
        meta[f] = dict(light=fr.get("light", "?"), s=s, searches=searches)
        comp_d = proc.capture_density(s)
        for sq_idx, q in enumerate(fr.get("squares", [])):
            raw_avg = [float(v) for v in q["avg"]]
            raw_sd = [float(v) for v in q["sd"]]
            t_lin = []
            dt_dv = []
            for v, fl in zip(raw_avg, proc.flare, strict=True):
                if not math.isfinite(v) or v <= 0.0:
                    break
                x = v / 65535.0
                if proc.input_gamma != 1.0:
                    t = (x ** proc.input_gamma) - fl / 65535.0
                    deriv = proc.input_gamma * (x ** (proc.input_gamma - 1.0)) / 65535.0
                else:
                    t = x - fl / 65535.0
                    deriv = 1.0 / 65535.0
                if t <= 0.0:
                    break
                t_lin.append(max(t, proc.floor))
                dt_dv.append(deriv)
            if len(t_lin) < 3:
                continue
            n = min(max(int(q.get("size", 32)), 1) ** 2, N_CAP)
            D = proc.density(raw_avg) + comp_d
            sd_raw = np.array([
                abs(raw_sd[c]) * dt_dv[c] / (t_lin[c] * math.log(10.0)) / math.sqrt(n)
                for c in range(3)
            ], dtype=np.float64)
            cov_raw = np.diag(sd_raw ** 2)
            cov = (proc.matrix @ cov_raw @ proc.matrix.T) if proc.matrix is not None else cov_raw
            basis = q["basis"]
            obj = q.get("object_id") or q.get("material", "?")
            if basis == "uniform_surface":
                lvl = q.get("level")
                level_key = str(lvl) if lvl is not None else f"#{sq_idx}"
                level_label = str(lvl) if lvl is not None else (q.get("label") or f"#{sq_idx}")
                key = (basis, f, obj, level_key)
            else:
                level_label = None
                key = (basis, f, obj, None)
            groups.setdefault(key, []).append((D, cov, q.get("material", "?"), level_label))
    rows = {"material": [], "uniform_surface": [], "uncertain": [], "C": []}
    for (basis, f, obj, _level_key), qs in groups.items():
        m = len(qs)
        # Consistent variance of the mean of `m` squares: sum(cov_i) / m^2
        cov_mean = np.sum([q[1] for q in qs], axis=0) / float(m * m)
        sd_mean = np.sqrt(np.maximum(np.diag(cov_mean), 0.0))
        row = dict(
            basis=basis,
            frame=f,
            obj=obj,
            material=qs[0][2],
            n=m,
            D=np.mean([q[0] for q in qs], axis=0),
            sd=sd_mean,
            cov=cov_mean,
        )
        if qs[0][3] is not None:
            row["level"] = qs[0][3]
        rows.setdefault(basis, []).append(row)
    return rows, meta


def intercept_group(r):
    """Fixed-effects intercept group key for slope estimation.

    Neutral rows share one intercept per frame; `uniform_surface` rows share
    an independent nuisance intercept per `(frame, object_id)` surface.
    """
    if r.get("basis") == "uniform_surface":
        return ("surface", r["frame"], r["obj"])
    return ("frame", r["frame"])


def var(r, c, k):
    """Exact variance of `D_c - k * D_G`, including `-2 * k * Cov(c, G)` when matrix covariance is present."""
    cov = r.get("cov")
    if cov is not None:
        v = float(cov[c, c] + (k * k) * cov[1, 1] - 2.0 * k * cov[c, 1])
        return max(v, 0.0) + SIG_MODEL ** 2
    return float(r["sd"][c] ** 2 + (k * r["sd"][1]) ** 2 + SIG_MODEL ** 2)


@dataclass(frozen=True)
class FilmBase:
    """The film base, and what a density above it says about light."""

    density: np.ndarray
    """The base's D per channel."""
    decades: float
    """Decades of light per D of green, as rendered."""
    toe: float | None = None
    """Sharpness P of the soft toe the frames are given; None without one."""

    def shows_light(self, r) -> bool:
        """Whether every channel of a row lies above the base by more than its error (90 %)."""
        above = r["D"] - self.density
        return bool(np.all(above > 1.645 * np.sqrt(np.square(r["sd"]) + SIG_MODEL ** 2)))

    def read(self, r, c, k) -> tuple[float, float, float]:
        """A row's offset in channel ``c`` at slope ``k``, and how many times larger than the error of its
        densities the error of that offset is, and that of the light it stands for.

        With a toe the offset is the one that renders the row neutral through it. A row that shows no
        light has none to undo the toe with: it keeps the straight line's, with its error in light."""
        green = self.decades * float(r["D"][1] - self.density[1])
        straight = float(r["D"][c] - k * r["D"][1])
        if self.toe is None:
            return straight, 1.0, light_error(green)
        own = self.decades * float(r["D"][c] - self.density[c]) / k
        error = math.sqrt((light_error(green, self.toe) ** 2 + light_error(own, self.toe) ** 2) / 2.0)
        if not self.shows_light(r):
            return straight, 1.0, error
        bend = toe_drop(own, self.toe) - toe_drop(green, self.toe)
        return straight + k * bend / self.decades, error, error

    def tells_light(self, r, slopes) -> bool:
        """Whether a neutral says more about its frame's light than the sun offset, a guess, does."""
        return self.shows_light(r) and all(
            NEUTRAL_SD[c] * self.read(r, c, slopes[c])[2] < SUN_SD[c] for c in RB
        )


def light_error(decades, p=1.0):
    """How many times larger an error in density is in the light it stands for, ``decades`` of light over
    the film base: about 1 far above it, without limit towards it.

    What a layer received is what its density adds to the base, `(10^(p * decades) - 1)^(1 / p)`; ``p`` is the
    toe's sharpness, 1 for the base's light taken off."""
    decades = max(p * decades, 1e-6)  # at the base or under it: no light to read
    return -1.0 / math.expm1(-decades * math.log(10.0))


def toe_drop(decades, p):
    """How far the soft toe lies under the straight line, in decades: `log10(1 - 10^(-p * decades)) / p`."""
    return math.log10(-math.expm1(-p * decades * math.log(10.0))) / p


def read_offset(r, c, k):
    """`FilmBase.read` of a row whose film base is known; the straight line's offset of any other."""
    base = r.get("base")
    return base.read(r, c, k) if base else (float(r["D"][c] - k * r["D"][1]), 1.0, 1.0)


def informative_frames(rows, span=SPAN):
    """Frames carrying at least one intercept group with D_G span >= `span`."""
    by_group = {}
    for r in rows:
        by_group.setdefault(intercept_group(r), []).append(r)
    carry = set()
    for rs in by_group.values():
        dg = [r["D"][1] for r in rs]
        if max(dg) - min(dg) >= span:
            carry.add(rs[0]["frame"])
    return sorted(carry)


def checked_dg_range(rows, span=SPAN):
    """Min and max D_G over intercept groups carrying span >= `span`, or None."""
    by_group = {}
    for r in rows:
        by_group.setdefault(intercept_group(r), []).append(r)
    dg_all = []
    for rs in by_group.values():
        dg = [r["D"][1] for r in rs]
        if max(dg) - min(dg) >= span:
            dg_all.extend(dg)
    return [float(min(dg_all)), float(max(dg_all))] if dg_all else None


# ---- one channel's statistics ----


def slope_error(rows, c):
    """The error to expect of the slope ``rows`` give, infinite when no group has two levels.

    A resampling of so few frames as an unset slope has can't tell it. This is `SLOPE_SD`'s: the neutrals of a
    group miss its line, which counts less the wider they lie apart, and a frame's slope misses the film's."""
    levels = {}
    for r in rows:
        levels.setdefault(intercept_group(r), []).append(r["D"][1])
    spread = {}
    for (_, frame, *_), x in levels.items():
        spread[frame] = spread.get(frame, 0.0) + float(np.sum((np.array(x) - np.mean(x)) ** 2))
    total = sum(spread.values())
    if total <= 0.0:
        return float("inf")
    off_line, off_film = SLOPE_SD[c]
    return math.sqrt(off_line ** 2 / total + off_film ** 2 * sum((s / total) ** 2 for s in spread.values()))


def fit_channel(rows, c, k_fixed=None):
    """D_c = k * D_G + o_group, Huber-weighted (step 3).

    All multi-observation intercept groups (`material` frames and
    `uniform_surface` objects) contribute to `k`. Frame neutral offsets `offs`
    and `se` are computed strictly from non-`uniform_surface` rows.

    With ``k_fixed`` only the offsets, the scene light, are asked for, and each
    row gives the one `read_offset` reads from it, by its error in light.
    `se_reading` is the error of the offsets as read, without that.
    """
    x = np.array([r["D"][1] for r in rows], dtype=np.float64)
    y = np.array([r["D"][c] for r in rows], dtype=np.float64)
    as_read = as_light = np.ones(len(rows), dtype=np.float64)
    if k_fixed is not None:
        k_fixed = require_positive(k_fixed, "k_fixed")
        if rows:
            offset, as_read, as_light = np.array([read_offset(r, c, k_fixed) for r in rows], dtype=np.float64).T
            y = offset + k_fixed * x

    def variances(k):
        return np.array([var(r, c, k) for r in rows], dtype=np.float64) * as_light ** 2

    groups = sorted({intercept_group(r) for r in rows})
    by = {g: [i for i, r in enumerate(rows) if intercept_group(r) == g] for g in groups}
    multi = [g for g in groups if len(by[g]) >= 2]
    if k_fixed is not None:
        k = k_fixed
    else:
        if not multi:
            raise ValueError("no frame or uniform_surface has two observations; give --slopes")
        pairs = [(y[j] - y[i]) / (x[j] - x[i]) for g in multi for a, i in enumerate(by[g])
                 for j in by[g][a + 1:] if abs(x[j] - x[i]) > 0.05]
        k = float(np.median(pairs)) if pairs else 1.0
    rw = np.ones(len(rows), dtype=np.float64)
    scale = 1.0
    for _ in range(50):
        v = variances(k)
        w = rw / v
        stats = {}
        num = den = 0.0
        for g in multi:
            idx = by[g]
            xm, ym = np.average(x[idx], weights=w[idx]), np.average(y[idx], weights=w[idx])
            stats[g] = (xm, ym, w[idx].sum())
            num += float(np.sum(w[idx] * (x[idx] - xm) * (y[idx] - ym)))
            den += float(np.sum(w[idx] * (x[idx] - xm) ** 2))
        if k_fixed is None and den <= 0.0:
            raise ZeroDivisionError("zero within-group D_G variance")
        k_new = k if k_fixed is not None else num / den
        z = {}
        for g in multi:
            xm, ym, ws = stats[g]
            for i in by[g]:
                wi = 1.0 / v[i]
                h = wi / ws + (0.0 if k_fixed is not None else wi * (x[i] - xm) ** 2 / den)
                r = (y[i] - ym) - k_new * (x[i] - xm)
                z[i] = r / math.sqrt(v[i] * (1.0 - min(h, 0.95)))
        if z:
            scale = 1.4826 * float(np.median(np.abs(list(z.values())))) or 1.0
            for i, zi in z.items():
                u = abs(zi) / (C_HUBER * scale)
                rw[i] = 1.0 if u <= 1.0 else 1.0 / u
        done = abs(k_new - k) < 1e-8
        k = k_new
        if done and k_fixed is None:
            break
    w = np.maximum(rw, 1e-6) / variances(k)
    group_offs = {}
    for g in groups:
        idx = by[g]
        group_offs[g] = float(np.average(y[idx] - k * x[idx], weights=w[idx]))
    offs, se, se_reading = {}, {}, {}
    # Dispersion multiplier for SE never shrinks below 1.0 (the physical model floor SIG_MODEL).
    se_scale = max(scale, 1.0)
    neutral_frames = sorted({r["frame"] for r in rows if r.get("basis") != "uniform_surface"})
    for f in neutral_frames:
        idx = [i for i, r in enumerate(rows) if r["frame"] == f and r.get("basis") != "uniform_surface"]
        offs[f] = float(np.average(y[idx] - k * x[idx], weights=w[idx]))
        se[f] = se_scale * math.sqrt(1.0 / w[idx].sum())
        se_reading[f] = se_scale * math.sqrt(1.0 / sum(w[i] * (as_light[i] / as_read[i]) ** 2 for i in idx))
    return dict(k=k, offs=offs, se=se, se_reading=se_reading, group_offs=group_offs, rw=rw, scale=scale)


def bootstrap(rows, c, n=300, min_valid_frac=MIN_BOOT_VALID_FRAC):
    """Whole-frame bootstrap for slope uncertainty.

    Tracks failed resample rate and requires BOTH:
      - at least 3 informative frames (material D_G span >= SPAN), AND
      - at least `min_valid_frac` (default 50%) successful resamples
    before computing a finite `data_se`. Otherwise `data_se = inf` internally
    (serialized as JSON `null` with an explicit `data_se_reason`).
    """
    frames = sorted({r["frame"] for r in rows})
    carry = informative_frames(rows, span=SPAN)
    n_inf = len(carry)
    rng = np.random.default_rng(1)
    ks = []
    failed = 0
    for _ in range(n):
        if not frames:
            failed += 1
            continue
        pts = [dict(r, frame=f"{f}#{j}") for j, f in enumerate(rng.choice(frames, len(frames)))
               for r in rows if r["frame"] == f]
        try:
            k_val = fit_channel(pts, c)["k"]
            if math.isfinite(k_val):
                ks.append(k_val)
            else:
                failed += 1
        except (ValueError, ZeroDivisionError):
            failed += 1
    valid_frac = len(ks) / float(n) if n > 0 else 0.0
    failed_frac = failed / float(n) if n > 0 else 1.0
    boot_reason = None
    data_se_reason = None
    if ks and valid_frac >= min_valid_frac:
        lo, hi = (float(v) for v in np.percentile(ks, [5, 95]))
    else:
        lo, hi = float("nan"), float("nan")
        boot_reason = (
            f"bootstrap valid resample fraction {valid_frac:.2f} < {min_valid_frac:.2f}"
            if ks or failed
            else "no frames available for bootstrap"
        )
    if n_inf >= 3 and valid_frac >= min_valid_frac and math.isfinite(hi - lo):
        data_se = max((hi - lo) / 2.0 / 1.645, 1e-4)
    else:
        data_se = float("inf")
        if n_inf < 3:
            data_se_reason = f"fewer than 3 informative frames ({n_inf} < 3)"
        else:
            data_se_reason = boot_reason or "bootstrap interval undefined"
    return dict(
        lo=lo,
        hi=hi,
        valid_frac=valid_frac,
        failed_frac=failed_frac,
        n_informative=n_inf,
        data_se=data_se,
        boot_reason=boot_reason,
        data_se_reason=data_se_reason,
    )


def curvature(rows, c, off):
    """Step 4: quadratic nonlinearity check q of D_c = k D_G + q (D_G - 1.2)^2 + o_group.

    Guards empty sparse rolls (zero multi-observation groups), rank-deficient
    design matrices, and collinear quadratic columns (e.g. 2-level-per-group
    picks) before returning `(k, q, se)`.
    """
    groups = sorted({intercept_group(r) for r in rows})
    multi = [g for g in groups if sum(intercept_group(r) == g for r in rows) >= 2]
    if not multi:
        return None
    X_rows, Y_rows = [], []
    for r in rows:
        grp = intercept_group(r)
        if grp not in multi:
            continue
        lin = 65535.0 * 10.0 ** (-r["D"]) - np.array(off, dtype=np.float64)
        if lin.min() <= 1.0:
            return None
        D = -np.log10(lin / 65535.0)
        X_rows.append([D[1], (D[1] - 1.2) ** 2] + [float(grp == g) for g in multi])
        Y_rows.append(D[c])
    if not X_rows:
        return None
    X = np.asarray(X_rows, dtype=np.float64)
    Y = np.asarray(Y_rows, dtype=np.float64)
    if X.ndim != 2 or len(Y) <= X.shape[1] + 1:
        return None
    # Numerical rank check: never fit quadratic term on rank-deficient design
    if int(np.linalg.matrix_rank(X)) < X.shape[1]:
        return None
    # Independent quadratic support check: project q column orthogonal to [D_G, intercepts]
    q_col = X[:, 1]
    Z = np.delete(X, 1, axis=1)
    coef_z, *_ = np.linalg.lstsq(Z, q_col, rcond=None)
    q_perp = q_col - Z @ coef_z
    q_perp_norm = float(np.linalg.norm(q_perp))
    if q_perp_norm <= 1e-4 or q_perp_norm <= 1e-6 * max(float(np.linalg.norm(q_col)), 1.0):
        return None

    beta, *_ = np.linalg.lstsq(X, Y, rcond=None)
    res = Y - X @ beta
    s2 = float(res @ res) / (len(Y) - X.shape[1])
    try:
        cov_qq = float(np.linalg.inv(X.T @ X)[1, 1])
    except np.linalg.LinAlgError:
        return None
    if not (math.isfinite(cov_qq) and cov_qq >= 0.0):
        return None
    return float(beta[0]), float(beta[1]), float(math.sqrt(max(s2 * cov_qq, 0.0)))


def straighten(rows, c):
    """Diagnostic-only: positive additive offset in channel c that zeroes q, if any."""
    if not rows:
        return None
    lo, hi = 0.0, 0.95 * min(65535.0 * 10.0 ** (-r["D"][c]) for r in rows)

    def at(v):
        return curvature(rows, c, [v if i == c else 0.0 for i in range(3)])

    rl, rh = at(lo), at(hi)
    if not rl or not rh or np.sign(rl[1]) == np.sign(rh[1]):
        return None
    for _ in range(40):
        mid = (lo + hi) / 2.0
        rm = at(mid)
        if rm is None or np.sign(rm[1]) == np.sign(rl[1]):
            lo, rl = mid, rm or rl
        else:
            hi = mid
    r_end = at(lo)
    return (lo, r_end[0]) if r_end is not None else None


def bootstrap_basis_diff(mat_rows, surf_rows, c, inf_mat_count, inf_surf_count, n=200):
    """Paired whole-frame bootstrap for `k_surf - k_mat` to quantify cross-basis
    disagreement uncertainty while respecting within-frame correlation.

    Requires at least 2 informative frames in BOTH bases to avoid degenerate
    single-surface resamples where `k_surf` has zero bootstrap variance.
    """
    if inf_mat_count < 2 or inf_surf_count < 2:
        return dict(
            lo=float("nan"), hi=float("nan"), valid_frac=0.0,
            reason=f"fewer than 2 informative frames per basis (mat={inf_mat_count}, surf={inf_surf_count})",
        )
    all_frames = sorted({r["frame"] for r in mat_rows} | {r["frame"] for r in surf_rows})
    if len(all_frames) < 2:
        return dict(lo=float("nan"), hi=float("nan"), valid_frac=0.0, reason="fewer than 2 frames")
    rng = np.random.default_rng(1)
    diffs = []
    for _ in range(n):
        pick = rng.choice(all_frames, size=len(all_frames), replace=True)
        m_sub, s_sub = [], []
        for idx, fr in enumerate(pick):
            tag = f"{fr}#{idx}"
            m_sub += [dict(r, frame=tag) for r in mat_rows if r["frame"] == fr]
            s_sub += [dict(r, frame=tag) for r in surf_rows if r["frame"] == fr]
        try:
            km = float(fit_channel(m_sub, c)["k"])
            ks = float(fit_channel(s_sub, c)["k"])
        except (ValueError, ZeroDivisionError):
            continue
        if math.isfinite(km) and math.isfinite(ks):
            diffs.append(ks - km)
    valid_frac = len(diffs) / float(n)
    if valid_frac < MIN_BOOT_VALID_FRAC or not diffs:
        return dict(
            lo=float("nan"), hi=float("nan"), valid_frac=valid_frac,
            reason=f"only {100.0 * valid_frac:.0f}% valid paired resamples",
        )
    lo, hi = np.percentile(diffs, [5, 95])
    return dict(lo=float(lo), hi=float(hi), valid_frac=valid_frac, reason=None)


def sun_offset(fits, meta, mat, near_base=()):
    """Step 6: the film's offset in direct sun, from the `material` neutrals of the frames lit by it, or None.

    Each frame counts by its own error and by how much the frames differ, pooled over R and B. The frames
    ``near_base`` do not count."""
    neutral = {r["frame"] for r in mat} - set(near_base)
    frames = sorted(f for f, m in meta.items() if m["light"] == SUN and f in neutral)
    if not frames:
        return None
    offs = {c: np.array([fits[c]["offs"][f] for f in frames]) for c in RB}
    between = 0.0
    if len(frames) >= 2:
        # how much the frames differ, less what reading them adds; not less the error in light, which
        # is without limit near the base and would make any roll look like one light
        between = max(0.0, float(np.mean([
            np.var(offs[c], ddof=1) - np.mean([fits[c]["se_reading"][f] ** 2 for f in frames]) for c in RB
        ])))
    out: dict[str, Any] = dict(frames=frames)
    for c in RB:
        weights = np.array([1.0 / (between + fits[c]["se"][f] ** 2) for f in frames])
        out[NAME[c]] = dict(
            offset=float(np.average(offs[c], weights=weights)),
            se=float(1.0 / math.sqrt(weights.sum())),
            spread=float(np.std(offs[c], ddof=1)) if len(frames) >= 2 else None,
        )
    return out


def settle(fits, meta, sun, keep_light=False, near_base=()):
    """Step 6: each frame's final offset: its own neutrals', or without any the film's in direct sun.

    A frame ``near_base`` has neutrals that tell its light worse than the sun offset does, and takes that where
    there is one. With ``keep_light`` every frame takes the latter, and its scene light then shows as recorded."""
    out = {}
    for f, m in meta.items():
        o = out[f] = dict(light=m["light"])
        fitted = f in fits[0]["offs"]
        dim = f in near_base
        if fitted:
            for c in RB:
                o[NAME[c]] = dict(fit=fits[c]["offs"][f], se=fits[c]["se"][f], final=fits[c]["offs"][f])
            if sun and not dim:
                o["from_sun"] = [fits[c]["offs"][f] - sun[NAME[c]]["offset"] for c in RB]
        if keep_light:
            o.update(as_recorded=True, note="scene light as recorded: the sun offset")
        elif dim:
            o["near_base"] = True
            o["note"] = "neutrals too close to the film base to tell its light: " + (
                "the sun offset, no evidence of this frame's light" if sun else "no basis for its colour")
        elif not fitted:
            o["note"] = ("no neutrals: the sun offset, no evidence of this frame's light" if sun
                         else "no neutrals: offset unknown")
        if sun and (keep_light or dim or not fitted):
            for c in RB:
                o.setdefault(NAME[c], {})["final"] = sun[NAME[c]]["offset"]
    return out


# ---- the roll's fit, step by step ----


@dataclass
class RollFit:
    k: tuple[float, float] | None
    """Red's and blue's slope against green; None when neither the roll nor a preset or prior sets one."""
    offsets: dict[str, tuple[float, float] | None]
    """Per frame, red's and blue's final offset in D; None when neither it nor the sun gives one."""
    search_again: list[str]
    """Frames to search for neutrals once more before the slope may come from a prior."""
    report: dict[str, Any]
    """Every number of the fit, for the JSON."""


def fit_roll(
    rows: dict[str, list[dict]],
    meta: dict[str, dict],
    slopes: dict[int, float] | None = None,
    prior: tuple[dict[int, float], float] | None = None,
    keep_light: bool = False,
    base: FilmBase | None = None,
    say: Callable[[str], Any] = lambda text: None,
) -> RollFit:
    """Fit a roll's evidence (`load`): steps 3-6 of reference.md, "Pooled roll fit".

    ``slopes`` fixes the slopes (channel 0 and 2), ``prior`` is `(slopes, sd)`,
    ``base`` the film base, where known. ``say`` gets the report line by line.
    Raises `FitError` when the evidence does not carry what is asked for.
    """
    if base:
        rows = {basis: [dict(r, base=base) for r in rs] for basis, rs in rows.items()}
    mat, surf, unc, cee = (rows[b] for b in ("material", "uniform_surface", "uncertain", "C"))
    lines = mat + surf  # what a slope may come from; never uncertain rows
    report: dict[str, Any] = dict(
        slopes={}, checks=[], frames={}, material=[], uniform_surface=[], residual_summary={},
        uncertain=[], C=[], weak=[],
    )
    weak = report["weak"]

    if slopes and prior:
        say("--prior ignored: --slopes fixes the slope")
        prior = None
    source, fits = first_fit(mat, surf, unc, slopes, prior, weak)
    say_counts(mat, surf, unc, cee, say)
    for text in weak:
        say(f"WEAK: {text}")

    carry = informative_frames(lines)
    checked = report["checked_D_G"] = checked_dg_range(lines)
    spread = {c: slope_spread(source, lines, c, fits[c]["k"], len(carry)) for c in RB}
    half = {c: (spread[c]["hi"] - spread[c]["lo"]) / 2.0 for c in RB}  # nan when undefined
    for c in RB:
        report["slopes"][NAME[c]] = slope_entry(source, fits[c], spread[c])
    if mat and surf:
        for c in RB:
            entry = compare_bases(mat, surf, c, weak, say)
            if entry:
                report["slopes"][NAME[c]]["by_basis"] = entry

    reasons = report["checks"] = (
        [] if source == "preset" else slope_doubts(source, mat, lines, unc, fits, spread, half, len(carry))
    )
    say_slopes(source, fits, spread, reasons, say)
    # A slope the roll does not set is not a value to read or to fit with: it is
    # shown as what the roll alone gives, and stands in for nothing below.
    unset = bool(reasons) and prior is None
    if unset:
        for c in RB:
            report["slopes"][NAME[c]].update(k=None, roll_k=float(fits[c]["k"]), slope_source="unset")

    again = report["search_again"] = frames_to_search_again(mat, surf, meta) if reasons else []
    if again:
        say(f"STEP 1 NOT DONE: the slope is not set and {len(again)} frame(s) without material "
            f"or uniform_surface slope evidence were searched once: {', '.join(again)}. Search each "
            "again for a light and a dark neutral (or a shaded uniform low-saturation surface) under "
            'one light, set its "searches" to 2 (with or without new squares), and refit before using --prior')

    if prior:
        combined = {}
        for c in RB:
            combined[c], sd = weigh_prior(
                source, c, fits[c]["k"], slope_error(lines, c), prior, bool(reasons), report["slopes"][NAME[c]], say
            )
            if reasons:
                half[c] = 1.645 * sd
        if reasons:
            fits = fit_channels(mat, surf, combined)

    if checked and not unset:
        say(f"slope checked over D_G {checked[0]:.2f}-{checked[1]:.2f} "
            f"(frames {', '.join(carry)}); outside it the line is extrapolated")
    report["curvature"] = {NAME[c]: axis_check(lines, c, say) for c in RB}

    if unset:
        report_unset(mat, surf, unc, meta, bool(again), report, say)
        return RollFit(k=None, offsets=dict.fromkeys(meta), search_again=again, report=report)

    lone = fit_uncertain_only(mat, unc, fits, report, say)
    near_base = near_base_frames(mat, unc, lone, fits)
    sun = report["sun_offset"] = sun_offset(fits, meta, mat, near_base)
    if keep_light and not sun:
        raise FitError(f'--keep-light: no frame with "light": "{SUN}" has material rows to take the sun offset from')
    say_sun(sun, say)
    final = settle(fits, meta, sun, keep_light, near_base)
    report_offsets(mat, unc, lone, checked, meta, fits, final, report, say)
    report_material(mat, fits, final, report, say)
    if surf:
        report_surfaces(surf, fits, report, say)
    report_uncertain(mat, unc, fits, half, report, say)
    if cee:
        report_light_only(cee, fits, final, report, say)
    return RollFit(
        k=(fits[0]["k"], fits[2]["k"]),
        offsets={f: (o["R"]["final"], o["B"]["final"]) if "R" in o else None for f, o in final.items()},
        search_again=again,
        report=report,
    )


def fit_channels(mat, surf, slopes=None):
    """Step 3 for red and blue: the slope from material rows and surfaces together (or as given in
    ``slopes``), then the offsets of each at that slope on their own, so that a surface's residuals
    never reach the neutrals' weights or errors."""
    fits = {}
    for c in RB:
        if slopes is None:
            joint = fit_channel(mat + surf, c)
            k, scale = float(joint["k"]), float(joint["scale"])
        else:
            k, scale = float(slopes[c]), None
        fit = fits[c] = dict(k=k, offs={}, se={}, se_reading={}, group_offs={}, rw=np.array([]), surf_rw=np.array([]))
        if mat:
            own = fit_channel(mat, c, k)
            fit.update({key: own[key] for key in ("offs", "se", "se_reading", "rw")})
            fit["group_offs"] = dict(own["group_offs"])
            scale = float(own["scale"]) if scale is None else scale
        fit["scale"] = 1.0 if scale is None else scale
        if surf:
            own = fit_channel(surf, c, k)
            fit["group_offs"].update(own["group_offs"])
            fit["surf_rw"] = own["rw"]
    return fits


def first_fit(mat, surf, unc, slopes, prior, weak):
    """Where the slope comes from ("roll", "preset" or "prior"), and the fit with it."""
    if not mat and not surf:
        if not (slopes or prior) or not unc:
            raise FitError("no material rows: give --slopes or --prior to fit offsets from the uncertain rows")
    if not mat and unc:
        weak.append("offsets from uncertain rows only")
    if slopes:
        return "preset", fit_channels(mat, surf, slopes)
    if not mat and not surf:
        weak.append("slope is the prior's: no material rows")
        return "prior", fit_channels(mat, surf, prior[0])
    try:
        return "roll", fit_channels(mat, surf)
    except (ValueError, ZeroDivisionError):
        if not prior:
            raise FitError("no frame or uniform_surface has two observations to carry a slope: "
                           "give --slopes or --prior") from None
    fits = fit_channels(mat, surf, prior[0])
    weak.append("slope is the prior's: no evidence in the picks")
    return "prior", fits


def say_counts(mat, surf, unc, cee, say):
    text = f"material objects {len(mat)} in {len({r['frame'] for r in mat})} frames; "
    if surf:
        text += (
            f"uniform_surface spots {len(surf)} "
            f"({len({intercept_group(r) for r in surf})} surface(s) in {len({r['frame'] for r in surf})} frames); "
        )
    say(text + f"uncertain {len(unc)}; C {len(cee)}")


def slope_spread(source, lines, c, k, n_informative):
    """How far the roll's evidence lets the slope move, as `bootstrap` gives it."""
    if source == "roll":
        return bootstrap(lines, c)
    if source == "preset":
        return dict(lo=float(k), hi=float(k), valid_frac=1.0, failed_frac=0.0, n_informative=n_informative,
                    data_se=0.0, boot_reason=None, data_se_reason=None)
    return dict(lo=float("nan"), hi=float("nan"), valid_frac=0.0, failed_frac=1.0, n_informative=n_informative,
                data_se=float("inf"), boot_reason="prior fallback: no multi-observation slope groups",
                data_se_reason="prior fallback: no slope evidence")


def slope_entry(source, fit, spread):
    known = math.isfinite(spread["lo"]) and math.isfinite(spread["hi"])
    entry = dict(
        k=float(fit["k"]),
        slope_source=source,
        boot90=[spread["lo"], spread["hi"]] if known else None,
        boot_valid_frac=float(spread["valid_frac"]),
        boot_failed_frac=float(spread["failed_frac"]),
        informative_frames=int(spread["n_informative"]),
        data_se=float(spread["data_se"]) if math.isfinite(spread["data_se"]) else None,
        scale=float(fit["scale"]),
        fixed=None if source == "roll" else source,
    )
    for key in ("boot_reason", "data_se_reason"):
        if spread[key]:
            entry[key] = spread[key]
    return entry


def compare_bases(mat, surf, c, weak, say):
    """The slope of the material rows alone against the surfaces' alone, or None when one has none."""
    n_mat, n_surf = len(informative_frames(mat)), len(informative_frames(surf))
    try:
        k_mat = float(fit_channel(mat, c)["k"])
        k_surf = float(fit_channel(surf, c)["k"])
    except (ValueError, ZeroDivisionError):
        return None
    boot = bootstrap_basis_diff(mat, surf, c, n_mat, n_surf)
    known = math.isfinite(boot["lo"]) and math.isfinite(boot["hi"])
    entry = dict(
        material=k_mat,
        uniform_surface=k_surf,
        diff=float(k_surf - k_mat),
        diff_boot90=[boot["lo"], boot["hi"]] if known else None,
        diff_boot_valid_frac=float(boot["valid_frac"]),
        material_informative_frames=n_mat,
        uniform_surface_informative_frames=n_surf,
    )
    if boot["reason"]:
        entry["diff_boot_reason"] = boot["reason"]
    interval = f" (diff 90% {boot['lo']:+.3f}..{boot['hi']:+.3f})" if known else ""
    say(f"  slope by basis {NAME[c]}: material {k_mat:.3f} ({n_mat} inf) "
        f"vs uniform_surface {k_surf:.3f} ({n_surf} inf){interval}")
    if n_mat >= 1 and n_surf >= 1 and abs(k_surf - k_mat) > 0.08:
        text = (
            f"k_{NAME[c]} disagrees between material ({k_mat:.3f}) and "
            f"uniform_surface ({k_surf:.3f}){interval}: check for saturated-surface crosstalk "
            "or mixed illuminant on shaded surfaces"
        )
        say(f"WARNING: {text}")
        weak.append(text)
    return entry


def slope_doubts(source, mat, lines, unc, fits, spread, half, n_informative):
    """Step 5: why the roll does not set its slope; empty when it does."""
    reasons = []
    if not lines:
        reasons.append("no material rows")
    elif n_informative < 3:
        reasons.append(f"only {n_informative} frame(s) with slope evidence at two levels {SPAN} D_G apart")
    if source != "roll":
        return reasons
    for c in RB:
        if spread[c]["valid_frac"] < MIN_BOOT_VALID_FRAC:
            reasons.append(f"k_{NAME[c]} bootstrap had only {100.0 * spread[c]['valid_frac']:.0f}% valid resamples")
        k = fits[c]["k"]
        movers = frames_moving_slope(lines, c, k, max(half[c], 0.02) if math.isfinite(half[c]) else 0.02)
        if movers:
            reasons.append(f"k_{NAME[c]} {k:.3f} moves without " + ", ".join(movers))
        reasons += uncertain_against_slope(mat, unc, c, k)
    return reasons


def frames_moving_slope(lines, c, k, tol):
    movers = []
    for fr in sorted({r["frame"] for r in lines}):
        try:
            without = fit_channel([r for r in lines if r["frame"] != fr], c)["k"]
        except (ValueError, ZeroDivisionError):
            continue
        if abs(without - k) > tol:
            movers.append(f"{fr} ({without:.3f})")
    return movers


def uncertain_against_slope(mat, unc, c, k):
    """Uncertain rows of three frames or more that all want the slope the same way."""
    side = {"low": set(), "high": set()}
    for u in unc:
        far = [m for m in mat if m["frame"] == u["frame"] and abs(m["D"][1] - u["D"][1]) >= SPAN]
        if not far:
            continue
        m = max(far, key=lambda m: abs(m["D"][1] - u["D"][1]))
        gap = u["D"][1] - m["D"][1]
        miss = 1000.0 * ((u["D"][c] - m["D"][c]) - k * gap)
        if abs(miss) > TOL:
            side["low" if miss / gap < 0 else "high"].add(u["frame"])
    return [
        f"uncertain rows in {len(side[way])} frames imply k_{NAME[c]} {way}er ({', '.join(sorted(side[way]))})"
        for way, other in (("low", "high"), ("high", "low"))
        if len(side[way]) >= 3 and not side[other]
    ]


def say_slopes(source, fits, spread, reasons, say):
    for c in RB:
        k, robust = fits[c]["k"], f"robust scale {fits[c]['scale']:.2f}"
        if source == "preset":
            say(f"k_{NAME[c]} {k:.3f}  (preset); {robust}")
            continue
        if source == "prior":
            say(f"k_{NAME[c]} {k:.3f}  (prior fallback); {robust}")
            continue
        lo, hi = spread[c]["lo"], spread[c]["hi"]
        text = f"frame-bootstrap 90% {lo:.3f}-{hi:.3f}" if math.isfinite(hi - lo) else "frame-bootstrap undefined"
        text += f" (valid {100.0 * spread[c]['valid_frac']:.0f}%, informative {spread[c]['n_informative']})"
        if reasons:
            say(f"k_{NAME[c]} not set; the roll alone gives {k:.3f}  {text}")
        else:
            say(f"k_{NAME[c]} {k:.3f}  {text}; {robust}")
    if reasons:
        say("slope NOT SET: " + "; ".join(reasons) + ". Take it from a preset (--slopes) "
            "and fit offsets only, or give --prior.")
    elif source != "preset":
        say("slope SET")


def frames_to_search_again(mat, surf, meta):
    """With the slope not set: the frames without slope evidence that were searched only once."""
    if len(meta) <= 1:
        return []
    groups = [intercept_group(r) for r in surf]
    seen = {r["frame"] for r in mat} | {g[1] for g in groups if groups.count(g) >= 2}
    return sorted(f for f in meta if f not in seen and meta[f]["searches"] < 2)


def weigh_prior(source, c, k_roll, se, prior, apply, entry, say):
    """The roll's slope and the prior's, each by its own spread: the combined slope and its sd. Only a
    slope the roll does not set (``apply``) is replaced by it; ``entry`` records either."""
    k0, sd0 = prior[0][c], prior[1]
    known = source != "prior" and math.isfinite(se)
    inv_data = 1.0 / (se ** 2) if known else 0.0
    inv_prior = 1.0 / (sd0 ** 2)
    k = (k_roll * inv_data + k0 * inv_prior) / (inv_data + inv_prior)
    sd = 1.0 / math.sqrt(inv_data + inv_prior)
    told = dict(prior=float(k0), prior_sd=float(sd0), roll_se=float(se) if known else None)
    if not apply:
        entry.update(slope_source="roll", **told, posterior_comparison=float(k), posterior_sd=float(sd),
                     posterior_applied=False)
        say(f"k_{NAME[c]} kept from the roll; the prior {k0:.3f} is "
            f"{abs(k_roll - k0) / math.hypot(se, sd0):.1f} sd away")
        return k, sd
    entry.update(
        k=float(k),
        roll_k=None if source == "prior" else float(k_roll),
        slope_source="prior_posterior" if known else "prior",
        **told,
        posterior=float(k),
        posterior_sd=float(sd),
        posterior_applied=True,
    )
    if known:
        say(f"k_{NAME[c]} {k:.3f} from the prior {k0:.3f} (sd {sd0:.3f}) and the roll's "
            f"{k_roll:.3f} (sd {se:.3f}); offsets refitted with it")
    else:
        say(f"k_{NAME[c]} {k:.3f} from the prior alone (sd {sd0:.3f}); offsets refitted with it")
    return k, sd


def axis_check(lines, c, say):
    """Step 4: whether the axis bends, tested on true slope rows only."""
    span = max(r["D"][1] for r in lines) - min(r["D"][1] for r in lines) if lines else 0.0
    bend = curvature(lines, c, [0.0, 0.0, 0.0]) if span >= SPAN_CURV else None
    if bend is None:
        if not lines:
            reason = "no true material or uniform_surface rows"
        elif span < SPAN_CURV:
            reason = f"span {span:.2f} D_G < {SPAN_CURV}"
        else:
            reason = "insufficient multi-object or full-rank quadratic support"
        say(f"axis {NAME[c]}: not tested ({reason})")
        return dict(tested=False, reason=reason)
    _, q, se = bend
    bent = bool((se > 0.0 and abs(q) > 2.5 * se) or (se == 0.0 and abs(q) > 1e-3))
    entry = dict(tested=True, q=float(q), se=float(se), bent=bent)
    if not bent:
        say(f"axis {NAME[c]}: q {q:+.3f} +- {se:.3f}  linear within tolerance")
        return entry
    entry.update(warning="nonlinearity", possible_causes=list(NONLINEARITY_CAUSES), flare_caveat=FLARE_CAVEAT)
    text = (
        f"WARNING: axis {NAME[c]} nonlinearity detected (q {q:+.3f} +- {se:.3f}) — "
        f"possible causes: {', '.join(NONLINEARITY_CAUSES)}. {FLARE_CAVEAT}"
    )
    straight = straighten(lines, c)
    if straight:
        entry.update(equiv_additive_offset=float(straight[0]), equiv_k=float(straight[1]))
        text += f" (diagnostic equiv. additive offset ~{straight[0]:.1f}, k~{straight[1]:.3f})"
    say(text)
    return entry


def fit_uncertain_only(mat, unc, fits, report, say):
    """Give frames with uncertain rows only their own weak offset at the roll's slope; their names."""
    lone = sorted({u["frame"] for u in unc} - set(fits[0]["offs"]))
    if not lone:
        return lone
    miss = []
    for u in unc:
        m = closest(u, mat)
        if m:
            miss += [(u["D"][c] - m["D"][c]) - fits[c]["k"] * (u["D"][1] - m["D"][1]) for c in RB]
    doubt = max(TOL / 1000.0, math.sqrt(float(np.mean(np.square(miss)))) if miss else 0.0)
    report["uncertain_doubt"] = float(doubt)
    say(f"frames with uncertain rows only ({', '.join(lone)}): own offsets, se includes "
        f"{1000 * doubt:.0f} mD for the material")
    for c in RB:
        own = fit_channel([u for u in unc if u["frame"] in lone], c, fits[c]["k"])
        for f in lone:
            fits[c]["offs"][f] = own["offs"][f]
            fits[c]["se"][f] = math.hypot(own["se"][f], doubt)
            fits[c]["se_reading"][f] = math.hypot(own["se_reading"][f], doubt)
    return lone


def near_base_frames(mat, unc, lone, fits):
    """The frames with neutrals none of which tells their light (`FilmBase.tells_light`)."""
    slopes = {c: fits[c]["k"] for c in RB}
    told = {}
    for r in mat + [u for u in unc if u["frame"] in lone]:
        told[r["frame"]] = told.get(r["frame"], False) or "base" not in r or r["base"].tells_light(r, slopes)
    return {f for f, tells in told.items() if not tells}


def closest(row, mat):
    """The material row of the same frame closest in density, or None."""
    same = [m for m in mat if m["frame"] == row["frame"]]
    return min(same, key=lambda m: abs(m["D"][1] - row["D"][1])) if same else None


# ---- the fit's report ----


def report_unset(mat, surf, unc, meta, again, report, say):
    say("\nrows (no fit): frame | basis | object | D_G")
    for basis, rs in (("material", mat), ("uniform_surface", surf), ("uncertain", unc)):
        for r in sorted(rs, key=lambda r: (r["frame"], r["D"][1])):
            say(f"  {r['frame']} | {basis} | {r['obj'][:36]} | {r['D'][1]:.2f}")
            if basis != "uncertain":
                level = dict(level=r.get("level")) if basis == "uniform_surface" else {}
                report[basis].append(dict(frame=r["frame"], obj=r["obj"], material=r["material"], **level,
                                          D_G=float(r["D"][1])))
    for fr in sorted(meta):
        report["frames"][fr] = dict(light=meta[fr]["light"], s=meta[fr]["s"], notes=["slope not set: no offset"])
    say("\noffsets, residuals, uncertain-row comparisons and NamiColor all depend on the slope: "
        "not printed. Rerun with --slopes or --prior" + (" after the second search" if again else ""))


def say_sun(sun, say):
    if not sun:
        say(f'sun offset: none, no frame with "light": "{SUN}" has material rows')
        return
    text = ", ".join(f"{ch} {1000 * sun[ch]['offset']:+.0f} +- {1000 * sun[ch]['se']:.0f}" for ch in "RB")
    if len(sun["frames"]) >= 2:
        text += f"; the frames differ by sd {1000 * sun['R']['spread']:.0f}, {1000 * sun['B']['spread']:.0f}"
    say(f"sun offset (mD): {text} ({len(sun['frames'])} frame(s): {', '.join(sun['frames'])})")


def report_offsets(mat, unc, lone, checked, meta, fits, final, report, say):
    say("\nframe | light | offset R, B (mD) | error R, B | from the sun offset R, B | final R, B | note")
    for fr in sorted(meta):
        o = final[fr]
        notes = [o.get("note", "")]
        if fr in fits[0]["offs"]:
            objs = [r for r in (unc if fr in lone else mat) if r["frame"] == fr]
            if len(objs) == 1 and "near_base" not in o:
                notes.append("weak: one object sets its offset")
            if not mat or fr in lone:
                notes.append("weak: uncertain rows only")
            elif checked and objs and min(r["D"][1] for r in objs) > checked[1]:
                notes.append("weak: neutrals only above the checked D_G range")
        notes = [n for n in notes if n]
        if "R" in o:
            own = "fit" in o["R"]
            columns = [
                " ".join(f"{1000 * o[ch]['fit']:+.0f}" for ch in "RB") if own else "-",
                " ".join(f"{1000 * o[ch]['se']:.3g}" for ch in "RB") if own else "-",
                " ".join(f"{1000 * v:+.0f}" for v in o["from_sun"]) if "from_sun" in o else "-",
                " ".join(f"{1000 * o[ch]['final']:+.0f}" for ch in "RB"),
            ]
        else:
            columns = ["-"] * 4
        say(" | ".join([fr, o["light"], *columns, "; ".join(notes)]))
        report["frames"][fr] = dict(o, s=meta[fr]["s"], notes=notes)


def read_residuals(row, fits, offset):
    """Red's and blue's distance in mD of a row from ``offset(c)``, as the fit reads the row (`read_offset`)."""
    return [float(1000.0 * (read_offset(row, c, fits[c]["k"])[0] - offset(c))) for c in RB]


def frame_residuals(row, fits, final):
    """A row's distance in mD from its frame's fitted offset, as the fit reads it, and that of its densities
    from the straight line through the final offset."""
    frame = row["frame"]
    line = [float(1000.0 * (row["D"][c] - fits[c]["k"] * row["D"][1] - final[frame][NAME[c]]["final"])) for c in RB]
    return read_residuals(row, fits, lambda c: fits[c]["offs"][frame]), line


def summary(rows_mD):
    """RMS and largest residual per channel."""
    per_channel = np.asarray(rows_mD, dtype=np.float64).T
    return {
        ch: {
            "fit_rms_mD": float(math.sqrt(np.mean(np.square(values)))),
            "fit_max_abs_mD": float(np.max(np.abs(values))),
        }
        for ch, values in zip("RB", per_channel, strict=True)
    }


def report_material(mat, fits, final, report, say):
    say("\nmaterial rows: frame | object | D_G | residual R, B (mD) | robust weight R, B"
        + (" | error in light R, B, times" if any("base" in r for r in mat) else ""))
    all_fit = []
    for i, r in sorted(enumerate(mat), key=lambda t: (t[1]["frame"], t[1]["D"][1])):
        w = [float(fits[c]["rw"][i]) for c in RB]
        fitted, left = frame_residuals(r, fits, final)
        in_light = [read_offset(r, c, fits[c]["k"])[2] for c in RB] if "base" in r else None
        all_fit.append(fitted)
        report["material"].append(dict(
            frame=r["frame"], obj=r["obj"], material=r["material"],
            D_G=float(r["D"][1]), resid_fit=fitted, resid_final=left, rw=w,
            **(dict(light_error=in_light) if in_light else {}),
        ))
        say(f"  {r['frame']} | {r['obj'][:36]:<36} | {r['D'][1]:.2f} | "
            f"{fitted[0]:+5.0f} {fitted[1]:+5.0f} | "
            f"{w[0]:.2f} {w[1]:.2f}" + (f" | {in_light[0]:.3g} {in_light[1]:.3g}" if in_light else "")
            + ("  <- low weight" if min(w) < 0.3 else ""))
    if not all_fit:
        return
    told = report["residual_summary"] = summary(all_fit)
    say(f"residual RMS (mD): R {told['R']['fit_rms_mD']:.1f}, B {told['B']['fit_rms_mD']:.1f}")


def report_surfaces(surf, fits, report, say):
    say("\nuniform_surface rows (slope only, per-surface intercept): "
        "frame | surface | level | D_G | fit resid R, B (mD) | robust weight R, B")
    all_fit = []
    for i, r in sorted(enumerate(surf), key=lambda t: (t[1]["frame"], t[1]["obj"], t[1]["D"][1])):
        group = intercept_group(r)
        fitted = read_residuals(r, fits, lambda c, group=group: fits[c]["group_offs"][group])
        w = [float(fits[c]["surf_rw"][i]) for c in RB]
        all_fit.append(fitted)
        report["uniform_surface"].append(dict(
            frame=r["frame"], obj=r["obj"], material=r["material"],
            level=r.get("level"), D_G=float(r["D"][1]), resid_fit=fitted, rw=w,
        ))
        say(f"  {r['frame']} | {r['obj'][:28]:<28} | {str(r.get('level') or '')[:12]:<12} | {r['D'][1]:.2f} | "
            f"{fitted[0]:+5.0f} {fitted[1]:+5.0f} | {w[0]:.2f} {w[1]:.2f}"
            + ("  <- low weight" if min(w) < 0.3 else ""))
    told = report["uniform_surface_residual_summary"] = summary(all_fit)
    say(f"uniform_surface residual RMS (mD): fit R {told['R']['fit_rms_mD']:.1f}, B {told['B']['fit_rms_mD']:.1f}")


def report_uncertain(mat, unc, fits, half, report, say):
    say("\nuncertain rows vs the closest material row of the frame (fit-free):")
    for u in sorted(unc, key=lambda r: (r["frame"], r["D"][1])):
        m = closest(u, mat)
        if m is None:
            say(f"  {u['frame']} | {u['obj'][:36]} | {u['D'][1]:.2f} | no material row in the frame")
            report["uncertain"].append(dict(frame=u["frame"], obj=u["obj"], verdict="no material row"))
            continue
        gap = float(abs(m["D"][1] - u["D"][1]))
        diff = [
            float(1000.0 * ((u["D"][c] - fits[c]["k"] * u["D"][1]) - (m["D"][c] - fits[c]["k"] * m["D"][1])))
            for c in RB
        ]
        tol = TOL_SAME if u["material"] == m["material"] else TOL
        if not (math.isfinite(half[0]) and math.isfinite(half[2])):
            verdict = "not comparable (slope uncertainty undefined)"
        elif max(1000.0 * half[c] * gap for c in RB) > tol / 3.0:
            verdict = "not comparable (gap too large for this slope)"
        elif max(abs(d) for d in diff) <= tol:
            verdict = f"agrees within {tol:.0f} (supports; does not clear the doubt alone)"
        else:
            verdict = "disagrees"
        say(f"  {u['frame']} | {u['obj'][:36]} | {u['D'][1]:.2f} vs {m['obj'][:24]} | gap {gap:.2f} | "
            f"{diff[0]:+4.0f} {diff[1]:+4.0f} mD | {verdict}")
        report["uncertain"].append(dict(frame=u["frame"], obj=u["obj"], vs=m["obj"], gap=gap,
                                        diff=diff, verdict=verdict))


def report_light_only(cee, fits, final, report, say):
    say("\nC rows (light only, never fitted): residual as the fit reads them / from the final line, mD "
        "(+B = more blue-record density = bluer light)")
    for r in sorted(cee, key=lambda r: (r["frame"], r["D"][1])):
        if r["frame"] not in fits[0]["offs"]:
            continue
        fitted, left = frame_residuals(r, fits, final)
        say(f"  {r['frame']} | {r['obj'][:36]} | {r['D'][1]:.2f} | "
            f"fit {fitted[0]:+5.0f} {fitted[1]:+5.0f} | final {left[0]:+5.0f} {left[1]:+5.0f}")
        report["C"].append(dict(frame=r["frame"], obj=r["obj"], resid=fitted, resid_final=left))


# ---- the command ----


def numbers(text):
    return [float(v) for v in text.split(",")]


def parse_matrix3x3(text, name="--matrix"):
    vals = numbers(text)
    if len(vals) != 9:
        raise ValueError(f"{name} requires 9 comma-separated values (got {len(vals)})")
    for i, v in enumerate(vals):
        require_finite(v, f"{name}[{i}]")
    return np.array(vals, dtype=np.float64).reshape(3, 3)


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("picks")
    ap.add_argument("--flare", default="0,0,0")
    ap.add_argument("--slopes", help="kR,kB preset: fit offsets only")
    ap.add_argument("--prior", help="kR,kB[,sd]: when the slope is not set, combine the roll's "
                    f"slope with this prior (sd default {PRIOR_SD}) and refit the offsets")
    ap.add_argument("--keep-light", action="store_true",
                    help="one rule for the whole roll: every frame takes the film's offset in direct sun, "
                    "so its scene light shows as recorded")
    ap.add_argument("--green", help="den_G[,s_G]: fold into NamiColor gains and shifts (den_G default 1)")
    ap.add_argument("--base", help="R,G,B source (0..65535) of the film base, or of the thinnest "
                    "on-film area: anchors base green at code 95 and checks all 3 channels")
    ap.add_argument("--base-frame", help="frame the --base sample comes from (its capture s)")
    ap.add_argument(
        "--soft-toe",
        nargs="?",
        const=SOFT_TOE_DEFAULT_P,
        default=None,
        type=float,
        metavar="P",
        help=(
            "sharpness P (range 0.5..20.0) of the base-anchored soft toe, HDCurveR/G/B under BlackMode=open_linear; "
            f"the default with --base, at P={SOFT_TOE_DEFAULT_P}, unless --black-mode is given; requires --base"
        ),
    )
    ap.add_argument("--matrix", help="NamiColor digital mask, 9 row-major values (Custom preset): "
                    "the fit aligns masked density with exact per-channel M@[1,1,1]*log10(s) compensation")
    ap.add_argument("--color-matrix", help="optional 3x3 linear colorimetric matrix (9 row-major values, "
                    "default identity) recorded in the manifest and output")
    ap.add_argument("--input-gain", type=float, default=None,
                    help=f"NamiColor input gain (default {G_CINEON} * den_G: scene-linear)")
    ap.add_argument("--floor", type=float, default=DEFAULT_FLOOR,
                    help=f"NamiColor TransmissionFloor (default {DEFAULT_FLOOR:.8g})")
    ap.add_argument("--input-gamma", type=float, default=1.0,
                    help="source transfer gamma override for unprofiled non-RAW scans (default 1.0)")
    ap.add_argument("--w", type=float, default=DEFAULT_W,
                    help=f"CineonReferenceWhite W (default {DEFAULT_W})")
    ap.add_argument("--black-mode", choices=BLACK_MODES, default=None,
                    help="NamiColor BlackMode, without a soft toe (default: open_linear, "
                    "with the soft toe if --base is given)")
    ap.add_argument("--basis", default=None,
                    help="processing basis label/JSON recorded in the reproducibility manifest")
    ap.add_argument("--json", help="write the full strict-JSON result here")
    return ap.parse_args(argv)


def parse_processing(a) -> Processing:
    return Processing(
        flare=numbers(a.flare),
        floor=require_positive(a.floor, "--floor"),
        input_gamma=require_positive(a.input_gamma, "--input-gamma"),
        w=require_positive(a.w, "--w"),
        matrix=parse_matrix3x3(a.matrix, "--matrix") if a.matrix else None,
        color_matrix=parse_matrix3x3(a.color_matrix, "--color-matrix") if a.color_matrix else np.eye(3),
        basis=a.basis,
    )


def parse_slopes(a):
    """`--slopes` and `--prior`, as `fit_roll` takes them."""
    slopes = prior = None
    if a.slopes:
        values = numbers(a.slopes)
        if len(values) != 2:
            raise ValueError("--slopes requires 2 comma-separated values: kR,kB")
        slopes = {0: require_positive(values[0], "slopes.kR"), 2: require_positive(values[1], "slopes.kB")}
    if a.prior:
        values = numbers(a.prior)
        if len(values) not in (2, 3):
            raise ValueError("--prior requires kR,kB[,sd]")
        k0 = {0: require_positive(values[0], "prior.kR"), 2: require_positive(values[1], "prior.kB")}
        prior = (k0, require_positive(values[2] if len(values) > 2 else PRIOR_SD, "prior.sd"))
    return slopes, prior


def check_choices(a, meta):
    """The options that depend on each other or on the picks."""
    if a.base_frame and a.base_frame not in meta:
        raise ValueError(f"--base-frame {a.base_frame!r} not found in picks frames")
    if a.soft_toe is not None:
        if not a.base:
            raise ValueError("--soft-toe requires --base R,G,B to anchor the unexposed film base")
        p = require_positive(a.soft_toe, "--soft-toe")
        if not (SOFT_TOE_P_RANGE[0] <= p <= SOFT_TOE_P_RANGE[1]):
            raise ValueError(f"--soft-toe sharpness P must be in [0.5, 20.0] (got {p!r})")
        if a.black_mode is not None and a.black_mode != "open_linear":
            raise ValueError(
                f"--soft-toe requires BlackMode=open_linear (got --black-mode {a.black_mode!r}); "
                "combining soft-toe HDCurve with luminance_black or cineon_channel double-subtracts shadows"
            )


def parse_target(a, proc: Processing, meta, black_mode) -> Target:
    """`--green` and `--base`: where green goes."""
    green = numbers(a.green or "1")
    if len(green) not in (1, 2):
        raise ValueError("--green takes den_G or den_G,s_G")
    den_g = require_positive(green[0], "den_G")
    gain = require_positive(a.input_gain, "--input-gain") if a.input_gain is not None else G_CINEON * den_g
    d_base = None
    if a.base:
        if len(green) > 1:
            raise ValueError("give s_G (--green den_G,s_G) or --base, not both")
        base = numbers(a.base)
        if len(base) != 3:
            raise ValueError("--base requires 3 comma-separated R,G,B values")
        d_base = proc.density(base) + proc.capture_density(meta[a.base_frame]["s"] if a.base_frame else 1.0)
        s_g = anchor(d_base, den_g, gain)
    elif len(green) > 1:
        s_g = require_finite(green[1], "s_G")
    else:
        raise ValueError("--green den_G needs s_G (den_G,s_G) or --base")
    return Target(den_g=den_g, s_g=s_g, input_gain=gain, black_mode=black_mode, soft_toe_p=a.soft_toe, d_base=d_base)


def main(argv=None):
    a = parse_args(argv)
    try:
        proc = parse_processing(a)
        slopes, prior = parse_slopes(a)
        if a.input_gain is not None:
            require_positive(a.input_gain, "--input-gain")
        rows, meta = load(a.picks, proc)
        check_choices(a, meta)
    except ValueError as exc:
        sys.exit(f"invalid parameter: {exc}")
    if a.base and a.black_mode is None and a.soft_toe is None:
        a.soft_toe = SOFT_TOE_DEFAULT_P
    black_mode = a.black_mode or "open_linear"

    try:
        target = parse_target(a, proc, meta, black_mode) if a.green or a.base else None
    except ValueError as exc:
        sys.exit(f"invalid fold parameter: {exc}")
    base = None
    if target is not None and target.d_base is not None:
        base = FilmBase(target.d_base, target.input_gain / target.den_g * CODES / CODES_PER_DECADE, target.soft_toe_p)

    try:
        fit = fit_roll(rows, meta, slopes=slopes, prior=prior, keep_light=a.keep_light, base=base, say=print)
    except FitError as exc:
        sys.exit(str(exc))
    manifest = dict(
        basis=proc.basis,
        matrix=(np.eye(3) if proc.matrix is None else proc.matrix).tolist(),
        color_matrix=proc.color_matrix.tolist(),
        floor=proc.floor,
        gamma=proc.input_gamma,
        W=proc.w,
        black_mode=black_mode,
        soft_toe_p=a.soft_toe,
        flare=[v / 65535.0 for v in proc.flare],
        flare_source=list(proc.flare),
    )
    if fit.k is not None:
        manifest["keep_light"] = a.keep_light
    result = dict(manifest=manifest, **fit.report)

    if fit.k is not None and target is not None:
        if fit.search_again:
            print("\nNamiColor: not printed: search the frames listed under STEP 1 NOT DONE again, then refit")
        else:
            if base:
                print(f"\nanchor: film base D_G {base.density[1]:.3f} at code 95 (BlackMode={black_mode}) "
                      f"-> s_G {target.s_g:.5f}")
            captures = {f: m["s"] for f, m in meta.items()}
            folded = fold(fit.k, fit.offsets, captures, proc, target, rows=rows, say=print)
            for f, settings in folded.frames.items():
                result["frames"][f].update(settings)
            result["weak"] += folded.weak
            result["no_offset"] = folded.no_offset

    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(result, indent=1, allow_nan=False))


if __name__ == "__main__":
    main()
