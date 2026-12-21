# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=1.24"]
# ///
"""Pooled roll fit (NamiColor) of reference.md, "Pooled roll fit", steps 2-7.

    uv run pooled_fit.py picks.json [--flare R,G,B] [--slopes kR,kB]
                         [--prior kR,kB[,SD]] [--keep-light GROUP]
                         [--green DEN_G[,S_G]]
                         [--base R,G,B [--base-frame F] [--soft-toe [P]]]
                         [--matrix 9 values] [--color-matrix 9 values]
                         [--input-gain G] [--floor F] [--input-gamma GAMMA]
                         [--w W] [--black-mode open_linear|luminance_black|cineon_channel]
                         [--basis TEXT] [--json out.json]

picks.json:
    {"frames": {"<frame>": {
        "light": "daylight",          # light group (scene light, never a capture setting)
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
roll's own slope (its frame-bootstrap spread, only when >=3 informative frames
and >=50% valid resamples) against this prior and refit the offsets with the
result. Without --slopes or --prior an unset slope stops the run after the
checks: offsets, residuals and comparisons all depend on it. --keep-light: the
"light as recorded" rule for the whole roll: every frame of another light group
takes GROUP's mean offset, so its scene light keeps its colour (frames of a
group with no neutrals have no offset otherwise). --green: green's den_G (default 1) and shift s_G, to fold the result
into NamiColor gains and shifts (the master shift is green's, the channel shifts
what red and blue differ from it by; master gain and black 0, FitBase off); --base
sets s_G instead, anchoring green of the film base (or thinnest on-film area) at
code 95 and checking all 3 channels under luminance_black. --black-mode defaults
to luminance_black when --base is given, open_linear otherwise.
The JSON carries strict RFC-8259 numbers (no NaN/Infinity), a reproducibility
manifest, clean typed `edit_profile` payloads (`adjustments.film_negative` with
explicit curve and matrix resets), and separate `diagnostics`.
"""

import argparse
import json
import math
import sys

import numpy as np

SIG_MODEL = 0.008  # model floor, D
N_CAP = 64  # cap on independent pixels per square (texture is correlated)
C_HUBER = 1.345
SPAN = 0.3  # "two levels well apart" in D_G
SPAN_CURV = 0.5  # material span needed for the nonlinearity check
TOL, TOL_SAME = 25.0, 15.0  # mD: different materials / one material, similar D_G
NAME = {0: "R", 1: "G", 2: "B"}
DEFAULT_FLOOR = 1.0 / 65535.0
DEFAULT_W = 0.9
MIN_BOOT_VALID_FRAC = 0.5
BLACK_MODES = ("open_linear", "luminance_black", "cineon_channel")
# Cineon: 0.002 D per code, decoded at 300 codes per decade (negative gamma
# 0.6), so input gain / den_G = 500 / 1023 gives a scene-linear positive
G_CINEON = round(500 / 1023, 4)
# The span of ART's NamiColor shift sliders, master and channel alike; art-mcp's range repeats it.
SHIFT_SPAN = 1.0

# The Y row of ART's Rec2020 working space, which is D50 (src/engine/iccmatrices.h): what
# BlackMode=luminance_black weighs the channels with (doProcessNamiColor in filmnegativeproc.cc).
LUM_W_REC2020 = np.array([0.2790177, 0.6753402, 0.0456377], dtype=np.float64)
LUM_W_REC2020 = LUM_W_REC2020 / float(np.sum(LUM_W_REC2020))
CINEON_SPAN = (685.0 - 95.0) / 300.0
CINEON_B = 10.0 ** (-CINEON_SPAN)
LN10 = math.log(10.0)
SOFT_TOE_DEFAULT_P = 2.5
SOFT_TOE_MAX_SLOPE_DEX_PER_D = 12.0  # <= ~0.40 EV per 0.01 D sub-base grain extrapolation cap
SOFT_TOE_OFFSETS_D = (
    0.012, 0.025, 0.045, 0.075, 0.12, 0.18,
    0.28, 0.45, 0.75, 1.15, 1.70, 2.40, 3.20,
)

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


def _require_pos_finite(val, name):
    v = float(val)
    if not (math.isfinite(v) and v > 0.0):
        raise ValueError(f"{name} must be finite and > 0 (got {val!r})")
    return v


def _require_finite(val, name):
    v = float(val)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite (got {val!r})")
    return v


def _is_valid_matrix_basis_json(text, expected_gamma=None):
    if not text or not isinstance(text, str):
        return False
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return False
    if not (
        isinstance(obj, dict)
        and obj.get("v") == 1
        and obj.get("color_space") in ("input", "working")
        and isinstance(obj.get("profile"), str)
        and isinstance(obj.get("source"), str)
        and bool(obj["source"])
    ):
        return False
    raw_g = obj.get("input_gamma")
    if raw_g is None:
        return False
    try:
        g_val = float(raw_g)
    except (ValueError, TypeError):
        return False
    if not (math.isfinite(g_val) and g_val > 0.0):
        return False
    if expected_gamma is not None and abs(g_val - float(expected_gamma)) > 1e-4:
        return False
    return True


def validate_flare(flare):
    if len(flare) != 3:
        raise ValueError(f"--flare requires 3 comma-separated values (got {len(flare)})")
    out = []
    for i, fl in enumerate(flare):
        v = _require_finite(fl, f"flare[{NAME[i]}]")
        if v < 0.0 or v > 0.5 * 65535.0:
            raise ValueError(
                f"flare[{NAME[i]}] must be in [0, {0.5 * 65535.0:.1f}] source units "
                f"(0..0.5 transmission fraction; got {v!r})"
            )
        out.append(v)
    return out


def parse_matrix3x3(text, name="--matrix"):
    vals = [float(v) for v in text.split(",")]
    if len(vals) != 9:
        raise ValueError(f"{name} requires 9 comma-separated values (got {len(vals)})")
    for i, v in enumerate(vals):
        _require_finite(v, f"{name}[{i}]")
    return np.array(vals, dtype=np.float64).reshape(3, 3)


def exposure_comp_density(s, matrix=None):
    """Per-channel masked-density shift for capture exposure multiplier `s`.

    If raw linear transmission scales by `s`, raw scan density shifts by
    `-log10(s) * [1, 1, 1]`, so masked density `0.7 + M (D - 0.7)` shifts by
    `-(M @ [1, 1, 1]) * log10(s)`. Adding `+(M @ [1, 1, 1]) * log10(s)`
    normalizes masked density back to the `s = 1` reference exposure.
    """
    s = _require_pos_finite(s, "s")
    row_sums = matrix @ np.ones(3, dtype=np.float64) if matrix is not None else np.ones(3, dtype=np.float64)
    return row_sums * math.log10(s)


def scan_density(avg, flare, matrix=None, floor=DEFAULT_FLOOR, input_gamma=1.0):
    """The density NamiColor aligns: input_gamma, flare removed, floor, then
    ART's digital mask `Dmask = 0.7 + M (D - 0.7)` when a matrix is present."""
    floor = _require_pos_finite(floor, "floor")
    if floor >= 1.0:
        raise ValueError(f"floor must be < 1.0 (got {floor!r})")
    input_gamma = _require_pos_finite(input_gamma, "input_gamma")
    d_raw = []
    for c, (v, fl) in enumerate(zip(avg, flare, strict=True)):
        v_f = _require_finite(v, f"avg[{NAME[c]}]")
        t = v_f / 65535.0
        if input_gamma != 1.0:
            t = math.copysign(abs(t) ** input_gamma, t)
        t -= fl / 65535.0
        if t <= 0.0:
            raise ValueError(f"non-positive transmission after flare in {NAME[c]} (avg={v_f}, flare={fl})")
        d_raw.append(-math.log10(max(t, floor)))
    D = np.array(d_raw, dtype=np.float64)
    return D if matrix is None else 0.7 + matrix @ (D - 0.7)


def load(path, flare, matrix=None, floor=DEFAULT_FLOOR, input_gamma=1.0):
    """Load observations with full 3x3 covariance (step 2).

    - `material`, `uncertain`, `C`: squares sharing `(basis, frame, object_id)`
      collapse to one object observation.
    - `uniform_surface`: multiple brightness levels on one uniform surface
      `(frame, object_id)` stay distinct observations (grouped by optional
      `level` if provided, otherwise one observation per square) so each
      surface contributes within-surface slope evidence via its own intercept.
    """
    flare = validate_flare(flare)
    floor = _require_pos_finite(floor, "floor")
    input_gamma = _require_pos_finite(input_gamma, "input_gamma")
    with open(path, encoding="utf-8") as fh:
        frames = json.load(fh)["frames"]
    groups, meta = {}, {}
    for f, fr in frames.items():
        s = _require_pos_finite(fr.get("s", 1.0), f"frames[{f}].s")
        searches = int(fr.get("searches", 1))
        if searches < 0:
            raise ValueError(f"frames[{f}].searches must be >= 0 (got {searches!r})")
        meta[f] = dict(light=fr.get("light", "?"), s=s, searches=searches)
        comp_d = exposure_comp_density(s, matrix)
        for sq_idx, q in enumerate(fr.get("squares", [])):
            raw_avg = [float(v) for v in q["avg"]]
            raw_sd = [float(v) for v in q["sd"]]
            t_lin = []
            dt_dv = []
            valid_sq = True
            for v, fl in zip(raw_avg, flare, strict=True):
                if not math.isfinite(v) or v <= 0.0:
                    valid_sq = False
                    break
                x = v / 65535.0
                if input_gamma != 1.0:
                    t = (x ** input_gamma) - fl / 65535.0
                    deriv = input_gamma * (x ** (input_gamma - 1.0)) / 65535.0
                else:
                    t = x - fl / 65535.0
                    deriv = 1.0 / 65535.0
                if t <= 0.0:
                    valid_sq = False
                    break
                t_lin.append(max(t, floor))
                dt_dv.append(deriv)
            if not valid_sq:
                continue
            n = min(max(int(q.get("size", 32)), 1) ** 2, N_CAP)
            D = scan_density(raw_avg, flare, matrix, floor=floor, input_gamma=input_gamma) + comp_d
            sd_raw = np.array([
                abs(raw_sd[c]) * dt_dv[c] / (t_lin[c] * math.log(10.0)) / math.sqrt(n)
                for c in range(3)
            ], dtype=np.float64)
            cov_raw = np.diag(sd_raw ** 2)
            cov = (matrix @ cov_raw @ matrix.T) if matrix is not None else cov_raw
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


def fit_channel(rows, c, k_fixed=None):
    """D_c = k * D_G + o_group, Huber-weighted (step 3).

    All multi-observation intercept groups (`material` frames and
    `uniform_surface` objects) contribute to `k`. Frame neutral offsets `offs`
    and `se` are computed strictly from non-`uniform_surface` rows.
    """
    groups = sorted({intercept_group(r) for r in rows})
    by = {g: [i for i, r in enumerate(rows) if intercept_group(r) == g] for g in groups}
    multi = [g for g in groups if len(by[g]) >= 2]
    x = np.array([r["D"][1] for r in rows], dtype=np.float64)
    y = np.array([r["D"][c] for r in rows], dtype=np.float64)
    if k_fixed is not None:
        k = _require_pos_finite(k_fixed, "k_fixed")
    else:
        if not multi:
            raise ValueError("no frame or uniform_surface has two observations; give --slopes")
        pairs = [(y[j] - y[i]) / (x[j] - x[i]) for g in multi for a, i in enumerate(by[g])
                 for j in by[g][a + 1:] if abs(x[j] - x[i]) > 0.05]
        k = float(np.median(pairs)) if pairs else 1.0
    rw = np.ones(len(rows), dtype=np.float64)
    scale = 1.0
    for _ in range(50):
        v = np.array([var(r, c, k) for r in rows], dtype=np.float64)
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
    v = np.array([var(r, c, k) for r in rows], dtype=np.float64)
    w = np.maximum(rw, 1e-6) / v
    group_offs = {}
    for g in groups:
        idx = by[g]
        group_offs[g] = float(np.average(y[idx] - k * x[idx], weights=w[idx]))
    offs, se = {}, {}
    # Dispersion multiplier for SE never shrinks below 1.0 (the physical model floor SIG_MODEL).
    se_scale = max(scale, 1.0)
    neutral_frames = sorted({r["frame"] for r in rows if r.get("basis") != "uniform_surface"})
    for f in neutral_frames:
        idx = [i for i, r in enumerate(rows) if r["frame"] == f and r.get("basis") != "uniform_surface"]
        offs[f] = float(np.average(y[idx] - k * x[idx], weights=w[idx]))
        se[f] = se_scale * math.sqrt(1.0 / w[idx].sum())
    return dict(k=k, offs=offs, se=se, group_offs=group_offs, rw=rw, scale=scale)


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


def pchip_slopes(xs, ys):
    """Fritsch-Carlson shape-preserving cubic Hermite knot derivatives
    (exact match to ART's `filmnegativeproc.cc` PchipCurve)."""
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
    d0 = ((2.0 * h[0] + h[1]) * delta[0] - h[0] * delta[1]) / (h[0] + h[1])
    if d0 * delta[0] <= 0.0:
        d0 = 0.0
    elif delta[0] * delta[1] < 0.0 and abs(d0) > 3.0 * abs(delta[0]):
        d0 = 3.0 * delta[0]
    d[0] = d0
    dm = ((2.0 * h[-1] + h[-2]) * delta[-1] - h[-1] * delta[-2]) / (h[-1] + h[-2])
    if dm * delta[-1] <= 0.0:
        dm = 0.0
    elif delta[-1] * delta[-2] < 0.0 and abs(dm) > 3.0 * abs(delta[-1]):
        dm = 3.0 * delta[-1]
    d[-1] = dm
    return d


def pchip_eval(xs, ys, xq):
    """Evaluate Fritsch-Carlson PCHIP with exact linear endpoint extrapolation."""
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
        hi_i = h[idx]
        t = (xm - xs[idx]) / hi_i
        t2 = t * t
        t3 = t2 * t
        out[mid] = (
            (2.0 * t3 - 3.0 * t2 + 1.0) * ys[idx]
            + (t3 - 2.0 * t2 + t) * hi_i * d[idx]
            + (-2.0 * t3 + 3.0 * t2) * ys[idx + 1]
            + (t3 - t2) * hi_i * d[idx + 1]
        )
    return float(out[0]) if scalar else out.reshape(xq_arr.shape)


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


def evaluate_base_anchor(
    d_base_ref,
    g,
    gain,
    shift,
    comp_vec,
    color_matrix,
    w_ref,
    black_mode,
    hd_curves=None,
):
    """Evaluate all 3 channels of `--base` after final offsets under exact ART NamiColor equations.

    When `hd_curves` is provided (soft-toe mode), evaluates the emitted PCHIP
    curves directly at `d_base_frame` (including bounded sub-base slope report)
    instead of the un-emitted linear gain/shift model.
    """
    log16 = math.log10(16.0)
    # In frame `fr`, raw masked base density is `d_base_ref - comp_d_fr`, and
    # `shift` includes `+g * comp_d_fr`, so the two cancel identically.
    d_base_frame = np.asarray(d_base_ref, dtype=np.float64) - np.asarray(comp_vec, dtype=np.float64) / float(g)
    c0 = float(w_ref) * CINEON_B / (1.0 - CINEON_B)

    if hd_curves is not None:
        h_vals = []
        end_slopes_ev = []
        for c, key in ((0, "hd_curve_r"), (1, "hd_curve_g"), (2, "hd_curve_b")):
            pts = hd_curves[key]
            ds = np.array([pt[0] for pt in pts], dtype=np.float64)
            hs = np.array([pt[1] for pt in pts], dtype=np.float64)
            h_vals.append(float(pchip_eval(ds, hs, float(d_base_frame[c]))))
            s0 = float(pchip_slopes(ds, hs)[0])
            end_slopes_ev.append(float(s0 * 0.01 / math.log10(2.0)))
        h = np.array(h_vals, dtype=np.float64)
        q = (300.0 * h + 685.0) / 1023.0
        ex = np.expm1((h + CINEON_SPAN) * LN10)
        e_lifted = c0 * (1.0 + ex)
        y_lifted = float(c0 * (1.0 + np.dot(LUM_W_REC2020, ex)))
        y_over_c0 = y_lifted / c0
        e_film = float(w_ref) * np.power(10.0, h)
        e_scene = np.asarray(color_matrix, dtype=np.float64) @ e_film
        return dict(
            mode="soft_toe_pchip",
            q=[float(v) for v in q],
            cineon_code=[float(1023.0 * v) for v in q],
            h=[float(v) for v in h],
            e_lifted_over_c0=[float(v / c0) for v in e_lifted],
            predicted_Y_lifted=float(y_lifted),
            predicted_Y_over_c0=float(y_over_c0),
            c0=float(c0),
            predicted_e_film=[float(v) for v in e_film],
            predicted_e_scene=[float(v) for v in e_scene],
            sub_base_slope_ev_per_0p01d=end_slopes_ev,
            decodes_black=False,
        )

    q0 = 1.0 + float(g) * (d_base_frame - log16)
    den = 1.0 - np.asarray(gain, dtype=np.float64)
    q = (q0 + np.asarray(shift, dtype=np.float64)) / den
    h = (1023.0 * q - 685.0) / 300.0
    ex = np.expm1((h + CINEON_SPAN) * LN10)
    e_lifted = c0 * (1.0 + ex)
    y_minus_c0 = float(c0 * np.dot(LUM_W_REC2020, ex))
    y_lifted = c0 + y_minus_c0
    y_over_c0 = y_lifted / c0

    if black_mode == "open_linear":
        e_film = float(w_ref) * np.power(10.0, h)
        decodes_black = False
    elif black_mode == "luminance_black":
        scale = (y_minus_c0 / y_lifted) if (y_minus_c0 > 0.0 and y_lifted > 0.0) else 0.0
        e_film = scale * e_lifted
        decodes_black = bool(y_lifted <= c0 * (1.0 + 1e-6))
    else:  # cineon_channel
        e_film = c0 * ex
        decodes_black = bool(np.all(e_film <= c0 * 1e-6))

    e_scene = np.asarray(color_matrix, dtype=np.float64) @ e_film
    return dict(
        mode="linear",
        q=[float(v) for v in q],
        cineon_code=[float(1023.0 * v) for v in q],
        h=[float(v) for v in h],
        e_lifted_over_c0=[float(v / c0) for v in e_lifted],
        predicted_Y_lifted=float(y_lifted),
        predicted_Y_over_c0=float(y_over_c0),
        c0=float(c0),
        predicted_e_film=[float(v) for v in e_film],
        predicted_e_scene=[float(v) for v in e_scene],
        decodes_black=decodes_black,
    )


def soft_toe_log10(h_raw, h_base, p):
    """Apply smooth 1-parameter H&D soft-toe anchored at `h_base`:

        E_soft = (10^(p * h_raw) - 10^(p * h_base))^(1/p)
        h_soft = h_raw + log(-expm1(-p * ln(10) * (h_raw - h_base))) / (p * ln(10))

    Asymptotically exact linear passthrough for `h_raw >> h_base`, with smooth
    per-channel roll-off to `E -> 0` as `h_raw -> h_base+` under `open_linear`.
    """
    p_val = _require_pos_finite(p, "soft_toe_p")
    h_arr = np.asarray(h_raw, dtype=np.float64)
    dh = h_arr - float(h_base)
    if np.any(dh <= 0.0):
        raise ValueError("soft_toe_log10 requires h_raw > h_base")
    x = p_val * LN10 * dh
    neg_expm1 = np.where(x >= 37.0, 1.0, -np.expm1(-x))
    return h_arr + np.log(np.maximum(neg_expm1, 1e-300)) / (p_val * LN10)


def build_soft_toe_curves(d_base_ref, g, gain, shift, comp_vec, p):
    """Build per-channel `[d, h]` PCHIP knot lists (`HDCurveR/G/B`) combining
    the frame's linear NamiColor line with a base-anchored soft toe (`p`) and a
    bounded-slope noise-aware anchor knot at `d_base_frame`.

    Gain and shift are baked into `HDCurve{R,G,B}`, so the emitted profile must
    use `NamiColorGain=[0,0,0]`, `NamiColorShift=[0,0,0]`, `BlackMode=open_linear`.
    """
    p_val = _require_pos_finite(p, "--soft-toe")
    if not (0.5 <= p_val <= 20.0):
        raise ValueError(f"--soft-toe sharpness p must be in [0.5, 20.0] (got {p_val!r})")
    log16 = math.log10(16.0)
    d_base_frame = np.asarray(d_base_ref, dtype=np.float64) - np.asarray(comp_vec, dtype=np.float64) / float(g)
    den = 1.0 - np.asarray(gain, dtype=np.float64)
    shift_arr = np.asarray(shift, dtype=np.float64)
    offsets = np.asarray(SOFT_TOE_OFFSETS_D, dtype=np.float64)
    curves = {}
    for c, key in ((0, "hd_curve_r"), (1, "hd_curve_g"), (2, "hd_curve_b")):
        d0 = float(d_base_frame[c])
        q0_b = 1.0 + float(g) * (d0 - log16)
        h_b = (1023.0 * ((q0_b + float(shift_arr[c])) / float(den[c])) - 685.0) / 300.0
        ds_pos = d0 + offsets
        q0 = 1.0 + float(g) * (ds_pos - log16)
        h_lin = (1023.0 * ((q0 + float(shift_arr[c])) / float(den[c])) - 685.0) / 300.0
        h_soft_pos = soft_toe_log10(h_lin, h_b, p_val)
        # Prepend bounded-slope anchor right at d0 so sub-base grain noise extrapolates
        # smoothly without steep slope cliffs while [d0, d0+3.20] stays strictly in-span.
        s_01 = float((h_soft_pos[1] - h_soft_pos[0]) / (offsets[1] - offsets[0]))
        s_tail = min(max(s_01, 1e-3), SOFT_TOE_MAX_SLOPE_DEX_PER_D)
        h_d0 = float(h_soft_pos[0] - s_tail * offsets[0])
        ds = np.concatenate([[d0], ds_pos])
        h_soft = np.concatenate([[h_d0], h_soft_pos])
        # Guarantee actual Fritsch-Carlson endpoint derivative <= SOFT_TOE_MAX_SLOPE_DEX_PER_D
        if len(ds) >= 3 and float(pchip_slopes(ds, h_soft)[0]) > SOFT_TOE_MAX_SLOPE_DEX_PER_D:
            h0 = ds[1] - ds[0]
            h1 = ds[2] - ds[1]
            delta1 = (h_soft[2] - h_soft[1]) / h1
            delta0_cap = (SOFT_TOE_MAX_SLOPE_DEX_PER_D * (h0 + h1) + h0 * delta1) / (2.0 * h0 + h1)
            h_soft[0] = h_soft[1] - max(1e-3, min((h_soft[1] - h_soft[0]) / h0, delta0_cap)) * h0
        curves[key] = [[float(d), float(h)] for d, h in zip(ds, h_soft, strict=True)]
    return curves, [float(v) for v in d_base_frame]


def shrink(fits, meta, frames_fit, keep=None):
    """Step 6: offsets toward the light-group mean, tau pooled over R and B.

    `keep` names the light group whose mean every frame of another group
    takes: its scene light then shows as recorded, with or without neutrals."""
    out = {}
    groups = {}
    for f, m in meta.items():
        groups.setdefault(m["light"], []).append(f)
    stats = {}
    for light, fs in groups.items():
        fitted = [f for f in fs if f in frames_fit]
        if not fitted:
            continue
        tau2 = 1e-6
        if len(fitted) >= 2:
            t = [float(np.var([fits[c]["offs"][f] for f in fitted], ddof=1))
                 - float(np.mean([fits[c]["se"][f] ** 2 for f in fitted])) for c in (0, 2)]
            tau2 = max(float(np.mean(t)), 1e-6)
        mean = {}
        for c in (0, 2):
            wts = [1.0 / (tau2 + fits[c]["se"][f] ** 2) for f in fitted]
            mean[c] = float(np.average([fits[c]["offs"][f] for f in fitted], weights=wts))
        stats[light] = (fitted, tau2, mean)
    if keep is not None and keep not in stats:
        raise ValueError(f"light group {keep!r} has no neutrals to take a mean from")
    for light, fs in groups.items():
        if keep is not None and light != keep:
            fitted = stats[light][0] if light in stats else []
            for f in fs:
                o = dict(light=light, as_recorded=keep,
                         note=f"scene light as recorded: the {keep} mean")
                for c in (0, 2):
                    o[NAME[c]] = dict(final=stats[keep][2][c], lam=0.0)
                    if f in fitted:
                        o[NAME[c]].update(fit=fits[c]["offs"][f], se=fits[c]["se"][f])
                out[f] = o
            continue
        if light not in stats:
            for f in fs:
                out[f] = dict(light=light, note="no neutrals in this light group: offset unknown")
            continue
        fitted, tau2, mean = stats[light]
        for f in fs:
            o = dict(light=light, tau=math.sqrt(tau2))
            if f not in fitted:
                o.update(note="no neutrals: light-group mean over the roll",
                         **{NAME[c]: dict(final=mean[c], lam=0.0) for c in (0, 2)})
            elif len(fitted) == 1:
                o.update(note="only frame under this light: keeps its fitted offset",
                         **{NAME[c]: dict(fit=fits[c]["offs"][f], final=fits[c]["offs"][f], lam=1.0,
                                          se=fits[c]["se"][f]) for c in (0, 2)})
            else:
                for c in (0, 2):
                    se2 = fits[c]["se"][f] ** 2
                    lam = tau2 / (tau2 + se2)
                    fit = fits[c]["offs"][f]
                    o[NAME[c]] = dict(fit=fit, final=mean[c] + lam * (fit - mean[c]), lam=lam,
                                      se=math.sqrt(se2))
            if f in fitted and len(fitted) >= 2:  # how far from the rest of its light, in D
                o["dev"] = [fits[c]["offs"][f] - float(np.median(
                    [fits[c]["offs"][g] for g in fitted if g != f])) for c in (0, 2)]
            out[f] = o
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("picks")
    ap.add_argument("--flare", default="0,0,0")
    ap.add_argument("--slopes", help="kR,kB preset: fit offsets only")
    ap.add_argument("--prior", help="kR,kB[,sd]: when the slope is not set, combine the roll's "
                    "slope with this prior (sd default 0.05) and refit the offsets")
    ap.add_argument("--keep-light", metavar="GROUP",
                    help="one rule for the whole roll: every frame of another light group takes "
                    "this group's mean offset, so its scene light shows as recorded")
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
            f"emit base-anchored 1-parameter soft-toe HDCurveR/G/B (default sharpness P={SOFT_TOE_DEFAULT_P}, "
            "range 0.5..20.0) under BlackMode=open_linear to suppress near-base shadow color casts; "
            "requires --base"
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
                    help="NamiColor BlackMode (default: luminance_black with --base, open_linear otherwise)")
    ap.add_argument("--basis", default=None,
                    help="processing basis label/JSON recorded in the reproducibility manifest")
    ap.add_argument("--json", help="write the full strict-JSON result here")
    a = ap.parse_args(argv)

    try:
        flare = validate_flare([float(v) for v in a.flare.split(",")])
        floor = _require_pos_finite(a.floor, "--floor")
        if floor >= 1.0:
            raise ValueError(f"--floor must be < 1.0 (got {floor!r})")
        input_gamma = _require_pos_finite(a.input_gamma, "--input-gamma")
        w_ref = _require_pos_finite(a.w, "--w")
        matrix = parse_matrix3x3(a.matrix, "--matrix") if a.matrix else None
        color_matrix = (parse_matrix3x3(a.color_matrix, "--color-matrix")
                        if a.color_matrix else np.eye(3, dtype=np.float64))
        preset_slopes = None
        if a.slopes:
            sv = [float(v) for v in a.slopes.split(",")]
            if len(sv) != 2:
                raise ValueError("--slopes requires 2 comma-separated values: kR,kB")
            preset_slopes = [_require_pos_finite(sv[0], "slopes.kR"),
                             _require_pos_finite(sv[1], "slopes.kB")]
        prior = None
        if a.prior:
            pv = [float(v) for v in a.prior.split(",")]
            if len(pv) not in (2, 3):
                raise ValueError("--prior requires kR,kB[,sd]")
            k0_r = _require_pos_finite(pv[0], "prior.kR")
            k0_b = _require_pos_finite(pv[1], "prior.kB")
            sd0 = _require_pos_finite(pv[2] if len(pv) > 2 else 0.05, "prior.sd")
            prior = ({0: k0_r, 2: k0_b}, sd0)
        if a.input_gain is not None:
            _require_pos_finite(a.input_gain, "--input-gain")
        rows, meta = load(a.picks, flare, matrix, floor=floor, input_gamma=input_gamma)
        if a.base_frame and a.base_frame not in meta:
            raise ValueError(f"--base-frame {a.base_frame!r} not found in picks frames")
        soft_toe_p = None
        if a.soft_toe is not None:
            if not a.base:
                raise ValueError("--soft-toe requires --base R,G,B to anchor the unexposed film base")
            soft_toe_p = _require_pos_finite(a.soft_toe, "--soft-toe")
            if not (0.5 <= soft_toe_p <= 20.0):
                raise ValueError(f"--soft-toe sharpness P must be in [0.5, 20.0] (got {soft_toe_p!r})")
            if a.black_mode is not None and a.black_mode != "open_linear":
                raise ValueError(
                    f"--soft-toe requires BlackMode=open_linear (got --black-mode {a.black_mode!r}); "
                    "combining soft-toe HDCurve with luminance_black or cineon_channel double-subtracts shadows"
                )
        lights = sorted({m["light"] for m in meta.values()})
        if a.keep_light is not None and a.keep_light not in lights:
            raise ValueError(f"--keep-light {a.keep_light!r} is not a light group of the picks "
                             f"({', '.join(lights)})")
    except ValueError as exc:
        sys.exit(f"invalid parameter: {exc}")

    if soft_toe_p is not None:
        black_mode = "open_linear"
    else:
        black_mode = a.black_mode or ("luminance_black" if a.base else "open_linear")
    mat_orig = rows["material"]
    surf_orig = rows["uniform_surface"]
    slope_orig = list(mat_orig) + list(surf_orig)
    mat, unc, cee = list(mat_orig), list(rows["uncertain"]), list(rows["C"])
    from_preset = preset_slopes is not None
    prior_fallback = False

    result = dict(
        manifest=dict(
            basis=a.basis,
            matrix=(matrix.tolist() if matrix is not None else np.eye(3, dtype=np.float64).tolist()),
            color_matrix=color_matrix.tolist(),
            floor=floor,
            gamma=input_gamma,
            W=w_ref,
            black_mode=black_mode,
            soft_toe_p=soft_toe_p,
            flare=[v / 65535.0 for v in flare],
            flare_source=list(flare),
        ),
        slopes={},
        checks=[],
        frames={},
        material=[],
        uniform_surface=[],
        residual_summary={},
        uncertain=[],
        C=[],
        weak=[],
    )
    P = print
    n_mat, n_surf, n_unc = len(mat_orig), len(surf_orig), len(unc)
    if from_preset and prior:
        P("--prior ignored: --slopes fixes the slope")

    k_fixed_map = {0: preset_slopes[0], 2: preset_slopes[1]} if from_preset else None
    fixed_label = "preset" if from_preset else None

    if not mat:
        if not surf_orig:
            if not (from_preset or prior) or not unc:
                sys.exit("no material rows: give --slopes or --prior to fit offsets from the uncertain rows")
            result["weak"].append("offsets from uncertain rows only")
            if not from_preset:
                # Uncertain rows NEVER set a slope, and this is prior_fallback (NOT from_preset!).
                prior_fallback = True
                fixed_label = "prior"
                k_fixed_map = dict(prior[0])
                result["weak"].append("slope is the prior's: no material rows")
        elif unc:
            result["weak"].append("offsets from uncertain rows only")

    def _fit_all(k_map):
        """Estimate pooled slope on `mat + surf_orig`, then refit neutral offsets
        and surface intercepts separately at fixed `k` so `uniform_surface`
        residuals/MAD scale never leak into neutral weights, SE, or shrinkage."""
        out_f = {}
        for c in (0, 2):
            if k_map is not None:
                k_use = float(k_map[c])
                slope_scale = 1.0
            else:
                sf_joint = fit_channel(slope_orig, c, None)
                k_use = float(sf_joint["k"])
                slope_scale = float(sf_joint["scale"])
            if mat:
                mf = fit_channel(mat, c, k_use)
                entry = dict(
                    k=k_use,
                    offs=mf["offs"],
                    se=mf["se"],
                    group_offs=dict(mf["group_offs"]),
                    rw=mf["rw"],
                    scale=float(mf["scale"]) if k_map is not None else slope_scale,
                    neutral_scale=float(mf["scale"]),
                )
            else:
                entry = dict(
                    k=k_use,
                    offs={},
                    se={},
                    group_offs={},
                    rw=np.array([], dtype=np.float64),
                    scale=slope_scale,
                    neutral_scale=1.0,
                )
            if surf_orig:
                sf_only = fit_channel(surf_orig, c, k_use)
                entry["group_offs"].update(sf_only["group_offs"])
                entry["surf_rw"] = sf_only["rw"]
            else:
                entry["surf_rw"] = np.array([], dtype=np.float64)
            out_f[c] = entry
        return out_f

    try:
        fits = _fit_all(k_fixed_map)
    except (ValueError, ZeroDivisionError):
        if not prior:
            sys.exit("no frame or uniform_surface has two observations to carry a slope: give --slopes or --prior")
        prior_fallback = True
        fixed_label = "prior"
        k_fixed_map = dict(prior[0])
        fits = _fit_all(k_fixed_map)
        result["weak"].append("slope is the prior's: no evidence in the picks")

    surf_groups = sorted({intercept_group(r) for r in surf_orig})
    count_line = f"material objects {n_mat} in {len({r['frame'] for r in mat_orig})} frames; "
    if n_surf:
        count_line += (
            f"uniform_surface spots {n_surf} "
            f"({len(surf_groups)} surface(s) in {len({r['frame'] for r in surf_orig})} frames); "
        )
    count_line += f"uncertain {n_unc}; C {len(cee)}"
    P(count_line)
    for w in result["weak"]:
        P(f"WEAK: {w}")

    # Step 5 informative-frame count is ALWAYS over true slope rows (`material` + `uniform_surface`), never `uncertain`.
    carry = informative_frames(slope_orig, span=SPAN)
    checked = checked_dg_range(slope_orig, span=SPAN)
    result["checked_D_G"] = checked

    half = {}
    boot_info = {}
    boot_text = {}
    for c in (0, 2):
        f = fits[c]
        if from_preset:
            lo = hi = float(f["k"])
            binfo = dict(
                lo=lo, hi=hi, valid_frac=1.0, failed_frac=0.0,
                n_informative=len(carry), data_se=0.0,
                boot_reason=None, data_se_reason=None,
            )
            half[c] = 0.0
        elif prior_fallback:
            lo = hi = float("nan")
            binfo = dict(
                lo=lo, hi=hi, valid_frac=0.0, failed_frac=1.0,
                n_informative=len(carry), data_se=float("inf"),
                boot_reason="prior fallback: no multi-observation slope groups",
                data_se_reason="prior fallback: no slope evidence",
            )
            half[c] = float("nan")
        else:
            binfo = bootstrap(slope_orig, c)
            lo, hi = binfo["lo"], binfo["hi"]
            half[c] = (hi - lo) / 2.0 if math.isfinite(hi - lo) else float("nan")
        boot_info[c] = binfo
        boot90_json = [lo, hi] if (math.isfinite(lo) and math.isfinite(hi)) else None
        data_se_json = float(binfo["data_se"]) if math.isfinite(binfo["data_se"]) else None
        slope_source = "preset" if from_preset else ("prior" if prior_fallback else "roll")
        slope_entry = dict(
            k=float(f["k"]),
            slope_source=slope_source,
            boot90=boot90_json,
            boot_valid_frac=float(binfo["valid_frac"]),
            boot_failed_frac=float(binfo["failed_frac"]),
            informative_frames=int(binfo["n_informative"]),
            data_se=data_se_json,
            scale=float(f["scale"]),
            fixed=fixed_label,
        )
        if binfo["boot_reason"]:
            slope_entry["boot_reason"] = binfo["boot_reason"]
        if binfo["data_se_reason"]:
            slope_entry["data_se_reason"] = binfo["data_se_reason"]
        result["slopes"][NAME[c]] = slope_entry

        boot_text[c] = (
            (f"frame-bootstrap 90% {lo:.3f}-{hi:.3f}" if math.isfinite(hi - lo) else "frame-bootstrap undefined")
            + f" (valid {100.0 * binfo['valid_frac']:.0f}%, informative {binfo['n_informative']})"
        )

    # Diagnostic cross-check when both material and uniform_surface carry slope evidence
    if mat_orig and surf_orig:
        inf_mat = informative_frames(mat_orig, span=SPAN)
        inf_surf = informative_frames(surf_orig, span=SPAN)
        for c in (0, 2):
            try:
                k_mat = float(fit_channel(mat_orig, c)["k"])
                k_surf = float(fit_channel(surf_orig, c)["k"])
            except (ValueError, ZeroDivisionError):
                continue
            bdiff = bootstrap_basis_diff(mat_orig, surf_orig, c, len(inf_mat), len(inf_surf))
            diff_boot90 = (
                [bdiff["lo"], bdiff["hi"]]
                if (math.isfinite(bdiff["lo"]) and math.isfinite(bdiff["hi"]))
                else None
            )
            bb_entry = dict(
                material=k_mat,
                uniform_surface=k_surf,
                diff=float(k_surf - k_mat),
                diff_boot90=diff_boot90,
                diff_boot_valid_frac=float(bdiff["valid_frac"]),
                material_informative_frames=len(inf_mat),
                uniform_surface_informative_frames=len(inf_surf),
            )
            if bdiff["reason"]:
                bb_entry["diff_boot_reason"] = bdiff["reason"]
            result["slopes"][NAME[c]]["by_basis"] = bb_entry
            ci_s = f" (diff 90% {bdiff['lo']:+.3f}..{bdiff['hi']:+.3f})" if diff_boot90 else ""
            P(f"  slope by basis {NAME[c]}: material {k_mat:.3f} ({len(inf_mat)} inf) "
              f"vs uniform_surface {k_surf:.3f} ({len(inf_surf)} inf){ci_s}")
            if len(inf_mat) >= 1 and len(inf_surf) >= 1 and abs(k_surf - k_mat) > 0.08:
                msg = (
                    f"k_{NAME[c]} disagrees between material ({k_mat:.3f}) and "
                    f"uniform_surface ({k_surf:.3f}){ci_s}: check for saturated-surface crosstalk "
                    "or mixed illuminant on shaded surfaces"
                )
                P(f"WARNING: {msg}")
                result["weak"].append(msg)

    # Step 5: is the slope set? (Always evaluated unless --slopes preset was given!)
    reasons = []
    if not from_preset:
        if not slope_orig:
            reasons.append("no material rows")
        elif len(carry) < 3:
            reasons.append(f"only {len(carry)} frame(s) with slope evidence at two levels {SPAN} D_G apart")
        if not prior_fallback:
            for c in (0, 2):
                if boot_info[c]["valid_frac"] < MIN_BOOT_VALID_FRAC:
                    reasons.append(
                        f"k_{NAME[c]} bootstrap had only {100.0 * boot_info[c]['valid_frac']:.0f}% valid resamples"
                    )
                k = fits[c]["k"]
                tol = max(half[c], 0.02) if math.isfinite(half[c]) else 0.02
                movers = []
                for fr in sorted({r["frame"] for r in slope_orig}):
                    try:
                        kf = fit_channel([r for r in slope_orig if r["frame"] != fr], c)["k"]
                    except (ValueError, ZeroDivisionError):
                        continue
                    if abs(kf - k) > tol:
                        movers.append(f"{fr} ({kf:.3f})")
                if movers:
                    reasons.append(f"k_{NAME[c]} {k:.3f} moves without " + ", ".join(movers))
                side = {"low": set(), "high": set()}
                for u in unc:
                    far = [m for m in mat_orig if m["frame"] == u["frame"] and abs(m["D"][1] - u["D"][1]) >= SPAN]
                    if not far:
                        continue
                    m = max(far, key=lambda m: abs(m["D"][1] - u["D"][1]))
                    gap = u["D"][1] - m["D"][1]
                    miss = 1000.0 * ((u["D"][c] - m["D"][c]) - k * gap)
                    if abs(miss) > TOL:
                        side["low" if miss / gap < 0 else "high"].add(u["frame"])
                for s_dir, o_dir in (("low", "high"), ("high", "low")):
                    if len(side[s_dir]) >= 3 and not side[o_dir]:
                        reasons.append(f"uncertain rows in {len(side[s_dir])} frames imply k_{NAME[c]} "
                                       f"{s_dir}er ({', '.join(sorted(side[s_dir]))})")
    # A slope the roll does not set is not a value to read or to fit with: it is
    # shown as what the roll alone gives, and stands in for nothing below.
    for c in (0, 2):
        f = fits[c]
        if from_preset:
            P(f"k_{NAME[c]} {f['k']:.3f}  (preset); robust scale {f['scale']:.2f}")
        elif prior_fallback:
            P(f"k_{NAME[c]} {f['k']:.3f}  (prior fallback); robust scale {f['scale']:.2f}")
        elif reasons:
            P(f"k_{NAME[c]} not set; the roll alone gives {f['k']:.3f}  {boot_text[c]}")
        else:
            P(f"k_{NAME[c]} {f['k']:.3f}  {boot_text[c]}; robust scale {f['scale']:.2f}")
    if not from_preset:
        P("slope " + ("NOT SET: " + "; ".join(reasons) + ". Take it from a preset (--slopes) "
                      "and fit offsets only, or give --prior." if reasons else "SET"))
    result["checks"] = reasons
    unset = bool(reasons) and not prior
    if unset:
        for c in (0, 2):
            result["slopes"][NAME[c]].update(k=None, roll_k=float(fits[c]["k"]), slope_source="unset")

    # Search gate: never bypassed by prior_fallback!
    research = []
    if reasons and len(meta) > 1:
        multi_surf_frames = {
            g[1] for g in surf_groups
            if sum(intercept_group(r) == g for r in surf_orig) >= 2
        }
        with_evidence = {r["frame"] for r in mat_orig} | multi_surf_frames
        research = sorted(f for f in meta if f not in with_evidence and meta[f]["searches"] < 2)
    result["search_again"] = research
    if research:
        P(f"STEP 1 NOT DONE: the slope is not set and {len(research)} frame(s) without material "
          f"or uniform_surface slope evidence were searched once: {', '.join(research)}. Search each "
          "again for a light and a dark neutral (or a shaded uniform low-saturation surface) under "
          'one light, set its "searches" to 2 (with or without new squares), and refit before using --prior')

    if prior and not from_preset:
        k0, sd0 = prior
        kp_map = {}
        for c in (0, 2):
            se = boot_info[c]["data_se"]
            kd = fits[c]["k"]
            inv_data = 0.0 if not math.isfinite(se) else 1.0 / (se ** 2)
            inv_prior = 1.0 / (sd0 ** 2)
            kp = (kd * inv_data + k0[c] * inv_prior) / (inv_data + inv_prior)
            post_sd = 1.0 / math.sqrt(inv_data + inv_prior)
            se_json = float(se) if math.isfinite(se) else None
            if reasons:
                kp_map[c] = kp
                half[c] = 1.645 * post_sd
                src_label = "prior" if (prior_fallback or not math.isfinite(se)) else "prior_posterior"
                result["slopes"][NAME[c]].update(
                    k=float(kp),
                    roll_k=float(kd) if not prior_fallback else None,
                    slope_source=src_label,
                    prior=float(k0[c]),
                    prior_sd=float(sd0),
                    data_se=se_json,
                    posterior=float(kp),
                    posterior_sd=float(post_sd),
                    posterior_applied=True,
                )
                if prior_fallback or not math.isfinite(se):
                    P(f"k_{NAME[c]} {kp:.3f} from prior {k0[c]:.3f} (sd {sd0:.3f}; data_se undefined); "
                      f"offsets refitted with it")
                else:
                    P(f"k_{NAME[c]} {kp:.3f} from the prior {k0[c]:.3f} (sd {sd0:.3f}) and the roll's "
                      f"{kd:.3f} (sd {se:.3f}); offsets refitted with it")
            else:
                result["slopes"][NAME[c]].update(
                    slope_source="roll",
                    prior=float(k0[c]),
                    prior_sd=float(sd0),
                    data_se=se_json,
                    posterior_comparison=float(kp),
                    posterior_sd=float(post_sd),
                    posterior_applied=False,
                )
                P(f"k_{NAME[c]} kept from the roll; the prior {k0[c]:.3f} is "
                  f"{abs(kd - k0[c]) / math.hypot(se, sd0):.1f} sd away")
        if reasons:
            fits = _fit_all(kp_map)

    if checked and not unset:
        P(f"slope checked over D_G {checked[0]:.2f}-{checked[1]:.2f} "
          f"(frames {', '.join(carry)}); outside it the line is extrapolated")

    # Step 4: nonlinearity check strictly on true slope rows (`material` + `uniform_surface`),
    # with sparse-roll and rank-deficiency guards.
    span = max(r["D"][1] for r in slope_orig) - min(r["D"][1] for r in slope_orig) if slope_orig else 0.0
    result["curvature"] = {}
    for c in (0, 2):
        r0 = curvature(slope_orig, c, [0.0, 0.0, 0.0]) if span >= SPAN_CURV else None
        if r0 is None:
            reason = (
                "no true material or uniform_surface rows"
                if not slope_orig
                else (
                    f"span {span:.2f} D_G < {SPAN_CURV}"
                    if span < SPAN_CURV
                    else "insufficient multi-object or full-rank quadratic support"
                )
            )
            result["curvature"][NAME[c]] = dict(tested=False, reason=reason)
            P(f"axis {NAME[c]}: not tested ({reason})")
            continue
        _, q, se = r0
        bent = bool((se > 0.0 and abs(q) > 2.5 * se) or (se == 0.0 and abs(q) > 1e-3))
        entry = dict(tested=True, q=float(q), se=float(se), bent=bent)
        if bent:
            entry["warning"] = "nonlinearity"
            entry["possible_causes"] = list(NONLINEARITY_CAUSES)
            entry["flare_caveat"] = FLARE_CAVEAT
            s_eq = straighten(slope_orig, c)
            if s_eq:
                entry["equiv_additive_offset"] = float(s_eq[0])
                entry["equiv_k"] = float(s_eq[1])
            line = (
                f"WARNING: axis {NAME[c]} nonlinearity detected (q {q:+.3f} +- {se:.3f}) — "
                f"possible causes: {', '.join(NONLINEARITY_CAUSES)}. {FLARE_CAVEAT}"
            )
            if s_eq:
                line += f" (diagnostic equiv. additive offset ~{s_eq[0]:.1f}, k~{s_eq[1]:.3f})"
        else:
            line = f"axis {NAME[c]}: q {q:+.3f} +- {se:.3f}  linear within tolerance"
        result["curvature"][NAME[c]] = entry
        P(line)

    def write_json():
        if a.json:
            with open(a.json, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(result, indent=1, allow_nan=False))

    if unset:
        P("\nrows (no fit): frame | basis | object | D_G")
        for basis, rs in (("material", mat_orig), ("uniform_surface", surf_orig), ("uncertain", unc)):
            for r in sorted(rs, key=lambda r: (r["frame"], r["D"][1])):
                P(f"  {r['frame']} | {basis} | {r['obj'][:36]} | {r['D'][1]:.2f}")
                if basis == "material":
                    result["material"].append(dict(frame=r["frame"], obj=r["obj"], material=r["material"],
                                                   D_G=float(r["D"][1])))
                elif basis == "uniform_surface":
                    result["uniform_surface"].append(dict(
                        frame=r["frame"], obj=r["obj"], material=r["material"],
                        level=r.get("level"), D_G=float(r["D"][1]),
                    ))
        for fr in sorted(meta):
            result["frames"][fr] = dict(light=meta[fr]["light"], s=meta[fr]["s"],
                                        notes=["slope not set: no offset"])
        P("\noffsets, residuals, uncertain-row comparisons and NamiColor all depend on the slope: "
          "not printed. Rerun with --slopes or --prior"
          + (" after the second search" if research else ""))
        write_json()
        return

    # Uncertain-only frames get their own weak offset at the roll's slope
    lone = sorted({u["frame"] for u in unc} - set(fits[0]["offs"]))
    if lone:
        miss = []
        for u in unc:
            same = [m for m in mat if m["frame"] == u["frame"]]
            if same:
                m = min(same, key=lambda m: abs(m["D"][1] - u["D"][1]))
                miss += [(u["D"][c] - m["D"][c]) - fits[c]["k"] * (u["D"][1] - m["D"][1]) for c in (0, 2)]
        doubt = max(TOL / 1000.0, math.sqrt(float(np.mean(np.square(miss)))) if miss else 0.0)
        result["uncertain_doubt"] = float(doubt)
        P(f"frames with uncertain rows only ({', '.join(lone)}): own offsets, se includes "
          f"{1000 * doubt:.0f} mD for the material")
        for c in (0, 2):
            fu = fit_channel([u for u in unc if u["frame"] in lone], c, fits[c]["k"])
            for f in lone:
                fits[c]["offs"][f] = fu["offs"][f]
                fits[c]["se"][f] = math.hypot(fu["se"][f], doubt)

    # Step 6: shrinkage
    try:
        sh = shrink(fits, meta, set(fits[0]["offs"]), keep=a.keep_light)
    except ValueError as exc:
        sys.exit(f"--keep-light: {exc}")
    result["manifest"]["keep_light"] = a.keep_light
    P("\nframe | light | offset R, B fit -> final (mD) | vs median of the rest of its light R, B (mD)"
      " | lam R, B | note")
    for fr in sorted(meta):
        o = sh[fr]
        notes = [o.get("note", "")]
        if fr in fits[0]["offs"]:
            objs = [r for r in (unc if fr in lone else mat) if r["frame"] == fr]
            if len(objs) == 1:
                notes.append("weak: one object sets its offset")
            if not n_mat or fr in lone:
                notes.append("weak: uncertain rows only")
            elif checked and objs and min(r["D"][1] for r in objs) > checked[1]:
                notes.append("weak: neutrals only above the checked D_G range")
        dev = " ".join(f"{1000 * v:+4.0f}" for v in o["dev"]) if "dev" in o else "   -    -"
        if "R" in o:
            fit_s = " ".join(f"{1000 * o[ch]['fit']:+.0f}" if "fit" in o[ch] else "   -" for ch in "RB")
            P(f"{fr} | {o['light']} | {fit_s} -> {1000 * o['R']['final']:+.0f} {1000 * o['B']['final']:+.0f}"
              f" | {dev} | {o['R']['lam']:.2f} {o['B']['lam']:.2f} | " + "; ".join(n for n in notes if n))
        else:
            P(f"{fr} | {o['light']} | - | - | - | " + "; ".join(n for n in notes if n))
        result["frames"][fr] = dict(o, s=meta[fr]["s"], notes=[n for n in notes if n])

    def resid_fit(r, c):
        return 1000.0 * (r["D"][c] - fits[c]["k"] * r["D"][1] - fits[c]["offs"][r["frame"]])

    def resid_final(r, c):
        return 1000.0 * (r["D"][c] - fits[c]["k"] * r["D"][1] - sh[r["frame"]][NAME[c]]["final"])

    P("\nmaterial rows: frame | object | D_G | fit resid R, B (mD) | final resid R, B (mD) | robust weight R, B")
    fit_res_all = {0: [], 2: []}
    final_res_all = {0: [], 2: []}
    for i, r in sorted(enumerate(mat), key=lambda t: (t[1]["frame"], t[1]["D"][1])):
        w = [float(fits[c]["rw"][i]) for c in (0, 2)]
        rf = [float(resid_fit(r, 0)), float(resid_fit(r, 2))]
        rn = [float(resid_final(r, 0)), float(resid_final(r, 2))]
        recorded = "as_recorded" in sh[r["frame"]]
        fit_res_all[0].append(rf[0])
        fit_res_all[2].append(rf[1])
        if not recorded:
            final_res_all[0].append(rn[0])
            final_res_all[2].append(rn[1])
        result["material"].append(dict(
            frame=r["frame"], obj=r["obj"], material=r["material"],
            D_G=float(r["D"][1]), resid_fit=rf, resid_final=rn, rw=w,
        ))
        P(f"  {r['frame']} | {r['obj'][:36]:<36} | {r['D'][1]:.2f} | "
          f"{rf[0]:+5.0f} {rf[1]:+5.0f} | {rn[0]:+5.0f} {rn[1]:+5.0f} | "
          f"{w[0]:.2f} {w[1]:.2f}" + ("  <- low weight" if min(w) < 0.3 else "")
          + ("  <- final shows the scene light" if recorded else ""))

    if fit_res_all[0]:
        result["residual_summary"] = {
            NAME[c]: dict(
                fit_rms_mD=float(math.sqrt(np.mean(np.square(fit_res_all[c])))),
                fit_max_abs_mD=float(np.max(np.abs(fit_res_all[c]))),
            )
            for c in (0, 2)
        }
        rs = result["residual_summary"]
        line = f"residual RMS (mD): fit R {rs['R']['fit_rms_mD']:.1f}, B {rs['B']['fit_rms_mD']:.1f}"
        if final_res_all[0]:
            for c in (0, 2):
                rs[NAME[c]].update(
                    final_rms_mD=float(math.sqrt(np.mean(np.square(final_res_all[c])))),
                    final_max_abs_mD=float(np.max(np.abs(final_res_all[c]))),
                )
            line += (f" | post-shrinkage final R {rs['R']['final_rms_mD']:.1f}, "
                     f"B {rs['B']['final_rms_mD']:.1f}")
        left_out = len(fit_res_all[0]) - len(final_res_all[0])
        if left_out:
            line += f" ({left_out} row(s) of frames rendered as recorded left out of the final)"
        P(line)

    if surf_orig:
        P("\nuniform_surface rows (slope only, per-surface intercept): "
          "frame | surface | level | D_G | fit resid R, B (mD) | robust weight R, B")
        surf_res = {0: [], 2: []}
        for i, r in sorted(enumerate(surf_orig), key=lambda t: (t[1]["frame"], t[1]["obj"], t[1]["D"][1])):
            g_key = intercept_group(r)
            rf = [
                float(1000.0 * (r["D"][c] - fits[c]["k"] * r["D"][1] - fits[c]["group_offs"][g_key]))
                for c in (0, 2)
            ]
            w = [float(fits[c]["surf_rw"][i]) for c in (0, 2)]
            surf_res[0].append(rf[0])
            surf_res[2].append(rf[1])
            result["uniform_surface"].append(dict(
                frame=r["frame"], obj=r["obj"], material=r["material"],
                level=r.get("level"), D_G=float(r["D"][1]), resid_fit=rf, rw=w,
            ))
            lvl = str(r.get("level") or "")[:12]
            P(f"  {r['frame']} | {r['obj'][:28]:<28} | {lvl:<12} | {r['D'][1]:.2f} | "
              f"{rf[0]:+5.0f} {rf[1]:+5.0f} | {w[0]:.2f} {w[1]:.2f}"
              + ("  <- low weight" if min(w) < 0.3 else ""))
        result["uniform_surface_residual_summary"] = {
            NAME[c]: dict(
                fit_rms_mD=float(math.sqrt(np.mean(np.square(surf_res[c])))),
                fit_max_abs_mD=float(np.max(np.abs(surf_res[c]))),
            )
            for c in (0, 2)
        }
        srs = result["uniform_surface_residual_summary"]
        P(f"uniform_surface residual RMS (mD): fit R {srs['R']['fit_rms_mD']:.1f}, "
          f"B {srs['B']['fit_rms_mD']:.1f}")

    P("\nuncertain rows vs the closest material row of the frame (fit-free):")
    for u in sorted(unc, key=lambda r: (r["frame"], r["D"][1])):
        same = [m for m in mat if m["frame"] == u["frame"]]
        if not same:
            P(f"  {u['frame']} | {u['obj'][:36]} | {u['D'][1]:.2f} | no material row in the frame")
            result["uncertain"].append(dict(frame=u["frame"], obj=u["obj"], verdict="no material row"))
            continue
        m = min(same, key=lambda m: abs(m["D"][1] - u["D"][1]))
        gap = float(abs(m["D"][1] - u["D"][1]))
        diff = [
            float(1000.0 * ((u["D"][c] - fits[c]["k"] * u["D"][1]) - (m["D"][c] - fits[c]["k"] * m["D"][1])))
            for c in (0, 2)
        ]
        tol = TOL_SAME if u["material"] == m["material"] else TOL
        if not (math.isfinite(half[0]) and math.isfinite(half[2])):
            verdict = "not comparable (slope uncertainty undefined)"
        else:
            err = [1000.0 * half[c] * gap for c in (0, 2)]
            if max(err) > tol / 3.0:
                verdict = "not comparable (gap too large for this slope)"
            elif max(abs(d) for d in diff) <= tol:
                verdict = f"agrees within {tol:.0f} (supports; does not clear the doubt alone)"
            else:
                verdict = "disagrees"
        P(f"  {u['frame']} | {u['obj'][:36]} | {u['D'][1]:.2f} vs {m['obj'][:24]} | gap {gap:.2f} | "
          f"{diff[0]:+4.0f} {diff[1]:+4.0f} mD | {verdict}")
        result["uncertain"].append(dict(frame=u["frame"], obj=u["obj"], vs=m["obj"], gap=gap,
                                        diff=diff, verdict=verdict))

    if cee:
        P("\nC rows (light only, never fitted): fit / final residual from the frame's line, mD "
          "(+B = more blue-record density = bluer light)")
        for r in sorted(cee, key=lambda r: (r["frame"], r["D"][1])):
            if r["frame"] in fits[0]["offs"]:
                rf = [float(resid_fit(r, 0)), float(resid_fit(r, 2))]
                rn = [float(resid_final(r, 0)), float(resid_final(r, 2))]
                P(f"  {r['frame']} | {r['obj'][:36]} | {r['D'][1]:.2f} | "
                  f"fit {rf[0]:+5.0f} {rf[1]:+5.0f} | final {rn[0]:+5.0f} {rn[1]:+5.0f}")
                result["C"].append(dict(frame=r["frame"], obj=r["obj"], resid=rf, resid_final=rn))

    # Step 7: fold into upgraded physical NamiColor
    fold = a.green or a.base
    if fold and research:
        P("\nNamiColor: not printed: search the frames listed under STEP 1 NOT DONE again, then refit")
    elif fold:
        d_base_vec = None
        try:
            gv = [float(v) for v in (a.green or "1").split(",")]
            if len(gv) not in (1, 2):
                raise ValueError("--green takes den_G or den_G,s_G")
            den_g = _require_pos_finite(gv[0], "den_G")
            g = _require_pos_finite(a.input_gain, "--input-gain") if a.input_gain is not None else G_CINEON * den_g
            base_term = 1.0 - g * math.log10(16.0)
            if a.base:
                if len(gv) > 1:
                    raise ValueError("give s_G (--green den_G,s_G) or --base, not both")
                base_rgb = [float(v) for v in a.base.split(",")]
                if len(base_rgb) != 3:
                    raise ValueError("--base requires 3 comma-separated R,G,B values")
                s_base = meta[a.base_frame]["s"] if a.base_frame else 1.0
                d_base_vec = (
                    scan_density(base_rgb, flare, matrix, floor=floor, input_gamma=input_gamma)
                    + exposure_comp_density(s_base, matrix)
                )
                d_base = float(d_base_vec[1])
                s_g = 95.0 / 1023.0 * den_g - base_term - g * d_base
                P(f"\nanchor: film base D_G {d_base:.3f} at code 95 (BlackMode={black_mode}) -> s_G {s_g:.5f}")
            elif len(gv) > 1:
                s_g = _require_finite(gv[1], "s_G")
            else:
                raise ValueError("--green den_G needs s_G (den_G,s_G) or --base")
        except ValueError as exc:
            sys.exit(f"invalid fold parameter: {exc}")

        d_black = (95.0 / 1023.0 * den_g - base_term - s_g) / g  # D_G at code 95
        low = [r for r in mat_orig + rows["uncertain"] if r["D"][1] < d_black]
        if low:
            if soft_toe_p is not None:
                effect = (
                    "fall below the --base soft-toe anchor and extrapolate steeply downward — "
                    "verify --base is true unexposed rebate (not holder/vignetted border) "
                    "and apply raw flat-field if copy-light falloff is present"
                )
            elif black_mode == "cineon_channel":
                effect = "decode below zero per channel and exposure clamps them with shadow hue shifts"
            elif black_mode == "luminance_black":
                effect = "fall below the green code-95 anchor (may crush to black if Y <= c0)"
            else:
                effect = "sit below code 95 (strictly positive in open_linear, check shadow placement)"
            P(f"WARNING: {len(low)} neutral row(s) thinner than D_G {d_black:.3f}, the density this "
              f"anchor puts at code 95: they {effect} ("
              + ", ".join(f"{r['frame']}:{r['obj']}" for r in low[:6]) + ")")
        if soft_toe_p is not None and d_base_vec is not None:
            sub_ch = [
                f"{r['frame']}:{r['obj']}({NAME[c]})"
                for r in mat_orig + surf_orig + rows["uncertain"]
                for c in (0, 2)
                if r["D"][c] <= float(d_base_vec[c])
            ]
            if sub_ch:
                msg = (
                    f"{len(sub_ch)} sample(s) are at or below --base in R/B ({', '.join(sub_ch[:6])}): "
                    "verify --base is true unexposed film base and check for copy-light vignetting"
                )
                P(f"WARNING: {msg}")
                result["weak"].append(msg)
        e = 1023.0 / 300.0 * g / den_g  # linear exponent per unit of film density
        P(f"\ntonal exponent e = {e:.2f} (linear light = 10^(e*D)); scene-linear "
          f"is {1023.0 / 300.0 * G_CINEON:.2f} (Cineon, negative gamma 0.6)")
        if abs(g / den_g / G_CINEON - 1.0) > 0.15:
            P(f"WARNING: input gain / den_G = {g / den_g:.3f}, not {G_CINEON}: the positive is "
              + ("steeper" if g / den_g > G_CINEON else "flatter")
              + " than scene-linear; contrast belongs to the tone curve")
        flare_norm = [float(v / 65535.0) for v in flare]
        is_identity_mask = (matrix is None) or bool(np.allclose(matrix, np.eye(3, dtype=np.float64), atol=1e-9))
        valid_matrix_basis = _is_valid_matrix_basis_json(a.basis, expected_gamma=input_gamma)
        if not is_identity_mask and not valid_matrix_basis:
            msg = (
                "non-identity --matrix emitted without a valid JSON --basis (MatrixBasis matching "
                f"input_gamma={input_gamma:g}): ART and art_mcp require matching MatrixBasis to apply a custom Matrix"
            )
            P(f"WARNING: {msg}")
            result["weak"].append(msg)

        P(f"NamiColor (BlackMode={black_mode}, input gain {g:.4f}, W {w_ref:.4f}, master gain and black 0, "
          f"FitBase off; Flare " + ";".join(f"{v:.6g}" for v in flare_norm) + "):")
        no_offset = [fr for fr in sorted(meta) if "R" not in sh[fr]]
        result["no_offset"] = no_offset
        for fr in sorted(meta):
            o = sh[fr]
            if "R" not in o:
                continue
            comp_vec = g * exposure_comp_density(meta[fr]["s"], matrix)
            k = {0: fits[0]["k"], 1: 1.0, 2: fits[2]["k"]}
            off = {0: o["R"]["final"], 1: 0.0, 2: o["B"]["final"]}
            for c in range(3):
                _require_pos_finite(k[c] * den_g, f"den[{NAME[c]}]")
            gain = [float(1.0 - k[c] * den_g) for c in range(3)]
            shift = [float(k[c] * (base_term + s_g) - base_term - g * off[c] + float(comp_vec[c])) for c in range(3)]

            # Clean, strictly valid typed `edit_profile` payload (`adjustments.film_negative`)
            # with explicit curve & matrix resets so applying over a calibrated profile is exact.
            if soft_toe_p is not None:
                st_curves, d_base_fr = build_soft_toe_curves(
                    d_base_vec, g, gain, shift, comp_vec, soft_toe_p,
                )
                emitted_gain = [0.0, 0.0, 0.0]
                emitted_shift = [0.0, 0.0, 0.0]
            else:
                st_curves = {"hd_curve_r": [], "hd_curve_g": [], "hd_curve_b": []}
                d_base_fr = None
                emitted_gain = gain
                emitted_shift = shift
            # Green is the fit's reference (slope 1, offset 0): its shift is where the film sits in the
            # capture's range, the same for every channel, and goes to the master shift, which the engine
            # adds to each channel's. Red and blue keep what they differ from it by: the colour.
            master_shift = emitted_shift[1]
            emitted_shift = [v - master_shift for v in emitted_shift]
            if max(abs(v) for v in [master_shift, *emitted_shift]) > SHIFT_SPAN:
                msg = (
                    f"{fr}: NamiColor master shift {master_shift:.3f}, channel shifts "
                    + ";".join(f"{v:.3f}" for v in emitted_shift)
                    + f": outside what the sliders hold (+-{SHIFT_SPAN:g}). The film base is far down the "
                    "capture's range; expose the scan more"
                )
                P(f"  WARNING: {msg}")
                result["weak"].append(msg)

            film_neg_payload = dict(
                enabled=True,
                film_type="negative",
                input_gamma=float(input_gamma),
                namicolor_input_gain=float(g),
                namicolor_gain=emitted_gain,
                namicolor_shift=emitted_shift,
                namicolor_master_gain=0.0,
                namicolor_master_shift=float(master_shift),
                namicolor_black=[0.0, 0.0, 0.0],
                namicolor_fit_base=False,
                black_mode=black_mode,
                cineon_reference_white=float(w_ref),
                transmission_floor=float(floor),
                flare=flare_norm,
                color_matrix=[float(v) for v in color_matrix.reshape(-1)],
                hd_curve_r=st_curves["hd_curve_r"],
                hd_curve_g=st_curves["hd_curve_g"],
                hd_curve_b=st_curves["hd_curve_b"],
                matrix_preset="identity" if is_identity_mask else "custom",
            )
            if not is_identity_mask:
                film_neg_payload["matrix"] = [float(v) for v in matrix.reshape(-1)]
                if valid_matrix_basis:
                    film_neg_payload["matrix_basis"] = a.basis

            diag = dict(
                gain=gain,
                shift=shift,
                s_G=float(s_g),
                den_G=float(den_g),
                exponent=float(e),
            )
            if soft_toe_p is not None:
                diag["soft_toe_p"] = float(soft_toe_p)
                diag["d_base_frame"] = d_base_fr
                # Audit whether any neutral reference in this frame sits inside the soft-toe
                # transition and gets shifted away from neutral by >0.15 EV.
                toe_shifts = {}
                fr_neutrals = [r for r in (mat if fr not in lone else unc) if r["frame"] == fr]
                log16_val = math.log10(16.0)
                den_arr = 1.0 - np.asarray(gain, dtype=np.float64)
                sh_arr = np.asarray(shift, dtype=np.float64)
                comp_d_fr = np.asarray(comp_vec, dtype=np.float64) / float(g)
                for nr in fr_neutrals:
                    d_raw_fr = np.asarray(nr["D"], dtype=np.float64) - comp_d_fr
                    h_lin_nr = np.array([
                        (
                            1023.0 * ((1.0 + float(g) * (d_raw_fr[c] - log16_val) + sh_arr[c]) / den_arr[c])
                            - 685.0
                        ) / 300.0
                        for c in range(3)
                    ], dtype=np.float64)
                    h_toe_nr = np.array([
                        pchip_eval(
                            [pt[0] for pt in st_curves[key]],
                            [pt[1] for pt in st_curves[key]],
                            float(d_raw_fr[c]),
                        )
                        for c, key in ((0, "hd_curve_r"), (1, "hd_curve_g"), (2, "hd_curve_b"))
                    ], dtype=np.float64)
                    dh_nr = h_toe_nr - h_lin_nr
                    rg_ev = float((dh_nr[0] - dh_nr[1]) / math.log10(2.0))
                    bg_ev = float((dh_nr[2] - dh_nr[1]) / math.log10(2.0))
                    toe_shifts[nr["obj"]] = dict(
                        d_above_base=[float(d_raw_fr[c] - d_base_fr[c]) for c in range(3)],
                        rg_shift_ev=rg_ev,
                        bg_shift_ev=bg_ev,
                    )
                    if max(abs(rg_ev), abs(bg_ev)) > 0.15:
                        msg = (
                            f"{fr}:{nr['obj']} sits inside the soft-toe transition "
                            f"(R/G {rg_ev:+.2f} EV, B/G {bg_ev:+.2f} EV vs linear); "
                            "verify neutral WB on a midtone reference"
                        )
                        P(f"  WARNING: {msg}")
                        result["weak"].append(msg)
                if toe_shifts:
                    diag["toe_neutral_shifts_ev"] = toe_shifts
            if d_base_vec is not None:
                bcheck = evaluate_base_anchor(
                    d_base_vec, g, gain, shift, comp_vec, color_matrix, w_ref, black_mode,
                    hd_curves=st_curves if soft_toe_p is not None else None,
                )
                diag["base_anchor_check"] = bcheck
                if black_mode == "luminance_black" and bcheck["predicted_Y_over_c0"] > 1.001:
                    P(
                        f"  WARNING: {fr} base does NOT decode to black under luminance_black "
                        f"(predicted Y/c0 = {bcheck['predicted_Y_over_c0']:.3f} > 1.000, "
                        f"lifted RGB/c0 = {[round(v, 3) for v in bcheck['e_lifted_over_c0']]}); "
                        "verify converted base patch in ART"
                    )

            result["frames"][fr]["edit_profile"] = {
                "adjustments": {
                    "film_negative": film_neg_payload,
                }
            }
            result["frames"][fr]["namicolor"] = dict(film_neg_payload)
            result["frames"][fr]["diagnostics"] = diag
            if soft_toe_p is not None:
                P(f"  {fr}: BlackMode={black_mode}  soft-toe HDCurveR/G/B (p={soft_toe_p:.2f}, "
                  f"{len(st_curves['hd_curve_g'])} knots/ch; linear Gain="
                  + ";".join(f"{v:.5f}" for v in gain)
                  + " Shift=" + ";".join(f"{v:.5f}" for v in shift) + " baked into curves)")
            else:
                P(f"  {fr}: BlackMode={black_mode}  NamiColorGain="
                  + ";".join(f"{v:.5f}" for v in gain)
                  + f"  NamiColorMasterShift={master_shift:.5f}"
                  + "  NamiColorShift=" + ";".join(f"{v:.5f}" for v in emitted_shift))
        if no_offset:
            P(f"  no NamiColor for {len(no_offset)} frame(s) whose light group has no neutrals: "
              + ", ".join(no_offset) + ". Find a neutral under that light, or apply the \"light as "
              "recorded\" rule to the whole roll with --keep-light GROUP")

    write_json()


if __name__ == "__main__":
    main()
