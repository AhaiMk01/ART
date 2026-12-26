"""One exposure for a roll, measured and seen in three columns: roll_exposure.py."""

import math

import pytest
import roll_exposure
from fake_backend import DEFAULT_PROFILE, FakeArtBackend
from PIL import Image

from art_mcp import keyfile
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession

WHITE = 65535


def green(median, light):
    """What the converted stage reports for a frame: only green counts."""
    return [{"p50": 1.0, "p99": 1.0}, {"p50": median * WHITE, "p99": light * WHITE}, {"p50": 9.0, "p99": 9.0}]


class Backend(FakeArtBackend):
    """The fake, with each frame's own light at the converted stage."""

    light: dict[str, list[dict]] = {}

    def _stage_stats(self, handle, args):
        image = args[args.index("--file") + 1] if "--file" in args else str(handle.image)
        reply = super()._stage_stats(handle, args)
        for channel, own in zip(reply["channels"], self.light[image[-6:]], strict=True):
            channel.update(own)
        return reply


@pytest.fixture
def backend():
    backend = Backend(frame_size=(1200, 800))
    # Own exposures of 2, 3 and 7 EV: the last frame is a night scene.
    backend.light = {
        "01.tif": green(0.18 / 4, 1 / 4),
        "02.tif": green(0.18 / 16, 1 / 4),
        "03.tif": green(0.18 / 512, 1 / 32),
    }
    return backend


@pytest.fixture
def expose(tmp_path, backend, monkeypatch):
    reports = []
    monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "axi"))
    monkeypatch.setattr(roll_exposure, "emit", reports.append)

    def factory(ctx):
        return RenderSession(
            backend, tmp_path, StatePreviews(ctx.home / "previews"),
            store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
        )  # fmt: skip

    return lambda *args: (roll_exposure.main([str(a) for a in args], factory), reports.pop())


def sidecar(image, film="true", target="kodak_portra_endura_v1"):
    profile = keyfile.loads(DEFAULT_PROFILE)
    profile.setdefault("Film Negative", {})["Enabled"] = film
    profile.setdefault("Print Projection", {}).update({"Enabled": "true", "Target": target})
    profile.setdefault("Exposure", {})["Compensation"] = "1.5"
    image.with_name(image.name + ".arp").write_text(keyfile.dumps(profile), encoding="utf-8")


@pytest.fixture
def roll(tmp_path, backend):
    folder = tmp_path / "roll"
    folder.mkdir()
    for name in ("01.tif", "02.tif", "03.tif"):
        Image.new("RGB", (128, 64), (100, 110, 120)).save(folder / name)
        backend.metadata_by_path[str(folder / name)] = {}
        sidecar(folder / name)
    return folder


def contents(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


@pytest.fixture
def rendered(backend, monkeypatch):
    """The exposures the pictures were rendered at, by frame."""
    seen = {}
    plain = roll_exposure.preview_ops.render_preview

    def render(scratch, path, *args, **kwargs):
        with scratch.image(path) as wp:
            seen.setdefault(path[-6:], []).append(float(wp.changes.profile["Exposure"]["Compensation"]))
        return plain(scratch, path, *args, **kwargs)

    monkeypatch.setattr(roll_exposure.preview_ops, "render_preview", render)
    return seen


def test_the_level_is_the_middle_of_the_frames_own_exposures(expose, roll):
    before = contents(roll)
    code, out = expose(roll)
    assert (code, out["failed"]) == (0, [])
    assert out["level"] == 3.0
    assert [(f["name"], f["ev"], f["from_level"]) for f in out["frames"]] == [
        ("01.tif", 2.0, -1.0), ("02.tif", 3.0, 0.0), ("03.tif", 7.0, 4.0),
    ]  # fmt: skip
    assert "sheets" not in out
    assert contents(roll) == before


def test_each_picture_is_a_row_of_darker_level_brighter(expose, roll, rendered, tmp_path):
    before = contents(roll)
    code, out = expose(roll, "--show", "03.tif", "01.tif", "--out", tmp_path / "look")
    assert code == 0
    assert rendered == {"03.tif": [2.5, 3.0, 3.5], "01.tif": [2.5, 3.0, 3.5]}
    assert out["finish"] == ["kodak_portra_endura_v1"]
    assert [p.name for p in (tmp_path / "look").iterdir()] == ["exposure-1.jpg"]
    assert contents(roll) == before


def test_a_given_level_is_the_middle_column_and_nothing_is_measured(expose, roll, rendered, backend, tmp_path):
    code, out = expose(roll, "--level", "3.5", "--show", "02.tif", "--out", tmp_path / "look")
    assert (code, out["level"]) == (0, 3.5)
    assert rendered == {"02.tif": [3.0, 3.5, 4.0]}
    assert "frames" not in out
    assert not backend.calls_for("stage-stats")


def test_rows_are_as_high_as_their_pictures_and_fit_a_viewer():
    size = roll_exposure.PICTURE
    upright, lying = Image.new("RGB", (size // 2, size)), Image.new("RGB", (size, size // 2))
    row = [roll_exposure.Cell("x", upright)] * 3
    full, _ = roll_exposure.stacked(row * roll_exposure.ROWS)
    assert max(full.size) <= roll_exposure.MAX_PREVIEW_SIZE
    mixed, _ = roll_exposure.stacked(row + [roll_exposure.Cell("y", lying)] * 3)
    assert mixed.height < full.height * 2 / 3


def test_a_frame_that_is_not_converted_or_has_no_light_fails_alone(expose, roll, backend):
    sidecar(roll / "01.tif", film="false")
    backend.light["03.tif"] = green(0.0, 0.5)
    code, out = expose(roll)
    assert code == 1
    assert out["level"] == 3.0
    assert [f["name"] for f in out["frames"]] == ["02.tif"]
    assert {f["name"]: f["error"].split(":")[0] for f in out["failed"]} == {
        "01.tif": "Film Negative is off",
        "03.tif": "no light in green at the converted stage",
    }


def test_a_roll_without_a_measured_frame_is_a_failure(expose, roll):
    for image in roll.glob("*.tif"):
        sidecar(image, film="false")
    code, out = expose(roll)
    assert code == 1
    assert "apply the fit first" in str(out)


@pytest.mark.parametrize(
    "args",
    [("--show", "01.tif"), ("--out", "look"), ("--level", "3"), ("--show", "09.tif", "--out", "look"),
     ("--show", "01.tif", "--out", "look", "--level", "nan")],
)  # fmt: skip
def test_bad_calls(expose, roll, args):
    assert expose(roll, *args)[0] == 2


def test_sheets_are_not_written_over(expose, roll, tmp_path):
    args = (roll, "--level", "3", "--show", "01.tif", "--out", tmp_path / "look")
    assert expose(*args)[0] == 0
    code, out = expose(*args)
    assert code == 1
    assert "already" in str(out)


def test_own_exposure_is_between_what_the_median_and_the_lights_ask_for():
    class Stats:
        def model_dump(self):
            return {"channels": green(0.18 / 2, 1 / 8)}

    assert math.isclose(roll_exposure.own_exposure(Stats()), 2.0)
