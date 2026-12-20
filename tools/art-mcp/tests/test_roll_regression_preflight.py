import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "docs/research/film-regression/preflight_to_stage.py"
spec = importlib.util.spec_from_file_location("preflight_to_stage", SCRIPT)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def measurement():
    return {
        "path": "sample.ARW",
        "profile_from": "sidecar",
        "stages": {
            "input_trc": {"film_enabled": True, "resolved_input_trc": "raw_linear"},
            "converted": {
                "stage": "converted",
                "status": "measured",
                "film": "namicolor",
                "method": "ART stage-stats",
                "unit": "linear_65535",
                "region": {"x": 0.1, "y": 0.25, "w": 0.5, "h": 0.5},
                "region_coordinates": "fractions of working crop",
                "max_size": 0,
                "width": 20,
                "height": 10,
                "floor_status": "measured",
                "channels": [{"ch": "r", "floor_hit_frac": 0.0, "nonfinite": 2, "p01": 1024}],
            },
        },
    }


def test_mapping_preserves_measurement_scope_and_zero():
    profile = {"sha256": "profile digest"}
    rows = bridge.map_frame(measurement(), "frame-1", {"profile": profile})
    assert len(rows) == 15
    r = {(row["metric"], row["channel"]): row for row in rows}
    floor = r["floor_hit_frac", "R"]
    assert floor["value"] == 0
    assert floor["stage"] == "post_inversion" and floor["frame"] == "frame-1"
    assert floor["provenance"]["profile"] == profile
    assert floor["provenance"]["profile_from"] == "sidecar"
    assert floor["provenance"]["preflight_path"] == "sample.ARW"
    assert '"x":0.1' in floor["region"] and '"width":20' in floor["method"]
    assert floor["unit"] == "fraction"
    assert r["nonfinite_count", "R"]["value"] == 2
    assert r["nonfinite_count", "R"]["unit"] == "samples"
    assert r["converted_p01", "R"]["unit"] == "linear_65535"
    assert r["floor_hit_frac", "G"]["value"] is None
    assert r["floor_hit_frac", "G"]["reason"]


@pytest.mark.parametrize("film", ["disabled", "unknown", None])
def test_no_inversion_does_not_convert_numeric_defaults_to_measurements(film):
    frame = measurement()
    frame["stages"]["converted"]["film"] = film
    rows = bridge.map_frame(frame, "f1", {})
    assert all(row["value"] is None and row["reason"] for row in rows)
    assert all(row["provenance"]["film"] == film for row in rows)


def test_missing_converted_stage_stays_unknown():
    rows = bridge.map_frame({"path": "sample.ARW"}, "f1", {})
    assert all(row["value"] is None and row["reason"] for row in rows)


def test_active_measurement_requires_profile_and_valid_fraction():
    with pytest.raises(ValueError, match="profile snapshot"):
        bridge.map_frame(measurement(), "f1", {})
    frame = measurement()
    frame["stages"]["converted"]["channels"][0]["floor_hit_frac"] = -0.3
    with pytest.raises(ValueError, match="fraction between"):
        bridge.map_frame(frame, "f1", {"profile": {"sha256": "digest"}})


def test_cli_verifies_report_frame_and_sidecar_snapshot(tmp_path):
    image = tmp_path / "sample.ARW"
    image.write_bytes(b"raw fixture")
    sidecar = tmp_path / "sample.ARW.arp"
    sidecar.write_text("working profile")
    snapshot = tmp_path / "snapshot.arp"
    snapshot.write_text("different profile")
    engine = tmp_path / "engine"
    engine.write_bytes(b"engine")
    frame = measurement()
    frame["path"] = image.as_posix()
    report = tmp_path / "preflight.json"
    report.write_text(json.dumps({"frames": [frame]}))
    out = tmp_path / "stages.json"
    args = [sys.executable, str(SCRIPT), str(report), str(out), "--frame", "f1",
            "--image", str(image), "--profile", str(snapshot), "--engine", str(engine)]
    failure = subprocess.run(args, capture_output=True, text=True)
    assert failure.returncode == 2 and "differs from the image sidecar" in failure.stderr
    assert not out.exists()
    snapshot.write_bytes(sidecar.read_bytes())
    subprocess.run(args, capture_output=True, text=True, check=True)
    records = json.loads(out.read_text())
    assert records[0]["provenance"]["image"] == bridge.fingerprint(image)
    assert records[0]["provenance"]["engine"] == bridge.fingerprint(engine)
    report.write_text(json.dumps({"frames": [frame, frame]}))
    failure = subprocess.run(args, capture_output=True, text=True)
    assert failure.returncode == 2 and "expected one preflight frame" in failure.stderr
