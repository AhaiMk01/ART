"""Export operations: export_image and export_batch."""

import os
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer

from art_mcp import artdir, keyfile, ops
from art_mcp.concurrency import image_key
from art_mcp.layering import overlay
from art_mcp.printprojection import GROUP as PRINT_PROJECTION_GROUP
from art_mcp.printprojection import rebase_profile_stock_uris
from art_mcp.render.errors import RenderError, render_error
from art_mcp.render.session import RenderSession, read_preset

EXPORT_SUFFIXES = {"jpeg": ".jpg", "tiff": ".tif", "png": ".png"}
EXPORT_FORMATS = {"jpeg": "jpg", "tiff": "tif", "png": "png"}
EXPORT_BIT_DEPTHS = {
    "jpeg": ("8",),
    "png": ("8", "16"),
    "tiff": ("8", "16", "16f", "32"),
}
PROFILE_NAMES = ("output", "source")
RENDER_INTENTS = ("display", "scene_linear")


_EXPORT_META_FIELDS = (
    "render_intent",
    "requested_drt",
    "effective_drt",
    "suppressed_tools",
    "actual_view",
    "stock_sha256",
    "standards_sha256",
    "model_type",
    "quality",
    "working_profile",
    "output_profile",
    "gamut_compressor_active",
    "gamut_compressed",
    "gamut_affected_frac",
    "gamut_path",
)


class ExportResult(BaseModel):
    path: str
    """The exported image."""
    profile_path: str | None
    """The `.arp` written, when `write_profile` was set."""
    warnings: list[str] = []
    """art-cli's warnings (e.g. input profile replaced by the camera matrix)."""
    render_intent: str | None = None
    requested_drt: str | None = None
    effective_drt: str | None = None
    suppressed_tools: list[str] | None = None
    actual_view: str | None = None
    stock_sha256: str | None = None
    standards_sha256: str | None = None
    model_type: str | None = None
    quality: str | None = None
    working_profile: str | None = None
    output_profile: str | None = None
    gamut_compressor_active: bool | None = None
    gamut_compressed: bool | None = None
    gamut_affected_frac: float | None = None
    gamut_path: str | None = None

    @model_serializer(mode="wrap")
    def _omit_null_meta(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for field in _EXPORT_META_FIELDS:
            if data.get(field) is None:
                data.pop(field, None)
        return data


class BatchItem(BaseModel):
    path: str
    """The image to export."""
    profiles: list[str] | None = None
    """`.arp` files layered in order over ART's default profile (a set-wide
    preset, then this image's own partial profile); the image need not be
    open. Without them the image's working profile is exported (it must be
    open)."""


class BatchItemResult(BaseModel):
    path: str
    output: str | None
    """The exported image; null when this item failed."""
    profile_path: str | None
    """The `.arp` written, when `write_profile` was set."""
    error: str | None
    """`<code>: <message>` when this item failed; the others still run."""
    warnings: list[str] = []
    render_intent: str | None = None
    requested_drt: str | None = None
    effective_drt: str | None = None
    suppressed_tools: list[str] | None = None
    actual_view: str | None = None
    stock_sha256: str | None = None
    standards_sha256: str | None = None
    model_type: str | None = None
    quality: str | None = None
    working_profile: str | None = None
    output_profile: str | None = None
    gamut_compressor_active: bool | None = None
    gamut_compressed: bool | None = None
    gamut_affected_frac: float | None = None
    gamut_path: str | None = None

    @model_serializer(mode="wrap")
    def _omit_null_meta(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for field in _EXPORT_META_FIELDS:
            if data.get(field) is None:
                data.pop(field, None)
        return data


class BatchResult(BaseModel):
    items: list[BatchItemResult]
    """One per requested item, in request order."""
    exported: int
    failed: int


@dataclass(frozen=True)
class OutputFormat:
    format: str
    quality: int | None
    bit_depth: str | None
    write_profile: bool
    profile_name: str = "output"
    render_intent: str = "display"


def move_over(source: Path, target: Path) -> None:
    """Move ``source`` to ``target``, replacing it; works across drives."""
    try:
        os.replace(source, target)
    except OSError:
        shutil.copyfile(source, target)  # temp folder on another drive
        source.unlink()


def export_verb_args(
    output: Path,
    out: OutputFormat,
    *,
    overwrite: bool = True,
    profile: Path | None = None,
) -> list[str]:
    """ServerCore / ``ART --cmd`` ``export`` arguments for ``out`` writing to ``output``."""
    args = [str(output), "--format", EXPORT_FORMATS[out.format]]
    if overwrite:
        args.append("--overwrite")
    if out.format == "jpeg":
        if out.quality is not None:
            args += ["--quality", str(out.quality)]
    elif out.format == "png":
        if out.bit_depth is not None:
            args += ["--bits", out.bit_depth]
    elif out.format == "tiff":
        if out.bit_depth == "16f":
            args += ["--bits", "16", "--float"]
        elif out.bit_depth is not None:
            args += ["--bits", out.bit_depth]
    if out.render_intent != "display":
        args += ["--intent", out.render_intent]
    if profile is not None:
        args += ["--profile", str(profile)]
    return args


def output_format(
    format: str,
    quality: int | None,
    bit_depth: int | str | None,
    write_profile: bool,
    profile_name: str = "output",
    render_intent: str = "display",
) -> OutputFormat:
    """The export settings, checked against what ART's ``export`` verb takes
    (``out_of_range`` otherwise)."""
    depth = None if bit_depth is None else str(bit_depth)  # 8 and "8" alike
    if format not in EXPORT_BIT_DEPTHS:
        raise render_error("out_of_range", f"format must be one of {', '.join(EXPORT_BIT_DEPTHS)}, not {format!r}")
    if quality is not None and format != "jpeg":
        raise render_error("out_of_range", f"quality applies to jpeg only, not {format}")
    if quality is not None and not 1 <= quality <= 100:
        raise render_error("out_of_range", f"quality must be 1..100, not {quality}")
    allowed = EXPORT_BIT_DEPTHS[format]
    if depth is not None and depth not in allowed:
        raise render_error("out_of_range", f"bit_depth for {format} must be one of {', '.join(allowed)}, not {depth!r}")
    if profile_name not in PROFILE_NAMES:
        raise render_error(
            "out_of_range", f"profile_name must be one of {', '.join(PROFILE_NAMES)}, not {profile_name!r}"
        )
    if profile_name != "output" and not write_profile:
        raise render_error("out_of_range", f"profile_name {profile_name!r} applies with write_profile only")
    if render_intent not in RENDER_INTENTS:
        raise render_error(
            "out_of_range", f"render_intent must be one of {', '.join(RENDER_INTENTS)}, not {render_intent!r}"
        )
    if render_intent == "scene_linear":
        if depth is None and format == "tiff":
            depth = "32"
        if format != "tiff" or depth != "32":
            raise render_error(
                "out_of_range",
                "render_intent 'scene_linear' requires 32-bit float TIFF "
                "(format='tiff', bit_depth=32) and OutputProfile='(none)'",
            )
    return OutputFormat(format, quality, depth, write_profile, profile_name, render_intent)


def profile_target(session: RenderSession, image: Path, dest: Path, out: OutputFormat) -> Path | None:
    """Where the `.arp` goes (None without ``write_profile``): ``<dest>.arp``,
    or with ``profile_name="source"`` the name ART gives ``image``'s own
    sidecar, in ``dest``'s folder. That one must not be the image's real
    sidecar, which happens when ``dest`` is in the image's folder
    (``out_of_range``, even with ``overwrite``)."""
    if not out.write_profile:
        return None
    if out.profile_name != "source":
        return Path(str(dest) + ".arp")
    sidecar = artdir.sidecar_path(image, session.config_dir)
    target = dest.with_name(sidecar.name)
    if image_key(target) == image_key(sidecar):
        raise render_error(
            "out_of_range",
            f"{target} is {image.name}'s own sidecar; export to another folder to name the profile after the image",
        )
    return target


def refuse_image_itself(image: Path, dest: Path) -> None:
    """``exists`` when ``dest`` is ``image``: an export must never replace its source, even with ``overwrite``."""
    if image_key(image.resolve()) == image_key(dest):
        raise render_error("exists", f"{dest} is the image itself; export into another folder or format")


def refuse_existing(dest: Path, profile: Path | None) -> None:
    for target in [dest] if profile is None else [dest, profile]:
        if target.exists():
            raise render_error("exists", f"{target} already exists; pass overwrite=true to replace it")


def _export_metadata(reply: Any, out: OutputFormat) -> dict[str, Any]:
    """Extract rich export metadata fields from a ServerCore ``export`` reply."""
    if not isinstance(reply, dict):
        return {}
    meta: dict[str, Any] = {}
    intent = reply.get("render_intent") or reply.get("intent") or out.render_intent
    if isinstance(intent, str) and intent:
        meta["render_intent"] = intent
    for key in (
        "requested_drt",
        "effective_drt",
        "actual_view",
        "stock_sha256",
        "standards_sha256",
        "model_type",
        "quality",
        "working_profile",
        "output_profile",
        "gamut_path",
    ):
        val = reply.get(key)
        if isinstance(val, str):
            meta[key] = val
    suppressed = reply.get("suppressed_tools")
    if isinstance(suppressed, list):
        meta["suppressed_tools"] = [str(s) for s in suppressed]
    for key in ("gamut_compressor_active", "gamut_compressed"):
        flag = reply.get(key)
        if isinstance(flag, bool):
            meta[key] = flag
    affected = reply.get("gamut_affected_frac")
    if isinstance(affected, (int, float)) and not isinstance(affected, bool):
        meta["gamut_affected_frac"] = float(affected)
    return meta


def render_to(
    session: RenderSession,
    image: Path,
    dest: Path,
    profile_dest: Path | None,
    out: OutputFormat,
    *,
    profile_text: str | None = None,
    layers: list[Path] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Render ``image`` at full size into a temp file, then move it to
    ``dest`` (and its `.arp` to ``profile_dest``). The profile is
    ``profile_text`` (complete), or ``layers`` laid over ART's default profile
    (``layering.overlay``: keys a layer doesn't name keep the default's
    values). Returns ``(warnings, metadata)``."""
    session.require_export_intent(out.render_intent)
    previews = session.previews
    profile = previews.new_file("profile", ".arp")
    temp = previews.new_file("export", EXPORT_SUFFIXES.get(out.format, ".out"))
    temp_arp = Path(str(temp) + ".arp")
    try:
        with session.backend.session(image) as eng:
            session.run_on(eng, "open", str(image))
            if profile_text is None:
                session.run_on(eng, "apply", ":default")
                default = session.parse_params(session.run_on(eng, "get-params"))
                effective_profile = overlay(default, *(read_preset(layer) for layer in layers or []))
                profile_text = keyfile.dumps(effective_profile)
            else:
                effective_profile = keyfile.loads(profile_text)
            if out.render_intent == "scene_linear":
                out_profile = effective_profile.get("Color Management", {}).get("OutputProfile", "")
                if out_profile != "(none)":
                    raise render_error(
                        "out_of_range",
                        f"render_intent 'scene_linear' requires [Color Management] OutputProfile='(none)' "
                        f"(got {out_profile!r})",
                    )
            pp = effective_profile.get(PRINT_PROJECTION_GROUP, {})
            pp_enabled = pp.get("Enabled") == "true"
            if pp_enabled:
                session.require_print_projection(target=pp.get("Target"), eng=eng)
            profile.write_text(profile_text, encoding="utf-8")
            session.run_on(eng, "apply", str(profile))
            if pp_enabled:
                applied = session.parse_params(session.run_on(eng, "get-params"))
                ops.verify_print_projection_retained(applied, render_error, requested=pp)
            reply = session.run_on(eng, "export", *export_verb_args(temp, out))
            if not temp.is_file():
                raise render_error("render_failed", f"ART wrote no output to {temp}")
            if out.write_profile:
                params_reply = session.run_on(eng, "get-params")
                written_text = params_reply.get("params")
                raw_out = written_text if isinstance(written_text, str) else profile_text
                if profile_dest is not None:
                    try:
                        parsed_out = keyfile.loads(raw_out)
                        rebased = rebase_profile_stock_uris(parsed_out, profile_dest.parent)
                        if rebased is not parsed_out:
                            raw_out = keyfile.dumps(rebased)
                    except ValueError:
                        pass
                temp_arp.write_text(raw_out, encoding="utf-8")
        raw_warnings = reply.get("warnings") if isinstance(reply, dict) else None
        warnings = [str(w) for w in raw_warnings] if isinstance(raw_warnings, list) else []
        meta = _export_metadata(reply, out)
        replaced = dest.exists()
        move_over(temp, dest)
        if profile_dest is not None:
            try:
                move_over(temp_arp, profile_dest)
            except OSError:
                if not replaced:
                    dest.unlink(missing_ok=True)  # the export fails as a whole, so a retry is not "exists"
                raise
    finally:
        for leftover in (profile, temp, temp_arp):
            leftover.unlink(missing_ok=True)
    return warnings, meta


def export_image(
    session: RenderSession,
    path: str,
    output: str,
    format: str,
    quality: int | None = None,
    bit_depth: int | str | None = None,
    write_profile: bool = False,
    profile_name: str = "output",
    overwrite: bool = False,
    render_intent: str = "display",
) -> ExportResult:
    out = output_format(format, quality, bit_depth, write_profile, profile_name, render_intent)
    session.require_export_intent(out.render_intent)
    with session.image(path) as wp:
        dest = Path(output).resolve()
        if not dest.parent.is_dir():
            raise render_error("not_found", f"folder {dest.parent} does not exist")
        refuse_image_itself(wp.image, dest)
        profile = profile_target(session, wp.image, dest, out)
        if not overwrite:
            refuse_existing(dest, profile)
        warnings, meta = render_to(
            session, wp.image, dest, profile, out, profile_text=keyfile.dumps(wp.changes.profile)
        )
    return ExportResult(path=str(dest), profile_path=str(profile) if profile else None, warnings=warnings, **meta)


def output_name(name: str, image: Path, suffix: str) -> str:
    """``name`` with ``{stem}`` replaced by the image's file name without
    extension, plus the format's suffix (``out_of_range`` for any other
    placeholder or a path separator)."""
    try:
        base = name.format(stem=image.stem)
    except (KeyError, IndexError, ValueError) as e:
        raise render_error("out_of_range", f"name {name!r}: the only placeholder is {{stem}}") from e
    if not base or any(sep in base for sep in "/\\") or base in (".", ".."):
        raise render_error("out_of_range", f"name {name!r} must give a file name, not a path")
    return base + suffix


IMAGE_SUFFIXES = frozenset(
    ".3fr .arw .arq .cr2 .cr3 .crf .crw .dcr .dng .fff .iiq .jpg .jpeg .kdc .mef .mos .mrw .nef .nrw .orf .pef"
    " .raf .raw .rw2 .rwl .rwz .sr2 .srf .srw .tif .tiff .x3f".split()
)
"""The extensions of ART's default "parsed extensions" (Preferences; png is
off there): what a source folder's images are."""


def folder_items(source: str, pattern: str | None, profiles: list[str] | None) -> list[BatchItem]:
    """One item per image directly in ``source``, by file name; ``pattern``
    (a glob on the file name, any case) keeps only the images it matches.
    Each item gets ``profiles``."""
    folder = Path(source).resolve()
    if not folder.is_dir():
        raise render_error("not_found", f"folder {folder} does not exist")
    images = sorted(
        (
            p
            for p in folder.iterdir()
            if p.suffix.lower() in IMAGE_SUFFIXES
            and (pattern is None or fnmatchcase(p.name.lower(), pattern.lower()))
            and p.is_file()
        ),
        key=lambda p: (p.name.lower(), p.name),
    )
    if not images:
        raise render_error("not_found", f"no images in {folder}" + (f" matching {pattern!r}" if pattern else ""))
    return [BatchItem(path=str(p), profiles=profiles) for p in images]


def batch_items(
    items: list[BatchItem] | None, source: str | None, pattern: str | None, profiles: list[str] | None
) -> list[BatchItem]:
    """The items to export: ``items`` or the images of ``source`` (exactly
    one of them; ``pattern`` and ``profiles`` go with ``source`` only)."""
    if source is None:
        if pattern is not None or profiles is not None:
            raise render_error("out_of_range", "pattern and profiles go with source; for items use their own profiles")
        if items is None:
            raise render_error("out_of_range", "give items or source")
        if not items:
            raise render_error("out_of_range", "items is empty")
        return items
    if items is not None:
        raise render_error("out_of_range", "give items or source, not both")
    return folder_items(source, pattern, profiles)


@dataclass
class Job:
    index: int
    image: Path
    dest: Path
    profile_text: str | None = None
    layers: list[Path] | None = None
    profile_dest: Path | None = None


def export_batch(
    session: RenderSession,
    items: list[BatchItem] | None,
    folder: str,
    format: str,
    quality: int | None = None,
    bit_depth: int | str | None = None,
    name: str = "{stem}",
    write_profile: bool = False,
    profile_name: str = "output",
    overwrite: bool = False,
    source: str | None = None,
    pattern: str | None = None,
    profiles: list[str] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    render_intent: str = "display",
) -> BatchResult:
    """Export every item, or every image of the ``source`` folder (each
    with ``profiles`` layered over ART's default, else its working profile),
    into ``folder``. Problems with the call as a whole (format, folder,
    items and source, names that collide) fail it before anything renders;
    a problem with one item is that item's error and the others still run,
    up to ``session.cli.max_processes`` at once. Working profiles are
    copied when the call starts, so later edits don't reach this export.
    ``on_progress(done, total)`` is called as each render finishes."""
    out = output_format(format, quality, bit_depth, write_profile, profile_name, render_intent)
    session.require_export_intent(out.render_intent)
    target = Path(folder).resolve()
    if not target.is_dir():
        raise render_error("not_found", f"folder {target} does not exist")
    items = batch_items(items, source, pattern, profiles)
    suffix = EXPORT_SUFFIXES[out.format]
    dests = [target / output_name(name, Path(item.path), suffix) for item in items]
    seen: dict[str, int] = {}
    for i, dest in enumerate(dests):
        key = image_key(dest)
        if key in seen:
            raise render_error(
                "out_of_range",
                f"{items[seen[key]].path} and {items[i].path} would both export to {dest.name}; "
                "use a name pattern with {stem}, or export them in separate calls",
            )
        seen[key] = i

    results = [BatchItemResult(path=item.path, output=None, profile_path=None, error=None) for item in items]
    jobs: list[Job] = []
    for i, (item, dest) in enumerate(zip(items, dests, strict=True)):
        try:
            jobs.append(prepare(session, i, item, dest, out, overwrite))
        except RenderError as e:
            results[i].error = str(e)

    def run(job: Job) -> None:
        warnings, meta = render_to(
            session, job.image, job.dest, job.profile_dest, out, profile_text=job.profile_text, layers=job.layers
        )
        item_res = results[job.index]
        item_res.warnings = warnings
        for key, value in meta.items():
            setattr(item_res, key, value)

    done = 0
    with ThreadPoolExecutor(max_workers=session.max_workers) as pool:
        futures = {pool.submit(run, job): job for job in jobs}
        for future in as_completed(futures):
            job = futures[future]
            try:
                future.result()
                results[job.index].output = str(job.dest)
                results[job.index].profile_path = str(job.profile_dest) if job.profile_dest else None
            except RenderError as e:
                results[job.index].error = str(e)
            except OSError as e:
                results[job.index].error = f"render_failed: {e}"
            done += 1
            if on_progress:
                on_progress(done, len(jobs))

    failed = sum(r.error is not None for r in results)
    return BatchResult(items=results, exported=len(results) - failed, failed=failed)


def prepare(session: RenderSession, index: int, item: BatchItem, dest: Path, out: OutputFormat, overwrite: bool) -> Job:
    """One item's render job; raises the item's error."""
    refuse_image_itself(Path(item.path), dest)
    if item.profiles is not None:
        image = Path(item.path).resolve()
        if not image.is_file():
            raise render_error("not_found", f"{image} does not exist")
        profile = profile_target(session, image, dest, out)
        if not overwrite:
            refuse_existing(dest, profile)
        layers = [Path(p).resolve() for p in item.profiles]
        for layer in layers:
            if not layer.is_file():
                raise render_error("not_found", f"profile {layer} does not exist")
        return Job(index, image, dest, layers=layers, profile_dest=profile)
    with session.image(item.path) as wp:
        profile = profile_target(session, wp.image, dest, out)
        if not overwrite:
            refuse_existing(dest, profile)
        return Job(index, wp.image, dest, profile_text=keyfile.dumps(wp.changes.profile), profile_dest=profile)
