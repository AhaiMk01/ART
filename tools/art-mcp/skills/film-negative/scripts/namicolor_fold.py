"""Turn a roll's fit into NamiColor settings (reference.md, "Pooled roll fit", step 7).

    slopes and offsets per frame, the film base -> one `edit_profile` payload per frame

`fold()` needs no picks file and does no fitting: given slopes, offsets and
where the film base goes, it returns the settings that make them ART's, what
they do to the base, and warnings. pooled_fit.py calls it after a fit.

A module, not a command. Needs numpy.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import namicolor
import numpy as np
from namicolor import (
    BLACK_CODE,
    CODES,
    CODES_PER_DECADE,
    DEFAULT_FLOOR,
    DEFAULT_W,
    LOG16,
    SOFT_TOE_MAX_SLOPE_DEX_PER_D,
    exposure,
    line,
    pchip_eval,
    pchip_slopes,
    soft_toe_log10,
)

NAME = {0: "R", 1: "G", 2: "B"}
CURVES = ("hd_curve_r", "hd_curve_g", "hd_curve_b")
# Cineon: 0.002 D per code, decoded at 300 codes per decade (negative gamma
# 0.6), so input gain / den_G = 500 / 1023 gives a scene-linear positive
G_CINEON = round(500 / 1023, 4)
# The span of ART's NamiColor shift sliders, master and channel alike; art-mcp's range repeats it.
SHIFT_SPAN = 1.0
SOFT_TOE_OFFSETS_D = (
    0.012, 0.025, 0.045, 0.075, 0.12, 0.18,
    0.28, 0.45, 0.75, 1.15, 1.70, 2.40, 3.20,
)  # fmt: skip


def require_finite(val: Any, name: str) -> float:
    v = float(val)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite (got {val!r})")
    return v


def require_positive(val: Any, name: str) -> float:
    v = float(val)
    if not (math.isfinite(v) and v > 0.0):
        raise ValueError(f"{name} must be finite and > 0 (got {val!r})")
    return v


@dataclass(frozen=True, eq=False)
class Processing:
    """What stands before the logarithm and after it for every frame of the roll: a sample's density is
    only comparable with another's, and a setting only right, under one of these."""

    flare: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    """Source units, 0..32767.5."""
    matrix: np.ndarray | None = None
    color_matrix: np.ndarray = field(default_factory=lambda: np.eye(3, dtype=np.float64))
    floor: float = DEFAULT_FLOOR
    input_gamma: float = 1.0
    w: float = DEFAULT_W
    basis: str | None = None

    def __post_init__(self) -> None:
        if len(self.flare) != 3:
            raise ValueError(f"flare takes 3 values (got {len(self.flare)})")
        for c, v in enumerate(self.flare):
            if not 0.0 <= require_finite(v, f"flare[{NAME[c]}]") <= 0.5 * 65535.0:
                raise ValueError(
                    f"flare[{NAME[c]}] must be in [0, {0.5 * 65535.0:.1f}] source units "
                    f"(0..0.5 transmission fraction; got {v!r})"
                )
        require_positive(self.input_gamma, "input_gamma")
        require_positive(self.w, "w")
        if require_positive(self.floor, "floor") >= 1.0:
            raise ValueError(f"floor must be < 1.0 (got {self.floor!r})")

    def density(self, avg: Any) -> np.ndarray:
        """The density NamiColor aligns, of a source value (0..65535) per channel: input_gamma, flare
        removed, floor, then ART's digital mask."""
        d_raw = []
        for c, (v, fl) in enumerate(zip(avg, self.flare, strict=True)):
            v_f = require_finite(v, f"avg[{NAME[c]}]")
            t = v_f / 65535.0
            if self.input_gamma != 1.0:
                t = math.copysign(abs(t) ** self.input_gamma, t)
            t -= fl / 65535.0
            if t <= 0.0:
                raise ValueError(f"non-positive transmission after flare in {NAME[c]} (avg={v_f}, flare={fl})")
            d_raw.append(-math.log10(max(t, self.floor)))
        return namicolor.masked(np.array(d_raw, dtype=np.float64), self.matrix)

    def capture_density(self, s: float) -> np.ndarray:
        """What a capture ``s`` times the reference exposure took off each channel's density.

        Raw density falls by `log10(s)` in every channel, so masked density falls
        by `(M @ [1, 1, 1]) * log10(s)`: adding this back gives the density at the
        reference exposure.
        """
        ones = np.ones(3, dtype=np.float64)
        return (ones if self.matrix is None else self.matrix @ ones) * math.log10(require_positive(s, "s"))


@dataclass(frozen=True, eq=False)
class Target:
    """Where green goes: the rest of the roll follows from the fit."""

    den_g: float
    s_g: float
    """Green's whole shift at the reference exposure."""
    input_gain: float
    black_mode: str = "open_linear"
    soft_toe_p: float | None = None
    d_base: np.ndarray | None = None
    """The film base's density at the reference exposure."""

    @property
    def d_black(self) -> float:
        """The green density code 95 stands for."""
        return (BLACK_CODE / CODES * self.den_g - (1.0 - self.input_gain * LOG16) - self.s_g) / self.input_gain


def anchor(d_base: np.ndarray, den_g: float, input_gain: float) -> float:
    """Green's shift that puts the film base's green at code 95."""
    return BLACK_CODE / CODES * den_g - (1.0 - input_gain * LOG16) - input_gain * float(d_base[1])


def align(
    k: tuple[float, float], offset: tuple[float, float], target: Target, capture: np.ndarray
) -> tuple[list[float], list[float]]:
    """The gains and whole shifts that give a neutral on `D_c = k_c * D_G + offset_c` one code in every
    channel, in a frame whose capture took ``capture`` off its densities."""
    g, base_term = target.input_gain, 1.0 - target.input_gain * LOG16
    slopes, offsets = (k[0], 1.0, k[1]), (offset[0], 0.0, offset[1])
    for c in range(3):
        require_positive(slopes[c] * target.den_g, f"den[{NAME[c]}]")
    gain = [float(1.0 - slopes[c] * target.den_g) for c in range(3)]
    shift = [
        float(slopes[c] * (base_term + target.s_g) - base_term - g * offsets[c] + float(g * capture[c]))
        for c in range(3)
    ]
    return gain, shift


def soft_toe_curves(d_base: np.ndarray, target: Target, gain: list[float], shift: list[float]) -> dict[str, list]:
    """The frame's lines with a soft toe at its film base, as `HDCurveR/G/B` knots.

    Gain and shift are baked in, so the profile's own must be 0, under
    `BlackMode=open_linear`. The knot at the base itself ends the curve at a
    bounded slope: grain below the base runs on without a cliff.
    """
    offsets = np.asarray(SOFT_TOE_OFFSETS_D, dtype=np.float64)
    curves = {}
    for c, key in enumerate(CURVES):
        d0 = float(d_base[c])
        ds_pos = d0 + offsets
        h_base = exposure(line(d0, target.input_gain, gain[c], shift[c]))
        h_pos = soft_toe_log10(exposure(line(ds_pos, target.input_gain, gain[c], shift[c])), h_base, target.soft_toe_p)
        s_01 = float((h_pos[1] - h_pos[0]) / (offsets[1] - offsets[0]))
        s_tail = min(max(s_01, 1e-3), SOFT_TOE_MAX_SLOPE_DEX_PER_D)
        ds = np.concatenate([[d0], ds_pos])
        hs = np.concatenate([[float(h_pos[0] - s_tail * offsets[0])], h_pos])
        namicolor.cap_first_slope(ds, hs)
        curves[key] = [[float(d), float(h)] for d, h in zip(ds, hs, strict=True)]
    return curves


def through(curves: dict[str, list], d: np.ndarray) -> np.ndarray:
    """`h` of a density per channel through `HDCurveR/G/B` knots."""
    return np.array([
        pchip_eval(*zip(*curves[key], strict=True), float(v)) for key, v in zip(CURVES, d, strict=True)
    ])


def base_check(
    d_base: np.ndarray, target: Target, gain: list[float], shift: list[float], proc: Processing, curves: dict | None
) -> dict[str, Any]:
    """What a frame's settings make of the film base, all three channels: only green is put at code 95."""
    c0 = namicolor.black_level(proc.w)
    if curves is not None:
        h = through(curves, d_base)
        q = (CODES_PER_DECADE * h + namicolor.WHITE_CODE) / CODES
    else:
        q = line(d_base, float(target.input_gain), np.asarray(gain), np.asarray(shift))
        h = exposure(q)
    with_black, over, y = namicolor.lifted(h, proc.w)
    y_lifted = c0 + float(y)
    light = namicolor.film_light(h, target.black_mode, proc.w)
    told = dict(
        mode="linear" if curves is None else "soft_toe_pchip",
        q=[float(v) for v in q],
        cineon_code=[float(CODES * v) for v in q],
        h=[float(v) for v in h],
        e_lifted_over_c0=[float(v / c0) for v in with_black],
        predicted_Y_lifted=float(y_lifted),
        predicted_Y_over_c0=float(y_lifted / c0),
        c0=float(c0),
        predicted_e_film=[float(v) for v in light],
        predicted_e_scene=[float(v) for v in np.asarray(proc.color_matrix, dtype=np.float64) @ light],
    )
    if curves is not None:
        slopes = [float(pchip_slopes(*zip(*curves[key], strict=True))[0]) for key in CURVES]
        told["sub_base_slope_ev_per_0p01d"] = [float(s * 0.01 / math.log10(2.0)) for s in slopes]
    if target.black_mode == "luminance_black":
        black = y_lifted <= c0 * (1.0 + 1e-6)
    elif target.black_mode == "cineon_channel":
        black = np.all(light <= c0 * 1e-6)
    else:
        black = False
    told["decodes_black"] = bool(black)
    return told


def valid_matrix_basis(text: str | None, input_gamma: float) -> bool:
    """Whether a `--basis` is a `MatrixBasis` ART takes a custom matrix with."""
    if not text or not isinstance(text, str):
        return False
    try:
        obj = json.loads(text)
        gamma = float(obj["input_gamma"])
    except (ValueError, TypeError, KeyError):
        return False
    return bool(
        obj.get("v") == 1
        and obj.get("color_space") in ("input", "working")
        and isinstance(obj.get("profile"), str)
        and isinstance(obj.get("source"), str)
        and obj["source"]
        and math.isfinite(gamma)
        and gamma > 0.0
        and abs(gamma - float(input_gamma)) <= 1e-4
    )


@dataclass
class Fold:
    frames: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Per frame: `edit_profile` (the payload), `namicolor` (its settings alone), `diagnostics`."""
    no_offset: list[str] = field(default_factory=list)
    """Frames the fit has no offset for: nothing is given for them."""
    weak: list[str] = field(default_factory=list)


def fold(
    k: tuple[float, float],
    offsets: dict[str, tuple[float, float] | None],
    captures: dict[str, float],
    proc: Processing,
    target: Target,
    rows: dict[str, list[dict]] | None = None,
    say: Callable[[str], Any] = lambda text: None,
) -> Fold:
    """The settings of every frame, from the roll's slopes ``k`` (R, B against green), each frame's
    offsets (R, B, in D; None when the fit has none) and capture exposure.

    ``rows`` are the sampled neutrals (as `pooled_fit.load` returns them): with
    them, what the settings do to neutrals near the base is checked too. ``say``
    gets the report, line by line.
    """
    rows = {"material": [], "uniform_surface": [], "uncertain": [], **(rows or {})}
    out = Fold()

    def warn(text, indent=""):
        say(f"{indent}WARNING: {text}")
        out.weak.append(text)

    soft_toe = target.soft_toe_p is not None
    say_thin_neutrals(rows, target, soft_toe, say)
    if soft_toe and target.d_base is not None:
        below = [
            f"{r['frame']}:{r['obj']}({NAME[c]})"
            for r in rows["material"] + rows["uniform_surface"] + rows["uncertain"]
            for c in (0, 2)
            if r["D"][c] <= float(target.d_base[c])
        ]
        if below:
            warn(
                f"{len(below)} sample(s) are at or below --base in R/B ({', '.join(below[:6])}): "
                "verify --base is true unexposed film base and check for copy-light vignetting"
            )

    g, den_g = target.input_gain, target.den_g
    exponent = CODES / CODES_PER_DECADE * g / den_g  # linear exponent per unit of film density
    say(
        f"\ntonal exponent e = {exponent:.2f} (linear light = 10^(e*D)); scene-linear "
        f"is {CODES / CODES_PER_DECADE * G_CINEON:.2f} (Cineon, negative gamma 0.6)"
    )
    if abs(g / den_g / G_CINEON - 1.0) > 0.15:
        say(
            f"WARNING: input gain / den_G = {g / den_g:.3f}, not {G_CINEON}: the positive is "
            + ("steeper" if g / den_g > G_CINEON else "flatter")
            + " than scene-linear; contrast belongs to the tone curve"
        )
    mask = None if proc.matrix is None or np.allclose(proc.matrix, np.eye(3), atol=1e-9) else proc.matrix
    basis_ok = valid_matrix_basis(proc.basis, proc.input_gamma)
    if mask is not None and not basis_ok:
        warn(
            "non-identity --matrix emitted without a valid JSON --basis (MatrixBasis matching "
            f"input_gamma={proc.input_gamma:g}): ART and art_mcp require matching MatrixBasis to apply a custom Matrix"
        )
    flare = [float(v / 65535.0) for v in proc.flare]
    say(
        f"NamiColor (BlackMode={target.black_mode}, input gain {g:.4f}, W {proc.w:.4f}, master gain and black 0, "
        f"FitBase off; Flare " + ";".join(f"{v:.6g}" for v in flare) + "):"
    )

    # Whole settings, resets included, so that applying them over a calibrated profile is exact.
    common = dict(
        enabled=True,
        film_type="negative",
        input_gamma=float(proc.input_gamma),
        namicolor_input_gain=float(g),
        namicolor_gain=None,
        namicolor_shift=None,
        namicolor_master_gain=0.0,
        namicolor_master_shift=None,
        namicolor_black=[0.0, 0.0, 0.0],
        namicolor_fit_base=False,
        black_mode=target.black_mode,
        cineon_reference_white=float(proc.w),
        transmission_floor=float(proc.floor),
        flare=flare,
        color_matrix=[float(v) for v in proc.color_matrix.reshape(-1)],
        **{key: [] for key in CURVES},
        matrix_preset="identity" if mask is None else "custom",
    )
    if mask is not None:
        common["matrix"] = [float(v) for v in mask.reshape(-1)]
        if basis_ok:
            common["matrix_basis"] = proc.basis

    for frame in sorted(offsets):
        if offsets[frame] is None:
            out.no_offset.append(frame)
            continue
        capture = proc.capture_density(captures[frame])
        gain, shift = align(k, offsets[frame], target, capture)
        d_base = None if target.d_base is None else frame_density(target.d_base, capture, g)
        curves = soft_toe_curves(d_base, target, gain, shift) if soft_toe else None
        # Green is the fit's reference (slope 1, offset 0): its shift is where the film sits in the
        # capture's range, the same for every channel, and goes to the master shift, which the engine
        # adds to each channel's. Red and blue keep what they differ from it by: the colour.
        own_gain, own_shift = ([0.0] * 3, [0.0] * 3) if soft_toe else (gain, shift)
        master = own_shift[1]
        own_shift = [v - master for v in own_shift]
        if max(abs(v) for v in [master, *own_shift]) > SHIFT_SPAN:
            warn(
                f"{frame}: NamiColor master shift {master:.3f}, channel shifts "
                + ";".join(f"{v:.3f}" for v in own_shift)
                + f": outside what the sliders hold (+-{SHIFT_SPAN:g}). The film base is far down the "
                "capture's range; expose the scan more",
                indent="  ",
            )
        settings = {
            **common,
            "namicolor_gain": own_gain,
            "namicolor_shift": own_shift,
            "namicolor_master_shift": float(master),
            **(curves or {}),
        }
        told = dict(gain=gain, shift=shift, s_G=float(target.s_g), den_G=float(den_g), exponent=float(exponent))
        if soft_toe:
            told.update(soft_toe_p=float(target.soft_toe_p), d_base_frame=[float(v) for v in d_base])
            moved = toe_moves(frame, rows, target, gain, shift, curves, capture)
            for obj, move in moved.items():
                rg, bg = move["rg_shift_ev"], move["bg_shift_ev"]
                if max(abs(rg), abs(bg)) > 0.15:
                    warn(
                        f"{frame}:{obj} sits inside the soft-toe transition "
                        f"(R/G {rg:+.2f} EV, B/G {bg:+.2f} EV vs linear); "
                        "verify neutral WB on a midtone reference",
                        indent="  ",
                    )
            if moved:
                told["toe_neutral_shifts_ev"] = moved
        if d_base is not None:
            check = told["base_anchor_check"] = base_check(d_base, target, gain, shift, proc, curves)
            if target.black_mode == "luminance_black" and check["predicted_Y_over_c0"] > 1.001:
                say(
                    f"  WARNING: {frame} base does NOT decode to black under luminance_black "
                    f"(predicted Y/c0 = {check['predicted_Y_over_c0']:.3f} > 1.000, "
                    f"lifted RGB/c0 = {[round(v, 3) for v in check['e_lifted_over_c0']]}); "
                    "verify converted base patch in ART"
                )
        out.frames[frame] = dict(
            edit_profile={"adjustments": {"film_negative": settings}}, namicolor=dict(settings), diagnostics=told
        )

        def values(numbers):
            return ";".join(f"{v:.5f}" for v in numbers)

        if soft_toe:
            say(
                f"  {frame}: BlackMode={target.black_mode}  soft-toe HDCurveR/G/B (p={target.soft_toe_p:.2f}, "
                f"{len(curves['hd_curve_g'])} knots/ch; linear Gain={values(gain)} Shift={values(shift)} "
                "baked into curves)"
            )
        else:
            say(
                f"  {frame}: BlackMode={target.black_mode}  NamiColorGain={values(own_gain)}"
                f"  NamiColorMasterShift={master:.5f}  NamiColorShift={values(own_shift)}"
            )
    if out.no_offset:
        say(
            f"  no NamiColor for {len(out.no_offset)} frame(s) whose light group has no neutrals: "
            + ", ".join(out.no_offset)
            + ". Find a neutral under that light, or apply the \"light as "
            "recorded\" rule to the whole roll with --keep-light GROUP"
        )
    return out


def frame_density(d_reference: np.ndarray, capture: np.ndarray, input_gain: float) -> np.ndarray:
    """A density at the reference exposure as a frame's own capture has it."""
    # through the gain and back, as the shift carries it
    return np.asarray(d_reference, dtype=np.float64) - input_gain * capture / float(input_gain)


def say_thin_neutrals(rows: dict, target: Target, soft_toe: bool, say: Callable[[str], Any]) -> None:
    """Name the neutrals with less density than code 95 stands for."""
    low = [r for r in rows["material"] + rows["uncertain"] if r["D"][1] < target.d_black]
    if not low:
        return
    if soft_toe:
        effect = (
            "fall below the --base soft-toe anchor and extrapolate steeply downward — "
            "verify --base is true unexposed rebate (not holder/vignetted border) "
            "and apply raw flat-field if copy-light falloff is present"
        )
    else:
        effect = {
            "cineon_channel": "decode below zero per channel and exposure clamps them with shadow hue shifts",
            "luminance_black": "fall below the green code-95 anchor (may crush to black if Y <= c0)",
            "open_linear": "sit below code 95 (strictly positive in open_linear, check shadow placement)",
        }[target.black_mode]
    say(
        f"WARNING: {len(low)} neutral row(s) thinner than D_G {target.d_black:.3f}, the density this "
        f"anchor puts at code 95: they {effect} (" + ", ".join(f"{r['frame']}:{r['obj']}" for r in low[:6]) + ")"
    )


def toe_moves(
    frame: str, rows: dict, target: Target, gain: list[float], shift: list[float], curves: dict, capture: np.ndarray
) -> dict[str, dict]:
    """How far the soft toe takes each of a frame's neutrals away from neutral, against the straight line."""
    neutrals = [r for r in rows["material"] if r["frame"] == frame]
    neutrals = neutrals or [r for r in rows["uncertain"] if r["frame"] == frame]
    d_base = frame_density(target.d_base, capture, target.input_gain)
    moved = {}
    for r in neutrals:
        d = frame_density(r["D"], capture, target.input_gain)
        straight = exposure(line(d, float(target.input_gain), np.asarray(gain), np.asarray(shift)))
        dh = through(curves, d) - straight
        moved[r["obj"]] = dict(
            d_above_base=[float(v) for v in d - d_base],
            rg_shift_ev=float((dh[0] - dh[1]) / math.log10(2.0)),
            bg_shift_ev=float((dh[2] - dh[1]) / math.log10(2.0)),
        )
    return moved
