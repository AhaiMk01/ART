"""Shared backend-agnostic core operations used by both Render and Live servers.

Every helper here is free of MCP transport types and takes an ``error``
factory ``(code, message) -> Exception`` (``render_error`` in Render,
``live_error`` in Live) so both servers share one implementation of profile
reading/editing, Film Negative estimation, spot sampling, preview statistics,
mark overlays, and metadata inspection while preserving their exact error
codes and contracts.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from art_mcp import keyfile
from art_mcp.filmnegative import Estimate, SamplingUnsupported, estimate_for
from art_mcp.frame import Rect
from art_mcp.keyfile import KeyFile
from art_mcp.marks import Mark, mark_file
from art_mcp.metadata import (
    ImageMetadata,
    ImagesMetadata,
    InvalidTag,
    Metadata,
    check_paths,
    check_tags,
    parse_art_metadata,
)
from art_mcp.profile import (
    Conflict as EditConflict,
)
from art_mcp.profile import (
    EditResult,
    ProfileView,
    UnknownKey,
    WorkingChanges,
    check_groups,
    crop_problem,
    edit_result,
    edit_warnings,
    read_format,
)
from art_mcp.sampling import (
    UNSUPPORTED_STAGE,
    ImageStats,
    RegionTooSmall,
    SpotSamples,
    StageUnsupported,
    covering,
    merge_planned,
    parse_spots_reply,
    plan_runs,
)
from art_mcp.sampling import (
    image_stats as compute_stats,
)
from art_mcp.schema import (
    AdjustmentError,
    Adjustments,
    AdjustmentsArg,
    RawEdit,
    parse_adjustments,
)

ErrorFactory = Callable[[str, str], Exception]


# -- Reply parsing & frame geometry -----------------------------------------


def extract_frame_size(info: Any) -> tuple[int, int] | None:
    """Return ``(full_width, full_height)`` from a ``get-info`` reply dict,
    or ``None`` if valid positive integer dimensions are absent."""
    if not isinstance(info, dict):
        return None
    width, height = info.get("full_width"), info.get("full_height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return (width, height)
    return None


def parse_params_reply(
    reply: Any,
    error: ErrorFactory,
    *,
    bad_code: str = "render_failed",
    verb: str = "get-params",
) -> KeyFile:
    """Validate and parse a ``{"params": "<.arp text>"}`` reply from ART."""
    if not isinstance(reply, dict) or not isinstance(reply.get("params"), str):
        raise error(bad_code, f"unexpected {verb} reply from ART: {reply!r:.300}")
    try:
        return keyfile.loads(reply["params"])
    except ValueError as e:
        raise error(bad_code, f"unexpected {verb} text from ART: {e}") from e


# -- Profile reading & editing ----------------------------------------------


def build_profile_view(
    profile: KeyFile,
    groups: list[str] | None,
    changed_only: bool,
    get_default: Callable[[], KeyFile],
    error: ErrorFactory,
) -> ProfileView:
    """Build a ``ProfileView`` for ``profile``, validating ``groups`` before
    resolving the default profile for ``changed_only``."""
    try:
        if groups is not None:
            check_groups(profile, groups)
        default = get_default() if changed_only else None
        return read_format(profile, groups=groups, default=default)
    except UnknownKey as e:
        raise error("unknown_key", str(e)) from e


def estimate_film_negative(
    adjustments: Adjustments | None,
    profile: KeyFile,
    get_frame_size: Callable[[], tuple[int, int] | None],
    fetch_spots: Callable[[list[tuple[int, int]], int, str], SpotSamples],
    unsupported_message: Callable[[Exception], str | None],
) -> Estimate | None:
    """Sample ART's Film Negative medians before an edit when needed."""

    def fetch(spots: list[tuple[int, int]], size: int, space: str) -> SpotSamples:
        try:
            return fetch_spots(spots, size, space)
        except Exception as e:
            msg = unsupported_message(e)
            if msg is not None:
                raise SamplingUnsupported(msg) from e
            raise

    return estimate_for(adjustments, profile, get_frame_size, fetch)


def apply_profile_edit(
    changes: WorkingChanges,
    adjustments: AdjustmentsArg,
    raw_edits: list[RawEdit] | None,
    *,
    get_frame_size: Callable[[], tuple[int, int] | None],
    get_film_estimate: Callable[[Adjustments | None, KeyFile], Estimate | None],
    error: ErrorFactory,
    allow_unknown_frame: bool = False,
    full: bool = False,
) -> tuple[Adjustments | None, EditResult]:
    """Validate and apply ``adjustments`` and ``raw_edits`` onto ``changes``.

    Returns ``(parsed_adjustments, EditResult)``. Mutates ``changes`` in place
    only when all checks succeed.
    """
    raw_list = raw_edits or []
    warnings: list[str] = []
    try:
        parsed = parse_adjustments(adjustments) if adjustments else None
        if parsed is not None and parsed.crop is not None:
            size = get_frame_size()
            if size is None:
                if allow_unknown_frame:
                    warnings.append("the crop was not checked against the image size: ART hasn't reported it yet")
                else:
                    raise AdjustmentError("out_of_range", "image frame size is not available")
            else:
                problem = crop_problem(changes.profile, parsed.crop, lambda: size)
                if problem:
                    raise AdjustmentError("out_of_range", problem)
        outcome = changes.edit(parsed, raw_list, get_film_estimate(parsed, changes.profile))
    except AdjustmentError as e:
        raise error(e.code, str(e)) from e
    except UnknownKey as e:
        raise error("unknown_key", str(e)) from e
    except EditConflict as e:
        raise error("conflict", str(e)) from e
    warnings += edit_warnings(parsed, changes.profile) + outcome.warnings
    return parsed, edit_result(outcome, changes.profile, parsed, raw_list, warnings, full=full)


# -- Spot sampling ----------------------------------------------------------


def sample_spots_args(
    points: Sequence[tuple[int, int]],
    size: int,
    space: str,
    stage: str = "source",
    *,
    always_stage: bool = False,
) -> list[str]:
    """Build the arguments (after ``sample-spots``) for ART's ``sample-spots`` verb."""
    args = [str(size), space, *(str(coord) for xy in points for coord in xy)]
    if always_stage or stage != "source":
        args += ["--stage", stage]
    return args


def parse_spots_response(
    reply: Any,
    size: int,
    space: str,
    stage: str,
    error: ErrorFactory,
    *,
    bad_code: str = "render_failed",
    bad_reply_message: Callable[[Any, ValueError], str] | None = None,
) -> SpotSamples:
    """Parse a ``sample-spots`` reply, mapping stage/schema errors via ``error``."""
    try:
        return parse_spots_reply(reply, size, space, stage)
    except StageUnsupported as e:
        raise error("unsupported", UNSUPPORTED_STAGE) from e
    except ValueError as e:
        msg = bad_reply_message(reply, e) if bad_reply_message is not None else str(e)
        raise error(bad_code, msg) from e


def run_spot_plan(
    points: list[tuple[int, int]],
    own_sizes: list[int | None],
    size: int,
    fetch_run: Callable[[list[tuple[int, int]], int], SpotSamples],
    wrap_error: Callable[[Exception, str], Exception],
    *,
    error_types: tuple[type[Exception], ...],
    max_workers: int = 1,
) -> SpotSamples:
    """Plan and execute ``sample-spots`` batches, merging results in request order."""
    plan = plan_runs([size if v is None else v for v in own_sizes])

    def execute(run: tuple[int, list[int]]) -> SpotSamples:
        run_size, indices = run
        return fetch_run([points[i] for i in indices], run_size)

    if len(plan) == 1:
        return merge_planned(plan, [execute(plan[0])], len(points), size)

    parts: list[SpotSamples] = []
    if max_workers <= 1:
        for run in plan:
            _, indices = run
            try:
                parts.append(execute(run))
            except error_types as e:
                raise wrap_error(e, covering(indices, len(points))) from e
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(execute, run) for run in plan]
            for (_, indices), future in zip(plan, futures, strict=True):
                try:
                    parts.append(future.result())
                except error_types as e:
                    for pending in futures:
                        pending.cancel()
                    raise wrap_error(e, covering(indices, len(points))) from e
    return merge_planned(plan, parts, len(points), size)


# -- Metadata inspection ----------------------------------------------------


def validate_metadata_tags(tags: Sequence[str] | None, error: ErrorFactory) -> list[str]:
    """Validate optional metadata ``tags`` and return them as a list."""
    tag_list = list(tags) if tags else []
    try:
        check_tags(tag_list)
    except InvalidTag as e:
        raise error("invalid_tag", str(e)) from e
    return tag_list


def build_metadata(
    meta: Any,
    info: Any,
    tags: Sequence[str],
    error: ErrorFactory,
    *,
    apply_frame_size: bool = False,
) -> Metadata:
    """Parse ``get-metadata`` + ``get-info`` replies into ``Metadata``."""
    if not isinstance(meta, dict):
        raise error("bad_reply", f"unexpected get-metadata reply from ART: {meta!r:.300}")
    info_dict = info if isinstance(info, dict) else {}
    metadata = parse_art_metadata(meta, info_dict, tags)
    if apply_frame_size:
        size = extract_frame_size(info_dict)
        if size is not None:
            metadata.frame_width, metadata.frame_height = size
    return metadata


def collect_images_metadata(
    paths: Sequence[str],
    tags: Sequence[str] | None,
    *,
    resolve_target: Callable[[str], tuple[str, Any] | str],
    read_one: Callable[[Any, list[str]], Metadata],
    is_fatal: Callable[[Exception], bool],
    error: ErrorFactory,
    error_types: tuple[type[Exception], ...],
    before_resolve: Callable[[], None] | None = None,
) -> ImagesMetadata:
    """Shared ``inspect_images`` batch loop with validation, deduplication,
    and per-image error capture."""
    check_paths(list(paths), error)
    tag_list = validate_metadata_tags(tags, error)
    if before_resolve is not None:
        before_resolve()
    cached: dict[str, Metadata | str] = {}
    items: list[ImageMetadata] = []
    for path in paths:
        resolved = resolve_target(path)
        if isinstance(resolved, str):
            items.append(ImageMetadata(path=path, metadata=None, error=resolved))
            continue
        key, target = resolved
        if key not in cached:
            try:
                cached[key] = read_one(target, tag_list)
            except error_types as e:
                if is_fatal(e):
                    raise
                cached[key] = str(e)
        found = cached[key]
        if isinstance(found, Metadata):
            items.append(ImageMetadata(path=path, metadata=found.model_copy(deep=True), error=None))
        else:
            items.append(ImageMetadata(path=path, metadata=None, error=found))
    return ImagesMetadata(items=items, failed=sum(i.error is not None for i in items))


# -- Preview scaling, mark overlay & image statistics -----------------------


def preview_scale_args(whole: tuple[int, int] | None, max_size: int) -> list[str]:
    """Optional ``--scale <factor>`` arguments so a preview fits ``max_size``
    without enlarging smaller images."""
    if whole is not None and max(whole) > max_size:
        return ["--scale", f"{max_size / max(whole):.6g}"]
    return []


def compute_preview_stats(
    output: Path,
    histogram: bool,
    region: Any,
    bins: int | None,
    detail: str,
    lum_min: int | None,
    lum_max: int | None,
    error: ErrorFactory,
    *,
    bad_code: str = "render_failed",
    bad_prefix: str = "",
) -> ImageStats:
    """Run ``sampling.image_stats`` on a rendered PNG preview, mapping
    ``RegionTooSmall`` and unreadable-image errors via ``error``."""
    try:
        return compute_stats(output, histogram, region, bins, detail, lum_min, lum_max)
    except RegionTooSmall as e:
        raise error("out_of_range", str(e)) from e
    except ValueError as e:
        raise error(bad_code, f"{bad_prefix}{e}") from e


def mark_preview_file(
    rendered: Path,
    marks: list[Mark],
    shown: Rect,
    error: ErrorFactory,
    *,
    bad_code: str = "render_failed",
    bad_prefix: str = "",
    unlink_on_error: bool = False,
) -> list[str]:
    """Overlay ``marks`` onto ``rendered`` (showing ``shown``), mapping read/draw
    failures via ``error``."""
    try:
        return mark_file(rendered, marks, shown)
    except (ValueError, OSError) as e:
        if unlink_on_error:
            rendered.unlink(missing_ok=True)
        raise error(bad_code, f"{bad_prefix}{e}") from e
