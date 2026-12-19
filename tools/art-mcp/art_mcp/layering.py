"""Laying a partial profile over a complete one, key by key.

ART's loader can change keys a profile doesn't list when it loads a group:
an ``[Exposure]`` group without ``HLRecovery`` turns highlight recovery off,
whatever the profile it is loaded over had. So a preset is not handed to
art-cli as a layer of its own (``-p working -p preset``). Its keys are written
over the complete profile here, and art-cli loads that one complete file,
which keeps every key the preset doesn't name. This is what the fork's
``KeyFilePartialProfile::applyTo`` does for the editor (procparams.cc).
"""

from pathlib import Path

from art_mcp.colorcorrection import GROUP as COLOR_CORRECTION
from art_mcp.filmnegative import GROUP as FILM_NEGATIVE
from art_mcp.filmnegative import is_legacy_namicolor_method
from art_mcp.keyfile import KeyFile
from art_mcp.printprojection import GROUP as PRINT_PROJECTION
from art_mcp.printprojection import is_view_compatible, resolve_profile_stock_uris

DRC_GROUP = "DynamicRangeCompression"
DRC_LEGACY_GROUP = "FattalToneMapping"
DRC_RENAME_VERSION = 1046
"""The profile version that renamed ``FattalToneMapping`` to
``DynamicRangeCompression``."""


def _drc_group_for(profile: KeyFile) -> str:
    """Which DynamicRangeCompression group ART's loader reads for ``profile``
    (``ppVersion < 1046`` in procparams.cc)."""
    version = profile.get("Version", {}).get("Version")
    try:
        if version is not None and int(version) < DRC_RENAME_VERSION:
            return DRC_LEGACY_GROUP
    except ValueError:
        pass
    return DRC_GROUP


def overlay(base: KeyFile, *layers: KeyFile) -> KeyFile:
    """``base`` (a complete profile) with each of ``layers`` laid over it in
    turn: a layer's keys win, every other key of ``base`` stays. ``base`` is
    not changed."""
    merged = {group: dict(entries) for group, entries in base.items()}
    if (
        FILM_NEGATIVE in merged
        and is_legacy_namicolor_method(merged[FILM_NEGATIVE])
        and "BlackMode" not in merged[FILM_NEGATIVE]
    ):
        merged[FILM_NEGATIVE]["BlackMode"] = "cineon_channel"
    if DRC_LEGACY_GROUP in merged:
        legacy = merged.pop(DRC_LEGACY_GROUP)
        if DRC_GROUP in merged:
            merged[DRC_GROUP] = legacy if _drc_group_for(base) == DRC_LEGACY_GROUP else merged[DRC_GROUP]
        else:
            merged[DRC_GROUP] = legacy
    for layer in layers:
        drc_active = _drc_group_for(layer) if (DRC_GROUP in layer and DRC_LEGACY_GROUP in layer) else None
        for group, entries in layer.items():
            if drc_active is not None and group in (DRC_GROUP, DRC_LEGACY_GROUP) and group != drc_active:
                continue
            if group == COLOR_CORRECTION:
                # ART replaces every region by the ones a profile lists: merged
                # key by key, base regions the layer dropped would stay.
                merged[group] = dict(entries)
            elif group == DRC_LEGACY_GROUP:
                merged.setdefault(DRC_GROUP, {}).update(entries)
            else:
                merged.setdefault(group, {}).update(entries)
                if group == FILM_NEGATIVE and is_legacy_namicolor_method(entries) and "BlackMode" not in entries:
                    merged[group]["BlackMode"] = "cineon_channel"
                if group == PRINT_PROJECTION and "View" not in entries:
                    target = merged[group].get("Target", "agx_neutral_v1")
                    view = merged[group].get("View", "stock")
                    if not is_view_compatible(target, view):
                        merged[group]["View"] = "stock"
    if DRC_GROUP in merged and _drc_group_for(merged) == DRC_LEGACY_GROUP:
        merged[DRC_LEGACY_GROUP] = merged.pop(DRC_GROUP)
    return merged


def resolve_layer_uris(profile: KeyFile, base_dir: Path) -> KeyFile:
    """Resolve relative ``[Print Projection] StockURI`` references in ``profile``
    against ``base_dir`` before overlaying into a temporary profile."""
    return resolve_profile_stock_uris(profile, base_dir)
