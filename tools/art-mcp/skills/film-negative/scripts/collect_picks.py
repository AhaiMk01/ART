r"""Merge the neutral squares picked on a roll into the `picks.json` that pooled_fit.py reads.

A picker, a person or an agent, says where a neutral is and what it is; this
script measures it. Every square is sampled here, at the source stage, through
the frames' current profiles, so no value in the result was typed or copied, and
all were read under the same settings. After a setting ahead of the inversion
changed, give it the `picks.json` it made before: the squares are measured again.
Coordinates belong to the orientation they were read in; after a rotation or
mirroring, pick again.

    uv run --no-sync python skills/film-negative/scripts/collect_picks.py roll/ picks/ --out picks.json
    uv run --no-sync python skills/film-negative/scripts/collect_picks.py roll/ picks/ \
        --base-from frames.json --out picks.json

A picks file holds one frame, or several as `{"frames": {"<name>": {...}}}`:

    {"frame": "01.ARW", "preview": 1600, "up": "top", "light": "sun", "searches": 1,
     "squares": [{"label": "M1", "basis": "material", "material": "white paint",
                  "object_id": "van", "x": 1037, "y": 824, "size": 17}, ...]}

`basis` is material, uniform_surface, uncertain or C; x, y is the square's centre
and `size` its side. `preview` says in what picture they were read: the long edge,
in pixels, of a preview of the whole frame, uncropped. All squares of the frame are
in its pixels then, fractions allowed, and are converted here; a square that comes
out larger than ART measures keeps its middle. Without `preview` they are frame
pixels, as they are in the output. `up` is the side of the picture, as the picker saw it, on which
the top of the scene lies: top, right, bottom or left; left out when the picture
does not show it. A frame whose top lies elsewhere stops the collection, with the
`Rotate` that would set it upright: turn it and pick again, or correct `up` when
the picker was wrong. `light` says what lights the subject, in your words; the fit
reads one of them, "sun", for direct sun. What else a file says (reason, content, `level`) is kept.

A frame's capture multiplier `s` is the one its picks file gives, or 1. With
`--base-from` (the `--json` of frame_candidates.py, after you dropped the squares
that are not base) it is the frame's own film-base green over the roll's median,
and `base` in the output is the base at s = 1, for pooled_fit.py's `--base`; a
frame with no base there keeps the `s` of its picks file and must have one.

`moved_mD` is the largest density change of a square against the values its file
had, if any: a square that was moved, a setting that changed, or a wrong number.

It runs on art-mcp's own modules, so use that project's environment, from
`tools/art-mcp`. Nothing but `--out` is written, and that only when every square
was measured. Output is TOON on stdout, as art-axi prints. Exit 0, 1 (failed) or
2 (bad usage).
"""

import argparse
import json
import math
import statistics
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, get_args

from frame_candidates import ensure_open, open_copies, scratch_copy
from orientation import GROUP, rotate_after
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from art_mcp.axi import core
from art_mcp.axi.core import EXIT_FAILED, EXIT_OK, Context, Failure, UsageError, error_output
from art_mcp.axi.output import progress, shown
from art_mcp.axi.state import default_home
from art_mcp.render import export_ops, profile_ops, sampling_ops
from art_mcp.render.errors import RenderError
from art_mcp.render.session import RenderSession
from art_mcp.sampling import DEFAULT_SIZE, MAX_SIZE, MIN_SIZE, SPACES, Spot, SpotValues

PROG = "collect_picks.py"
Basis = Literal["material", "uniform_surface", "uncertain", "C"]
Values = list[float]
UPRIGHT_BY = {"top": 0, "left": 90, "bottom": 180, "right": 270}
"""By the side the top of the scene lies on: the clockwise turn that sets the picture upright."""
emit = core.emit


class Square(BaseModel):
    model_config = ConfigDict(extra="allow")

    basis: Basis
    object_id: str = Field(min_length=1)
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)
    size: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    avg: Values | None = Field(default=None, min_length=3, max_length=3)


class FramePicks(BaseModel):
    model_config = ConfigDict(extra="allow")

    preview: int | None = Field(default=None, gt=0)
    up: Literal["top", "right", "bottom", "left"] | None = None
    light: str = Field(min_length=1)
    s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    searches: int = Field(default=1, ge=0)
    squares: list[Square]


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        usage = " ".join(self.format_usage().split()).removeprefix("usage: ")
        raise UsageError(message, [usage, f"{PROG} --help  (flags)"])


def parser() -> Parser:
    p = Parser(prog=PROG, description=__doc__.split("\n\n")[0], allow_abbrev=False)
    p.add_argument("roll", type=Path, metavar="ROLL", help="the folder of the roll's images")
    p.add_argument("picks", nargs="+", type=Path, metavar="PICKS", help="picks files, or a folder of them (*.json)")
    p.add_argument("--out", type=Path, required=True, metavar="FILE", help="the picks.json to write")
    p.add_argument("--overwrite", action="store_true", help="replace --out when it exists")
    p.add_argument("--base-from", type=Path, metavar="FILE", help="take each frame's s from its base in this file")
    p.add_argument("--space", choices=SPACES, default="working", help="the fit's processing space (default working)")
    p.add_argument("--art-dir", metavar="FOLDER", help="ART's folder (default ART_DIR, PATH, newest install)")
    p.add_argument("--socket", metavar="PATH", help="ART-cli --server socket (default ART_SERVER_SOCKET)")
    p.add_argument("--timeout", type=float, metavar="SECONDS", help="per ART call")
    return p


# ---- what was picked ----


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise UsageError(f"cannot read {path}: {e}") from e


def picked_frames(path: Path) -> dict[str, Any]:
    """The frames of one picks file, by image name, not yet checked."""
    data = read_json(path)
    if isinstance(data, dict) and isinstance(data.get("frames"), dict):
        return data["frames"]
    if isinstance(data, dict) and isinstance(data.get("frame"), str) and "squares" in data:
        return {data["frame"]: {key: value for key, value in data.items() if key != "frame"}}
    raise UsageError(f'{path} is not a picks file: it needs "frame" and "squares", or "frames"')


def read_picks(sources: list[Path]) -> dict[str, FramePicks]:
    files = [f for source in sources for f in (sorted(source.glob("*.json")) if source.is_dir() else [source])]
    if not files:
        raise UsageError(f"no .json files in {', '.join(map(str, sources))}")
    picks, origin = {}, {}
    for file in files:
        for name, frame in picked_frames(file).items():
            if name in picks:
                raise UsageError(f"{name} is in both {origin[name]} and {file}: keep one")
            try:
                picks[name] = FramePicks.model_validate(frame)
            except ValidationError as e:
                first = e.errors()[0]
                where = ".".join(map(str, first["loc"]))
                raise UsageError(f"{file}: {name}: {where}: {first['msg']}") from e
            origin[name] = file
    return picks


def roll_images(roll: Path, picks: dict[str, FramePicks]) -> dict[str, str]:
    """The roll's images by name, which every frame of the picks has to be among."""
    if not roll.is_dir():
        raise UsageError(f"{roll} is not a folder")
    images = {Path(item.path).name: item.path for item in export_ops.folder_items(str(roll), None, None)}
    unknown = [name for name in picks if name not in images]
    if unknown:
        by_stem = {Path(name).stem: name for name in images}
        meant = [by_stem[Path(name).stem] for name in unknown if Path(name).stem in by_stem]
        raise UsageError(
            f"not in {roll}: {' '.join(unknown)}",
            f"name each frame by its file name, extension included: {' '.join(meant)}" if meant else None,
        )
    return images


def in_frame_pixels(session: RenderSession, path: str, pick: FramePicks) -> FramePicks:
    """The picks with their squares in whole frame pixels, whatever picture they were read in."""
    scale = 1.0
    if pick.preview:
        with session.image(path) as wp:
            frame = session.whole_frame(wp)
        scale = max(1.0, max(frame.w, frame.h) / pick.preview)  # a preview is never larger than the frame

    def side(size: float | None) -> int:
        if size is None:
            return DEFAULT_SIZE
        return min(max(round(size * scale), MIN_SIZE), MAX_SIZE) if pick.preview else round(size)

    squares = [
        q.model_copy(update={"x": round(q.x * scale), "y": round(q.y * scale), "size": side(q.size)})
        for q in pick.squares
    ]
    return pick.model_copy(update={"squares": squares, "preview": None})


# ---- the capture multiplier ----


def base_levels(path: Path, space: str) -> tuple[dict[str, float], Values]:
    """Each frame's film-base green over the roll's median, and the base at that median."""
    data = read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("frames"), dict):
        raise UsageError(f"{path} is not the --json of frame_candidates.py")
    if data.get("space") != space:
        raise UsageError(f"{path} was sampled in space {data.get('space')}, the picks in {space}: use one")
    base = {}
    for name, frame in data["frames"].items():
        read = [square["avg"] for square in frame.get("base", []) if square.get("avg")]
        if read:
            base[name] = [statistics.median(values) for values in zip(*read, strict=True)]
    if not base:
        raise UsageError(f"{path} has no base squares")
    if any(value <= 0 for values in base.values() for value in values):
        raise UsageError(f"{path} has a base value of 0 or less")
    green = statistics.median(values[1] for values in base.values())
    s = {name: values[1] / green for name, values in base.items()}
    return s, [statistics.median(values[c] / s[name] for name, values in base.items()) for c in range(3)]


def capture(picks: dict[str, FramePicks], levels: dict[str, float] | None) -> dict[str, tuple[float, str]]:
    """Each frame's `s` and where it comes from."""
    if levels is None:
        return {name: (1.0, "default") if p.s is None else (p.s, "picks") for name, p in picks.items()}
    without = [name for name, p in picks.items() if name not in levels and p.s is None]
    if without:
        raise UsageError(f"no base and no s for {' '.join(without)}: give each an s in its picks file")
    return {name: (levels[name], "base") if name in levels else (p.s, "picks") for name, p in picks.items()}


# ---- the orientation ----


def lying(session: RenderSession, picks: dict[str, FramePicks], images: dict[str, str]) -> list[dict[str, Any]]:
    """The frames whose picker saw the top of the scene on another side than the top."""
    turns = {name: UPRIGHT_BY[p.up] for name, p in picks.items() if p.up not in (None, "top")}
    scratch, failed = scratch_copy(session, [images[name] for name in turns])
    rows = []
    for name, clockwise in turns.items():
        if images[name] in failed:
            rows.append({"name": name, "error": failed[images[name]]})
            continue
        with scratch.image(images[name]) as wp:
            coarse = dict(wp.changes.profile.get(GROUP, {}))
        now, then = coarse.get("Rotate", "0"), rotate_after(coarse, clockwise)
        rows.append({"name": name, "error": f"the scene's top is on the {picks[name].up}: Rotate {now} -> {then}"})
    return rows


# ---- the command ----


def moved(square: Square, avg: Values) -> float | None:
    """The largest density change, in millidensity, against the values the picks file had."""
    if square.avg is None or min(*square.avg, *avg) <= 0:
        return None
    return max(abs(1000 * math.log10(old / new)) for old, new in zip(square.avg, avg, strict=True))


def measured(
    scratch: RenderSession, path: str, pick: FramePicks, space: str
) -> tuple[FramePicks, list[SpotValues]] | str:
    """One frame's picks in frame pixels and the values of their squares, in one go so that the image is opened
    once; or why they can't be read."""
    if not pick.squares:
        return pick, []
    try:
        ensure_open(scratch, path)
        pick = in_frame_pixels(scratch, path, pick)
        spots = [Spot(x=q.x, y=q.y, size=q.size) for q in pick.squares]
        return pick, sampling_ops.sample_spots(scratch, path, spots, space=space, stage="source").spots
    except RenderError as e:
        return str(e)


def run(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    if a.out.exists() and not a.overwrite:
        raise Failure(f"{a.out} exists", "choose a new --out path, or add --overwrite", "exists")
    picks = read_picks(a.picks)
    images = roll_images(a.roll, picks)
    levels, base = base_levels(a.base_from, a.space) if a.base_from else (None, None)
    captures = capture(picks, levels)
    names = [name for name in images if name in picks]
    turned = lying(ctx.session(), picks, images)
    if turned:
        return {"out": None, "written": "nothing: a picker saw these frames lying wrong", "failed": turned}

    scratch = open_copies(ctx.session(), [images[name] for name in names if picks[name].squares])
    reads = profile_ops.run_in_pool(
        scratch, names, lambda name: measured(scratch, images[name], picks[name], a.space),
        progress("sample") if len(names) > 1 else None,
    )  # fmt: skip
    frames, rows, errors = {}, [], []
    for name, read in zip(names, reads, strict=True):
        if isinstance(read, str):
            errors.append({"name": name, "error": read})
            continue
        pick, samples = read
        if any(v.sd is None for v in samples):
            raise Failure("this ART reports no sd for a square, and the fit weighs by it", "update ART", "unsupported")
        s, origin = captures[name]
        kept = pick.model_copy(update={"s": s}).model_dump(exclude_none=True, exclude={"preview"})
        for square, values in zip(kept["squares"], samples, strict=True):
            square.pop("max", None)
            square.update(avg=values.avg, sd=values.sd)
        frames[name] = kept
        count = Counter(q.basis for q in pick.squares)
        change = [m for q, v in zip(pick.squares, samples, strict=True) if (m := moved(q, v.avg)) is not None]
        rows.append({
            "name": name, "light": pick.light, "s": round(s, 4), "s_from": origin, "searches": pick.searches,
            **{b: count[b] for b in get_args(Basis)}, "moved_mD": round(max(change), 1) if change else None,
        })  # fmt: skip
    if errors:
        return {"out": None, "written": "nothing: every square has to be measured", "failed": errors}
    try:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps({"space": a.space, "frames": frames}, indent=1), encoding="utf-8")
    except OSError as e:
        raise Failure(f"cannot write {a.out}: {e}", code="render_failed") from e
    return {
        "out": shown(a.out.resolve()),
        "space": a.space,
        **({"base": ",".join(f"{v:.1f}" for v in base)} if base else {}),
        "frames": rows,
        "without_picks": [name for name in images if name not in picks],
        "up_not_said": [name for name in names if picks[name].up is None],
        "failed": [],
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
    except RenderError as e:
        failure = core.failure_from(e, None)
    except Failure as e:
        failure = e
    emit(error_output(failure))
    return failure.exit_code


if __name__ == "__main__":
    sys.exit(main())
