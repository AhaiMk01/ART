"""Metadata operation: inspect_image, inspect_images, and the summary open_image returns."""

import re
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from art_mcp.backend import BackendError, BackendTimeout, BackendUnsupported
from art_mcp.frame import Rect
from art_mcp.metadata import (
    ImageMetadata,
    ImagesMetadata,
    InvalidTag,
    Metadata,
    MetadataProblem,
    check_paths,
    check_tags,
    read_items,
    read_metadata,
)
from art_mcp.render.errors import RenderError, render_error
from art_mcp.render.session import RenderSession


class MetadataSummary(BaseModel):
    camera: str | None
    """Make and model, e.g. "SONY ILCE-7M3"."""
    lens: str | None
    capture_date: str | None
    width: int | None
    height: int | None


def summarize(m: Metadata) -> MetadataSummary:
    camera = " ".join(part for part in (m.make, m.model) if part)
    return MetadataSummary(
        camera=camera or None,
        lens=m.lens,
        capture_date=m.capture_date,
        width=m.width,
        height=m.height,
    )


def _text(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip(" -"):
        return None
    return value.strip()


def _date(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return re.sub(r"^(\d{4}):(\d\d):(\d\d)[ T]", r"\1-\2-\3T", value.strip())


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _positive(value: Any) -> float | None:
    n = _number(value)
    return n if n is not None and n > 0 else None


def _positive_int(value: Any) -> int | None:
    n = _number(value)
    return int(n) if n is not None and n > 0 and n == int(n) else None


def _match_tag(meta: dict[str, Any], tag: str) -> tuple[bool, Any]:
    """Match an exiftool-style tag name (e.g. ``Software``, ``EXIF:Software``,
    or full Exiv2 key ``Exif.Image.Software``) against ``get-metadata`` keys."""
    if tag in meta:
        return True, meta[tag]
    short = tag.rsplit(":", 1)[-1].casefold()
    for key, value in meta.items():
        if key.casefold() == short or key.rsplit(".", 1)[-1].casefold() == short:
            return True, value
    return False, None


def parse_art_metadata(
    meta: dict[str, Any],
    info: dict[str, Any] | None = None,
    tags: Sequence[str] = (),
) -> Metadata:
    """Build a ``Metadata`` from ServerCore ``get-metadata`` (and optional
    ``get-info``) dicts, matching ``metadata.parse`` semantics."""
    info = info or {}
    extra: dict[str, Any] = {}
    for tag in tags:
        found, value = _match_tag(meta, tag)
        if found:
            extra[tag] = value

    iso = _positive_int(
        meta.get("Exif.Photo.ISOSpeedRatings")
        if meta.get("Exif.Photo.ISOSpeedRatings") is not None
        else meta.get("Exif.Photo.PhotographicSensitivity")
    ) or _positive_int(info.get("iso"))
    width = (
        _positive_int(meta.get("Exif.Image.ImageWidth"))
        or _positive_int(meta.get("Exif.Photo.PixelXDimension"))
        or _positive_int(info.get("source_width"))
    )
    height = (
        _positive_int(meta.get("Exif.Image.ImageLength"))
        or _positive_int(meta.get("Exif.Photo.PixelYDimension"))
        or _positive_int(info.get("source_height"))
    )
    orientation = _positive_int(meta.get("Exif.Image.Orientation"))
    if orientation is not None and not 1 <= orientation <= 8:
        orientation = None

    return Metadata(
        make=_text(meta.get("Exif.Image.Make")) or _text(info.get("make")),
        model=_text(meta.get("Exif.Image.Model")) or _text(info.get("model")),
        lens=(
            _text(meta.get("Exif.Photo.LensModel"))
            or _text(meta.get("Exif.Photo.Lens"))
            or _text(info.get("lens"))
        ),
        iso=iso,
        shutter_seconds=_positive(meta.get("Exif.Photo.ExposureTime")) or _positive(info.get("shutter_s")),
        aperture=_positive(meta.get("Exif.Photo.FNumber")) or _positive(info.get("f_number")),
        focal_length_mm=_positive(meta.get("Exif.Photo.FocalLength")) or _positive(info.get("focal_length_mm")),
        capture_date=_date(meta.get("Exif.Photo.DateTimeOriginal") or meta.get("Exif.Image.DateTime")),
        width=width,
        height=height,
        orientation=orientation,
        tags=extra,
    )


def read_backend_metadata(session: RenderSession, image: Path, tags: Sequence[str] = ()) -> Metadata:
    """Read metadata via ServerCore ``get-metadata --no-edits`` (+ ``get-info``)."""
    try:
        check_tags(tags)
    except InvalidTag as e:
        raise render_error("invalid_tag", str(e)) from e
    try:
        with session.backend.session(image) as eng:
            eng.run("open", str(image))
            meta = eng.run("get-metadata", "--no-edits")
            try:
                info = eng.run("get-info")
            except BackendError:
                info = {}
    except BackendUnsupported as e:
        raise render_error("metadata_unavailable", str(e)) from e
    except BackendTimeout as e:
        raise render_error("timeout", str(e)) from e
    except BackendError as e:
        raise render_error("metadata_failed", str(e)) from e
    return parse_art_metadata(meta, info, tags)


def inspect_image(session: RenderSession, path: str, tags: list[str] | None = None) -> Metadata:
    with session.image(path) as wp:
        image = wp.image
        try:
            frame = session.whole_frame(wp)
        except RenderError:
            frame = None  # the metadata is still worth returning
    if session.exiftool is not None:
        try:
            metadata = read_metadata(session.exiftool, image, tags or [])
        except MetadataProblem as e:
            raise render_error(e.code, e.message) from e  # type: ignore[arg-type]
    else:
        metadata = read_backend_metadata(session, image, tags or [])
    if frame is not None:
        metadata.frame_width, metadata.frame_height = frame.w, frame.h
    return metadata


def inspect_images(
    session: RenderSession,
    paths: list[str],
    tags: list[str] | None = None,
    frame: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
) -> ImagesMetadata:
    """``inspect_image`` for every path in ``paths``, each of which must be
    open. Uses one exiftool run when exiftool is configured, otherwise reads
    each open image via libART ``get-metadata``. A problem with the call as a
    whole fails it; a problem with one image is that image's ``error`` and the
    others still come back. Frame size is measured with ``frame`` via
    ``get-info`` (cached), else left null. ``on_progress(done, total)`` is
    called as each frame is measured."""
    check_paths(paths, render_error)
    tag_list = tags or []
    try:
        check_tags(tag_list)
    except InvalidTag as e:
        raise render_error("invalid_tag", str(e)) from e

    targets: list[Path | str] = []
    for path in paths:
        try:
            with session.image(path) as wp:
                targets.append(wp.image)
        except RenderError as e:
            targets.append(str(e))

    if session.exiftool is not None:
        try:
            result = read_items(session.exiftool, paths, targets, tag_list)
        except MetadataProblem as e:
            raise render_error(e.code, e.message) from e  # type: ignore[arg-type]
    else:
        items: list[ImageMetadata] = []
        for path, target in zip(paths, targets, strict=True):
            if isinstance(target, str):
                items.append(ImageMetadata(path=path, metadata=None, error=target))
                continue
            try:
                md = read_backend_metadata(session, target, tag_list)
            except RenderError as e:
                if e.code in ("metadata_unavailable", "invalid_tag", "timeout"):
                    raise
                items.append(ImageMetadata(path=path, metadata=None, error=str(e)))
            else:
                items.append(ImageMetadata(path=path, metadata=md, error=None))
        result = ImagesMetadata(items=items, failed=sum(i.error is not None for i in items))

    if frame:
        measured = [(p, i.metadata) for p, i in zip(paths, result.items, strict=True) if i.metadata]
        measure_frames(session, measured, on_progress)
    return result


def measure_frames(
    session: RenderSession, images: list[tuple[str, Metadata]], on_progress: Callable[[int, int], None] | None
) -> None:
    """Set the frame size of each ``(path, metadata)`` via ``get-info``; left
    null when ART can't measure it."""

    def measure(path: str) -> Rect | None:
        try:
            with session.image(path) as wp:
                return session.whole_frame(wp)
        except (RenderError, OSError):
            return None  # the metadata is still worth returning

    done = 0
    with ThreadPoolExecutor(max_workers=session.max_workers) as pool:
        futures = {pool.submit(measure, path): metadata for path, metadata in images}
        for future in as_completed(futures):
            frame = future.result()
            if frame is not None:
                futures[future].frame_width, futures[future].frame_height = frame.w, frame.h
            done += 1
            if on_progress:
                on_progress(done, len(images))
