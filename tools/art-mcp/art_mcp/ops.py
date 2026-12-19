"""Backend-agnostic core operations used by Render and AXI.

Every helper here is free of MCP transport types and takes an ``error``
factory ``(code, message) -> Exception`` (e.g. ``render_error``) so profile
reading/editing, Film Negative estimation, spot sampling, preview statistics,
mark overlays, and metadata inspection stay decoupled from transport adapters.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from art_mcp import keyfile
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
    UnsupportedTool,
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


def apply_profile_edit(
    changes: WorkingChanges,
    adjustments: AdjustmentsArg,
    raw_edits: list[RawEdit] | None,
    *,
    get_frame_size: Callable[[], tuple[int, int] | None],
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
        outcome = changes.edit(parsed, raw_list)
    except AdjustmentError as e:
        raise error(e.code, str(e)) from e
    except UnknownKey as e:
        raise error("unknown_key", str(e)) from e
    except UnsupportedTool as e:
        raise error("unsupported", str(e)) from e
    except EditConflict as e:
        raise error("conflict", str(e)) from e
    warnings += edit_warnings(parsed, changes.profile, raw_list) + outcome.warnings
    return parsed, edit_result(outcome, changes.profile, parsed, raw_list, warnings, full=full)


# -- Print Projection capability negotiation & verification -----------------


def _has_print_projection_protocol(version_info: Any) -> bool:
    if not isinstance(version_info, dict):
        return False
    proto = version_info.get("print_projection_protocol")
    return isinstance(proto, int) and not isinstance(proto, bool) and proto >= 1


def require_print_projection_support(
    version_info: Any,
    error: ErrorFactory,
    *,
    target: str | None = None,
) -> None:
    """Fail with ``unsupported`` when ``get-version`` does not advertise
    ``print_projection_protocol >= 1`` (or lacks ``target``)."""
    if not _has_print_projection_protocol(version_info):
        raise error(
            "unsupported",
            "ART backend does not advertise Print Projection support "
            "(get-version missing print_projection_protocol >= 1)",
        )
    if target is not None:
        targets = version_info.get("print_projection_targets")
        if isinstance(targets, list) and target not in targets:
            raise error(
                "unsupported",
                f"ART backend does not advertise Print Projection target {target!r} "
                f"(supported: {', '.join(str(t) for t in targets)})",
            )


def require_export_intent_support(version_info: Any, intent: str, error: ErrorFactory) -> None:
    """Fail with ``unsupported`` when a non-display ``render_intent`` is requested
    from a backend that does not advertise it in ``get-version``."""
    if intent == "display":
        return
    if not _has_print_projection_protocol(version_info):
        raise error(
            "unsupported",
            f"ART backend does not advertise export intent {intent!r} "
            "(get-version missing print_projection_protocol >= 1)",
        )
    intents = version_info.get("export_intents")
    if not isinstance(intents, list) or intent not in intents:
        raise error(
            "unsupported",
            f"ART backend does not advertise export intent {intent!r} in get-version export_intents",
        )


def require_stage_stats_support(version_info: Any, stage: str, error: ErrorFactory) -> None:
    """Fail with ``unsupported`` when a Print Projection ``stage-stats`` stage
    is requested from a backend that does not advertise it in ``get-version``."""
    if stage in ("display", "converted"):
        return
    if not _has_print_projection_protocol(version_info):
        raise error(
            "unsupported",
            f"ART backend does not advertise stage-stats stage {stage!r} "
            "(get-version missing print_projection_protocol >= 1)",
        )
    stages = version_info.get("stage_stats_stages")
    if not isinstance(stages, list) or stage not in stages:
        raise error(
            "unsupported",
            f"ART backend does not advertise stage-stats stage {stage!r} in get-version stage_stats_stages",
        )


def verify_print_projection_retained(
    applied: KeyFile,
    error: ErrorFactory,
    *,
    requested: Mapping[str, str] | None = None,
    target: str | None = None,
    stock_sha256: str | None = None,
    view: str | None = None,
) -> None:
    """Verify the backend retained ``[Print Projection]/Enabled=true`` and the
    requested ``Target``, custom ``StockSHA256``, and non-default ``View`` after
    ``apply`` so an older or stub backend cannot return a silent legacy render."""
    applied_pp = applied.get("Print Projection", {})
    if applied_pp.get("Enabled") != "true":
        raise error(
            "unsupported",
            "ART backend silently discarded [Print Projection]/Enabled=true on apply; "
            "refusing silent legacy render",
        )
    req_target = target if target is not None else (requested.get("Target") if requested else None)
    if req_target:
        got_target = applied_pp.get("Target")
        if got_target != req_target:
            raise error(
                "unsupported",
                f"ART backend did not retain [Print Projection]/Target={req_target!r} on apply "
                f"(got {got_target!r}); refusing silent legacy render",
            )
    effective_target = req_target or applied_pp.get("Target")
    req_sha = stock_sha256
    if req_sha is None and requested and "StockSHA256" in requested:
        req_sha = keyfile.unescape(requested["StockSHA256"])
    if effective_target == "custom" and req_sha:
        got_sha = keyfile.unescape(applied_pp.get("StockSHA256", ""))
        if got_sha != req_sha:
            raise error(
                "unsupported",
                f"ART backend did not retain [Print Projection]/StockSHA256={req_sha!r} on apply "
                f"(got {got_sha!r}); refusing silent legacy render",
            )
    req_view = view if view is not None else (requested.get("View") if requested else None)
    if req_view and req_view != "stock":
        got_view = applied_pp.get("View")
        if got_view != req_view:
            raise error(
                "unsupported",
                f"ART backend did not retain [Print Projection]/View={req_view!r} on apply "
                f"(got {got_view!r}); refusing silent legacy render",
            )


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
) -> Metadata:
    """Parse ``get-metadata`` + ``get-info`` replies into ``Metadata``."""
    if not isinstance(meta, dict):
        raise error("bad_reply", f"unexpected get-metadata reply from ART: {meta!r:.300}")
    info_dict = info if isinstance(info, dict) else {}
    return parse_art_metadata(meta, info_dict, tags)


def collect_images_metadata(
    paths: Sequence[str],
    tags: Sequence[str] | None,
    *,
    resolve_target: Callable[[str], tuple[str, Any] | str],
    read_one: Callable[[Any, list[str]], Metadata],
    is_fatal: Callable[[Exception], bool],
    error: ErrorFactory,
    error_types: tuple[type[Exception], ...],
) -> ImagesMetadata:
    """Shared ``inspect_images`` batch loop with validation, deduplication,
    and per-image error capture."""
    check_paths(list(paths), error)
    tag_list = validate_metadata_tags(tags, error)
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


# -- Mark overlay & image statistics ----------------------------------------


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
