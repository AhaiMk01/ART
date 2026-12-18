"""Sampling operations: sample_spots (ServerCore ``sample-spots``) and
image_stats (display PNG preview or ServerCore ``stage-stats``)."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

from pydantic import ValidationError

from art_mcp import keyfile
from art_mcp.render.errors import RenderError, render_error
from art_mcp.render.preview_ops import MAX_PREVIEW_SIZE, PREVIEW_SIZE, Region
from art_mcp.render.session import RenderSession
from art_mcp.render.store import WorkingProfile
from art_mcp.sampling import (
    DEFAULT_SIZE,
    UNSUPPORTED_SPOTS,
    UNSUPPORTED_STAGE,
    ImageStats,
    RegionTooSmall,
    Spot,
    SpotSamples,
    StageStats,
    StageUnsupported,
    StatsBatch,
    StatsItem,
    check_spots,
    check_stage_stats,
    check_stats_call,
    covering,
    merge_planned,
    parse_spots_reply,
    plan_runs,
    stats_detail,
)
from art_mcp.sampling import image_stats as compute_stats

STAGE_MAX_SIZE = 16384
"""The largest `max_size` for a pipeline stage (box-downscaled; 0 would be full size)."""
DEFAULT_STAGE_BINS = 256


def sample_spots(
    session: RenderSession,
    path: str,
    spots: list[Spot],
    size: int = DEFAULT_SIZE,
    space: str = "working",
    stage: str = "source",
) -> SpotSamples:
    points = [(s.x, s.y) for s in spots]
    own = [s.size for s in spots]
    # Cheap checks first; the frame is measured only for a request that
    # could be valid.
    check_spots(points, size, space, None, render_error, stage, own)
    with session.image(path) as wp:
        frame = session.whole_frame(wp)
        check_spots(points, size, space, (frame.w, frame.h), render_error, stage, own)
        return sample_in_runs(session, wp, points, [size if v is None else v for v in own], space, stage, size)


def sample_in_runs(
    session: RenderSession,
    wp: WorkingProfile,
    points: list[tuple[int, int]],
    sizes: list[int],
    space: str,
    stage: str = "source",
    size: int = DEFAULT_SIZE,
) -> SpotSamples:
    """Sample ``points`` (up to ``MAX_SPOTS_PER_CALL``, each with its own square
    side from ``sizes``) of an open image's working profile in runs of at most
    ``MAX_SPOTS`` spots of one size, up to ``session.max_workers`` at once, and
    combine them in request order. A failing run fails the whole call with its
    error, naming the spots it covered (the first such run in plan order). Call
    with the image's lock held."""
    plan = plan_runs(sizes)

    def sample(run: tuple[int, list[int]]) -> SpotSamples:
        run_size, indices = run
        return sample_working_profile(session, wp, [points[i] for i in indices], run_size, space, stage)

    if len(plan) == 1:
        return merge_planned(plan, [sample(plan[0])], len(points), size)
    with ThreadPoolExecutor(max_workers=session.max_workers) as pool:
        futures = [pool.submit(sample, run) for run in plan]
        parts = []
        for (_, indices), future in zip(plan, futures, strict=True):
            try:
                parts.append(future.result())
            except RenderError as e:
                for pending in futures:
                    pending.cancel()
                raise render_error(e.code, f"{e.message} ({covering(indices, len(points))})") from e
    return merge_planned(plan, parts, len(points), size)


def sample_working_profile(
    session: RenderSession,
    wp: WorkingProfile,
    points: list[tuple[int, int]],
    size: int,
    space: str,
    stage: str = "source",
) -> SpotSamples:
    """Sample ``points`` (at most ``MAX_SPOTS``) of an open image's working
    profile in one ``sample-spots`` call (call with the image's lock held; the
    request is already checked)."""
    args: list[str] = [str(size), space, *(str(v) for pt in points for v in pt), "--stage", stage]
    with session.backend.session(wp.image) as eng:
        session.apply_profile_text(eng, wp.image, keyfile.dumps(wp.changes.profile))
        try:
            reply = session.run_on(eng, "sample-spots", *args)
        except RenderError as e:
            if e.code == "unsupported":
                raise render_error("unsupported", UNSUPPORTED_SPOTS if stage == "source" else UNSUPPORTED_STAGE) from e
            raise
    try:
        return parse_spots_reply(reply, size, space, stage)
    except StageUnsupported as e:
        raise render_error("unsupported", UNSUPPORTED_STAGE) from e
    except ValueError as e:
        raise render_error("render_failed", str(e)) from e


def image_stats(
    session: RenderSession,
    path: str | None = None,
    paths: list[str] | None = None,
    max_size: int = PREVIEW_SIZE,
    histogram: bool = False,
    region: Region | None = None,
    bins: int | None = None,
    detail: str | None = None,
    lum_min: int | None = None,
    lum_max: int | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    stage: str = "display",
) -> ImageStats | StageStats | StatsBatch:
    """Statistics of the working profile's whole-image render of ``path``, or
    of every image in ``paths`` (exactly one of them; 1 to 50): then one item
    per image, in request order, each its statistics or its own error (not
    open, a render error, a region too small for that render) while the
    others still come back, up to ``session.max_workers`` renders at once;
    ``on_progress(done, total)`` is called as each finishes. A problem with
    the call as a whole fails it before anything renders. ``region`` is cut
    from each render's PNG (fractions of the image as it shows, the working
    crop applied), not rendered separately. ``detail`` defaults to "standard"
    for one image and "compact" for several."""
    check_stage_stats(stage, bins, detail, lum_min, lum_max, render_error)
    if stage == "display":
        check_stats_call(path, paths, max_size, MAX_PREVIEW_SIZE, region, bins, detail, lum_min, lum_max, render_error)
    else:
        # bins are the stage histogram's (2..1024), not the display's 8..64.
        check_stats_call(path, paths, max_size or 1, STAGE_MAX_SIZE, region, None, None, None, None, render_error)
    level = stats_detail(detail, paths is not None)

    def measure(image: str) -> ImageStats | StageStats:
        if stage == "display":
            return render_stats(session, image, max_size, histogram, region, bins, level, lum_min, lum_max)
        return render_stage_stats(session, image, stage, max_size, region, bins)

    if paths is None:
        assert path is not None  # check_stats_call: one of the two
        return measure(path)

    items = [StatsItem(path=p) for p in paths]

    def run(item: StatsItem) -> None:
        measured = measure(item.path)
        # A pipeline stage's statistics travel as a plain object in the item.
        item.stats = measured.model_dump(mode="json") if isinstance(measured, StageStats) else measured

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
    return StatsBatch(items=items, failed=sum(item.error is not None for item in items))


def render_stats(
    session: RenderSession,
    path: str,
    max_size: int,
    histogram: bool,
    region: Region | None,
    bins: int | None,
    detail: str,
    lum_min: int | None,
    lum_max: int | None,
) -> ImageStats:
    """One image's statistics (the request is already checked)."""
    previews = session.previews
    with session.image(path) as wp:
        shown = session.frame_of(wp)
        output = previews.new_file("stats", ".png")
        try:
            scale = min(1.0, max_size / max(shown.w, shown.h))
            with session.backend.session(wp.image) as eng:
                session.apply_profile_text(eng, wp.image, keyfile.dumps(wp.changes.profile))
                session.run_on(
                    eng,
                    "preview",
                    str(output),
                    "--scale",
                    format(scale, ".9g"),
                    "--crop",
                    f"{shown.x},{shown.y},{shown.w},{shown.h}",
                )
            if not output.is_file():
                raise render_error("render_failed", f"ART wrote no output to {output}")
            try:
                return compute_stats(output, histogram, region, bins, detail, lum_min, lum_max)
            except RegionTooSmall as e:
                raise render_error("out_of_range", str(e)) from e
            except ValueError as e:
                raise render_error("render_failed", str(e)) from e
        finally:
            output.unlink(missing_ok=True)


def render_stage_stats(
    session: RenderSession,
    path: str,
    stage: str,
    max_size: int,
    region: Region | None,
    bins: int | None,
) -> StageStats:
    """One image's statistics of a film pipeline stage (ServerCore ``stage-stats``;
    the request is already checked)."""
    count = DEFAULT_STAGE_BINS if bins is None else bins
    box = None if region is None else (region.x, region.y, min(region.x + region.w, 1.0), min(region.y + region.h, 1.0))
    args = ["--stage", stage, "--bins", str(count), "--maxsize", str(max_size)]
    if box is not None:
        args += ["--region", ",".join(format(v, ".9g") for v in box)]
    with session.image(path) as wp:
        with session.backend.session(wp.image) as eng:
            session.apply_profile_text(eng, wp.image, keyfile.dumps(wp.changes.profile))
            try:
                reply = session.run_on(eng, "stage-stats", *args)
            except RenderError as e:
                if e.code == "unsupported":
                    raise render_error("unsupported", UNSUPPORTED_STAGE) from e
                raise
    try:
        result = StageStats.model_validate({"bins": count, **reply})
    except (ValueError, TypeError, ValidationError) as e:
        raise render_error("render_failed", f"malformed stage-stats reply: {e}") from e
    if result.stage != stage or len(result.channels) != 3 or len(result.range) != 2:
        raise render_error("render_failed", f"unexpected stage-stats content: {reply!r}")
    return result
