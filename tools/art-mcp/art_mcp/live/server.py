"""The Live server: read and change the images open in a running ART editor.

Thin MCP adapter over ``LiveSession`` (``art_mcp.live.ops``) and shared core
operations (``art_mcp.ops``). Speaks to a running ART GUI via official
``ART --cmd`` (through libART's D-Bus GUI backend on POSIX, or ``ART.exe --cmd``
on Windows). Never launches ART.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from art_mcp import artdir, calllog
from art_mcp.backend import ArtBackend, GuiCmdBackend, LiveBackend
from art_mcp.compactschema import CompactToolSchemas
from art_mcp.live.ops import (
    ART_PREVIEW_WAIT,
    TOOL_TITLES,
    HistoryStep,
    LiveEditBatch,
    LiveEditOutput,
    LiveEditResult,
    LiveError,
    LiveImageEdit,
    LivePreview,
    LiveProfile,
    LiveSession,
    OpenedBatch,
    OpenedInEditor,
    OpenedItem,
    OpenImage,
    OpenOutput,
    QueuedExport,
    QueueEntry,
    QueueStarted,
    QueueStatus,
    SidecarSaved,
    Status,
    art_path,
    history_label,
    profile_to_apply,
    same_image,
    sample_spots_cmd,
)
from art_mcp.marks import Mark
from art_mcp.metadata import ImagesMetadata, Metadata
from art_mcp.preview import PreviewFolder, default_root, sweep_stale
from art_mcp.render.adapter import preview_tool_result
from art_mcp.render.errors import RenderError
from art_mcp.render.export_tools import Format
from art_mcp.render.preview_ops import PREVIEW_SIZE, Region
from art_mcp.sampling import (
    DEFAULT_SIZE,
    IMAGE_STATS_DOC,
    SAMPLE_SPOTS_DOC,
    Detail,
    ImageStatsResult,
    Spot,
    SpotSamples,
    Stage,
    StatsStage,
    stats_result,
)
from art_mcp.schema import (
    AdjustmentsArg,
    AdjustmentsDescription,
    EditItem,
    RawEdit,
)
from art_mcp.schema import describe_adjustments as schema_description

__all__ = [
    "ART_PREVIEW_WAIT",
    "HistoryStep",
    "LiveEditBatch",
    "LiveEditOutput",
    "LiveEditResult",
    "LiveImageEdit",
    "LivePreview",
    "LiveProfile",
    "OpenImage",
    "OpenOutput",
    "OpenedBatch",
    "OpenedInEditor",
    "OpenedItem",
    "QueueEntry",
    "QueueStarted",
    "QueueStatus",
    "QueuedExport",
    "SidecarSaved",
    "Status",
    "TOOL_TITLES",
    "art_path",
    "build_server",
    "history_label",
    "main",
    "profile_to_apply",
    "same_image",
    "sample_spots_cmd",
    "tool_error",
]


def tool_error(code: str, message: str) -> ToolError:
    """``code`` is art_not_running, timeout, bad_reply, or an error code ART
    itself returned."""
    return ToolError(f"{code}: {message}")


@contextmanager
def as_live_tool_errors() -> Iterator[None]:
    try:
        yield
    except (LiveError, RenderError) as e:
        raise ToolError(str(e)) from e


def build_server(
    backend: LiveBackend | ArtBackend,
    *,
    open_timeout: float = 60.0,
    previews: PreviewFolder | None = None,
    inline_previews: bool = False,
) -> MCPServer:
    """``open_timeout``: how long ``open_image`` waits for ART to load an image."""
    preview_folder = previews or PreviewFolder(default_root())
    session = LiveSession(
        backend,
        preview_folder,
        open_timeout=open_timeout,
        inline_previews=inline_previews,
    )

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            preview_folder.remove()

    server = MCPServer(
        "art-live",
        instructions=(
            "Work with the images open in a running ART editor (via ART --cmd). "
            "Call status to see which images are open."
        ),
        lifespan=lifespan,
    )

    @server.tool()
    def status() -> Status:
        """Whether a running ART GUI is reachable, its version, and the
        images open in its editor (absolute paths, active flag, and frame size
        for the active editor). Fails with art_not_running when none is running."""
        with as_live_tool_errors():
            return session.status()

    @server.tool()
    def get_profile(path: str, groups: list[str] | None = None, changed_only: bool = False) -> LiveProfile:
        """The processing profile of an image open in ART's editor, as the
        editor has it now: curated tools typed under `adjustments`, every
        other `[Group] Key` as a string under `raw`, plus the selected
        History row. A whole profile is large (about 15k tokens): `groups`
        (`[Group]` names as in `raw`, e.g. `["Exposure", "ToneCurve"]`;
        an unknown one is unknown_key and lists the valid ones) reads only
        those groups, and `changed_only` only the values that differ from
        ART's default profile for the image (whatever is not listed equals
        it; the editor's resolved values, such as the camera white balance's
        temperature and the full-frame rectangle of a disabled crop, differ
        from the default's, so they are listed). Fails with not_open if ART
        doesn't have it open."""
        with as_live_tool_errors():
            return session.get_profile(path, groups, changed_only)

    @server.tool()
    def describe_adjustments() -> AdjustmentsDescription:
        """The curated adjustments: each tool's fields with type, range,
        unit and the `[Group] Key` it sets (the same schema as the Render
        server's)."""
        return schema_description()

    @server.tool()
    def inspect_image(path: str, tags: list[str] | None = None) -> Metadata:
        """The metadata of an image open in ART (read via ART's `get-metadata`):
        make, model, lens, ISO, shutter, aperture, focal length, capture
        date, the pixel dimensions the file records (`width`, `height`) and
        orientation, plus any extra `tags` named. ISO, shutter,
        aperture and focal length are those of the camera that took THIS
        file: for a re-photographed original (a negative or slide on a light table, a print) the digitising camera,
        not the original's own exposure (the file does not carry that); aperture is null
        for a manual lens. `frame_width` and `frame_height` are the size the
        editor works in (after coarse rotation and the raw border), the space
        `crop` and `sample_spots` coordinates are in: use them, not `width`
        and `height`, to size a crop (null until the editor has loaded the
        image). Fails with not_open if ART doesn't have it open."""
        with as_live_tool_errors():
            return session.inspect_image(path, tags)

    @server.tool()
    def inspect_images(paths: list[str], tags: list[str] | None = None) -> ImagesMetadata:
        """inspect_image for many images open in ART in one call: `paths` (1
        to 100), read via ART's `get-metadata`. One result per path, in
        request order: `{path, metadata, error}`, `metadata` as inspect_image
        returns it (`frame_width` and `frame_height` from the editor, null
        until it has loaded the image), or an `error` (`not_open`, a read
        failure) while the others still come back. ISO, shutter and aperture
        are those of the camera that took THIS file: for a re-photographed original (a negative or slide on a light
        table, a print) the digitising camera, not the original's own exposure; aperture is
        null for a manual lens."""
        with as_live_tool_errors():
            return session.inspect_images(paths, tags)

    @server.tool()
    def edit_profile(
        path: str | None = None,
        adjustments: AdjustmentsArg = None,
        raw_edits: list[RawEdit] | None = None,
        full: bool = False,
        paths: list[str] | None = None,
        items: list[EditItem] | None = None,
    ) -> LiveEditOutput:
        """Change the processing profile of an image open in ART's editor
        (`path`), or the same change to several images (`paths`: 1 to 50 open
        images), or a different change to each (`items`: 1 to 50 entries
        `{path, adjustments?, raw_edits?}`, each image getting its own; give
        one of the three), with typed `adjustments` of curated
        tools (range-checked; see describe_adjustments) and/or `raw_edits`,
        each setting one `[Group] Key` (as shown by get_profile) to a string
        value; the group and key must already exist. All changes apply, or
        none do (per image with `paths` or `items`). An adjustment and a raw
        edit may not set the same key. Adjusting a disabled tool also enables
        it.

        The user sees the change at once, as one History entry labelled
        `Agent - <tools>` that undo reverts (one per image with `paths`, one
        per item with `items`). Returns once the History entry exists (the
        preview may still be processing).

        Returns only what changed: `changed` ([Group] -> Key -> new value),
        `implied` (changes you did not ask for, such as that enabling, in the
        same shape), `created` (a new Color Correction region or mask shape:
        its keys at ART's defaults are counted, not listed), `drawn` (the line
        ART draws for a tone curve you set), `warnings` and the
        `history_position`. `full` also returns the groups touched, as
        get_profile reads them.

        With `paths` or `items` the result is `{items, failed}` instead: per
        image, in request order, `{path, changed, implied, warnings, error,
        history_position}`, where `changed` is how many values the edit
        changed in that image (0: it had them already, so no History entry;
        the values are not listed) and `implied` as above. A problem with one
        image (not open, a key it lacks, a crop outside its frame) is that
        image's `error`, `<code>: <message>`, and the others still change.
        With `items`, `adjustments` and `raw_edits` go in each item, not
        beside them; items are applied one after the other in request order,
        two for one image each as its own History entry. `full` is for one
        image only."""
        with as_live_tool_errors():
            return LiveEditOutput(session.edit_profile(path, adjustments, raw_edits, full, paths, items))

    @server.tool()
    def undo(path: str) -> HistoryStep:
        """Step back one entry in the History of an image open in ART (as
        the user's Undo does). At the oldest entry nothing changes."""
        with as_live_tool_errors():
            return session.history_step("undo", path)

    @server.tool()
    def redo(path: str) -> HistoryStep:
        """Step forward one entry in the History of an image open in ART (as
        the user's Redo does). At the newest entry nothing changes."""
        with as_live_tool_errors():
            return session.history_step("redo", path)

    @server.tool()
    def open_image(path: str | None = None, profile: str | None = None, paths: list[str] | None = None) -> OpenOutput:
        """Open an image in ART's editor (or bring it to the front if it is
        open already), as opening it from ART's file browser does. Returns
        once ART has loaded it. Fails with not_found if there is no such
        file.

        `profile`: an `.arp` file, a complete profile or a partial one, that
        is applied once the image is loaded, over the profile the editor
        holds (the image's sidecar or ART's default, plus any changes if the
        image was open already). It is one History entry, `Agent - <file
        name>`, that undo reverts; the sidecar is not written. The file is
        checked before the image is opened.

        `paths` (1 to 50 images; give `path` or `paths`) opens each one the
        same way (the same `profile` for all), one after the other, waiting
        for each to load. The result is `{items, failed}`: per image, in
        request order, `{path, already_open, profile_applied}` as above
        (`path` as you gave it; `profile_applied` left out when there is no
        `profile`) or `{path, error}` (`not_found`, `timeout`, ART's refusal
        of the profile), the others still open. A `profile` that is no
        profile fails the call before any image is opened."""
        with as_live_tool_errors():
            return OpenOutput(session.open_image(path, profile, paths))

    @server.tool()
    def save_sidecar(path: str) -> SidecarSaved:
        """Save the processing profile of an image open in ART as the
        editor's own save does (to its sidecar file, and ART's cache)."""
        with as_live_tool_errors():
            return session.save_sidecar(path)

    @server.tool()
    def queue_export(
        path: str,
        folder: str | None = None,
        format: Format | None = None,
        name: str = "{stem}",
        quality: int | None = None,
        bit_depth: int | str | None = None,
        profile: str | None = None,
    ) -> QueuedExport:
        """Put an image open in ART into ART's export queue (the Queue tab)
        with its current profile (as get_profile shows it; the sidecar is not
        saved), via ``ART --cmd export``. Requires `folder` and `format`
        (`jpeg`, `tiff`, or `png`; `quality` is for jpeg, `bit_depth` as in
        export_image) so the output is `<folder>/<name><suffix>`, `{stem}`
        being the image's file name without extension. An existing file is not
        replaced: ART names the new one `-1`, `-2`, unless its Preferences
        overwrite. `profile`: an `.arp` file whose values go over the working
        profile for this export only. The queue starts by itself if its "auto
        start" is on, else call queue_start."""
        with as_live_tool_errors():
            return session.queue_export(path, folder, format, name, quality, bit_depth, profile)

    @server.tool()
    def queue_start() -> QueueStarted:
        """Start ART's export queue, as its Start switch does. Fails with
        `empty_queue` when there is nothing to export."""
        with as_live_tool_errors():
            return session.queue_start()

    @server.tool()
    def queue_status() -> QueueStatus:
        """ART's export queue: whether it is running, its "auto start", and
        each entry with its state, progress and error."""
        with as_live_tool_errors():
            return session.queue_status()

    @server.tool()
    def render_preview(
        path: str,
        max_size: int = PREVIEW_SIZE,
        inline: bool | None = None,
        output: str | None = None,
        overwrite: bool = False,
        marks: list[Mark] | None = None,
    ) -> Annotated[CallToolResult, LivePreview]:
        """The image open in ART's editor as the editor shows it now, as a
        JPEG (long edge at most `max_size` px, 1 to 2576; never enlarged);
        returns its path. Waits until ART has finished processing the latest
        edits. The JPEG is a new file in the server's own temp folder
        (`art-mcp-<pid>`, removed when the server exits); `output` (an
        absolute path to a `.jpg`, its folder must exist) writes it there
        instead and returns that path: `exists` if the file is there, unless
        `overwrite`. `inline`: true also returns the image itself in the
        result, which you see without opening the file; false returns the
        path only. Default: the server's --inline-previews setting, which is
        off unless the server was started with that flag, so normally you get
        a path and must open the file to look. `marks` (up to 64) [{x, y,
        size?, label?}] draws a box on the preview at each FRAME-pixel
        position (the coordinates `sample_spots` and `crop` use; `size`,
        default 32, is the square `sample_spots` reads), numbered 1..n in
        request order unless a `label` (at most 4 characters) is given: give
        it the spots you are about to sample to see where they sit. The
        preview shows the whole frame, so every mark in the frame is drawn;
        one outside it is `out_of_range`. The result's `width`, `height` and
        `shown` {x, y, w, h} (the whole frame) map a pixel: frame_x =
        shown.x + px * shown.w / width (y alike). Fails with not_open if ART
        doesn't have the image open."""
        with as_live_tool_errors():
            preview, jpeg = session.render_preview(path, max_size, output, overwrite, marks)
        show = inline if inline is not None else session.inline_previews
        return preview_tool_result(preview, jpeg, show)

    @server.tool(description=SAMPLE_SPOTS_DOC)
    def sample_spots(
        path: str,
        spots: list[Spot],
        size: int = DEFAULT_SIZE,
        space: str = "working",
        stage: Stage = "source",
    ) -> SpotSamples:
        with as_live_tool_errors():
            return session.sample_spots(path, spots, size, space, stage)

    @server.tool(
        description=(
            "Statistics of the image open in ART's editor as the editor shows it now "
            "(its preview, saved as an 8-bit PNG; the whole frame, never enlarged). "
            + IMAGE_STATS_DOC
            + " `stage` converted: Render server only (refused here)."
            + " Waits for ART's processing like render_preview. Fails with not_open if "
            "ART doesn't have the image open (with `paths`, that image's item says so)."
        )
    )
    def image_stats(
        path: str | None = None,
        paths: list[str] | None = None,
        max_size: int = PREVIEW_SIZE,
        histogram: bool = False,
        detail: Detail | None = None,
        region: Region | None = None,
        bins: int | None = None,
        lum_min: int | None = None,
        lum_max: int | None = None,
        histogram_image: bool = False,
        stage: StatsStage = "display",
    ) -> Annotated[CallToolResult, ImageStatsResult]:
        with as_live_tool_errors():
            result = session.image_stats(
                path,
                paths,
                max_size,
                histogram or histogram_image,
                detail,
                region,
                bins,
                lum_min,
                lum_max,
                stage,
            )
            return stats_result(
                result,
                histogram_image=histogram_image,
                histogram=histogram,
                path=path,
            )

    calllog.install(server)
    server.middleware.append(CompactToolSchemas())
    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="art-mcp-live", description=__doc__)
    parser.add_argument(
        "--timeout", type=float, default=30.0, metavar="SECONDS",
        help="how long to wait for ART to answer a command (default 30)",
    )  # fmt: skip
    parser.add_argument(
        "--art-dir",
        help="ART's install folder: its ART executable (default: ART_DIR, PATH, newest install)",
    )
    parser.add_argument(
        "--inline-previews",
        action="store_true",
        help="return preview images inline (base64) as well as by path; "
        "render_preview's `inline` argument overrides this per call",
    )
    args = parser.parse_args()
    program_files = artdir.windows_install_root(os.environ)
    art_dir = artdir.find_art_dir(args.art_dir, os.environ, program_files)
    backend = GuiCmdBackend(art_dir=art_dir, timeout=args.timeout)
    sweep_stale()
    build_server(
        backend,
        previews=PreviewFolder(default_root()),
        inline_previews=args.inline_previews,
    ).run()
