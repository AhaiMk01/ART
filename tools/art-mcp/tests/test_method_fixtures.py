"""Independent fixtures for legacy Film Negative sidecars and NamiColor reference
literals.

PowerLaw has been removed: legacy PowerLaw keys in old `.arp` files must load,
overlay, and read cleanly without crashing or injecting `Method=power_law`.
Engine coverage lives in test_integration_film_negative.py (needs ART_DIR).
"""

import math
from pathlib import Path

from art_mcp import keyfile
from art_mcp.layering import overlay
from art_mcp.profile import read_format

FIXTURES = Path(__file__).parent / "fixtures"

# DiVERE Status M rows. R-basis displacement is the first column.
STATUS_M_ROWS = (
    (1.0197, 0.0317, 0.0091),
    (-0.0052, 0.8933, 0.0521),
    (0.0131, -0.0011, 0.9712),
)
R_DISPLACEMENT = (1.0197, -0.0052, 0.0131)

# Colour: (685 + 300*log10(0.18*(1-b)+b)) with b = 10**((95-685)/300).
CINEON_018_CODE = 467.837964

FIXTURE_NAMES = (
    "current_partial_no_method.arp",
    "old_sidecar_no_method.arp",
    "prefeature_partial_enabled_only.arp",
    "prefeature_partial_old_keys.arp",
    "versionless_new_fields_only.arp",
    "versionless_old_keys.arp",
)


def test_reference_matrix_r_displacement_is_the_published_column():
    got = tuple(STATUS_M_ROWS[i][0] for i in range(3))
    assert got == R_DISPLACEMENT
    # Unequal row sums: not a neutral-axis fixture.
    sums = [sum(row) for row in STATUS_M_ROWS]
    assert sums != [1.0, 1.0, 1.0]


def test_cineon_black_white_and_linear_018():
    b = 10 ** ((95 - 685) / 300.0)
    code = (685 + 300 * math.log10(0.18 * (1.0 - b) + b)) / 1023.0
    assert abs(code * 1023.0 - CINEON_018_CODE) < 1e-6
    # Black and reference white are the documented codes, not a fit.
    black = (685 + 300 * math.log10(b)) / 1023.0
    white = (685 + 300 * math.log10((1.0 - b) + b)) / 1023.0
    assert abs(black - 95 / 1023.0) < 1e-12
    assert abs(white - 685 / 1023.0) < 1e-12


def test_all_legacy_fixtures_load_overlay_and_read_cleanly_without_power_law():
    base = {
        "Version": {"Version": "1047"},
        "Film Negative": {"Enabled": "false", "BlackMode": "open_linear"},
    }
    for name in FIXTURE_NAMES:
        layer = keyfile.loads((FIXTURES / name).read_text(encoding="utf-8"))
        assert "Method" not in layer["Film Negative"]

        merged = overlay(base, layer)
        assert "Method" not in merged["Film Negative"]
        assert merged["Film Negative"]["BlackMode"] == "open_linear"

        view = read_format(merged)
        assert "film_negative" in view.adjustments
        assert "method" not in view.adjustments["film_negative"]
        assert view.adjustments["film_negative"]["black_mode"] == "open_linear"


def test_legacy_method_namicolor_without_black_mode_preserves_cineon_channel():
    base = {
        "Version": {"Version": "1047"},
        "Film Negative": {"Enabled": "false", "BlackMode": "open_linear"},
    }
    for spelling in ("namicolor", "NamiColor", "NAMICOLOR"):
        legacy = {
            "Version": {"Version": "1046"},
            "Film Negative": {
                "Enabled": "true",
                "Method": spelling,
                "NamiColorInputGain": "0.5",
            },
        }
        # Reading directly treats missing BlackMode with Method=namicolor as cineon_channel.
        assert read_format(legacy).adjustments["film_negative"]["black_mode"] == "cineon_channel"

        # Laying over a modern open_linear default preserves cineon_channel instead of switching.
        merged = overlay(base, legacy)
        assert merged["Film Negative"]["BlackMode"] == "cineon_channel"
        assert read_format(merged).adjustments["film_negative"]["black_mode"] == "cineon_channel"

        # Laying an unrelated partial over a legacy base also preserves cineon_channel.
        base_merged = overlay(legacy, {"Exposure": {"Compensation": "0.5"}})
        assert base_merged["Film Negative"]["BlackMode"] == "cineon_channel"
        assert read_format(base_merged).adjustments["film_negative"]["black_mode"] == "cineon_channel"

        # An explicit BlackMode in the same profile or a later layer wins.
        explicit = {
            "Version": {"Version": "1047"},
            "Film Negative": {"Enabled": "true", "Method": spelling, "BlackMode": "open_linear"},
        }
        assert read_format(explicit).adjustments["film_negative"]["black_mode"] == "open_linear"
        assert overlay(base, explicit)["Film Negative"]["BlackMode"] == "open_linear"
        assert (
            overlay(base, legacy, {"Film Negative": {"BlackMode": "luminance_black"}})["Film Negative"]["BlackMode"]
            == "luminance_black"
        )

    # Non-namicolor legacy Method values keep the open_linear default.
    power_law = {
        "Version": {"Version": "1045"},
        "Film Negative": {"Enabled": "true", "Method": "power_law"},
    }
    assert read_format(power_law).adjustments["film_negative"]["black_mode"] == "open_linear"
    assert overlay(base, power_law)["Film Negative"]["BlackMode"] == "open_linear"
