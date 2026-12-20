"""Candidate picture boxes and film-base squares for a roll of single-frame negatives.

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
- The roll decides what bounds the picture on each axis: film base (the picture
  is darker than what is outside it) or an opaque holder mask (brighter). It is
  the kind on whose edge spacing more frames agree; that spacing is the camera
  gate's, so it is shared by the roll. Give one roll at a time.
- A frame's box is the edge pair with the largest summed step among the roll's
  spacings (their quartile range, frames weighted by their edge steps). An edge
  the frame does not show (a picture as
  thin as the base there) is placed from the other edge by that spacing and
  listed under `from_roll`. A frame with no step on an axis gets no box.
- Film-base squares come only from sides bounded by base: the strip between
  the picture edge and the next step outside it (holes, a neighbouring frame),
  and in it the square with the smallest range of values. They are then
  sampled at the source stage. A holder that masks the rebate gives none.

Coordinates are frame pixels, the ones `[Crop]` and `--spot` use.

It runs on art-mcp's own modules and needs numpy (in that project's dev
group), so use that project's environment, from `tools/art-mcp`:

    uv run python skills/film-negative/scripts/frame_candidates.py roll/
    uv run python skills/film-negative/scripts/frame_candidates.py roll/ --out work/frames.jpg

Output is TOON on stdout, as art-axi prints. Exit 0, 1 (failed) or 2 (bad usage).
"""

import argparse
import math
import shutil
import sys
from collections.abc import Callable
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
from art_mcp.schema import EditItem

PROG = "frame_candidates.py"
TITLE = "CANDIDATES, unverified: green picture box, magenta the frame's own strongest edges, cyan film-base squares"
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
SPACING_REACH = 2
"""How closely two frames' edge spacings can be told apart, in preview lines: an edge is read as the step
between the lines before and after it, so each of a pair's two edges is placed to one line."""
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
    p.add_argument("--art-dir", metavar="FOLDER", help="ART's folder (default ART_DIR, PATH, newest install)")
    p.add_argument("--socket", metavar="PATH", help="ART-cli --server socket (default ART_SERVER_SOCKET)")
    p.add_argument("--timeout", type=float, metavar="SECONDS", help="per ART call")
    return p


# ---- reading one frame ----


def log_luminance(image: Image.Image) -> np.ndarray:
    """log2 of the linear luminance of an sRGB-encoded preview."""
    a = np.asarray(image.convert("RGB"), dtype=np.float64) / 255
    linear = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    return np.log2(np.maximum(linear @ LUMA, FLOOR))


def edge_profile(lum: np.ndarray, axis: int) -> np.ndarray:
    """Per line across ``axis`` (0: rows, 1: columns), the median along the
    line of the step across it, in stops; positive where it gets brighter."""
    step = lum[2:, :] - lum[:-2, :] if axis == 0 else lum[:, 2:] - lum[:, :-2]
    return np.concatenate([[0.0], np.median(step, axis=1 - axis), [0.0]])


def strongest(g: np.ndarray, lo: int, hi: int, sign: int) -> int | None:
    """The line in ``lo..hi-1`` with the largest step of ``sign``, if any."""
    part = np.maximum(sign * g[lo:hi], 0)
    return lo + int(np.argmax(part)) if part.size and part.max() > 0 else None


def own_pair(g: np.ndarray, sign: int) -> tuple[int, int] | None:
    """The frame's strongest edge on each side of its centre: ``sign`` first, then the opposite."""
    centre = len(g) // 2
    first, second = strongest(g, 0, centre, sign), strongest(g, centre, len(g), -sign)
    return None if first is None or second is None else (first, second)


def foot(g: np.ndarray, line: int, way: int) -> int:
    """Where the step at ``line`` ends going ``way`` (-1 or 1): the first line that is no weaker than the one before."""
    a = np.abs(g)
    while 0 <= line + way < len(a) and a[line + way] < a[line]:
        line += way
    return line


# ---- the roll ----


def weighted_quantiles(values: list[float], weights: list[float], ranks: tuple[float, ...]) -> list[float]:
    order = np.argsort(values)
    v, w = np.asarray(values, float)[order], np.asarray(weights, float)[order]
    at = (np.cumsum(w) - w / 2) / w.sum()
    return [float(v[min(int(np.searchsorted(at, rank)), len(v) - 1)]) for rank in ranks]


def roll_axis(profiles: list[np.ndarray]) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """What bounds the picture on this axis over the roll ("base" or "mask"), and both kinds' edge spacing.

    The roll's kind is the one more frames agree on: their own pair's spacing
    within ``SPACING_REACH`` of the kind's median spacing. A tie goes to the
    smaller spacing (the pair inside the other)."""
    kinds = {}
    for sign, kind in ((-1, "base"), (1, "mask")):
        found = []
        for g in profiles:
            pair = own_pair(g, sign)
            if pair is not None:
                found.append((pair[1] - pair[0], min(abs(g[pair[0]]), abs(g[pair[1]]))))
        if not found:
            continue
        spacings = [s for s, _ in found]
        agree = sum(abs(s - float(np.median(spacings))) <= SPACING_REACH for s in spacings)
        q1, median, q3 = weighted_quantiles(spacings, [w for _, w in found], (0.25, 0.5, 0.75))
        kinds[kind] = {"sign": sign, "spacing": median, "q1": q1, "q3": q3, "frames": len(found), "agree": agree}
    if not kinds:
        return None, kinds
    return min(kinds, key=lambda k: (-kinds[k]["agree"], kinds[k]["spacing"])), kinds


def matched_pair(g: np.ndarray, sign: int, q1: float, q3: float) -> tuple[int, int] | None:
    """The edge pair with the largest summed step among the roll's spacings."""
    first, second = np.maximum(sign * g, 0), np.maximum(-sign * g, 0)
    best: tuple[float, int, int] | None = None
    for spacing in range(math.floor(q1), math.ceil(q3) + 1):
        if not 0 < spacing < len(g):
            continue
        score = first[: len(g) - spacing] + second[spacing:]
        at = int(np.argmax(score))
        if score[at] > 0 and (best is None or score[at] > best[0]):
            best = (float(score[at]), at, at + spacing)
    return None if best is None else (best[1], best[2])


# ---- film base beside the picture ----


def strip_lines(lum: np.ndarray, axis: int, g: np.ndarray, edge: int, way: int, along: tuple[int, int]) -> range | None:
    """The lines of uniform film outside the picture edge ``edge``, going ``way``: from where the edge's
    step ends to where the next step begins, in the median or the maximum along the line (the maximum
    sees sprocket holes, which the median does not). None when no line is left."""
    part = lum[:, along[0] : along[1] + 1] if axis == 0 else lum[along[0] : along[1] + 1, :]
    count = part.shape[axis]
    start = foot(g, edge, way) + way
    lines = range(start, count - 1) if way > 0 else range(start, 0, -1)
    if len(lines) < 2:
        return None
    end = lines[-1]
    for profile in (np.median(part, axis=1 - axis), part.max(axis=1 - axis)):
        step = np.zeros(count)
        step[1:-1] = profile[2:] - profile[:-2]
        size = np.abs(step[list(lines)])
        if size.max() == 0:
            continue
        limit = foot(step, lines[int(np.argmax(size))], -way) - way
        end = min(end, limit) if way > 0 else max(end, limit)
    kept = range(start, end + 1) if way > 0 else range(end, start + 1)
    return kept if len(kept) >= 1 else None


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


# ---- a roll of previews ----


def analyse(images: list[Image.Image]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The roll's edge kinds and, per frame, its candidates in preview pixels."""
    lums = [log_luminance(image) for image in images]
    # A frame turned a quarter (a coarse rotation in its profile) is read lying like the others, so the
    # roll's rows are the same film direction in every frame.
    turned = [lum.shape[0] > lum.shape[1] for lum in lums]
    lums = [lum.T if quarter else lum for lum, quarter in zip(lums, turned, strict=True)]
    profiles = [[edge_profile(lum, axis) for lum in lums] for axis in (0, 1)]
    roll = {}
    chosen: list[dict[str, Any] | None] = []
    for axis, name in enumerate(("rows", "columns")):
        kind, kinds = roll_axis(profiles[axis])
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
        chosen.append(None if kind is None else {"kind": kind, **kinds[kind]})
    frames = []
    for index, lum in enumerate(lums):
        frame: dict[str, Any] = {"box": None, "steps": {}, "from_roll": [], "own": {}, "inset": 0, "squares": []}
        pairs = []
        for axis, axis_roll in enumerate(chosen):
            g = profiles[axis][index]
            pair = None if axis_roll is None else matched_pair(g, axis_roll["sign"], axis_roll["q1"], axis_roll["q3"])
            pairs.append(pair)
            if pair is None or axis_roll is None:
                continue
            own = own_pair(g, axis_roll["sign"])
            for side, line, mine in zip(SIDES[axis], pair, own or (None, None), strict=True):
                frame["steps"][side] = float(abs(g[line]))
                if g[line] == 0:
                    frame["from_roll"].append(side)
                if mine is not None and mine != line:
                    frame["own"][side] = mine
            inward = (foot(g, pair[0], 1) - pair[0], pair[1] - foot(g, pair[1], -1))
            frame["inset"] = max(frame["inset"], *inward)
        if pairs[0] is None or pairs[1] is None:
            frames.append({**frame, "steps": {}, "from_roll": [], "own": {}, "inset": 0})
            continue
        (top, bottom), (left, right) = pairs
        frame["box"] = (left, top, right, bottom)
        for axis, axis_roll in enumerate(chosen):
            if axis_roll is None or axis_roll["kind"] != "base":
                continue
            along = (left, right) if axis == 0 else (top, bottom)
            for side, edge, way in zip(SIDES[axis], pairs[axis], (-1, 1), strict=True):
                if side in frame["from_roll"]:
                    continue
                lines = strip_lines(lum, axis, profiles[axis][index], edge, way, along)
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


def draw(image: Image.Image, frame: dict[str, Any]) -> Image.Image:
    """The preview with its candidates drawn on it."""
    marked = image.convert("RGB")
    if frame["box"] is None:
        return marked
    pen = ImageDraw.Draw(marked)
    width = max(2, round(max(marked.size) / 400))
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
    return [str(Path(p).resolve()) for p in paths]


def scratch_copy(session: RenderSession, paths: list[str]) -> tuple[RenderSession, dict[str, str]]:
    """A session over in-memory copies of the profiles, and the frames that did not open."""
    is_open = {str(wp.image) for wp in session.store.all()}
    scratch = scratch_session(session, [p for p in paths if p in is_open])
    failed = {}
    for path in paths:
        if path not in is_open:
            try:
                scratch.open(Path(path))
            except RenderError as e:
                failed[path] = str(e)
    return scratch, failed


def as_scanned(scratch: RenderSession, path: str) -> dict[str, Any]:
    """`AS_SCANNED` for one frame: an ART without Print Projection has none to turn off."""
    with scratch.image(path) as wp:
        has_print = PRINT_PROJECTION in wp.changes.profile
    return {tool: values for tool, values in AS_SCANNED.items() if has_print or tool != "print_projection"}


def load_preview(path: str) -> Image.Image:
    with Image.open(path) as image:
        return image.convert("RGB")


def to_frame(preview: Any) -> Callable[[float, float], tuple[float, float]]:
    """Preview pixels to frame pixels, by the preview's `shown` rectangle."""
    area = preview.shown
    return lambda x, y: (area["x"] + x * area["w"] / preview.width, area["y"] + y * area["h"] / preview.height)


def base_rows(
    scratch: RenderSession, path: str, preview: Any, frame: dict[str, Any], space: str
) -> tuple[list[dict[str, Any]], str | None]:
    """The frame's base squares as frame-pixel spots, sampled at the source stage."""
    place = to_frame(preview)
    scale = preview.shown["w"] / preview.width
    rows, spots = [], []
    for side, x, y, size in frame["squares"]:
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


def run(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    if a.out is not None:
        if a.out.suffix.lower() not in (".jpg", ".jpeg"):
            raise UsageError("--out must end in .jpg")
        if a.out.exists() or a.out.is_symlink():
            raise Failure(f"{a.out} exists", "choose a new --out path", "exists")
    if not sheet_ops.MIN_THUMB_SIZE <= a.thumb <= sheet_ops.MAX_THUMB_SIZE:
        raise UsageError(f"--thumb must be {sheet_ops.MIN_THUMB_SIZE} to {sheet_ops.MAX_THUMB_SIZE}")
    if a.columns is not None and a.columns < 1:
        raise UsageError("--columns must be 1 or more")
    paths = select_paths(ctx, a)
    try:
        session = ctx.session()
        scratch, failed = scratch_copy(session, paths)
        opened = [p for p in paths if p not in failed]
        items = [EditItem(path=p, adjustments=as_scanned(scratch, p)) for p in opened]
        edits = profile_ops.edit_profile(scratch, items=items)
        failed |= {item.path: item.error for item in edits.items if item.error}
        usable = [p for p in paths if p not in failed]
        if not usable:
            raise Failure(f"no frame could be read; the first: {next(iter(failed.values()), '')}", code="render_failed")
        batch = preview_ops.render_previews(
            scratch, usable, max_size=preview_ops.PREVIEW_SIZE,
            on_progress=progress("render") if len(usable) > 1 else None,
        )  # fmt: skip
        previews = {}
        for item in batch.items:
            if item.preview_path and item.shown and item.width and item.height:
                previews[item.path] = item
            else:
                failed[item.path] = item.error or "no preview"
        if not previews:
            first = next(iter(failed.values()), "")
            raise Failure(f"no frame could be rendered; the first: {first}", code="render_failed")
        images = {path: load_preview(item.preview_path) for path, item in previews.items()}
        roll, results = analyse(list(images.values()))
        frames, base, cells = [], [], []
        for (path, preview), result in zip(previews.items(), results, strict=True):
            name = Path(path).name
            row: dict[str, Any] = {"name": name, "crop": None, "weakest_step": None, "inset": None}
            place = to_frame(preview)
            scale = preview.shown["w"] / preview.width
            if result["box"] is not None:
                left, top, right, bottom = result["box"]
                (x0, y0), (x1, y1) = place(left, top), place(right, bottom)
                row["crop"] = f"{round(x0)},{round(y0)},{round(x1 - x0)},{round(y1 - y0)}"
                row["weakest_step"] = round(min(result["steps"].values()), 3)
                row["inset"] = math.ceil((result["inset"] + 1) * scale)
            row["from_roll"] = " ".join(result["from_roll"])
            box_line = dict(zip(("left", "top", "right", "bottom"), result["box"] or (), strict=False))
            row["own_edges_px"] = " ".join(
                f"{side}{round((line - box_line[side]) * scale):+d}" for side, line in result["own"].items()
            )
            frames.append(row)
            squares, error = base_rows(scratch, path, preview, result, a.space)
            if error:
                row["base_error"] = error
            base.extend(squares)
            cells.append(contactsheet.Cell(name, draw(images[path], result)))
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
    return {
        "sheet": shown(path),
        "candidates": "unverified: check each box and square on the sheet; nothing was written to a profile",
        "coordinates": "frame pixels, as [Crop] and --spot; crop is x,y,w,h; inset is the widest edge transition",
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
