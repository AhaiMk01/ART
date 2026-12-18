"""The Live server: read and change the images open in a running ART editor.

Speaks to a running ART GUI via official ``ART --cmd`` (through libART's D-Bus
GUI backend on POSIX, or ``ART.exe --cmd`` on Windows). Never launches ART.
"""

import argparse
import base64
import os
import re
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ContentBlock, ImageContent, TextContent
from pydantic import BaseModel, ConfigDict, RootModel

from art_mcp import artdir, calllog, keyfile
from art_mcp.compactschema import CompactToolSchemas
from art_mcp.filmnegative import Estimate, SamplingUnsupported, estimate_for
from art_mcp.frame import Rect
from art_mcp.keyfile import KeyFile
from art_mcp.live.backend import ArtNotRunning, GuiCmdBackend, GuiCmdError, GuiCmdTimeout, LiveBackend
from art_mcp.marks import Mark, check_marks, mark_file
from art_mcp.metadata import (
    ImageMetadata,
    ImagesMetadata,
    InvalidTag,
    Metadata,
    check_paths,
    check_tags,
    parse_art_metadata,
)
from art_mcp.preview import PreviewFolder, default_root, sweep_stale
from art_mcp.profile import (
    VERSION_GROUP,
    EditBatch,
    EditResult,
    ImageEdit,
    ProfileView,
    UnknownKey,
    WorkingChanges,
    check_batch_paths,
    check_groups,
    crop_problem,
    edit_item,
    edit_requests,
    edit_result,
    edit_warnings,
    failed_edit,
    read_format,
)
from art_mcp.profile import Conflict as EditConflict
from art_mcp.render.adapter import as_tool_errors
from art_mcp.render.errors import render_error
from art_mcp.render.export_ops import EXPORT_SUFFIXES, output_format, output_name
from art_mcp.render.export_tools import Format
from art_mcp.render.preview_ops import (
    MAX_PREVIEW_SIZE,
    PREVIEW_SIZE,
    FramePreview,
    Region,
    check_output,
    place_output,
    shown_of,
)
from art_mcp.sampling import (
    DEFAULT_SIZE,
    IMAGE_STATS_DOC,
    SAMPLE_SPOTS_DOC,
    STAGE_ONLY_RENDER,
    UNSUPPORTED_SPOTS,
    UNSUPPORTED_STAGE,
    Detail,
    ImageStats,
    ImageStatsResult,
    OmitNone,
    RegionTooSmall,
    Spot,
    SpotSamples,
    Stage,
    StageUnsupported,
    StatsBatch,
    StatsItem,
    StatsStage,
    check_spots,
    check_stage_stats,
    check_stats_call,
    covering,
    merge_planned,
    parse_spots_reply,
    plan_runs,
    stats_detail,
    stats_result,
)
from art_mcp.sampling import (
    image_stats as compute_stats,
)
from art_mcp.schema import (
    TOOLS,
    AdjustmentError,
    Adjustments,
    AdjustmentsArg,
    AdjustmentsDescription,
    EditItem,
    RawEdit,
    parse_adjustments,
)
from art_mcp.schema import describe_adjustments as schema_description


def tool_error(code: str, message: str) -> ToolError:
    """``code`` is art_not_running, timeout, bad_reply, or an error code ART
    itself returned."""
    return ToolError(f"{code}: {message}")


class OpenImage(BaseModel):
    path: str
    active: bool
    """The editor the user is looking at."""
    width: int | None
    height: int | None
    """The image's size as the editor processes it (before cropping); null
    for background tabs or until ART has computed its first preview."""


class LiveProfile(ProfileView):
    history_position: int | None
    """The selected row of ART's History panel (0 = the oldest entry); null
    if no row is selected."""


class Status(BaseModel):
    art_version: str
    images: list[OpenImage]
    """The images open in ART's editor."""


class LiveEditResult(EditResult):
    history_position: int | None
    """The selected History row afterwards: the new entry (the same row as
    before when nothing changed, as no entry is made then)."""


class LiveImageEdit(ImageEdit):
    history_position: int | None = None
    """As in the single-image result; null when this image failed."""


class LiveEditBatch(EditBatch):
    items: list[LiveImageEdit]  # type: ignore[assignment]  # the same entries, with the History row


class LiveEditOutput(RootModel[LiveEditResult | LiveEditBatch]):
    """The output schema of ``edit_profile``: one image's result or, with
    `paths`, one entry per image (see ``EditOutput``)."""

    model_config = ConfigDict(json_schema_extra={"type": "object"})


class HistoryStep(BaseModel):
    history_position: int | None
    """The selected History row afterwards (0 = the oldest entry)."""


class OpenedInEditor(BaseModel):
    path: str
    """The image, as ART names it."""
    already_open: bool
    profile_applied: str | None = None
    """The `.arp` file applied over the editor's profile; null when none was
    given."""


class OpenedItem(OmitNone):
    """One image's part of an ``open_image`` call with `paths`."""

    path: str
    """The path as requested."""
    already_open: bool | None = None
    """As the single-image result; left out when this image failed."""
    profile_applied: str | None = None
    """As the single-image result; left out when no `profile` was given and
    when this image failed."""
    error: str | None = None
    """`<code>: <message>` when this image failed (`not_found`, `timeout`, ART's
    refusal of the profile; the others still open); left out otherwise."""


class OpenedBatch(BaseModel):
    items: list[OpenedItem]
    """One per requested path, in request order."""
    failed: int


class OpenOutput(RootModel[OpenedInEditor | OpenedBatch]):
    # open_image's output: one image's OpenedInEditor or, with `paths`, one
    # entry per image; an object either way, as a tool's output schema must be.

    model_config = ConfigDict(json_schema_extra={"type": "object"})


class SidecarSaved(BaseModel):
    saved: bool
    sidecar: str | None
    """The sidecar file written; null when ART is set to keep processing
    profiles in its cache only."""


class QueuedExport(BaseModel):
    queued: int
    """The entries in ART's export queue now."""
    running: bool
    """Whether the queue is running: it starts by itself when its "auto start"
    is on, else with queue_start (or the user's switch)."""


class QueueStarted(BaseModel):
    running: bool
    already_running: bool


class QueueEntry(BaseModel):
    path: str
    """The image."""
    output: str | None
    """The output file asked for; null when the queue names it itself (its own
    folder or template). ART adds `-1`, `-2` to a name already taken, unless
    its Preferences overwrite."""
    state: Literal["queued", "processing", "failed"]
    progress: float
    """0..1 while processing."""
    error: str | None
    """Why the export of a `failed` entry failed."""


class QueueStatus(BaseModel):
    running: bool
    auto_start: bool
    entries: list[QueueEntry]
    """In queue order; an entry is gone once it has exported. A `failed`
    entry (its `error` says why: the image can't be loaded, the output can't
    be written) goes to the end and the queue carries on with the others; it
    stops when only failed entries are left. queue_start tries them again;
    remove one in ART's Queue tab."""


TOOL_TITLES = {name: name.replace("_", " ").title() for name in TOOLS} | {"vignetting": "Vignetting Correction"}
"""How an edit names a curated tool in ART's History (``Agent - ...``)."""


def history_label(adjustments: Adjustments | None, raw_edits: list[RawEdit]) -> str:
    """``Agent: <tools touched>``: the adjusted curated tools, then the
    groups of raw edits not already named, each once, in request order."""
    names: list[str] = []
    if adjustments is not None:
        names += [TOOL_TITLES[n] for n in TOOLS if getattr(adjustments, n) is not None]
    for edit in raw_edits:
        named = next((TOOL_TITLES[n] for n, (g, _) in TOOLS.items() if g == edit.group), edit.group)
        if named not in names:
            names.append(named)
    return "Agent: " + ", ".join(names)


def _safe_arp_name(label: str) -> str:
    """Turn a history label into a cross-platform ``.arp`` filename."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " - ", label).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned) or "Agent"
    if not cleaned.lower().endswith(".arp"):
        cleaned += ".arp"
    return cleaned


class LivePreview(FramePreview):
    # `width`, `height`: the JPEG's size, the editor's preview image shrunk to
    # fit `max_size` (never enlarged, so it can be smaller).
    width: int
    height: int
    shown: dict[str, int] = {}


ART_PREVIEW_WAIT = 30.0
"""Extra time allowance while ART waits for its editor processing to drain."""


def art_path(path: str) -> str:
    """How to name an image to ART: absolute, but with links, junctions and
    subst drives left as they are, since ART keeps the name it opened the
    file under (it compares case-insensitively on Windows itself)."""
    return os.path.abspath(path)


def same_image(a: str, b: str) -> bool:
    """Whether two paths name the same file, by the rule ART uses."""
    return os.path.normcase(art_path(a)) == os.path.normcase(art_path(b))


def profile_to_apply(profile: str) -> tuple[Path, KeyFile]:
    """The `.arp` file at ``profile`` and its parsed keys without ``[Version]``."""
    layer = Path(profile).resolve()
    if not layer.is_file():
        raise tool_error("not_found", f"profile {layer} does not exist")
    try:
        values = keyfile.loads(layer.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise tool_error("bad_request", f"{layer} is not a processing profile (.arp): {e}") from e
    values.pop(VERSION_GROUP, None)
    return layer, values


def _merge_profiles(base: KeyFile, overlay: KeyFile) -> KeyFile:
    merged: KeyFile = {g: dict(keys) for g, keys in base.items()}
    for group, keys in overlay.items():
        merged.setdefault(group, {}).update(keys)
    return merged


def sample_spots_cmd(spots: list[tuple[int, int]], size: int, space: str, stage: str = "source") -> list[str]:
    """Build the ``sample-spots`` CLI argv for ``ART --cmd``."""
    args = ["sample-spots", str(size), space, *(str(coord) for xy in spots for coord in xy)]
    if stage != "source":
        args += ["--stage", stage]
    return args


def build_server(
    backend: LiveBackend,
    *,
    open_timeout: float = 60.0,
    previews: PreviewFolder | None = None,
    inline_previews: bool = False,
) -> MCPServer:
    """``open_timeout``: how long ``open_image`` waits for ART to load an image."""
    preview_folder = previews or PreviewFolder(default_root())
    # ART's default profile per image (art_path, case-folded on Windows),
    # resolved on first need via `get-default-params` and kept for the server's life.
    default_profiles: dict[str, KeyFile] = {}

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

    def backend_error(e: Exception) -> ToolError:
        if isinstance(e, ArtNotRunning):
            return tool_error("art_not_running", str(e))
        if isinstance(e, GuiCmdTimeout):
            return tool_error("timeout", str(e))
        if isinstance(e, GuiCmdError):
            return tool_error(e.code, e.message)
        return ToolError(str(e))

    def call(*args: Any, timeout: float | None = None) -> Any:
        try:
            return backend.run(*args, timeout=timeout)
        except (ArtNotRunning, GuiCmdTimeout, GuiCmdError) as e:
            raise backend_error(e) from e

    def open_files() -> list[str]:
        result = call("get-files")
        if not isinstance(result, list) or not all(isinstance(p, str) for p in result):
            raise tool_error("bad_reply", f"unexpected get-files reply from ART: {result!r:.300}")
        return result

    def ensure_active(path: str) -> str:
        """Ensure ``path`` is open in ART and is the active editor tab.
        Fails with ``not_open`` if ART doesn't have it open."""
        files = open_files()
        match = next((f for f in files if same_image(f, path)), None)
        if match is None:
            raise tool_error("not_open", f"{path} is not open in ART")
        if not same_image(files[0], path):
            call("open", match, timeout=max(backend.timeout, open_timeout))
        return match

    def active_image_size() -> tuple[int, int] | None:
        """``(full_width, full_height)`` of the currently active editor image,
        or None if ART doesn't report valid dimensions yet."""
        try:
            info = backend.run("get-info")
        except GuiCmdError:
            return None
        except (ArtNotRunning, GuiCmdTimeout) as e:
            raise backend_error(e) from e
        if not isinstance(info, dict):
            return None
        w, h = info.get("full_width"), info.get("full_height")
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            return (w, h)
        return None

    def get_params_text() -> str:
        result = call("get-params")
        if not isinstance(result, dict) or not isinstance(result.get("params"), str):
            raise tool_error("bad_reply", f"unexpected get-params reply from ART: {result!r:.300}")
        return result["params"]

    def get_history_position() -> int | None:
        result = call("get-history")
        if not isinstance(result, dict) or not isinstance(result.get("selected"), int):
            raise tool_error("bad_reply", f"unexpected get-history reply from ART: {result!r:.300}")
        pos: int = result["selected"]
        return pos if pos >= 0 else None

    def apply_profile_text(text: str, label: str) -> int | None:
        """Write ``text`` to a temp ``.arp`` file named after ``label``, apply
        it via ``ART --cmd apply``, and return the resulting History position."""
        preview_folder.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=preview_folder.root) as tmpdir:
            arp_path = Path(tmpdir) / _safe_arp_name(label)
            arp_path.write_text(text, encoding="utf-8")
            call("apply", str(arp_path))
        return get_history_position()

    @server.tool()
    def status() -> Status:
        """Whether a running ART GUI is reachable, its version, and the
        images open in its editor (absolute paths, active flag, and frame size
        for the active editor). Fails with art_not_running when none is running."""
        ver = call("get-version")
        if not isinstance(ver, dict) or not isinstance(ver.get("version"), str):
            raise tool_error("bad_reply", f"unexpected get-version reply from ART: {ver!r:.300}")
        files = open_files()
        active_size = active_image_size() if files else None
        images = [
            OpenImage(
                path=p,
                active=(i == 0),
                width=active_size[0] if i == 0 and active_size else None,
                height=active_size[1] if i == 0 and active_size else None,
            )
            for i, p in enumerate(files)
        ]
        return Status(art_version=ver["version"], images=images)

    def default_profile(path: str) -> KeyFile:
        """ART's default profile for the currently active image, resolved via
        ``get-default-params`` and cached for the life of the server."""
        key = os.path.normcase(art_path(path))
        if key not in default_profiles:
            result = call("get-default-params")
            if not isinstance(result, dict) or not isinstance(result.get("params"), str):
                raise tool_error("bad_reply", f"unexpected get-default-params reply from ART: {result!r:.300}")
            default_profiles[key] = keyfile.loads(result["params"])
        return default_profiles[key]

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
        ensure_active(path)
        profile_text = get_params_text()
        position = get_history_position()
        try:
            profile = keyfile.loads(profile_text)
        except ValueError as e:
            raise tool_error("bad_reply", f"unexpected get-params text from ART: {e}") from e
        try:
            if groups is not None:
                check_groups(profile, groups)
            default = default_profile(path) if changed_only else None
            view = read_format(profile, groups=groups, default=default)
        except UnknownKey as e:
            raise tool_error("unknown_key", str(e)) from e
        return LiveProfile(**view.model_dump(), history_position=position)

    @server.tool()
    def describe_adjustments() -> AdjustmentsDescription:
        """The curated adjustments: each tool's fields with type, range,
        unit and the `[Group] Key` it sets (the same schema as the Render
        server's)."""
        return schema_description()

    def read_active_metadata(tags: list[str]) -> Metadata:
        """Read metadata and frame size of the active editor image via official
        ``ART --cmd`` (``get-metadata --no-edits`` + ``get-info``)."""
        try:
            meta = backend.run("get-metadata", "--no-edits")
        except (ArtNotRunning, GuiCmdTimeout) as e:
            raise backend_error(e) from e
        except GuiCmdError as e:
            if e.code == "unsupported":
                raise tool_error("metadata_unavailable", e.message) from e
            raise tool_error("metadata_failed", e.message) from e
        if not isinstance(meta, dict):
            raise tool_error("bad_reply", f"unexpected get-metadata reply from ART: {meta!r:.300}")
        try:
            info = backend.run("get-info")
        except GuiCmdError:
            info = {}
        except (ArtNotRunning, GuiCmdTimeout) as e:
            raise backend_error(e) from e
        info_dict = info if isinstance(info, dict) else {}
        metadata = parse_art_metadata(meta, info_dict, tags)
        w, h = info_dict.get("full_width"), info_dict.get("full_height")
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            metadata.frame_width, metadata.frame_height = w, h
        return metadata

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
        tag_list = tags or []
        try:
            check_tags(tag_list)
        except InvalidTag as e:
            raise tool_error("invalid_tag", str(e)) from e
        ensure_active(path)
        return read_active_metadata(tag_list)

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
        check_paths(paths, tool_error)
        tag_list = tags or []
        try:
            check_tags(tag_list)
        except InvalidTag as e:
            raise tool_error("invalid_tag", str(e)) from e
        files = open_files()
        active = files[0] if files else None
        cached: dict[str, Metadata | str] = {}
        items: list[ImageMetadata] = []
        for path in paths:
            match = next((f for f in files if same_image(f, path)), None)
            if match is None:
                items.append(ImageMetadata(path=path, metadata=None, error=f"not_open: {path} is not open in ART"))
                continue
            key = os.path.normcase(match)
            if key not in cached:
                if active is None or not same_image(active, match):
                    call("open", match, timeout=max(backend.timeout, open_timeout))
                    active = match
                try:
                    cached[key] = read_active_metadata(tag_list)
                except ToolError as e:
                    msg = str(e)
                    if msg.startswith(("art_not_running:", "metadata_unavailable:", "timeout:", "bad_reply:")):
                        raise
                    cached[key] = msg
            found = cached[key]
            if isinstance(found, Metadata):
                items.append(ImageMetadata(path=path, metadata=found.model_copy(deep=True), error=None))
            else:
                items.append(ImageMetadata(path=path, metadata=None, error=found))
        return ImagesMetadata(items=items, failed=sum(i.error is not None for i in items))

    def edit_one(path: str, adjustments: AdjustmentsArg, raw_edits: list[RawEdit] | None, full: bool) -> LiveEditResult:
        """``edit_profile`` of the one image at ``path``."""
        ensure_active(path)
        current_text = get_params_text()
        changes = WorkingChanges(keyfile.loads(current_text))
        warnings: list[str] = []
        try:
            parsed = parse_adjustments(adjustments) if adjustments else None
            if parsed is not None and parsed.crop is not None:
                size = active_image_size()
                if size is None:
                    warnings.append("the crop was not checked against the image size: ART hasn't reported it yet")
                else:
                    problem = crop_problem(changes.profile, parsed.crop, lambda: size)
                    if problem:
                        raise AdjustmentError("out_of_range", problem)
            outcome = changes.edit(
                parsed,
                raw_edits or [],
                film_estimate(path, parsed, changes.profile),
            )
        except AdjustmentError as e:
            raise tool_error(e.code, str(e)) from e
        except UnknownKey as e:
            raise tool_error("unknown_key", str(e)) from e
        except EditConflict as e:
            raise tool_error("conflict", str(e)) from e
        warnings += edit_warnings(parsed, changes.profile) + outcome.warnings
        partial = changes.partial_profile()
        partial.pop(VERSION_GROUP, None)
        if not partial:
            # Nothing to change: no empty History entry.
            position = get_history_position()
        else:
            # Apply the complete merged profile so untouched keys in modified
            # groups are preserved (FilePartialProfile can reset omitted keys).
            position = apply_profile_text(keyfile.dumps(changes.profile), history_label(parsed, raw_edits or []))
        result = edit_result(outcome, changes.profile, parsed, raw_edits or [], warnings, full=full)
        return LiveEditResult(**result.model_dump(), history_position=position)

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
        requests = edit_requests(path, paths, items, adjustments, raw_edits, full, tool_error)
        if requests is None:
            assert path is not None
            return LiveEditOutput(edit_one(path, adjustments, raw_edits, full))
        edited: list[LiveImageEdit] = []
        for request in requests:
            try:
                result = edit_one(request.path, request.adjustments, request.raw_edits, False)
            except ToolError as e:
                edited.append(LiveImageEdit(**failed_edit(request.path, str(e)).model_dump()))
            else:
                item = edit_item(request.path, result)
                edited.append(LiveImageEdit(**item.model_dump(), history_position=result.history_position))
        return LiveEditOutput(LiveEditBatch(items=edited, failed=sum(i.error is not None for i in edited)))

    def history_step(verb: str, path: str) -> HistoryStep:
        ensure_active(path)
        try:
            reply = backend.run(verb)
        except GuiCmdError as e:
            if f"nothing to {verb}" in e.message.lower():
                return HistoryStep(history_position=get_history_position())
            raise backend_error(e) from e
        except (ArtNotRunning, GuiCmdTimeout) as e:
            raise backend_error(e) from e
        if not isinstance(reply, dict) or not isinstance(reply.get("selected"), int):
            raise tool_error("bad_reply", f"unexpected {verb} reply from ART: {reply!r:.300}")
        pos: int = reply["selected"]
        return HistoryStep(history_position=pos if pos >= 0 else None)

    @server.tool()
    def undo(path: str) -> HistoryStep:
        """Step back one entry in the History of an image open in ART (as
        the user's Undo does). At the oldest entry nothing changes."""
        return history_step("undo", path)

    @server.tool()
    def redo(path: str) -> HistoryStep:
        """Step forward one entry in the History of an image open in ART (as
        the user's Redo does). At the newest entry nothing changes."""
        return history_step("redo", path)

    def apply_preset(layer: Path, values: KeyFile) -> None:
        try:
            current = keyfile.loads(get_params_text())
            merged = _merge_profiles(current, values)
            apply_profile_text(keyfile.dumps(merged), f"Agent: {layer.name}")
        except ToolError as e:
            raise ToolError(f"{e} (the image is open; its profile was not changed)") from e

    def open_one(path: str, preset: tuple[Path, KeyFile] | None) -> OpenedInEditor:
        """Open the image at ``path`` in ART's editor, wait until it has
        loaded (handled by ``ART --cmd open``) and apply ``preset`` to it."""
        before = open_files()
        already = any(same_image(f, path) for f in before)
        call("open", art_path(path), timeout=max(backend.timeout, open_timeout))
        after = open_files()
        listed = next((f for f in after if same_image(f, path)), art_path(path))
        if preset is not None:
            apply_preset(*preset)
        return OpenedInEditor(
            path=listed, already_open=already, profile_applied=str(preset[0]) if preset else None
        )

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
        targets = check_batch_paths(path, paths, tool_error)
        preset = profile_to_apply(profile) if profile is not None else None
        if targets is None:
            assert path is not None
            return OpenOutput(open_one(path, preset))
        opened: list[OpenedItem] = []
        for target in targets:
            try:
                result = open_one(target, preset)
            except ToolError as e:
                opened.append(OpenedItem(path=target, error=str(e)))
            else:
                opened.append(
                    OpenedItem(path=target, already_open=result.already_open, profile_applied=result.profile_applied)
                )
        return OpenOutput(OpenedBatch(items=opened, failed=sum(i.error is not None for i in opened)))

    @server.tool()
    def save_sidecar(path: str) -> SidecarSaved:
        """Save the processing profile of an image open in ART as the
        editor's own save does (to its sidecar file, and ART's cache)."""
        ensure_active(path)
        reply = call("save")
        if not isinstance(reply, dict) or "file" not in reply or not isinstance(reply["file"], (str, type(None))):
            raise tool_error("bad_reply", f"unexpected save reply from ART: {reply!r:.300}")
        return SidecarSaved(saved=True, sidecar=reply["file"])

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
        cmd: list[str] = ["export"]
        with as_tool_errors():
            if format is None or folder is None:
                raise render_error("out_of_range", "folder and format are required")
            out = output_format(format, quality, bit_depth, False)
            fmt = EXPORT_SUFFIXES[out.format].lstrip(".")
            target = Path(folder).resolve()
            if not target.is_dir():
                raise render_error("not_found", f"folder {target} does not exist")
            outfile = target / output_name(name, Path(path), EXPORT_SUFFIXES[out.format])
            cmd += [str(outfile), "--format", fmt]
            if quality is not None:
                cmd += ["--quality", str(quality)]
            if out.bit_depth is not None:
                if out.bit_depth == "16f":
                    cmd += ["--bits", "16", "--float"]
                else:
                    cmd += ["--bits", str(out.bit_depth)]
            if profile is not None:
                layer = Path(profile).resolve()
                if not layer.is_file():
                    raise render_error("not_found", f"profile {layer} does not exist")
                cmd += ["--profile", str(layer)]
        ensure_active(path)
        call(*cmd)
        qstatus = call("queue-status")
        if not isinstance(qstatus, dict) or not isinstance(qstatus.get("entries"), list):
            raise tool_error("bad_reply", f"unexpected queue-status reply from ART: {qstatus!r:.300}")
        return QueuedExport(queued=len(qstatus["entries"]), running=bool(qstatus.get("running")))

    @server.tool()
    def queue_start() -> QueueStarted:
        """Start ART's export queue, as its Start switch does. Fails with
        `empty_queue` when there is nothing to export."""
        reply = call("queue-start")
        if not isinstance(reply, dict) or not isinstance(reply.get("running"), bool):
            raise tool_error("bad_reply", f"unexpected queue-start reply from ART: {reply!r:.300}")
        return QueueStarted(running=reply["running"], already_running=bool(reply.get("already_running")))

    @server.tool()
    def queue_status() -> QueueStatus:
        """ART's export queue: whether it is running, its "auto start", and
        each entry with its state, progress and error."""
        reply = call("queue-status")
        try:
            return QueueStatus.model_validate(reply)
        except ValueError as e:
            raise tool_error("bad_reply", f"unexpected queue-status reply from ART: {reply!r:.300}") from e

    def preview_scale_args(whole: tuple[int, int] | None, max_size: int) -> list[str]:
        if whole is not None and max(whole) > max_size:
            return ["--scale", f"{max_size / max(whole):.6g}"]
        return []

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
        if not 1 <= max_size <= MAX_PREVIEW_SIZE:
            raise tool_error("out_of_range", f"max_size must be 1 to {MAX_PREVIEW_SIZE}")
        marks = marks or []
        check_marks(marks, None, tool_error)
        with as_tool_errors():
            dest = check_output(output, Path(art_path(path)), overwrite) if output is not None else None
        ensure_active(path)
        whole = active_image_size()
        if marks:
            if whole is None:
                raise tool_error("bad_reply", f"ART reports no size for {path} yet, so the marks can't be placed")
            check_marks(marks, whole, tool_error)
        rendered = preview_folder.new_file("live", ".jpg")
        try:
            cmd = ["preview", str(rendered), *preview_scale_args(whole, max_size)]
            result = call(*cmd, timeout=backend.timeout + ART_PREVIEW_WAIT)
            try:
                if not isinstance(result, dict):
                    raise TypeError("not an object")
                preview = LivePreview(
                    path=str(rendered), max_size=max_size, width=result["width"], height=result["height"]
                )
                jpeg = rendered.read_bytes()
            except (KeyError, TypeError, ValueError, OSError) as e:
                raise tool_error("bad_reply", f"unexpected preview reply from ART: {result!r:.300}") from e
            if whole is not None:
                preview.shown = shown_of(Rect(0, 0, *whole))
            if marks:
                assert whole is not None
                try:
                    preview.warnings = mark_file(rendered, marks, Rect(0, 0, *whole))
                except (ValueError, OSError) as e:
                    raise tool_error("bad_reply", f"ART's preview is not a readable image: {e}") from e
                jpeg = rendered.read_bytes()
            if dest is not None:
                with as_tool_errors():
                    place_output(rendered, dest, overwrite)
                preview.path = str(dest)
        except BaseException:
            rendered.unlink(missing_ok=True)
            raise
        content: list[ContentBlock] = [TextContent(text=preview.model_dump_json(exclude_defaults=True))]
        if inline if inline is not None else inline_previews:
            content.append(ImageContent(data=base64.b64encode(jpeg).decode("ascii"), mime_type="image/jpeg"))
        return CallToolResult(
            content=content, structured_content=preview.model_dump(mode="json", exclude_defaults=True)
        )

    def fetch_spots(
        path: str, points: list[tuple[int, int]], size: int, space: str, stage: str = "source"
    ) -> SpotSamples:
        """Sample ``points`` of the active open editor (arguments already
        checked and ``path`` already active)."""
        try:
            reply = backend.run(
                *sample_spots_cmd(points, size, space, stage),
                timeout=backend.timeout + ART_PREVIEW_WAIT,
            )
        except GuiCmdError as e:
            if e.code == "unsupported":
                raise tool_error("unsupported", UNSUPPORTED_SPOTS) from e
            if e.code in ("bad_request", "out_of_range") and stage != "source" and "stage" in e.message.lower():
                raise tool_error("unsupported", UNSUPPORTED_STAGE) from e
            raise backend_error(e) from e
        except (ArtNotRunning, GuiCmdTimeout) as e:
            raise backend_error(e) from e
        try:
            return parse_spots_reply(reply, size, space, stage)
        except StageUnsupported as e:
            raise tool_error("unsupported", UNSUPPORTED_STAGE) from e
        except ValueError as e:
            raise tool_error("bad_reply", f"unexpected sample-spots reply from ART: {reply!r:.300}") from e

    @server.tool(description=SAMPLE_SPOTS_DOC)
    def sample_spots(
        path: str,
        spots: list[Spot],
        size: int = DEFAULT_SIZE,
        space: str = "working",
        stage: Stage = "source",
    ) -> SpotSamples:
        points = [(s.x, s.y) for s in spots]
        own = [s.size for s in spots]
        check_spots(points, size, space, None, tool_error, stage, own)
        ensure_active(path)
        check_spots(points, size, space, active_image_size(), tool_error, stage, own)
        plan = plan_runs([size if v is None else v for v in own])
        parts = []
        for run_size, indices in plan:
            try:
                parts.append(fetch_spots(path, [points[i] for i in indices], run_size, space, stage))
            except ToolError as e:
                if len(plan) == 1:
                    raise
                raise ToolError(f"{e} ({covering(indices, len(points))})") from e
        return merge_planned(plan, parts, len(points), size)

    def film_estimate(path: str, adjustments: Adjustments | None, profile: KeyFile) -> Estimate | None:
        """ART's current Film Negative medians, sampled from the active editor
        (before the edit), when the edit needs them."""

        def fetch(spots: list[tuple[int, int]], size: int, space: str) -> SpotSamples:
            try:
                return fetch_spots(path, spots, size, space)
            except ToolError as e:
                if str(e).startswith("unsupported:"):
                    raise SamplingUnsupported(UNSUPPORTED_SPOTS) from e
                raise

        return estimate_for(adjustments, profile, active_image_size, fetch)

    def preview_stats(
        path: str,
        max_size: int,
        histogram: bool,
        region: Region | None,
        bins: int | None,
        detail: str,
        lum_min: int | None,
        lum_max: int | None,
    ) -> ImageStats:
        """One image's statistics from the editor's preview (the request is
        already checked)."""
        ensure_active(path)
        whole = active_image_size()
        output = preview_folder.new_file("stats", ".png")
        try:
            cmd = ["preview", str(output), *preview_scale_args(whole, max_size)]
            call(*cmd, timeout=backend.timeout + ART_PREVIEW_WAIT)
            try:
                return compute_stats(output, histogram, region, bins, detail, lum_min, lum_max)
            except RegionTooSmall as e:
                raise tool_error("out_of_range", str(e)) from e
            except ValueError as e:
                raise tool_error("bad_reply", f"ART's preview is not a readable image: {e}") from e
        finally:
            output.unlink(missing_ok=True)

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
        if stage != "display":
            check_stage_stats(stage, None, None, None, None, tool_error)
            raise tool_error("unsupported", STAGE_ONLY_RENDER.format(stage=stage))
        check_stats_call(path, paths, max_size, MAX_PREVIEW_SIZE, region, bins, detail, lum_min, lum_max, tool_error)
        level = stats_detail(detail, paths is not None)
        if paths is None:
            assert path is not None  # check_stats_call: one of the two
            return stats_result(
                preview_stats(path, max_size, histogram or histogram_image, region, bins, level, lum_min, lum_max),
                histogram_image=histogram_image,
                histogram=histogram,
                path=path,
            )
        items = []
        for each in paths:
            try:
                items.append(
                    StatsItem(
                        path=each,
                        stats=preview_stats(
                            each, max_size, histogram or histogram_image, region, bins, level, lum_min, lum_max
                        ),
                    )
                )
            except ToolError as e:
                if str(e).startswith("art_not_running:"):
                    raise  # no point asking again for every image
                items.append(StatsItem(path=each, error=str(e)))
        return stats_result(
            StatsBatch(items=items, failed=sum(item.error is not None for item in items)),
            histogram_image=histogram_image,
            histogram=histogram,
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
