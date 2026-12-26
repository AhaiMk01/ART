import importlib.util
import json
import shutil
from pathlib import Path

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "film-negative" / "scripts" / "roll_project.py"
spec = importlib.util.spec_from_file_location("film_roll_project", SCRIPT)
rp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rp)

SIDECAR = """[Version]
Version=1100

[General]
Rank=0

[RAW]
FlatFieldFile=

[Film Negative]
Enabled=true
NamiColorShift=0.1;0.2;0.3

[Crop]
Enabled=false

[ToneCurve]
HistogramMatching=true

[White Balance]
Setting=Camera
Temperature=6504
Green=1

[Print Projection]
Enabled=true
Target=kodak_endura_premier_v1
"""
FRAMES = ("01", "02", "03")


@pytest.fixture
def run(capsys):
    def call(*args):
        code = rp.main([str(a) for a in args])
        return code, json.loads(capsys.readouterr().out)

    return call


def export(path, value, comment="first"):
    info = PngInfo()
    info.add_text("Comment", comment)
    Image.new("RGB", (8, 6), (value, value, value)).save(path, pnginfo=info)


FILM, LOOK = "Film Negative", "Print Projection"
"""The settings the roll's steps name: the fit sets the first, the finish the second."""


@pytest.fixture
def roll(tmp_path, run):
    """A recorded roll: scans and a flat are sampled into picks, fitted, applied to sidecars and exported."""
    root = tmp_path / "roll"
    (root / "scans").mkdir(parents=True)
    (root / "out").mkdir()
    for index, name in enumerate(FRAMES):
        (root / "scans" / f"{name}.ARW").write_bytes(b"raw " + name.encode())
        (root / "scans" / f"{name}.ARW.arp").write_text(SIDECAR)
        export(root / "out" / f"{name}.png", 40 * (index + 1))
    (root / "flat.tif").write_bytes(b"flat")
    (root / "picks.json").write_text("{}")
    (root / "fit.json").write_text("{}")
    project = root / "roll.json"
    scans, sidecars = root / "scans" / "*.ARW", root / "scans" / "*.arp"
    assert run("record", project, "sampling", "--in", scans, root / "flat.tif", "--out", root / "picks.json")[0] == 0
    assert run("record", project, "fit", "--in", root / "picks.json", "--out", root / "fit.json")[0] == 0
    assert run("record", project, "apply", "--in", root / "fit.json", "--out", f"{sidecars}#{FILM}")[0] == 0
    assert run("record", project, "converted", "--in", scans, f"{sidecars}#{FILM}")[0] == 0
    code, out = run(
        "record", project, "export", "--in", scans, f"{sidecars}#{FILM}+{LOOK}", "--out", root / "out" / "*.png"
    )
    assert code == 0 and out == {
        "project": project.resolve().as_posix(), "step": "export", "replaced": False, "inputs": 6, "outputs": 3,
    }  # fmt: skip
    return root


def states(out):
    return {step["step"]: step["state"] for step in out["steps"]}


def step(out, name):
    return next(s for s in out["steps"] if s["step"] == name)


def edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_a_recorded_roll_is_current_and_stays_so_when_moved(roll, run, tmp_path):
    code, out = run("check", roll / "roll.json")
    assert code == 0 and out["stale"] == [] and out["missing"] == []
    assert set(states(out).values()) == {"current"}
    stored = json.loads((roll / "roll.json").read_text())
    assert "scans/01.ARW" in stored["steps"]["sampling"]["inputs"]
    moved = shutil.copytree(roll, tmp_path / "elsewhere")
    assert run("check", moved / "roll.json")[0] == 0


def test_a_changed_flat_makes_everything_after_it_stale(roll, run):
    (roll / "flat.tif").write_bytes(b"another flat")
    code, out = run("check", roll / "roll.json")
    assert code == 1
    assert out["stale"] == ["sampling", "fit", "apply", "converted", "export"]
    assert step(out, "sampling")["inputs_changed"] == [{"path": "flat.tif", "state": "changed"}]
    assert step(out, "fit")["stale_upstream"] == ["sampling"]
    assert step(out, "export")["affected"] == "all"


def test_a_changed_print_look_keeps_the_inversion_and_names_the_frame(roll, run):
    edit(roll / "scans" / "02.ARW.arp", "Target=kodak_endura_premier_v1", "Target=kodak_supra_endura_v1")
    code, out = run("check", roll / "roll.json")
    assert code == 1 and out["stale"] == ["export"]
    assert states(out)["apply"] == states(out)["converted"] == "current"
    assert step(out, "apply")["outputs_changed"] == []
    assert step(out, "export")["inputs_changed"] == [
        {"path": f"scans/02.ARW.arp#{FILM}+{LOOK}", "state": "changed", "settings": ["Print Projection.Target"]}
    ]
    assert step(out, "export")["affected"] == ["out/02.png"]
    assert out["unnamed_changes"] == []


def test_a_film_term_edited_by_hand_is_reported_on_the_step_that_wrote_it(roll, run):
    edit(roll / "scans" / "03.ARW.arp", "NamiColorShift=0.1;0.2;0.3", "NamiColorShift=0.1;0.2;0.4")
    code, out = run("check", roll / "roll.json")
    assert code == 1 and out["stale"] == ["converted", "export"]
    changed = {"path": f"scans/03.ARW.arp#{FILM}", "state": "changed", "settings": ["Film Negative.NamiColorShift"]}
    assert step(out, "apply")["outputs_changed"] == [changed]
    assert out["outputs_changed_since_recorded"] == [f"scans/03.ARW.arp#{FILM}"]
    assert step(out, "converted")["inputs_changed"] == [changed]
    assert step(out, "converted")["affected"] == "all"  # it wrote nothing to name
    assert step(out, "export")["affected"] == ["out/03.png"]


def test_a_sidecar_saved_again_by_art_is_the_same_settings(roll, run):
    """ART spells numbers its own way, fills in what it read from the image and moves things about: the
    settings the steps name are as they were, and what else changed is listed without making anything stale."""
    sidecar = roll / "scans" / "01.ARW.arp"
    edit(sidecar, "NamiColorShift=0.1;0.2;0.3", "NamiColorShift=0.10000000000000001;0.20000000000000001;0.3;")
    edit(sidecar, "Temperature=6504\nGreen=1", "Temperature=3203\nGreen=1.0600235387103638")
    edit(sidecar, "HistogramMatching=true", "HistogramMatching=false")
    edit(sidecar, "[Crop]\nEnabled=false\n\n", "\n[Crop]\n\nEnabled=false\n")
    code, out = run("check", roll / "roll.json")
    assert code == 0 and out["stale"] == []
    assert out["unnamed_changes"] == [{"path": "scans/01.ARW.arp", "groups": ["ToneCurve", "White Balance"]}]


def test_a_respelt_sidecar_alone_is_not_a_change(roll, run):
    edit(roll / "scans" / "01.ARW.arp", "Green=1\n", "Green=1.0\n")
    code, out = run("check", roll / "roll.json")
    assert code == 0 and out["unnamed_changes"] == []


def test_a_file_name_art_respelt_names_the_same_file(roll, run, tmp_path):
    """A tool writes a path; ART saves it as a URI, placed in the sidecar's folder when the file is there."""
    far, near = tmp_path / "flats" / "flat 1.ARW", roll / "scans" / "dark.ARW"
    plain = f"FlatFieldFile={far.as_posix()}\nDarkFrame={near}"
    for name in FRAMES[:2]:
        edit(roll / "scans" / f"{name}.ARW.arp", "FlatFieldFile=\n", plain + "\n")
    assert run("record", roll / "roll.json", "flat", "--out", f"{roll / 'scans' / '*.arp'}#RAW")[0] == 0
    sidecar = roll / "scans" / "01.ARW.arp"
    edit(sidecar, plain, f"FlatFieldFile={far.as_uri()}\nDarkFrame=file://B/dark.ARW")
    code, out = run("check", roll / "roll.json")
    assert code == 0 and out["unnamed_changes"] == []

    edit(sidecar, far.as_uri(), (far.parent / "flat 2.ARW").as_uri())
    edit(roll / "scans" / "02.ARW.arp", f"DarkFrame={near}", "DarkFrame=file://S/dark.ARW")
    code, out = run("check", roll / "roll.json")
    assert code == 0 and [(c["path"], c["settings"]) for c in step(out, "flat")["outputs_changed"]] == [
        ("scans/01.ARW.arp#RAW", ["RAW.FlatFieldFile"]),
        ("scans/02.ARW.arp#RAW", ["RAW.DarkFrame"]),
    ]


def test_a_hand_edit_no_step_names_is_listed_until_a_step_names_it(roll, run):
    sidecar = roll / "scans" / "02.ARW.arp"
    edit(sidecar, "[Crop]\nEnabled=false", "[Crop]\nEnabled=true")
    code, out = run("check", roll / "roll.json")
    assert code == 0
    assert out["unnamed_changes"] == [{"path": "scans/02.ARW.arp", "groups": ["Crop"]}]
    assert run("record", roll / "roll.json", "framing", "--out", f"{roll / 'scans' / '*.arp'}#Crop.Enabled")[0] == 0
    assert run("check", roll / "roll.json")[1]["unnamed_changes"] == []
    edit(sidecar, "[Crop]\nEnabled=true", "[Crop]\nEnabled=false")
    code, out = run("check", roll / "roll.json")
    assert code == 0 and out["stale"] == []  # nothing reads it yet
    assert step(out, "framing")["outputs_changed"] == [
        {"path": "scans/02.ARW.arp#Crop.Enabled", "state": "changed", "settings": ["Crop.Enabled"]}
    ]
    assert out["unnamed_changes"] == []


def test_a_step_is_stale_only_through_the_settings_it_shares_with_a_stale_one(roll, run):
    """A step that reads the crop is not reached by the fit being redone, which sets the film terms."""
    project, sidecars = roll / "roll.json", roll / "scans" / "*.arp"
    assert run("record", project, "framing", "--in", f"{sidecars}#Crop", "--out", roll / "picks.json")[0] == 0
    assert run("record", project, "one-key", "--in", f"{sidecars}#{FILM}.Enabled")[0] == 0
    (roll / "fit.json").write_text('{"again": true}')
    code, out = run("check", project)
    assert code == 1 and out["stale"] == ["apply", "converted", "export", "one-key"]
    assert step(out, "one-key")["stale_upstream"] == ["apply"]


def test_a_removed_or_added_key_of_a_named_group_is_a_change(roll, run):
    sidecar = roll / "scans" / "01.ARW.arp"
    edit(sidecar, "NamiColorShift=0.1;0.2;0.3\n", "NamiColorBlack=0\n")
    code, out = run("check", roll / "roll.json")
    assert code == 1
    assert step(out, "apply")["outputs_changed"][0]["settings"] == [
        "Film Negative.NamiColorBlack", "Film Negative.NamiColorShift",
    ]  # fmt: skip


def test_a_missing_file_is_named_with_the_steps_it_reaches(roll, run):
    (roll / "picks.json").unlink()
    (roll / "scans" / "02.ARW").unlink()
    code, out = run("check", roll / "roll.json")
    assert code == 1
    assert out["missing"] == ["picks.json", "scans/02.ARW"]
    assert out["stale"] == ["sampling", "fit", "apply", "converted", "export"]
    assert {"path": "picks.json", "state": "missing"} in step(out, "sampling")["outputs_changed"]


def test_a_re_export_counts_only_when_its_pixels_differ(roll, run):
    export(roll / "out" / "01.png", 40, comment="exported again later")
    assert run("check", roll / "roll.json")[0] == 0
    export(roll / "out" / "01.png", 41)
    code, out = run("check", roll / "roll.json")
    assert code == 0 and out["stale"] == []
    assert out["outputs_changed_since_recorded"] == ["out/01.png"]


def test_recording_a_step_again_replaces_it(roll, run):
    (roll / "flat.tif").write_bytes(b"another flat")
    code, out = run("record", roll / "roll.json", "sampling", "--in", roll / "scans" / "*.ARW", roll / "flat.tif",
                    "--out", roll / "picks.json", "--note", "resampled after the new flat")  # fmt: skip
    assert code == 0 and out["replaced"] is True
    code, out = run("check", roll / "roll.json")
    assert code == 0
    stored = json.loads((roll / "roll.json").read_text())
    assert stored["steps"]["sampling"]["note"] == "resampled after the new flat"
    assert list(stored["steps"]) == ["sampling", "fit", "apply", "converted", "export"]


@pytest.mark.parametrize(
    "args",
    [
        ("record", "roll.json", "fit"),
        ("record", "roll.json", "fit", "--in", "nothing-here-*.json"),
        ("record", "roll.json", "fit", "--in", "absent.json"),
        ("record", "roll.json", "fit", "--in", "scans/01.ARW.arp"),
        ("record", "roll.json", "fit", "--in", "scans/*.arp"),
        ("record", "roll.json", "fit", "--in", "scans/01.ARW.arp#"),
        ("record", "roll.json", "fit", "--in", "scans/01.ARW.arp#Crop."),
        ("record", "roll.json", "fit", "--in", "scans/01.ARW.arp#Look"),
        ("record", "roll.json", "fit", "--in", "scans/01.ARW.arp#Crop.Width"),
        ("check", "absent.json"),
    ],
)
def test_input_errors(roll, run, monkeypatch, args):
    monkeypatch.chdir(roll)
    before = (roll / "roll.json").read_text()
    code, out = run(*args)
    assert code == 1 and "error" in out
    assert (roll / "roll.json").read_text() == before


def test_a_name_the_sidecar_does_not_hold_says_what_it_has(roll, run):
    code, out = run("record", roll / "roll.json", "fit", "--in", f"{roll / 'scans' / '01.ARW.arp'}#film")
    assert code == 1 and "no [film] group; it has Film Negative" in out["error"]
    code, out = run("record", roll / "roll.json", "fit", "--in", f"{roll / 'scans' / '01.ARW.arp'}#Crop.enabled")
    assert code == 1 and "no enabled in [Crop]; it has Enabled" in out["error"]


def test_a_bare_sidecar_is_refused_with_the_reason(roll, run):
    code, out = run("record", roll / "roll.json", "export", "--in", roll / "scans" / "01.ARW.arp")
    assert code == 1 and "01.ARW.arp#Group" in out["error"] and "whenever ART saves it" in out["error"]


def test_not_a_project_file(tmp_path, run):
    other = tmp_path / "other.json"
    other.write_text('{"schema": "something-else"}')
    code, out = run("check", other)
    assert code == 1 and "not a art.roll-project.v1 file" in out["error"]


def test_bad_usage_exits_2(roll):
    with pytest.raises(SystemExit) as stop:
        rp.main(["forget", str(roll / "roll.json")])
    assert stop.value.code == 2
