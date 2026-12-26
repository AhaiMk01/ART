"""The typed ``film_negative`` adjustment: physical NamiColor log-density inversion,
3x3 dye matrix, H&D sensitometric curves, black modes, and linear 3x3 scene matrix.

Pure validation and serialization helpers; nothing here runs libART or talks to ART.
"""

import json
import math

from art_mcp.keyfile import KeyFile, unescape
from art_mcp.schema import AdjustmentError, FilmNegative

GROUP = "Film Negative"

Triple = tuple[float, float, float]
Group = dict[str, str]

IDENTITY_MATRIX = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
STATUS_M_MATRIX = (
    1.0197,
    0.0317,
    0.0091,
    -0.0052,
    0.8933,
    0.0521,
    0.0131,
    -0.0011,
    0.9712,
)

_PRESET = {
    "0": "identity",
    "1": "status_m_reference",
    "2": "custom",
    "identity": "identity",
    "status_m_reference": "status_m_reference",
    "custom": "custom",
}

_FILM_TYPE = {
    "0": "negative",
    "1": "reversal",
    "negative": "negative",
    "reversal": "reversal",
}

DEFAULT_TRANSMISSION_FLOOR = 1.0 / 65535.0


def is_legacy_namicolor_method(entries: Group | None) -> bool:
    """True when ``entries`` explicitly specifies legacy ``Method=namicolor`` (case-insensitive)."""
    return bool(entries) and entries.get("Method", "").strip().lower() == "namicolor"


def default_black_mode(entries: Group | None) -> str:
    """Effective default ``BlackMode`` when absent: ``cineon_channel`` for legacy
    ``Method=namicolor`` profiles (matching ART's ProcParams::load), else ``open_linear``."""
    return "cineon_channel" if is_legacy_namicolor_method(entries) else "open_linear"


def format_float(value: float) -> str:
    """Full round-trip IEEE-754 float formatting without redundant ``.0`` on integers."""
    v = float(value)
    if v == 0.0:
        return "0"
    if v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    return repr(v)


def parse_triple(text: str | None) -> Triple | None:
    """``r;g;b`` (a trailing ``;`` is fine) as three finite numbers; None if absent
    or not three finite numbers."""
    if text is None:
        return None
    parts = [p for p in text.strip().split(";") if p != ""]
    if len(parts) != 3:
        return None
    try:
        r, g, b = (float(p) for p in parts)
    except ValueError:
        return None
    if not (math.isfinite(r) and math.isfinite(g) and math.isfinite(b)):
        return None
    return r, g, b


def format_triple(values: list[float] | Triple) -> str:
    return ";".join(format_float(v) for v in values)


def read_color_space(entries: Group) -> str:
    return "input" if entries.get("ColorSpace") == "0" else "working"


def read_matrix_field(stored: str | None, *, bounded: bool = True) -> list[float] | None:
    """Nine semicolon-separated finite coefficients (optionally bounded to -10..10),
    or None if the stored text is malformed."""
    if stored is None:
        return None
    parts = [p for p in stored.strip().split(";") if p != ""]
    if len(parts) != 9:
        return None
    try:
        values = [float(p) for p in parts]
    except ValueError:
        return None
    if any(not math.isfinite(v) for v in values):
        return None
    if bounded and any(not (-10.0 <= v <= 10.0) for v in values):
        return None
    return values


def read_hd_curve_field(stored: str | None) -> list[list[float]] | None:
    """Flat ``d0;h0;d1;h1;...`` knot pairs as ``[[d0, h0], ...]`` (``[]`` when empty),
    or None if malformed (odd length, 1 pair, non-finite, or non-increasing d)."""
    if stored is None:
        return None
    parts = [p for p in stored.strip().split(";") if p != ""]
    if not parts:
        return []
    if len(parts) < 4 or len(parts) % 2 != 0:
        return None
    try:
        values = [float(p) for p in parts]
    except ValueError:
        return None
    if any(not math.isfinite(v) for v in values):
        return None
    pairs: list[list[float]] = []
    prev_d: float | None = None
    for i in range(0, len(values), 2):
        d, h = values[i], values[i + 1]
        if prev_d is not None and d <= prev_d:
            return None
        prev_d = d
        pairs.append([d, h])
    return pairs


def format_hd_curve(pairs: list[list[float]]) -> str:
    """Format ``[[d0, h0], ...]`` as ``d0;h0;d1;h1;...`` (``""`` when empty)
    with full round-trip float precision so close distinct knots never collide."""
    if not pairs:
        return ""
    return ";".join(format_float(v) for pair in pairs for v in pair)


def _stored_name(stored: str | None, mapping: dict[str, str], default: str) -> str:
    """Text ids, plus the integer form written before they were stable."""
    if stored is None:
        return default
    return mapping.get(stored, stored)


def _preset_name(tool: FilmNegative, entries: Group | None) -> str:
    if tool.matrix_preset is not None:
        return tool.matrix_preset
    return _stored_name((entries or {}).get("MatrixPreset"), _PRESET, "identity")


def check_namicolor(tool: FilmNegative, entries: Group | None) -> None:
    """Validate the complete effective NamiColor settings before any edit lands."""
    entries = entries or {}
    scalar_defaults = {
        "namicolor_input_gain": ("NamiColorInputGain", 1.0),
        "namicolor_master_gain": ("NamiColorMasterGain", 0.0),
        "namicolor_master_shift": ("NamiColorMasterShift", 0.0),
        "transmission_floor": ("TransmissionFloor", DEFAULT_TRANSMISSION_FLOOR),
    }
    scalars: dict[str, float] = {}
    vectors: dict[str, list[float]] = {}
    try:
        for name, (key, default) in scalar_defaults.items():
            value = getattr(tool, name)
            scalars[name] = float(entries.get(key, default) if value is None else value)
        for name, key in (
            ("namicolor_black", "NamiColorBlack"),
            ("namicolor_gain", "NamiColorGain"),
            ("namicolor_shift", "NamiColorShift"),
        ):
            value = getattr(tool, name)
            if value is None:
                value = parse_triple(entries[key]) if key in entries else (0.0,) * 3
            if value is None:
                raise ValueError("invalid triple")
            vectors[name] = list(value)
    except (ValueError, TypeError):
        raise AdjustmentError("out_of_range", "film_negative: NamiColor settings must be finite numbers") from None
    if any(
        not math.isfinite(value)
        for value in list(scalars.values()) + [value for vector in vectors.values() for value in vector]
    ):
        raise AdjustmentError("out_of_range", "film_negative: NamiColor settings must be finite numbers")
    film_type = (
        tool.film_type if tool.film_type is not None else _stored_name(entries.get("FilmType"), _FILM_TYPE, "negative")
    )
    if film_type == "negative" and scalars["namicolor_input_gain"] <= 0.0:
        raise AdjustmentError(
            "out_of_range",
            "film_negative: namicolor_input_gain must be positive (> 0) when film_type is negative",
        )
    if not (0.0 < scalars["transmission_floor"] <= 0.5):
        raise AdjustmentError(
            "out_of_range",
            "film_negative: transmission_floor must be > 0 and <= 0.5",
        )
    master = scalars["namicolor_master_gain"]
    if any(
        1.0 - gain - master + black <= 0.0
        for gain, black in zip(vectors["namicolor_gain"], vectors["namicolor_black"], strict=True)
    ):
        raise AdjustmentError(
            "out_of_range",
            "film_negative: every NamiColor denominator "
            "(1 - channel gain - master gain + channel black) must be positive",
        )


def check_matrix_coefficients(tool: FilmNegative, entries: Group | None) -> None:
    """Density-matrix coefficient edits require Custom. Sending the preset's own
    coefficients is not a change and is dropped."""
    if tool.matrix is None:
        return
    preset = _preset_name(tool, entries)
    if preset == "custom":
        return
    expected = IDENTITY_MATRIX if preset == "identity" else STATUS_M_MATRIX
    if len(tool.matrix) == 9 and all(abs(a - b) <= 1e-9 for a, b in zip(tool.matrix, expected, strict=True)):
        tool.matrix = None
        return
    raise AdjustmentError(
        "out_of_range",
        "film_negative: matrix coefficients can be edited only when "
        "matrix_preset is custom; select custom or omit matrix",
    )


def check_namicolor_matrix_basis(tool: FilmNegative, profile: KeyFile) -> None:
    """Validate the known binding fields; ART checks source identity and ICC content."""
    entries = profile.get(GROUP) or {}
    if _preset_name(tool, entries) == "identity":
        return
    if _preset_name(tool, entries) == "custom":
        matrix = tool.matrix if tool.matrix is not None else read_matrix_field(entries.get("Matrix"))
        if matrix is None or len(matrix) != 9 or any(not math.isfinite(value) for value in matrix):
            raise AdjustmentError(
                "out_of_range",
                "film_negative: custom NamiColor matrix must be nine finite coefficients",
            )
    check_matrix_binding(tool, profile, entries)


def check_matrix_binding(tool: FilmNegative, profile: KeyFile, entries: Group) -> None:
    """The effective matrix_basis must bind the matrix to the active processing
    basis, as ART's activeDensityMatrix requires (an empty one is refused)."""
    basis = tool.matrix_basis if tool.matrix_basis is not None else unescape(entries.get("MatrixBasis", ""))
    color_space = tool.color_space or read_color_space(entries)
    icm = profile.get("Color Management") or {}
    active = unescape(
        icm.get("InputProfile", "(cameraICC)") if color_space == "input" else icm.get("WorkingProfile", "Rec2020")
    )
    gamma = tool.input_gamma if tool.input_gamma is not None else _stored_float(entries, "InputGamma", 1.0)
    try:
        binding = json.loads(basis)
        valid = (
            isinstance(binding, dict)
            and binding.get("v") == 1
            and binding.get("color_space") == color_space
            and binding.get("profile") == active
            and isinstance(binding.get("input_gamma"), str)
            and math.isfinite(float(binding["input_gamma"]))
            and abs(float(binding["input_gamma"]) - gamma) <= 1e-6
            and isinstance(binding.get("source"), str)
            and bool(binding["source"])
        )
    except (ValueError, TypeError, KeyError):
        valid = False
    if not valid:
        raise AdjustmentError(
            "out_of_range",
            "film_negative: nonidentity matrix requires a matching matrix_basis "
            "(version, processing space, profile, input gamma and source); "
            "select Identity or provide the calibration binding",
        )


def read_triple_field(stored: str | None, allow_negative: bool = False) -> list[float] | None:
    """A triple value as typed, None if it isn't three finite numbers
    (it then stays raw; if not allow_negative, each number must be >= 0)."""
    triple = parse_triple(stored)
    if triple is None:
        return None
    if not allow_negative and any(v < 0 for v in triple):
        return None
    return list(triple)


def _stored_float(entries: Group, key: str, default: float) -> float:
    try:
        return float(entries[key])
    except (KeyError, ValueError):
        return default
