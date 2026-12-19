"""Image metadata models and parsing from ART's ``get-metadata`` / ``get-info``."""

import re
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import BaseModel, Field

# A requested tag name: short ("Software"), group-qualified ("EXIF:Software"),
# or full Exiv2 key ("Exif.Image.Software"); rejects wildcards and option-like strings.
TAG_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*")


class InvalidTag(ValueError):
    """A requested tag name that isn't a valid metadata tag name."""


class Metadata(BaseModel):
    """The fixed fields, None where the file has no (usable) value."""

    make: str | None = None
    model: str | None = None
    lens: str | None = None
    iso: int | None = Field(
        default=None,
        description="as recorded by the camera that took THIS file; for a re-photographed original (a negative or "
        "slide on a light table, a print) the digitising camera, not the original's own exposure",
    )
    shutter_seconds: float | None = Field(
        default=None,
        description="as recorded by the camera that took THIS file; for a re-photographed original (a negative or "
        "slide on a light table, a print) the digitising camera, not the original's own exposure",
    )
    aperture: float | None = Field(
        default=None,
        description="f-number, as recorded by the camera that took THIS file; for a re-photographed original (a "
        "negative or slide on a light table, a print) the digitising camera, not the original's own exposure; "
        "null for a manual lens (the body records 0)",
    )
    focal_length_mm: float | None = Field(
        default=None,
        description="as recorded by the camera that took THIS file; for a re-photographed original (a negative or "
        "slide on a light table, a print) the digitising camera, not the original's own exposure; null for a "
        "manual lens",
    )
    capture_date: str | None = Field(
        default=None, description="local time as recorded, ISO 8601 without zone"
    )
    width: int | None = Field(
        default=None,
        description="pixel width the file records (EXIF); NOT the space crop coordinates are in: see frame_width",
    )
    height: int | None = Field(
        default=None,
        description="pixel height the file records (EXIF); NOT the space crop coordinates are in: see frame_height",
    )
    frame_width: int | None = Field(
        default=None,
        description="width of the frame ART works in, after coarse rotation and the raw border (a Sony ARW "
        "records 6048 but ART's frame is 6016): the space `crop` and `sample_spots` coordinates are in; "
        "null when ART can't tell",
    )
    frame_height: int | None = Field(
        default=None,
        description="height of the frame ART works in (see frame_width); null when ART can't tell",
    )
    orientation: int | None = Field(default=None, description="EXIF orientation, 1-8")
    embedded_icc: bool | None = None
    resolved_input_trc: str | None = Field(default=None, description="resolved input TRC")
    tags: dict[str, Any] = {}
    """The extra tags that were asked for and found, by requested tag name."""


def _date(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return re.sub(r"^(\d{4}):(\d\d):(\d\d)[ T]", r"\1-\2-\3T", value.strip())


def _text(value: Any) -> str | None:
    """A string value, or None for blank/placeholder ("----" is what Sony
    bodies record for a lens they can't identify)."""
    if not isinstance(value, str) or not value.strip(" -"):
        return None
    return value.strip()


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _positive(value: Any) -> float | None:
    """Cameras record 0 for "unknown" aperture, focal length, and shutter."""
    number = _number(value)
    return number if number is not None and number > 0 else None


def _positive_int(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number > 0 and number == int(number) else None


def _namespace_prefix(group: str) -> str | None:
    """Map a supported ``Group:`` prefix to the lowercased ART ``get-metadata``
    key prefix, or ``None`` if the namespace is not provided by ART."""
    raw_parts = re.split(r"[:.]", group)
    if not raw_parts or any(not p for p in raw_parts):
        return None
    parts = [p.casefold() for p in raw_parts]
    if parts[0] == "exif":
        return ".".join(parts) + "."
    if parts in (["makernotes"], ["makernote"], ["exiftool", "makernotes"], ["exiftool", "makernote"]):
        return "exiftool.makernotes."
    return None


def _match_tag(meta: dict[str, Any], tag: str) -> tuple[bool, Any]:
    """Match a requested tag name (e.g. ``Software``, ``EXIF:Software``,
    ``MakerNotes:LensID``, or full Exiv2 key ``Exif.Image.Software``) against
    ``get-metadata`` keys."""
    if tag in meta:
        return True, meta[tag]

    if ":" in tag:
        group, leaf = tag.rsplit(":", 1)
        prefix = _namespace_prefix(group)
        if not prefix or not leaf:
            return False, None
        leaf_cf = leaf.casefold()
        if "." in leaf_cf:
            target = prefix + leaf_cf
            for key, value in meta.items():
                if key.casefold() == target:
                    return True, value
            return False, None
        for key, value in meta.items():
            key_cf = key.casefold()
            if key_cf.startswith(prefix) and key_cf.rsplit(".", 1)[-1] == leaf_cf:
                return True, value
        return False, None

    tag_cf = tag.casefold()
    if "." in tag_cf:
        for key, value in meta.items():
            if key.casefold() == tag_cf:
                return True, value
        return False, None

    for key, value in meta.items():
        key_cf = key.casefold()
        if key_cf == tag_cf or key_cf.rsplit(".", 1)[-1] == tag_cf:
            return True, value
    return False, None


def parse_art_metadata(
    meta: dict[str, Any],
    info: dict[str, Any] | None = None,
    tags: Sequence[str] = (),
) -> Metadata:
    """Build a ``Metadata`` from ART's ``get-metadata`` (and optional
    ``get-info``) dicts."""
    info = info or {}
    extra: dict[str, Any] = {}
    for tag in tags:
        found, value = _match_tag(meta, tag)
        if found:
            extra[tag] = value

    iso = (
        _positive_int(meta.get("Exif.Photo.ISOSpeedRatings"))
        or _positive_int(meta.get("Exif.Photo.PhotographicSensitivity"))
        or _positive_int(info.get("iso"))
    )
    width = (
        _positive_int(meta.get("Exif.Image.ImageWidth"))
        or _positive_int(meta.get("Exif.Photo.PixelXDimension"))
        or _positive_int(info.get("source_width"))
    )
    height = (
        _positive_int(meta.get("Exif.Image.ImageLength"))
        or _positive_int(meta.get("Exif.Photo.PixelYDimension"))
        or _positive_int(info.get("source_height"))
    )
    orientation = _positive_int(meta.get("Exif.Image.Orientation"))
    if orientation is not None and not 1 <= orientation <= 8:
        orientation = None

    raw_embedded = info.get("embedded_icc")
    embedded_icc = raw_embedded if isinstance(raw_embedded, bool) else None
    resolved_input_trc = _text(info.get("resolved_input_trc"))

    return Metadata(
        make=_text(meta.get("Exif.Image.Make")) or _text(info.get("make")),
        model=_text(meta.get("Exif.Image.Model")) or _text(info.get("model")),
        lens=(
            _text(meta.get("Exif.Photo.LensModel"))
            or _text(meta.get("Exif.Photo.Lens"))
            or _text(info.get("lens"))
        ),
        iso=iso,
        shutter_seconds=_positive(meta.get("Exif.Photo.ExposureTime")) or _positive(info.get("shutter_s")),
        aperture=_positive(meta.get("Exif.Photo.FNumber")) or _positive(info.get("f_number")),
        focal_length_mm=_positive(meta.get("Exif.Photo.FocalLength")) or _positive(info.get("focal_length_mm")),
        capture_date=_date(meta.get("Exif.Photo.DateTimeOriginal") or meta.get("Exif.Image.DateTime")),
        width=width,
        height=height,
        orientation=orientation,
        embedded_icc=embedded_icc,
        resolved_input_trc=resolved_input_trc,
        tags=extra,
    )


def check_tags(tags: Sequence[str]) -> None:
    for tag in tags:
        if "*" in tag or "?" in tag or not TAG_NAME.fullmatch(tag):
            raise InvalidTag(f"not a metadata tag name: {tag!r}")
        if ":" in tag:
            group, leaf = tag.rsplit(":", 1)
            if not leaf or any(not p for p in leaf.split(".")):
                raise InvalidTag(f"not a metadata tag name: {tag!r}")
            if _namespace_prefix(group) is None:
                raise InvalidTag(
                    f"unsupported metadata namespace in tag {tag!r}; "
                    "ART get-metadata provides EXIF and MakerNotes"
                )
        elif "." in tag:
            parts = [p.casefold() for p in tag.split(".")]
            if any(not p for p in parts) or len(parts) < 2:
                raise InvalidTag(f"not a metadata tag name: {tag!r}")
            if parts[0] != "exif" and not (
                len(parts) >= 3 and parts[:2] in (["exiftool", "makernotes"], ["exiftool", "makernote"])
            ):
                raise InvalidTag(
                    f"unsupported metadata namespace in tag {tag!r}; "
                    "ART get-metadata provides EXIF and MakerNotes"
                )


class MetadataProblem(Exception):
    """Why metadata couldn't be read, as a tool error code and message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


MAX_IMAGES = 100
"""The most images one ``inspect_images`` call takes."""


class ImageMetadata(BaseModel):
    path: str
    """The path as requested."""
    metadata: Metadata | None
    """As ``inspect_image`` returns it; null when this image failed."""
    error: str | None
    """`<code>: <message>` when this image failed; the others still come back."""


class ImagesMetadata(BaseModel):
    items: list[ImageMetadata]
    """One per requested path, in request order."""
    failed: int


def check_paths(paths: Sequence[str], error: Callable[[Any, str], Exception]) -> None:
    """Raise ``error("out_of_range", ...)`` unless ``paths`` holds 1 to
    ``MAX_IMAGES`` paths."""
    if not paths:
        raise error("out_of_range", "paths is empty")
    if len(paths) > MAX_IMAGES:
        raise error("out_of_range", f"paths has {len(paths)} entries; the most one call takes is {MAX_IMAGES}")
