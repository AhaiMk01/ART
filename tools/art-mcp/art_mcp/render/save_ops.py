"""Save operations: save_sidecar, save_partial_profile.

``save_sidecar`` is split into steps so a front end that can ask the user
about a conflict (the MCP tool, by elicitation) can do so between them,
without the image's lock held: ``check_not_in_editor``, ``prepare_save``,
``conflict_error`` / ``commit_save``. A front end that can't ask (the CLI)
calls ``save_sidecar``, which does all of it and fails with ``conflict``
unless ``on_conflict`` is given.

What is written is the profile as ART reads it and writes it back
(``RenderSession.saved_profile``), not the working profile's own text: an edit
keeps the spelling it was given, and ART respells every value when it saves.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from art_mcp import artdir, keyfile, sidecar
from art_mcp.concurrency import image_key
from art_mcp.layering import resolve_layer_uris
from art_mcp.printprojection import rebase_profile_stock_uris
from art_mcp.profile import UnknownKey, WorkingChanges, check_exclusions, drop_excluded, partial_vs_default
from art_mcp.render.errors import RenderError, render_error
from art_mcp.render.session import RenderSession

OnConflict = Literal["merge", "overwrite", "cancel"]
SaveHow = Literal["written", "merged", "overwritten", "cancelled"]


class SaveResult(BaseModel):
    saved: bool
    path: str
    """The sidecar file."""
    how: SaveHow
    """`written` (nothing had changed there), `merged`, `overwritten` or
    `cancelled` (nothing saved)."""


PartialBaseline = Literal["opened", "default"]
PARTIAL_BASELINES = ("opened", "default")
"""What ``save_partial_profile`` measures the saved keys against: the profile
as loaded (or last saved), or ART's default profile for the image."""


class PartialProfileResult(BaseModel):
    written: bool
    """False when there is nothing to write (no file then): the agent has
    changed nothing since the profile was loaded or last saved, or with `vs`
    `default` nothing differs from ART's default profile."""
    path: str
    keys: dict[str, int] | list[str]
    """What was written, the values that differ from the `vs` baseline (and
    weren't excluded), in the working profile's order: how many keys each
    `[Group]` got, or with `verbose` every `[Group] Key` entry. A Color
    Correction region key brings every region key along."""
    total: int
    """How many keys were written."""
    vs: PartialBaseline
    """The baseline the keys were measured against: `opened` (the values the
    agent changed since the profile was loaded or last saved) or `default`
    (ART's default profile for the image)."""


GUARD_TIMEOUT = 5.0
"""How long save_sidecar waits for a running ART to say what it has open."""


def _query_gui_open_files() -> list[str]:
    """Ask a running ART GUI which files it has open via official ``ART --cmd get-files``.
    Returns ``[]`` when no GUI is running or the GUI backend is unavailable."""
    from art_mcp.backend import GuiCmdBackend

    try:
        files = GuiCmdBackend(timeout=GUARD_TIMEOUT).run("get-files")
    except Exception:
        return []
    return [f for f in files if isinstance(f, str)] if isinstance(files, list) else []


def open_in_art(image: Path, session: RenderSession) -> bool:
    """Whether a running ART GUI reports ``image`` open in its editor.
    False when none runs or it doesn't answer: then it can't be told."""
    try:
        files = session.open_editor_files() if session.open_editor_files is not None else _query_gui_open_files()
    except Exception:
        return False
    key = image_key(image)
    return any(isinstance(p, str) and image_key(Path(p).resolve()) == key for p in files)


@dataclass
class SavePlan:
    """What ``prepare_save`` found: enough to decide, and later to write
    only if nothing moved meanwhile."""

    token: str
    """The working profile's load (``WorkingProfile.token``) that was checked."""
    target: Path
    current: bytes | None
    """The sidecar's bytes when checked."""
    changed_on_disk: bool
    theirs: list[str]
    """Keys changed in the sidecar since it was loaded (when it changed)."""
    ours: list[str]
    """Keys the agent changed (when the sidecar changed)."""


def check_not_in_editor(session: RenderSession, path: str) -> None:
    """``open_in_editor`` while a running ART has the image open (it would
    overwrite the sidecar with its own profile); ``not_open`` if the image
    isn't open here. Talks to ART, so it may take a few seconds."""
    with session.image(path) as wp:
        image = wp.image
    if open_in_art(image, session):
        raise render_error(
            "open_in_editor",
            f"{image} is open in ART's editor, which doesn't reload sidecars and "
            "would overwrite this one when it saves; edit it with the "
            "Live server (official tools/mcp/art_mcp_server.py), or close it in "
            "ART first",
        )


def prepare_save(session: RenderSession, path: str) -> SavePlan:
    """Compare the sidecar on disk with the one the working profile was
    loaded against."""
    with session.image(path) as wp:
        target = artdir.sidecar_path(wp.image, session.config_dir)
        current = sidecar.read(target)
        changed_on_disk = sidecar.hash_or_none(current) != wp.sidecar_hash
        theirs: list[str] = []
        ours: list[str] = []
        if changed_on_disk:
            theirs = sidecar.changed_keys(wp.sidecar_keys, sidecar.parse(current))
            ours = sidecar.changed_keys({}, wp.changes.partial_profile())
        return SavePlan(wp.token, target, current, changed_on_disk, theirs, ours)


def conflict_error(plan: SavePlan) -> RenderError:
    return render_error(
        "conflict",
        "the sidecar is not the one the working profile was loaded against (it changed "
        "since, or the profile came from open_image's `profile`, which doesn't read it). "
        "Changed in the sidecar: "
        f"{', '.join(plan.theirs) or '(nothing that parses)'}. Changed by the agent: "
        f"{', '.join(plan.ours) or '(nothing)'}. Ask the user, then call again with "
        "on_conflict: merge (agent's changes onto the current sidecar), "
        "overwrite, or cancel.",
    )


def commit_save(
    session: RenderSession, path: str, plan: SavePlan, on_conflict: OnConflict | None
) -> SaveResult:
    """Write the sidecar as ``plan`` and ``on_conflict`` say (``on_conflict``
    is needed when the sidecar changed on disk)."""
    if plan.changed_on_disk and on_conflict == "cancel":
        return SaveResult(saved=False, path=str(plan.target), how="cancelled")
    if plan.changed_on_disk and on_conflict is None:
        raise conflict_error(plan)
    target = plan.target
    with session.image(path) as wp:
        if wp.token != plan.token:
            raise render_error(
                "conflict", "the image was reopened or reset while saving; save again"
            )
        if sidecar.hash_or_none(sidecar.read(target)) != sidecar.hash_or_none(plan.current):
            raise render_error(
                "conflict",
                "the sidecar changed again while saving; call save_sidecar again",
            )
        # Read the working profile only now, so edits made while the user
        # was answering are saved too.
        profile = wp.changes.profile
        how: SaveHow = "overwritten" if plan.changed_on_disk else "written"
        if plan.changed_on_disk and on_conflict == "merge" and plan.current is not None:
            # The agent's changes onto the sidecar as it is now, whose other
            # values the working profile takes too.
            theirs = resolve_layer_uris(sidecar.parse(plan.current), target.parent)
            profile = sidecar.merge(profile, sidecar.merge(theirs, wp.changes.partial_profile()))
            how = "merged"
        # The file holds the profile as ART reads and writes it, so it is what
        # opening it gives and what any later save of it writes: an edit's own
        # spelling of a value (`1.50`, a plain path) is not a change of the file.
        # The working profile follows the file.
        profile = session.saved_profile(wp.image, profile)
        text = keyfile.dumps(rebase_profile_stock_uris(profile, target.parent))
        data = text.encode("utf-8")
        sidecar.write_with_backup(target, text)
        wp.changes = WorkingChanges(profile)
        wp.sidecar_hash = sidecar.file_hash(data)
        wp.sidecar_keys = sidecar.parse(data)
        session.commit(wp)
    return SaveResult(saved=True, path=str(target), how=how)


def save_sidecar(
    session: RenderSession, path: str, on_conflict: OnConflict | None = None
) -> SaveResult:
    """The whole save for a front end that can't ask the user: a sidecar
    that changed on disk is a ``conflict`` unless ``on_conflict`` is given."""
    check_not_in_editor(session, path)
    plan = prepare_save(session, path)
    return commit_save(session, path, plan, on_conflict)


def save_partial_profile(
    session: RenderSession,
    path: str,
    dest: str,
    overwrite: bool = False,
    exclude: list[str] | None = None,
    vs: str = "opened",
    verbose: bool = False,
) -> PartialProfileResult:
    """Write the working profile's partial profile (see the tool): the keys
    changed since opened, or those differing from ART's default, less the
    ``exclude`` entries. The result counts the keys per group, or with
    ``verbose`` lists them."""
    exclude = exclude or []
    if vs not in PARTIAL_BASELINES:
        raise render_error(
            "out_of_range", f"vs must be one of {', '.join(PARTIAL_BASELINES)}, not {vs!r}"
        )
    baseline: PartialBaseline = "default" if vs == "default" else "opened"
    with session.image(path) as wp:
        profile = wp.changes.profile
        try:
            check_exclusions(profile, exclude)
        except UnknownKey as e:
            raise render_error("unknown_key", str(e)) from e
        target = Path(dest).resolve()
        if not target.parent.is_dir():
            raise render_error("not_found", f"folder {target.parent} does not exist")
        if target.exists() and not overwrite:
            raise render_error("exists", f"{target} exists; pass overwrite=true to replace it")
        if baseline == "default":
            # The first time for this image this runs art-cli (and may fail).
            partial = partial_vs_default(profile, session.default_profile(wp))
        else:
            partial = wp.changes.partial_profile()
        drop_excluded(partial, exclude)
        written = bool(partial)
        if written:
            sidecar.write_atomic(target, keyfile.dumps(rebase_profile_stock_uris(partial, target.parent)))
        counts = {group: len(entries) for group, entries in partial.items()}
        keys: dict[str, int] | list[str] = sidecar.changed_keys({}, partial) if verbose else counts
        return PartialProfileResult(
            written=written, path=str(target), keys=keys, total=sum(counts.values()), vs=baseline
        )
