"""The typed ``print_projection`` adjustment: Stage 3 print film/paper projection
and neutral AgX display rendering transform.

Pure validation and suppression-warning helpers; nothing here runs libART or talks to ART.
"""

from __future__ import annotations

import math
import urllib.parse
import urllib.request
from pathlib import Path

from art_mcp.concurrency import image_key
from art_mcp.keyfile import KeyFile, escape, unescape
from art_mcp.schema import AdjustmentError, Adjustments, PrintProjection, RawEdit

GROUP = "Print Projection"

SUPPRESSED_DRT_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ToneCurve", "ToneCurve", ("Enabled", "HistogramMatching")),
    ("LogEncoding", "Log Tone Mapping", ("Enabled", "Auto")),
    ("Film Simulation", "FilmSimulation", ("Enabled",)),
)
"""Competing Stage 3 DRT suppression rules matching C++ ``resolveEffectiveProcParams``:
``(group, display_label, activating_keys)``."""

SUPPRESSED_DRT_GROUPS: tuple[tuple[str, str], ...] = tuple(
    (grp, label) for grp, label, _ in SUPPRESSED_DRT_RULES
)
"""Competing Stage 3 DRT profile groups suppressed when Print Projection is active."""

TARGET_ALLOWED_VIEWS: dict[str, frozenset[str]] = {
    "agx_neutral_v1": frozenset({"stock", "fixed"}),
    "kodak_2383_v1": frozenset({"stock", "xenon"}),
    "kodak_2393_v1": frozenset({"stock", "xenon"}),
    "kodak_endura_premier_v1": frozenset({"stock", "d50", "d65"}),
    "fuji_crystal_archive_typeii_v1": frozenset({"stock", "d50", "d65"}),
    "kodak_portra_endura_v1": frozenset({"stock", "d50", "d65"}),
    "kodak_supra_endura_v1": frozenset({"stock", "d50", "d65"}),
    "kodak_ultra_endura_v1": frozenset({"stock", "d50", "d65"}),
    "kodak_ektacolor_edge_v1": frozenset({"stock", "d50", "d65"}),
    "custom": frozenset({"stock", "xenon", "d50", "d65", "embedded", "fixed"}),
}

_HEX_LOWER = frozenset("0123456789abcdef")


def is_valid_sha256(value: str) -> bool:
    """True when ``value`` is a 64-character lowercase hexadecimal SHA-256 digest."""
    return len(value) == 64 and all(ch in _HEX_LOWER for ch in value)


def is_view_compatible(target: str, view: str) -> bool:
    """Whether ``view`` is allowed for ``target``."""
    allowed = TARGET_ALLOWED_VIEWS.get(target)
    return allowed is None or view in allowed


def resolve_stock_uri(uri: str, base_dir: Path) -> str:
    """Resolve a relative or ``file://B/...`` / ``file://R/...`` custom stock
    reference against ``base_dir`` (the directory of the ``.arp`` that held it),
    leaving absolute paths, system/user/home URIs (``S``/``U``/``H``), and
    network paths untouched."""
    if not uri or not uri.strip():
        return uri
    if uri.startswith(("\\\\", "//")):
        return uri
    if uri.startswith("file://"):
        rest = uri[len("file://") :]
        if rest.startswith("/"):
            # Standard local file:///... URI: already absolute.
            return uri
        host, sep, tail = rest.partition("/")
        if sep and host in ("B", "R"):
            rel = urllib.parse.unquote(tail).lstrip("/\\")
            if rel:
                return str((base_dir / rel).resolve())
        return uri
    if uri.startswith("file:"):
        rest = urllib.parse.unquote(uri[len("file:") :])
        if rest and not rest.startswith(("/", "\\")) and not Path(rest).is_absolute():
            return str((base_dir / rest).resolve())
        return uri
    candidate = Path(uri)
    if not candidate.is_absolute():
        return str((base_dir / candidate).resolve())
    return uri


def resolve_profile_stock_uris(profile: KeyFile, base_dir: Path) -> KeyFile:
    """Return ``profile`` with any relative ``[Print Projection] StockURI``
    resolved against ``base_dir``. Does not mutate ``profile``."""
    entries = profile.get(GROUP)
    if not entries or "StockURI" not in entries:
        return profile
    raw_uri = entries["StockURI"]
    unescaped = unescape(raw_uri)
    resolved = resolve_stock_uri(unescaped, base_dir)
    if resolved == unescaped:
        return profile
    updated = {g: dict(v) for g, v in profile.items()}
    updated[GROUP]["StockURI"] = escape(resolved)
    return updated


def rebase_stock_uri_for_save(uri: str, target_dir: Path) -> str:
    """When saving an ``.arp`` into ``target_dir``, rebase a local ``StockURI``
    that lives in ``target_dir`` itself to ART's portable ``file://B/<name>``
    form (matching ``filenameToUri`` in ``procparams.cc``)."""
    if not uri or not uri.strip():
        return uri
    if uri.startswith(("file://B/", "file://R/", "file://S/", "file://U/", "file://H/")):
        return uri
    if uri.startswith(("\\\\", "//")):
        return uri
    if uri.startswith("file:///"):
        parsed = urllib.parse.urlsplit(uri)
        local_path = Path(urllib.request.url2pathname(parsed.path))
    elif uri.startswith("file:"):
        return uri
    else:
        local_path = Path(uri)
    if not local_path.is_absolute():
        return uri
    try:
        if image_key(local_path.parent.resolve()) == image_key(target_dir.resolve()):
            return "file://B/" + urllib.parse.quote(local_path.name, safe="-._~")
    except OSError:
        return uri
    return uri


def rebase_profile_stock_uris(profile: KeyFile, target_dir: Path) -> KeyFile:
    """Return ``profile`` with any ``[Print Projection] StockURI`` beside
    ``target_dir`` rebased to ``file://B/<name>`` for saving. Does not mutate
    ``profile``."""
    entries = profile.get(GROUP)
    if not entries or "StockURI" not in entries:
        return profile
    raw_uri = entries["StockURI"]
    unescaped = unescape(raw_uri)
    rebased = rebase_stock_uri_for_save(unescaped, target_dir)
    if rebased == unescaped:
        return profile
    updated = {g: dict(v) for g, v in profile.items()}
    updated[GROUP]["StockURI"] = escape(rebased)
    return updated


def check_print_projection(
    tool: PrintProjection,
    entries: dict[str, str] | None,
    *,
    will_enable: bool = False,
) -> list[RawEdit]:
    """Validate merged Print Projection settings after combining ``tool`` with
    existing ``entries``. Returns any implied edits (such as resetting ``View``
    to ``stock`` when ``target`` changes to one incompatible with the old view)."""
    existing = entries or {}
    effective_target = tool.target if tool.target is not None else existing.get("Target", "agx_neutral_v1")
    effective_view = tool.view if tool.view is not None else existing.get("View", "stock")
    if tool.enabled is not None:
        effective_enabled = tool.enabled
    elif will_enable:
        effective_enabled = True
    else:
        effective_enabled = existing.get("Enabled", "false") == "true"

    effective_uri = tool.stock_uri if tool.stock_uri is not None else unescape(existing.get("StockURI", ""))
    effective_sha = tool.stock_sha256 if tool.stock_sha256 is not None else unescape(existing.get("StockSHA256", ""))

    if tool.stock_sha256 is not None and tool.stock_sha256 and not is_valid_sha256(tool.stock_sha256):
        raise AdjustmentError(
            "out_of_range",
            "print_projection: stock_sha256 must be 64 lowercase hexadecimal characters (or empty)",
        )

    if effective_enabled and effective_target == "custom":
        if not effective_uri.strip():
            raise AdjustmentError(
                "out_of_range",
                "print_projection: target 'custom' requires a non-empty stock_uri when enabled",
            )
        if not is_valid_sha256(effective_sha):
            raise AdjustmentError(
                "out_of_range",
                "print_projection: target 'custom' requires a 64-character lowercase hex stock_sha256 "
                "when enabled (use validate_print_stock to obtain the digest)",
            )

    for field_name in ("print_exposure_ev", "preflash", "print_gamma", "viewing_flare"):
        val = getattr(tool, field_name)
        if val is not None and not math.isfinite(val):
            raise AdjustmentError("out_of_range", f"print_projection: {field_name} must be finite")
    if tool.lights_rgb is not None and any(not math.isfinite(v) for v in tool.lights_rgb):
        raise AdjustmentError("out_of_range", "print_projection: lights_rgb values must be finite")

    implied: list[RawEdit] = []
    if not is_view_compatible(effective_target, effective_view):
        if tool.view is not None:
            allowed = ", ".join(sorted(TARGET_ALLOWED_VIEWS[effective_target]))
            raise AdjustmentError(
                "out_of_range",
                f"print_projection: view={tool.view!r} is not supported for target {effective_target!r} "
                f"(allowed: {allowed})",
            )
        implied.append(RawEdit(group=GROUP, key="View", value="stock"))
    return implied


def check_print_projection_raw(entries: dict[str, str], edited_keys: set[str]) -> list[RawEdit]:
    """Post-merge Target/View compatibility check for raw ``[Print Projection]``
    edits, matching C++ and typed-edit rules."""
    target = entries.get("Target", "agx_neutral_v1")
    view = entries.get("View", "stock")
    if is_view_compatible(target, view):
        return []
    if "View" in edited_keys:
        allowed = ", ".join(sorted(TARGET_ALLOWED_VIEWS[target]))
        raise AdjustmentError(
            "out_of_range",
            f"print_projection: view={view!r} is not supported for target {target!r} (allowed: {allowed})",
        )
    return [RawEdit(group=GROUP, key="View", value="stock")]


def suppressed_drt_tools(profile: KeyFile) -> list[str]:
    """Return the human names of active competing DRT tools suppressed while
    ``[Print Projection]`` is enabled (matching C++ ``resolveEffectiveProcParams``)."""
    if profile.get(GROUP, {}).get("Enabled") != "true":
        return []
    out: list[str] = []
    for grp, label, keys in SUPPRESSED_DRT_RULES:
        entries = profile.get(grp, {})
        if any(entries.get(k) == "true" for k in keys):
            out.append(label)
    return out


def print_projection_warnings(
    adjustments: Adjustments | None,
    profile: KeyFile,
    raw_edits: list[RawEdit] | None = None,
) -> list[str]:
    """Emit a warning whenever Print Projection is active and the edit touched
    Print Projection or a suppressed competing DRT tool."""
    if profile.get(GROUP, {}).get("Enabled") != "true":
        return []
    drt_groups = {GROUP, *(grp for grp, _, _ in SUPPRESSED_DRT_RULES)}
    touched = (
        (adjustments is not None and (adjustments.print_projection is not None or adjustments.tone_curve is not None))
        or any(edit.group in drt_groups for edit in (raw_edits or ()))
    )
    if not touched:
        return []
    suppressed = suppressed_drt_tools(profile)
    if not suppressed:
        return []
    return [
        f"print_projection is enabled and suppresses active competing DRT tools ({', '.join(suppressed)}); "
        "their settings are preserved but bypassed while print_projection is active"
    ]
