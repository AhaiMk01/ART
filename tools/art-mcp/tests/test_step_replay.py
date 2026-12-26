import json
import os
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest
from fake_backend import FakeArtBackend
from PIL import Image

from art_mcp import keyfile
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/film-negative/scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import step_replay as sr
finally:
    sys.path.remove(str(SCRIPTS))

rp = sr.rp

SIDECAR = """[Version]
AppVersion=9.9.9
Version=1045

[Exposure]
Enabled=true
Compensation=1.5
Black=0

[White Balance]
Enabled=true
Setting=CustomTemp

[Crop]
Enabled=true
X=10
Y=20
W=300
H=200

[RAW]
FlatFieldFile={flat}

[Film Negative]
Enabled=true
NamiColorShift=0.1;0.2;0.3
"""


@pytest.fixture
def roll(tmp_path):
    """A small roll as it stands when accepted: its files, and nothing recorded yet."""
    root = tmp_path / "roll"
    for folder in ("frames", "flat", "out"):
        (root / folder).mkdir(parents=True)
    (root / "frames/a.ARW").write_bytes(b"raw a")
    (root / "flat/f.ARW").write_bytes(b"flat")
    (root / "frames/a.ARW.arp").write_text(SIDECAR.format(flat=(root / "flat/f.ARW").as_posix()), encoding="utf-8")
    (root / "picks.json").write_text(json.dumps({"frames": {"a": {"s": 1.0}}}), encoding="utf-8")
    (root / "fit.json").write_text(json.dumps({"shift": [0.1, 0.2, 0.3], "basis": "white LED"}), encoding="utf-8")
    (root / "notes.txt").write_text("frame a: base 0.50 0.75\nsheet: none\n", encoding="utf-8")
    Image.fromarray(np.full((4, 6, 3), 100, np.uint8), "RGB").save(root / "out/a.png")
    return root


def record(root, step, read, written, note=None):
    rp.record(root / "roll.json", step, [str(root / p) for p in read], [str(root / p) for p in written], note)


@pytest.fixture
def backend():
    return FakeArtBackend()


@pytest.fixture
def run(tmp_path, capsys, backend):
    def factory(ctx):
        return RenderSession(
            backend, tmp_path, StatePreviews(ctx.home / "previews"),
            store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
        )  # fmt: skip

    def call(*args):
        code = sr.main([str(a) for a in args], factory)
        return code, json.loads(capsys.readouterr().out)

    return call


def files_in(folder):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


# ---- sandbox ----


def test_a_sandbox_holds_what_the_step_read_and_nothing_else(roll, run, tmp_path):
    record(roll, "fit", ["picks.json"], ["fit.json"], "pooled_fit --slopes 0.8,1.0")
    code, out = run("sandbox", roll / "roll.json", "fit", tmp_path / "box")
    assert code == 0
    assert files_in(tmp_path / "box") == [".replay/manifest.json", "picks.json"]
    assert (tmp_path / "box/picks.json").read_bytes() == (roll / "picks.json").read_bytes()
    assert out["to_write"] == ["fit.json"] and out["note"] == "pooled_fit --slopes 0.8,1.0"
    assert out["copied"] == 1 and out["linked"] == 0 and out["sidecars_made"] == 0


def test_the_folders_of_what_the_step_writes_are_there(roll, run, tmp_path):
    record(roll, "export", ["frames/a.ARW"], ["out/a.png"])
    run("sandbox", roll / "roll.json", "export", tmp_path / "box")
    assert (tmp_path / "box/out").is_dir() and not (tmp_path / "box/out/a.png").exists()


def test_an_existing_folder_is_refused(roll, run, tmp_path):
    record(roll, "fit", ["picks.json"], ["fit.json"])
    (tmp_path / "box").mkdir()
    code, out = run("sandbox", roll / "roll.json", "fit", tmp_path / "box")
    assert code == 1 and "exists" in out["error"]
    assert files_in(tmp_path / "box") == []


def test_an_unknown_step_names_the_steps_there_are(roll, run, tmp_path):
    record(roll, "fit", ["picks.json"], ["fit.json"])
    code, out = run("sandbox", roll / "roll.json", "fits", tmp_path / "box")
    assert code == 1 and out["steps"] == ["fit"]
    assert not (tmp_path / "box").exists()


def test_an_input_that_changed_since_it_was_recorded_is_refused(roll, run, tmp_path):
    record(roll, "fit", ["picks.json"], ["fit.json"])
    (roll / "picks.json").write_text("{}", encoding="utf-8")
    code, out = run("sandbox", roll / "roll.json", "fit", tmp_path / "box")
    assert code == 1
    assert out["inputs_changed"] == [{"path": "picks.json", "state": "changed"}]
    assert not (tmp_path / "box").exists()


def test_link_links_only_the_files_no_step_wrote(roll, run, tmp_path):
    record(roll, "fit", ["picks.json"], ["fit.json"])
    record(roll, "export", ["frames/a.ARW", "fit.json"], ["out/a.png"])
    code, out = run("sandbox", roll / "roll.json", "export", tmp_path / "box", "--link")
    assert code == 0 and out["linked"] == 1 and out["copied"] == 1
    assert os.path.samefile(tmp_path / "box/frames/a.ARW", roll / "frames/a.ARW")
    assert not os.path.samefile(tmp_path / "box/fit.json", roll / "fit.json")


def test_a_sidecar_is_made_of_the_settings_the_step_named_over_the_default(roll, run, tmp_path, backend):
    record(roll, "export", ["frames/a.ARW", "frames/a.ARW.arp#Exposure.Compensation+Film Negative"], ["out/a.png"])
    code, out = run("sandbox", roll / "roll.json", "export", tmp_path / "box")
    assert code == 0 and out["sidecars_made"] == 1
    made = keyfile.loads((tmp_path / "box/frames/a.ARW.arp").read_text(encoding="utf-8"))
    default = keyfile.loads(backend.default_profile)
    assert made["Exposure"]["Compensation"] == "1.5"
    assert made["Film Negative"] == {"Enabled": "true", "NamiColorShift": "0.1;0.2;0.3"}
    assert made["Crop"] == default["Crop"]  # the accepted sidecar's crop was not named
    assert made["White Balance"] == default["White Balance"]
    assert "RAW" not in made
    assert not (tmp_path / "box/flat").exists()


def test_the_frames_with_a_sidecar_are_open_in_the_sandboxs_own_state(roll, run, tmp_path):
    record(roll, "export", ["frames/a.ARW", "frames/a.ARW.arp#Exposure.Compensation"], ["out/a.png"])
    _, out = run("sandbox", roll / "roll.json", "export", tmp_path / "box")
    assert Path(out["axi_home"]) == (tmp_path / "box/.replay/axi").resolve()
    held = DiskStore(Path(out["axi_home"])).get((tmp_path / "box/frames/a.ARW").resolve())
    assert held is not None and held.changes.profile["Exposure"]["Compensation"] == "1.5"


def test_a_file_a_setting_names_comes_along_and_the_setting_names_the_copy(roll, run, tmp_path):
    record(roll, "export", ["frames/a.ARW", "frames/a.ARW.arp#RAW"], ["out/a.png"])
    code, _ = run("sandbox", roll / "roll.json", "export", tmp_path / "box", "--link")
    assert code == 0
    assert os.path.samefile(tmp_path / "box/flat/f.ARW", roll / "flat/f.ARW")
    made = keyfile.loads((tmp_path / "box/frames/a.ARW.arp").read_text(encoding="utf-8"))
    assert Path(made["RAW"]["FlatFieldFile"]) == (tmp_path / "box/flat/f.ARW").resolve()
    manifest = json.loads((tmp_path / "box/.replay/manifest.json").read_text(encoding="utf-8"))
    assert manifest["named_by_settings"] == ["flat/f.ARW"]


def test_a_file_a_setting_names_that_is_not_the_one_recorded_is_refused(roll, run, tmp_path):
    record(roll, "setup", ["frames/a.ARW", "flat/f.ARW"], ["frames/a.ARW.arp#RAW"])
    record(roll, "export", ["frames/a.ARW", "frames/a.ARW.arp#RAW"], ["out/a.png"])
    (roll / "flat/f.ARW").write_bytes(b"another flat")
    code, out = run("sandbox", roll / "roll.json", "export", tmp_path / "box")
    assert code == 1
    assert out["inputs_changed"] == [{"path": "flat/f.ARW", "state": "changed", "named_by": "frames/a.ARW.arp"}]
    assert not (tmp_path / "box").exists()


def test_a_sandbox_that_cannot_be_finished_is_not_left_behind(roll, run, tmp_path, backend):
    from art_mcp.backend import BackendCommandError

    record(roll, "export", ["frames/a.ARW", "frames/a.ARW.arp#Exposure.Compensation"], ["out/a.png"])
    backend.fail_verbs["open"] = BackendCommandError("open", "cannot read the file")
    code, out = run("sandbox", roll / "roll.json", "export", tmp_path / "box")
    assert code == 1 and "cannot make the sidecars" in out["error"]
    assert not (tmp_path / "box").exists()
    assert (roll / "frames/a.ARW").read_bytes() == b"raw a"


def test_a_frame_whose_settings_the_step_writes_comes_with_its_image_and_no_sidecar(roll, run, tmp_path):
    record(roll, "apply", ["fit.json"], ["frames/a.ARW.arp#Film Negative"])
    code, out = run("sandbox", roll / "roll.json", "apply", tmp_path / "box")
    assert code == 0 and out["sidecars_made"] == 0
    assert files_in(tmp_path / "box") == [".replay/manifest.json", "fit.json", "frames/a.ARW"]


# ---- compare ----


@pytest.fixture
def fit_box(roll, run, tmp_path):
    record(roll, "fit", ["picks.json"], ["fit.json", "notes.txt"])
    run("sandbox", roll / "roll.json", "fit", tmp_path / "box")
    return tmp_path / "box"


def test_what_the_step_has_not_written_is_missing(roll, run, fit_box):
    code, out = run("compare", roll / "roll.json", "fit", fit_box)
    assert code == 1 and out["missing"] == 2 and out["same"] == 0
    assert [o["state"] for o in out["outputs"]] == ["missing", "missing"]


def test_the_accepted_bytes_are_the_same(roll, run, fit_box):
    for name in ("fit.json", "notes.txt"):
        shutil.copy(roll / name, fit_box / name)
    code, out = run("compare", roll / "roll.json", "fit", fit_box)
    assert code == 0 and out["same"] == 2 and out["outputs"] == []


def test_a_number_in_json_is_measured_where_it_is(roll, run, fit_box):
    shutil.copy(roll / "notes.txt", fit_box / "notes.txt")
    (fit_box / "fit.json").write_text(json.dumps({"shift": [0.1, 0.45, 0.3], "basis": "white LED"}), encoding="utf-8")
    code, out = run("compare", roll / "roll.json", "fit", fit_box)
    assert code == 1 and out["changed"] == 1 and out["same"] == 1
    (found,) = out["outputs"]
    assert found["compared_as"] == "json" and found["differences"] == 1
    assert found["largest"]["at"] == "shift/1" and found["largest"]["delta"] == pytest.approx(0.25)
    every = json.loads(Path(out["every_difference"]).read_text(encoding="utf-8"))
    assert every["fit.json"] == [found["largest"]]


def test_json_that_gained_and_lost_values_says_which(roll, run, fit_box):
    shutil.copy(roll / "notes.txt", fit_box / "notes.txt")
    (fit_box / "fit.json").write_text(json.dumps({"shift": [0.1, 0.2, 0.3], "slope": 0.8}), encoding="utf-8")
    _, out = run("compare", roll / "roll.json", "fit", fit_box)
    every = json.loads(Path(out["every_difference"]).read_text(encoding="utf-8"))["fit.json"]
    assert {(d["at"], d["state"]) for d in every} == {("basis", "absent"), ("slope", "new")}


def test_json_spelled_another_way_holds_no_other_value(roll, run, fit_box):
    shutil.copy(roll / "notes.txt", fit_box / "notes.txt")
    (fit_box / "fit.json").write_text(
        json.dumps({"basis": "white LED", "shift": [0.1, 0.2, 0.3]}, indent=2), encoding="utf-8"
    )
    code, out = run("compare", roll / "roll.json", "fit", fit_box)
    (found,) = out["outputs"]
    assert code == 1 and found["state"] == "changed" and found["differences"] == 0  # its bytes are not the accepted


def test_numbers_in_a_text_are_measured_and_other_words_are_not(roll, run, fit_box):
    shutil.copy(roll / "fit.json", fit_box / "fit.json")
    (fit_box / "notes.txt").write_text("frame a: base 0.50 0.80\nsheet: lost\n", encoding="utf-8")
    _, out = run("compare", roll / "roll.json", "fit", fit_box)
    (found,) = out["outputs"]
    assert found["compared_as"] == "text" and found["differences"] == 2
    assert found["largest"]["at"] == "line 1" and found["largest"]["delta"] == pytest.approx(0.05)
    every = json.loads(Path(out["every_difference"]).read_text(encoding="utf-8"))["notes.txt"]
    assert every[1] == {"at": "line 2", "accepted": "sheet: none", "replayed": "sheet: lost", "delta": None}


def test_a_text_that_names_the_sandbox_is_the_one_that_names_the_project(roll, run, tmp_path):
    (roll / "notes.txt").write_text(f"sheet: {(roll / 'out/a.png').as_posix()}\n", encoding="utf-8")
    record(roll, "fit", ["picks.json"], ["notes.txt"])
    box = tmp_path / "box"
    run("sandbox", roll / "roll.json", "fit", box)
    (box / "notes.txt").write_text(f"sheet: {(box / 'out/a.png').as_posix()}\n", encoding="utf-8")
    code, out = run("compare", roll / "roll.json", "fit", box)
    assert code == 0 and out["same"] == 1


@pytest.fixture
def export_box(roll, run, tmp_path):
    record(roll, "export", ["frames/a.ARW"], ["out/a.png"])
    run("sandbox", roll / "roll.json", "export", tmp_path / "box")
    return tmp_path / "box"


def test_an_image_is_its_pixels(roll, run, export_box):
    Image.fromarray(np.full((4, 6, 3), 100, np.uint8), "RGB").save(export_box / "out/a.png", compress_level=0)
    assert (export_box / "out/a.png").read_bytes() != (roll / "out/a.png").read_bytes()
    code, out = run("compare", roll / "roll.json", "export", export_box)
    assert code == 0 and out["same"] == 1


def test_pixels_that_differ_are_measured(roll, run, export_box):
    pixels = np.full((4, 6, 3), 100, np.uint8)
    pixels[0, 0] = (107, 100, 98)
    Image.fromarray(pixels, "RGB").save(export_box / "out/a.png")
    code, out = run("compare", roll / "roll.json", "export", export_box)
    (found,) = out["outputs"]
    assert code == 1 and found["compared_as"] == "pixels"
    assert found["largest"]["delta"] == 7
    assert found["largest"]["mean"] == pytest.approx(9 / 72)
    assert found["largest"]["differing"] == pytest.approx(2 / 72)


def test_an_image_of_another_size_says_so(roll, run, export_box):
    Image.fromarray(np.full((4, 5, 3), 100, np.uint8), "RGB").save(export_box / "out/a.png")
    _, out = run("compare", roll / "roll.json", "export", export_box)
    assert out["outputs"][0]["largest"] == {
        "at": "shape", "accepted": "(4, 6, 3) uint8", "replayed": "(4, 5, 3) uint8", "delta": None,
    }  # fmt: skip


@pytest.fixture
def apply_box(roll, run, tmp_path):
    record(roll, "apply", ["fit.json"], ["frames/a.ARW.arp#Film Negative+RAW"])
    run("sandbox", roll / "roll.json", "apply", tmp_path / "box")
    return tmp_path / "box"


def test_a_sidecar_is_the_settings_named_wherever_the_sandbox_is(roll, run, apply_box):
    text = SIDECAR.format(flat=(apply_box / "flat/f.ARW").as_posix())
    text = text.replace("Compensation=1.5", "Compensation=0").replace("X=10", "X=0")  # not what the step set
    (apply_box / "frames/a.ARW.arp").write_text(text.replace("0.1;0.2;0.3", "0.10;0.2;0.30;"), encoding="utf-8")
    code, out = run("compare", roll / "roll.json", "apply", apply_box)
    assert code == 0 and out["same"] == 1


def test_a_setting_that_differs_is_measured_and_no_other_is_looked_at(roll, run, apply_box):
    text = SIDECAR.format(flat=(roll / "flat/f.ARW").as_posix())
    text = text.replace("Compensation=1.5", "Compensation=0").replace("0.1;0.2;0.3", "0.15;0.2;0.3")
    (apply_box / "frames/a.ARW.arp").write_text(text, encoding="utf-8")
    code, out = run("compare", roll / "roll.json", "apply", apply_box)
    (found,) = out["outputs"]
    assert code == 1 and found["compared_as"] == "settings" and found["differences"] == 1
    assert found["largest"]["at"] == "Film Negative.NamiColorShift"
    assert found["largest"]["delta"] == pytest.approx(0.05)


def test_a_folder_that_is_no_sandbox_of_the_step_is_refused(roll, run, fit_box, tmp_path):
    record(roll, "export", ["frames/a.ARW"], ["out/a.png"])
    code, out = run("compare", roll / "roll.json", "export", fit_box)
    assert code == 1 and "sandbox of step 'fit'" in out["error"]
    code, out = run("compare", roll / "roll.json", "fit", tmp_path)
    assert code == 1 and "not a sandbox" in out["error"]


def test_a_step_recorded_again_needs_a_new_sandbox(roll, run, fit_box):
    manifest = fit_box / ".replay/manifest.json"
    held = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps(held | {"recorded": "2000-01-01T00:00:00+00:00"}), encoding="utf-8")
    code, out = run("compare", roll / "roll.json", "fit", fit_box)
    assert code == 1 and "recorded again" in out["error"]


def test_a_linked_file_that_changed_is_reported(roll, run, tmp_path):
    record(roll, "export", ["frames/a.ARW"], ["out/a.png"])
    box = tmp_path / "box"
    run("sandbox", roll / "roll.json", "export", box, "--link")
    shutil.copy(roll / "out/a.png", box / "out/a.png")
    with (box / "frames/a.ARW").open("ab") as stream:
        stream.write(b"!")
    code, out = run("compare", roll / "roll.json", "export", box)
    assert code == 1 and out["same"] == 1 and out["linked_inputs_changed"] == ["frames/a.ARW"]
