"""Laying a partial profile over a complete one, key by key.

ART's loader can change keys a profile doesn't list when it loads a group:
an ``[Exposure]`` group without ``HLRecovery`` turns highlight recovery off,
whatever the profile it is loaded over had. So a preset is not handed to
art-cli as a layer of its own (``-p working -p preset``). Its keys are written
over the complete profile here, and art-cli loads that one complete file,
which keeps every key the preset doesn't name. This is what the fork's
``KeyFilePartialProfile::applyTo`` does for the editor (procparams.cc), down
to the film negative rule below.
"""

from art_mcp.colorcorrection import GROUP as COLOR_CORRECTION
from art_mcp.filmnegative import GROUP as FILM_NEGATIVE
from art_mcp.keyfile import KeyFile

DRC_GROUP = "DynamicRangeCompression"
DRC_LEGACY_GROUP = "FattalToneMapping"
DRC_RENAME_VERSION = 1046
"""The profile version that renamed ``FattalToneMapping`` to
``DynamicRangeCompression``."""
FILM_POWER_LAW_KEYS = (
    "RedRatio", "GreenExponent", "BlueRatio", "RedBase", "GreenBase", "BlueBase",
    "RefInput", "RefOutput", "BackCompat",
)  # fmt: skip
"""Power-law-only Film Negative keys (never used by NamiColor)."""
FILM_OLD_KEYS = (*FILM_POWER_LAW_KEYS, "ColorSpace")
"""Film Negative keys of the processing methods before ``Method`` existed
(``kFilmNegativeOldKeys`` in procparams.cc)."""
FILM_NEW_KEYS = (
    "FilmType", "InputGamma", "NamiColorInputGain", "NamiColorMasterGain",
    "NamiColorMasterShift", "NamiColorFitBase", "NamiColorFitBaseAnchor",
    "NamiColorBlack", "NamiColorGain", "NamiColorShift", "TransmissionFloor",
    "Flare", "MatrixPreset", "Matrix", "MatrixBasis", "CalibrationNote",
    "CineonReferenceWhite",
)  # fmt: skip
"""Fork-only Film Negative keys (NamiColor, Matrix, Flare, etc.) absent from
official upstream ART profiles."""
FILM_METHOD_VERSION = 1046
"""The profile version that renamed ``FattalToneMapping`` to
``DynamicRangeCompression`` (official upstream 1046/1047 still omit ``Method``)."""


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
        if film_method_missing(layer):
            merged.setdefault(FILM_NEGATIVE, {})["Method"] = "power_law"
    if DRC_GROUP in merged and _drc_group_for(merged) == DRC_LEGACY_GROUP:
        merged[DRC_LEGACY_GROUP] = merged.pop(DRC_GROUP)
    return merged


def film_method_missing(layer: KeyFile) -> bool:
    """Whether ``layer`` is an upstream/pre-``Method`` (or versionless) profile
    that carries Power-law Film Negative keys and no fork-only keys: ART reads
    it as ``power_law``, which the base's own ``Method`` must not override
    (``filmNegativeMissingMethodSelectsPowerLaw``)."""
    film = layer.get(FILM_NEGATIVE, {})
    if "Method" in film or any(key in film for key in FILM_NEW_KEYS):
        return False
    version = layer.get("Version", {}).get("Version")
    try:
        is_legacy_version = version is None or int(version) < FILM_METHOD_VERSION
    except ValueError:
        is_legacy_version = True
    keys = FILM_OLD_KEYS if is_legacy_version else FILM_POWER_LAW_KEYS
    return any(key in film for key in keys)
