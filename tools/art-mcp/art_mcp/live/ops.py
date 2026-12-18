"""Live editor operations: ``LiveSession``, result models, and Live-specific helpers.

All profile reading/editing, Film Negative estimation, spot sampling, metadata
inspection, preview scaling/marking, and image statistics delegate to the shared
core operations in ``art_mcp.ops`` and ``art_mcp.render.*_ops``. This module
holds only what is unique to the running ART GUI editor: active-tab targeting,
History undo/redo, export queue control, and Live result schemas.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, RootModel

from art_mcp import keyfile
from art_mcp import ops as shared_ops
from art_mcp.backend import (
    ArtBackend,
    ArtNotRunning,
    BackendCommandError,
    BackendError,
    BackendTimeout,
    BackendUnsupported,
    GuiCmdError,
    GuiCmdTimeout,
    LiveBackend,
)
from art_mcp.filmnegative import Estimate
from art_mcp.frame import Rect
from art_mcp.keyfile import KeyFile
from art_mcp.layering import overlay
from art_mcp.marks import Mark, check_marks
from art_mcp.metadata import ImagesMetadata, Metadata
from art_mcp.preview import PreviewFolder
from art_mcp.profile import (
    VERSION_GROUP,
    EditBatch,
    EditResult,
    ImageEdit,
    ProfileView,
    WorkingChanges,
    check_batch_paths,
    edit_item,
    edit_requests,
    failed_edit,
)
from art_mcp.render.errors import RenderError
from art_mcp.render.export_ops import EXPORT_SUFFIXES, export_verb_args, output_format, output_name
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
    STAGE_ONLY_RENDER,
    UNSUPPORTED_SPOTS,
    UNSUPPORTED_STAGE,
    Detail,
    ImageStats,
    OmitNone,
    Spot,
    SpotSamples,
    Stage,
    StatsBatch,
    StatsItem,
    StatsStage,
    check_spots,
    check_stage_stats,
    check_stats_call,
    stats_detail,
)
from art_mcp.schema import (
    TOOLS,
    Adjustments,
    AdjustmentsArg,
    EditItem,
    RawEdit,
)

# -- Errors -----------------------------------------------------------------


class LiveError(Exception):
    """Structured error raised by Live operations (``<code>: <message>``)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def live_error(code: str, message: str) -> LiveError:
    return LiveError(code, message)


# -- Result models ----------------------------------------------------------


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


class LivePreview(FramePreview):
    # `width`, `height`: the JPEG's size, the editor's preview image shrunk to
    # fit `max_size` (never enlarged, so it can be smaller).
    width: int
    height: int
    shown: dict[str, int] = {}


# -- Pure helpers -----------------------------------------------------------

TOOL_TITLES = {name: name.replace("_", " ").title() for name in TOOLS} | {"vignetting": "Vignetting Correction"}
"""How an edit names a curated tool in ART's History (``Agent - ...``)."""

ART_PREVIEW_WAIT = 30.0
"""Extra time allowance while ART waits for its editor processing to drain."""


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
        raise live_error("not_found", f"profile {layer} does not exist")
    try:
        values = keyfile.loads(layer.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise live_error("bad_request", f"{layer} is not a processing profile (.arp): {e}") from e
    values.pop(VERSION_GROUP, None)
    return layer, values


def sample_spots_cmd(spots: list[tuple[int, int]], size: int, space: str, stage: str = "source") -> list[str]:
    """Build the ``sample-spots`` CLI argv for ``ART --cmd``."""
    return ["sample-spots", *shared_ops.sample_spots_args(spots, size, space, stage, always_stage=False)]


def _from_render_error(e: RenderError) -> LiveError:
    return live_error(e.code, e.message)


# -- LiveSession ------------------------------------------------------------


class LiveSession:
    """Stateful session driving a running ART GUI editor through ``ArtBackend`` / ``LiveBackend``."""

    def __init__(
        self,
        backend: LiveBackend | ArtBackend,
        previews: PreviewFolder,
        *,
        open_timeout: float = 60.0,
        inline_previews: bool = False,
    ) -> None:
        self.backend = backend
        self.previews = previews
        self.open_timeout = open_timeout
        self.inline_previews = inline_previews
        self._default_profiles: dict[str, KeyFile] = {}

    @property
    def timeout(self) -> float:
        return float(getattr(self.backend, "timeout", 30.0))

    def _run_raw(self, *args: Any, timeout: float | None = None) -> Any:
        if isinstance(self.backend, LiveBackend):
            return self.backend.run(*args, timeout=timeout)
        return self.backend.run(*args)

    @staticmethod
    def map_backend_error(e: Exception) -> LiveError:
        if isinstance(e, ArtNotRunning):
            return live_error("art_not_running", str(e))
        if isinstance(e, (GuiCmdTimeout, BackendTimeout)):
            return live_error("timeout", str(e))
        if isinstance(e, GuiCmdError):
            return live_error(e.code, e.message)
        if isinstance(e, BackendUnsupported):
            return live_error("unsupported", str(e))
        if isinstance(e, BackendCommandError):
            return live_error("error", e.message)
        if isinstance(e, BackendError):
            return live_error("error", str(e))
        return live_error("error", str(e))

    def call(self, *args: Any, timeout: float | None = None) -> Any:
        try:
            return self._run_raw(*args, timeout=timeout)
        except (ArtNotRunning, GuiCmdTimeout, GuiCmdError, BackendError) as e:
            raise self.map_backend_error(e) from e

    # -- Active-tab targeting & low-level editor verbs ----------------------

    def open_files(self) -> list[str]:
        result = self.call("get-files")
        if not isinstance(result, list) or not all(isinstance(p, str) for p in result):
            raise live_error("bad_reply", f"unexpected get-files reply from ART: {result!r:.300}")
        return result

    def ensure_active(self, path: str) -> str:
        """Ensure ``path`` is open in ART and is the active editor tab."""
        files = self.open_files()
        match = next((f for f in files if same_image(f, path)), None)
        if match is None:
            raise live_error("not_open", f"{path} is not open in ART")
        if not same_image(files[0], path):
            self.call("open", match, timeout=max(self.timeout, self.open_timeout))
        return match

    def active_image_size(self) -> tuple[int, int] | None:
        try:
            info = self._run_raw("get-info")
        except (GuiCmdError, BackendCommandError, BackendUnsupported):
            return None
        except (ArtNotRunning, GuiCmdTimeout, BackendTimeout, BackendError) as e:
            raise self.map_backend_error(e) from e
        return shared_ops.extract_frame_size(info)

    def get_params(self) -> KeyFile:
        return shared_ops.parse_params_reply(self.call("get-params"), live_error, bad_code="bad_reply")

    def get_history_position(self) -> int | None:
        result = self.call("get-history")
        if not isinstance(result, dict) or not isinstance(result.get("selected"), int):
            raise live_error("bad_reply", f"unexpected get-history reply from ART: {result!r:.300}")
        pos: int = result["selected"]
        return pos if pos >= 0 else None

    def apply_profile_text(self, text: str, label: str) -> int | None:
        self.previews.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.previews.root) as tmpdir:
            arp_path = Path(tmpdir) / _safe_arp_name(label)
            arp_path.write_text(text, encoding="utf-8")
            self.call("apply", str(arp_path))
        return self.get_history_position()

    def default_profile(self, path: str) -> KeyFile:
        key = os.path.normcase(art_path(path))
        if key not in self._default_profiles:
            reply = self.call("get-default-params")
            self._default_profiles[key] = shared_ops.parse_params_reply(
                reply, live_error, bad_code="bad_reply", verb="get-default-params"
            )
        return self._default_profiles[key]

    # -- Status & profile operations ----------------------------------------

    def status(self) -> Status:
        ver = self.call("get-version")
        if not isinstance(ver, dict) or not isinstance(ver.get("version"), str):
            raise live_error("bad_reply", f"unexpected get-version reply from ART: {ver!r:.300}")
        files = self.open_files()
        active_size = self.active_image_size() if files else None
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

    def get_profile(self, path: str, groups: list[str] | None = None, changed_only: bool = False) -> LiveProfile:
        self.ensure_active(path)
        profile = self.get_params()
        position = self.get_history_position()
        view = shared_ops.build_profile_view(
            profile, groups, changed_only, lambda: self.default_profile(path), live_error
        )
        return LiveProfile(**view.model_dump(), history_position=position)

    def edit_one(
        self, path: str, adjustments: AdjustmentsArg, raw_edits: list[RawEdit] | None, full: bool
    ) -> LiveEditResult:
        self.ensure_active(path)
        changes = WorkingChanges(self.get_params())
        parsed, result = shared_ops.apply_profile_edit(
            changes,
            adjustments,
            raw_edits,
            get_frame_size=self.active_image_size,
            get_film_estimate=self.film_estimate,
            error=live_error,
            allow_unknown_frame=True,
            full=full,
        )
        partial = changes.partial_profile()
        partial.pop(VERSION_GROUP, None)
        if not partial:
            position = self.get_history_position()
        else:
            # Apply the complete merged profile so untouched keys in modified
            # groups are preserved (FilePartialProfile can reset omitted keys).
            position = self.apply_profile_text(keyfile.dumps(changes.profile), history_label(parsed, raw_edits or []))
        return LiveEditResult(**result.model_dump(), history_position=position)

    def edit_profile(
        self,
        path: str | None = None,
        adjustments: AdjustmentsArg = None,
        raw_edits: list[RawEdit] | None = None,
        full: bool = False,
        paths: list[str] | None = None,
        items: list[EditItem] | None = None,
    ) -> LiveEditResult | LiveEditBatch:
        requests = edit_requests(path, paths, items, adjustments, raw_edits, full, live_error)
        if requests is None:
            assert path is not None
            return self.edit_one(path, adjustments, raw_edits, full)
        edited: list[LiveImageEdit] = []
        for request in requests:
            try:
                result = self.edit_one(request.path, request.adjustments, request.raw_edits, False)
            except LiveError as e:
                edited.append(LiveImageEdit(**failed_edit(request.path, str(e)).model_dump()))
            else:
                item = edit_item(request.path, result)
                edited.append(LiveImageEdit(**item.model_dump(), history_position=result.history_position))
        return LiveEditBatch(items=edited, failed=sum(i.error is not None for i in edited))

    # -- History, open & save -----------------------------------------------

    def history_step(self, verb: str, path: str) -> HistoryStep:
        self.ensure_active(path)
        try:
            reply = self._run_raw(verb)
        except GuiCmdError as e:
            if f"nothing to {verb}" in e.message.lower():
                return HistoryStep(history_position=self.get_history_position())
            raise self.map_backend_error(e) from e
        except (ArtNotRunning, GuiCmdTimeout, BackendError) as e:
            raise self.map_backend_error(e) from e
        if not isinstance(reply, dict) or not isinstance(reply.get("selected"), int):
            raise live_error("bad_reply", f"unexpected {verb} reply from ART: {reply!r:.300}")
        pos: int = reply["selected"]
        return HistoryStep(history_position=pos if pos >= 0 else None)

    def apply_preset(self, layer: Path, values: KeyFile) -> None:
        try:
            current = self.get_params()
            merged = overlay(current, values)
            self.apply_profile_text(keyfile.dumps(merged), f"Agent: {layer.name}")
        except LiveError as e:
            raise live_error(e.code, f"{e.message} (the image is open; its profile was not changed)") from e

    def open_one(self, path: str, preset: tuple[Path, KeyFile] | None) -> OpenedInEditor:
        before = self.open_files()
        already = any(same_image(f, path) for f in before)
        self.call("open", art_path(path), timeout=max(self.timeout, self.open_timeout))
        after = self.open_files()
        listed = next((f for f in after if same_image(f, path)), art_path(path))
        if preset is not None:
            self.apply_preset(*preset)
        return OpenedInEditor(
            path=listed, already_open=already, profile_applied=str(preset[0]) if preset else None
        )

    def open_image(
        self, path: str | None = None, profile: str | None = None, paths: list[str] | None = None
    ) -> OpenedInEditor | OpenedBatch:
        targets = check_batch_paths(path, paths, live_error)
        preset = profile_to_apply(profile) if profile is not None else None
        if targets is None:
            assert path is not None
            return self.open_one(path, preset)
        opened: list[OpenedItem] = []
        for target in targets:
            try:
                result = self.open_one(target, preset)
            except LiveError as e:
                opened.append(OpenedItem(path=target, error=str(e)))
            else:
                opened.append(
                    OpenedItem(path=target, already_open=result.already_open, profile_applied=result.profile_applied)
                )
        return OpenedBatch(items=opened, failed=sum(i.error is not None for i in opened))

    def save_sidecar(self, path: str) -> SidecarSaved:
        self.ensure_active(path)
        reply = self.call("save")
        if not isinstance(reply, dict) or "file" not in reply or not isinstance(reply["file"], (str, type(None))):
            raise live_error("bad_reply", f"unexpected save reply from ART: {reply!r:.300}")
        return SidecarSaved(saved=True, sidecar=reply["file"])

    # -- Metadata inspection ------------------------------------------------

    def read_active_metadata(self, tags: list[str]) -> Metadata:
        try:
            meta = self._run_raw("get-metadata", "--no-edits")
        except (ArtNotRunning, GuiCmdTimeout, BackendTimeout) as e:
            raise self.map_backend_error(e) from e
        except (GuiCmdError, BackendUnsupported, BackendError) as e:
            if isinstance(e, BackendUnsupported) or (isinstance(e, GuiCmdError) and e.code == "unsupported"):
                raise live_error("metadata_unavailable", e.message if isinstance(e, GuiCmdError) else str(e)) from e
            raise live_error("metadata_failed", e.message if isinstance(e, GuiCmdError) else str(e)) from e
        try:
            info = self._run_raw("get-info")
        except (GuiCmdError, BackendCommandError, BackendUnsupported):
            info = {}
        except (ArtNotRunning, GuiCmdTimeout, BackendTimeout, BackendError) as e:
            raise self.map_backend_error(e) from e
        return shared_ops.build_metadata(meta, info, tags, live_error, apply_frame_size=True)

    def inspect_image(self, path: str, tags: list[str] | None = None) -> Metadata:
        tag_list = shared_ops.validate_metadata_tags(tags, live_error)
        self.ensure_active(path)
        return self.read_active_metadata(tag_list)

    def inspect_images(self, paths: list[str], tags: list[str] | None = None) -> ImagesMetadata:
        files: list[str] = []
        active: list[str | None] = [None]

        def load_files() -> None:
            files.extend(self.open_files())
            active[0] = files[0] if files else None

        def resolve(path: str) -> tuple[str, str] | str:
            match = next((f for f in files if same_image(f, path)), None)
            if match is None:
                return f"not_open: {path} is not open in ART"
            return os.path.normcase(match), match

        def read_one(match: str, tag_list: list[str]) -> Metadata:
            if active[0] is None or not same_image(active[0], match):
                self.call("open", match, timeout=max(self.timeout, self.open_timeout))
                active[0] = match
            return self.read_active_metadata(tag_list)

        return shared_ops.collect_images_metadata(
            paths,
            tags,
            resolve_target=resolve,
            read_one=read_one,
            is_fatal=lambda e: isinstance(e, LiveError)
            and e.code in ("art_not_running", "metadata_unavailable", "timeout", "bad_reply"),
            error=live_error,
            error_types=(LiveError,),
            before_resolve=load_files,
        )

    # -- Export queue -------------------------------------------------------

    def queue_export(
        self,
        path: str,
        folder: str | None = None,
        format: str | None = None,
        name: str = "{stem}",
        quality: int | None = None,
        bit_depth: int | str | None = None,
        profile: str | None = None,
    ) -> QueuedExport:
        if format is None or folder is None:
            raise live_error("out_of_range", "folder and format are required")
        try:
            out = output_format(format, quality, bit_depth, False)
            target = Path(folder).resolve()
            if not target.is_dir():
                raise live_error("not_found", f"folder {target} does not exist")
            outfile = target / output_name(name, Path(path), EXPORT_SUFFIXES[out.format])
            layer: Path | None = None
            if profile is not None:
                layer = Path(profile).resolve()
                if not layer.is_file():
                    raise live_error("not_found", f"profile {layer} does not exist")
            cmd = ["export", *export_verb_args(outfile, out, overwrite=False, profile=layer)]
        except RenderError as e:
            raise _from_render_error(e) from e
        self.ensure_active(path)
        self.call(*cmd)
        qstatus = self.call("queue-status")
        if not isinstance(qstatus, dict) or not isinstance(qstatus.get("entries"), list):
            raise live_error("bad_reply", f"unexpected queue-status reply from ART: {qstatus!r:.300}")
        return QueuedExport(queued=len(qstatus["entries"]), running=bool(qstatus.get("running")))

    def queue_start(self) -> QueueStarted:
        reply = self.call("queue-start")
        if not isinstance(reply, dict) or not isinstance(reply.get("running"), bool):
            raise live_error("bad_reply", f"unexpected queue-start reply from ART: {reply!r:.300}")
        return QueueStarted(running=reply["running"], already_running=bool(reply.get("already_running")))

    def queue_status(self) -> QueueStatus:
        reply = self.call("queue-status")
        try:
            return QueueStatus.model_validate(reply)
        except ValueError as e:
            raise live_error("bad_reply", f"unexpected queue-status reply from ART: {reply!r:.300}") from e

    # -- Preview, spot sampling & image statistics --------------------------

    def render_preview(
        self,
        path: str,
        max_size: int = PREVIEW_SIZE,
        output: str | None = None,
        overwrite: bool = False,
        marks: list[Mark] | None = None,
    ) -> tuple[LivePreview, bytes]:
        if not 1 <= max_size <= MAX_PREVIEW_SIZE:
            raise live_error("out_of_range", f"max_size must be 1 to {MAX_PREVIEW_SIZE}")
        mark_list = marks or []
        check_marks(mark_list, None, live_error)
        try:
            dest = check_output(output, Path(art_path(path)), overwrite) if output is not None else None
        except RenderError as e:
            raise _from_render_error(e) from e
        self.ensure_active(path)
        whole = self.active_image_size()
        if mark_list:
            if whole is None:
                raise live_error("bad_reply", f"ART reports no size for {path} yet, so the marks can't be placed")
            check_marks(mark_list, whole, live_error)
        rendered = self.previews.new_file("live", ".jpg")
        try:
            cmd = ["preview", str(rendered), *shared_ops.preview_scale_args(whole, max_size)]
            result = self.call(*cmd, timeout=self.timeout + ART_PREVIEW_WAIT)
            try:
                if not isinstance(result, dict):
                    raise TypeError("not an object")
                preview = LivePreview(
                    path=str(rendered), max_size=max_size, width=result["width"], height=result["height"]
                )
                jpeg = rendered.read_bytes()
            except (KeyError, TypeError, ValueError, OSError) as e:
                raise live_error("bad_reply", f"unexpected preview reply from ART: {result!r:.300}") from e
            if whole is not None:
                preview.shown = shown_of(Rect(0, 0, *whole))
            if mark_list:
                assert whole is not None
                preview.warnings = shared_ops.mark_preview_file(
                    rendered,
                    mark_list,
                    Rect(0, 0, *whole),
                    live_error,
                    bad_code="bad_reply",
                    bad_prefix="ART's preview is not a readable image: ",
                )
                jpeg = rendered.read_bytes()
            if dest is not None:
                try:
                    place_output(rendered, dest, overwrite)
                except RenderError as e:
                    raise _from_render_error(e) from e
                preview.path = str(dest)
        except BaseException:
            rendered.unlink(missing_ok=True)
            raise
        return preview, jpeg

    def fetch_spots(
        self, points: list[tuple[int, int]], size: int, space: str, stage: str = "source"
    ) -> SpotSamples:
        """Sample ``points`` of the active open editor (arguments already checked)."""
        try:
            reply = self._run_raw(
                *sample_spots_cmd(points, size, space, stage),
                timeout=self.timeout + ART_PREVIEW_WAIT,
            )
        except GuiCmdError as e:
            if e.code == "unsupported":
                raise live_error("unsupported", UNSUPPORTED_SPOTS) from e
            if e.code in ("bad_request", "out_of_range") and stage != "source" and "stage" in e.message.lower():
                raise live_error("unsupported", UNSUPPORTED_STAGE) from e
            raise self.map_backend_error(e) from e
        except BackendUnsupported as e:
            raise live_error("unsupported", UNSUPPORTED_SPOTS) from e
        except (ArtNotRunning, GuiCmdTimeout, BackendError) as e:
            raise self.map_backend_error(e) from e
        return shared_ops.parse_spots_response(
            reply,
            size,
            space,
            stage,
            live_error,
            bad_code="bad_reply",
            bad_reply_message=lambda raw, _e: f"unexpected sample-spots reply from ART: {raw!r:.300}",
        )

    def sample_spots(
        self,
        path: str,
        spots: list[Spot],
        size: int = DEFAULT_SIZE,
        space: str = "working",
        stage: Stage = "source",
    ) -> SpotSamples:
        points = [(s.x, s.y) for s in spots]
        own = [s.size for s in spots]
        check_spots(points, size, space, None, live_error, stage, own)
        self.ensure_active(path)
        check_spots(points, size, space, self.active_image_size(), live_error, stage, own)
        return shared_ops.run_spot_plan(
            points,
            own,
            size,
            lambda batch, run_size: self.fetch_spots(batch, run_size, space, stage),
            lambda e, label: live_error(e.code, f"{e.message} ({label})") if isinstance(e, LiveError) else e,
            error_types=(LiveError,),
            max_workers=1,
        )

    def film_estimate(self, adjustments: Adjustments | None, profile: KeyFile) -> Estimate | None:
        return shared_ops.estimate_film_negative(
            adjustments,
            profile,
            self.active_image_size,
            lambda spots, size, space: self.fetch_spots(spots, size, space),
            lambda e: UNSUPPORTED_SPOTS if isinstance(e, LiveError) and e.code == "unsupported" else None,
        )

    def preview_stats(
        self,
        path: str,
        max_size: int,
        histogram: bool,
        region: Region | None,
        bins: int | None,
        detail: str,
        lum_min: int | None,
        lum_max: int | None,
    ) -> ImageStats:
        self.ensure_active(path)
        whole = self.active_image_size()
        output = self.previews.new_file("stats", ".png")
        try:
            cmd = ["preview", str(output), *shared_ops.preview_scale_args(whole, max_size)]
            self.call(*cmd, timeout=self.timeout + ART_PREVIEW_WAIT)
            return shared_ops.compute_preview_stats(
                output,
                histogram,
                region,
                bins,
                detail,
                lum_min,
                lum_max,
                live_error,
                bad_code="bad_reply",
                bad_prefix="ART's preview is not a readable image: ",
            )
        finally:
            output.unlink(missing_ok=True)

    def image_stats(
        self,
        path: str | None = None,
        paths: list[str] | None = None,
        max_size: int = PREVIEW_SIZE,
        histogram: bool = False,
        detail: Detail | None = None,
        region: Region | None = None,
        bins: int | None = None,
        lum_min: int | None = None,
        lum_max: int | None = None,
        stage: StatsStage = "display",
    ) -> ImageStats | StatsBatch:
        if stage != "display":
            check_stage_stats(stage, None, None, None, None, live_error)
            raise live_error("unsupported", STAGE_ONLY_RENDER.format(stage=stage))
        check_stats_call(path, paths, max_size, MAX_PREVIEW_SIZE, region, bins, detail, lum_min, lum_max, live_error)
        level = stats_detail(detail, paths is not None)
        if paths is None:
            assert path is not None
            return self.preview_stats(path, max_size, histogram, region, bins, level, lum_min, lum_max)
        items: list[StatsItem] = []
        for each in paths:
            try:
                items.append(
                    StatsItem(
                        path=each,
                        stats=self.preview_stats(each, max_size, histogram, region, bins, level, lum_min, lum_max),
                    )
                )
            except LiveError as e:
                if e.code == "art_not_running":
                    raise
                items.append(StatsItem(path=each, error=str(e)))
        return StatsBatch(items=items, failed=sum(item.error is not None for item in items))
