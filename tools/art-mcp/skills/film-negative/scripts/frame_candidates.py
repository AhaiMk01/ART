r"""Candidate picture boxes and film-base squares for a roll of single-frame negatives.

Candidates only: nothing is written to a profile, a crop or `--base`. Look at
the overlay sheet and check every box and square before using one.

Each frame is rendered whole and un-inverted from an in-memory copy of its
profile, and read in the log of its luminance. The copy has the crop, the film
conversion and what finishes the positive after it (exposure compensation,
Print Projection) off, so a finished roll reads as it did before the fit; its
orientation stays, so boxes and squares come out in the frame as it is turned
and mirrored now:

- A picture edge is a line across which more than half of the frame steps the
  same way (the median, along the line, of the difference across it). Content
  inside the picture does not do that; sprocket holes cover under half a line.
- The same material lies outside both edges of a picture: film base, or an
  opaque holder mask. So a pair of edges is measured from one level, the one
  both its outsides reach (for base the darker of the two, for a mask the
  brighter), down or up to what lies just inside each edge. The edge of the
  holder, bare light beside the film and a row of holes are steps too, often
  larger ones, but what lies inside them is rebate at the level of the base
  outside the opposite edge: from the shared level they step nothing.
- The roll decides what bounds the picture on each axis: film base (the picture
  is darker than what is outside it) or an opaque holder mask (brighter). Each
  frame names its own pair, the one whose weaker side steps most; the roll's
  kind is the one on whose spacing more frames agree. That spacing is the
  camera gate's, so it is shared by the roll. Give one roll at a time.
- A frame's box is the pair whose two sides together step most among the roll's
  spacings (their quartile range, frames weighted by their own pair's step). An
  edge the frame does not show (a picture as thin as the base there) is placed
  from the other edge by that spacing and listed under `from_roll`. A frame
  with no step on an axis gets no box.
- Base is the thinnest film and a mask the darkest thing in the frame, so
  between a picture's edges no line passes the level outside them. A pair with
  such a line between its edges is passed over; a frame where every pair has
  one (a picture with a line as thin as its base) is placed from all of them.
- Film-base squares come only from sides bounded by base. Base being the
  thinnest film, a line outside the picture reads by its brighter half, and
  the strip of base is the lines that read as the first of them does: it ends
  at holes or bare light (brighter) and at a neighbouring picture or the
  holder (darker). In it the square with the smallest range of values is the
  candidate, which keeps it off print lying over part of the strip. Squares
  are then sampled at the source stage. A holder that masks the rebate gives
  none.
- Where a frame has a flat field, the frame is rendered with and without it: the
  difference is the correction. Light falls off smoothly, so what is left of the
  correction along a line, its fall-off along and across taken away, is nothing;
  film left in the flat's gate (its holes, its edge) leaves its own pattern there
  instead, printed onto every frame. The part inside those lines is `clean`:
  squares come only from it, and a crop made from the file stays in it.

Coordinates are frame pixels, the ones `[Crop]` and `--spot` use.

It runs on art-mcp's own modules and needs numpy (in that project's dev
group), so use that project's environment, from `tools/art-mcp`:

    uv run --no-sync python skills/film-negative/scripts/frame_candidates.py roll/
    uv run --no-sync python skills/film-negative/scripts/frame_candidates.py roll/ \
        --out work/frames.jpg --json work/frames.json

`--json` keeps the candidates in a file for the steps after this one, by frame
name. Correct it after looking at the sheet: change a `crop`, set it to null, or
delete a `base` row. `roll_items.py crop` turns its boxes into edits and
`collect_picks.py --base-from` reads its base:

    {"space": "working",
     "frames": {"01.ARW": {"crop": [x, y, w, h], "inset": 24, "clean": [x, y, w, h], "from_roll": [],
                           "base": [{"side": "left", "x": 120, "y": 2000, "size": 64,
                                     "avg": [r, g, b], "sd": [r, g, b]}, ...]}}}

`clean` is null for a frame without a flat field.

Output is TOON on stdout, as art-axi prints. Exit 0, 1 (failed) or 2 (bad usage).
"""

import argparse
import json
import math
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import numpy as np
from PIL import Image, ImageDraw

from art_mcp import contactsheet
from art_mcp.axi import core
from art_mcp.axi.args import SIDECAR_SUFFIXES
from art_mcp.axi.core import EXIT_FAILED, EXIT_OK, Context, Failure, UsageError, error_output
from art_mcp.axi.measuring import scratch_session
from art_mcp.axi.output import progress, shown
from art_mcp.axi.state import default_home
from art_mcp.render import export_ops, preview_ops, profile_ops, sampling_ops, sheet_ops
from art_mcp.render.errors import RenderError
from art_mcp.render.session import RenderSession
from art_mcp.sampling import MAX_SIZE, MIN_SIZE, SPACES, Spot
from art_mcp.schema import RawEdit

PROG = "frame_candidates.py"
TITLE = (
    "CANDIDATES, unverified: green picture box, magenta the frame's own edge pair, cyan film-base squares, "
    "orange the area the flat field leaves clean"
)
AS_SCANNED = {
    "film_negative": {"enabled": False},
    "crop": {"enabled": False},
    "exposure": {"compensation": 0},
    "print_projection": {"enabled": False},
}
"""What the copies are rendered with: the whole frame as the scan is, without the conversion or the
brightness and print that finish the positive after it."""
PRINT_PROJECTION = "Print Projection"
LUMA = np.array([0.2126, 0.7152, 0.0722])
FLOOR = 1 / 255 / 12.92
"""The linear value of the smallest non-zero 8-bit code: where the log stops."""
SIDES = (("top", "bottom"), ("left", "right"))
KINDS = {"base": -1, "mask": 1}
"""What can bound a picture, and which way it steps into it: base to a darker picture, a mask to a brighter."""
SPACING_REACH = 2
"""How closely two frames' edge spacings can be told apart, in preview lines: an edge is read as the step
between the lines before and after it, so each of a pair's two edges is placed to one line."""
GREY_STEP = 1
"""How far two readings of the same film lie apart in an 8-bit preview: the one code rounding moves a value."""
emit = core.emit


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        usage = " ".join(self.format_usage().split()).removeprefix("usage: ")
        raise UsageError(message, [usage, f"{PROG} --help  (flags)"])


def parser() -> Parser:
    p = Parser(prog=PROG, description=__doc__.split("\n\n")[0], allow_abbrev=False)
    p.add_argument(
        "paths", nargs="*", metavar="PATH",
        help="one roll's images; a folder stands for the images in it; sidecar files (.arp, .bak) are skipped",
    )  # fmt: skip
    p.add_argument("--all", action="store_true", help="every image open in art-axi")
    p.add_argument("--space", choices=SPACES, default="working", help="space the base squares are sampled in")
    p.add_argument("--thumb", type=int, default=sheet_ops.DEFAULT_THUMB_SIZE, metavar="PX", help="long edge per frame")
    p.add_argument("--columns", type=int, metavar="N", help="frames per row")
    p.add_argument("--out", type=Path, metavar="FILE", help="also copy the overlay sheet to this new .jpg")
    p.add_argument("--json", type=Path, metavar="FILE", help="also write the candidates to this new .json")
    p.add_argument("--art-dir", metavar="FOLDER", help="ART's folder (default ART_DIR, PATH, newest install)")
    p.add_argument("--socket", metavar="PATH", help="ART-cli --server socket (default ART_SERVER_SOCKET)")
    p.add_argument("--timeout", type=float, metavar="SECONDS", help="per ART call")
    return p


# ---- reading one frame ----


def linear(codes: np.ndarray) -> np.ndarray:
    """The linear value of sRGB-encoded 8-bit codes."""
    a = np.asarray(codes, dtype=np.float64) / 255
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def log_luminance(image: Image.Image) -> np.ndarray:
    """log2 of the linear luminance of an sRGB-encoded preview."""
    return np.log2(np.maximum(linear(np.asarray(image.convert("RGB"))) @ LUMA, FLOOR))


def edge_profile(lum: np.ndarray, axis: int) -> np.ndarray:
    """Per line across ``axis`` (0: rows, 1: columns), the median along the
    line of the step across it, in stops; positive where it gets brighter."""
    step = lum[2:, :] - lum[:-2, :] if axis == 0 else lum[:, 2:] - lum[:, :-2]
    return np.concatenate([[0.0], np.median(step, axis=1 - axis), [0.0]])


def feet(g: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per line, the lines where its step has ended before it and after it: past the lines that step no
    more than the one before, on the first that steps nothing or before one that steps more."""
    a = np.abs(g)
    ends = []
    for way in (-1, 1):
        end = np.arange(len(a))
        order = range(len(a)) if way < 0 else range(len(a) - 1, -1, -1)
        for line in order:
            beyond = line + way
            if 0 <= beyond < len(a) and 0 < a[line] and a[beyond] <= a[line]:
                end[line] = end[beyond] if a[beyond] > 0 else beyond
        ends.append(end)
    return ends[0], ends[1]


def highest_between(turned: np.ndarray) -> np.ndarray:
    """``table[lo, hi]``: the highest value in lines ``lo..hi``; -inf where ``hi < lo``."""
    table = np.full((len(turned), len(turned)), -np.inf)
    for lo in range(len(turned)):
        table[lo, lo:] = np.maximum.accumulate(turned[lo:])
    return table


class Sides:
    """A frame's lines across one axis as the two sides of an edge pair of ``sign`` (-1: base, the
    picture darker than its outside; 1: mask, brighter), levels turned so that the outside is the higher.

    The same material lies outside both edges, so each side of a pair steps from the level both its
    outsides reach to what lies just inside its edge. And base is the thinnest film, a mask the darkest
    thing in the frame: no line between a picture's edges passes the level outside them. A pair with
    such a line (rebate, holes or bare light between a holder's edge and the picture) is not clear, and
    counts only in a frame where no pair is: a picture with a line as thin as its base."""

    def __init__(self, g: np.ndarray, level: np.ndarray, sign: int) -> None:
        turned = -sign * level
        self.lines = len(g)
        self.before_at, self.after_at = feet(g)
        self.before, self.after = turned[self.before_at], turned[self.after_at]
        self.between = highest_between(turned)

    def best(self, first: np.ndarray, second: np.ndarray, valid: np.ndarray, both: bool) -> tuple[int, ...] | None:
        """Where, in the pairs ``first``, ``second`` (broadcast against each other), the best ``valid``
        one is: the pair whose weaker side steps most when ``both`` sides must show, else the pair whose
        sides together step most. None when no pair steps at all."""
        outside = np.minimum(self.before[first], self.after[second])
        steps = outside - self.after[first], outside - self.before[second]
        score = np.minimum(*steps) if both else steps[0] + steps[1]
        clear = self.between[self.after_at[first], self.before_at[second]] < outside
        for allowed in (clear & valid, valid):
            if allowed.any():
                at = np.unravel_index(int(np.argmax(np.where(allowed, score, -np.inf))), score.shape)
                if score[at] > 0:
                    return tuple(int(i) for i in at)
        return None

    def own_pair(self) -> tuple[int, int, float] | None:
        """The frame's own pair, one edge on each side of its centre, and what its weaker side steps."""
        centre = self.lines // 2
        first, second = np.arange(centre)[:, None], np.arange(centre, self.lines)[None, :]
        at = self.best(first, second, np.ones((centre, self.lines - centre), dtype=bool), both=True)
        if at is None:
            return None
        lo, hi = at[0], centre + at[1]
        outside = min(self.before[lo], self.after[hi])
        return lo, hi, float(outside - max(self.after[lo], self.before[hi]))

    def matched_pair(self, q1: float, q3: float) -> tuple[int, int] | None:
        """The frame's pair among the roll's spacings ``q1..q3``. A side the frame does not show steps
        nothing and is placed by the other."""
        spacing = np.arange(max(1, math.floor(q1)), min(self.lines - 1, math.ceil(q3)) + 1)[:, None]
        first = np.arange(self.lines)[None, :]
        valid = first + spacing < self.lines
        at = self.best(first, np.minimum(first + spacing, self.lines - 1), valid, both=False)
        return None if at is None else (at[1], at[1] + int(spacing[at[0], 0]))


# ---- the roll ----


def weighted_quantiles(values: list[float], weights: list[float], ranks: tuple[float, ...]) -> list[float]:
    order = np.argsort(values)
    v, w = np.asarray(values, float)[order], np.asarray(weights, float)[order]
    at = (np.cumsum(w) - w / 2) / w.sum()
    return [float(v[min(int(np.searchsorted(at, rank)), len(v) - 1)]) for rank in ranks]


def roll_axis(own: dict[str, list[tuple[int, int, float] | None]]) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """What bounds the picture on this axis over the roll ("base" or "mask"), and both kinds' edge
    spacing, from every frame's own pair of each kind.

    The roll's kind is the one more frames agree on: their own pair's spacing
    within ``SPACING_REACH`` of the kind's median spacing. A tie goes to the
    smaller spacing (the pair inside the other)."""
    kinds = {}
    for kind, pairs in own.items():
        found = [(second - first, step) for first, second, step in filter(None, pairs)]
        if not found:
            continue
        spacings = [s for s, _ in found]
        agree = sum(abs(s - float(np.median(spacings))) <= SPACING_REACH for s in spacings)
        q1, median, q3 = weighted_quantiles(spacings, [w for _, w in found], (0.25, 0.5, 0.75))
        kinds[kind] = {"spacing": median, "q1": q1, "q3": q3, "frames": len(found), "agree": agree}
    if not kinds:
        return None, kinds
    return min(kinds, key=lambda k: (-kinds[k]["agree"], kinds[k]["spacing"])), kinds


# ---- film base beside the picture ----


def strip_lines(
    grey: np.ndarray, axis: int, g: np.ndarray, edge: int, way: int, along: tuple[int, int], within: tuple[int, int]
) -> range | None:
    """The lines of film base outside the picture edge ``edge``, going ``way`` (-1 or 1): from where the
    edge's step has ended, for as long as they read as the first of them does and lie ``within`` the lines
    the flat field leaves clean. None when no line is left.

    Base is the thinnest film, so where something denser lies over part of a line (edge print, the
    blur of the picture's edge) the base is the brighter part of it: a line reads by the median of its
    brighter half. Where that leaves the first line's reading by more than ``GREY_STEP`` the line is no
    longer that base: brighter at a row of holes or bare light, darker at a neighbouring picture or
    the holder."""
    crest = edge  # the roll's spacing can put the edge a line inside the crest of its step
    while 0 <= crest + way < len(g) and abs(g[crest + way]) >= abs(g[crest]) > 0:
        crest += way
    start = int(feet(g)[way > 0][crest]) + way
    outward = [line for line in range(start, len(g) - 1 if way > 0 else 0, way) if within[0] <= line <= within[1]]
    if len(outward) < 2:
        return None
    codes = grey[:, along[0] : along[1] + 1] if axis == 0 else grey[along[0] : along[1] + 1, :]
    reads = np.percentile(codes, 75, axis=1 - axis, method="nearest").astype(int)[outward]
    left = np.abs(reads - reads[0]) > GREY_STEP
    last = outward[(int(np.argmax(left)) if left.any() else len(outward)) - 1]
    return range(outward[0], last + 1) if way > 0 else range(last, outward[0] + 1)


def base_square(lum: np.ndarray, axis: int, lines: range, along: tuple[int, int]) -> tuple[int, int, int] | None:
    """The square across the whole strip with the smallest range of values: (x, y, size), preview pixels."""
    size = len(lines)
    best: tuple[float, int] | None = None
    for at in range(along[0], along[1] - size + 2):
        across, beside = slice(lines[0], lines[-1] + 1), slice(at, at + size)
        window = lum[across, beside] if axis == 0 else lum[beside, across]
        spread = float(window.max() - window.min())
        if best is None or spread < best[0]:
            best = (spread, at)
    if best is None:
        return None
    return (best[1], lines[0], size) if axis == 0 else (lines[0], best[1], size)


# ---- what the flat field leaves clean ----


def clean_area(corrected: Image.Image, plain: Image.Image, blur: float) -> tuple[int, int, int, int]:
    """The part of the frame, (left, top, right, bottom) inclusive in preview pixels, where the flat field
    corrects the light alone, from the frame rendered with it and without it.

    A line is spoiled when the correction's quartile range along it, its median along the line and across
    the lines taken away, is more than the ``GREY_STEP`` rounding makes. ART blurs the flat by ``blur``
    (preview pixels), so nothing in the correction is smaller: values are averaged over that length along
    the line, which takes the rounding of the picture under it away, and a run of fewer lines than that is
    the picture's. The line next to a spoiled one can be spoiled in part and is left out too."""
    correction = log_luminance(corrected) - log_luminance(plain)
    codes = np.asarray(plain.convert("L"), dtype=np.float64)
    in_codes = np.log2(linear(codes + 1) / np.maximum(linear(codes), FLOOR))
    length = max(1, round(blur))
    limits = []
    for values, code in ((correction, in_codes), (correction.T, in_codes.T)):
        left = values - np.median(values, axis=1, keepdims=True)
        left = (left - np.median(left, axis=0, keepdims=True)) / code
        count = left.shape[1] // length
        means = left[:, : count * length].reshape(len(left), count, length).mean(axis=2)
        spoiled = np.rint(np.subtract(*np.percentile(means, [75, 25], axis=1))) > GREY_STEP
        limits.append(clean_lines(spoiled, length))
    (top, bottom), (left_at, right_at) = limits
    return left_at, top, right_at, bottom


def clean_lines(spoiled: np.ndarray, shortest: int) -> tuple[int, int]:
    """The first and last line between the spoiled runs of the two halves, at least ``shortest`` long."""
    n = len(spoiled)
    first, last, start = 0, n - 1, None
    for line in range(n + 1):
        if line < n and spoiled[line]:
            start = line if start is None else start
        elif start is not None:
            if line - start >= shortest:
                if start + line <= n:
                    first = max(first, line + 1)
                else:
                    last = min(last, start - 2)
            start = None
    return first, last


# ---- a roll of previews ----


def analyse(
    images: list[Image.Image], clean: list[tuple[int, int, int, int] | None] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The roll's edge kinds and, per frame, its candidates in preview pixels. ``clean`` is each frame's
    `clean_area`, None for one without a flat field."""
    lums = [log_luminance(image) for image in images]
    # A frame turned a quarter (a coarse rotation in its profile) is read lying like the others, so the
    # roll's rows are the same film direction in every frame.
    turned = [lum.shape[0] > lum.shape[1] for lum in lums]
    lums = [lum.T if quarter else lum for lum, quarter in zip(lums, turned, strict=True)]
    greys = [np.asarray(image.convert("L")) for image in images]
    greys = [grey.T if quarter else grey for grey, quarter in zip(greys, turned, strict=True)]
    areas = [area or (0, 0, image.width - 1, image.height - 1)
             for area, image in zip(clean or [None] * len(images), images, strict=True)]  # fmt: skip
    areas = [(a[1], a[0], a[3], a[2]) if quarter else a for a, quarter in zip(areas, turned, strict=True)]
    profiles = [[edge_profile(lum, axis) for lum in lums] for axis in (0, 1)]
    levels = [[np.median(lum, axis=1 - axis) for lum in lums] for axis in (0, 1)]
    roll = {}
    chosen: list[dict[str, Any] | None] = []
    for axis, name in enumerate(("rows", "columns")):
        lines = list(zip(profiles[axis], levels[axis], strict=True))
        own = {kind: [Sides(g, level, sign).own_pair() for g, level in lines] for kind, sign in KINDS.items()}
        kind, kinds = roll_axis(own)
        roll[name] = {
            "bounded_by": kind,
            **{
                f"{k}_spacing": {
                    "median": v["spacing"],
                    "q1": v["q1"],
                    "q3": v["q3"],
                    "frames": v["frames"],
                    "agree": v["agree"],
                }
                for k, v in kinds.items()
            },
        }
        chosen.append(None if kind is None else {"kind": kind, "own": own[kind], **kinds[kind]})
    frames = []
    for index, lum in enumerate(lums):
        frame: dict[str, Any] = {"box": None, "steps": {}, "from_roll": [], "own": {}, "inset": 0, "squares": []}
        pairs = []
        for axis, axis_roll in enumerate(chosen):
            if axis_roll is None:
                pairs.append(None)
                continue
            g, level = profiles[axis][index], levels[axis][index]
            pair = Sides(g, level, KINDS[axis_roll["kind"]]).matched_pair(axis_roll["q1"], axis_roll["q3"])
            pairs.append(pair)
            if pair is None:
                continue
            own = axis_roll["own"][index]
            for side, line, mine in zip(SIDES[axis], pair, (own or (None, None))[:2], strict=True):
                frame["steps"][side] = float(abs(g[line]))
                if g[line] == 0:
                    frame["from_roll"].append(side)
                if mine is not None and mine != line:
                    frame["own"][side] = mine
            before_at, after_at = feet(g)
            frame["inset"] = max(frame["inset"], int(after_at[pair[0]]) - pair[0], pair[1] - int(before_at[pair[1]]))
        if pairs[0] is None or pairs[1] is None:
            frames.append({**frame, "steps": {}, "from_roll": [], "own": {}, "inset": 0})
            continue
        (top, bottom), (left, right) = pairs
        frame["box"] = (left, top, right, bottom)
        for axis, axis_roll in enumerate(chosen):
            if axis_roll is None or axis_roll["kind"] != "base":
                continue
            area = areas[index]
            columns, rows = (area[0], area[2]), (area[1], area[3])
            within, beside = (rows, columns) if axis == 0 else (columns, rows)
            along = (left, right) if axis == 0 else (top, bottom)
            along = max(along[0], beside[0]), min(along[1], beside[1])
            if along[1] < along[0]:
                continue
            for side, edge, way in zip(SIDES[axis], pairs[axis], (-1, 1), strict=True):
                if side in frame["from_roll"]:
                    continue
                lines = strip_lines(greys[index], axis, profiles[axis][index], edge, way, along, within)
                square = lines and base_square(lum, axis, lines, along)
                if square:
                    frame["squares"].append((side, *square))
        frames.append(frame)
    return roll, [turn_back(frame) if quarter else frame for frame, quarter in zip(frames, turned, strict=True)]


TURNED = {"top": "left", "left": "top", "bottom": "right", "right": "bottom"}


def turn_back(frame: dict[str, Any]) -> dict[str, Any]:
    """A frame's candidates, found with its rows and columns exchanged, in its own orientation."""
    box = frame["box"]
    return {
        "box": None if box is None else (box[1], box[0], box[3], box[2]),
        "steps": {TURNED[side]: step for side, step in frame["steps"].items()},
        "from_roll": [TURNED[side] for side in frame["from_roll"]],
        "own": {TURNED[side]: line for side, line in frame["own"].items()},
        "inset": frame["inset"],
        "squares": [(TURNED[side], y, x, size) for side, x, y, size in frame["squares"]],
    }


def draw(image: Image.Image, frame: dict[str, Any], clean: tuple[int, int, int, int] | None = None) -> Image.Image:
    """The preview with its candidates and the lines its clean area ends at drawn on it."""
    marked = image.convert("RGB")
    pen = ImageDraw.Draw(marked)
    width = max(2, round(max(marked.size) / 400))
    if clean is not None:
        for at, end, line in (
            (clean[0], 0, (clean[0], 0, clean[0], image.height)),
            (clean[1], 0, (0, clean[1], image.width, clean[1])),
            (clean[2], image.width - 1, (clean[2], 0, clean[2], image.height)),
            (clean[3], image.height - 1, (0, clean[3], image.width, clean[3])),
        ):
            if at != end:
                pen.line(line, fill=(255, 160, 0), width=width)
    if frame["box"] is None:
        return marked
    left, top, right, bottom = frame["box"]
    for side, line in frame["own"].items():
        ends = (left, line, right, line) if side in SIDES[0] else (line, top, line, bottom)
        pen.line(ends, fill=(255, 0, 255), width=width)
    pen.rectangle(frame["box"], outline=(0, 255, 0), width=width)
    for _, x, y, size in frame["squares"]:
        corners = (x - width, y - width, x + size - 1 + width, y + size - 1 + width)
        pen.rectangle(corners, outline=(0, 255, 255), width=width)
    return marked


# ---- the command ----


def select_paths(ctx: Context, a: argparse.Namespace) -> list[str]:
    if a.all:
        if a.paths:
            raise UsageError("give PATHs or --all, not both")
        paths = [str(wp.image) for wp in ctx.store().all()]
        if not paths:
            raise Failure("no images are open in art-axi", "art-axi open <path>...", "not_open")
        return paths
    paths = []
    for path in a.paths:
        if path.lower().endswith(SIDECAR_SUFFIXES):
            continue
        if Path(path).is_dir():
            paths.extend(item.path for item in export_ops.folder_items(path, None, None))
        else:
            paths.append(path)
    if not paths:
        raise UsageError("no images given", f"{PROG} <image>... | <folder>")
    return list(dict.fromkeys(str(Path(p).resolve()) for p in paths))


def open_copies(session: RenderSession, paths: list[str]) -> RenderSession:
    """A session over in-memory copies of the profiles of those of ``paths`` that are open."""
    is_open = {str(wp.image) for wp in session.store.all()}
    return scratch_session(session, [p for p in paths if p in is_open])


def ensure_open(scratch: RenderSession, path: str) -> None:
    if scratch.store.get(Path(path)) is None:
        scratch.open(Path(path))


def scratch_copy(session: RenderSession, paths: list[str]) -> tuple[RenderSession, dict[str, str]]:
    """A session over in-memory copies of the profiles, and the frames that did not open."""
    scratch, failed = open_copies(session, paths), {}
    for path in paths:
        try:
            ensure_open(scratch, path)
        except RenderError as e:
            failed[path] = str(e)
    return scratch, failed


def as_scanned(scratch: RenderSession, path: str) -> dict[str, Any]:
    """`AS_SCANNED` for one frame: an ART without Print Projection has none to turn off."""
    with scratch.image(path) as wp:
        has_print = PRINT_PROJECTION in wp.changes.profile
    return {tool: values for tool, values in AS_SCANNED.items() if has_print or tool != "print_projection"}


def flat_field(on: bool) -> RawEdit:
    return RawEdit(group="RAW", key="FlatFieldEnabled", value="true" if on else "false")


def flat_blur(scratch: RenderSession, path: str) -> float | None:
    """The radius, in pixels, a frame's flat field is blurred by; None for a frame without one."""
    with scratch.image(path) as wp:
        raw = wp.changes.profile.get("RAW", {})
    chosen = raw.get("FlatFieldFile") or raw.get("FlatFieldAutoSelect") == "true"
    if raw.get("FlatFieldEnabled") != "true" or not chosen:
        return None
    return float(raw.get("FlatFieldBlurRadius") or 0)


def scan(scratch: RenderSession, path: str, *edits: RawEdit) -> tuple[Any, Image.Image]:
    """The whole frame as the scan is, with ``edits`` on its copy: the preview's place and its picture."""
    profile_ops.edit_profile(scratch, path, as_scanned(scratch, path), list(edits) or None)
    preview = preview_ops.render_preview(scratch, path)
    try:
        return preview, load_preview(preview.path)
    finally:
        Path(preview.path).unlink(missing_ok=True)


@dataclass
class Look:
    """What one frame shows by itself."""

    preview: Any
    image: Image.Image
    clean: tuple[int, int, int, int] | None
    clean_error: str | None


def look(scratch: RenderSession, path: str) -> Look | str:
    """One frame, read in one go so that the image is opened once for it; or why it can't be read."""
    try:
        ensure_open(scratch, path)
        blur, bare, clean, clean_error = flat_blur(scratch, path), None, None, None
        if blur is not None:
            try:
                _, bare = scan(scratch, path, flat_field(False))
            except RenderError as e:
                clean_error = str(e)
        preview, image = scan(scratch, path, *([] if blur is None else [flat_field(True)]))
        if blur is not None and bare is not None:
            clean = clean_area(image, bare, blur / (preview.shown["w"] / preview.width))
        return Look(preview, image, clean, clean_error)
    except (RenderError, OSError) as e:
        return str(e)


def load_preview(path: str) -> Image.Image:
    with Image.open(path) as image:
        return image.convert("RGB")


def to_frame(preview: Any) -> Callable[[float, float], tuple[float, float]]:
    """Preview pixels to frame pixels, by the preview's `shown` rectangle."""
    area = preview.shown
    return lambda x, y: (area["x"] + x * area["w"] / preview.width, area["y"] + y * area["h"] / preview.height)


def base_rows(
    scratch: RenderSession, path: str, preview: Any, squares: list[tuple[str, int, int, int]], space: str
) -> tuple[list[dict[str, Any]], str | None]:
    """The frame's base squares as frame-pixel spots, sampled at the source stage."""
    place = to_frame(preview)
    scale = preview.shown["w"] / preview.width
    rows, spots = [], []
    for side, x, y, size in squares:
        side_px = min(MAX_SIZE, math.floor(size * scale))
        if side_px < MIN_SIZE:
            continue
        cx, cy = place(x + size / 2, y + size / 2)
        spots.append(Spot(x=int(cx), y=int(cy), size=side_px))
        rows.append({"name": Path(path).name, "side": side, "spot": f"{int(cx)},{int(cy)},{side_px}"})
    if not spots:
        return rows, None
    try:
        samples = sampling_ops.sample_spots(scratch, path, spots, space=space, stage="source")
    except RenderError as e:
        return rows, str(e)
    for row, values in zip(rows, samples.spots, strict=True):
        row["avg"] = values.avg
        row["sd"] = values.sd
    return rows, None


def flat(row: dict[str, Any]) -> dict[str, Any]:
    """A base square as one table row: its values per channel in columns."""
    out = {"name": row["name"], "side": row["side"], "spot": row["spot"]}
    for key, digits in (("avg", 1), ("sd", 1), ("d_vs_frame_mD", None)):
        values = row.get(key) or [None, None, None]
        for channel, value in zip("rgb", values, strict=True):
            out[f"{key}_{channel}"] = value if value is None else round(value, digits)
    return out


def against_frame(rows: list[dict[str, Any]]) -> None:
    """Each sampled square's density against the median of its own frame's squares, in millidensity per
    channel. Squares of one frame share a capture, so they should agree; frames differ by their exposure."""
    frames: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("avg") and all(v > 0 for v in row["avg"]):
            frames.setdefault(row["name"], []).append(row)
    for squares in frames.values():
        if len(squares) < 2:
            continue
        median = [float(np.median([row["avg"][c] for row in squares])) for c in range(3)]
        for row in squares:
            row["d_vs_frame_mD"] = [round(-1000 * math.log10(row["avg"][c] / median[c])) for c in range(3)]


def by_frame(frames: list[dict[str, Any]], base: list[dict[str, Any]], space: str) -> dict[str, Any]:
    """The candidates as `--json` keeps them."""
    out = {}
    for row in frames:
        squares = []
        for square in base:
            if square["name"] == row["name"]:
                x, y, size = (int(v) for v in square["spot"].split(","))
                values = {key: square[key] for key in ("avg", "sd") if square.get(key)}
                squares.append({"side": square["side"], "x": x, "y": y, "size": size, **values})
        out[row["name"]] = {
            "crop": [int(v) for v in row["crop"].split(",")] if row["crop"] else None,
            "inset": row["inset"],
            "clean": [int(v) for v in row["clean"].split(",")] if row.get("clean") else None,
            "from_roll": row["from_roll"].split(),
            "base": squares,
        }
    return {"space": space, "frames": out}


def new_file(path: Path | None, flag: str, *suffixes: str) -> None:
    if path is None:
        return
    if path.suffix.lower() not in suffixes:
        raise UsageError(f"{flag} must end in {suffixes[0]}")
    if path.exists() or path.is_symlink():
        raise Failure(f"{path} exists", f"choose a new {flag} path", "exists")


def run(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    new_file(a.out, "--out", ".jpg", ".jpeg")
    new_file(a.json, "--json", ".json")
    if not sheet_ops.MIN_THUMB_SIZE <= a.thumb <= sheet_ops.MAX_THUMB_SIZE:
        raise UsageError(f"--thumb must be {sheet_ops.MIN_THUMB_SIZE} to {sheet_ops.MAX_THUMB_SIZE}")
    if a.columns is not None and a.columns < 1:
        raise UsageError("--columns must be 1 or more")
    paths = select_paths(ctx, a)
    try:
        session = ctx.session()
        scratch = open_copies(session, paths)
        looks = profile_ops.run_in_pool(
            scratch, paths, lambda p: look(scratch, p), progress("read") if len(paths) > 1 else None
        )
        failed = {p: seen for p, seen in zip(paths, looks, strict=True) if isinstance(seen, str)}
        read = {p: seen for p, seen in zip(paths, looks, strict=True) if isinstance(seen, Look)}
        if not read:
            raise Failure(f"no frame could be read; the first: {next(iter(failed.values()), '')}", code="render_failed")
        roll, results = analyse([seen.image for seen in read.values()], [seen.clean for seen in read.values()])
        # Where the squares lie is known only now that the whole roll has been read.
        sampled = profile_ops.run_in_pool(
            scratch,
            list(zip(read, results, strict=True)),
            lambda job: base_rows(scratch, job[0], read[job[0]].preview, job[1]["squares"], a.space),
            progress("sample") if len(read) > 1 else None,
        )
        frames, base, cells = [], [], []
        for (path, seen), result, (squares, error) in zip(read.items(), results, sampled, strict=True):
            name, preview = Path(path).name, seen.preview
            row: dict[str, Any] = {"name": name, "crop": None, "weakest_step": None, "inset": None}
            place = to_frame(preview)
            scale = preview.shown["w"] / preview.width
            if result["box"] is not None:
                left, top, right, bottom = result["box"]
                (x0, y0), (x1, y1) = place(left, top), place(right, bottom)
                row["crop"] = f"{round(x0)},{round(y0)},{round(x1 - x0)},{round(y1 - y0)}"
                row["weakest_step"] = round(min(result["steps"].values()), 3)
                row["inset"] = math.ceil((result["inset"] + 1) * scale)
            row["clean"] = None
            if seen.clean is not None:
                left, top, right, bottom = seen.clean
                (x0, y0), (x1, y1) = place(left, top), place(right + 1, bottom + 1)
                x0, y0 = math.ceil(x0), math.ceil(y0)
                row["clean"] = f"{x0},{y0},{max(0, math.floor(x1) - x0)},{max(0, math.floor(y1) - y0)}"
            elif seen.clean_error is not None:
                row["clean_error"] = seen.clean_error
            row["from_roll"] = " ".join(result["from_roll"])
            box_line = dict(zip(("left", "top", "right", "bottom"), result["box"] or (), strict=False))
            row["own_edges_px"] = " ".join(
                f"{side}{round((line - box_line[side]) * scale):+d}" for side, line in result["own"].items()
            )
            frames.append(row)
            if error:
                row["base_error"] = error
            base.extend(squares)
            cells.append(contactsheet.Cell(name, draw(seen.image, result, seen.clean)))
        against_frame(base)
        columns = a.columns or sheet_ops.quick_columns(len(cells), a.thumb)
        sheet, _ = contactsheet.compose(cells, columns, a.thumb, TITLE)
        path = session.previews.new_file("frame-candidates", ".jpg")
        sheet.save(path, "JPEG", quality=90)
    except RenderError as e:
        raise core.failure_from(e, None) from e
    if a.out is not None:
        try:
            a.out.parent.mkdir(parents=True, exist_ok=True)
            with a.out.open("xb") as target, path.open("rb") as source:
                shutil.copyfileobj(source, target)
        except OSError as e:
            raise Failure(f"cannot write {a.out}: {e}", code="render_failed") from e
        path = a.out.resolve()
    if a.json is not None:
        try:
            a.json.parent.mkdir(parents=True, exist_ok=True)
            with a.json.open("x", encoding="utf-8") as target:
                json.dump(by_frame(frames, base, a.space), target, indent=1)
        except OSError as e:
            raise Failure(f"cannot write {a.json}: {e}", code="render_failed") from e
    return {
        "sheet": shown(path),
        **({"json": shown(a.json.resolve())} if a.json is not None else {}),
        "candidates": "unverified: check each box and square on the sheet; nothing was written to a profile",
        "coordinates": "frame pixels, as [Crop] and --spot; crop is x,y,w,h; inset is the widest edge transition; "
        "clean is where the flat field corrects the light alone",
        "roll": roll,
        "frames": frames,
        "base": [flat(row) for row in base],
        "base_space": a.space,
        "failed": [{"name": Path(p).name, "error": error} for p, error in failed.items()],
    }


def main(argv: list[str] | None = None, session_factory: Callable[[Context], Any] | None = None) -> int:
    try:
        a = parser().parse_args(argv)
        ctx = Context(default_home(), a.art_dir, a.timeout, session_factory, socket=a.socket)
        try:
            out = run(ctx, a)
            emit(out)
            return EXIT_FAILED if out["failed"] else EXIT_OK
        finally:
            ctx.close()
    except Failure as e:
        emit(error_output(e))
        return e.exit_code


if __name__ == "__main__":
    sys.exit(main())
