"""A roll fitted by the skill's scripts, converted by the real engine.

The scripts repeat ART's inversion in Python, and their unit tests check them
with the same equations. Only the engine can say that both mean the same
thing, so here it does, on a film made up from the scene and never from the
scripts' equations:

    scene light -> film density -> scan file -> ART samples the scan
    -> pooled_fit.py -> its `edit_profile` payload -> ART converts the scan

A right conversion gives the scene light back: every channel alike on a neutral,
in proportion to the light, at the level the film base sets.

Needs ART_DIR (a build with libART), like the other integration tests.
"""

import importlib.util
import json
import os
from pathlib import Path

import pytest
from mcp.client.client import Client

from art_mcp import artdir
from art_mcp.backend import LibArtBackend
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server

np = pytest.importorskip("numpy")
tifffile = pytest.importorskip("tifffile")

ART_DIR = artdir.find_art_dir(None, os.environ, None) if os.environ.get("ART_DIR") else None
LIBART = artdir.find_libart(ART_DIR) if ART_DIR else None

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(LIBART is None, reason="ART_DIR does not name an ART build with libART"),
]


def script(name):
    path = Path(__file__).parents[1] / f"skills/film-negative/scripts/{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pooled_fit = script("pooled_fit")
calibrate_film = script("calibrate_film")

# The scene: light per patch, in units of the light that first darkens the film.
BASE = "base"
PICKED = {"dark": 6, "mid": 20, "light": 60}
"""Neutrals the fit sees."""
UNSEEN = {"neutral": (35, 35, 35), "warm": (50, 15, 5), "blue": (8, 12, 40)}
"""Patches only the conversion sees."""
PATCHES = {BASE: (1, 1, 1), **{name: (v, v, v) for name, v in PICKED.items()}, **UNSEEN}
LIGHT = {"day.tif": (1, 1, 1), "shade.tif": (0.8, 1, 1.3), "lamp.tif": (1.7, 1, 0.5)}
"""The light on each frame's scene: what the frame's own offset has to take out."""

# The film: 0.6 density per decade of light in green (the negative Cineon assumes), other slopes in red and blue.
GAMMA = 0.6
SLOPE = np.array([0.88, 1.0, 1.12])
BASE_DENSITY = np.array([0.30, 0.45, 0.62])

# Cineon: the base is code 95, the reference white (0.9) code 685, a decade 300 codes.
WHITE = 0.9
BASE_LEVEL = WHITE * 10 ** (-(685 - 95) / 300)
# The Y row of ART's Rec2020 working space (D50, src/engine/iccmatrices.h).
REC2020_Y = np.array([0.2790177, 0.6753402, 0.0456377])

ROUNDING = 5e-4
"""Relative. pooled_fit.py gives the input gain as 0.4888 for 500/1023, which is 3.5e-4 at the brightest patch."""
TOE_KNOTS = 10**0.002 - 1
"""Relative: what reference.md says the soft toe's 14 knots keep to."""

MASK = np.array([[1.10, -0.08, 0.02], [-0.05, 1.12, -0.03], [0.01, -0.10, 1.15]])
"""Its rows do not sum to 1, so a capture exposure moves the channels by different amounts."""

SIZE = 32


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def server(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    backend = LibArtBackend.from_art_dir(ART_DIR)
    try:
        yield build_server(backend, config, PreviewFolder(tmp_path / "previews"))
    finally:
        backend.close()


def write_scan(path, light, capture=1.0, mask=None, flare=0.0, gamma=1.0):
    """The film of a scene under ``light`` as a scan file. No light reached the base, whatever the scene's was."""
    image = np.zeros((SIZE, SIZE * len(PATCHES), 3), np.float32)
    for i, (name, patch) in enumerate(PATCHES.items()):
        exposure = np.array(patch) * (1 if name == BASE else np.array(light))
        density = BASE_DENSITY + SLOPE * GAMMA * np.log10(exposure)
        if mask is not None:  # the scanner sees the dyes mixed; the mask, around 0.7, undoes it
            density = 0.7 + np.linalg.inv(mask) @ (density - 0.7)
        image[:, i * SIZE : (i + 1) * SIZE] = (capture * 10**-density + flare) ** (1 / gamma)
    tifffile.imwrite(path, image, photometric="rgb")


async def call(client, tool, **args):
    result = await client.call_tool(tool, args)
    assert not result.is_error, result.content
    return result.structured_content


async def open_scan(client, path):
    """Open a scan without a profile the way SKILL.md says to."""
    recipe = {
        "Color Management": {"InputProfile": "(none)", "WorkingProfile": "Rec2020"},
        "White Balance": {"Enabled": "true", "Setting": "CustomMult", "Multipliers": "1;1;1"},
        "Film Negative": {"ColorSpace": "0"},
    }
    raw_edits = [dict(group=g, key=k, value=v) for g, keys in recipe.items() for k, v in keys.items()]
    await call(client, "open_image", path=str(path))
    await call(client, "edit_profile", path=str(path), raw_edits=raw_edits)


async def sampled(client, path, stage, space="working"):
    spots = [{"x": i * SIZE + SIZE // 2, "y": SIZE // 2} for i in range(len(PATCHES))]
    got = await call(client, "sample_spots", path=str(path), spots=spots, size=8, stage=stage, space=space)
    return dict(zip(PATCHES, got["spots"], strict=True))


async def converted(client, path):
    return {name: np.array(s["avg"]) / 65535 for name, s in (await sampled(client, path, "converted")).items()}


def recovered(patch, light, black):
    """The light a patch comes back as, by reference.md, "Exposure recovery"."""
    patch, light = np.array(patch, float), np.array(light, float)
    if black == "open_linear":
        return BASE_LEVEL * patch
    if black == "luminance_black":  # the base level taken off the luminance, the hue kept
        return BASE_LEVEL / (1 - BASE_LEVEL / WHITE) * patch * max(1 - 1 / (REC2020_Y @ patch), 0)
    p = pooled_fit.SOFT_TOE_DEFAULT_P  # soft toe: each channel runs into its own base, seen without the scene's light
    return BASE_LEVEL * (patch**p - light**-p) ** (1 / p)


CASES = {
    "base-anchor": {},
    "open-linear": dict(args=["--black-mode", "open_linear"], black="open_linear"),
    "soft-toe": dict(args=["--soft-toe"], black="soft_toe", tolerance=TOE_KNOTS),
    "underexposed-scan": dict(scan=dict(capture=0.15)),
    "uneven-capture": dict(captures={"day.tif": 1, "shade.tif": 0.5, "lamp.tif": 2}),
    "flare": dict(scan=dict(flare=0.003), args=["--flare", ",".join([str(0.003 * 65535)] * 3)]),
    "gamma-scan": dict(scan=dict(gamma=2.2), args=["--input-gamma", "2.2"]),
    "mask": dict(
        scan=dict(mask=MASK),
        captures={"day.tif": 1, "shade.tif": 0.5, "lamp.tif": 2},
        args=[
            "--matrix=" + ",".join(str(v) for v in MASK.ravel()),
            "--basis",
            '{"v":1,"color_space":"input","profile":"(none)","input_gamma":"1","source":"Unknown"}',
        ],
    ),
}


@pytest.mark.parametrize("case", CASES)
async def test_a_fitted_roll_gives_the_scene_light_back(server, tmp_path, case):
    case = CASES[case]
    black = case.get("black", "luminance_black")
    captures = case.get("captures", dict.fromkeys(LIGHT, 1))
    async with Client(server) as client:
        frames, base = {}, {}
        for frame, light in LIGHT.items():
            path = tmp_path / frame
            write_scan(path, light, **{"capture": captures[frame], **case.get("scan", {})})
            await open_scan(client, path)
            source = await sampled(client, path, "source", "input")
            base[frame] = source[BASE]["avg"]
            squares = [
                dict(material=name, object_id=name, basis="material", avg=source[name]["avg"], sd=source[name]["sd"])
                for name in PICKED
            ]
            # one light a frame, so that no frame's offset is drawn toward another's
            frames[frame] = dict(light=frame, s=captures[frame], squares=squares)

        picks, report = tmp_path / "picks.json", tmp_path / "fit.json"
        picks.write_text(json.dumps(dict(frames=frames)))
        anchor = ["--base", ",".join(str(v) for v in base["shade.tif"]), "--base-frame", "shade.tif"]
        pooled_fit.main([str(picks), *anchor, *case.get("args", []), "--json", str(report)])
        fit = json.loads(report.read_text())

        for frame, light in LIGHT.items():
            path = tmp_path / frame
            await call(client, "edit_profile", path=str(path), **fit["frames"][frame]["edit_profile"])
            got = await converted(client, path)
            for name, patch in PATCHES.items():
                if name != BASE:
                    want = recovered(patch, light, black)
                    assert got[name] == pytest.approx(want, rel=case.get("tolerance", ROUNDING)), (frame, name)
            # What the script tells about the base before anything is rendered is what the engine makes of it.
            told = fit["frames"][frame]["diagnostics"]["base_anchor_check"]["predicted_e_scene"]
            assert got[BASE] == pytest.approx(told, rel=ROUNDING, abs=ROUNDING * BASE_LEVEL), frame


@pytest.mark.parametrize("black_mode", calibrate_film.BLACK_MODES)
async def test_the_calibration_model_is_the_engines(server, tmp_path, black_mode):
    """calibrate_film.py fits its curves and matrices through its own copy of the inversion."""
    path = tmp_path / "chart.tif"
    write_scan(path, LIGHT["shade.tif"])
    curves = {
        "hd_curve_r": [[0.2, -2.1], [0.6, -1.5], [1.1, -0.6], [2.0, 0.5]],
        "hd_curve_g": [[0.3, -2.0], [0.8, -1.3], [1.3, -0.5], [2.1, 0.6]],
        "hd_curve_b": [[0.4, -2.2], [1.0, -1.2], [1.6, -0.4], [2.4, 0.4]],
    }
    colour = [[1.08, -0.06, -0.02], [-0.03, 1.07, -0.04], [-0.02, 0.05, 0.97]]
    async with Client(server) as client:
        await open_scan(client, path)
        source = await sampled(client, path, "source", "input")
        film = {
            "enabled": True,
            "black_mode": black_mode,
            "matrix_preset": "custom",
            "matrix": [float(v) for v in MASK.ravel()],
            "matrix_basis": '{"v":1,"color_space":"input","profile":"(none)","input_gamma":"1","source":"Unknown"}',
            "color_matrix": [v for row in colour for v in row],
            **curves,
        }
        await call(client, "edit_profile", path=str(path), adjustments={"film_negative": film})
        got = await converted(client, path)
    want = calibrate_film.apply_film_model(
        np.array([source[name]["avg"] for name in PATCHES]) / 65535,
        MASK,
        [np.array(points)[:, 0] for points in curves.values()],
        [np.array(points)[:, 1] for points in curves.values()],
        np.array(colour),
        black_mode=black_mode,
    )
    np.testing.assert_allclose(np.array(list(got.values())), want, rtol=1e-5, atol=1e-8)
