"""Metadata operation: inspect_image, inspect_images, and the summary open_image returns."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from pydantic import BaseModel

from art_mcp import keyfile
from art_mcp import ops as shared_ops
from art_mcp.backend import BackendError, BackendTimeout, BackendUnsupported
from art_mcp.concurrency import image_key
from art_mcp.frame import Rect
from art_mcp.metadata import ImagesMetadata, Metadata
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


def read_backend_metadata(
    session: RenderSession,
    image: Path,
    tags: Sequence[str] = (),
    *,
    profile_text: str | None = None,
) -> Metadata:
    """Read metadata via ServerCore ``get-metadata --no-edits`` (+ ``get-info``).

    When ``profile_text`` is provided, applies that working-profile snapshot on
    the engine session before ``get-info`` so ``resolved_input_trc`` reflects
    in-memory edits while EXIF metadata from ``get-metadata --no-edits`` stays
    independent.
    """
    tag_list = shared_ops.validate_metadata_tags(tags, render_error)
    try:
        with session.backend.session(image) as eng:
            eng.run("open", str(image))
            meta = eng.run("get-metadata", "--no-edits")
            try:
                if profile_text is not None:
                    session.apply_profile_text(eng, image, profile_text, open_image=False)
                info = eng.run("get-info")
            except BackendTimeout:
                raise
            except RenderError as e:
                if e.code == "timeout":
                    raise
                info = {}
            except BackendError:
                info = {}
    except BackendUnsupported as e:
        raise render_error("metadata_unavailable", str(e)) from e
    except BackendTimeout as e:
        raise render_error("timeout", str(e)) from e
    except BackendError as e:
        raise render_error("metadata_failed", str(e)) from e
    return shared_ops.build_metadata(meta, info, tag_list, render_error)


def inspect_image(session: RenderSession, path: str, tags: list[str] | None = None) -> Metadata:
    with session.image(path) as wp:
        image = wp.image
        profile_text = keyfile.dumps(wp.changes.profile)
        try:
            frame = session.whole_frame(wp)
        except RenderError:
            frame = None  # the metadata is still worth returning
    metadata = read_backend_metadata(session, image, tags or [], profile_text=profile_text)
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
    ``get-info`` with the active working profile applied). A problem with the
    call as a whole fails it; a problem with one image is that image's
    ``error`` and the others still come back. Frame size is measured with
    ``frame`` via ``get-info`` (cached), else left null.
    ``on_progress(done, total)`` is called as each frame is measured."""

    def resolve(path: str) -> tuple[str, tuple[Path, str]] | str:
        try:
            with session.image(path) as wp:
                return image_key(wp.image), (wp.image, keyfile.dumps(wp.changes.profile))
        except RenderError as e:
            return str(e)

    result = shared_ops.collect_images_metadata(
        paths,
        tags,
        resolve_target=resolve,
        read_one=lambda target, tag_list: read_backend_metadata(
            session, target[0], tag_list, profile_text=target[1]
        ),
        is_fatal=lambda e: isinstance(e, RenderError) and e.code in ("metadata_unavailable", "invalid_tag", "timeout"),
        error=render_error,
        error_types=(RenderError,),
    )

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
