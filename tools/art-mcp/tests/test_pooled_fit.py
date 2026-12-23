"""The skill's pooled roll fit script (skills/film-negative/scripts/pooled_fit.py)
on a synthetic roll with known slopes and offsets.

Neutral squares are generated from D_c = k_c * D_G + o_c (scan exposure s
folded in), sampled back to linear values, and fitted; the fold is checked
against the NamiColor equation of reference.md: a neutral decodes to the
same q in every channel.
"""

import json
import math

import namicolor
import namicolor_fold
import numpy as np
import pooled_fit as pf
import pytest

from art_mcp.schema import parse_adjustments

K = {0: 0.8, 2: 1.05}
DEN_G, S_G, GAIN = 1.0, -0.4, 0.5


def lin(D):
    return 65535 * 10 ** (-D)


def roll(tmp_path, offsets, light=None, extra=None, s=None, noise=0.0):
    rng = np.random.default_rng(0)
    frames = {}
    for f, (oR, oB) in offsets.items():
        sq = []
        for j, dg in enumerate((0.9, 1.3, 1.7)):
            D = np.array([K[0] * dg + oR, dg, K[2] * dg + oB]) + rng.normal(0, noise, 3)
            D -= math.log10((s or {}).get(f, 1.0))  # what the scan records
            sq.append(dict(material="white paint", object_id=f"obj{j}", basis="material",
                           avg=list(lin(D)), sd=[50.0, 50.0, 50.0], size=32))
        frames[f] = dict(light=(light or {}).get(f, "daylight"), s=(s or {}).get(f, 1.0), squares=sq)
    for f, fr in (extra or {}).items():
        frames[f] = fr
    p = tmp_path / "picks.json"
    p.write_text(json.dumps(dict(frames=frames)))
    return p


def shift(nc, c):
    """A channel's shift as the engine takes it: the master shift and the channel's own."""
    return nc["namicolor_master_shift"] + nc["namicolor_shift"][c]


def run(tmp_path, picks, *args):
    out = tmp_path / "out.json"
    pf.main([str(picks), "--json", str(out), *args])
    return json.loads(out.read_text())


def test_recovers_slopes_and_offsets(tmp_path):
    offs = {f"{i:02d}": (-0.10 - 0.01 * i, 0.20 + 0.01 * i) for i in range(5)}
    r = run(tmp_path, roll(tmp_path, offs))
    assert r["slopes"]["R"]["k"] == pytest.approx(K[0], abs=1e-6)
    assert r["slopes"]["B"]["k"] == pytest.approx(K[2], abs=1e-6)
    assert r["checks"] == []
    assert r["frames"]["03"]["R"]["fit"] == pytest.approx(-0.13, abs=1e-6)


def test_capture_exposure_is_normalized(tmp_path):
    offs = {f"{i:02d}": (-0.1, 0.2) for i in range(4)}
    r = run(tmp_path, roll(tmp_path, offs, s={"00": 2.0, "01": 2.0}))
    for f in offs:
        assert r["frames"][f]["R"]["fit"] == pytest.approx(-0.1, abs=1e-6)


SUN_ROLL = {"01": (-0.1, 0.2), "02": (-0.12, 0.22), "03": (-0.11, 0.21), "09": (-0.3, 0.5)}
SUN_LIGHT = {"01": "sun", "02": "sun", "03": "sun", "09": "lamp"}


def test_a_frame_keeps_its_own_offset_and_one_without_neutrals_takes_the_suns(tmp_path, capsys):
    extra = {"04": dict(light="sun", squares=[]), "10": dict(light="lamp", squares=[])}
    r = run(tmp_path, roll(tmp_path, SUN_ROLL, light=SUN_LIGHT, extra=extra))
    for f, offs in SUN_ROLL.items():
        for ch, off in zip("RB", offs, strict=True):
            assert r["frames"][f][ch]["fit"] == r["frames"][f][ch]["final"] == pytest.approx(off, abs=1e-6)
    sun = r["sun_offset"]
    assert sun["frames"] == ["01", "02", "03"]
    assert (sun["R"]["offset"], sun["B"]["offset"]) == pytest.approx((-0.11, 0.21), abs=1e-4)
    assert sun["B"]["spread"] == pytest.approx(0.01, abs=1e-6)
    # the lamp frame gets the same as the sun frame: nothing in the roll says what its light was
    for f in ("04", "10"):
        assert r["frames"][f]["B"] == {"final": sun["B"]["offset"]}
        assert any("no evidence of this frame's light" in note for note in r["frames"][f]["notes"])
    assert r["frames"]["09"]["from_sun"] == pytest.approx([-0.19, 0.29], abs=1e-4)
    assert "sun offset (mD): R -110" in capsys.readouterr().out


def test_no_other_frame_moves_a_frames_offset(tmp_path):
    offs = {"01": (-0.1, 0.2), "02": (-0.12, 0.22)}
    slopes = ("--slopes", f"{K[0]},{K[2]}")
    alone = run(tmp_path, roll(tmp_path, offs, light=SUN_LIGHT, noise=0.01), *slopes)["frames"]["01"]
    offs["09"] = (-0.3, 0.5)
    among = run(tmp_path, roll(tmp_path, offs, light=dict.fromkeys(offs, "sun"), noise=0.01), *slopes)["frames"]["01"]
    for ch in "RB":
        assert among[ch]["final"] == pytest.approx(alone[ch]["final"], abs=2e-3)  # the robust weights are the roll's


def test_only_material_in_direct_sun_gives_the_sun_offset(tmp_path, capsys):
    # neutrals under another light and an uncertain rock in the sun do not
    D = np.array([K[0] * 1.2 - 0.3, 1.2, K[2] * 1.2 + 0.5])
    rock = [dict(material="granite", object_id="rock", basis="uncertain", avg=list(lin(D)), sd=[50.0] * 3, size=32)]
    extra = {"04": dict(light="sun", squares=rock), "10": dict(light="sun", squares=[])}
    picks = roll(tmp_path, SUN_ROLL, extra=extra)
    r = run(tmp_path, picks, "--green", f"{DEN_G},{S_G}")
    assert r["sun_offset"] is None and r["no_offset"] == ["10"]
    assert "R" not in r["frames"]["10"] and "edit_profile" not in r["frames"]["10"]
    assert "no neutrals: offset unknown" in r["frames"]["10"]["notes"]
    assert "edit_profile" in r["frames"]["04"]
    assert "sun offset: none" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="--keep-light"):
        pf.main([str(picks), "--keep-light"])


def test_keep_light_gives_every_frame_the_sun_offset(tmp_path):
    extra = {"10": dict(light="night", squares=[])}
    picks = roll(tmp_path, SUN_ROLL, light=SUN_LIGHT, extra=extra)
    r = run(tmp_path, picks, "--green", f"{DEN_G},{S_G}", "--keep-light")
    assert r["manifest"]["keep_light"] is True and r["no_offset"] == []
    for fr in r["frames"].values():
        assert fr["as_recorded"] is True
        for ch in "RB":
            assert fr[ch]["final"] == r["sun_offset"][ch]["offset"]
        for key in ("namicolor_shift", "namicolor_master_shift"):
            assert fr["namicolor"][key] == r["frames"]["10"]["namicolor"][key]
    assert r["frames"]["09"]["B"]["fit"] == pytest.approx(0.5, abs=1e-6)  # still reported
    # what its neutrals show then is the light they stood in
    lamp = [row["resid_final"][1] for row in r["material"] if row["frame"] == "09"]
    assert lamp == pytest.approx([290.0] * 3, abs=1.0)


def test_an_unset_slope_stands_in_for_nothing(tmp_path, capsys):
    # two frames do not set a slope; without --slopes or --prior the roll's own
    # number is shown as such and no offset, verdict or profile is built on it
    picks = roll(tmp_path, {"01": (-0.1, 0.2), "02": (-0.12, 0.22)})
    data = json.loads(picks.read_text())
    D = np.array([K[0] * 1.1 + 0.2, 1.1, K[2] * 1.1 - 0.2])
    data["frames"]["01"]["squares"].append(dict(material="granite", object_id="rock", basis="uncertain",
                                                avg=list(lin(D)), sd=[50.0] * 3, size=32))
    for fr in data["frames"].values():
        fr["searches"] = 2
    picks.write_text(json.dumps(data))
    r = run(tmp_path, picks, "--green", f"{DEN_G},{S_G}")
    out = capsys.readouterr().out
    assert r["checks"]
    for ch in "RB":
        assert r["slopes"][ch]["k"] is None and r["slopes"][ch]["slope_source"] == "unset"
    assert r["slopes"]["R"]["roll_k"] == pytest.approx(K[0], abs=1e-6)
    assert "k_R not set; the roll alone gives" in out and "disagrees" not in out
    assert r["uncertain"] == [] and r["residual_summary"] == {}
    assert all("R" not in fr and "edit_profile" not in fr for fr in r["frames"].values())
    # a prior stands in for it: offsets, comparisons and profiles come back
    r = run(tmp_path, picks, "--green", f"{DEN_G},{S_G}", "--prior", "0.8,1.05,0.05")
    assert r["slopes"]["R"]["k"] is not None and r["uncertain"]
    assert "edit_profile" in r["frames"]["01"]


def test_preset_slopes_fit_offsets_only(tmp_path):
    offs = {"01": (-0.1, 0.2), "02": (-0.12, 0.22)}
    r = run(tmp_path, roll(tmp_path, offs), "--slopes", "0.8,1.05")
    assert r["slopes"]["B"]["k"] == 1.05
    assert r["frames"]["02"]["B"]["fit"] == pytest.approx(0.22, abs=1e-6)


def test_prior_settles_an_unset_slope(tmp_path):
    # two frames only: the slope is not set; the prior pulls it, the data move it
    offs = {"01": (-0.1, 0.2), "02": (-0.12, 0.22)}
    out = tmp_path / "out.json"
    pf.main([str(roll(tmp_path, offs, noise=0.01)), "--prior", "0.9,1.2,0.05", "--json", str(out)])
    r = json.loads(out.read_text())
    assert r["checks"]
    for ch, k0 in (("R", 0.9), ("B", 1.2)):
        s = r["slopes"][ch]
        lo, hi = sorted((s["k"], k0))
        assert lo <= s["posterior"] <= hi


def test_single_frame_of_uncertain_rows_takes_the_prior(tmp_path):
    # one frame, one granite boulder tagged uncertain: no slope evidence; the
    # prior sets it and the offset comes from the boulder, flagged weak
    D = np.array([K[0] * 1.2 - 0.1, 1.2, K[2] * 1.2 + 0.2])
    sq = [dict(material="granite", object_id="rock", basis="uncertain",
               avg=list(lin(D)), sd=[50.0] * 3, size=32)]
    p = tmp_path / "picks.json"
    p.write_text(json.dumps(dict(frames={"01": dict(light="daylight", squares=sq)})))
    with pytest.raises(SystemExit):
        pf.main([str(p)])
    r = run(tmp_path, p, "--prior", "1,1,0.15")
    assert r["slopes"]["R"]["k"] == 1.0 and r["slopes"]["R"]["fixed"] == "prior"
    assert len(r["weak"]) == 2
    f = r["frames"]["01"]
    assert f["R"]["final"] == pytest.approx(D[0] - D[1], abs=1e-9)
    assert "weak: uncertain rows only" in f["notes"]


def test_one_frames_slope_and_the_prior_count_by_their_errors(tmp_path):
    # a single frame carries a slope of its own, but resampling one frame has
    # no spread: its error is what one frame is known to miss a film's slope by
    r = run(tmp_path, roll(tmp_path, {"01": (-0.1, 0.2)}), "--prior", "1,1")
    for ch, c in (("R", 0), ("B", 2)):
        s = r["slopes"][ch]
        assert s["data_se"] is None and s["roll_se"] > pf.SLOPE_SD[c][1]
        w = 1 / s["roll_se"] ** 2, 1 / pf.PRIOR_SD ** 2
        assert s["k"] == s["posterior"] == pytest.approx((w[0] * K[c] + w[1]) / sum(w))
        assert s["slope_source"] == "prior_posterior"
    # uncertain rows at two levels in one frame do not set a slope either
    D = [np.array([K[0] * dg - 0.1, dg, K[2] * dg + 0.2]) for dg in (0.9, 1.4)]
    sq = [dict(material="granite", object_id=f"rock{i}", basis="uncertain",
               avg=list(lin(d)), sd=[50.0] * 3, size=32) for i, d in enumerate(D)]
    p = tmp_path / "unc.json"
    p.write_text(json.dumps(dict(frames={"01": dict(light="daylight", squares=sq)})))
    r = run(tmp_path, p, "--prior", "1,1,0.15")
    assert r["slopes"]["B"]["k"] == 1.0 and r["slopes"]["B"]["fixed"] == "prior"


def test_the_error_of_a_slope_falls_with_spread_and_with_frames():
    def rows(*frames):
        return [dict(frame=f"{i}", obj=f"{j}", basis="material", D=np.array([d, d, d]))
                for i, dg in enumerate(frames) for j, d in enumerate(dg)]

    for c in (0, 2):
        off_line, off_film = pf.SLOPE_SD[c]
        one = pf.slope_error(rows((0.8, 1.2)), c)
        assert one == pytest.approx(np.hypot(off_line / np.sqrt(0.08), off_film))
        assert pf.slope_error(rows((0.9, 1.1)), c) > one > pf.slope_error(rows((0.6, 1.4)), c)
        assert pf.slope_error(rows((0.8, 1.2), (0.7, 1.1)), c) == pytest.approx(one / np.sqrt(2))
        # a frame that says nothing about the slope neither helps nor counts as one more
        assert pf.slope_error(rows((0.8, 1.2), (1.0,), (1.1, 1.1)), c) == pytest.approx(one)
        assert pf.slope_error(rows((0.8,), (1.2,)), c) == np.inf


def test_frame_of_uncertain_rows_keeps_its_own_weak_offset(tmp_path):
    # a roll with material frames and one frame of a grey boulder only: the
    # boulder alone sets that frame's offset, flagged weak
    offs = {f"{i:02d}": (-0.10 + 0.02 * (i % 2), 0.20) for i in range(4)}
    D = np.array([K[0] * 1.2 - 0.3, 1.2, K[2] * 1.2 + 0.5])
    sq = [dict(material="granite", object_id="rock", basis="uncertain",
               avg=list(lin(D)), sd=[50.0] * 3, size=32)]
    r = run(tmp_path, roll(tmp_path, offs, extra={"09": dict(light="daylight", squares=sq)}))
    f = r["frames"]["09"]
    assert f["R"]["fit"] == pytest.approx(-0.3, abs=1e-6)
    assert f["R"]["final"] == f["R"]["fit"] and f["R"]["se"] >= pf.TOL / 1000.0
    assert "weak: uncertain rows only" in f["notes"]
    assert r["slopes"]["R"]["k"] == pytest.approx(K[0], abs=1e-6)  # never moves the slope


def test_fold_decodes_neutrals_to_equal_codes(tmp_path):
    offs = {f"{i:02d}": (-0.1 - 0.01 * i, 0.2 + 0.01 * i) for i in range(4)}
    s = {"00": 2.0}
    r = run(tmp_path, roll(tmp_path, offs, s=s), "--green", f"{DEN_G},{S_G}", "--input-gain", str(GAIN))
    for f in offs:
        nc = r["frames"][f]["namicolor"]
        parse_adjustments(r["frames"][f]["edit_profile"]["adjustments"])
        final = (r["frames"][f]["R"]["final"], r["frames"][f]["B"]["final"])
        for dg in (0.8, 1.5):  # a neutral at this scene density, as the scan records it
            D = np.array([K[0] * dg + final[0], dg, K[2] * dg + final[1]]) - math.log10(s.get(f, 1.0))
            q = [
                (1 - GAIN * math.log10(16 * 10 ** (-D[c])) + shift(nc, c))
                / (1 - nc["namicolor_gain"][c])
                for c in range(3)
            ]
            assert q[0] == pytest.approx(q[1], abs=1e-9)
            assert q[2] == pytest.approx(q[1], abs=1e-9)


def test_default_input_gain_decodes_at_cineon_spacing(tmp_path, capsys):
    # without --input-gain the fold is scene-linear: one unit of film density
    # moves the Cineon code by 500 (0.002 D per code), whatever den_G is
    offs = {f"{i:02d}": (-0.1, 0.2) for i in range(4)}
    for den_g in (1.0, 2.0):
        r = run(tmp_path, roll(tmp_path, offs), "--green", f"{den_g},{S_G}")
        nc = r["frames"]["00"]["namicolor"]
        g = namicolor_fold.G_CINEON * den_g
        q = [
            (1 - g * math.log10(16 * 10 ** (-D)) + shift(nc, 1)) / (1 - nc["namicolor_gain"][1])
            for D in (1.0, 2.0)
        ]
        assert 1023 * (q[1] - q[0]) == pytest.approx(500, abs=0.1)
    assert "WARNING" not in capsys.readouterr().out
    run(tmp_path, roll(tmp_path, offs), "--green", f"1,{S_G}", "--input-gain", "1")
    assert "steeper than scene-linear" in capsys.readouterr().out


def test_master_shift_places_the_film_and_channel_shifts_hold_the_colour(tmp_path, capsys):
    # green is the fit's reference, so its shift is where the film sits in the capture's range: the master
    # shift, which the engine adds to every channel's. Red and blue keep what they differ from it by.
    r = run(tmp_path, roll(tmp_path, {f"{i:02d}": (-0.1, 0.2) for i in range(4)}), "--green", f"{DEN_G},{S_G}")
    for fr in r["frames"].values():
        nc, total = fr["namicolor"], fr["diagnostics"]["shift"]
        assert nc["namicolor_master_shift"] == total[1] == pytest.approx(S_G)
        assert nc["namicolor_shift"][1] == 0.0
        assert [shift(nc, c) for c in range(3)] == pytest.approx(total, abs=1e-12)
    assert "NamiColorMasterShift=" in capsys.readouterr().out
    # a channel far down the capture's range (blue under a white light) has a shift below -1 in all,
    # which no one slider holds; placed and coloured apart, each part is within the span
    offs = {f"{i:02d}": (-0.1, 1.2) for i in range(4)}
    base_rgb = ",".join(str(float(v)) for v in lin(np.array([K[0] * 0.35 - 0.1, 0.35, K[2] * 0.35 + 1.2])))
    r = run(tmp_path, roll(tmp_path, offs), "--base", base_rgb, "--black-mode", "luminance_black")
    for f in offs:
        nc, total = r["frames"][f]["namicolor"], r["frames"][f]["diagnostics"]["shift"]
        assert min(total) < -namicolor_fold.SHIFT_SPAN
        parse_adjustments(r["frames"][f]["edit_profile"]["adjustments"])
        assert [shift(nc, c) for c in range(3)] == pytest.approx(total, abs=1e-12)
    assert "WARNING" not in capsys.readouterr().out
    # a base so far down that the parts cannot hold it either is said, not hidden
    deep = ",".join(str(float(v)) for v in lin(np.array([K[0] * 1.6 - 0.1, 1.6, K[2] * 1.6 + 1.2])))
    r = run(tmp_path, roll(tmp_path, offs), "--base", deep, "--black-mode", "luminance_black")
    assert "outside what the sliders hold" in capsys.readouterr().out
    assert any("outside what the sliders hold" in note for note in r["weak"])


def test_base_anchor_puts_the_film_base_at_cineon_black(tmp_path, capsys):
    # --base sets s_G so the base decodes to code 95, for any frame's s;
    # a neutral thinner than the base is flagged; the JSON is a valid typed payload
    offs = {f"{i:02d}": (-0.1, 0.2) for i in range(4)}
    s = {"01": 2.0}
    # Base at D_G=0.35 on the neutral line, sampled in frame 01 (s=2)
    base_d = np.array([K[0] * 0.35 - 0.1, 0.35, K[2] * 0.35 + 0.2]) - math.log10(2.0)
    base_rgb = ",".join(str(float(v)) for v in lin(base_d))
    r = run(tmp_path, roll(tmp_path, offs, s=s), "--base", base_rgb, "--base-frame", "01",
            "--black-mode", "luminance_black")
    nc = r["frames"]["00"]["namicolor"]
    parse_adjustments(r["frames"]["00"]["edit_profile"]["adjustments"])
    g = nc["namicolor_input_gain"]
    assert g == pytest.approx(namicolor_fold.G_CINEON) and nc["namicolor_fit_base"] is False
    q_g = (1 - g * math.log10(16 * 10 ** -0.35) + shift(nc, 1)) / (1 - nc["namicolor_gain"][1])
    assert 1023 * q_g == pytest.approx(95, abs=1e-6)
    assert "WARNING" not in capsys.readouterr().out
    run(tmp_path, roll(tmp_path, offs), "--base", ",".join([str(65535 * 10 ** -1.0)] * 3))
    assert "thinner than D_G 1.000" in capsys.readouterr().out


def test_mask_fits_the_density_art_aligns(tmp_path):
    # neutrals follow the model in masked density (ART: 0.7 + M (D - 0.7));
    # the scan holds the unmasked density, so only --matrix recovers the slopes
    M = np.array([[1.1, -0.15, 0.05], [-0.05, 1.1, -0.05], [0.0, -0.2, 1.2]])
    Minv = np.linalg.inv(M)
    frames = {}
    for i in range(5):
        sq = []
        for j, dg in enumerate((0.9, 1.3, 1.7)):
            Dm = np.array([K[0] * dg - 0.1 - 0.01 * i, dg, K[2] * dg + 0.2])
            D = 0.7 + Minv @ (Dm - 0.7)
            sq.append(dict(material="white paint", object_id=f"o{j}", basis="material",
                           avg=list(lin(D)), sd=[50.0] * 3, size=32))
        frames[f"{i:02d}"] = dict(light="daylight", squares=sq)
    p = tmp_path / "picks.json"
    p.write_text(json.dumps(dict(frames=frames)))
    r = run(tmp_path, p, "--matrix", ",".join(str(v) for v in M.ravel()))
    assert r["slopes"]["R"]["k"] == pytest.approx(K[0], abs=1e-6)
    assert r["slopes"]["B"]["k"] == pytest.approx(K[2], abs=1e-6)
    r0 = run(tmp_path, p)  # without the mask the fit sees other slopes
    assert abs(r0["slopes"]["R"]["k"] - K[0]) > 0.01


def test_uniform_surface_recovers_slope_without_polluting_neutral_offsets(tmp_path):
    # Each frame has only ONE neutral material (zero neutral slope span), plus
    # a shaded non-neutral uniform_surface with a large intrinsic colour shift
    # (+0.35 D in R, -0.25 D in B). Combined fit must set the slope accurately
    # while keeping every frame's neutral offset strictly unpolluted.
    offs = {f"{i:02d}": (-0.10 - 0.02 * i, 0.20 + 0.01 * i) for i in range(4)}
    frames = {}
    for i, (f, (oR, oB)) in enumerate(offs.items()):
        dg_mat = 1.0 + 0.05 * i
        D_mat = np.array([K[0] * dg_mat + oR, dg_mat, K[2] * dg_mat + oB])
        sq = [dict(material="white paint", object_id="sign", basis="material",
                   avg=list(lin(D_mat)), sd=[30.0] * 3, size=32)]
        # Coloured uniform wall with shading from D_G = 0.7 to 1.4 (and two repeats at "bright")
        c_shift = np.array([0.35 - 0.05 * i, 0.0, -0.25 + 0.04 * i])
        for lvl, dg in (("dark", 0.7), ("bright", 1.4), ("bright", 1.4)):
            D_s = np.array([K[0] * dg + oR, dg, K[2] * dg + oB]) + c_shift
            sq.append(dict(material="beige stucco", object_id="wall", basis="uniform_surface",
                           level=lvl, avg=list(lin(D_s)), sd=[30.0] * 3, size=32))
        frames[f] = dict(light="daylight", s=1.0, searches=1, squares=sq)
    p = tmp_path / "surf.json"
    p.write_text(json.dumps(dict(frames=frames)))
    r = run(tmp_path, p, "--green", f"{DEN_G},{S_G}")
    assert r["checks"] == []
    assert r["slopes"]["R"]["k"] == pytest.approx(K[0], abs=1e-6)
    assert r["slopes"]["B"]["k"] == pytest.approx(K[2], abs=1e-6)
    assert r["slopes"]["R"]["informative_frames"] == 4
    assert len(r["uniform_surface"]) == 8  # 2 levels ("dark", "bright") x 4 frames
    for f, (oR, oB) in offs.items():
        assert r["frames"][f]["R"]["fit"] == pytest.approx(oR, abs=1e-6)
        assert r["frames"][f]["B"]["fit"] == pytest.approx(oB, abs=1e-6)


def test_uniform_surface_without_level_keeps_squares_distinct(tmp_path):
    # Omitting `level` keeps each square on the same `(frame, object_id)` as a
    # separate brightness observation instead of averaging them into one point.
    frames = {}
    for i in range(4):
        sq = [dict(material="white paint", object_id="card", basis="material",
                   avg=list(lin(np.array([K[0] * 1.0 - 0.1, 1.0, K[2] * 1.0 + 0.2]))),
                   sd=[30.0] * 3, size=32)]
        for dg in (0.65, 1.25):
            D_s = np.array([K[0] * dg + 0.25, dg, K[2] * dg - 0.15])
            sq.append(dict(material="concrete", object_id="pier", basis="uniform_surface",
                           avg=list(lin(D_s)), sd=[30.0] * 3, size=32))
        frames[f"F{i}"] = dict(light="daylight", s=1.0, squares=sq)
    p = tmp_path / "nolevel.json"
    p.write_text(json.dumps(dict(frames=frames)))
    r = run(tmp_path, p)
    assert r["checks"] == []
    assert r["slopes"]["R"]["k"] == pytest.approx(K[0], abs=1e-6)
    assert r["slopes"]["B"]["k"] == pytest.approx(K[2], abs=1e-6)
    assert len(r["uniform_surface"]) == 8


def test_uniform_surface_only_sets_slope_with_uncertain_offsets(tmp_path):
    # No material rows, 4 frames of uniform_surface pairs + uncertain boulders:
    # slope is SET by the roll (never by uncertain), offsets come from uncertain.
    frames = {}
    for i in range(4):
        oR, oB = -0.10, 0.20
        # Put a tilted uncertain boulder that would bias k if ever included in slope
        D_u = np.array([1.25 * (0.8 + 0.2 * i) + oR, 0.8 + 0.2 * i, 0.70 * (0.8 + 0.2 * i) + oB])
        sq = [dict(material="granite", object_id="rock", basis="uncertain",
                   avg=list(lin(D_u)), sd=[30.0] * 3, size=32)]
        for dg in (0.7, 1.3):
            D_s = np.array([K[0] * dg + oR + 0.3, dg, K[2] * dg + oB - 0.2])
            sq.append(dict(material="plaster", object_id="wall", basis="uniform_surface",
                           avg=list(lin(D_s)), sd=[30.0] * 3, size=32))
        frames[f"F{i}"] = dict(light="daylight", s=1.0, squares=sq)
    p = tmp_path / "surf_unc.json"
    p.write_text(json.dumps(dict(frames=frames)))
    r = run(tmp_path, p)
    assert r["checks"] == []
    assert r["slopes"]["R"]["slope_source"] == "roll"
    assert r["slopes"]["R"]["k"] == pytest.approx(K[0], abs=1e-6)
    assert r["slopes"]["B"]["k"] == pytest.approx(K[2], abs=1e-6)
    assert "offsets from uncertain rows only" in r["weak"]
    assert r["material"] == []
    assert r["uncertain_doubt"] >= pf.TOL / 1000.0
    for i in range(4):
        assert r["frames"][f"F{i}"]["R"]["se"] >= pf.TOL / 1000.0
        assert r["frames"][f"F{i}"]["B"]["se"] >= pf.TOL / 1000.0


def test_uniform_surface_scale_does_not_leak_into_neutral_errors(tmp_path):
    # Codex P1-1 regression: adding clean synthetic uniform_surface rows must NOT
    # deflate the neutral MAD scale or the error of a neutral offset at fixed slope.
    offs = {"00": (-0.10, 0.20), "01": (-0.08, 0.22), "02": (-0.06, 0.24)}
    frames_mat = {}
    for f, (oR, oB) in offs.items():
        D_m = np.array([K[0] * 0.8 + oR, 0.8, K[2] * 0.8 + oB])
        frames_mat[f] = dict(
            light="daylight", s=1.0,
            squares=[dict(material="white paint", object_id="card", basis="material",
                          avg=list(lin(D_m)), sd=[1.0] * 3, size=32)],
        )
    p_mat = tmp_path / "mat_only.json"
    p_mat.write_text(json.dumps(dict(frames=frames_mat)))
    r_mat = run(tmp_path, p_mat, "--slopes", f"{K[0]},{K[2]}")

    frames_both = json.loads(p_mat.read_text())["frames"]
    for s_idx in range(4):
        frames_both[f"S{s_idx}"] = dict(
            light="indoor", s=1.0,
            squares=[
                dict(material="stucco", object_id="wall", basis="uniform_surface",
                     level=lvl,
                     avg=list(lin(np.array([K[0] * dg + 0.15, dg, K[2] * dg - 0.10]))),
                     sd=[1.0] * 3, size=32)
                for lvl, dg in (("dark", 0.5), ("bright", 1.1))
            ],
        )
    p_both = tmp_path / "mat_and_surf.json"
    p_both.write_text(json.dumps(dict(frames=frames_both)))
    r_both = run(tmp_path, p_both, "--slopes", f"{K[0]},{K[2]}")

    for f in offs:
        for ch in ("R", "B"):
            assert r_both["frames"][f][ch]["se"] == pytest.approx(r_mat["frames"][f][ch]["se"], rel=1e-9)
            assert r_both["frames"][f][ch]["se"] >= pf.SIG_MODEL - 1e-9


def test_uniform_surface_does_not_combine_span_across_groups_or_fake_frames(tmp_path):
    # 1 material at 0.6 + 1 uniform_surface at 1.4 in each frame => 0 within-group span.
    # Also 2 frames each having 3 surfaces => still only 2 informative frames (< 3 => NOT SET).
    frames = {}
    for i in range(2):
        sq = [dict(material="white paint", object_id="m", basis="material",
                   avg=list(lin(np.array([K[0] * 0.6 - 0.1, 0.6, K[2] * 0.6 + 0.2]))),
                   sd=[30.0] * 3, size=32)]
        for s_idx in range(3):
            for dg in (0.7, 1.3):
                D_s = np.array([K[0] * dg + 0.1 * s_idx, dg, K[2] * dg - 0.1 * s_idx])
                sq.append(dict(material="concrete", object_id=f"w{s_idx}", basis="uniform_surface",
                               avg=list(lin(D_s)), sd=[30.0] * 3, size=32))
        frames[f"F{i}"] = dict(light="daylight", s=1.0, searches=2, squares=sq)
    # Third frame has only 1 material + 1 single-spot uniform_surface far apart in D_G
    frames["F2"] = dict(light="daylight", s=1.0, searches=2, squares=[
        dict(material="white paint", object_id="m", basis="material",
             avg=list(lin(np.array([K[0] * 0.6 - 0.1, 0.6, K[2] * 0.6 + 0.2]))),
             sd=[30.0] * 3, size=32),
        dict(material="concrete", object_id="lonely", basis="uniform_surface",
             avg=list(lin(np.array([K[0] * 1.5 + 0.2, 1.5, K[2] * 1.5 - 0.1]))),
             sd=[30.0] * 3, size=32),
    ])
    p = tmp_path / "two_frames.json"
    p.write_text(json.dumps(dict(frames=frames)))
    r = run(tmp_path, p)
    assert r["checks"]  # NOT SET: only 2 informative frames
    assert r["slopes"]["R"]["informative_frames"] == 2
    assert r["slopes"]["R"]["data_se"] is None
    assert r["slopes"]["R"]["k"] is None


def test_uniform_surface_warns_when_disagreeing_with_material(tmp_path, capsys):
    frames = {}
    for i in range(3):
        sq = []
        for j, dg in enumerate((0.7, 1.3)):
            D_m = np.array([0.80 * dg - 0.1, dg, 1.05 * dg + 0.2])
            sq.append(dict(material="white paint", object_id=f"m{j}", basis="material",
                           avg=list(lin(D_m)), sd=[30.0] * 3, size=32))
            # Deliberately biased surface (e.g. sunlit vs blue-sky shadow -> k_B off by +0.20)
            D_s = np.array([0.80 * dg + 0.2, dg, 1.25 * dg - 0.1])
            sq.append(dict(material="stucco", object_id="bad_wall", basis="uniform_surface",
                           avg=list(lin(D_s)), sd=[30.0] * 3, size=32))
        frames[f"F{i}"] = dict(light="daylight", s=1.0, squares=sq)
    p = tmp_path / "disagree.json"
    p.write_text(json.dumps(dict(frames=frames)))
    r = run(tmp_path, p)
    out = capsys.readouterr().out
    assert "by_basis" in r["slopes"]["B"]
    assert r["slopes"]["B"]["by_basis"]["material"] == pytest.approx(1.05, abs=1e-4)
    assert r["slopes"]["B"]["by_basis"]["uniform_surface"] == pytest.approx(1.25, abs=1e-4)
    assert r["slopes"]["B"]["by_basis"]["diff"] == pytest.approx(0.20, abs=1e-4)
    assert r["slopes"]["B"]["by_basis"]["diff_boot90"] is not None
    assert "disagrees between material" in out
    assert any("k_B disagrees" in w for w in r["weak"])


def test_uniform_surface_warns_with_single_informative_surface_frame(tmp_path, capsys):
    # 2 informative material frames + 1 informative uniform_surface frame that
    # disagrees by +0.23 (e.g. glossy table specular glare on Pro 160NS) MUST warn,
    # whereas a 0-informative (<0.3 D_G span) noisy surface must NOT warn.
    frames = {}
    for i in range(2):
        sq = []
        for j, dg in enumerate((0.7, 1.3)):
            D_m = np.array([0.80 * dg - 0.1, dg, 1.15 * dg + 0.2])
            sq.append(dict(material="white paint", object_id=f"m{j}", basis="material",
                           avg=list(lin(D_m)), sd=[30.0] * 3, size=32))
        frames[f"M{i}"] = dict(light="daylight", s=1.0, squares=sq)
    # Single informative uniform_surface frame with biased k_B = 1.40
    sq_s = [dict(material="white paint", object_id="m0", basis="material",
                 avg=list(lin(np.array([0.80 * 0.9 - 0.1, 0.9, 1.15 * 0.9 + 0.2]))),
                 sd=[30.0] * 3, size=32)]
    for dg in (0.6, 1.2):
        D_s = np.array([0.80 * dg + 0.2, dg, 1.40 * dg - 0.1])
        sq_s.append(dict(material="wood table", object_id="table", basis="uniform_surface",
                         avg=list(lin(D_s)), sd=[30.0] * 3, size=32))
    frames["S0"] = dict(light="indoor", s=1.0, squares=sq_s)
    p = tmp_path / "one_inf_surf.json"
    p.write_text(json.dumps(dict(frames=frames)))
    r = run(tmp_path, p)
    out = capsys.readouterr().out
    assert r["slopes"]["B"]["by_basis"]["material_informative_frames"] == 2
    assert r["slopes"]["B"]["by_basis"]["uniform_surface_informative_frames"] == 1
    assert r["slopes"]["B"]["by_basis"]["diff_boot90"] is None
    assert "fewer than 2 informative frames" in r["slopes"]["B"]["by_basis"]["diff_boot_reason"]
    assert "disagrees between material" in out
    assert any("k_B disagrees" in w for w in r["weak"])

    # Now shrink S0 surface span below 0.3 D_G -> 0 informative surface frames -> no warning
    frames["S0"]["squares"] = frames["S0"]["squares"][:1] + [
        dict(material="wood table", object_id="table", basis="uniform_surface",
             avg=list(lin(np.array([0.80 * dg + 0.2, dg, 1.40 * dg - 0.1]))),
             sd=[30.0] * 3, size=32)
        for dg in (0.80, 0.95)
    ]
    p2 = tmp_path / "zero_inf_surf.json"
    p2.write_text(json.dumps(dict(frames=frames)))
    r2 = run(tmp_path, p2)
    out2 = capsys.readouterr().out
    assert r2["slopes"]["B"]["by_basis"]["uniform_surface_informative_frames"] == 0
    assert "disagrees between material" not in out2


def test_a_base_gives_the_soft_toe_unless_a_black_mode_is_named(tmp_path):
    picks = roll(tmp_path, {f"{i:02d}": (-0.1, 0.2) for i in range(4)})
    base = ["--base", ",".join(str(float(v)) for v in lin(np.array([K[0] * 0.35 - 0.1, 0.35, K[2] * 0.35 + 0.2])))]

    def settings(*args):
        r = run(tmp_path, picks, *args)
        nc = r["frames"]["00"]["namicolor"]
        return r["manifest"]["soft_toe_p"], nc["black_mode"], bool(nc["hd_curve_g"])

    assert settings(*base) == (namicolor.SOFT_TOE_DEFAULT_P, "open_linear", True)
    assert settings(*base, "--soft-toe", "4") == (4.0, "open_linear", True)
    for mode in ("luminance_black", "open_linear"):
        assert settings(*base, "--black-mode", mode) == (None, mode, False)
    assert settings("--green", f"{DEN_G},{S_G}") == (None, "open_linear", False)


def test_soft_toe_emits_valid_hd_curves_and_suppresses_shadow_cast(tmp_path):
    # Warm-indoor frame: blue neutral density sits closer to film base than green/red.
    offs = {f"{i:02d}": (-0.05, -0.18) for i in range(4)}
    base_d = np.array([0.15, 0.22, 0.30])
    base_rgb = ",".join(str(float(v)) for v in lin(base_d))
    picks_p = roll(tmp_path, offs)

    r_lin = run(tmp_path, picks_p, "--base", base_rgb, "--black-mode", "open_linear")
    r_toe = run(tmp_path, picks_p, "--base", base_rgb, "--soft-toe", "2.5")

    assert r_toe["manifest"]["black_mode"] == "open_linear"
    assert r_toe["manifest"]["soft_toe_p"] == pytest.approx(2.5)
    nc = r_toe["frames"]["00"]["namicolor"]
    parse_adjustments(r_toe["frames"]["00"]["edit_profile"]["adjustments"])
    assert nc["black_mode"] == "open_linear"
    assert nc["namicolor_gain"] == [0.0, 0.0, 0.0]
    assert nc["namicolor_shift"] == [0.0, 0.0, 0.0]

    # Each channel has strictly increasing (d, h) knots starting right at base_d[ch]
    curves = {}
    for ch, key in ((0, "hd_curve_r"), (1, "hd_curve_g"), (2, "hd_curve_b")):
        pts = nc[key]
        assert len(pts) == len(namicolor_fold.SOFT_TOE_OFFSETS_D) + 1
        ds = np.array([pt[0] for pt in pts])
        hs = np.array([pt[1] for pt in pts])
        assert ds[0] == pytest.approx(base_d[ch], abs=1e-9)
        assert np.all(np.diff(ds) > 0.0)
        assert np.all(np.diff(hs) > 0.0)
        # Bounded sub-base slope (<= 0.45 EV per 0.01 D)
        end_slope_ev = float(namicolor.pchip_slopes(ds, hs)[0]) * 0.01 / math.log10(2.0)
        assert 0.0 < end_slope_ev <= 0.45
        curves[ch] = (ds, hs)

    # Diagnostics must evaluate emitted PCHIP curves (not stale linear gain/shift)
    bcheck = r_toe["frames"]["00"]["diagnostics"]["base_anchor_check"]
    assert bcheck["mode"] == "soft_toe_pchip"
    for ch in range(3):
        h_pchip_base = namicolor.pchip_eval(curves[ch][0], curves[ch][1], base_d[ch])
        assert bcheck["h"][ch] == pytest.approx(h_pchip_base, abs=1e-9)

    # Midtone fidelity: at D_base + 0.75 D, exact PCHIP soft-toe matches open_linear within 0.002 dex
    nc_lin = r_lin["frames"]["00"]["namicolor"]
    g = nc_lin["namicolor_input_gain"]
    log16 = math.log10(16.0)
    for ch in range(3):
        d_mid = base_d[ch] + 0.75
        q_lin = (1.0 + g * (d_mid - log16) + shift(nc_lin, ch)) / (1.0 - nc_lin["namicolor_gain"][ch])
        h_lin = (1023.0 * q_lin - 685.0) / 300.0
        h_toe = namicolor.pchip_eval(curves[ch][0], curves[ch][1], d_mid)
        assert abs(h_toe - h_lin) < 0.002

    # Deep warm-indoor shadow (+0.06 G, +0.01 B above base): evaluated via exact PCHIP
    # (no clamping!), soft-toe pulls B down sharply relative to G (>0.4 EV suppression).
    d_sh = base_d + np.array([0.08, 0.06, 0.01])
    h_lin_sh = []
    h_toe_sh = []
    for ch in range(3):
        q_l = (1.0 + g * (d_sh[ch] - log16) + shift(nc_lin, ch)) / (1.0 - nc_lin["namicolor_gain"][ch])
        h_lin_sh.append((1023.0 * q_l - 685.0) / 300.0)
        h_toe_sh.append(namicolor.pchip_eval(curves[ch][0], curves[ch][1], d_sh[ch]))
    bg_lin_ev = (h_lin_sh[2] - h_lin_sh[1]) / math.log10(2.0)
    bg_toe_ev = (h_toe_sh[2] - h_toe_sh[1]) / math.log10(2.0)
    assert bg_lin_ev - bg_toe_ev > 0.4

    # Sub-base grain noise (-0.01 D below base_d) extrapolates smoothly and boundedly
    for ch in range(3):
        h_at_base = namicolor.pchip_eval(curves[ch][0], curves[ch][1], base_d[ch])
        h_below = namicolor.pchip_eval(curves[ch][0], curves[ch][1], base_d[ch] - 0.01)
        drop_ev = (h_at_base - h_below) / math.log10(2.0)
        assert 0.0 < drop_ev <= 0.45


def test_soft_toe_warns_when_neutral_reference_sits_in_toe_and_missing_matrix_basis(tmp_path, capsys):
    # Neutral sitting at +0.06 G, +0.01 B above base triggers toe_neutral_shifts_ev warning;
    # non-identity --matrix without --basis triggers MatrixBasis warning.
    base_d = np.array([0.15, 0.22, 0.30])
    base_rgb = ",".join(str(float(v)) for v in lin(base_d))
    frames = {
        "F0": dict(
            light="warm", s=1.0,
            squares=[dict(material="dark sign", object_id="sign", basis="material",
                          avg=list(lin(base_d + np.array([0.08, 0.06, 0.01]))),
                          sd=[20.0] * 3, size=32)],
        )
    }
    p = tmp_path / "dark_neutral.json"
    p.write_text(json.dumps(dict(frames=frames)))
    M = "1.0,0.2,0.0,0.0,1.0,0.0,0.0,0.0,1.0"
    r = run(tmp_path, p, "--slopes", f"{K[0]},{K[2]}", "--base", base_rgb, "--soft-toe", "2.5", "--matrix", M)
    out = capsys.readouterr().out
    assert "sits inside the soft-toe transition" in out
    assert "non-identity --matrix emitted without a valid JSON --basis" in out
    assert "toe_neutral_shifts_ev" in r["frames"]["F0"]["diagnostics"]

    # Mismatched input_gamma in --basis must also be rejected and warned
    bad_basis = json.dumps(dict(v=1, color_space="input", profile="(none)", input_gamma="2.2", source="TestCam"))
    r_badg = run(tmp_path, p, "--slopes", f"{K[0]},{K[2]}", "--base", base_rgb, "--soft-toe", "2.5",
                 "--matrix", M, "--basis", bad_basis)
    out_badg = capsys.readouterr().out
    assert "non-identity --matrix emitted without a valid JSON --basis" in out_badg
    assert "matrix_basis" not in r_badg["frames"]["F0"]["namicolor"]


def test_soft_toe_exposure_multiplier_s_invariance(tmp_path):
    offs = {f"{i:02d}": (-0.1, 0.2) for i in range(4)}
    s_map = {"01": 2.0}
    base_d_ref = np.array([0.16, 0.22, 0.29])
    base_rgb_f01 = ",".join(str(float(v)) for v in lin(base_d_ref - math.log10(2.0)))
    r = run(tmp_path, roll(tmp_path, offs, s=s_map), "--base", base_rgb_f01, "--base-frame", "01", "--soft-toe")

    # Frame 00 (s=1) and frame 01 (s=2) must map the same physical density D_ref
    # to the exact same h_soft (frame 01's knots shift by -log10(2) in d, identical h).
    nc0 = r["frames"]["00"]["namicolor"]
    nc1 = r["frames"]["01"]["namicolor"]
    for key in ("hd_curve_r", "hd_curve_g", "hd_curve_b"):
        d0 = np.array([pt[0] for pt in nc0[key]])
        h0 = np.array([pt[1] for pt in nc0[key]])
        d1 = np.array([pt[0] for pt in nc1[key]])
        h1 = np.array([pt[1] for pt in nc1[key]])
        np.testing.assert_allclose(d1, d0 - math.log10(2.0), atol=1e-9)
        # the squares' sd is not scaled by s, so the frames weigh their neutrals a little differently
        np.testing.assert_allclose(h1, h0, atol=1e-5)


def test_soft_toe_guardrails(tmp_path, capsys):
    offs = {f"{i:02d}": (-0.1, 0.2) for i in range(4)}
    p = roll(tmp_path, offs)
    base_rgb = ",".join(str(float(v)) for v in lin(np.array([0.15, 0.22, 0.30])))
    with pytest.raises(SystemExit, match="--soft-toe requires --base"):
        run(tmp_path, p, "--green", f"{DEN_G},{S_G}", "--soft-toe")
    with pytest.raises(SystemExit, match="BlackMode=open_linear"):
        run(tmp_path, p, "--base", base_rgb, "--soft-toe", "--black-mode", "luminance_black")
    with pytest.raises(SystemExit, match="sharpness P"):
        run(tmp_path, p, "--base", base_rgb, "--soft-toe", "0.1")
    # Mis-sampled dense --base (e.g. film holder mask denser than on-film R/B) must warn cleanly
    dense_base_rgb = ",".join(str(float(v)) for v in lin(np.array([0.85, 0.22, 1.35])))
    r_bad = run(tmp_path, p, "--base", dense_base_rgb, "--soft-toe")
    out_bad = capsys.readouterr().out
    assert "at or below --base in R/B" in out_bad
    assert any("at or below --base in R/B" in w for w in r_bad["weak"])


def near_base_roll(tmp_path, wrong=0.0, base=True):
    """Two frames of one light, their neutrals from near the base up; in the first the one nearest the
    base is off by ``wrong`` D in blue. The base is 0.3 D in green."""
    greens = [0.32, 0.9, 1.4]
    frames = {}
    for f in ("a", "b", "c"):
        squares = []
        for i, g in enumerate(greens):
            D = [0.8 * g + 0.05, g, 1.1 * g + 0.1 + (wrong if f == "a" and i == 0 else 0)]
            avg = lin(np.array(D)).tolist()
            squares.append({"basis": "material", "object_id": f"o{i}", "avg": avg, "sd": [v * 0.01 for v in avg]})
        frames[f] = {"light": "daylight", "squares": squares}
    level = ",".join(str(v) for v in lin(np.array([0.8 * 0.3 + 0.05, 0.3, 1.1 * 0.3 + 0.1])))
    args = ["--slopes", "0.8,1.1", *(["--base", level] if base else [])]
    picks = tmp_path / "near.json"
    picks.write_text(json.dumps({"frames": frames}))
    return run(tmp_path, picks, *args)


def test_a_neutral_near_the_base_hardly_moves_its_frame(tmp_path):
    exact = near_base_roll(tmp_path)["frames"]["a"]["B"]["final"]
    unweighted = near_base_roll(tmp_path, wrong=0.05, base=False)["frames"]["a"]["B"]["final"] - exact
    weighted = near_base_roll(tmp_path, wrong=0.05)["frames"]["a"]["B"]["final"] - exact
    assert abs(weighted) < abs(unweighted) / 5


def test_light_error_is_one_far_from_the_base_and_grows_towards_it():
    assert pf.light_error(3.3) == pytest.approx(1, abs=1e-3)
    assert pf.light_error(0.0167) == pytest.approx(26.6, abs=0.1)
    assert pf.light_error(0.0167, 2.5) == pytest.approx(10.9, abs=0.1)
    assert math.isfinite(pf.light_error(-0.1))


DECADES = 5 / 3
BASE_D = np.array([0.2, 0.3, 0.5])
OFFSETS = {0: 0.04, 2: 0.26}
SLOPES = {0: 0.8, 2: 1.1}


def toed(green_line, p=2.5):
    """The densities of a neutral whose straight lines give ``green_line`` D in green, each channel run into
    the base through the soft toe; the inverse of what the toe curve renders."""
    light = {c: (k * green_line + o - BASE_D[c]) * DECADES / k for c, k, o in ((1, 1.0, 0.0), *(
        (c, SLOPES[c], OFFSETS[c]) for c in SLOPES))}
    return np.array([BASE_D[c] + math.log10(1 + 10 ** (p * light[c])) / p * {1: 1.0, **SLOPES}[c] / DECADES
                     for c in range(3)])


def neutrals(*densities, frame="a", sd=0.002):
    return [dict(frame=frame, obj=f"o{i}", material="grey", basis="material", D=np.asarray(d), sd=np.full(3, sd))
            for i, d in enumerate(densities)]


def fit_neutrals(rows, toe):
    meta = {r["frame"]: dict(light="stage", s=1.0, searches=1) for r in rows}
    evidence = dict(material=rows, uniform_surface=[], uncertain=[], C=[])
    return pf.fit_roll(evidence, meta, slopes=SLOPES, base=pf.FilmBase(BASE_D, DECADES, toe))


def test_neutrals_near_the_base_are_read_through_the_toe():
    near = neutrals(toed(0.3), toed(0.35))
    assert min(near[0]["D"] - BASE_D) > 0.02  # above the base, and well into the toe
    straight, through = (fit_neutrals(near, toe).offsets["a"] for toe in (None, 2.5))
    assert through == pytest.approx((OFFSETS[0], OFFSETS[2]), abs=1e-9)
    assert abs(straight[1] - OFFSETS[2]) > 0.01


def test_reading_through_the_toe_leaves_dense_neutrals_alone():
    dense = neutrals(*([k * g + o for k, o in ((0.8, 0.04), (1, 0), (1.1, 0.26))] for g in (1.2, 1.9)))
    straight, through = (fit_neutrals(dense, toe).offsets["a"] for toe in (None, 2.5))
    assert through == pytest.approx(straight, abs=1e-3)


def test_a_neutral_no_denser_than_its_error_above_the_base_is_no_evidence_of_light():
    rows = neutrals(BASE_D + 0.002) + neutrals(toed(1.2), frame="b")
    fit = fit_neutrals(rows, 2.5)
    note = "neutrals too close to the film base to tell its light: no basis for its colour"
    assert [f for f, told in fit.report["frames"].items() if note in told["notes"]] == ["a"]
    # not blown up by a toe that has nothing to undo there: the base's own colour, with its error in light
    assert fit.offsets["a"][1] == pytest.approx(BASE_D[2] - 1.1 * BASE_D[1], abs=0.001)
    assert fit.report["frames"]["a"]["B"]["se"] > 0.1


def above_base(green, wrong=0.0):
    """A neutral ``green`` D above the base in green, seen through the toe, its blue off by ``wrong`` D."""
    low, high = -1.0, 2.0
    for _ in range(60):
        middle = (low + high) / 2
        low, high = (low, middle) if toed(middle)[1] - BASE_D[1] > green else (middle, high)
    return toed(low) + np.array([0.0, 0.0, wrong])


def fit_beside_the_sun(rows, sun=True):
    """Fit ``rows`` in a roll with a well exposed frame in direct sun, whose light is another than theirs."""
    bright = neutrals([0.8 * 1.2 + 0.1, 1.2, 1.1 * 1.2 + 0.2], frame="s")
    meta = {f: dict(light="stage", s=1.0, searches=1) for f in {r["frame"] for r in rows}}
    meta["s"] = dict(light="sun" if sun else "lamp", s=1.0, searches=1)
    evidence = dict(material=rows + bright, uniform_surface=[], uncertain=[], C=[])
    return pf.fit_roll(evidence, meta, slopes=SLOPES, base=pf.FilmBase(BASE_D, DECADES, 2.5))


def test_a_frame_whose_neutrals_are_all_near_the_base_takes_the_sun_offset():
    fit = fit_beside_the_sun(neutrals(above_base(0.02, wrong=0.08)))
    frame = fit.report["frames"]["a"]
    assert fit.offsets["a"] == fit.offsets["s"] == pytest.approx((0.1, 0.2), abs=1e-3)
    assert frame["near_base"] is True and "from_sun" not in frame
    assert frame["B"]["fit"] != frame["B"]["final"]  # what the neutral said is still reported
    assert frame["notes"] == [
        "neutrals too close to the film base to tell its light: the sun offset, no evidence of this frame's light"
    ]


def test_one_neutral_clear_of_the_base_is_enough_to_keep_a_frames_own_offset():
    for rows in (neutrals(above_base(0.06)), neutrals(above_base(0.02), toed(1.2))):
        fit = fit_beside_the_sun(rows)
        assert fit.offsets["a"] == pytest.approx((OFFSETS[0], OFFSETS[2]), abs=1e-3)
        assert "near_base" not in fit.report["frames"]["a"]


def test_without_a_sun_offset_near_base_neutrals_keep_theirs_and_are_named():
    fit = fit_beside_the_sun(neutrals(above_base(0.02)), sun=False)
    assert fit.offsets["a"] == pytest.approx((OFFSETS[0], OFFSETS[2]), abs=1e-3)
    assert "neutrals too close to the film base to tell its light: no basis for its colour" in (
        fit.report["frames"]["a"]["notes"])


def test_a_sun_frame_seen_only_near_the_base_does_not_give_the_sun_offset():
    dim = neutrals(above_base(0.02), frame="t")
    bright = neutrals([0.8 * 1.2 + 0.1, 1.2, 1.1 * 1.2 + 0.2], frame="s")
    meta = {f: dict(light="sun", s=1.0, searches=1) for f in "st"}
    fit = pf.fit_roll(dict(material=dim + bright, uniform_surface=[], uncertain=[], C=[]), meta, slopes=SLOPES,
                      base=pf.FilmBase(BASE_D, DECADES, 2.5))
    assert fit.report["sun_offset"]["frames"] == ["s"]


def test_neutrals_at_the_base_are_named_as_showing_no_light(tmp_path):
    base = np.array([K[0] * 0.3, 0.3, K[2] * 0.3])
    sq = [dict(material="black cloth", object_id="cloth", basis="material", avg=list(lin(base)), sd=[5.0] * 3, size=32)]
    picks = roll(tmp_path, SUN_ROLL, light=SUN_LIGHT, extra={"10": dict(light="stage", squares=sq)})
    r = run(tmp_path, picks, "--base", ",".join(str(v) for v in lin(base)))
    note = "neutrals too close to the film base to tell its light: the sun offset, no evidence of this frame's light"
    assert [f for f, fr in r["frames"].items() if note in fr["notes"]] == ["10"]
    assert r["frames"]["10"]["B"]["final"] == r["sun_offset"]["B"]["offset"]
    assert r["frames"]["10"]["B"]["se"] > 1
