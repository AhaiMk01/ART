"""Metadata operation: inspect_image, inspect_images, and the summary open_image returns."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from pydantic import BaseModel

from art_mcp.backend import BackendError, BackendTimeout, BackendUnsupported
from art_mcp.concurrency import image_key
from art_mcp.frame import Rect
from art_mcp.metadata import (
    ImageMetadata,
    ImagesMetadata,
    InvalidTag,
    Metadata,
    check_paths,
    check_tags,
    parse_art_metadata,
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
    open. Reads each unique open image once via ServerCore ``get-metadata`` (+
    ``get-info``). A problem with the call as a whole fails it; a problem with
    one image is that image's ``error`` and the others still come back. Frame
    size is measured with ``frame`` via ``get-info`` (cached), else left null.
    ``on_progress(done, total)`` is called as each frame is measured."""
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

    cached: dict[str, Metadata | str] = {}
    items: list[ImageMetadata] = []
    for path, target in zip(paths, targets, strict=True):
        if isinstance(target, str):
            items.append(ImageMetadata(path=path, metadata=None, error=target))
            continue
        key = image_key(target)
        if key not in cached:
            try:
                cached[key] = read_backend_metadata(session, target, tag_list)
            except RenderError as e:
                if e.code in ("metadata_unavailable", "invalid_tag", "timeout"):
                    raise
                cached[key] = str(e)
        found = cached[key]
        if isinstance(found, Metadata):
            items.append(ImageMetadata(path=path, metadata=found.model_copy(deep=True), error=None))
        else:
            items.append(ImageMetadata(path=path, metadata=None, error=found))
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
