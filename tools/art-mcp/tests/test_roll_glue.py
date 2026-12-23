"""What carries one roll step's result to the next: collect_picks.py and roll_items.py."""

import json
import math

import collect_picks
import frame_candidates
import pytest
import roll_items
from fake_backend import DEFAULT_PROFILE, FakeArtBackend
from PIL import Image

from art_mcp import keyfile
from art_mcp.axi import cli
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession


@pytest.fixture
def backend():
    return FakeArtBackend(frame_size=(1200, 800))


@pytest.fixture
def factory(tmp_path, backend, monkeypatch):
    monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "axi"))
    return lambda ctx: RenderSession(
        backend, tmp_path, StatePreviews(ctx.home / "previews"),
        store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
    )  # fmt: skip


@pytest.fixture
def collect(factory, monkeypatch):
    reports = []
    monkeypatch.setattr(collect_picks, "emit", reports.append)
    return lambda *args: (collect_picks.main([str(a) for a in args], factory), reports.pop())


@pytest.fixture
def roll(tmp_path, backend):
    folder = tmp_path / "roll"
    folder.mkdir()
    for name in ("01.tif", "02.tif", "03.tif"):
        Image.new("RGB", (128, 64), (100, 110, 120)).save(folder / name)
        backend.metadata_by_path[str(folder / name)] = {}
    return folder


def square(x, y, basis="material", **extra):
    return {"basis": basis, "object_id": f"o{x}", "x": x, "y": y, "size": 32, **extra}


def write(path, data):
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def picks(tmp_path):
    folder = tmp_path / "picks"
    write(folder / "a.json", {
        "frame": "02.tif", "light": "shade", "content": "a wall",
        "squares": [square(200, 100, "uncertain", reason="maybe cream")],
    })  # fmt: skip
    # Numbers a picker typed: the first square's are right, the second's are not.
    write(folder / "b.json", {
        "frame": "01.tif", "light": "daylight", "searches": 2, "s": 0.8,
        "squares": [square(300, 150, avg=[300, 150, 32]), square(400, 160, avg=[400, 320, 32])],
    })  # fmt: skip
    return folder


def base(*greens):
    """Candidates whose base is one colour at each frame's own level."""
    frames = {}
    for i, green in enumerate(greens, 1):
        read = {"x": 1, "y": 1, "size": 8, "avg": [2 * green, green, green / 2], "sd": [1, 1, 1]}
        frames[f"{i:02}.tif"] = {"crop": None, "base": [{"side": s, **read} for s in ("left", "top")] if green else []}
    return {"space": "working", "frames": frames}


# ---- collect_picks.py ----


def test_every_square_is_measured_and_the_rest_of_the_record_kept(collect, roll, picks, tmp_path):
    out = tmp_path / "work" / "picks.json"
    code, report = collect(roll, picks, "--out", out)

    assert code == 0
    made = json.loads(out.read_text(encoding="utf-8"))
    assert list(made["frames"]) == ["01.tif", "02.tif"] and made["space"] == "working"
    first, second = made["frames"].values()
    # The fake ART reads a square at x, y of side n as [x, y, n].
    assert [q["avg"] for q in first["squares"]] == [[300, 150, 32], [400, 160, 32]]
    assert all(q["sd"] == [0, 0, 0] for q in first["squares"])
    assert (first["light"], first["searches"], first["s"]) == ("daylight", 2, 0.8)
    assert (second["searches"], second["s"], second["content"]) == (1, 1, "a wall")
    assert second["squares"][0]["reason"] == "maybe cream"
    rows = {row["name"]: row for row in report["frames"]}
    assert rows["01.tif"]["moved_mD"] == round(1000 * math.log10(2), 1) and rows["02.tif"]["moved_mD"] is None
    assert (rows["01.tif"]["s_from"], rows["02.tif"]["s_from"]) == ("picks", "default")
    assert (rows["01.tif"]["material"], rows["02.tif"]["uncertain"]) == (2, 1)
    assert report["without_picks"] == ["03.tif"]


def test_squares_read_on_a_preview_are_measured_where_they_lie_in_the_frame(collect, backend, roll, tmp_path):
    backend.frame_size = (6000, 4000)
    seen = {"frame": "01.tif", "light": "sun", "preview": 1500, "squares": [
        square(300, 150.25, size=10), square(400, 160, size=100), {**square(5, 5), "size": None},
    ]}  # fmt: skip
    out = tmp_path / "picks.json"
    assert collect(roll, write(tmp_path / "p" / "a.json", seen), "--out", out)[0] == 0
    frame = json.loads(out.read_text())["frames"]["01.tif"]
    # What is larger than ART measures keeps its middle; a side not given is the usual one, in the frame.
    assert [(q["x"], q["y"], q["size"]) for q in frame["squares"]] == [(1200, 601, 40), (1600, 640, 256), (20, 20, 32)]
    assert [q["avg"] for q in frame["squares"]][0] == [1200, 601, 40]
    # The output is in frame pixels and says so by leaving the preview out, or measuring it again would move them.
    assert "preview" not in frame
    again = tmp_path / "again.json"
    collect(roll, out, "--out", again)
    assert json.loads(again.read_text())["frames"]["01.tif"] == frame


def test_a_preview_larger_than_the_frame_was_the_frame(collect, backend, roll, tmp_path):
    backend.frame_size = (1200, 800)
    seen = {"frame": "01.tif", "light": "sun", "preview": 1600, "squares": [square(300, 150)]}
    out = tmp_path / "picks.json"
    collect(roll, write(tmp_path / "p" / "a.json", seen), "--out", out)
    (only,) = json.loads(out.read_text())["frames"]["01.tif"]["squares"]
    assert (only["x"], only["y"], only["size"]) == (300, 150, 32)


def test_the_result_can_be_measured_again_and_is_what_the_fit_reads(collect, roll, picks, tmp_path):
    from pooled_fit import load

    first, second = tmp_path / "one.json", tmp_path / "two.json"
    collect(roll, picks, "--out", first)
    code, report = collect(roll, first, "--out", second)

    assert code == 0 and json.loads(second.read_text()) == json.loads(first.read_text())
    assert [row["moved_mD"] for row in report["frames"]] == [0, 0]
    rows, meta = load(second)
    assert len(rows["material"]) == 2 and len(rows["uncertain"]) == 1
    assert meta["01.tif"] == {"light": "daylight", "s": 0.8, "searches": 2}


def test_s_is_the_frames_own_base_over_the_rolls(collect, roll, picks, tmp_path):
    out = tmp_path / "picks.json"
    candidates = write(tmp_path / "frames.json", base(1000, 800, 1250))
    code, report = collect(roll, picks, "--base-from", candidates, "--out", out)

    assert code == 0
    made = json.loads(out.read_text())["frames"]
    assert (made["01.tif"]["s"], made["02.tif"]["s"]) == (1, 0.8)
    assert report["base"] == "2000.0,1000.0,500.0"
    assert {row["s_from"] for row in report["frames"]} == {"base"}


def test_a_frame_without_base_keeps_its_own_s_or_is_refused(collect, roll, picks, tmp_path):
    out = tmp_path / "picks.json"
    code, report = collect(roll, picks, "--base-from", write(tmp_path / "a.json", base(0, 1000, 1000)), "--out", out)
    assert code == 0 and [row["s_from"] for row in report["frames"]] == ["picks", "base"]

    out.unlink()
    code, report = collect(roll, picks, "--base-from", write(tmp_path / "b.json", base(1000, 0, 1000)), "--out", out)
    assert code == 2 and "02.tif" in report["error"] and not out.exists()


def test_a_frame_named_without_its_extension_is_said_to_be_that(collect, roll, picks, tmp_path):
    write(picks / "b.json", {"frame": "01", "light": "daylight", "squares": [square(300, 150)]})
    candidates = write(tmp_path / "frames.json", base(1000, 1000, 1000))
    code, report = collect(roll, picks, "--base-from", candidates, "--out", tmp_path / "picks.json")
    assert code == 2 and "not in" in report["error"] and "01.tif" in str(report["help"])


def test_frames_are_measured_side_by_side_and_keep_their_order(collect, backend, roll, picks, tmp_path):
    write(picks / "c.json", {"frame": "03.tif", "light": "shade", "squares": [square(500, 110)]})
    # The first frame's square takes longest.
    backend.spots_slow_x = 300
    out = tmp_path / "picks.json"
    code, report = collect(roll, picks, "--out", out)
    assert code == 0 and [row["name"] for row in report["frames"]] == ["01.tif", "02.tif", "03.tif"]
    frames = json.loads(out.read_text())["frames"]
    assert [frame["squares"][0]["avg"] for frame in frames.values()] == [[300, 150, 32], [200, 100, 32], [500, 110, 32]]
    assert backend.peak_active == backend.max_workers == 2


def test_nothing_is_written_when_a_square_cannot_be_measured(collect, roll, picks, tmp_path):
    write(picks / "c.json", {"frame": "03.tif", "light": "shade", "squares": [square(5000, 10)]})
    out = tmp_path / "picks.json"
    code, report = collect(roll, picks, "--out", out)
    assert code == 1 and [f["name"] for f in report["failed"]] == ["03.tif"] and not out.exists()


def test_a_frame_searched_without_a_find_keeps_its_entry(collect, roll, picks, tmp_path):
    write(picks / "c.json", {"frame": "03.tif", "light": "night", "searches": 2, "squares": []})
    out = tmp_path / "picks.json"
    assert collect(roll, picks, "--out", out)[0] == 0
    assert json.loads(out.read_text())["frames"]["03.tif"] == {"light": "night", "s": 1, "searches": 2, "squares": []}


@pytest.mark.parametrize(("flip", "rotate"), [("false", 0), ("true", 180)])
def test_a_frame_its_picker_saw_lying_stops_the_collection(collect, roll, picks, tmp_path, flip, rotate):
    coarse = {"Rotate": "270", "HorizontalFlip": flip, "VerticalFlip": "false"}
    profile = keyfile.loads(DEFAULT_PROFILE) | {"Coarse Transformation": coarse}
    (roll / "03.tif.arp").write_text(keyfile.dumps(profile))
    found = {"frame": "03.tif", "light": "shade", "squares": []}
    write(picks / "c.json", found | {"up": "left"})
    out = tmp_path / "picks.json"
    code, report = collect(roll, picks, "--out", out)
    assert code == 1 and not out.exists()
    assert report["failed"] == [{"name": "03.tif", "error": f"the scene's top is on the left: Rotate 270 -> {rotate}"}]

    write(picks / "c.json", found | {"up": "top"})
    code, report = collect(roll, picks, "--out", out)
    assert code == 0 and report["up_not_said"] == ["01.tif", "02.tif"]


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        ({"frame": "01.tif", "light": "x", "squares": []}, "keep one"),
        ({"frame": "09.tif", "light": "x", "squares": []}, "09.tif"),
        ({"frame": "03.tif", "light": "x", "squares": [square(1, 1, "Material")]}, "squares.0.basis"),
        ({"frame": "03.tif", "light": "x", "squares": [{"basis": "C", "x": 1, "y": 1}]}, "object_id"),
        ({"frame": "03.tif", "squares": []}, "light"),
        ({"frame": "03.tif", "light": "x", "up": "sky", "squares": []}, "up"),
        ({"frame": "03.tif", "light": "x", "s": 0, "squares": []}, "s:"),
        ({"frame": "03.tif", "light": "x", "preview": 0, "squares": []}, "preview"),
        ({"note": "not picks"}, "not a picks file"),
    ],
)
def test_picks_that_would_mislead_the_fit_are_refused(collect, roll, picks, tmp_path, extra, said):
    write(picks / "z.json", extra)
    code, report = collect(roll, picks, "--out", tmp_path / "picks.json")
    assert code == 2 and said in report["error"] and not (tmp_path / "picks.json").exists()


def test_an_existing_result_is_replaced_only_when_asked(collect, roll, picks, tmp_path):
    out = write(tmp_path / "picks.json", {})
    assert collect(roll, picks, "--out", out)[1]["code"] == "exists" and out.read_text() == "{}"
    assert collect(roll, picks, "--out", out, "--overwrite")[0] == 0 and "frames" in json.loads(out.read_text())


def test_base_of_another_space_is_refused(collect, roll, picks, tmp_path):
    candidates = write(tmp_path / "frames.json", base(1000, 1000, 1000))
    code, report = collect(roll, picks, "--base-from", candidates, "--space", "input", "--out", tmp_path / "p.json")
    assert code == 2 and "space" in report["error"]


# ---- roll_items.py ----


def test_a_fit_and_the_boxes_become_edits_art_axi_applies(roll, tmp_path, factory, monkeypatch, capsys):
    reports = []
    monkeypatch.setattr(cli, "emit", reports.append)
    assert cli.run(["open", str(roll)], factory) == 0
    settings = {"adjustments": {"film_negative": {"enabled": True, "namicolor_shift": [0.1, 0, -0.1]}}}
    fit = write(tmp_path / "fit.json", {"frames": {"01.tif": {"edit_profile": settings}, "02.tif": {"light": "x"}}})
    frames = {"01.tif": {"crop": [100, 50, 900, 600], "inset": 10}, "02.tif": {"crop": None, "inset": None}}
    crops = write(tmp_path / "frames.json", {"frames": frames})

    for kind, source in (("fit", fit), ("crop", crops)):
        assert roll_items.main([kind, str(source), str(roll)]) == 0
        printed = capsys.readouterr()
        assert "02.tif" in printed.err
        listed = tmp_path / f"{kind}-items.json"
        listed.write_text(printed.out, encoding="utf-8")
        assert cli.run(["edit", "--items", str(listed)], factory) == 0

    state = DiskStore(tmp_path / "axi")
    first, second = (state.get(roll / name).changes.profile for name in ("01.tif", "02.tif"))
    assert first["Film Negative"]["Enabled"] == "true"
    crop = first["Crop"]
    assert [crop[key] for key in ("Enabled", "X", "Y", "W", "H")] == ["true", "110", "60", "880", "580"]
    assert crop["FixedRatio"] == "false"
    assert second["Crop"]["Enabled"] == "false" and "Film Negative" not in second


@pytest.mark.parametrize(
    ("kind", "frames", "said"),
    [
        ("fit", {"01.tif": {"light": "x"}}, "--base or --green"),
        ("fit", {"09.tif": {"edit_profile": {}}}, "09.tif"),
        ("crop", {"01.tif": {"crop": [0, 0, 20, 20], "inset": 10}}, "01.tif"),
        ("crop", {"01.tif": {"crop": [0, 0, 20]}}, "01.tif"),
        ("crop", {"01.tif": {"crop": [0, 0, 20, 20], "clean": [30, 0, 90, 90]}}, "01.tif"),
        ("crop", None, "not the --json"),
    ],
)
def test_items_prints_nothing_when_the_file_does_not_serve(roll, tmp_path, capsys, kind, frames, said):
    source = write(tmp_path / "in.json", {} if frames is None else {"frames": frames})
    assert roll_items.main([kind, str(source), str(roll)]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and said in printed.err


def test_candidates_file_is_what_the_next_steps_read(tmp_path, roll):
    rows = [{"name": "01.tif", "crop": "100,50,900,600", "inset": 10, "clean": "0,90,1200,500",
             "from_roll": "left top"},
            {"name": "02.tif", "crop": None, "inset": None, "from_roll": ""}]  # fmt: skip
    squares = [{"name": "01.tif", "side": "left", "spot": "5,6,40", "avg": [3.0, 2.0, 1.0], "sd": [0.1, 0.1, 0.1]},
               {"name": "02.tif", "side": "top", "spot": "7,8,40"}]  # fmt: skip
    made = frame_candidates.by_frame(rows, squares, "working")
    assert made["frames"]["01.tif"] == {
        "crop": [100, 50, 900, 600], "inset": 10, "clean": [0, 90, 1200, 500], "from_roll": ["left", "top"],
        "base": [{"side": "left", "x": 5, "y": 6, "size": 40, "avg": [3.0, 2.0, 1.0], "sd": [0.1, 0.1, 0.1]}],
    }  # fmt: skip
    source = write(tmp_path / "frames.json", made)
    assert collect_picks.base_levels(source, "working") == ({"01.tif": 1.0}, [3.0, 2.0, 1.0])
    edits, without = roll_items.items("crop", source, roll)
    assert [e["path"] for e in edits] == [str((roll / "01.tif").resolve())] and without == ["02.tif"]
    # The top and bottom of the box, moved in by 10, still lie where the flat field is spoiled.
    crop = edits[0]["adjustments"]["crop"]
    assert [crop[key] for key in "xywh"] == [110, 90, 880, 500]
