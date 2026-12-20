import importlib.util
import math
from pathlib import Path

import pytest
from fake_backend import DEFAULT_PROFILE, FakeArtBackend
from PIL import Image

from art_mcp import keyfile
from art_mcp.axi import cli
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession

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
