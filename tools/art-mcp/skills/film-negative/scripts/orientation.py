"""How a frame's stored `[Coarse Transformation]` and the turns seen in its picture go together."""

from collections.abc import Mapping

GROUP = "Coarse Transformation"


def rotate_after(coarse: Mapping[str, str], clockwise: int) -> int:
    """The `Rotate` that turns the picture, as rendered with ``coarse``, by ``clockwise`` degrees.

    ART mirrors after it rotates, so in a mirrored frame a larger `Rotate` turns the picture the other way."""
    mirrored = (coarse.get("HorizontalFlip") == "true") != (coarse.get("VerticalFlip") == "true")
    return (int(coarse.get("Rotate", "0")) + (-clockwise if mirrored else clockwise)) % 360
