"""layering.overlay: a partial profile laid over a complete one key by key, as
the fork's KeyFilePartialProfile::applyTo does in the editor."""

from art_mcp.layering import overlay

BASE = {
    "Version": {"AppVersion": "1.26", "Version": "1047"},
    "Exposure": {"Enabled": "true", "Compensation": "0", "HLRecovery": "Balanced"},
    "Crop": {"Enabled": "true", "X": "100"},
    "ColorCorrection": {"Enabled": "true", "LabRegionA_1": "0.1", "LabRegionA_2": "0.2"},
    "DynamicRangeCompression": {"Enabled": "false", "Threshold": "30", "Amount": "20", "SaturationControl": "false"},
    "Film Negative": {
        "Enabled": "false",
        "BlackMode": "open_linear",
        "NamiColorMasterShift": "-0.2",
    },
}


def test_a_preset_changes_only_the_keys_it_lists():
    merged = overlay(BASE, {"Exposure": {"Compensation": "0.1"}})

    assert merged["Exposure"] == {"Enabled": "true", "Compensation": "0.1", "HLRecovery": "Balanced"}
    assert merged["Crop"] == BASE["Crop"]


def test_a_group_the_base_lacks_is_added_and_the_base_is_not_changed():
    merged = overlay(BASE, {"Sharpening": {"Enabled": "true"}})

    assert merged["Sharpening"] == {"Enabled": "true"}
    assert "Sharpening" not in BASE


def test_later_layers_win():
    merged = overlay(BASE, {"Exposure": {"Compensation": "1"}}, {"Exposure": {"Compensation": "2"}})

    assert merged["Exposure"]["Compensation"] == "2"


def test_color_correction_regions_are_replaced_whole():
    merged = overlay(BASE, {"ColorCorrection": {"Enabled": "true", "LabRegionA_1": "0.5"}})

    assert merged["ColorCorrection"] == {"Enabled": "true", "LabRegionA_1": "0.5"}  # region 2 is gone


def test_legacy_power_law_keys_in_old_layers_never_inject_method_or_crash():
    for version in ({}, {"Version": {"Version": "1045"}}, {"Version": {"Version": "1047"}}):
        legacy_layer = {
            **version,
            "Film Negative": {
                "Enabled": "true",
                "RedRatio": "1.36",
                "GreenExponent": "1.5",
                "BlueRatio": "0.86",
                "RefInput": "100;80;60",
                "RefOutput": "2730;2730;2730",
                "BackCompat": "2",
            },
        }
        merged = overlay(BASE, legacy_layer)

        assert "Method" not in merged["Film Negative"]
        assert merged["Film Negative"]["BlackMode"] == "open_linear"
        assert merged["Film Negative"]["NamiColorMasterShift"] == "-0.2"
        assert merged["Film Negative"]["Enabled"] == "true"


def test_physical_namicolor_partial_updates_only_listed_keys():
    layer = {
        "Film Negative": {
            "Enabled": "true",
            "BlackMode": "luminance_black",
            "ColorMatrix": "1.1;-0.05;-0.05;0;1;0;0;-0.05;1.05",
            "HDCurveR": "0.2;-1.2;1.6;0.6",
        }
    }
    merged = overlay(BASE, layer)

    assert merged["Film Negative"]["Enabled"] == "true"
    assert merged["Film Negative"]["BlackMode"] == "luminance_black"
    assert merged["Film Negative"]["NamiColorMasterShift"] == "-0.2"
    assert merged["Film Negative"]["ColorMatrix"] == "1.1;-0.05;-0.05;0;1;0;0;-0.05;1.05"
    assert merged["Film Negative"]["HDCurveR"] == "0.2;-1.2;1.6;0.6"


def test_fattal_tone_mapping_partial_canonicalizes_into_dynamic_range_compression():
    # A versionless partial with FattalToneMapping laid over a 1047 base overrides
    # DynamicRangeCompression and leaves no duplicate FattalToneMapping group.
    merged = overlay(BASE, {"FattalToneMapping": {"Enabled": "true", "Amount": "50"}})

    assert "FattalToneMapping" not in merged
    assert merged["DynamicRangeCompression"] == {
        "Enabled": "true",
        "Threshold": "30",
        "Amount": "50",
        "SaturationControl": "false",
    }


def test_upstream_1045_preset_with_fattal_overrides_base_drc_without_leaving_both_groups():
    # An upstream 1045 preset sets Version=1045; ProcParams::load reads FattalToneMapping
    # below 1046, so the single merged group uses FattalToneMapping (inheriting untouched
    # base keys) and removes the stale DynamicRangeCompression group.
    merged = overlay(
        BASE,
        {"Version": {"Version": "1045"}, "FattalToneMapping": {"Enabled": "true", "Amount": "50"}},
    )

    assert "DynamicRangeCompression" not in merged
    assert merged["FattalToneMapping"] == {
        "Enabled": "true",
        "Threshold": "30",
        "Amount": "50",
        "SaturationControl": "false",
    }

    # A subsequent 1047 layer with DynamicRangeCompression merges on top and emits the
    # 1046+ canonical group name.
    layered = overlay(
        BASE,
        {"Version": {"Version": "1045"}, "FattalToneMapping": {"Enabled": "true", "Amount": "50"}},
        {"Version": {"Version": "1047"}, "DynamicRangeCompression": {"Threshold": "15"}},
    )
    assert "FattalToneMapping" not in layered
    assert layered["DynamicRangeCompression"] == {
        "Enabled": "true",
        "Threshold": "15",
        "Amount": "50",
        "SaturationControl": "false",
    }


def test_current_drc_layer_over_1045_base_canonicalizes_to_dynamic_range_compression():
    old_base = {
        "Version": {"AppVersion": "1.25", "Version": "1045"},
        "FattalToneMapping": {"Enabled": "true", "Threshold": "30", "Amount": "40", "SaturationControl": "false"},
    }
    merged = overlay(old_base, {"Version": {"Version": "1047"}, "DynamicRangeCompression": {"Amount": "60"}})

    assert "FattalToneMapping" not in merged
    assert merged["DynamicRangeCompression"] == {
        "Enabled": "true",
        "Threshold": "30",
        "Amount": "60",
        "SaturationControl": "false",
    }
