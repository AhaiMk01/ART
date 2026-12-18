"""Pixel rectangles in the frame ART's ``[Crop]`` addresses."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int


def region_rect(frame: Rect, *, x: float, y: float, w: float, h: float) -> Rect:
    """The pixel rectangle of a region given as fractions of ``frame``,
    always at least 1x1 and inside the frame."""

    def span(start: float, length: float, extent: int) -> tuple[int, int]:
        first = min(round(start * extent), extent - 1)
        last = min(round((start + length) * extent), extent)
        return first, max(1, last - first)

    left, width = span(x, w, frame.w)
    top, height = span(y, h, frame.h)
    return Rect(frame.x + left, frame.y + top, width, height)
