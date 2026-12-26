"""One exposure for a roll: measure where it starts, and see it beside darker and brighter ones.

    uv run --no-sync python skills/film-negative/scripts/roll_exposure.py roll/
    uv run --no-sync python skills/film-negative/scripts/roll_exposure.py roll/ \\
        --show 03.ARW 11.ARW 24.ARW --out work/exposure

Run it when the fit and the crops are in the profiles and the finish is set. It
changes no profile: frames are measured and rendered from in-memory copies.

A frame's own exposure `ev` is the mean of two: the one that puts the median of
its converted green at 0.18, and the one that puts its 99th percentile at 1. They
err on opposite sides in a dark and in a light scene. `level` is the median of
`ev` over the roll, to a tenth. It is a place to start: people chose levels up to
about half a stop from it, so choose by looking. `from_level` is how far a
frame's own exposure lies from the level. It mostly says how light or dark the
scene is, so it is where to look for exceptions and no reason to make one.

`--show` takes the file names of pictures that stand for the roll's scenes. Each
gets a row on the sheets in `--out`, `exposure-1.jpg` and on: the level in the
middle, half a stop darker on the left, half a stop brighter on the right, in the
same columns on every row. An eye settles towards the middle of what it is shown,
so when an outer column looks right, look again with `--level` at that value.
With `--level` nothing is measured. That is also how a frame that looks wrong at the
roll's level is seen beside it: `--show` the frame, `--level` the roll's.

Set the chosen level with `art-axi edit <folder> --set Exposure/Compensation=EV`.

It runs on art-mcp's own modules, so use that project's environment, from
`tools/art-mcp`. Output is TOON on stdout, as art-axi prints. Exit 0, 1 (a frame
failed) or 2 (bad usage).
"""

import argparse
import math
import statistics
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from frame_candidates import load_preview
from PIL import Image
from provisional_sheet import FILM, MID_GREY, STATS_SIZE, edit_all, scratch_copy
from roll_check import check_out, save_sheets

from art_mcp.axi import core
from art_mcp.axi.core import EXIT_FAILED, EXIT_OK, Context, Failure, UsageError, error_output
from art_mcp.axi.output import progress
from art_mcp.axi.state import default_home
from art_mcp.contactsheet import BACKGROUND, HEADER_HEIGHT, LABEL_HEIGHT, PAD, Cell, compose
from art_mcp.render import export_ops, preview_ops, profile_ops, sampling_ops
from art_mcp.render.errors import RenderError
from art_mcp.render.preview_ops import MAX_PREVIEW_SIZE
from art_mcp.render.session import RenderSession
from art_mcp.schema import EditItem

PROG = "roll_exposure.py"
TITLE = "EXPOSURE, the same picture in a row: half a stop darker | the level | half a stop brighter"
WHITE = 65535
STEP = 0.5
"""What the measured level leaves open, in EV."""
COLUMNS = (-STEP, 0.0, STEP)
ROWS = 3
"""Rows on a sheet: with three columns, as large as a viewer keeps them."""
PICTURE = min(
    (MAX_PREVIEW_SIZE - PAD) // len(COLUMNS) - PAD,
    (MAX_PREVIEW_SIZE - HEADER_HEIGHT) // ROWS - 2 * PAD - LABEL_HEIGHT,
)
PRINT = "Print Projection"
emit = core.emit


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        usage = " ".join(self.format_usage().split()).removeprefix("usage: ")
        raise UsageError(message, [usage, f"{PROG} --help  (flags)"])


def parser() -> Parser:
    p = Parser(prog=PROG, description=__doc__.split("\n\n")[0], allow_abbrev=False)
    p.add_argument("roll", type=Path, metavar="ROLL", help="the folder of the roll's images")
    p.add_argument("--show", nargs="+", default=[], metavar="NAME", help="file names of the pictures to look at")
    p.add_argument("--out", type=Path, metavar="FOLDER", help="the folder for the sheets of --show")
    p.add_argument("--level", type=float, metavar="EV", help="the middle column, instead of the measured level")
    p.add_argument("--art-dir", metavar="FOLDER", help="ART's folder (default ART_DIR, PATH, newest install)")
    p.add_argument("--socket", metavar="PATH", help="ART-cli --server socket (default ART_SERVER_SOCKET)")
    p.add_argument("--timeout", type=float, metavar="SECONDS", help="per ART call")
    return p


def own_exposure(stats: Any) -> float | None:
    """The exposure a frame's converted green asks for, in EV; None when there is no light to read."""
    data = stats if isinstance(stats, dict) else stats.model_dump()
    green = data["channels"][1]
    levels = [green.get("p50"), green.get("p99")]
    if any(not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for v in levels):
        return None
    median, light = (v / WHITE for v in levels)
    return (math.log2(MID_GREY / median) + math.log2(1 / light)) / 2


def measure(scratch: RenderSession, paths: list[str], failed: dict[str, str]) -> dict[str, float]:
    batch = sampling_ops.image_stats(
        scratch, paths=paths, max_size=STATS_SIZE, stage="converted",
        on_progress=progress("measure") if len(paths) > 1 else None,
    )  # fmt: skip
    found = {}
    for item in batch.items:
        ev = own_exposure(item.stats) if item.stats is not None else None
        if ev is None:
            failed[item.path] = item.error or "no light in green at the converted stage"
        else:
            found[item.path] = ev
    return found


def finish_of(scratch: RenderSession, path: str) -> tuple[bool, str]:
    """Whether the frame is converted, and the Print Projection target it is finished with."""
    with scratch.image(Path(path)) as wp:
        film, prints = (wp.changes.profile.get(group, {}) for group in (FILM, PRINT))
    target = prints.get("Target", "") if prints.get("Enabled") == "true" else "off"
    return film.get("Enabled") == "true", target


def rows_of(scratch: RenderSession, paths: list[str], level: float, failed: dict[str, str]) -> list[Cell]:
    """A row per picture. Its renders follow each other in one job: they share its profile and its opened image."""

    def render(path: str) -> list[Cell]:
        cells = []
        for ev in (level + step for step in COLUMNS):
            label = f"{ev:+.1f} EV  {Path(path).name}"
            error = edit_all(scratch, [EditItem(path=path, adjustments={"exposure": {"compensation": ev}})]).get(path)
            if error is None:
                try:
                    cells.append(Cell(label, load_preview(preview_ops.render_preview(scratch, path, PICTURE).path)))
                    continue
                except RenderError as e:
                    error = str(e)
            failed[path] = error
            cells.append(Cell(label, None, error))
        return cells

    rows = profile_ops.run_in_pool(scratch, paths, render, progress("render") if len(paths) > 1 else None)
    return [cell for row in rows for cell in row]


def stacked(cells: list[Cell]) -> tuple[Image.Image, None]:
    """A sheet of rows, each as high as its own picture: a roll mixes upright and lying frames."""
    each = len(COLUMNS)
    rows = [compose(cells[i : i + each], each, PICTURE, TITLE if i == 0 else "")[0] for i in range(0, len(cells), each)]
    sheet = Image.new("RGB", (rows[0].width, sum(row.height for row in rows)), BACKGROUND)
    top = 0
    for row in rows:
        sheet.paste(row, (0, top))
        top += row.height
    return sheet, None


def run(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    if bool(a.show) != (a.out is not None):
        raise UsageError("--show and --out go together")
    if a.level is not None and not a.show:
        raise UsageError("--level is for looking: give --show and --out")
    if a.level is not None and not math.isfinite(a.level):
        raise UsageError("--level must be a number")
    if a.out is not None:
        check_out(a.out, "exposure")
    images = {Path(item.path).name: item.path for item in export_ops.folder_items(str(a.roll), None, None)}
    unknown = [name for name in a.show if name not in images]
    if unknown:
        raise UsageError(f"not in {a.roll}: {', '.join(unknown)}")
    show = [images[name] for name in dict.fromkeys(a.show)]
    paths = list(images.values()) if a.level is None else show

    scratch, _, failed = scratch_copy(ctx.session(), paths)
    finishes = {}
    for path in [p for p in paths if p not in failed]:
        converted, finishes[path] = finish_of(scratch, path)
        if not converted:
            failed[path] = "Film Negative is off: apply the fit first"
    usable = [p for p in paths if p not in failed]
    own = measure(scratch, usable, failed) if a.level is None and usable else {}
    if a.level is None and not own:
        first = next(iter(failed.values()), "")
        raise Failure(f"no frame could be measured; the first: {first}", code="render_failed")
    level = round(statistics.median(own.values()), 1) if a.level is None else a.level

    out: dict[str, Any] = {"level": level}
    if own:
        out["frames"] = [
            {"name": Path(p).name, "ev": round(ev, 2), "from_level": round(ev - level, 2)} for p, ev in own.items()
        ]
    if show:
        cells = rows_of(scratch, [p for p in show if p in usable], level, failed)
        out["sheets"] = save_sheets(cells, ROWS * len(COLUMNS), a.out, "exposure", stacked)
        out["finish"] = sorted({finishes[p] for p in show if p in usable})
    out["failed"] = [{"name": Path(path).name, "error": error} for path, error in failed.items()]
    return out


def main(argv: list[str] | None = None, session_factory: Callable[[Context], RenderSession] | None = None) -> int:
    try:
        a = parser().parse_args(argv)
        ctx = Context(default_home(), a.art_dir, a.timeout, session_factory, socket=a.socket)
        try:
            out = run(ctx, a)
            emit(out)
            return EXIT_FAILED if out["failed"] else EXIT_OK
        finally:
            ctx.close()
    except RenderError as e:
        failure = core.failure_from(e, None)
    except Failure as e:
        failure = e
    emit(error_output(failure))
    return failure.exit_code


if __name__ == "__main__":
    sys.exit(main())
