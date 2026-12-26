import importlib.util
import json
import math
import os
from pathlib import Path

import pytest
from fake_backend import DEFAULT_PROFILE, FakeArtBackend
from namicolor_fold import Processing, Target, fold
from PIL import Image

from art_mcp import artdir, keyfile
from art_mcp.axi import cli
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.backend import LibArtBackend
from art_mcp.contactsheet import compose
from art_mcp.preview import PreviewFolder
from art_mcp.render import sheet_ops
from art_mcp.render.errors import RenderError
from art_mcp.render.session import RenderSession
from art_mcp.schema import EditItem, RawEdit

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "film-negative" / "scripts" / "provisional_sheet.py"
spec = importlib.util.spec_from_file_location("film_provisional_sheet", SCRIPT)
sheet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sheet)


@pytest.fixture
def backend():
    return FakeArtBackend(frame_size=(128, 64))


@pytest.fixture
def axi(tmp_path, monkeypatch, backend):
    reports = []
    monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "axi"))
    monkeypatch.setattr(cli, "emit", reports.append)
    monkeypatch.setattr(sheet, "emit", reports.append)

    def factory(ctx):
        return RenderSession(
            backend, tmp_path, StatePreviews(ctx.home / "previews"),
            store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
        )  # fmt: skip

    def run(command, *args):
        """`sheet` is the skill script; any other command is art-axi's."""
        argv = [str(a) for a in args]
        code = sheet.main(argv, factory) if command == "sheet" else cli.run([command, *argv], factory)
        return code, reports.pop()

    return run


@pytest.fixture
def roll(tmp_path, backend):
    folder = tmp_path / "roll"
    folder.mkdir()
    frames = []
    for name in ("01.tif", "02.tif", "03.tif"):
        path = folder / name
        Image.new("RGB", (128, 64), (100, 110, 120)).save(path)
        backend.metadata_by_path[str(path)] = {}
        frames.append(path)
    return frames


def test_shifts_share_the_roll_colour_and_centre_each_frame():
    # Frame medians with a zero shift. The roll is 0.2 decades low in R and 0.3 high in B
    # against G; the third frame was shot under another light.
    medians = {
        "a": [0.10 * 10**-0.2, 0.10, 0.10 * 10**0.3],
        "b": [0.02 * 10**-0.2, 0.02, 0.02 * 10**0.3],
        "c": [0.05 * 10**-0.5, 0.05, 0.05 * 10**0.6],
    }
    shifts, colour = sheet.provisional_shifts(medians)
    assert colour == pytest.approx([-0.2, 0.0, 0.3])
    for path, rgb in medians.items():
        after = [math.log10(v) + s / sheet.CODE_PER_DECADE for v, s in zip(rgb, shifts[path], strict=True)]
        assert after[1] == pytest.approx(math.log10(sheet.MID_GREY))
        expected = [0.0, 0.0] if path != "c" else [-0.3, 0.3]
        assert [after[0] - after[1], after[2] - after[1]] == pytest.approx(expected, abs=1e-9)


def test_sheet_is_rendered_from_copies_and_nothing_is_stored(axi, roll, backend, tmp_path):
    folder = roll[0].parent
    profile = keyfile.loads(DEFAULT_PROFILE)
    profile.setdefault("Color Management", {})["InputProfile"] = "(none)"
    stored = keyfile.dumps(profile)
    sidecar = roll[1].with_suffix(".tif.arp")
    sidecar.write_text(stored)
    open_sidecar = roll[2].with_suffix(".tif.arp")
    open_sidecar.write_text(stored)
    (folder / "03.tif.arp.bak").write_text("old sidecar")
    assert axi("open", roll[2])[0] == 0
    assert axi("edit", roll[2], "--set", "Color Management/InputProfile=(embedded)")[0] == 0
    state = DiskStore(tmp_path / "axi")
    before = state.get(roll[2]).changes.profile
    listing = sorted(p.name for p in folder.iterdir())
    backend.reset_calls()

    out_file = tmp_path / "work" / "provisional.jpg"
    code, out = axi("sheet", folder, "--thumb", "64", "--out", out_file)

    assert code == 0 and out["failed"] == []
    assert [f["name"] for f in out["frames"]] == ["01.tif", "02.tif", "03.tif"]
    assert [f["profile_from"] for f in out["frames"]] == ["default", "sidecar", "working"]
    assert out["sheet"].endswith("provisional.jpg")
    with Image.open(out_file) as image:
        assert image.size == (out["width"], out["height"])
    # The frames were rendered with the provisional film terms over their own input settings.
    rendered = list(backend.preview_profiles.values())
    assert len(rendered) == 3
    for params in rendered:
        assert params["Film Negative"]["Enabled"] == "true"
        assert params["Print Projection"]["Enabled"] == "true"
    inputs = sorted(p.get("Color Management", {}).get("InputProfile", "") for p in rendered)
    assert inputs == ["", "(embedded)", "(none)"]
    # Nothing of it reached the working profile, the sidecars or the folder.
    assert state.get(roll[2]).changes.profile == before
    assert [wp.image for wp in state.all()] == [roll[2].resolve()]
    assert sidecar.read_text() == open_sidecar.read_text() == stored
    assert sorted(p.name for p in folder.iterdir()) == listing


def test_items_put_the_view_of_the_sheet_in_the_working_profiles(axi, roll, backend, tmp_path):
    assert axi("open", *roll)[0] == 0
    # An exposure left in a profile has no part in the view.
    assert axi("edit", roll[0], "--set", "Exposure/Compensation=-6")[0] == 0
    view = tmp_path / "work" / "view.json"
    backend.reset_calls()
    code, out = axi("sheet", *roll, "--items", view)
    assert code == 0 and out["items"].endswith("view.json")
    on_sheet = list(backend.preview_profiles.values())
    assert [p["Exposure"]["Compensation"] for p in on_sheet] == ["0"] * 3

    assert axi("edit", "--items", view)[0] == 0
    state = DiskStore(tmp_path / "axi")
    changed = [state.get(path).changes.profile for path in roll]
    for group in ("Film Negative", "Exposure", "Print Projection", "ToneCurve"):
        assert sorted(str(p[group]) for p in changed) == sorted(str(p[group]) for p in on_sheet)
    # It takes nothing from the frames: a second look at them is the same.
    code, again = axi("sheet", *roll)
    assert code == 0 and again["frames"] == out["frames"] and again["items"] is None

    kept = view.read_text()
    code, out = axi("sheet", *roll, "--items", view)
    assert code == 1 and out["code"] == "exists" and view.read_text() == kept


def test_base_from_puts_black_at_each_frames_film_base(axi, roll, tmp_path):
    base = [10000.0, 7400.0, 5500.0]
    # The second frame was captured at half the exposure, the third shows no base.
    frames = {
        "01.tif": {"base": [{"avg": base}]},
        "02.tif": {"base": [{"avg": [v / 2 for v in base]}]},
        "03.tif": {"base": []},
    }
    source = tmp_path / "frames.json"
    source.write_text(json.dumps({"space": "working", "frames": frames}))
    view = tmp_path / "view.json"
    code, out = axi("sheet", *roll, "--base-from", source, "--items", view)
    assert code == 0
    assert [f["black"] for f in out["frames"]] == ["film base", "film base", "not set"]
    items = [item["adjustments"] for item in json.loads(view.read_text())]
    # The curve's first knot is the base, as this frame recorded it.
    for item, share in ((items[0], 1), (items[1], 2)):
        film = item["film_negative"]
        for channel, value in zip("rgb", base, strict=True):
            assert film[f"hd_curve_{channel}"][0][0] == pytest.approx(-math.log10(value / share / 65535))
        assert "input_gamma" not in film and "flare" not in film  # they are the profile's own
    assert items[2]["film_negative"]["hd_curve_g"] == []
    assert axi("open", *roll)[0] == 0 and axi("edit", "--items", view)[0] == 0


def test_the_steps_that_need_no_other_frame_are_done_one_frame_at_a_time(axi, roll, backend, tmp_path):
    source = tmp_path / "frames.json"
    base = {"base": [{"avg": [10000.0, 7400.0, 5500.0]}]}
    source.write_text(json.dumps({"space": "working", "frames": {path.name: base for path in roll}}))
    backend.max_workers = 1
    assert axi("open", *roll)[0] == 0 and axi("sheet", *roll, "--base-from", source)[0] == 0
    backend.reset_calls()
    assert axi("sheet", *roll, "--base-from", source)[0] == 0
    # An engine holds one image: going back to an earlier frame decodes it again.
    order = [Path(image).name[:2] for (image,) in backend.calls_for("open")]
    # Measuring opens nothing, so each is opened once, for its picture.
    assert order == ["01", "02", "03"]


def test_a_frame_that_cannot_be_rendered_is_left_out_of_the_sheet_and_the_items(axi, roll, tmp_path, monkeypatch):
    drawn = sheet.preview_ops.render_preview

    def render(session, path, *args, **kw):
        if path.endswith("02.tif"):
            raise RenderError("render_failed", "no picture")
        return drawn(session, path, *args, **kw)

    monkeypatch.setattr(sheet.preview_ops, "render_preview", render)
    view = tmp_path / "view.json"
    code, out = axi("sheet", *roll, "--items", view)
    assert code == 1 and [f["name"] for f in out["failed"]] == ["02.tif"]
    names = [Path(item["path"]).name for item in json.loads(view.read_text())]
    assert names == [f["name"] for f in out["frames"]] == ["01.tif", "03.tif"]


def test_base_from_must_be_in_the_frames_colour_space(axi, roll, tmp_path):
    source = tmp_path / "frames.json"
    source.write_text(json.dumps({"space": "input", "frames": {"01.tif": {"base": [{"avg": [9e3, 7e3, 5e3]}]}}}))
    code, out = axi("sheet", roll[0], "--base-from", source)
    assert code == 2 and "space" in out["error"]


def test_the_fit_replaces_every_film_term_of_the_view():
    target = Target(den_g=1.0, s_g=0.0, input_gain=0.4888)
    fit = fold((0.8, 1.0), {"01": (0.0, 0.0)}, {"01": 1.0}, Processing(), target).frames["01"]["edit_profile"]
    view = sheet.film_terms([0.1, 0.2, 0.3])
    assert view.keys() <= fit["adjustments"].keys()
    assert view["film_negative"].keys() <= fit["adjustments"]["film_negative"].keys()


def test_a_frame_that_cannot_be_measured_is_reported_and_left_out(axi, roll):
    missing = roll[0].parent / "09.tif"
    code, out = axi("sheet", *roll, missing, "--thumb", "64")
    assert code == 1
    assert [f["name"] for f in out["frames"]] == ["01.tif", "02.tif", "03.tif"]
    assert [f["name"] for f in out["failed"]] == ["09.tif"]


def test_all_takes_the_open_images(axi, roll):
    assert axi("sheet", "--all")[0] == 1
    assert axi("open", roll[0], roll[1])[0] == 0
    code, out = axi("sheet", "--all", "--thumb", "64")
    assert code == 0
    assert [(f["name"], f["profile_from"]) for f in out["frames"]] == [("01.tif", "working"), ("02.tif", "working")]


def test_out_must_be_a_new_jpeg(axi, roll, tmp_path):
    assert axi("sheet", *roll, "--out", tmp_path / "sheet.png")[0] == 2
    existing = tmp_path / "sheet.jpg"
    existing.write_bytes(b"kept")
    code, out = axi("sheet", *roll, "--out", existing)
    assert code == 1 and out["code"] == "exists"
    assert existing.read_bytes() == b"kept"


@pytest.mark.parametrize("args", [(), ("--all", "x.tif"), ("only.tif.arp",), ("--thumb", "big", "x.tif")])
def test_usage_errors(axi, args):
    assert axi("sheet", *args)[0] == 2


ART_DIR = artdir.find_art_dir(None, os.environ, None) if os.environ.get("ART_DIR") else None
LIBART = artdir.find_libart(ART_DIR) if ART_DIR else None
CORNERS = [(220, 40, 40), (40, 200, 40), (40, 40, 220), (210, 210, 210)]
"""Top left, top right, bottom left, bottom right."""


def corners(image):
    """Which of `CORNERS` each corner of a picture shows."""
    w, h = image.size
    at = [(w // 5, h // 5), (4 * w // 5, h // 5), (w // 5, 4 * h // 5), (4 * w // 5, 4 * h // 5)]
    seen = [image.convert("RGB").getpixel(p) for p in at]
    return [min(range(4), key=lambda i: sum(abs(a - b) for a, b in zip(CORNERS[i], s, strict=True))) for s in seen]


@pytest.mark.skipif(LIBART is None, reason="ART_DIR does not name an ART build with libART")
@pytest.mark.parametrize("flips", [(), ("HorizontalFlip",), ("VerticalFlip",), ("HorizontalFlip", "VerticalFlip")])
def test_a_turned_picture_is_what_art_renders_with_the_rotate_under_it(tmp_path, flips):
    source = Image.new("RGB", (240, 160))
    for i, colour in enumerate(CORNERS):
        source.paste(colour, (120 * (i % 2), 80 * (i // 2), 120 * (i % 2) + 120, 80 * (i // 2) + 80))
    path = tmp_path / "scan.png"
    source.save(path)
    backend = LibArtBackend(
        library=LIBART, data_dir=ART_DIR, config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", max_workers=1
    )
    session = RenderSession(backend, tmp_path, PreviewFolder(tmp_path / "previews"))
    session.open(path)
    rendered = {}
    try:
        for rotate in sheet.TURNS:
            coarse = {"Rotate": str(rotate)} | dict.fromkeys(flips, "true")
            edits = [RawEdit(group="Coarse Transformation", key=k, value=v) for k, v in coarse.items()]
            assert sheet.edit_all(session, [EditItem(path=str(path), raw_edits=edits)]) == {}
            look = sheet_ops.contact_sheet(session, [str(path)], thumb_size=240, record=False)
            x, y, w, h = look.images[0].box
            with Image.open(look.path) as grid:
                rendered[rotate] = coarse, grid.crop((x, y, x + w, y + h))
    finally:
        backend.close()
    looks = {rotate: (corners(image), image.size) for rotate, (_, image) in rendered.items()}
    assert len({tuple(seen) for seen, _ in looks.values()}) == 4
    for coarse, image in rendered.values():
        turns = sheet.turned(image, coarse)
        assert {rotate: (corners(turn), turn.size) for rotate, turn in turns.items()} == looks


def test_turns_shows_each_frame_four_times_and_stores_nothing(axi, roll, backend, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(sheet, "compose", lambda cells, *a: seen.extend(cells) or compose(cells, *a))
    sidecar = keyfile.loads(DEFAULT_PROFILE)
    sidecar["Coarse Transformation"] = {"Rotate": "90", "HorizontalFlip": "true", "VerticalFlip": "false"}
    path = roll[1].with_suffix(".tif.arp")
    path.write_text(keyfile.dumps(sidecar))
    before = path.read_text()

    code, out = axi("sheet", *roll[:2], "--turns", "--out", tmp_path / "turns.jpg")

    assert code == 0 and out["warnings"] == []
    assert [c.label for c in seen] == [f"Rotate={r}  {n}" for n in ("01.tif", "02.tif") for r in (0, 90, 180, 270)]
    # Two wide by two high for a single frame, and larger.
    code, one = axi("sheet", roll[0], "--turns")
    assert code == 0 and one["warnings"] == []
    assert one["width"] == 3 * 8 + 2 * 1024 and out["width"] == 5 * 8 + 4 * 600
    with Image.open(tmp_path / "turns.jpg") as image:
        assert image.size == (out["width"], out["height"])
    assert path.read_text() == before
    assert DiskStore(tmp_path / "axi").all() == []
