import importlib.util
import itertools
import json
import math
from pathlib import Path

import numpy as np
import pytest
from fake_backend import DEFAULT_PROFILE, FakeArtBackend
from PIL import Image

from art_mcp import keyfile
from art_mcp.axi import cli
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "film-negative" / "scripts" / "frame_candidates.py"
spec = importlib.util.spec_from_file_location("film_frame_candidates", SCRIPT)
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)

SIZE = (300, 200)
BASE, HOLE, MASK = 150, 235, 4


def negative(box, bounded="base", seed=0, fade_right=0, blank=False):
    """A scan of one frame: the picture in ``box`` (left, top, right, bottom, inclusive) on film base with
    sprocket holes along the top and bottom, or inside an opaque holder mask."""
    width, height = SIZE
    rng = np.random.default_rng(seed)
    a = np.full((height, width), BASE if bounded == "base" else MASK, np.uint8)
    left, top, right, bottom = box
    if not blank:
        low, high = (40, 120) if bounded == "base" else (60, 200)
        picture = rng.integers(low, high, (bottom - top + 1, right - left + 1)).astype(float)
        if fade_right:
            ramp = np.linspace(0, 1, fade_right)
            picture[:, -fade_right:] = picture[:, -fade_right:] * (1 - ramp) + BASE * ramp
        a[top : bottom + 1, left : right + 1] = picture.astype(np.uint8)
    if bounded == "base":
        for x in range(4, width - 10, 24):
            a[0:6, x : x + 10] = HOLE
            a[height - 6 : height, x : x + 10] = HOLE
    return Image.fromarray(np.stack([a, a, a], axis=-1), "RGB")


def boxes(lefts, top=14, width=250, height=170):
    return [(left, top, left + width - 1, top + height - 1) for left in lefts]


def close(found, box):
    return found is not None and all(abs(a - b) <= 1 for a, b in zip(found, box, strict=True))


def test_base_bounded_roll_gives_boxes_and_base_squares_outside_them():
    truth = boxes([20, 26, 31, 24, 28])
    roll, frames = fc.analyse([negative(box, seed=i) for i, box in enumerate(truth)])
    assert roll["rows"]["bounded_by"] == roll["columns"]["bounded_by"] == "base"
    assert abs(roll["columns"]["base_spacing"]["median"] - 250) <= 1
    for box, frame in zip(truth, frames, strict=True):
        assert close(frame["box"], box)
        assert frame["from_roll"] == []
        assert {side for side, *_ in frame["squares"]} == {"top", "bottom", "left", "right"}
        pixels = np.asarray(negative(box, seed=truth.index(box)))[:, :, 0]
        for _, x, y, size in frame["squares"]:
            assert (pixels[y : y + size, x : x + size] == BASE).all()


def test_an_edge_the_frame_does_not_show_is_placed_from_the_roll():
    truth = boxes([20, 26, 31, 24, 28])
    images = [negative(box, seed=i) for i, box in enumerate(truth)]
    images[2] = negative(truth[2], seed=2, fade_right=60)
    _, frames = fc.analyse(images)
    assert close(frames[2]["box"], truth[2])
    assert frames[2]["from_roll"] == ["right"]
    assert "right" not in {side for side, *_ in frames[2]["squares"]}
    assert all(frame["from_roll"] == [] for i, frame in enumerate(frames) if i != 2)


def test_scene_edge_stronger_than_a_frame_edge_does_not_move_the_box():
    truth = boxes([20, 26, 31, 24, 28])
    images = [negative(box, seed=i) for i, box in enumerate(truth)]
    left, top, right, bottom = truth[1]
    a = np.asarray(images[1]).copy()
    a[top : bottom + 1, left + 150 : right + 1] = 148  # nearly as thin as the base: a weak right edge
    a[top : bottom + 1, left + 100 : left + 150] = 20  # and a strong edge inside the picture
    images[1] = Image.fromarray(a, "RGB")
    _, frames = fc.analyse(images)
    assert close(frames[1]["box"], truth[1])
    assert "right" in frames[1]["own"]


def far_framed(left, seed, top=70, width=180, height=100):
    """A frame shot from further away: the picture, thin against its base, with its neighbours on the
    strip, a row of holes in the rebate above and below it, and above that bare light at the film's
    edge and the holder. Returns the scan and the picture's box."""
    frame_width, frame_height = SIZE
    rng = np.random.default_rng(seed)
    a = np.full((frame_height, frame_width), BASE, np.uint8)
    a[0:10] = MASK
    a[10:14] = 250
    a[14:18] = MASK
    for rows in (slice(30, 44), slice(frame_height - 16, frame_height - 4)):
        for x in range(4, frame_width - 10, 24):
            a[rows, x : x + 10] = HOLE
    box = (left, top, left + width - 1, top + height - 1)
    for start, stop in ((0, left - 14), (left, left + width), (left + width + 14, frame_width)):
        if stop > start:
            a[top : top + height, start:stop] = rng.integers(110, 140, (height, stop - start))
    return Image.fromarray(np.stack([a, a, a], axis=-1), "RGB"), box


def test_holder_edge_stronger_than_the_picture_edge_is_not_the_picture():
    scans = [far_framed(left, seed) for seed, left in enumerate([52, 58, 63, 55, 60])]
    roll, frames = fc.analyse([image for image, _ in scans])
    assert roll["rows"]["bounded_by"] == roll["columns"]["bounded_by"] == "base"
    assert abs(roll["rows"]["base_spacing"]["median"] - 100) <= 1
    for (_, box), frame in zip(scans, frames, strict=True):
        assert close(frame["box"], box)
        assert frame["from_roll"] == []


def test_base_strip_ends_at_the_holes_and_at_the_neighbouring_picture():
    scans = [far_framed(left, seed) for seed, left in enumerate([52, 58, 63, 55, 60])]
    _, frames = fc.analyse([image for image, _ in scans])
    for (image, _), frame in zip(scans, frames, strict=True):
        assert {side for side, *_ in frame["squares"]} == {"top", "bottom", "left", "right"}
        pixels = np.asarray(image)[:, :, 0]
        for _, x, y, size in frame["squares"]:
            assert (pixels[y : y + size, x : x + size] == BASE).all()


def test_print_over_part_of_the_rebate_does_not_end_the_base_strip():
    scans = [far_framed(left, seed) for seed, left in enumerate([52, 58, 63, 55, 60])]
    images = []
    for image, (left, top, _, _) in scans:
        a = np.asarray(image).copy()
        for i, row in enumerate(range(top - 1, top - 9, -1)):  # edge print just above the picture
            a[row, left + 10 : left + 60 + 4 * i] = 100 - 5 * i
        images.append(Image.fromarray(a, "RGB"))
    _, frames = fc.analyse(images)
    for image, frame in zip(images, frames, strict=True):
        _, x, y, size = next(square for square in frame["squares"] if square[0] == "top")
        assert size > 8  # the strip goes on past the print, to the holes
        assert (np.asarray(image)[y : y + size, x : x + size, 0] == BASE).all()  # and the square lies beside it


def test_mask_bounded_roll_gives_boxes_and_no_base():
    truth = boxes([20, 22, 21, 20, 23])
    roll, frames = fc.analyse([negative(box, bounded="mask", seed=i) for i, box in enumerate(truth)])
    assert roll["rows"]["bounded_by"] == roll["columns"]["bounded_by"] == "mask"
    for box, frame in zip(truth, frames, strict=True):
        assert close(frame["box"], box)
        assert frame["squares"] == []


def test_frame_turned_a_quarter_is_read_with_the_rest_and_reported_as_it_lies():
    truth = boxes([20, 26, 31, 24, 28])
    images = [negative(box, seed=i) for i, box in enumerate(truth)]
    images[3] = images[3].transpose(Image.Transpose.TRANSPOSE)
    _, frames = fc.analyse(images)
    left, top, right, bottom = truth[3]
    assert close(frames[3]["box"], (top, left, bottom, right))
    assert {side for side, *_ in frames[3]["squares"]} == {"top", "bottom", "left", "right"}
    pixels = np.asarray(images[3])[:, :, 0]
    for _, x, y, size in frames[3]["squares"]:
        assert (pixels[y : y + size, x : x + size] == BASE).all()
    assert all(close(frame["box"], box) for i, (frame, box) in enumerate(zip(frames, truth, strict=True)) if i != 3)


def test_frame_with_edges_on_one_axis_only_gets_no_box():
    truth = boxes([20, 26, 31, 24, 28])
    images = [negative(box, seed=i) for i, box in enumerate(truth)]
    a = np.full((SIZE[1], SIZE[0]), BASE, np.uint8)
    a[:, 40:260] = 80  # a band from the top of the scan to the bottom: no top or bottom edge
    images.append(Image.fromarray(np.stack([a, a, a], axis=-1), "RGB"))
    _, frames = fc.analyse(images)
    assert frames[-1] == {"box": None, "steps": {}, "from_roll": [], "own": {}, "inset": 0, "squares": []}


def test_blank_frame_gets_no_box():
    truth = boxes([20, 26, 31, 24, 28])
    images = [negative(box, seed=i) for i, box in enumerate(truth)]
    images.append(negative(truth[0], blank=True))
    _, frames = fc.analyse(images)
    assert frames[-1]["box"] is None and frames[-1]["squares"] == []
    assert all(frame["box"] is not None for frame in frames[:-1])


def flat_field(holes=None):
    """What a flat field multiplies a frame by, in stops: the light's fall-off, and with ``holes`` the
    blurred print of a row of them along the top edge, as deep as that many lines."""
    width, height = SIZE
    x, y = np.arange(width) / width - 0.5, np.arange(height) / height - 0.5
    stops = 0.8 * x[None, :] ** 2 + 0.8 * y[:, None] ** 2
    if holes:
        print_through = np.zeros((height, width))
        for start in range(4, width - 10, 24):
            print_through[:holes, start : start + 12] = -1
        kernel = np.ones(5) / 5
        blurred = np.apply_along_axis(np.convolve, 1, print_through, kernel, mode="same")
        stops = stops + blurred
    return stops


def through(image, stops):
    """``image`` with its light multiplied by ``stops``."""
    light = fc.linear(np.asarray(image)) * 2.0 ** (stops[..., None] - 0.4)
    codes = np.where(light <= 0.0031308, light * 12.92, 1.055 * np.maximum(light, 0) ** (1 / 2.4) - 0.055)
    return Image.fromarray(np.clip(np.rint(codes * 255), 0, 255).astype(np.uint8), "RGB")


def test_clean_area_ends_inside_the_holes_of_the_flat():
    frame = negative(boxes([20])[0])
    width, height = SIZE
    corrected = through(frame, flat_field(holes=40))
    plain = through(frame, np.zeros((height, width)))
    # 40 lines are spoiled; the next may be in part.
    assert fc.clean_area(corrected, plain, 5) == (0, 41, width - 1, height - 1)
    turned = [image.transpose(Image.Transpose.ROTATE_90) for image in (corrected, plain)]
    assert fc.clean_area(*turned, 5) == (41, 0, height - 1, width - 1)


def test_a_flat_of_the_bare_light_spoils_nothing():
    frame = negative(boxes([20])[0])
    width, height = SIZE
    plain = through(frame, np.zeros((height, width)))
    assert fc.clean_area(through(frame, flat_field()), plain, 5) == (0, 0, width - 1, height - 1)


def test_a_line_narrower_than_the_flats_blur_is_the_pictures():
    spoiled = np.zeros(100, dtype=bool)
    spoiled[[*range(0, 12), 30, *range(90, 100)]] = True
    assert fc.clean_lines(spoiled, 5) == (13, 88)
    assert fc.clean_lines(np.zeros(100, dtype=bool), 5) == (0, 99)


def test_base_squares_keep_to_the_clean_area():
    scans = [far_framed(left, seed) for seed, left in enumerate([52, 58, 63, 55, 60])]
    images = [image for image, _ in scans]
    images[1] = images[1].transpose(Image.Transpose.TRANSPOSE)
    width, height = SIZE
    # Rows down to 60 are spoiled: part of the strip above the picture, at 70, and of nothing else.
    clean = [(0, 61, width - 1, height - 1)] * len(images)
    clean[1] = (61, 0, height - 1, width - 1)
    clean[2] = (0, 75, width - 1, height - 1)
    _, free = fc.analyse(images)
    _, kept = fc.analyse(images, clean)
    for i, (before, after) in enumerate(zip(free, kept, strict=True)):
        assert after["box"] == before["box"]
        sides = {side: (x, y, size) for side, x, y, size in after["squares"]}
        near = "left" if i == 1 else "top"
        assert (near in sides) == (i != 2)
        for x, y, _ in sides.values():
            assert (x if i == 1 else y) >= clean[i][0 if i == 1 else 1]


@pytest.fixture
def backend():
    return FakeArtBackend(frame_size=(1200, 800))


@pytest.fixture
def axi(tmp_path, monkeypatch, backend):
    reports = []
    monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "axi"))
    monkeypatch.setattr(cli, "emit", reports.append)
    monkeypatch.setattr(fc, "emit", reports.append)

    def factory(ctx):
        return RenderSession(
            backend, tmp_path, StatePreviews(ctx.home / "previews"),
            store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
        )  # fmt: skip

    def run(command, *args):
        """`frames` is the skill script; any other command is art-axi's."""
        argv = [str(a) for a in args]
        code = fc.main(argv, factory) if command == "frames" else cli.run([command, *argv], factory)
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


def shows(monkeypatch, pictures):
    """Each frame's preview is its picture in ``pictures``, by name: with its flat field and, second, without."""

    def scan(scratch, path, *edits, render=fc.scan):
        preview, _ = render(scratch, path, *edits)
        return preview, pictures[Path(path).name][fc.flat_field(False) in edits]

    monkeypatch.setattr(fc, "scan", scan)


def test_run_reports_frame_pixels_and_stores_nothing(axi, roll, backend, tmp_path, monkeypatch):
    truth = boxes([20, 26, 31])
    shows(monkeypatch, {p.name: [negative(box, seed=i)] for i, (p, box) in enumerate(zip(roll, truth, strict=True))})
    folder = roll[0].parent
    profile = keyfile.loads(DEFAULT_PROFILE)
    profile.setdefault("Crop", {}).update({"Enabled": "true", "X": "100", "Y": "100", "W": "600", "H": "400"})
    # A finished frame: its brightness and print are not the scan's either.
    profile["Exposure"]["Compensation"] = "2"
    profile["Print Projection"]["Enabled"] = "true"
    stored = keyfile.dumps(profile)
    sidecar = roll[1].with_suffix(".tif.arp")
    sidecar.write_text(stored)
    assert axi("open", roll[2])[0] == 0
    state = DiskStore(tmp_path / "axi")
    before = state.get(roll[2]).changes.profile
    listing = sorted(p.name for p in folder.iterdir())

    out_file = tmp_path / "work" / "frames.jpg"
    kept = tmp_path / "work" / "frames.json"
    backend.reset_calls()
    code, out = axi("frames", folder, "--thumb", "200", "--out", out_file, "--json", kept)

    assert code == 0 and out["failed"] == []
    assert [f["name"] for f in out["frames"]] == ["01.tif", "02.tif", "03.tif"]
    # A preview pixel is 1200 / 1024 pixels of the whole frame: the crop is off in the copies.
    scale = 1200 / 1024
    for frame, box in zip(out["frames"], truth, strict=True):
        x, y, w, h = (int(v) for v in frame["crop"].split(","))
        assert abs(x - box[0] * scale) <= 2 * scale and abs(y - box[1] * scale) <= 2 * scale
        assert abs(w - 249 * scale) <= 3 * scale and abs(h - 169 * scale) <= 3 * scale
        assert frame["inset"] >= 2
    read = list(backend.preview_profiles.values())
    assert len(read) == 3
    for copy in read:
        assert copy["Crop"]["Enabled"] == "false" and copy["Film Negative"]["Enabled"] == "false"
        assert copy["Exposure"]["Compensation"] == "0" and copy["Print Projection"]["Enabled"] == "false"
    assert {row["side"] for row in out["base"]} == {"top", "bottom", "left", "right"}
    for row in out["base"]:
        x, y, size = (int(v) for v in row["spot"].split(","))
        assert 0 <= x < 1200 and 0 <= y < 800 and size >= 2
        assert row["avg_g"] is not None and row["d_vs_frame_mD_g"] is not None
    stored_frames = json.loads(kept.read_text(encoding="utf-8"))["frames"]
    assert [",".join(map(str, f["crop"])) for f in stored_frames.values()] == [f["crop"] for f in out["frames"]]
    assert sum(len(f["base"]) for f in stored_frames.values()) == len(out["base"])
    assert axi("frames", folder, "--json", kept)[1]["code"] == "exists"
    with Image.open(out_file) as image:
        assert image.width > 200
    assert state.get(roll[2]).changes.profile == before
    assert [wp.image for wp in state.all()] == [roll[2].resolve()]
    assert sidecar.read_text() == stored
    assert sorted(p.name for p in folder.iterdir()) == listing


def test_a_frame_with_a_flat_field_says_where_it_is_clean(axi, roll, backend, monkeypatch):
    width, height = SIZE
    truth = boxes([20, 26, 31], top=30, height=150)
    plain = [through(negative(box, seed=i), np.zeros((height, width))) for i, box in enumerate(truth)]
    printed = [through(image, flat_field(holes=20)) for image in plain]
    # 02 has no flat field, and is rendered once.
    profile = keyfile.loads(DEFAULT_PROFILE)
    profile.setdefault("RAW", {}).update(
        {"FlatFieldEnabled": "true", "FlatFieldFile": "file:///flat.raw", "FlatFieldBlurRadius": "6"}
    )
    for path in (roll[0], roll[2]):
        path.with_suffix(".tif.arp").write_text(keyfile.dumps(profile))
    shows(monkeypatch, {"01.tif": [printed[0], plain[0]], "02.tif": [plain[1]], "03.tif": [printed[2], plain[2]]})
    monkeypatch.setattr(fc, "flat_blur", lambda s, p, blur=fc.flat_blur: blur(s, p) and 5 * 1200 / 1024)

    code, out = axi("frames", *roll, "--thumb", "100")

    assert code == 0
    assert sorted(p["RAW"]["FlatFieldEnabled"] for p in backend.preview_profiles.values() if "RAW" in p) == [
        "false", "false", "true", "true",
    ]  # fmt: skip
    assert out["frames"][1]["clean"] is None
    for frame in (out["frames"][0], out["frames"][2]):
        x, y, w, h = (int(v) for v in frame["clean"].split(","))
        assert (x, y) == (0, math.ceil(21 * 1200 / 1024)) and y + h <= 800 and x + w <= 1200


def test_a_frame_is_read_in_one_go(axi, roll, backend, monkeypatch):
    # One image is open at a time here, so going back to a frame opens it again.
    backend.max_workers = 1
    profile = keyfile.loads(DEFAULT_PROFILE)
    profile.setdefault("RAW", {}).update({"FlatFieldEnabled": "true", "FlatFieldFile": "file:///flat.raw"})
    pictures = {}
    for i, (path, box) in enumerate(zip(roll, boxes([20, 26, 31]), strict=True)):
        path.with_suffix(".tif.arp").write_text(keyfile.dumps(profile))
        pictures[path.name] = [negative(box, seed=i)] * 2
    shows(monkeypatch, pictures)

    code, out = axi("frames", *roll, roll[0], "--thumb", "100")

    assert code == 0 and {row["name"] for row in out["base"]} == set(pictures)
    opened = [Path(image).name for image, *_ in backend.calls_for("open")]
    # Once to read it, and once for its base squares, which the whole roll decides.
    assert [name for name, _ in itertools.groupby(opened)] == [*pictures, *pictures]


def test_an_art_without_print_projection_is_read_all_the_same(axi, roll, backend):
    profile = keyfile.loads(DEFAULT_PROFILE)
    del profile["Print Projection"]
    backend.default_profile = keyfile.dumps(profile)
    backend.print_projection_protocol = None

    code, out = axi("frames", *roll, "--thumb", "100")

    assert code == 0 and out["failed"] == []
    assert len(backend.preview_profiles) == 3


def test_frames_without_edges_come_back_without_candidates(axi, roll):
    code, out = axi("frames", *roll, "--thumb", "100")
    assert code == 0
    assert [f["crop"] for f in out["frames"]] == [None, None, None]
    assert out["base"] == []
    assert out["roll"]["rows"]["bounded_by"] is None


def test_a_frame_that_cannot_be_read_is_reported_and_left_out(axi, roll):
    code, out = axi("frames", *roll, roll[0].parent / "09.tif", "--thumb", "100")
    assert code == 1
    assert [f["name"] for f in out["frames"]] == ["01.tif", "02.tif", "03.tif"]
    assert [f["name"] for f in out["failed"]] == ["09.tif"]


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--all", "x.tif"),
        ("only.tif.arp",),
        ("x.tif", "--thumb", "8"),
        ("x.tif", "--columns", "0"),
        ("x.tif", "--out", "s.png"),
        ("x.tif", "--json", "s.txt"),
    ],
)
def test_usage_errors(axi, args):
    assert axi("frames", *args)[0] == 2
