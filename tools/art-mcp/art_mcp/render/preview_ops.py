"""Preview operation: render_preview."""

import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

from art_mcp import keyfile
from art_mcp import ops as shared_ops
from art_mcp.backend import ArtBackend
from art_mcp.concurrency import image_key
from art_mcp.frame import Rect, region_rect
from art_mcp.marks import Mark, check_marks, draw_marks, labels_of, save_jpeg
from art_mcp.profile import crop_rect
from art_mcp.render.errors import RenderError, render_error
from art_mcp.render.export_ops import move_over
from art_mcp.render.session import RenderSession
from art_mcp.sampling import UNSUPPORTED_STAGE

PREVIEW_STAGES = ("display", "converted")

PREVIEW_SIZE = 1024
MAX_PREVIEW_SIZE = 2576
"""Claude downscales images with a longer edge above this."""
OUTPUT_SUFFIXES = (".jpg", ".jpeg")
MAX_PREVIEW_PATHS = 16
"""The most images one render_preview call takes: with ``inline`` each is an
image in the reply, about a thousand tokens each at the default size."""


class Region(BaseModel):
    """Image fractions (0 to 1)."""

    x: float
    y: float
    w: float
    h: float

    def inside_image(self) -> bool:
        eps = 1e-9
        return (
            self.x >= 0 and self.y >= 0 and self.w > 0 and self.h > 0
            and self.x + self.w <= 1 + eps and self.y + self.h <= 1 + eps
        )  # fmt: skip


class ZoomTile(BaseModel):
    # label: the mark's label or number; window: the frame pixels the tile
    # shows; left, top, size: the tile's place in the JPEG (size px square).
    label: str
    window: dict[str, int]
    left: int
    top: int
    size: int


class FramePreview(BaseModel):
    path: str
    """JPEG file; open it to look at the preview."""
    max_size: int
    width: int | None = None
    height: int | None = None
    # The JPEG's size in pixels; `shown` the frame pixels it shows.
    shown: dict[str, int] | None = None
    warnings: list[str] = []
    """Marks not drawn or maybe misplaced; art-cli's warnings."""


class Preview(FramePreview):
    tiles: list[ZoomTile] | None = None
    # With zoom: one tile per mark, in request order.


class PreviewItem(BaseModel):
    path: str
    """The image's path as requested."""
    preview_path: str | None = None
    """JPEG file of its preview; left out when this image failed."""
    width: int | None = None
    height: int | None = None
    shown: dict[str, int] | None = None
    warnings: list[str] | None = None
    error: str | None = None
    """`<code>: <message>` when this image failed (the others still render);
    left out otherwise."""


class PreviewBatch(BaseModel):
    items: list[PreviewItem]
    """One per requested path, in request order."""
    failed: int


class PreviewOutput(BaseModel):
    """With `path`: `path`, `max_size` and `warnings` of that preview; with
    `paths`: `items` and `failed`."""

    # Only the published shape of the result: the tool builds its own from
    # ``Preview`` or ``PreviewBatch``, and this one lets the schema allow both.
    path: str | None = None
    max_size: int | None = None
    width: int | None = None
    height: int | None = None
    shown: dict[str, int] | None = None
    tiles: list[dict[str, Any]] | None = None  # as `Preview.tiles`, left loose to keep the schema small
    warnings: list[str] | None = None
    items: list[PreviewItem] | None = None
    failed: int | None = None


def check_preview_call(
    path: str | None,
    paths: list[str] | None,
    output: str | None,
    overwrite: bool,
    marks: list[Mark] | None,
) -> None:
    """The checks of a render_preview call that need no image: exactly one of
    ``path`` and ``paths`` (1 to ``MAX_PREVIEW_PATHS`` entries), and nothing
    that only fits one image (``marks``, ``output``, ``overwrite``) with
    ``paths``."""
    if (path is None) == (paths is None):
        raise render_error("out_of_range", "give path or paths" + (", not both" if path is not None else ""))
    if paths is None:
        return
    if not paths:
        raise render_error("out_of_range", "paths is empty")
    if len(paths) > MAX_PREVIEW_PATHS:
        raise render_error(
            "out_of_range", f"paths has {len(paths)} entries; the most one call takes is {MAX_PREVIEW_PATHS}"
        )
    for name, given in (("marks", marks), ("output", output), ("overwrite", overwrite or None)):
        if given:
            raise render_error(
                "out_of_range", f"{name} goes with one `path`, not `paths` (a batch has no single {name})"
            )


def render_previews(
    session: RenderSession,
    paths: list[str],
    max_size: int = PREVIEW_SIZE,
    region: Region | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> PreviewBatch:
    """A preview of each of ``paths`` (the call is already checked by
    ``check_preview_call``), up to ``session.cli.max_processes`` at once;
    ``on_progress(done, total)`` is called as each finishes. An image that
    can't be rendered (not open, a render error) is its item's error and the
    others still come back; a ``max_size`` or ``region`` that is wrong fails
    the call before anything renders."""
    check_size_and_region(max_size, region)
    items = [PreviewItem(path=p) for p in paths]

    def run(item: PreviewItem) -> None:
        done = render_preview(session, item.path, max_size, region)
        item.preview_path, item.width, item.height, item.shown = done.path, done.width, done.height, done.shown
        item.warnings = done.warnings or None

    done = 0
    with ThreadPoolExecutor(max_workers=session.max_workers) as pool:
        futures = {pool.submit(run, item): item for item in items}
        for future in as_completed(futures):
            try:
                future.result()
            except RenderError as e:
                futures[future].error = str(e)
            except OSError as e:
                futures[future].error = f"render_failed: {e}"
            done += 1
            if on_progress:
                on_progress(done, len(items))
    return PreviewBatch(items=items, failed=sum(item.error is not None for item in items))


def check_size_and_region(max_size: int, region: Region | None) -> None:
    """``out_of_range`` for a ``max_size`` outside 1 to ``MAX_PREVIEW_SIZE``
    or a region outside the image."""
    if not 1 <= max_size <= MAX_PREVIEW_SIZE:
        raise render_error("out_of_range", f"max_size must be 1 to {MAX_PREVIEW_SIZE}")
    if region is not None and not region.inside_image():
        raise render_error(
            "out_of_range",
            "region x, y, w, h are fractions of the image: x, y >= 0, w, h > 0, "
            "x + w <= 1 and y + h <= 1",
        )


def render_jpeg(
    session: RenderSession,
    image: Path,
    profile_text: str,
    max_size: int,
    *,
    shown: Rect | None = None,
) -> tuple[Path, list[str]]:
    """Render ``image`` with the complete profile ``profile_text`` to a new
    JPEG in the previews folder, its long edge at most ``max_size``; the
    caller removes the file. When ``shown`` is given, renders that frame
    rectangle; otherwise uses the profile's enabled ``[Crop]`` or the whole
    frame. Returns the JPEG and any backend warnings."""
    with session.backend.session(image) as eng:
        session.apply_profile_text(eng, image, profile_text)
        area = shown
        if area is None:
            profile = keyfile.loads(profile_text)
            x, y, w, h = crop_rect(profile)
            if profile.get("Crop", {}).get("Enabled") == "true" and x >= 0 and y >= 0 and w > 0 and h > 0:
                area = Rect(x, y, w, h)
            else:
                info = session.run_on(eng, "get-info")
                size = shared_ops.extract_frame_size(info)
                if size is None:
                    raise render_error("render_failed", f"ART get-info returned invalid frame size: {info!r}")
                area = Rect(0, 0, *size)
        return render_area(session, eng, area, max_size)


def render_area(session: RenderSession, eng: ArtBackend, area: Rect, max_size: int) -> tuple[Path, list[str]]:
    """Render the frame rectangle ``area`` of the image open on ``eng``, with
    the profile applied there, to a new JPEG, its long edge at most
    ``max_size``; the caller removes the file. Returns it and any warnings."""
    output = session.previews.new_file("preview", ".jpg")
    try:
        scale = min(1.0, max_size / max(area.w, area.h))
        reply = session.run_on(
            eng,
            "preview",
            str(output),
            "--scale",
            format(scale, ".9g"),
            "--crop",
            f"{area.x},{area.y},{area.w},{area.h}",
        )
        if not output.is_file():
            raise render_error("render_failed", f"ART wrote no preview to {output}")
        raw_warnings = reply.get("warnings")
        warnings = [str(w) for w in raw_warnings] if isinstance(raw_warnings, list) else []
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return output, warnings


def check_output(output: str, image: Path, overwrite: bool) -> Path:
    """The file a preview is to be written to: ``output`` must be an absolute
    path naming a ``.jpg`` in a folder that exists (``out_of_range``,
    ``not_found``), must not be ``image`` itself, and must not exist yet unless
    ``overwrite`` (``exists``). Checked before anything renders."""
    given = Path(output)
    if not given.is_absolute():
        raise render_error("out_of_range", f"output must be an absolute path to a .jpg file, not {output!r}")
    if given.suffix.lower() not in OUTPUT_SUFFIXES:
        raise render_error("out_of_range", f"output must be a .jpg file, not {given.name!r}")
    dest = given.resolve()
    if not dest.parent.is_dir():
        raise render_error("not_found", f"folder {dest.parent} does not exist")
    if image_key(dest) == image_key(image.resolve()):
        raise render_error("exists", f"{dest} is the image itself; write the preview to another file")
    if dest.exists() and not overwrite:
        raise render_error("exists", f"{dest} already exists; pass overwrite=true to replace it")
    return dest


def place_output(rendered: Path, dest: Path, overwrite: bool) -> None:
    """Move the rendered preview ``rendered`` to ``dest`` (``check_output``'s
    answer) and leave nothing of it in the previews folder. Without
    ``overwrite`` the file is created exclusively, so a file that appeared
    since the check is not replaced either (``exists``)."""
    try:
        if overwrite:
            move_over(rendered, dest)
        else:
            try:
                target = dest.open("xb")
            except FileExistsError as e:
                raise render_error("exists", f"{dest} already exists; pass overwrite=true to replace it") from e
            try:
                with target, rendered.open("rb") as source:
                    shutil.copyfileobj(source, target)
            except BaseException:
                dest.unlink(missing_ok=True)  # no half a file is left behind
                raise
    except OSError as e:
        raise render_error("render_failed", f"cannot write {dest}: {e}") from e
    finally:
        rendered.unlink(missing_ok=True)


def render_preview(
    session: RenderSession,
    path: str,
    max_size: int = PREVIEW_SIZE,
    region: Region | None = None,
    output: str | None = None,
    overwrite: bool = False,
    marks: list[Mark] | None = None,
    stage: str = "display",
    zoom: bool = False,
) -> Preview:
    check_size_and_region(max_size, region)
    marks = marks or []
    if zoom and (not marks or stage != "display" or region is not None):
        raise render_error("out_of_range", "zoom needs marks, stage display and no region, with one `path`")
    if stage not in PREVIEW_STAGES:
        raise render_error("out_of_range", f"stage must be one of {', '.join(PREVIEW_STAGES)}")
    if stage != "display":
        if marks:
            raise render_error("out_of_range", "marks go with stage display")
        return render_stage_view(session, path, stage, max_size, region, output, overwrite)
    check_marks(marks, None, render_error)
    dest = check_output(output, Path(path), overwrite) if output is not None else None
    warnings: list[str] = []
    tiles: list[ZoomTile] | None = None
    with session.image(path) as wp:
        shown = session.frame_of(wp)
        if region is not None:
            shown = region_rect(shown, x=region.x, y=region.y, w=region.w, h=region.h)
        if marks:
            whole = session.whole_frame(wp)
            check_marks(marks, (whole.w, whole.h), render_error)
        if zoom:
            windows = zoom_windows(marks, shown)
            pieces, warnings = render_windows(session, wp.image, keyfile.dumps(wp.changes.profile), windows, shown)
            rendered, tiles = zoom_sheet(session, pieces, marks, windows)
        else:
            rendered, warnings = render_jpeg(
                session, wp.image, keyfile.dumps(wp.changes.profile), max_size, shown=shown
            )
            if marks:
                warnings = mark_rendering(rendered, marks, shown) + warnings
    if dest is not None:
        place_output(rendered, dest, overwrite)
        rendered = dest
    width, height = jpeg_size(rendered)
    return Preview(
        path=str(rendered), max_size=max_size, width=width, height=height,
        shown=None if zoom else shown_of(shown), tiles=tiles, warnings=warnings,
    )  # fmt: skip


def render_stage_view(
    session: RenderSession,
    path: str,
    stage: str,
    max_size: int,
    region: Region | None,
    output: str | None,
    overwrite: bool,
) -> Preview:
    """The film pipeline's own data at ``stage`` as a JPEG (``stage-stats --preview``):
    converted through the sRGB curve, no colour management, crop applied;
    ``region`` is a fraction of the cropped frame."""
    dest = check_output(output, Path(path), overwrite) if output is not None else None
    box = None if region is None else (region.x, region.y, min(region.x + region.w, 1.0), min(region.y + region.h, 1.0))
    with session.image(path) as wp:
        shown = session.frame_of(wp)
        if region is not None:
            shown = region_rect(shown, x=region.x, y=region.y, w=region.w, h=region.h)
        rendered = session.previews.new_file("stage", ".jpg")
        try:
            args = [
                "--stage", stage,
                "--bins", "2",
                "--maxsize", str(max_size),
                "--preview", str(rendered),
            ]
            if box is not None:
                args += ["--region", ",".join(format(v, ".9g") for v in box)]
            with session.backend.session(wp.image) as eng:
                session.apply_profile_text(eng, wp.image, keyfile.dumps(wp.changes.profile))
                try:
                    reply = session.run_on(eng, "stage-stats", *args)
                except RenderError as e:
                    if e.code == "unsupported":
                        raise render_error("unsupported", UNSUPPORTED_STAGE) from e
                    raise
            if not rendered.is_file():
                raise render_error("unsupported", UNSUPPORTED_STAGE)
            raw_warnings = reply.get("warnings")
            warnings = [str(w) for w in raw_warnings] if isinstance(raw_warnings, list) else []
        except BaseException:
            rendered.unlink(missing_ok=True)
            raise
    if dest is not None:
        place_output(rendered, dest, overwrite)
        rendered = dest
    width, height = jpeg_size(rendered)
    return Preview(
        path=str(rendered), max_size=max_size, width=width, height=height, shown=shown_of(shown), warnings=warnings
    )


def shown_of(area: Rect) -> dict[str, int]:
    """``area`` as the {x, y, w, h} a result carries (a plain object keeps the schema small)."""
    return {"x": area.x, "y": area.y, "w": area.w, "h": area.h}


def jpeg_size(path: Path) -> tuple[int | None, int | None]:
    """The pixel size of the JPEG ``path``; (None, None) if it can't be read
    (art-cli writes a decodable JPEG; a stand-in that doesn't has no size)."""
    try:
        with Image.open(path) as image:
            return image.size
    except (OSError, ValueError, Image.DecompressionBombError):
        return None, None


SAME_IN_PARTS = frozenset({
    "Crop", "Exposure", "Film Negative", "Print Projection", "Sharpening", "ToneCurve", "White Balance",
})  # fmt: skip
"""The tools that render a part of the frame as they render the whole of it. Local
contrast, denoise, the tone equalizer and grain do not; a tool that is not known to
is not listed."""
ZOOM_TILE = 320
"""Side in pixels of one tile of a zoom sheet."""
ZOOM_COLUMNS = 4
ZOOM_GAP = 6
ZOOM_CAPTION = 20
ZOOM_MIN_WINDOW = 160
ZOOM_WINDOW_PER_SIZE = 8


def zoom_window(mark: Mark, area: Rect) -> Rect:
    """The frame pixels a mark's tile shows: a square of about
    ``max(8 * size, 160)`` centred on the mark, moved (then cut) to lie in
    ``area``."""
    side = min(max(ZOOM_WINDOW_PER_SIZE * mark.size, ZOOM_MIN_WINDOW), area.w, area.h)
    x = min(max(mark.x - side // 2, area.x), area.x + area.w - side)
    y = min(max(mark.y - side // 2, area.y), area.y + area.h - side)
    return Rect(x, y, side, side)


def zoom_windows(marks: list[Mark], area: Rect) -> list[Rect]:
    """Each mark's window; a mark centre outside ``area`` is ``out_of_range``."""
    for number, mark in enumerate(marks, 1):
        if not (area.x <= mark.x < area.x + area.w and area.y <= mark.y < area.y + area.h):
            raise render_error(
                "out_of_range",
                f"mark {number} ({mark.x}, {mark.y}) is outside the previewed area "
                f"(x {area.x}, y {area.y}, w {area.w}, h {area.h} in frame pixels)",
            )
    return [zoom_window(mark, area) for mark in marks]


def render_windows(
    session: RenderSession, image: Path, profile_text: str, windows: list[Rect], area: Rect
) -> tuple[list[Image.Image], list[str]]:
    """The pictures of ``windows``, one frame pixel per pixel, and any
    warnings: cut from one render of ``area``, or each rendered by itself when
    that is less work and shows the same."""
    enabled = {name for name, keys in keyfile.loads(profile_text).items() if keys.get("Enabled") == "true"}
    apart = enabled <= SAME_IN_PARTS and sum(w.w * w.h for w in windows) < area.w * area.h

    def render(eng: ArtBackend, rect: Rect) -> tuple[Image.Image, list[str]]:
        rendered, warnings = render_area(session, eng, rect, max(rect.w, rect.h))
        try:
            with Image.open(rendered) as opened:
                return opened.convert("RGB"), warnings
        except (OSError, ValueError, Image.DecompressionBombError) as e:
            raise render_error("render_failed", f"cannot read the image: {e}") from e
        finally:
            rendered.unlink(missing_ok=True)

    with session.backend.session(image) as eng:
        session.apply_profile_text(eng, image, profile_text)
        if apart:
            done = [render(eng, window) for window in windows]
            return [piece for piece, _ in done], list(dict.fromkeys(w for _, warnings in done for w in warnings))
        source, warnings = render(eng, area)
    across, down = source.width / area.w, source.height / area.h
    pieces = [
        source.crop((
            round((w.x - area.x) * across), round((w.y - area.y) * down),
            round((w.x - area.x + w.w) * across), round((w.y - area.y + w.h) * down),
        ))
        for w in windows
    ]  # fmt: skip
    return pieces, warnings


def zoom_sheet(
    session: RenderSession, pieces: list[Image.Image], marks: list[Mark], windows: list[Rect]
) -> tuple[Path, list[ZoomTile]]:
    """A JPEG sheet of tiles, one per mark in request order, each the picture
    of its window with the mark's square drawn and a caption under it (upscaled
    with nearest neighbour so single pixels stay visible), and the tiles'
    places; the caller removes the file."""
    columns = min(ZOOM_COLUMNS, len(marks))
    rows = -(-len(marks) // columns)
    cell_h = ZOOM_TILE + ZOOM_CAPTION
    sheet = Image.new(
        "RGB",
        (columns * ZOOM_TILE + (columns + 1) * ZOOM_GAP, rows * cell_h + (rows + 1) * ZOOM_GAP),
        (40, 40, 40),
    )
    font = ImageFont.load_default(size=14)
    draw = ImageDraw.Draw(sheet)
    tiles: list[ZoomTile] = []
    for index, (piece, mark, window, label) in enumerate(zip(pieces, marks, windows, labels_of(marks), strict=True)):
        grow = ZOOM_TILE > piece.width
        tile = piece.resize((ZOOM_TILE, ZOOM_TILE), Image.NEAREST if grow else Image.BOX)
        draw_marks(tile, [mark.model_copy(update={"label": label})], window)
        left = ZOOM_GAP + (index % columns) * (ZOOM_TILE + ZOOM_GAP)
        top = ZOOM_GAP + (index // columns) * (cell_h + ZOOM_GAP)
        sheet.paste(tile, (left, top))
        draw.text(
            (left, top + ZOOM_TILE + 2),
            f"{label}: ({mark.x},{mark.y}) {mark.size}px  x{window.x} y{window.y} w{window.w}",
            fill=(255, 255, 255), font=font,
        )  # fmt: skip
        tiles.append(ZoomTile(label=label, window=shown_of(window), left=left, top=top, size=ZOOM_TILE))
    rendered = session.previews.new_file("preview", ".jpg")
    try:
        save_jpeg(sheet, rendered)
    except OSError as e:
        rendered.unlink(missing_ok=True)
        raise render_error("render_failed", str(e)) from e
    return rendered, tiles


def mark_rendering(rendered: Path, marks: list[Mark], shown: Rect) -> list[str]:
    """Draw ``marks`` on the rendered preview ``rendered``, which shows the
    ``shown`` area of the frame; its warnings. A rendering that can't be read
    or marked is ``render_failed`` and the file is removed."""
    return shared_ops.mark_preview_file(rendered, marks, shown, render_error, unlink_on_error=True)
