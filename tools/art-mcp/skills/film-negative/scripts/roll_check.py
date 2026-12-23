r"""Lay out for a look what a roll has to be checked for: its picks, its squares, its neutrals, its edges.

    uv run --no-sync python skills/film-negative/scripts/roll_check.py picks roll/ picks.json --out work/check
    uv run --no-sync python skills/film-negative/scripts/roll_check.py squares roll/ picks/ --out work/check
    uv run --no-sync python skills/film-negative/scripts/roll_check.py neutrals roll/ picks.json --fit fit.json
    uv run --no-sync python skills/film-negative/scripts/roll_check.py edges out/ --out work/check

It judges nothing. It takes no threshold and changes no profile: the frames are
read from in-memory copies of their profiles.

`picks`, before the fit: every frame of the picks, whole and with its squares
marked, on sheets of `--columns` by as many. The frames look as their profiles
make them, so have a positive view in the profiles, a temporary one or the fit.
Look whether each square lies on the material it is said to be, in one light. A
frame without squares is there too: look for the neutral that was missed.

`squares`, while picking and before the fit: every square enlarged with what is
around it, and what it measures. Look whether it lies clear of edges, scratches,
texture and other material. `d` is the density of its green light at the source
stage, `r` and `b` how far red and blue lie from it, and `sd` how much green
varies inside the square, all three in thousandths of a density. The film's mask
and the scene's light are in `r` and `b`, so compare them within one frame only,
between squares of similar `d`. Give `--space` as for collect_picks.py. It takes
the files as a picker writes them, so give one frame's file to check that frame.

`neutrals`, after the fit was applied: what each `material` object reads at the
converted stage. `r` and `b` are red and blue against green in thousandths of a
decade of light; 0 is neutral, and `g` is how bright the object is (1 is diffuse
white). With `--fit` (the `--json` of pooled_fit.py) `fit_r` and `fit_b` are what
the fit left there, and `off` is the larger difference between the two. They are
one conversion computed twice, so `off` says whether the profiles hold this fit;
`r` and `b` whether the object is neutral in it, which scene light kept on
purpose also moves.

`edges`, on the exported files: a strip along each side of every picture, its
outer edge up, in the order top, bottom, left, right. The outermost `--depth`
pixels are drawn enlarged across the edge, so that a rim of a few pixels shows,
and shortened along it. Look for rebate, holder, holes and rounded corners inside
the crop. A crop off by more than the depth is seen on a contact sheet.

Sheets are written to `--out`, a folder, as `picks-1.jpg`, `squares-1.jpg`,
`edges-1.jpg` and on.
They are no larger than a viewer keeps, so read them whole.

It runs on art-mcp's own modules, so use that project's environment, from
`tools/art-mcp`. Output is TOON on stdout, as art-axi prints. Exit 0, 1 (a frame
failed) or 2 (bad usage).
"""

import argparse
import math
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from collect_picks import FramePicks, Square, in_frame_pixels, read_json, read_picks, roll_images
from frame_candidates import load_preview, scratch_copy
from PIL import Image

from art_mcp.axi import core
from art_mcp.axi.core import EXIT_FAILED, EXIT_OK, Context, Failure, UsageError, error_output
from art_mcp.axi.output import progress, shown
from art_mcp.axi.state import default_home
from art_mcp.contactsheet import BACKGROUND, HEADER_HEIGHT, LABEL_HEIGHT, PAD, Cell, compose
from art_mcp.marks import MAX_LABEL, Mark
from art_mcp.render import preview_ops, profile_ops, sampling_ops
from art_mcp.render.errors import RenderError
from art_mcp.render.preview_ops import MAX_PREVIEW_SIZE, ZOOM_TILE
from art_mcp.render.session import RenderSession
from art_mcp.sampling import SPACES, Spot
from art_mcp.schema import EditItem

PROG = "roll_check.py"
PICKS_TITLE = "NEUTRAL PICKS: M material, S uniform surface, U uncertain, C light only. Is each on its material?"
SQUARES_TITLE = "SQUARES, enlarged. Is each clear of edges, marks, texture and other material?"
EDGES_TITLE = "EDGES, outer edge up: top | bottom | left | right. Is there anything but picture?"
LETTERS = {"material": "M", "uniform_surface": "S", "uncertain": "U", "C": "C"}
PICTURES = (".jpg", ".jpeg", ".png", ".tif", ".tiff")
WHITE = 65535
STRIP = 150
"""How high an edge strip is drawn, whatever its depth."""
emit = core.emit


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        usage = " ".join(self.format_usage().split()).removeprefix("usage: ")
        raise UsageError(message, [usage, f"{PROG} --help  (flags)"])


def parser() -> Parser:
    p = Parser(prog=PROG, description=__doc__.split("\n\n")[0], allow_abbrev=False)
    commands = p.add_subparsers(dest="check", required=True, metavar="CHECK")
    picks = commands.add_parser("picks", help="sheets of the frames with their squares marked", allow_abbrev=False)
    squares = commands.add_parser("squares", help="every square enlarged, and its density", allow_abbrev=False)
    neutrals = commands.add_parser("neutrals", help="the material squares as converted", allow_abbrev=False)
    for q in (picks, squares, neutrals):
        q.add_argument("roll", type=Path, metavar="ROLL", help="the folder of the roll's images")
        q.add_argument("picks", nargs="+", type=Path, metavar="PICKS", help="picks files, or a folder of them (*.json)")
        q.add_argument("--art-dir", metavar="FOLDER", help="ART's folder (default ART_DIR, PATH, newest install)")
        q.add_argument("--socket", metavar="PATH", help="ART-cli --server socket (default ART_SERVER_SOCKET)")
        q.add_argument("--timeout", type=float, metavar="SECONDS", help="per ART call")
    picks.add_argument("--columns", type=int, default=3, metavar="N", help="frames across and down (default 3)")
    squares.add_argument(
        "--space", choices=SPACES, default="working", help="the fit's processing space (default working)"
    )
    neutrals.add_argument("--fit", type=Path, metavar="FILE", help="the fit's --json: what it left at each object")
    edges = commands.add_parser("edges", help="sheets of the exported pictures' four sides", allow_abbrev=False)
    edges.add_argument("pictures", nargs="+", type=Path, metavar="PATH", help="exported files, or a folder of them")
    edges.add_argument("--depth", type=int, default=50, metavar="PX", help="how far in a strip goes (default 50)")
    for q in (picks, squares, edges):
        q.add_argument("--out", type=Path, required=True, metavar="FOLDER", help="the folder for the sheets")
    return p


# ---- sheets ----


def check_out(folder: Path, name: str) -> None:
    if folder.exists() and not folder.is_dir():
        raise UsageError(f"{folder} is not a folder")
    if any(folder.glob(f"{name}-*.jpg")):
        raise Failure(f"{folder} has {name} sheets already", "choose a new --out folder", "exists")


def save_sheets(
    cells: Iterator[Cell] | list[Cell], per_sheet: int, folder: Path, name: str, lay_out: Callable[[list[Cell]], Any]
) -> list[str]:
    """The cells on as many sheets as they need, the pictures of one sheet in memory at a time."""
    paths: list[str] = []
    page: list[Cell] = []

    def save() -> None:
        path = folder / f"{name}-{len(paths) + 1}.jpg"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as target:
                lay_out(page)[0].save(target, "JPEG", quality=90)
        except OSError as e:
            raise Failure(f"cannot write {path}: {e}", code="render_failed") from e
        paths.append(shown(path.resolve()))
        page.clear()

    for cell in cells:
        page.append(cell)
        if len(page) == per_sheet:
            save()
    if page:
        save()
    return paths


# ---- picks ----


def open_whole(ctx: Context, paths: list[str]) -> tuple[RenderSession, dict[str, str]]:
    """In-memory copies of the images' profiles with the crop off, and the images that failed."""
    scratch, failed = scratch_copy(ctx.session(), paths)
    whole = [EditItem(path=path, adjustments={"crop": {"enabled": False}}) for path in paths if path not in failed]
    if whole:
        edits = profile_ops.edit_profile(scratch, items=whole)
        failed |= {item.path: item.error for item in edits.items if item.error}
    return scratch, failed


def labels_of(squares: list[Square]) -> list[str]:
    """Each square's own label, or its basis and number when it has none that fits on a mark."""
    labels, count = [], Counter()
    for square in squares:
        count[square.basis] += 1
        label = str((square.model_extra or {}).get("label") or "")
        if not 0 < len(label) <= MAX_LABEL:
            label = f"{LETTERS[square.basis]}{count[square.basis]}"
        labels.append(label)
    return labels


def marks_of(squares: list[Square]) -> list[Mark]:
    labels = labels_of(squares)
    return [Mark(x=q.x, y=q.y, size=q.size, label=label) for q, label in zip(squares, labels, strict=True)]


def caption(name: str, pick: FramePicks) -> str:
    count = Counter(square.basis for square in pick.squares)
    found = " ".join(f"{LETTERS[basis]}{count[basis]}" for basis in LETTERS if count[basis])
    return f"{name}  {pick.light}  {found or f'none found, searches {pick.searches}'}"


def check_picks(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    if a.columns < 1:
        raise UsageError("--columns must be 1 or more")
    check_out(a.out, "picks")
    picks = read_picks(a.picks)
    images = roll_images(a.roll, picks)
    names = [name for name in images if name in picks]
    scratch, failed = open_whole(ctx, [images[name] for name in names])
    across = (MAX_PREVIEW_SIZE - PAD) // a.columns - PAD
    down = (MAX_PREVIEW_SIZE - PAD - HEADER_HEIGHT) // a.columns - PAD - LABEL_HEIGHT
    size = min(across, down)
    if size < 1:
        raise UsageError(f"--columns {a.columns} leaves no room for a frame")

    def render(name: str) -> Cell:
        path = images[name]
        if path not in failed:
            try:
                squares = in_frame_pixels(scratch, path, picks[name]).squares
                done = preview_ops.render_preview(scratch, path, size, marks=marks_of(squares))
                return Cell(caption(name, picks[name]), load_preview(done.path))
            except RenderError as e:
                failed[path] = str(e)
        return Cell(caption(name, picks[name]), None, failed[path])

    cells = profile_ops.run_in_pool(scratch, names, render, progress("render") if len(names) > 1 else None)
    sheets = save_sheets(
        cells, a.columns**2, a.out, "picks", lambda page: compose(page, a.columns, size, PICKS_TITLE)
    )  # fmt: skip
    return {
        "sheets": sheets,
        "frames": len(names),
        "without_squares": [name for name in names if not picks[name].squares],
        "without_picks": [name for name in images if name not in picks],
        "failed": [{"name": Path(path).name, "error": error} for path, error in failed.items()],
    }


# ---- squares ----


def density_row(avg: list[float], sd: list[float]) -> dict[str, Any]:
    """Green's density, red and blue against it and green's spread, the last three in thousandths."""
    if min(avg) <= 0:
        return {"d": None, "r": None, "b": None, "sd": None}
    red, green, blue = (-math.log10(value / WHITE) for value in avg)
    spread = 1000 * sd[1] / avg[1] / math.log(10)
    return {"d": round(green, 3), "r": round(1000 * (red - green)), "b": round(1000 * (blue - green)),
            "sd": round(spread)}  # fmt: skip


def check_squares(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    check_out(a.out, "squares")
    picks = read_picks(a.picks)
    images = roll_images(a.roll, picks)
    names = [name for name in images if name in picks and picks[name].squares]
    if not names:
        raise UsageError("the picks have no squares")
    scratch, failed = open_whole(ctx, [images[name] for name in names])

    def look(name: str) -> tuple[list[Cell], list[dict[str, Any]]]:
        path, squares = images[name], picks[name].squares
        named = zip(labels_of(squares), squares, strict=True)
        labels = [f"{Path(name).stem}  {label}  {q.object_id}" for label, q in named]
        if path not in failed:
            try:
                squares = in_frame_pixels(scratch, path, picks[name]).squares
                marks = marks_of(squares)
                spots = [Spot(x=q.x, y=q.y, size=q.size) for q in squares]
                samples = sampling_ops.sample_spots(scratch, path, spots, space=a.space, stage="source").spots
                done = preview_ops.render_preview(scratch, path, marks=marks, zoom=True)
                sheet = load_preview(done.path)
                cells, rows = [], []
                for label, tile, mark, square, sample in zip(labels, done.tiles, marks, squares, samples, strict=True):
                    box = (tile.left, tile.top, tile.left + tile.size, tile.top + tile.size)
                    cells.append(Cell(label, sheet.crop(box)))
                    row = {"name": name, "label": mark.label, "basis": square.basis, "object": square.object_id}
                    rows.append(row | density_row(sample.avg, sample.sd))
                return cells, rows
            except RenderError as e:
                failed[path] = str(e)
        return [Cell(label, None, failed[path]) for label in labels], []

    looks = profile_ops.run_in_pool(scratch, names, look, progress("zoom") if len(names) > 1 else None)
    columns = (MAX_PREVIEW_SIZE - PAD) // (ZOOM_TILE + PAD)
    down = (MAX_PREVIEW_SIZE - PAD - HEADER_HEIGHT) // (ZOOM_TILE + LABEL_HEIGHT + PAD)
    sheets = save_sheets(
        [cell for cells, _ in looks for cell in cells], columns * down, a.out, "squares",
        lambda page: compose(page, columns, ZOOM_TILE, SQUARES_TITLE),
    )  # fmt: skip
    return {
        "sheets": sheets,
        "unit": "d: density of green; r, b (red and blue against it) and sd in thousandths; null: no light",
        "squares": [row for _, rows in looks for row in rows],
        "without_squares": [name for name in images if name in picks and not picks[name].squares],
        "failed": [{"name": Path(path).name, "error": error} for path, error in failed.items()],
    }


# ---- neutrals ----


def fitted(path: Path) -> tuple[dict[tuple[str, str], list[float]], str | None]:
    """What a fit left at each `material` object, red and blue, in thousandths of a decade of light; or why
    that cannot be said of the converted light."""
    data = read_json(path)
    try:
        manifest = data["manifest"]
        if manifest.get("color_matrix") not in (None, [[1, 0, 0], [0, 1, 0], [0, 0, 1]]):
            return {}, "its colour matrix mixes the channels after the inversion"
        slopes = [data["slopes"][channel]["k"] for channel in "RB"]
        left = {}
        for row in data["material"]:
            # A density error becomes light at the channel's own slope and the conversion's exponent.
            diagnostics = data["frames"][row["frame"]].get("diagnostics")
            if not diagnostics or row.get("resid_final") is None:
                return {}, "it holds no NamiColor settings: run it with --base or --green"
            # A soft toe moves the neutrals close to the base off the straight line the residuals are from.
            toe = diagnostics.get("toe_neutral_shifts_ev", {}).get(row["obj"], {})
            moved = [1000 * math.log10(2) * toe.get(key, 0.0) for key in ("rg_shift_ev", "bg_shift_ev")]
            left[row["frame"], row["obj"]] = [
                value * diagnostics["exponent"] / k + move
                for value, k, move in zip(row["resid_final"], slopes, moved, strict=True)
            ]
    except (KeyError, TypeError, AttributeError) as e:
        raise UsageError(f"{path} is not the --json of pooled_fit.py: {e!r}") from e
    return left, None


def object_row(name: str, object_id: str, values: list[list[float]]) -> tuple[dict[str, Any], list[float] | None]:
    """One object's row, and its red and blue unrounded when all its squares have light."""
    row = {"name": name, "object": object_id, "squares": len(values), "r": None, "b": None}
    row["g"] = round(sum(v[1] for v in values) / len(values) / WHITE, 4)
    if min(min(v) for v in values) <= 0:
        return row, None
    ratios = [1000 * sum(math.log10(v[c] / v[1]) for v in values) / len(values) for c in (0, 2)]
    return row | {"r": round(ratios[0]), "b": round(ratios[1])}, ratios


def against_fit(ratios: list[float] | None, left: list[float] | None) -> dict[str, Any]:
    """What the fit left at an object (nothing when it is not in the fit), and how far the reading is from it."""
    if left is None:
        return {"fit_r": None, "fit_b": None, "off": None}
    off = None if ratios is None else round(max(abs(m - f) for m, f in zip(ratios, left, strict=True)))
    return {"fit_r": round(left[0]), "fit_b": round(left[1]), "off": off}


def check_neutrals(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    picks = read_picks(a.picks)
    images = roll_images(a.roll, picks)
    left, why = fitted(a.fit) if a.fit else ({}, None)
    material = {name: [q for q in picks[name].squares if q.basis == "material"] for name in images if name in picks}
    names = [name for name, squares in material.items() if squares]
    if not names:
        raise UsageError("the picks have no material squares")
    scratch, failed = scratch_copy(ctx.session(), [images[name] for name in names])

    def read(name: str) -> list[dict[str, Any]]:
        path = images[name]
        if path in failed:
            return []
        only = picks[name].model_copy(update={"squares": material[name]})
        try:
            spots = [Spot(x=q.x, y=q.y, size=q.size) for q in in_frame_pixels(scratch, path, only).squares]
            samples = sampling_ops.sample_spots(scratch, path, spots, stage="converted").spots
        except RenderError as e:
            failed[path] = str(e)
            return []
        objects: dict[str, list[list[float]]] = {}
        for square, sample in zip(material[name], samples, strict=True):
            objects.setdefault(square.object_id, []).append(sample.avg)
        rows = []
        for object_id, values in objects.items():
            row, ratios = object_row(name, object_id, values)
            rows.append(row | against_fit(ratios, left.get((name, object_id))) if a.fit and not why else row)
        return rows

    read_rows = profile_ops.run_in_pool(scratch, names, read, progress("sample") if len(names) > 1 else None)
    rows = [row for frame in read_rows for row in frame]
    return {
        "unit": "thousandths of a decade of light against green; g is 1 at diffuse white; null r, b: no light left",
        **({"fit_not_compared": why} if why else {}),
        "objects": rows,
        "without_material": [name for name, squares in material.items() if not squares],
        "failed": [{"name": Path(path).name, "error": error} for path, error in failed.items()],
    }


# ---- edges ----


def pictures(sources: list[Path]) -> list[Path]:
    found = []
    for source in sources:
        if source.is_dir():
            found.extend(sorted(p for p in source.iterdir() if p.suffix.lower() in PICTURES))
        elif source.is_file():
            found.append(source)
        else:
            raise UsageError(f"no such file or folder: {source}")
    if not found:
        raise UsageError(f"no {', '.join(PICTURES)} files in {', '.join(map(str, sources))}")
    return found


def edge_strips(image: Image.Image, depth: int, length: int) -> Image.Image:
    """The picture's top, bottom, left and right sides beside each other, each turned so that its outer edge
    is up, ``depth`` pixels deep, drawn ``STRIP`` high and ``length`` long."""
    width, height = image.size
    deep = min(depth, width, height)
    sides = (
        (image.crop((0, 0, width, deep)), None),
        (image.crop((0, height - deep, width, height)), Image.Transpose.ROTATE_180),
        (image.crop((0, 0, deep, height)), Image.Transpose.ROTATE_270),
        (image.crop((width - deep, 0, width, height)), Image.Transpose.ROTATE_90),
    )
    strips = Image.new("RGB", (len(sides) * (length + PAD) - PAD, STRIP), BACKGROUND)
    for i, (side, turn) in enumerate(sides):
        turned = side if turn is None else side.transpose(turn)
        strips.paste(turned.resize((length, STRIP), Image.Resampling.BOX), (i * (length + PAD), 0))
    return strips


def check_edges(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    length = (MAX_PREVIEW_SIZE - PAD) // 4 - PAD
    per_sheet = (MAX_PREVIEW_SIZE - PAD - HEADER_HEIGHT) // (STRIP + LABEL_HEIGHT + PAD)
    if a.depth < 1:
        raise UsageError("--depth must be 1 or more")
    files = pictures(a.pictures)
    check_out(a.out, "edges")
    failed = []
    report = progress("read") if len(files) > 1 else None

    def cells() -> Iterator[Cell]:
        for done, file in enumerate(files, 1):
            try:
                with Image.open(file) as image:
                    if image.mode not in ("RGB", "L"):
                        raise ValueError(f"a picture of mode {image.mode}: give an 8-bit export")
                    label = f"{file.name}  {image.width} x {image.height}"
                    yield Cell(label, edge_strips(image.convert("RGB"), a.depth, length))
            except (OSError, ValueError, Image.DecompressionBombError) as e:
                failed.append({"name": file.name, "error": str(e)})
                yield Cell(file.name, None, str(e))
            if report:
                report(done, len(files))

    wide = 4 * (length + PAD) - PAD
    sheets = save_sheets(
        cells(), per_sheet, a.out, "edges", lambda page: compose(page, 1, STRIP, EDGES_TITLE, cell_width=wide)
    )  # fmt: skip
    return {"sheets": sheets, "pictures": len(files), "failed": failed}


# ---- the command ----

CHECKS = {"picks": check_picks, "squares": check_squares, "neutrals": check_neutrals, "edges": check_edges}


def main(argv: list[str] | None = None, session_factory: Callable[[Context], RenderSession] | None = None) -> int:
    try:
        a = parser().parse_args(argv)
        engine = {key: getattr(a, key, None) for key in ("art_dir", "timeout", "socket")}
        ctx = Context(default_home(), engine["art_dir"], engine["timeout"], session_factory, socket=engine["socket"])
        try:
            out = CHECKS[a.check](ctx, a)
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
