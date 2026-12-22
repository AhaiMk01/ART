"""A provisional positive contact sheet of a roll of negatives, before any picking.

It is for recognising what each frame shows (composition, light, candidate
materials), never for judging the conversion: no neutral was picked and nothing
was fitted. Every frame gets equal channel slopes at the scene-linear input
gain. One colour offset is shared by the roll (the median over the frames of
each frame's median R and B against G), so frames shot under another light
still look different. Each frame's own median is put at mid grey.

Nothing is stored: the frames are rendered from copies of their working
profiles (an image open in art-axi), their sidecars or ART's default, held in
memory. Input settings already in a profile (input profile, film colour space,
input gamma, flare, matrix) are kept; only the NamiColor terms, Print
Projection and the tone-curve histogram matching are replaced, in the copy.

It runs on art-mcp's own modules, so use that project's environment, from
`tools/art-mcp`:

    uv run --no-sync python skills/film-negative/scripts/provisional_sheet.py roll/
    uv run --no-sync python skills/film-negative/scripts/provisional_sheet.py --all \
        --thumb 500 --out work/provisional.jpg

Output is TOON on stdout, as art-axi prints. Exit 0, 1 (failed) or 2 (bad usage).
"""

import argparse
import math
import shutil
import statistics
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from art_mcp.axi import core
from art_mcp.axi.args import SIDECAR_SUFFIXES
from art_mcp.axi.core import EXIT_FAILED, EXIT_OK, Context, Failure, UsageError, error_output
from art_mcp.axi.measuring import scratch_session
from art_mcp.axi.output import progress, shown
from art_mcp.axi.state import default_home
from art_mcp.render import export_ops, profile_ops, sampling_ops, sheet_ops
from art_mcp.render.errors import RenderError
from art_mcp.render.session import RenderSession
from art_mcp.schema import EditItem

PROG = "provisional_sheet.py"
LABEL = "PROVISIONAL positive (not fitted)"
MID_GREY = 0.18
SCENE_LINEAR_INPUT_GAIN = 500 / 1023
"""NamiColor input gain over a unit denominator for a film gamma of 0.6 (as pooled_fit.py)."""
CODE_PER_DECADE = 300 / 1023
"""NamiColor shift per decade of exposure, with a unit denominator."""
STATS_SIZE = 256
"""Long edge of the render the channel medians are read from: a median does not need more."""
emit = core.emit


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        usage = " ".join(self.format_usage().split()).removeprefix("usage: ")
        raise UsageError(message, [usage, f"{PROG} --help  (flags)"])


def parser() -> Parser:
    p = Parser(prog=PROG, description=__doc__.split("\n\n")[0], allow_abbrev=False)
    p.add_argument(
        "paths", nargs="*", metavar="PATH",
        help="the roll's images; a folder stands for the images in it; sidecar files (.arp, .bak) are skipped",
    )  # fmt: skip
    p.add_argument("--all", action="store_true", help="every image open in art-axi")
    p.add_argument("--thumb", type=int, default=sheet_ops.DEFAULT_THUMB_SIZE, metavar="PX", help="long edge per frame")
    p.add_argument("--columns", type=int, metavar="N", help="frames per row")
    p.add_argument("--out", type=Path, metavar="FILE", help="also copy the sheet to this new .jpg")
    p.add_argument("--art-dir", metavar="FOLDER", help="ART's folder (default ART_DIR, PATH, newest install)")
    p.add_argument("--socket", metavar="PATH", help="ART-cli --server socket (default ART_SERVER_SOCKET)")
    p.add_argument("--timeout", type=float, metavar="SECONDS", help="per ART call")
    return p


def film_terms(shift: list[float]) -> dict[str, Any]:
    """The NamiColor terms of the provisional view. Input settings are not among them."""
    return {
        "film_negative": {
            "enabled": True,
            "film_type": "negative",
            "namicolor_input_gain": SCENE_LINEAR_INPUT_GAIN,
            "namicolor_gain": [0.0, 0.0, 0.0],
            "namicolor_shift": shift,
            "namicolor_master_gain": 0.0,
            "namicolor_master_shift": 0.0,
            "namicolor_black": [0.0, 0.0, 0.0],
            "namicolor_fit_base": False,
            "black_mode": "open_linear",
            "hd_curve_r": [],
            "hd_curve_g": [],
            "hd_curve_b": [],
        }
    }


VIEW = {
    "print_projection": {"enabled": True, "target": "kodak_endura_premier_v1", "view": "stock"},
    "tone_curve": {"histogram_matching": False},
}
"""The skill's default finish, so a provisional frame is read like a finished one."""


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


def scratch_copy(session: RenderSession, paths: list[str]) -> tuple[RenderSession, dict[str, str], dict[str, str]]:
    """A session over in-memory copies of the profiles, where each came from, and the frames that did not open."""
    is_open = {str(wp.image) for wp in session.store.all()}
    scratch = scratch_session(session, [p for p in paths if p in is_open])
    origin, failed = {}, {}
    for path in paths:
        try:
            origin[path] = "working" if path in is_open else scratch.open(Path(path))
        except RenderError as e:
            failed[path] = str(e)
    return scratch, origin, failed


def channel_medians(stats: Any) -> list[float] | None:
    """A frame's converted R, G, B medians as fractions of 1.0, when all three are usable."""
    data = stats if isinstance(stats, dict) else stats.model_dump()
    values = [channel.get("p50") for channel in data.get("channels", [])]
    if len(values) != 3 or any(not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for v in values):
        return None
    return [v / 65535 for v in values]


def provisional_shifts(medians: dict[str, list[float]]) -> tuple[dict[str, list[float]], list[float]]:
    """Per-frame NamiColor shifts from the medians measured with a zero shift.

    Roll: one R and one B offset against G, the median over the frames of the
    frame's log10(median_c / median_G). Frame: the G median moves to mid grey.
    """
    logs = {path: [math.log10(v) for v in rgb] for path, rgb in medians.items()}
    colour = [statistics.median(rgb[c] - rgb[1] for rgb in logs.values()) for c in range(3)]
    shifts = {}
    for path, rgb in logs.items():
        lift = math.log10(MID_GREY) - rgb[1]
        shifts[path] = [(lift - colour[c]) * CODE_PER_DECADE for c in range(3)]
    return shifts, colour


def edit_all(scratch: RenderSession, items: list[EditItem]) -> dict[str, str]:
    """Apply per-frame edits to the copies; returns the frames that refused them."""
    batch = profile_ops.edit_profile(scratch, items=items)
    return {item.path: item.error for item in batch.items if item.error}


def run(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    if a.out is not None:
        if a.out.suffix.lower() not in (".jpg", ".jpeg"):
            raise UsageError("--out must end in .jpg")
        if a.out.exists() or a.out.is_symlink():
            raise Failure(f"{a.out} exists", "choose a new --out path", "exists")
    paths = select_paths(ctx, a)
    try:
        scratch, origin, failed = scratch_copy(ctx.session(), paths)
        zero = film_terms([0.0, 0.0, 0.0]) | VIEW
        failed |= edit_all(scratch, [EditItem(path=p, adjustments=zero) for p in origin])
        usable = [p for p in paths if p not in failed]
        batch = sampling_ops.image_stats(
            scratch, paths=usable, max_size=STATS_SIZE, stage="converted",
            on_progress=progress("measure") if len(usable) > 1 else None,
        )  # fmt: skip
        medians = {}
        for item in batch.items:
            rgb = channel_medians(item.stats) if item.stats is not None else None
            if rgb is None:
                failed[item.path] = item.error or "no usable channel medians at the converted stage"
            else:
                medians[item.path] = rgb
        if not medians:
            first = next(iter(failed.values()), "")
            raise Failure(f"no frame could be measured; the first: {first}", code="render_failed")
        shifts, colour = provisional_shifts(medians)
        failed |= edit_all(scratch, [EditItem(path=p, adjustments=film_terms(s)) for p, s in shifts.items()])
        shown_paths = [p for p in paths if p in shifts and p not in failed]
        sheet = sheet_ops.contact_sheet(
            scratch, shown_paths, label=LABEL, columns=a.columns, thumb_size=a.thumb, record=False,
            on_progress=progress("render") if len(shown_paths) > 1 else None,
        )  # fmt: skip
    except RenderError as e:
        raise core.failure_from(e, None) from e
    path = Path(sheet.path)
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
        "provisional": "not fitted and not stored: use it to recognise frames, never to judge colour",
        "roll_offset_decades": {"r_minus_g": round(colour[0], 4), "b_minus_g": round(colour[2], 4)},
        "frames": [
            {
                "name": Path(p).name,
                "profile_from": origin[p],
                "shift_r": round(shifts[p][0], 4),
                "shift_g": round(shifts[p][1], 4),
                "shift_b": round(shifts[p][2], 4),
            }
            for p in shown_paths
        ],
        "failed": [{"name": Path(p).name, "error": error} for p, error in failed.items()],
        "width": sheet.width,
        "height": sheet.height,
        "warnings": sheet.warnings,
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
