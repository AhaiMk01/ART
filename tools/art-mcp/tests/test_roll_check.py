"""What a roll is looked over by: roll_check.py."""

import json
import math

import pytest
import roll_check
from fake_backend import DEFAULT_PROFILE, FakeArtBackend
from PIL import Image

from art_mcp import keyfile
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession

IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]


@pytest.fixture
def backend():
    return FakeArtBackend(frame_size=(1200, 800))


@pytest.fixture
def check(tmp_path, backend, monkeypatch):
    reports = []
    monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "axi"))
    monkeypatch.setattr(roll_check, "emit", reports.append)

    def factory(ctx):
        return RenderSession(
            backend, tmp_path, StatePreviews(ctx.home / "previews"),
            store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
        )  # fmt: skip

    return lambda *args: (roll_check.main([str(a) for a in args], factory), reports.pop())


@pytest.fixture
def roll(tmp_path, backend):
    folder = tmp_path / "roll"
    folder.mkdir()
    for name in ("01.tif", "02.tif", "03.tif"):
        Image.new("RGB", (128, 64), (100, 110, 120)).save(folder / name)
        backend.metadata_by_path[str(folder / name)] = {}
    return folder


def square(x, y, basis="material", object_id="wall", **extra):
    return {"basis": basis, "object_id": object_id, "x": x, "y": y, "size": 32, **extra}


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def picks(tmp_path):
    # The fake samples (x, y, size): the red over green of a square is x / y, its blue over green 32 / y.
    return write(tmp_path / "picks.json", {"frames": {
        "01.tif": {"light": "daylight", "squares": [square(400, 200), square(100, 200),
                                                    square(320, 32, object_id="door"),
                                                    square(9, 9, "uncertain", "sign")]},
        "02.tif": {"light": "shade", "searches": 2, "squares": []},
    }})  # fmt: skip


def fit_file(tmp_path, resid=(0.0, 0.0), k=(0.8, 1.1), exponent=1.6, **manifest):
    frame = {"diagnostics": {"exponent": exponent}, "namicolor": {"hd_curve_g": []}}
    return write(tmp_path / "fit.json", {
        "manifest": {"color_matrix": IDENTITY, **manifest},
        "slopes": {"R": {"k": k[0]}, "B": {"k": k[1]}},
        "material": [{"frame": "01.tif", "obj": "wall", "resid_final": list(resid)}],
        "frames": {"01.tif": frame},
    })  # fmt: skip


# ---- picks ----


def test_every_frame_of_the_picks_is_shown_whole_with_its_squares(check, roll, picks, tmp_path, monkeypatch):
    profile = keyfile.loads(DEFAULT_PROFILE)
    profile.setdefault("Crop", {}).update({"Enabled": "true", "X": "600", "Y": "400", "W": "300", "H": "200"})
    sidecar = roll / "01.tif.arp"
    sidecar.write_text(keyfile.dumps(profile))
    before = sidecar.read_text()
    seen = []
    drawn = roll_check.preview_ops.render_preview

    def render(session, path, size, marks):
        done = drawn(session, path, size, marks=marks)
        seen.append(([m.label for m in marks], done.shown))
        return done

    monkeypatch.setattr(roll_check.preview_ops, "render_preview", render)

    code, out = check("picks", roll, picks, "--out", tmp_path / "work" / "sheets")

    assert code == 0 and out["failed"] == []
    assert sorted(labels for labels, _ in seen) == [[], ["M1", "M2", "M3", "U1"]]
    assert all((area["w"], area["h"]) == (1200, 800) for _, area in seen)
    assert (out["without_squares"], out["without_picks"]) == (["02.tif"], ["03.tif"])
    assert sidecar.read_text() == before
    (sheet,) = out["sheets"]
    with Image.open(sheet) as image:
        assert max(image.size) <= roll_check.MAX_PREVIEW_SIZE
    # The sheets of an earlier look stay.
    assert check("picks", roll, picks, "--out", tmp_path / "work" / "sheets")[1]["code"] == "exists"


def test_a_roll_of_more_frames_than_a_sheet_holds_gets_more_sheets(check, roll, tmp_path):
    frames = {f"{i:02}.tif": {"light": "daylight", "squares": [square(100, 100, label="wall by the door")]}
              for i in (1, 2, 3)}  # fmt: skip
    code, out = check(
        "picks", roll, write(tmp_path / "p.json", {"frames": frames}), "--out", tmp_path / "s", "--columns", "1"
    )
    assert code == 0 and [path.rsplit("/", 1)[1] for path in out["sheets"]] == [f"picks-{i}.jpg" for i in (1, 2, 3)]


# ---- squares ----


def test_every_square_is_shown_enlarged_with_its_density(check, roll, picks, tmp_path):
    code, out = check("squares", roll, picks, "--out", tmp_path / "s")
    assert code == 0 and out["failed"] == [] and out["without_squares"] == ["02.tif"]
    first, *_, last = out["squares"]
    # The fake samples (x, y, size) of a square of 32 at 400, 200.
    assert first == {
        "name": "01.tif", "label": "M1", "basis": "material", "object": "wall",
        "d": round(-math.log10(200 / 65535), 3), "r": round(1000 * math.log10(200 / 400)),
        "b": round(1000 * math.log10(200 / 32)), "sd": 0,
    }  # fmt: skip
    assert (last["label"], last["object"], last["r"]) == ("U1", "sign", 0)
    (sheet,) = out["sheets"]
    with Image.open(sheet) as image:
        assert image.width == roll_check.PAD + 4 * (roll_check.ZOOM_TILE + roll_check.PAD)
    assert check("squares", roll, picks, "--out", tmp_path / "s")[1]["code"] == "exists"


def test_a_frame_measured_before_is_not_opened_to_learn_its_size(check, roll, picks, backend, tmp_path):
    check("squares", roll, picks, "--out", tmp_path / "a")
    before = len(backend.calls_for("get-info"))
    assert before and check("squares", roll, picks, "--out", tmp_path / "b")[0] == 0
    assert len(backend.calls_for("get-info")) == before


def test_a_square_in_the_cropped_away_part_is_shown_too(check, roll, tmp_path):
    profile = keyfile.loads(DEFAULT_PROFILE)
    profile.setdefault("Crop", {}).update({"Enabled": "true", "X": "600", "Y": "400", "W": "300", "H": "200"})
    (roll / "01.tif.arp").write_text(keyfile.dumps(profile))
    frames = {"01.tif": {"light": "daylight", "squares": [square(100, 100)]}}
    code, out = check("squares", roll, write(tmp_path / "p.json", {"frames": frames}), "--out", tmp_path / "s")
    assert code == 0 and len(out["squares"]) == 1


def test_all_checks_read_squares_picked_on_a_preview(check, roll, picks, tmp_path, monkeypatch):
    # The frame is 1200 wide: on a preview of 300, everything is at a quarter.
    data = json.loads(picks.read_text())
    seen = data["frames"]["01.tif"]
    seen["preview"] = 300
    for q in seen["squares"]:
        q.update(x=q["x"] / 4, y=q["y"] / 4, size=q["size"] / 4)
    small = write(tmp_path / "small.json", data)
    marks = []
    drawn = roll_check.preview_ops.render_preview

    def render(session, path, *args, **kw):
        marks.append([(m.x, m.y, m.size) for m in kw["marks"]])
        return drawn(session, path, *args, **kw)

    monkeypatch.setattr(roll_check.preview_ops, "render_preview", render)
    for name in ("squares", "picks", "neutrals"):
        reports = []
        for i, file in enumerate((picks, small)):
            sheets = () if name == "neutrals" else ("--out", tmp_path / f"{name}{i}")
            code, out = check(name, roll, file, *sheets)
            assert code == 0
            reports.append({key: value for key, value in out.items() if key != "sheets"})
        assert reports[0] == reports[1]
    drawn_marks = [m for m in marks if m]
    assert len(drawn_marks) == 4 and all(m == drawn_marks[0] for m in drawn_marks)


def test_a_frame_that_fails_keeps_its_place_on_the_sheet(check, roll, backend, tmp_path):
    backend.spots_fail_x = 400
    frames = {"01.tif": {"light": "daylight", "squares": [square(400, 200), square(100, 200)]},
              "02.tif": {"light": "daylight", "squares": [square(100, 200)]}}  # fmt: skip
    code, out = check("squares", roll, write(tmp_path / "p.json", {"frames": frames}), "--out", tmp_path / "s")
    assert code == 1 and [f["name"] for f in out["failed"]] == ["01.tif"]
    assert [row["name"] for row in out["squares"]] == ["02.tif"]
    with Image.open(out["sheets"][0]) as image:
        assert image.width == roll_check.PAD + 3 * (roll_check.ZOOM_TILE + roll_check.PAD)


def test_picks_without_squares_have_nothing_to_enlarge(check, roll, tmp_path):
    frames = {"01.tif": {"light": "night", "searches": 2, "squares": []}}
    code, out = check("squares", roll, write(tmp_path / "p.json", {"frames": frames}), "--out", tmp_path / "s")
    assert code == 2 and "no squares" in out["error"]


def test_density_and_its_spread():
    assert roll_check.density_row([65535.0, 6553.5, 655.35], [0.0, 65.535, 0.0]) == {
        "d": 1.0, "r": -1000, "b": 1000, "sd": 4,
    }  # fmt: skip
    assert roll_check.density_row([10.0, 0.0, 10.0], [0.0, 0.0, 0.0])["d"] is None


# ---- neutrals ----


def test_objects_are_read_as_converted(check, roll, picks):
    code, out = check("neutrals", roll, picks)
    assert code == 0
    wall, door = out["objects"]
    # Two squares of one object: 400/200 and 100/200 are as far above green as below it.
    assert (wall["object"], wall["squares"], wall["r"]) == ("wall", 2, 0)
    assert wall["b"] == round(1000 * math.log10(32 / 200))
    assert (door["r"], door["b"], door["g"]) == (1000, 0, round(32 / 65535, 4))
    assert "off" not in wall and out["without_material"] == ["02.tif"]


def test_a_reading_is_held_against_what_the_fit_left(check, roll, picks, tmp_path):
    # In film density, what the squares read: light over the exponent, at the channel's slope.
    read = 1000 * math.log10(32 / 200)
    fit = fit_file(tmp_path, resid=(10 * 0.8 / 1.6, read * 1.1 / 1.6))
    _, out = check("neutrals", roll, picks, "--fit", fit)
    wall, door = out["objects"]
    assert (wall["fit_r"], wall["fit_b"], wall["off"]) == (10, round(read), 10)
    assert door["fit_r"] is None and door["off"] is None  # not in this fit


def test_the_soft_toe_is_part_of_what_the_fit_left(check, roll, picks, tmp_path):
    path = fit_file(tmp_path)
    data = json.loads(path.read_text())
    data["frames"]["01.tif"]["diagnostics"]["toe_neutral_shifts_ev"] = {
        "wall": {"rg_shift_ev": 0.1, "bg_shift_ev": -0.5}
    }
    _, out = check("neutrals", roll, picks, "--fit", write(path, data))
    wall = out["objects"][0]
    assert (wall["fit_r"], wall["fit_b"]) == (30, -151)


@pytest.mark.parametrize("why", ["matrix", "no settings"])
def test_a_fit_that_says_nothing_of_the_light_is_not_compared(check, roll, picks, tmp_path, why):
    path = fit_file(tmp_path, **({"color_matrix": [[2, -1, 0], [0, 1, 0], [0, 0, 1]]} if why == "matrix" else {}))
    data = json.loads(path.read_text())
    if why == "no settings":
        del data["frames"]["01.tif"]["diagnostics"]
    code, out = check("neutrals", roll, picks, "--fit", write(path, data))
    assert code == 0 and why.split()[-1] in out["fit_not_compared"] and "off" not in out["objects"][0]


def test_an_object_without_light_has_no_colour():
    row, ratios = roll_check.object_row("01.tif", "paint", [[0.0, 10.0, 5.0]])
    assert ratios is None and row["r"] is None
    assert roll_check.against_fit(ratios, [1.0, 2.0])["off"] is None


# ---- edges ----


def test_each_side_lies_with_its_outer_edge_up():
    image = Image.new("RGB", (400, 300), (90, 90, 90))
    colours = {"top": (255, 0, 0), "bottom": (0, 255, 0), "left": (0, 0, 255), "right": (255, 255, 0)}
    image.paste(colours["top"], (50, 0, 350, 5))
    image.paste(colours["bottom"], (50, 295, 350, 300))
    image.paste(colours["left"], (0, 50, 5, 250))
    image.paste(colours["right"], (395, 50, 400, 250))
    strips = roll_check.edge_strips(image, 50, 100)
    assert strips.height == 150  # three times the depth: the rim of 5 is 15 high
    for i, colour in enumerate(colours.values()):
        middle = i * (100 + roll_check.PAD) + 50
        assert [strips.getpixel((middle, y)) for y in (0, 14, 15, 149)] == [colour, colour, (90, 90, 90), (90, 90, 90)]


def test_edges_of_a_folder_need_no_art(check, tmp_path, backend):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    for i in range(3):
        Image.new("RGB", (300, 200), (i * 50, 80, 80)).save(out_dir / f"{i}.jpg")
    Image.new("F", (300, 200)).save(out_dir / "linear.tif")
    (out_dir / "0.arp").write_text("")
    code, out = check("edges", out_dir, "--out", tmp_path / "sheets")
    assert code == 1 and [f["name"] for f in out["failed"]] == ["linear.tif"]
    assert out["pictures"] == 4 and len(out["sheets"]) == 1 and backend.calls == []


def test_usage_errors(check, roll, picks, tmp_path):
    assert check("picks", roll, picks, "--out", tmp_path / "s", "--columns", "0")[0] == 2
    assert check("edges", tmp_path / "none", "--out", tmp_path / "s")[0] == 2
    assert check("edges", roll, "--out", tmp_path / "s", "--depth", "0")[0] == 2
    assert check("neutrals", roll, write(tmp_path / "p.json", {"frames": {"09.tif": {}}}))[0] == 2
    not_a_fit = write(tmp_path / "f.json", {"frames": {}})
    assert check("neutrals", roll, picks, "--fit", not_a_fit)[0] == 2
