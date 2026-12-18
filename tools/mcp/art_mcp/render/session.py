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

from art_mcp import artdir, keyfile, sidecar
from art_mcp.backend import ArtBackend, BackendError, BackendTimeout, BackendUnsupported
from art_mcp.concurrency import ImageLocks, image_key
from art_mcp.frame import Rect
from art_mcp.keyfile import KeyFile
from art_mcp.layering import overlay
from art_mcp.metadata import Exiftool
from art_mcp.preview import PreviewFolder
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
    """The keys of the ``.arp`` at ``path`` (partial or complete)."""
    try:
        return keyfile.loads(path.read_text(encoding="utf-8"))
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
        exiftool: Exiftool | None = None,
        inline_previews: bool = False,
        store: ProfileStore | None = None,
        locks: ImageLocks | None = None,
        open_editor_files: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        self.backend = backend
        self.config_dir = config_dir
        self.previews = previews
        self.exiftool = exiftool
        self.inline_previews = inline_previews
        self.store: ProfileStore = store if store is not None else MemoryStore()
        self._locks = locks if locks is not None else ImageLocks()
        self.open_editor_files = open_editor_files
        self._art_version: str | None = None
        self._version_guard = threading.Lock()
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
        text = reply.get("params")
        if not isinstance(text, str):
            raise render_error("render_failed", "ART returned no profile text from get-params")
        try:
            return keyfile.loads(text)
        except ValueError as e:
            raise render_error("render_failed", f"ART returned a profile that does not parse: {e}") from e

    def apply_profile_text(self, eng: ArtBackend, image: Path, profile_text: str) -> None:
        """Open ``image`` and apply ``profile_text`` on an exclusive engine handle."""
        self.run_on(eng, "open", str(image))
        temp = self.previews.new_file("profile", ".arp")
        try:
            temp.write_text(profile_text, encoding="utf-8")
            self.run_on(eng, "apply", str(temp))
        finally:
            temp.unlink(missing_ok=True)

    def _apply_and_read(self, eng: ArtBackend, profile: KeyFile) -> KeyFile:
        temp = self.previews.new_file("profile", ".arp")
        try:
            temp.write_text(keyfile.dumps(profile), encoding="utf-8")
            self.run_on(eng, "apply", str(temp))
            return self.parse_params(self.run_on(eng, "get-params"))
        finally:
            temp.unlink(missing_ok=True)

    def art_version(self) -> str:
        with self._version_guard:
            if self._art_version is None:
                reply = self.run_on(self.backend, "get-version")
                version = reply.get("version")
                if not isinstance(version, str) or not version.strip():
                    raise render_error("render_failed", f"unexpected get-version reply: {reply!r}")
                self._art_version = version.strip()
            return self._art_version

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
        backend session when ``self.exiftool is None`` (None if metadata cannot
        be read)."""
        with self._locks.hold(image):
            return self._load(image, None, profile, read_meta=self.exiftool is None)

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
                self.run_on(eng, "apply", ":default")
                default = self.parse_params(self.run_on(eng, "get-params"))
                profile = self._apply_and_read(eng, overlay(default, preset_keys))
            elif origin == "sidecar" and sidecar_bytes is not None:
                # Apply the exact bytes hashed above so a concurrent sidecar
                # edit on disk cannot make the baseline and loaded profile disagree.
                sidecar_copy = self.previews.new_file("sidecar", ".arp")
                try:
                    sidecar_copy.write_bytes(sidecar_bytes)
                    self.run_on(eng, "apply", ":neutral")
                    self.run_on(eng, "apply", str(sidecar_copy))
                    profile = self.parse_params(self.run_on(eng, "get-params"))
                finally:
                    sidecar_copy.unlink(missing_ok=True)
            else:
                self.run_on(eng, "apply", ":default")
                profile = self.parse_params(self.run_on(eng, "get-params"))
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

    def resolve_default(self, image: Path) -> KeyFile:
        """ART's default processing profile for ``image`` (dynamic rules applied)."""
        with self.backend.session(image) as eng:
            self.run_on(eng, "open", str(image))
            self.run_on(eng, "apply", ":default")
            return self.parse_params(self.run_on(eng, "get-params"))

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
            width, height = info.get("full_width"), info.get("full_height")
            if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
                raise render_error("render_failed", f"ART get-info returned invalid frame size: {info!r}")
            frame = Rect(0, 0, width, height)
            self.store.put_frame(key, frame)
        return frame
