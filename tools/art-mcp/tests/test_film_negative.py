"""The typed film_negative adjustment: physical NamiColor schema, validation,
read-back, legacy PowerLaw key tolerance, and Render server round-trip with fakes.

Engine coverage lives in test_integration_film_negative.py.
"""

import pytest
from fake_backend import FakeArtBackend
from mcp.client.client import Client

from art_mcp import keyfile
from art_mcp.preview import PreviewFolder
from art_mcp.profile import WorkingChanges, read_format
from art_mcp.render.server import build_server as build_render
from art_mcp.schema import AdjustmentError, RawEdit, describe_adjustments, parse_adjustments

pytestmark = pytest.mark.anyio

BASE = """[Version]
Version=1047

[Film Negative]
Enabled=true
ColorSpace=1
BlackMode=open_linear
"""

VALID_BASIS = '{"v":1,"color_space":"working","profile":"Rec2020","input_gamma":"1","source":"Unknown"}'


def profile(extra=""):
    return keyfile.loads(BASE + extra)


def legacy_profile(version, extra=""):
    """A sidecar stamped with an earlier PPVERSION."""
    out = profile(extra=extra)
    out["Version"]["Version"] = str(version)
    return out


def adj(**fields):
    return parse_adjustments({"film_negative": fields})


def values(result):
    return {e.key: e.value for e in result.changed}


# -- schema and read-back ------------------------------------------------------


def test_describe_lists_physical_namicolor_fields_and_excludes_power_law():
    tool = describe_adjustments().tools["film_negative"]

    assert tool.group == "Film Negative"
    ranges = {n: (f.minimum, f.maximum) for n, f in tool.fields.items()}
    assert ranges["input_gamma"] == (0.5, 2.8)
    assert ranges["namicolor_input_gain"] == (0.0, 2.0)
    assert ranges["namicolor_master_gain"] == (-0.5, 0.5)
    assert ranges["namicolor_master_shift"] == (-1.0, 1.0)
    assert tool.fields["cineon_reference_white"].minimum == 1e-6
    assert tool.fields["cineon_reference_white"].maximum == 1e6
    assert tool.fields["film_type"].enum == ["negative", "reversal"]
    assert tool.fields["color_space"].enum == ["working", "input"]
    assert tool.fields["black_mode"].enum == ["open_linear", "luminance_black", "cineon_channel"]
    assert tool.fields["black_mode"].default == "open_linear"
    assert tool.fields["black_mode"].key == "BlackMode"
    assert tool.fields["transmission_floor"].key == "TransmissionFloor"
    assert tool.fields["transmission_floor"].minimum == 0.0
    assert tool.fields["transmission_floor"].maximum == 0.5
    assert tool.fields["transmission_floor"].default == pytest.approx(1.0 / 65535.0)
    assert tool.fields["matrix_preset"].enum == ["identity", "status_m_reference", "custom"]
    assert tool.fields["color_matrix"].key == "ColorMatrix"
    assert tool.fields["color_matrix"].default == [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    for ch, key in (("hd_curve_r", "HDCurveR"), ("hd_curve_g", "HDCurveG"), ("hd_curve_b", "HDCurveB")):
        assert tool.fields[ch].key == key
        assert tool.fields[ch].default == []
    for removed in (
        "method", "red_ratio", "green_exponent", "blue_ratio", "ref_input", "ref_output",
        "target_mode", "cineon_primaries", "paper_curve", "paper_basis",
        "cineon_lut", "cineon_lut_stage", "cineon_lut_sha256",
    ):  # fmt: skip
        assert removed not in tool.fields
    for needle in ("sample_spots", "NamiColor", "skill"):
        assert needle in tool.description


@pytest.mark.parametrize(
    "removed",
    ["method", "red_ratio", "green_exponent", "blue_ratio", "ref_input", "ref_output", "back_compat"],
)
def test_removed_power_law_fields_are_unknown_keys(removed):
    with pytest.raises(AdjustmentError) as e:
        parse_adjustments({"film_negative": {removed: 1}})
    assert e.value.code == "unknown_key"


def test_minimal_uncalibrated_edit_works_without_new_physical_fields():
    changes = WorkingChanges(profile())
    result = changes.edit(
        adj(
            namicolor_input_gain=0.49,
            namicolor_gain=[0.1, 0.0, -0.05],
            namicolor_shift=[-0.2, -0.35, -0.4],
        ),
        [],
    )
    assert values(result) == {
        "NamiColorInputGain": "0.49",
        "NamiColorGain": "0.1;0;-0.05",
        "NamiColorShift": "-0.2;-0.35;-0.4",
    }
    typed = read_format(changes.profile).adjustments["film_negative"]
    assert typed["black_mode"] == "open_linear"
    assert typed["color_matrix"] == [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    assert typed["hd_curve_r"] == [] and typed["hd_curve_g"] == [] and typed["hd_curve_b"] == []


def test_namicolor_effective_settings_round_trip():
    changes = WorkingChanges(profile())
    fields = {
        "film_type": "negative",
        "color_space": "input",
        "black_mode": "luminance_black",
        "namicolor_input_gain": 1.2,
        "namicolor_master_gain": 0.1,
        "namicolor_master_shift": -0.2,
        "namicolor_black": [-0.1, 0.0, 0.1],
        "namicolor_gain": [0.2, -0.2, 0.0],
        "namicolor_shift": [0.1, 0.0, -0.1],
        "namicolor_fit_base": True,
        "fit_base_anchor": "code95",
        "color_matrix": [1.15, -0.1, -0.05, -0.02, 1.05, -0.03, 0.01, -0.08, 1.07],
        "hd_curve_r": [[0.2, -1.5], [1.0, -0.3], [2.2, 0.9]],
        "hd_curve_g": [[0.3, -1.4], [1.8, 0.8]],
        "hd_curve_b": [],
    }
    result = changes.edit(adj(**fields), [])
    typed = read_format(changes.profile).adjustments["film_negative"]

    assert {name: typed[name] for name in fields} == fields
    assert result.implied == [] and result.warnings == []
    assert "Film Negative" not in read_format(changes.profile).raw
    # Consumers may send get_profile's complete typed result back unchanged.
    changes.edit(adj(**typed), [])
    assert read_format(changes.profile).adjustments["film_negative"] == typed
    assert changes.edit(adj(**typed), []).changed == []


def test_black_mode_round_trip_and_integer_read_back():
    for mode in ("open_linear", "luminance_black", "cineon_channel"):
        changes = WorkingChanges(profile())
        changes.edit(adj(black_mode=mode), [])
        assert changes.profile["Film Negative"]["BlackMode"] == mode
        assert read_format(changes.profile).adjustments["film_negative"]["black_mode"] == mode

    for raw, expected in (("0", "open_linear"), ("1", "luminance_black"), ("2", "cineon_channel")):
        stored = profile()
        stored["Film Negative"]["BlackMode"] = raw
        assert read_format(stored).adjustments["film_negative"]["black_mode"] == expected


def test_color_matrix_round_trips_independently_of_density_matrix_preset():
    cm = [12.5, -15.0, 0.25, 0.0, 1.0, 0.0, -0.5, 0.5, 1.0]
    changes = WorkingChanges(profile())
    result = changes.edit(adj(color_matrix=cm), [])

    assert values(result)["ColorMatrix"] == "12.5;-15;0.25;0;1;0;-0.5;0.5;1"
    typed = read_format(changes.profile).adjustments["film_negative"]
    assert typed["color_matrix"] == cm
    assert typed["matrix_preset"] == "identity"
    # Re-sending same color_matrix is a no-op even with trailing semicolon in profile.
    changes.profile["Film Negative"]["ColorMatrix"] += ";"
    assert changes.edit(adj(color_matrix=cm), []).changed == []


def test_hd_curves_round_trip_and_clear_with_empty_list():
    changes = WorkingChanges(profile())
    pts = [[0.15, -2.0], [0.85, -0.5], [1.9, 0.75]]
    result = changes.edit(adj(hd_curve_r=pts, hd_curve_g=[[0.2, -1.0], [1.5, 0.5]]), [])

    assert values(result)["HDCurveR"] == "0.15;-2;0.85;-0.5;1.9;0.75"
    assert values(result)["HDCurveG"] == "0.2;-1;1.5;0.5"
    # Trailing semicolon from GLib keyfile reads back identically.
    changes.profile["Film Negative"]["HDCurveR"] += ";"
    typed = read_format(changes.profile).adjustments["film_negative"]
    assert typed["hd_curve_r"] == pts
    assert typed["hd_curve_g"] == [[0.2, -1.0], [1.5, 0.5]]
    assert typed["hd_curve_b"] == []
    assert changes.edit(adj(hd_curve_r=pts), []).changed == []

    # Empty list clears back to linear.
    cleared = changes.edit(adj(hd_curve_r=[]), [])
    assert values(cleared)["HDCurveR"] == ""
    assert read_format(changes.profile).adjustments["film_negative"]["hd_curve_r"] == []
    assert changes.edit(adj(hd_curve_r=[]), []).changed == []


def test_hd_curves_preserve_full_round_trip_float_precision_for_close_knots():
    changes = WorkingChanges(profile())
    close_pts = [[1.0, 0.0], [1.00000000001, 0.5], [1.00000000002, 1.0]]
    result = changes.edit(adj(hd_curve_r=close_pts), [])

    assert values(result)["HDCurveR"] == "1;0;1.00000000001;0.5;1.00000000002;1"
    typed = read_format(changes.profile).adjustments["film_negative"]
    assert typed["hd_curve_r"] == close_pts
    assert changes.edit(adj(hd_curve_r=close_pts), []).changed == []


def test_transmission_floor_round_trips_and_validates():
    changes = WorkingChanges(profile())
    assert read_format(changes.profile).adjustments["film_negative"]["transmission_floor"] == pytest.approx(
        1.0 / 65535.0
    )

    result = changes.edit(adj(transmission_floor=0.0001), [])
    assert values(result)["TransmissionFloor"] == "0.0001"
    assert read_format(changes.profile).adjustments["film_negative"]["transmission_floor"] == 0.0001
    assert changes.edit(adj(transmission_floor=0.0001), []).changed == []

    # Malformed stored TransmissionFloor stays raw and rejects coupled edits atomically.
    bad = WorkingChanges(profile(extra="TransmissionFloor=0\n"))
    view = read_format(bad.profile)
    assert "transmission_floor" not in view.adjustments["film_negative"]
    assert view.raw["Film Negative"]["TransmissionFloor"] == "0"
    before = keyfile.dumps(bad.profile)
    with pytest.raises(AdjustmentError, match="transmission_floor"):
        bad.edit(adj(namicolor_master_shift=-0.1), [])
    assert keyfile.dumps(bad.profile) == before
    # Coupled edit can repair it.
    bad.edit(adj(transmission_floor=0.0002, namicolor_master_shift=-0.1), [])
    assert read_format(bad.profile).adjustments["film_negative"]["transmission_floor"] == 0.0002


def test_namicolor_input_gain_zero_is_rejected_for_negative_and_allowed_for_reversal():
    # Direct schema rejection when film_type="negative" is explicitly supplied.
    with pytest.raises(AdjustmentError, match="namicolor_input_gain") as e:
        parse_adjustments({"film_negative": {"film_type": "negative", "namicolor_input_gain": 0.0}})
    assert e.value.code == "out_of_range"

    # Profile-level rejection when stored/default film_type is negative.
    neg_changes = WorkingChanges(profile())
    before = keyfile.dumps(neg_changes.profile)
    with pytest.raises(AdjustmentError, match="namicolor_input_gain") as e:
        neg_changes.edit(adj(namicolor_input_gain=0.0), [])
    assert e.value.code == "out_of_range"
    assert keyfile.dumps(neg_changes.profile) == before

    # Reversal permits namicolor_input_gain == 0.0.
    rev_changes = WorkingChanges(profile(extra="FilmType=reversal\n"))
    rev_changes.edit(adj(namicolor_input_gain=0.0), [])
    assert read_format(rev_changes.profile).adjustments["film_negative"]["namicolor_input_gain"] == 0.0

    # Switching back to negative while stored NamiColorInputGain is 0 is rejected atomically.
    before_rev = keyfile.dumps(rev_changes.profile)
    with pytest.raises(AdjustmentError, match="namicolor_input_gain"):
        rev_changes.edit(adj(film_type="negative"), [])
    assert keyfile.dumps(rev_changes.profile) == before_rev


@pytest.mark.parametrize(
    "bad_raw",
    [
        "0.2;-1.0",            # only 1 point
        "0.2;-1.0;0.8",        # odd number of floats
        "0.5;0.0;0.5;1.0",     # duplicate d
        "0.6;0.0;0.4;1.0",     # decreasing d
        "0.2;nan;1.0;1.0",     # non-finite
        "bad;text;here;now",   # non-numeric
    ],
)
def test_malformed_stored_hd_curve_stays_raw(bad_raw):
    stored = profile(extra=f"HDCurveR={bad_raw}\n")
    view = read_format(stored)

    assert "hd_curve_r" not in view.adjustments["film_negative"]
    assert view.raw["Film Negative"]["HDCurveR"] == bad_raw


def test_malformed_stored_color_matrix_stays_raw():
    stored = profile(extra="ColorMatrix=1;0;nan;0;1;0;0;0;1\n")
    view = read_format(stored)

    assert "color_matrix" not in view.adjustments["film_negative"]
    assert view.raw["Film Negative"]["ColorMatrix"] == "1;0;nan;0;1;0;0;0;1"


# -- validation ----------------------------------------------------------------


@pytest.mark.parametrize(
    "stored, fields",
    [
        ("", {"namicolor_gain": [1, 0, 0]}),
        ("NamiColorMasterGain=0.5\n", {"namicolor_black": [-0.5, 0, 0]}),
        ("NamiColorGain=0.75;0;0\n", {"namicolor_master_gain": 0.5}),
        ("NamiColorBlack=-0.25;0;0\n", {"namicolor_gain": [0.75, 0, 0]}),
    ],
)
def test_namicolor_nonpositive_coupled_denominator_rejects_the_entire_edit(stored, fields):
    changes = WorkingChanges(profile(extra=stored))
    before = keyfile.dumps(changes.profile)
    with pytest.raises(AdjustmentError, match="denominator") as rejected:
        changes.edit(adj(**fields), [])
    assert rejected.value.code == "out_of_range"
    assert keyfile.dumps(changes.profile) == before
    assert changes.partial_profile() == {}


@pytest.mark.parametrize(
    "stored",
    ["NamiColorMasterShift=nan\n", "NamiColorGain=0;inf;0\n", "NamiColorBlack=bad\n"],
)
def test_malformed_stored_namicolor_settings_reject_edit_atomically(stored):
    changes = WorkingChanges(profile(extra=stored))
    before = keyfile.dumps(changes.profile)
    with pytest.raises(AdjustmentError, match="finite"):
        changes.edit(adj(black_mode="luminance_black"), [])
    assert keyfile.dumps(changes.profile) == before


def test_namicolor_coupled_edit_can_repair_a_stored_denominator():
    changes = WorkingChanges(profile(extra="NamiColorGain=0.75;0;0\nNamiColorMasterGain=0.5\n"))
    changes.edit(adj(namicolor_black=[0.5, 0, 0]), [])
    assert read_format(changes.profile).adjustments["film_negative"]["namicolor_black"] == [0.5, 0, 0]


@pytest.mark.parametrize(
    "fields",
    [
        {"color_space": "srgb"},
        {"input_gamma": 0.49},
        {"input_gamma": 2.81},
        {"film_type": "unknown"},
        {"black_mode": "linear"},
        {"transmission_floor": 0.0},
        {"transmission_floor": -0.01},
        {"transmission_floor": 0.51},
        {"transmission_floor": float("nan")},
        {"transmission_floor": float("inf")},
        {"namicolor_input_gain": float("inf")},
        {"namicolor_master_gain": float("nan")},
        {"namicolor_master_shift": 1.1},
        {"namicolor_black": [-0.6, 0, 0]},
        {"namicolor_gain": [0, 0]},
        {"namicolor_shift": [0, 0, float("nan")]},
        {"matrix": [1, 0, 0, 0, 1, 0, 0, 0]},
        {"matrix": [11, 0, 0, 0, 1, 0, 0, 0, 1]},
        {"matrix_preset": "status_m"},
        {"color_matrix": [1, 0, 0, 0, 1, 0, 0, 0]},
        {"color_matrix": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0]},
        {"color_matrix": [float("nan"), 0, 0, 0, 1, 0, 0, 0, 1]},
        {"color_matrix": [float("inf"), 0, 0, 0, 1, 0, 0, 0, 1]},
        {"hd_curve_r": [[0.2, 0.0]]},
        {"hd_curve_g": [[0.5, 0.0], [0.5, 1.0]]},
        {"hd_curve_b": [[0.6, 0.0], [0.4, 1.0]]},
        {"hd_curve_r": [[0.2, float("nan")], [1.0, 1.0]]},
        {"hd_curve_g": [[0.2, 0.0, 1.0], [1.0, 1.0]]},
    ],
)
def test_out_of_range_values_are_refused(fields):
    with pytest.raises(AdjustmentError) as e:
        parse_adjustments({"film_negative": fields})
    assert e.value.code == "out_of_range"


# -- density matrix & basis binding --------------------------------------------


def test_custom_matrix_round_trips():
    changes = WorkingChanges(profile())
    result = changes.edit(
        adj(
            matrix_preset="custom",
            matrix=[1.1, 0.2, 0, 0, 0.9, 0, 0, 0, 1],
            matrix_basis=VALID_BASIS,
            calibration_note="Portra, tungsten, Epson",
        ),
        [],
    )
    assert values(result)["MatrixPreset"] == "custom"
    assert values(result)["Matrix"] == "1.1;0.2;0;0;0.9;0;0;0;1"
    assert values(result)["MatrixBasis"] == VALID_BASIS
    assert values(result)["CalibrationNote"] == "Portra, tungsten, Epson"
    typed = read_format(changes.profile).adjustments["film_negative"]
    assert typed["matrix_preset"] == "custom"
    assert typed["matrix"] == [1.1, 0.2, 0.0, 0.0, 0.9, 0.0, 0.0, 0.0, 1.0]
    assert typed["matrix_basis"] == VALID_BASIS
    assert typed["calibration_note"] == "Portra, tungsten, Epson"


def test_matrix_coefficients_are_refused_unless_preset_is_custom():
    with pytest.raises(AdjustmentError, match="custom") as e:
        WorkingChanges(profile()).edit(adj(matrix=[0.2, 0, 0, 0, 1, 0, 0, 0, 1]), [])
    assert e.value.code == "out_of_range"
    with pytest.raises(AdjustmentError, match="custom"):
        WorkingChanges(profile()).edit(
            adj(matrix_preset="status_m_reference", matrix=[1, 0, 0, 0, 1, 0, 0, 0, 1]),
            [],
        )
    # The preset's own coefficients are not a coefficient change.
    result = WorkingChanges(profile()).edit(adj(matrix=[1, 0, 0, 0, 1, 0, 0, 0, 1]), [])
    assert "Matrix" not in values(result)


def test_namicolor_round_trip_preserves_active_matrix():
    changes = WorkingChanges(
        profile(
            extra=(
                "MatrixPreset=custom\nMatrix=1;0.2;0;0;1;0;0;0;1\n"
                f"MatrixBasis={VALID_BASIS}\n"
            )
        )
    )
    typed = read_format(changes.profile).adjustments["film_negative"]
    changes.edit(adj(**typed), [])
    assert read_format(changes.profile).adjustments["film_negative"] == typed
    with pytest.raises(AdjustmentError, match="custom"):
        changes.edit(adj(matrix_preset="identity", matrix=typed["matrix"]), [])


@pytest.mark.parametrize("stored", ["", "Matrix=1;0;0\n", "Matrix=nan;0;0;0;1;0;0;0;1\n"])
def test_namicolor_rejects_invalid_stored_custom_matrix_atomically(stored):
    changes = WorkingChanges(profile(extra=f"MatrixPreset=custom\n{stored}"))
    before = keyfile.dumps(changes.profile)
    with pytest.raises(AdjustmentError, match="nine finite"):
        changes.edit(adj(namicolor_master_shift=-0.2), [])
    assert keyfile.dumps(changes.profile) == before
    # A coupled edit can repair the coefficients without losing other controls.
    changes.edit(
        adj(
            matrix=[1, 0, 0, 0, 1, 0, 0, 0, 1],
            namicolor_master_shift=-0.2,
            matrix_basis=VALID_BASIS,
        ),
        [],
    )
    assert changes.profile["Film Negative"]["NamiColorMasterShift"] == "-0.2"


@pytest.mark.parametrize(
    "basis",
    [
        "",
        '{"v":2,"color_space":"working","profile":"Rec2020","input_gamma":"1","source":"Unknown"}',
        '{"v":1,"color_space":"input","profile":"Rec2020","input_gamma":"1","source":"Unknown"}',
        '{"v":1,"color_space":"working","profile":"ProPhoto","input_gamma":"1","source":"Unknown"}',
        '{"v":1,"color_space":"working","profile":"Rec2020","input_gamma":"1.2","source":"Unknown"}',
        '{"v":1,"color_space":"working","profile":"Rec2020","input_gamma":"nan","source":"Unknown"}',
        '{"v":1,"color_space":"working","profile":"Rec2020","input_gamma":"1","source":""}',
    ],
)
def test_namicolor_typed_mask_binding_rejection_is_atomic(basis):
    changes = WorkingChanges(profile())
    before = keyfile.dumps(changes.profile)
    with pytest.raises(AdjustmentError, match="matching matrix_basis"):
        changes.edit(adj(matrix_preset="custom", matrix=[1, 0.2, 0, 0, 1, 0, 0, 0, 1], matrix_basis=basis), [])
    assert keyfile.dumps(changes.profile) == before


def test_matrix_basis_validates_against_post_edit_profile_with_simultaneous_raw_edits():
    base = profile(extra="\n[Color Management]\nInputProfile=(cameraICC)\nWorkingProfile=Rec2020\n")
    changes = WorkingChanges(base)
    input_none_basis = '{"v":1,"color_space":"input","profile":"(none)","input_gamma":"1","source":"Unknown"}'

    # Simultaneous raw_edit sets InputProfile=(none), matching the new MatrixBasis.
    result = changes.edit(
        adj(
            color_space="input",
            matrix_preset="custom",
            matrix=[1, 0.2, 0, 0, 1, 0, 0, 0, 1],
            matrix_basis=input_none_basis,
        ),
        [RawEdit(group="Color Management", key="InputProfile", value="(none)")],
    )
    assert values(result)["InputProfile"] == "(none)"
    assert changes.profile["Color Management"]["InputProfile"] == "(none)"
    assert changes.profile["Film Negative"]["MatrixPreset"] == "custom"

    # Conversely, changing WorkingProfile via raw_edit while binding to Rec2020 is rejected atomically.
    changes2 = WorkingChanges(
        profile(extra="\n[Color Management]\nInputProfile=(cameraICC)\nWorkingProfile=Rec2020\n")
    )
    before = keyfile.dumps(changes2.profile)
    with pytest.raises(AdjustmentError, match="matching matrix_basis"):
        changes2.edit(
            adj(
                color_space="working",
                matrix_preset="custom",
                matrix=[1, 0.2, 0, 0, 1, 0, 0, 0, 1],
                matrix_basis=VALID_BASIS,
            ),
            [RawEdit(group="Color Management", key="WorkingProfile", value="ProPhoto")],
        )
    assert keyfile.dumps(changes2.profile) == before


def test_reference_matrix_is_row_vector_times_rows():
    rows = (
        (1.0197, 0.0317, 0.0091),
        (-0.0052, 0.8933, 0.0521),
        (0.0131, -0.0011, 0.9712),
    )
    delta = (1.0, 0.0, 0.0)
    got = tuple(sum(rows[i][j] * delta[j] for j in range(3)) for i in range(3))
    assert got == (1.0197, -0.0052, 0.0131)


def test_input_gamma_round_trips_and_defaults_to_one():
    changes = WorkingChanges(profile())
    result = changes.edit(adj(input_gamma=1.8), [])
    assert values(result)["InputGamma"] == "1.8"
    assert read_format(changes.profile).adjustments["film_negative"]["input_gamma"] == 1.8
    assert read_format(profile()).adjustments["film_negative"]["input_gamma"] == 1.0


def test_integer_enum_sidecars_still_read_as_names():
    stored = profile(extra="FilmType=1\nMatrixPreset=2\nBlackMode=1\n")
    typed = read_format(stored).adjustments["film_negative"]
    assert typed["film_type"] == "reversal"
    assert typed["matrix_preset"] == "custom"
    assert typed["black_mode"] == "luminance_black"


def test_enabling_is_implied_on_a_disabled_tool():
    base = profile()
    base["Film Negative"]["Enabled"] = "false"

    result = WorkingChanges(base).edit(adj(black_mode="luminance_black"), [])

    assert [(e.key, e.value) for e in result.implied] == [("Enabled", "true")]


# -- legacy PowerLaw keys safely ignored without crashing ----------------------


@pytest.mark.parametrize(
    "version, extra",
    [
        ("1038", "BackCompat=2\nRedBase=5\nRedRatio=1.36\nGreenExponent=1.5\nBlueRatio=0.86\n"),
        ("1045", "Method=power_law\nRedRatio=1.36\nRefInput=100;100;100\nRefOutput=1000;1000;1000\n"),
        ("1047", "Method=density\nDensityGamma=1.2\nRGBGains=0.5;0;0\n"),
    ],
)
def test_legacy_power_law_keys_are_safely_ignored_without_crashing(version, extra):
    old = legacy_profile(version, extra=extra)
    view = read_format(old)

    assert "film_negative" in view.adjustments
    assert view.adjustments["film_negative"]["enabled"] is True
    assert view.adjustments["film_negative"]["black_mode"] == "open_linear"
    # Unrecognized legacy keys stay harmlessly in raw rather than crashing.
    assert "Film Negative" in view.raw
    changes = WorkingChanges(old)
    result = changes.edit(adj(black_mode="luminance_black", namicolor_master_shift=-0.2), [])
    assert values(result) == {"BlackMode": "luminance_black", "NamiColorMasterShift": "-0.2"}
    assert changes.profile["Version"]["Version"] == version


@pytest.mark.parametrize("version", ["1040", "1045", "1046", "1047"])
def test_film_negative_fields_are_accepted_without_raising_version(version):
    old = legacy_profile(version)
    changes = WorkingChanges(old)
    changes.edit(adj(film_type="reversal", calibration_note="x", namicolor_fit_base=True), [])
    assert changes.profile["Version"]["Version"] == version
    assert changes.profile["Film Negative"]["FilmType"] == "reversal"
    assert changes.profile["Film Negative"]["CalibrationNote"] == "x"
    assert changes.profile["Film Negative"]["NamiColorFitBase"] == "true"


def test_a_sidecar_without_a_version_is_current_and_not_refused():
    old = legacy_profile("1047")
    del old["Version"]
    changes = WorkingChanges(old)
    changes.edit(adj(black_mode="luminance_black", color_matrix=[1, 0, 0, 0, 1, 0, 0, 0, 1]), [])
    assert "Version" not in changes.profile
    assert changes.profile["Film Negative"]["BlackMode"] == "luminance_black"


# -- Render server (fake backend) ----------------------------------------------


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def image(tmp_path):
    img = tmp_path / "photos" / "IMG_1.ARW"
    img.parent.mkdir()
    img.write_bytes(b"raw")
    return img


def render_server(tmp_path, image, extra=""):
    config = tmp_path / "config"
    config.mkdir()
    image.with_name(image.name + ".arp").write_text(BASE + extra)
    backend = FakeArtBackend()
    server = build_render(backend, config, PreviewFolder(tmp_path / "previews"))
    return server, backend


async def test_namicolor_consumer_edit_get_describe_and_atomic_rejection(tmp_path, image):
    server, render_backend = render_server(tmp_path, image)
    path = str(image)
    fields = {
        "film_type": "reversal",
        "black_mode": "luminance_black",
        "namicolor_input_gain": 0.9,
        "namicolor_master_gain": 0.2,
        "namicolor_master_shift": -0.1,
        "namicolor_black": [-0.1, 0.2, 0.0],
        "namicolor_gain": [0.1, 0.0, -0.2],
        "namicolor_shift": [0.0, -0.1, 0.2],
        "namicolor_fit_base": True,
        "fit_base_anchor": "code95",
        "color_matrix": [1.1, -0.05, -0.05, 0.0, 1.0, 0.0, -0.02, -0.03, 1.05],
        "hd_curve_r": [[0.2, -1.2], [1.6, 0.6]],
        "hd_curve_g": [[0.2, -1.1], [1.6, 0.5]],
        "hd_curve_b": [[0.2, -1.0], [1.6, 0.4]],
    }
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": path})
        described = await client.call_tool("describe_adjustments", {})
        edited = await client.call_tool("edit_profile", {"path": path, "adjustments": {"film_negative": fields}})
        got = await client.call_tool("get_profile", {"path": path})
        rejected = await client.call_tool(
            "edit_profile",
            {"path": path, "adjustments": {"film_negative": {"namicolor_gain": [1, 0, 0]}}},
        )
        after = await client.call_tool("get_profile", {"path": path})

    assert not edited.is_error, edited.content
    description = described.structured_content["tools"]["film_negative"]["fields"]
    assert "method" not in description
    assert description["black_mode"]["enum"] == ["open_linear", "luminance_black", "cineon_channel"]
    typed = got.structured_content["adjustments"]["film_negative"]
    assert {name: typed[name] for name in fields} == fields
    assert edited.structured_content["implied"] == {}
    assert rejected.is_error and "denominator" in str(rejected.content)
    assert after.structured_content["adjustments"]["film_negative"] == typed
    assert render_backend.calls_for("sample-spots") == []
