import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/film-negative/scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import roll_regression as rr
finally:
    sys.path.remove(str(SCRIPTS))


def square(obj, dg, offset=0, **metadata):
    density = (0.8 * dg - 0.1 + offset, dg, 1.05 * dg + 0.2)
    return dict(object_id=obj, basis="material", avg=[65535 * 10 ** -d for d in density],
                sd=[4, 4, 4], size=12) | metadata


def config_for(tmp_path):
    frames = {
        frame: {"light": "sun", "squares": [square("white", 0.9), square("grey", 1.3), square("dark", 1.7)]}
        for frame in "abcd"
    }
    frames["a"]["squares"].extend([
        square("held", 1.1, offset=0.11),
        square("held", 1.1, offset=0.11, basis="uncertain"),
    ])
    frames["d"]["squares"] = [square("white", 0.9, offset=0.05)]
    picks = tmp_path / "picks.json"
    rr.write_json(picks, {"frames": frames})
    config = {"schema_version": 1, "rolls": {
        "example": {"picks": picks.name, "holdouts": [{"frame": "a", "object_id": "held"}, {"frame": "d"}],
                    "provenance": {"slope_reference": "known synthetic generator parameters"},
                    "fit_options": {"slopes": "0.8,1.05", "green": "1,-0.4"}}
    }}
    return config, picks


def capture(tmp_path, cfg, name, repeats=1):
    c = tmp_path / f"{name}.json"
    rr.write_json(c, cfg)
    return rr.capture(c, tmp_path / name, repeats)


def test_replay_with_object_and_frame_holdouts(tmp_path):
    cfg, picks = config_for(tmp_path)
    before = picks.read_bytes()
    report = capture(tmp_path, cfg, "baseline", repeats=2)
    assert picks.read_bytes() == before
    a, b = report["rolls"]["example"]["runs"]
    assert a["fit"]["sha256"] == b["fit"]["sha256"]
    assert a["split_fit"]["sha256"] == b["split_fit"]["sha256"]
    assert a["fit"]["diagnostics"]["frame_D_G_span"]["a"] == pytest.approx(0.8)
    assert a["fit"]["diagnostics"]["slopes"]["R"]["boot90"] == [0.8, 0.8]
    train = rr.read_json(tmp_path / "baseline/roll-example/train.json")
    assert {s["object_id"] for s in train["frames"]["a"]["squares"]} == {"white", "grey", "dark"}
    assert not train["frames"]["d"]["squares"]
    observed = a["holdout"]["rows"]
    assert [r["offset_source"] for r in observed] == ["frame", "sun"]
    assert [r["residual_mD"][0] for r in observed] == pytest.approx([110, 50])
    assert a["fit"]["diagnostics"]["fit_residual"]["R"]["fit_rms_mD"] < 50
    assert a["holdout"]["residual"]["R"]["rms_mD"] > 80


def test_slope_unset_and_missing_sun_offset_remain_visible(tmp_path):
    cfg, picks = config_for(tmp_path)
    original = rr.read_json(picks)
    for frame in original["frames"].values():
        frame["light"] = "shade"
    rr.write_json(picks, original)
    scored = capture(tmp_path, cfg, "fixed")["rolls"]["example"]["runs"][0]
    assert scored["holdout"]["status"] == "partial"
    assert scored["holdout"]["rows"][-1]["status"] == "no_offset"
    cfg["rolls"]["example"]["fit_options"] = {}
    del original["frames"]["b"]
    rr.write_json(picks, original)
    run = capture(tmp_path, cfg, "free")["rolls"]["example"]["runs"][0]
    assert run["fit"]["status"] == "slope_unset"
    assert run["fit"]["diagnostics"]["checks"]
    assert run["holdout"]["status"] == "unavailable"


def test_bad_fit_and_inputs_do_not_stop_other_rolls(tmp_path):
    cfg, _ = config_for(tmp_path)
    base = cfg["rolls"]["example"]
    cfg["rolls"] = {
        "missing-picks": dict(base, picks="absent.json"),
        "bad-option": dict(base, fit_options={"json": "picks.json"}),
        "bad-fit": dict(base, fit_options={"slopes": "wat"}),
        "bad-reference": dict(base, provenance={}),
        "example": base,
    }
    report = capture(tmp_path, cfg, "errors")["rolls"]
    assert report["example"]["runs"][0]["fit"]["status"] == "ok"
    assert "FileNotFoundError" in report["missing-picks"]["errors"][0]
    assert "unsupported fit option" in report["bad-option"]["errors"][0]
    bad = report["bad-fit"]["runs"][0]
    assert bad["fit"]["status"] == "failed"
    assert bad["holdout"]["rows"][0]["status"] == "split_fit_failed"
    assert "slope_reference" in report["bad-reference"]["errors"][0]


@pytest.mark.parametrize(("selection", "base_frame", "message"), [
    ([{"frame": "a"}, {"frame": "a", "object_id": "held"}], None, "overlapping holdout"),
    ([{"frame": "d"}], "d", "base-frame"),
    ([{"frame": "a", "object_id": "unknown"}], None, "no matching material"),
    ([{"frame": "a", "object_id": "held"}], None, "squares overlap"),
])
def test_invalid_holdout_selection(tmp_path, selection, base_frame, message):
    _, picks = config_for(tmp_path)
    data = rr.read_json(picks)
    for s in data["frames"]["a"]["squares"]:
        s.update(x=32, y=32)
    with pytest.raises(ValueError, match=message):
        rr.split_picks(data, selection, base_frame)


def test_compare_changed_coverage_and_external_protocol(tmp_path):
    cfg, picks = config_for(tmp_path)
    measurement = {"stage": "post_inversion", "metric": "floor_hit_frac", "frame": "a",
                   "region": "image area", "channel": "R", "unit": "fraction", "method": "engine X",
                   "direction": "lower", "value": 0.01}
    rr.write_json(tmp_path / "stage.json", [measurement])
    cfg["rolls"]["example"]["stage_measurements"] = "stage.json"
    capture(tmp_path, cfg, "baseline", repeats=2)
    rr.write_json(tmp_path / "stage.json", [dict(measurement, method="engine Y")])
    cfg["rolls"]["example"]["holdouts"] = [{"frame": "a", "object_id": "held"}]
    capture(tmp_path, cfg, "candidate")
    result = rr.compare(tmp_path / "baseline/report.json", tmp_path / "candidate/report.json", tmp_path / "diff")
    roll = result["rolls"]["example"]
    assert roll["same_picks"] and not roll["same_holdout_cohort"]
    assert not roll["same_holdout_split"]
    assert not any(m["metric"][0] in {"holdout", "split_fit"} for m in roll["metrics"])
    assert any(m["metric"][:2] == ["holdout_frame", "a"] for m in roll["metrics"])
    assert any(m["status"] == "measurement_protocol_changed" for m in roll["metrics"])
    with pytest.raises(FileExistsError):
        rr.capture(tmp_path / "baseline.json", tmp_path / "baseline", 1)
    data = rr.read_json(picks)
    data["frames"]["a"]["squares"][0]["avg"][0] += 1
    rr.write_json(picks, data)
    capture(tmp_path, cfg, "changed")
    other = rr.compare(tmp_path / "baseline/report.json", tmp_path / "changed/report.json", tmp_path / "diff2")
    assert not other["rolls"]["example"]["same_picks"]
    assert all(m["metric"][0] == "stage" for m in other["rolls"]["example"]["metrics"])


@pytest.mark.parametrize(("value", "expected"), [(1.1, "stable"), (1.5, "regressed"), (0.7, "improved")])
def test_compare_uses_observed_repeat_range(value, expected):
    assert rr.metric_delta(("holdout", "R"), [1.0, 1.125], [value], "lower")["status"] == expected
    assert rr.metric_delta(("holdout", "R"), [1.0], [value], "lower")["status"] == "change_without_repeat_tolerance"


def test_cli_retains_reports_for_incomplete_roll(tmp_path):
    cfg, _ = config_for(tmp_path)
    cfg["rolls"]["example"]["picks"] = "missing.json"
    path = tmp_path / "config.json"
    rr.write_json(path, cfg)
    output = tmp_path / "report"
    proc = subprocess.run([sys.executable, str(SCRIPTS / "roll_regression.py"), "run", str(path), str(output)],
                          text=True, capture_output=True)
    assert proc.returncode == 1
    assert rr.read_json(output / "report.json")["rolls"]["example"]["errors"]


def test_stage_missing_value_and_duplicates(tmp_path):
    stage = tmp_path / "stage.json"
    record = {"stage": "post_inversion", "metric": "black_level", "region": "rebate",
              "channel": "RGB", "unit": "linear", "method": "ART stage sampling", "value": None}
    rr.write_json(stage, [record])
    with pytest.raises(ValueError, match="require a reason"):
        rr.load_stage_metrics(stage, {})
    unknown = dict(record, reason="No measured frame")
    rr.write_json(stage, [unknown, unknown])
    with pytest.raises(ValueError, match="duplicate stage measurement"):
        rr.load_stage_metrics(stage, {})


def test_a_fit_option_without_a_value_is_true(tmp_path):
    cfg, _ = config_for(tmp_path)
    cfg["rolls"]["example"]["fit_options"]["keep-light"] = True
    run = capture(tmp_path, cfg, "kept")["rolls"]["example"]["runs"][0]
    assert {row["status"] for row in run["holdout"]["rows"]} == {"scene_light_as_recorded"}
    assert run["fit"]["diagnostics"]["sun_offset"]["frames"] == list("abcd")
