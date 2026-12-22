"""The pooled fit's two halves, each on its own: `pooled_fit.fit_roll` from evidence to slopes and
offsets, `namicolor_fold.fold` from slopes and offsets to ART's settings. No picks file, no command
line, and neither half's result comes from the other."""

import namicolor
import numpy as np
import pytest
from namicolor_fold import Processing, Target, anchor, fold
from pooled_fit import FitError, fit_roll

K = (0.8, 1.05)
OFFSETS = {"F1": (0.03, -0.02), "F2": (-0.04, 0.05)}
BASE = np.array([0.45, 0.50, 0.70])
MASK = np.array([[1.1, -0.1, 0.05], [-0.05, 1.1, 0.0], [0.0, -0.2, 1.1]])


def neutral(frame, d_g):
    """The density a neutral has in every channel, at the reference exposure."""
    return np.array([K[0] * d_g + OFFSETS[frame][0], d_g, K[1] * d_g + OFFSETS[frame][1]])


def shown(settings, density):
    """`h` per channel of a masked density as captured, read from the settings alone."""
    if settings["hd_curve_r"]:
        curves = [settings[f"hd_curve_{c}"] for c in "rgb"]
        return np.array([namicolor.pchip_eval(*zip(*curves[c], strict=True), density[c]) for c in range(3)])
    shift = np.array(settings["namicolor_shift"]) + settings["namicolor_master_shift"]
    gain = np.array(settings["namicolor_gain"])
    return namicolor.exposure(namicolor.line(density, settings["namicolor_input_gain"], gain, shift))


# ---- fold: settings from given slopes and offsets ----


@pytest.mark.parametrize("matrix", [None, MASK], ids=["no mask", "mask"])
def test_fold_shows_the_axis_neutral_whatever_the_capture(matrix):
    proc = Processing(matrix=matrix)
    target = Target(den_g=1.0, s_g=anchor(BASE, 1.0, 0.4888), input_gain=0.4888, d_base=BASE)
    captures = {"F1": 1.0, "F2": 4.0}
    folded = fold(K, OFFSETS, captures, proc, target)
    assert folded.no_offset == []
    greens = []
    for frame, s in captures.items():
        settings = folded.frames[frame]["namicolor"]
        for d_g in (0.8, 1.4):
            h = shown(settings, neutral(frame, d_g) - proc.capture_density(s))
            assert h == pytest.approx([h[1]] * 3, abs=1e-12)
            greens.append(h[1])
    assert greens[:2] == pytest.approx(greens[2:], abs=1e-12)  # four times the exposure shows the same


def test_fold_puts_the_film_base_green_at_code_95():
    target = Target(den_g=1.2, s_g=anchor(BASE, 1.2, 0.6), input_gain=0.6, d_base=BASE)
    assert target.d_black == pytest.approx(BASE[1])
    folded = fold(K, OFFSETS, {"F1": 1.0, "F2": 0.5}, Processing(), target)
    for frame in OFFSETS:
        assert folded.frames[frame]["diagnostics"]["base_anchor_check"]["cineon_code"][1] == pytest.approx(95.0)


def test_soft_toe_keeps_the_line_far_above_the_base_and_takes_the_light_away_at_it():
    line = Target(den_g=1.0, s_g=anchor(BASE, 1.0, 0.4888), input_gain=0.4888, d_base=BASE)
    toe = Target(den_g=1.0, s_g=line.s_g, input_gain=0.4888, d_base=BASE, soft_toe_p=2.5)
    straight, bent = (
        fold(K, OFFSETS, {"F1": 1.0, "F2": 1.0}, Processing(), t).frames["F1"]["namicolor"] for t in (line, toe)
    )
    dense = neutral("F1", 1.65)
    assert shown(bent, dense) == pytest.approx(shown(straight, dense), abs=2e-3)
    assert np.all(shown(bent, BASE) < shown(straight, BASE) - 0.3)


def test_fold_gives_nothing_for_a_frame_without_an_offset():
    target = Target(den_g=1.0, s_g=-0.4, input_gain=0.4888)
    heard = []
    folded = fold(K, {**OFFSETS, "F3": None}, dict.fromkeys(("F1", "F2", "F3"), 1.0), Processing(), target,
                  say=heard.append)
    assert folded.no_offset == ["F3"] and sorted(folded.frames) == ["F1", "F2"]
    assert any("F3" in text and "--keep-light" in text for text in heard)


# ---- fit_roll: slopes and offsets from given evidence ----


def evidence(frames=("F1", "F2", "F3", "F4"), levels=(0.7, 1.0, 1.4)):
    material = [
        dict(basis="material", frame=f, obj=f"grey {d_g}", material="grey", n=1,
             D=np.array([K[0] * d_g + 0.03, d_g, K[1] * d_g - 0.02]), sd=np.full(3, 1e-3), cov=np.eye(3) * 1e-6)
        for f in frames for d_g in levels
    ]
    rows = dict(material=material, uniform_surface=[], uncertain=[], C=[])
    return rows, {f: dict(light="daylight", s=1.0, searches=1) for f in frames}


def test_fit_roll_finds_the_slopes_and_offsets_and_says_nothing_unasked(capsys):
    fit = fit_roll(*evidence())
    assert fit.k == pytest.approx(K, abs=1e-9)
    assert fit.offsets["F2"] == pytest.approx((0.03, -0.02), abs=1e-9)
    assert fit.report["checks"] == [] and fit.search_again == []
    assert capsys.readouterr().out == ""


def test_fit_roll_has_no_slope_when_the_roll_does_not_set_one():
    fit = fit_roll(*evidence(frames=("F1", "F2")))
    assert fit.k is None and fit.offsets == {"F1": None, "F2": None}
    assert fit.report["checks"]


def test_fit_roll_refuses_evidence_that_carries_no_slope():
    with pytest.raises(FitError, match="give --slopes or --prior"):
        fit_roll(*evidence(levels=(1.0,)))
    assert fit_roll(*evidence(levels=(1.0,)), slopes={0: K[0], 2: K[1]}).k == K
