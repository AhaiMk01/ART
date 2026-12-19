import pytest

from art_mcp.metadata import (
    MAX_IMAGES,
    InvalidTag,
    Metadata,
    MetadataProblem,
    check_paths,
    check_tags,
    parse_art_metadata,
)

SONY_META = {
    "Exif.Image.Make": "SONY",
    "Exif.Image.Model": "ILCE-7M3",
    "Exif.Photo.LensModel": "FE 24-70mm F2.8 GM",
    "Exif.Photo.ISOSpeedRatings": 100,
    "Exif.Photo.ExposureTime": 0.125,
    "Exif.Photo.FNumber": 2.8,
    "Exif.Photo.FocalLength": 35,
    "Exif.Photo.DateTimeOriginal": "2025:12:28 12:04:04",
    "Exif.Image.ImageWidth": 6048,
    "Exif.Image.ImageLength": 4024,
    "Exif.Image.Orientation": 1,
}


def test_fixed_fields_are_read_and_typed():
    m = parse_art_metadata(SONY_META)

    assert (m.make, m.model, m.lens) == ("SONY", "ILCE-7M3", "FE 24-70mm F2.8 GM")
    assert (m.iso, m.shutter_seconds, m.aperture, m.focal_length_mm) == (100, 0.125, 2.8, 35.0)
    assert m.capture_date == "2025-12-28T12:04:04"
    assert (m.width, m.height, m.orientation) == (6048, 4024, 1)
    assert (m.frame_width, m.frame_height) == (None, None)
    assert m.tags == {}


def test_missing_and_placeholder_values_are_none():
    # What a Sony body records with a manual lens: "----" and zeros.
    manual = {
        "Exif.Image.Make": "SONY",
        "Exif.Photo.LensModel": "----",
        "Exif.Photo.FNumber": 0,
        "Exif.Photo.FocalLength": 0,
        "Exif.Photo.ISOSpeedRatings": 100,
    }
    m = parse_art_metadata(manual)

    assert m.make == "SONY" and m.iso == 100
    assert (m.model, m.lens, m.aperture, m.focal_length_mm, m.capture_date, m.width) == (None,) * 6


def test_get_info_fields_act_as_fallbacks_when_exif_keys_are_absent():
    info = {
        "make": "FUJIFILM",
        "model": "X-T5",
        "lens": "XF35mmF1.4 R",
        "iso": 320,
        "shutter_s": 0.01,
        "f_number": 2.0,
        "focal_length_mm": 35.0,
        "source_width": 7728,
        "source_height": 5152,
    }
    m = parse_art_metadata({}, info)

    assert (m.make, m.model, m.lens) == ("FUJIFILM", "X-T5", "XF35mmF1.4 R")
    assert (m.iso, m.shutter_seconds, m.aperture, m.focal_length_mm) == (320, 0.01, 2.0, 35.0)
    assert (m.width, m.height) == (7728, 5152)


def test_alternate_exif_keys_are_accepted():
    alt = {
        "Exif.Photo.Lens": "Manual 50mm",
        "Exif.Photo.PhotographicSensitivity": 800,
        "Exif.Photo.PixelXDimension": 4000,
        "Exif.Photo.PixelYDimension": 3000,
        "Exif.Image.DateTime": "2025:01:02 03:04:05",
    }
    m = parse_art_metadata(alt)

    assert (m.lens, m.iso, m.width, m.height) == ("Manual 50mm", 800, 4000, 3000)
    assert m.capture_date == "2025-01-02T03:04:05"


def test_requested_tags_match_short_group_qualified_and_full_exiv2_keys():
    meta = {
        **SONY_META,
        "Exif.Image.Software": "ILCE-7M3 v3.00",
        "Exif.Image.Artist": "me",
        "ExifTool.MakerNotes.LensID": "FE 24-70",
        "ExifTool.MakerNotes.Software": "maker-fw",
    }
    m = parse_art_metadata(
        meta,
        tags=[
            "Software",
            "EXIF:Artist",
            "EXIF:Software",
            "MakerNotes:LensID",
            "Exif.Image.Software",
            "ExifTool.MakerNotes.LensID",
            "NoSuchTag",
        ],
    )

    assert m.tags == {
        "Software": "ILCE-7M3 v3.00",
        "EXIF:Artist": "me",
        "EXIF:Software": "ILCE-7M3 v3.00",
        "MakerNotes:LensID": "FE 24-70",
        "Exif.Image.Software": "ILCE-7M3 v3.00",
        "ExifTool.MakerNotes.LensID": "FE 24-70",
    }
    assert m.make == "SONY"


def test_group_qualified_and_dotted_tags_enforce_namespace_strictness():
    meta = {
        "Exif.Image.Software": "ILCE-7M3 v3.00",
        "Exif.Image.Artist": "me",
        "Exif.Photo.FNumber": 2.8,
        "ExifTool.MakerNotes.LensID": "FE 24-70",
    }
    m = parse_art_metadata(
        meta,
        tags=[
            "XMP:Software",
            "IPTC:Artist",
            "MakerNotes:Software",
            "EXIF:LensID",
            "EXIF:Image:FNumber",
            "Xmp.xmp.Software",
            "EXIF:Photo:FNumber",
            "MakerNotes:LensID",
        ],
    )

    assert m.tags == {
        "EXIF:Photo:FNumber": 2.8,
        "MakerNotes:LensID": "FE 24-70",
    }


@pytest.mark.parametrize(
    "tag",
    [
        "-overwrite_original",
        "@args.txt",
        "Make=x",
        "a b",
        "",
        "Exif*;",
        "*",
        "Software*",
        "EXIF:*",
        "Exif.Image.*",
        "?",
        "Software?",
        "EXIF:Soft?are",
        "EXIF:",
        "EXIF::Software",
        "Exif..Software",
        "ExifTool.MakerNotes",
        "XMP:Software",
        "xmp:CreatorTool",
        "IPTC:Artist",
        "File:FileSize",
        "Composite:Aperture",
        "Xmp.xmp.Software",
        "Iptc.Application2.Byline",
    ],
)
def test_tag_names_that_could_act_as_options_are_refused(tag):
    with pytest.raises(InvalidTag):
        check_tags([tag])


@pytest.mark.parametrize(
    "tag",
    [
        "Software",
        "EXIF:Software",
        "exif:software",
        "EXIF:Photo:FNumber",
        "MakerNotes:LensID",
        "makernotes:LensID",
        "MakerNote:LensID",
        "ExifTool:MakerNotes:LensID",
        "Exif.Image.Software",
        "ExifTool.MakerNotes.LensID",
    ],
)
def test_valid_tag_names_are_accepted(tag):
    check_tags([tag])


def test_values_of_the_wrong_type_and_out_of_range_orientation_are_none():
    odd = {
        "Exif.Image.Make": "SONY",
        "Exif.Photo.ExposureTime": "1 250",
        "Exif.Photo.ISOSpeedRatings": "100 200",
        "Exif.Image.ImageWidth": 6000.5,
        "Exif.Image.Orientation": 9,
    }
    m = parse_art_metadata(odd)

    assert m.make == "SONY"
    assert (m.shutter_seconds, m.iso, m.width, m.orientation) == (None, None, None, None)


def test_check_paths_enforces_1_to_max_images():
    def err(code, msg):
        return MetadataProblem(code, msg)

    with pytest.raises(MetadataProblem) as empty:
        check_paths([], err)
    assert empty.value.code == "out_of_range"

    check_paths(["a.ARW"] * MAX_IMAGES, err)

    with pytest.raises(MetadataProblem) as too_many:
        check_paths(["a.ARW"] * (MAX_IMAGES + 1), err)
    assert too_many.value.code == "out_of_range"


def test_the_fields_that_depend_on_which_camera_took_the_file_say_so():
    # A negative photographed on a light table: these describe the digitising camera.
    fields = Metadata.model_json_schema()["properties"]
    for name in ("shutter_seconds", "iso", "aperture", "focal_length_mm"):
        assert "THIS file" in fields[name]["description"], name
        assert "digitising camera" in fields[name]["description"], name
    assert "manual lens" in fields["aperture"]["description"]


@pytest.mark.parametrize(
    ("info", "expected_icc", "expected_trc"),
    [
        ({"embedded_icc": True, "resolved_input_trc": "embedded_icc"}, True, "embedded_icc"),
        ({"embedded_icc": False, "resolved_input_trc": "srgb_fallback"}, False, "srgb_fallback"),
        ({"embedded_icc": False, "resolved_input_trc": "raw_linear"}, False, "raw_linear"),
        ({"embedded_icc": False, "resolved_input_trc": "none"}, False, "none"),
        ({"embedded_icc": False, "resolved_input_trc": "explicit_profile"}, False, "explicit_profile"),
        ({"embedded_icc": True, "resolved_input_trc": "linear_icc"}, True, "linear_icc"),
        ({"embedded_icc": True, "resolved_input_trc": "unsupported_icc_trc"}, True, "unsupported_icc_trc"),
        ({"embedded_icc": False, "resolved_input_trc": "ocio_profile"}, False, "ocio_profile"),
        ({"embedded_icc": "yes", "resolved_input_trc": "  "}, None, None),
        ({}, None, None),
    ],
)
def test_embedded_icc_and_resolved_input_trc_are_parsed_from_get_info(info, expected_icc, expected_trc):
    m = parse_art_metadata(SONY_META, info)

    assert m.embedded_icc is expected_icc
    assert m.resolved_input_trc == expected_trc
