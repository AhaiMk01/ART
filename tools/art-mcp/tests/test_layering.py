"""layering.overlay: a partial profile laid over a complete one key by key, as
the fork's KeyFilePartialProfile::applyTo does in the editor."""

from art_mcp.layering import overlay

BASE = {
    "Version": {"AppVersion": "1.26", "Version": "1047"},
    "Exposure": {"Enabled": "true", "Compensation": "0", "HLRecovery": "Balanced"},
    "Crop": {"Enabled": "true", "X": "100"},
    "ColorCorrection": {"Enabled": "true", "LabRegionA_1": "0.1", "LabRegionA_2": "0.2"},
    "DynamicRangeCompression": {"Enabled": "false", "Threshold": "30", "Amount": "20", "SaturationControl": "false"},
    "Film Negative": {"Enabled": "false", "Method": "namicolor", "RedRatio": "1.0"},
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


def test_old_film_keys_without_a_method_select_power_law():
    for version in ({}, {"Version": {"Version": "1045"}}):
        merged = overlay(BASE, {**version, "Film Negative": {"RedRatio": "1.3"}})

        assert merged["Film Negative"]["Method"] == "power_law"


def test_a_method_or_fork_keys_keep_the_film_method():
    with_method = overlay(BASE, {"Film Negative": {"RedRatio": "1.3", "Method": "namicolor"}})
    no_old_keys = overlay(BASE, {"Film Negative": {"Enabled": "true"}})
    color_space_only = overlay(BASE, {"Version": {"Version": "1047"}, "Film Negative": {"ColorSpace": "0"}})
    with_nami = overlay(
        BASE,
        {"Version": {"Version": "1047"}, "Film Negative": {"RedRatio": "1.3", "NamiColorMasterGain": "0.1"}},
    )
    with_matrix = overlay(
        BASE,
        {"Version": {"Version": "1047"}, "Film Negative": {"RedRatio": "1.3", "MatrixPreset": "identity"}},
    )
    with_flare = overlay(
        BASE,
        {"Version": {"Version": "1047"}, "Film Negative": {"RedRatio": "1.3", "Flare": "0.01;0.01;0.01"}},
    )

    assert [
        m["Film Negative"]["Method"]
        for m in (with_method, no_old_keys, color_space_only, with_nami, with_matrix, with_flare)
    ] == ["namicolor"] * 6


def test_official_upstream_1046_and_1047_power_law_preset_overrides_namicolor():
    for version in ("1046", "1047"):
        upstream_preset = {
            "Version": {"AppVersion": "1.26", "Version": version},
            "Film Negative": {
                "Enabled": "true",
                "RedRatio": "1.36",
                "GreenExponent": "1.5",
                "BlueRatio": "0.86",
                "RefInput": "100;80;60",
                "RefOutput": "2730;2730;2730",
                "ColorSpace": "0",
            },
        }
        merged = overlay(BASE, upstream_preset)

        assert merged["Film Negative"]["Method"] == "power_law"
        assert merged["Film Negative"]["RedRatio"] == "1.36"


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
