"""layering.overlay: a partial profile laid over a complete one key by key, as
the fork's KeyFilePartialProfile::applyTo does in the editor; and the file
references ART stores relative to a profile's own folder."""

import pytest
from fake_backend import DEFAULT_PROFILE, FakeArtBackend
from mcp.client.client import Client

from art_mcp import keyfile
from art_mcp.layering import overlay, resolve_beside_refs, resolve_layer_uris
from art_mcp.preview import PreviewFolder
from art_mcp.render.server import build_server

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


# -- file://B/ references: files beside the profile ---------------------------

BESIDE = {
    "Color Management": {"InputProfile": "file://B/my%20rig.icc", "WorkingProfile": "Rec2020"},
    "RAW": {"FlatFieldEnabled": "true", "FlatFieldFile": "file://B/flat.ARW", "DarkFrame": ""},
    "ColorCorrection": {"LUTFilename_1": "file://B/look.clf"},
    "LensProfile": {"LCPFile": "file://H/profiles/lens.lcp"},
    "Film Simulation": {"ClutFilename": "file:///E:/luts/a.clf"},
}


def test_references_beside_the_profile_become_absolute_uris(tmp_path):
    resolved = resolve_beside_refs(BESIDE, tmp_path)

    assert resolved["Color Management"]["InputProfile"] == (tmp_path / "my rig.icc").resolve().as_uri()
    assert resolved["Color Management"]["InputProfile"].startswith("file:///")
    assert resolved["RAW"]["FlatFieldFile"] == (tmp_path / "flat.ARW").resolve().as_uri()
    assert resolved["ColorCorrection"]["LUTFilename_1"] == (tmp_path / "look.clf").resolve().as_uri()
    # home-relative, absolute and non-file values do not depend on the folder
    assert resolved["LensProfile"] == BESIDE["LensProfile"]
    assert resolved["Film Simulation"] == BESIDE["Film Simulation"]
    assert resolved["Color Management"]["WorkingProfile"] == "Rec2020"
    assert BESIDE["RAW"]["FlatFieldFile"] == "file://B/flat.ARW"


def test_a_profile_without_such_references_is_returned_as_it_is(tmp_path):
    plain = {"Color Management": {"InputProfile": "(camera)"}, "RAW": {"FlatFieldFile": "file://B/"}}

    assert resolve_beside_refs(plain, tmp_path) is plain
    assert resolve_layer_uris(BASE, tmp_path) is BASE


@pytest.fixture
def beside_setup(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    image = photos / "FILM_1.ARW"
    image.write_bytes(b"raw")
    backend = FakeArtBackend()
    config = tmp_path / "config"
    config.mkdir()
    return photos, image, backend, build_server(backend, config, PreviewFolder(tmp_path / "previews"))


BESIDE_KEYS = "\n[Color Management]\nInputProfile=file://B/my%20rig.icc\n\n[RAW]\nFlatFieldFile=file://B/flat.ARW\n"


@pytest.mark.anyio
async def test_a_sidecars_input_profile_beside_the_image_survives_the_temporary_copy(beside_setup):
    photos, image, backend, server = beside_setup
    (photos / "FILM_1.ARW.arp").write_text(DEFAULT_PROFILE + BESIDE_KEYS, encoding="utf-8")

    async with Client(server) as client:
        opened = await client.call_tool("open_image", {"path": str(image)})
        assert not opened.is_error, opened.content

    # ART loads a copy in the preview folder: file://B/ would name a file there
    applied = backend.applied[-1][1]
    assert applied["Color Management"]["InputProfile"] == (photos / "my rig.icc").resolve().as_uri()
    assert applied["RAW"]["FlatFieldFile"] == (photos / "flat.ARW").resolve().as_uri()


@pytest.mark.anyio
async def test_a_presets_input_profile_beside_the_preset_survives_too(beside_setup, tmp_path):
    _photos, image, backend, server = beside_setup
    rig = tmp_path / "rig"
    rig.mkdir()
    preset = rig / "rig.arp"
    preset.write_text(BESIDE_KEYS.lstrip(), encoding="utf-8")

    async with Client(server) as client:
        opened = await client.call_tool("open_image", {"path": str(image)})
        assert not opened.is_error, opened.content
        applied = await client.call_tool("apply_preset", {"paths": [str(image)], "profile": str(preset)})
        assert not applied.is_error, applied.content
        excluding = await client.call_tool(
            "apply_preset", {"paths": [str(image)], "profile": str(preset), "exclude": ["RAW"]}
        )
        assert not excluding.is_error, excluding.content

    for _path, loaded in backend.applied[-2:]:
        assert loaded["Color Management"]["InputProfile"] == (rig / "my rig.icc").resolve().as_uri()
    assert keyfile.dumps(backend.applied[-1][1]).count("file://B/") == 0
