"""The Render server's state and the operations its tools share.

A ``RenderSession`` owns the per-image locks and the ``ArtBackend`` (in-process
libART) the operations share; the working profiles and the frame-size cache
live in its ``ProfileStore`` (in memory unless another is given). A working
profile is only reachable through ``image(path)`` (or ``open``/``reset``),
which hold that image's lock, so a tool can't read or change one without it.
"""

import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from art_mcp import artdir, keyfile, ops, sidecar
from art_mcp.backend import ArtBackend, BackendError, BackendTimeout, BackendUnsupported
from art_mcp.concurrency import ImageLocks, image_key
from art_mcp.frame import Rect
from art_mcp.keyfile import KeyFile
from art_mcp.layering import overlay, resolve_layer_uris
from art_mcp.preview import PreviewFolder
from art_mcp.printprojection import GROUP as PRINT_PROJECTION_GROUP
from art_mcp.profile import WorkingChanges, crop_problem, crop_rect, ppversion_of
from art_mcp.render.errors import render_error
from art_mcp.render.store import MemoryStore, ProfileStore, WorkingProfile
from art_mcp.schema import Crop as CropAdjustment

ProfileSource = Literal["sidecar", "default"]
OpenSource = Literal["sidecar", "default", "profile"]
"""Where ``open`` took the working profile from; ``profile`` is the file given
to it."""

FRAME_GROUPS = ("Coarse Transformation", "RAW")
"""Profile groups (by name or prefix) that change the size of the frame
``[Crop]`` addresses: coarse rotation/flip and the raw border."""


def frame_signature(profile: KeyFile) -> str:
    """Stable cache-key fragment for the frame-defining groups of ``profile``."""
    groups = {
        name: values
        for name, values in profile.items()
        if any(name == g or name.startswith(g + " ") for g in FRAME_GROUPS)
    }
    return keyfile.dumps(groups)


def read_preset(path: Path) -> KeyFile:
    """The keys of the ``.arp`` at ``path`` (partial or complete), with the
    file references that depend on ``path``'s folder made absolute."""
    try:
        loaded = keyfile.loads(path.read_text(encoding="utf-8"))
        return resolve_layer_uris(loaded, path.resolve().parent)
    except FileNotFoundError as e:
        raise render_error("not_found", f"profile {path} does not exist") from e
    except ValueError as e:
        raise render_error("out_of_range", f"profile {path} is not a processing profile (.arp): {e}") from e


class RenderSession:
    def __init__(
        self,
        backend: ArtBackend,
        config_dir: Path,
        previews: PreviewFolder,
        inline_previews: bool = False,
        store: ProfileStore | None = None,
        locks: ImageLocks | None = None,
        open_editor_files: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        self.backend = backend
        self.config_dir = config_dir
        self.previews = previews
        self.inline_previews = inline_previews
        self.store: ProfileStore = store if store is not None else MemoryStore()
        self._locks = locks if locks is not None else ImageLocks()
        self.open_editor_files = open_editor_files
        self._art_version: str | None = None
        self._version_info: dict[str, Any] | None = None
        self._version_guard = threading.Lock()
        self.authorized_stock_roots: list[Path] = []
        self.attached_stock_files: set[Path] = set()
        self.last_sheets_folder: Path | None = None
        """The ``folder`` the last recorded ``contact_sheet`` saved a pass under
        (the parent of its ``sheets`` folder): the default of later calls."""

    @property
    def max_workers(self) -> int:
        return max(1, self.backend.max_workers)

    def close(self) -> None:
        self.backend.close()

    # -- backend helpers -------------------------------------------------

    def run_on(self, eng: ArtBackend, verb: str, *args: Any) -> dict[str, Any]:
        """Run ``verb`` on ``eng``, mapping backend failures to ``RenderError``."""
        try:
            return eng.run(verb, *args)
        except BackendTimeout as e:
            raise render_error("timeout", str(e)) from e
        except BackendUnsupported as e:
            raise render_error("unsupported", str(e)) from e
        except BackendError as e:
            raise render_error("render_failed", str(e)) from e

    def parse_params(self, reply: dict[str, Any]) -> KeyFile:
        return ops.parse_params_reply(reply, render_error, bad_code="render_failed")

    def apply_profile_text(
        self, eng: ArtBackend, image: Path, profile_text: str, *, open_image: bool = True
    ) -> None:
        """Open ``image`` (unless ``open_image=False``) and apply ``profile_text``
        on an exclusive engine handle. Verifies Print Projection capability and
        retention whenever ``[Print Projection]/Enabled=true`` is requested."""
        pp: dict[str, str] = {}
        pp_enabled = False
        if f"[{PRINT_PROJECTION_GROUP}]" in profile_text:
            try:
                parsed = keyfile.loads(profile_text)
                pp = parsed.get(PRINT_PROJECTION_GROUP, {})
                pp_enabled = pp.get("Enabled") == "true"
            except ValueError:
                pass
        if pp_enabled:
            self.require_print_projection(target=pp.get("Target"), eng=eng)
        if open_image:
            self.run_on(eng, "open", str(image))
        temp = self.previews.new_file("profile", ".arp")
        try:
            temp.write_text(profile_text, encoding="utf-8")
            self.run_on(eng, "apply", str(temp))
            if pp_enabled:
                applied = self.parse_params(self.run_on(eng, "get-params"))
                ops.verify_print_projection_retained(applied, render_error, requested=pp)
        finally:
            temp.unlink(missing_ok=True)

    def stage_stats(self, image: Path, profile_text: str, args: list[str]) -> dict[str, Any]:
        """``stage-stats`` with ``args`` of ``image`` rendered with ``profile_text``
        (a complete profile). From the file in one go where ART can: opening the
        image first computes a preview of it twice that the statistics do not use,
        and they decode the file again themselves."""
        with self.backend.session() as eng:
            from_file = self.version_info(eng=eng).get("stage_stats_file") is True
            if from_file:
                pp = keyfile.loads(profile_text).get(PRINT_PROJECTION_GROUP, {})
                if pp.get("Enabled") == "true":
                    self.require_print_projection(target=pp.get("Target"), eng=eng)
                temp = self.previews.new_file("profile", ".arp")
                try:
                    temp.write_text(profile_text, encoding="utf-8")
                    return self.run_on(eng, "stage-stats", *args, "--file", str(image), "--profile", str(temp))
                finally:
                    temp.unlink(missing_ok=True)
        with self.backend.session(image) as eng:
            self.apply_profile_text(eng, image, profile_text)
            return self.run_on(eng, "stage-stats", *args)

    def _apply_and_read(self, eng: ArtBackend, profile: KeyFile) -> KeyFile:
        pp = profile.get(PRINT_PROJECTION_GROUP, {})
        pp_enabled = pp.get("Enabled") == "true"
        if pp_enabled:
            self.require_print_projection(target=pp.get("Target"), eng=eng)
        temp = self.previews.new_file("profile", ".arp")
        try:
            temp.write_text(keyfile.dumps(profile), encoding="utf-8")
            self.run_on(eng, "apply", str(temp))
            applied = self.parse_params(self.run_on(eng, "get-params"))
            if pp_enabled:
                ops.verify_print_projection_retained(applied, render_error, requested=pp)
            return applied
        finally:
            temp.unlink(missing_ok=True)

    def _default_on(self, eng: ArtBackend) -> KeyFile:
        """ART's default profile for the image open on ``eng``, as ART reads
        it back from a file. What ``apply :default`` leaves is not that: when
        ART loads a profile it turns histogram matching off once the matched
        curve is in the profile, and fills in what it read from the image (a
        ``Camera`` white balance's temperature and green). Every other working
        profile has been loaded from a file (a sidecar, a save, a preset laid
        over it), so the default is held as one too: comparing with it, or
        loading it again, then shows only what was changed."""
        self.run_on(eng, "apply", ":default")
        written = self.parse_params(self.run_on(eng, "get-params"))
        self.run_on(eng, "apply", ":neutral")
        return self._apply_and_read(eng, written)

    def version_info(self, eng: ArtBackend | None = None) -> dict[str, Any]:
        """Return cached ``get-version`` capabilities.

        ``self._version_guard`` is strictly a leaf lock (never held across
        backend I/O) and ``eng`` is used directly when the caller already holds
        a backend lease, preventing nested-lease and lock-order deadlocks.
        """
        with self._version_guard:
            cached = self._version_info
        if cached is not None:
            return dict(cached)
        runner = eng if eng is not None else self.backend
        reply = self.run_on(runner, "get-version")
        if not isinstance(reply, dict):
            raise render_error("render_failed", f"unexpected get-version reply: {reply!r}")
        snapshot = dict(reply)
        with self._version_guard:
            if self._version_info is None:
                self._version_info = snapshot
            return dict(self._version_info)

    def art_version(self, eng: ArtBackend | None = None) -> str:
        with self._version_guard:
            if self._art_version is not None:
                return self._art_version
        info = self.version_info(eng=eng)
        version = info.get("version")
        if not isinstance(version, str) or not version.strip():
            raise render_error("render_failed", f"unexpected get-version reply: {info!r}")
        cleaned = version.strip()
        with self._version_guard:
            if self._art_version is None:
                self._art_version = cleaned
            return self._art_version

    def require_print_projection(
        self, target: str | None = None, *, eng: ArtBackend | None = None
    ) -> None:
        ops.require_print_projection_support(self.version_info(eng=eng), render_error, target=target)

    def require_export_intent(self, intent: str, *, eng: ArtBackend | None = None) -> None:
        if intent == "display":
            return
        ops.require_export_intent_support(self.version_info(eng=eng), intent, render_error)

    def require_stage_stats_stage(self, stage: str, *, eng: ArtBackend | None = None) -> None:
        if stage in ("display", "converted"):
            return
        ops.require_stage_stats_support(self.version_info(eng=eng), stage, render_error)

    # -- the locking path ------------------------------------------------

    @contextmanager
    def image(self, path: str | Path) -> Iterator[WorkingProfile]:
        """Hold the lock of the open image at ``path`` and yield its working
        profile; ``not_open`` if it isn't open. Everything that reads or
        changes a working profile, or renders it, runs inside this."""
        with self._locks.hold(path):
            yield self._opened(path)

    @contextmanager
    def locked_folder(self, folder: Path) -> Iterator[None]:
        """Hold the lock of ``folder``, for writing a numbered file into it
        without two calls taking the same number. Never taken while an
        image's lock is held."""
        with self._locks.hold(folder):
            yield

    def open(self, image: Path, profile: Path | None = None) -> OpenSource:
        """Load ``image``'s profile (its sidecar, else ART's default) as its
        working profile, replacing any it had. With ``profile`` (an ``.arp``,
        full or partial) it is that file over ART's default profile instead,
        and the image's own sidecar is not read."""
        with self._locks.hold(image):
            origin, _ = self._load(image, None, profile)
            return origin

    def open_with_metadata(
        self, image: Path, profile: Path | None = None
    ) -> tuple[OpenSource, tuple[dict[str, Any], dict[str, Any]] | None]:
        """Like ``open``, also reading ``(get-metadata, get-info)`` on the same
        backend session (None if metadata cannot be read)."""
        with self._locks.hold(image):
            return self._load(image, None, profile, read_meta=True)

    def reset(self, path: str, to: ProfileSource) -> ProfileSource:
        """Reload the open image's working profile from ``to``."""
        with self.image(path) as wp:
            self._load(wp.image, to)
        return to

    def open_ppversions(self) -> list[int | None]:
        """The profile versions of the open images. Not locked: it reads one
        value from each and must not wait for a long render or export."""
        return [ppversion_of(wp.changes.profile) for wp in self.store.all()]

    def _opened(self, path: str | Path) -> WorkingProfile:
        wp = self.store.get(Path(path).resolve())
        if wp is None:
            raise render_error("not_open", f"{path} is not open; call open_image first")
        return wp

    def _load(
        self,
        image: Path,
        source: ProfileSource | None,
        preset: Path | None = None,
        *,
        read_meta: bool = False,
    ) -> tuple[OpenSource, tuple[dict[str, Any], dict[str, Any]] | None]:
        """Resolve ``image``'s complete processing profile via libART and make
        it the working profile. ``source`` None means the sidecar if there is
        one, else ART's default profile; ``preset`` (an ``.arp``) means that
        file laid over ART's default profile (``layering.overlay``), without
        looking at the sidecar (so none is the baseline for saving). Caller
        holds the lock."""
        sidecar_bytes = None
        origin: OpenSource = "profile"
        if preset is None:
            sidecar_file = artdir.sidecar_path(image, self.config_dir)
            sidecar_bytes = sidecar.read(sidecar_file)
            if source == "sidecar" and sidecar_bytes is None:
                raise render_error("not_found", f"{image.name} has no sidecar ({sidecar_file})")
            origin = source or ("sidecar" if sidecar_bytes is not None else "default")

        preset_keys = read_preset(preset) if preset is not None else None
        default: KeyFile | None = None
        raw_meta: tuple[dict[str, Any], dict[str, Any]] | None = None
        with self.backend.session(image) as eng:
            self.run_on(eng, "open", str(image))
            if preset_keys is not None:
                default = self._default_on(eng)
                profile = self._apply_and_read(eng, overlay(default, preset_keys))
            elif origin == "sidecar" and sidecar_bytes is not None:
                # Apply the exact bytes hashed above so a concurrent sidecar
                # edit on disk cannot make the baseline and loaded profile disagree.
                # Resolve file references relative to the sidecar's own folder
                # (a custom stock, an input ICC or flat-field beside the image)
                # before copying into the temp previews folder.
                parsed_sidecar = sidecar.parse(sidecar_bytes)
                resolved_sidecar = resolve_layer_uris(parsed_sidecar, sidecar_file.resolve().parent)
                pp_sidecar = resolved_sidecar.get(PRINT_PROJECTION_GROUP, {})
                pp_enabled = pp_sidecar.get("Enabled") == "true"
                if pp_enabled:
                    self.require_print_projection(target=pp_sidecar.get("Target"), eng=eng)
                sidecar_copy = self.previews.new_file("sidecar", ".arp")
                try:
                    if resolved_sidecar is not parsed_sidecar:
                        sidecar_copy.write_text(keyfile.dumps(resolved_sidecar), encoding="utf-8")
                    else:
                        sidecar_copy.write_bytes(sidecar_bytes)
                    self.run_on(eng, "apply", ":neutral")
                    self.run_on(eng, "apply", str(sidecar_copy))
                    profile = self.parse_params(self.run_on(eng, "get-params"))
                    if pp_enabled:
                        ops.verify_print_projection_retained(profile, render_error, requested=pp_sidecar)
                finally:
                    sidecar_copy.unlink(missing_ok=True)
            else:
                profile = self._default_on(eng)
                default = {group: dict(entries) for group, entries in profile.items()}
            if read_meta:
                try:
                    meta = eng.run("get-metadata", "--no-edits")
                    try:
                        info = eng.run("get-info")
                    except BackendError:
                        info = {}
                    raw_meta = (meta, info)
                except BackendError:
                    pass

        self.store.put(
            WorkingProfile(
                image=image,
                changes=WorkingChanges(profile),
                sidecar_keys=sidecar.parse(sidecar_bytes),
                sidecar_hash=sidecar.hash_or_none(sidecar_bytes),
                token=uuid.uuid4().hex,
                default=default,
            )
        )
        return origin, raw_meta

    def layered_profile(self, wp: WorkingProfile, preset: Path) -> KeyFile:
        """``wp``'s working profile with ``preset`` (an ``.arp``, full or
        partial) laid over it: the preset's keys win, every other key stays
        (``layering.overlay``), and ART loads the result and writes it back
        complete. Doesn't change ``wp``; call with the image's lock held."""
        return self.complete_profile(wp.image, overlay(wp.changes.profile, read_preset(preset)))

    def complete_profile(self, image: Path, profile: KeyFile) -> KeyFile:
        """``profile`` as ART loads it for ``image`` and writes it back:
        complete, in ART's own spelling of every value."""
        with self.backend.session(image) as eng:
            self.run_on(eng, "open", str(image))
            return self._apply_and_read(eng, profile)

    def saved_profile(self, image: Path, profile: KeyFile) -> KeyFile:
        """``profile`` as ART reads it from ``image``'s sidecar and writes it
        back: what loading a sidecar that holds it gives (``_load``), in ART's
        own spelling of every value."""
        with self.backend.session(image) as eng:
            self.run_on(eng, "open", str(image))
            self.run_on(eng, "apply", ":neutral")
            return self._apply_and_read(eng, profile)

    def resolve_default(self, image: Path) -> KeyFile:
        """ART's default processing profile for ``image`` (dynamic rules applied)."""
        with self.backend.session(image) as eng:
            self.run_on(eng, "open", str(image))
            return self._default_on(eng)

    def commit(self, wp: WorkingProfile) -> None:
        """Hand a working profile back to the store after changing it (call
        with the image's lock held)."""
        self.store.put(wp)

    def default_profile(self, wp: WorkingProfile) -> KeyFile:
        """ART's default profile for the open image, resolved via ``apply :default``
        the first time and kept with its working profile after that (call with
        the image's lock held)."""
        if wp.default is None:
            wp.default = self.resolve_default(wp.image)
            self.commit(wp)
        return wp.default

    # -- the frame (call with the image's lock held) -----------------------

    def frame_of(self, wp: WorkingProfile) -> Rect:
        """The area, in the pixels ART's ``[Crop]`` addresses, that a region's
        fractions refer to: the working profile's crop if it has one (so a
        region is a fraction of the image as previewed), else the whole frame."""
        profile = wp.changes.profile
        x, y, w, h = crop_rect(profile)
        if profile.get("Crop", {}).get("Enabled") == "true" and x >= 0 and y >= 0 and w > 0 and h > 0:
            return Rect(x, y, w, h)

        return self.whole_frame(wp)

    def check_crop(self, wp: WorkingProfile, crop: CropAdjustment) -> None:
        """Reject a crop rectangle that doesn't fit the image's frame; fields
        not in the request keep the working profile's values."""

        def frame() -> tuple[int, int]:
            whole = self.whole_frame(wp)
            return whole.w, whole.h

        problem = crop_problem(wp.changes.profile, crop, frame)
        if problem:
            raise render_error("out_of_range", problem)

    def whole_frame(self, wp: WorkingProfile) -> Rect:
        """The whole frame ART's ``[Crop]`` addresses, read via ``get-info``
        and cached per image file and frame-defining profile groups."""
        profile = wp.changes.profile
        stat = wp.image.stat()
        key = (image_key(wp.image), stat.st_mtime_ns, stat.st_size, frame_signature(profile))
        frame = self.store.get_frame(key)
        if frame is None:
            with self.backend.session(wp.image) as eng:
                self.apply_profile_text(eng, wp.image, keyfile.dumps(profile))
                info = self.run_on(eng, "get-info")
            size = ops.extract_frame_size(info)
            if size is None:
                raise render_error("render_failed", f"ART get-info returned invalid frame size: {info!r}")
            frame = Rect(0, 0, *size)
            self.store.put_frame(key, frame)
        return frame
