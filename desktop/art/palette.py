"""The colours and dithering shared by the icon and the disk image's background."""

MIDNIGHT = (23, 19, 61)
INDIGO = (52, 46, 122)
STAFF = (78, 71, 160)
PAPER = (244, 238, 222)
INK = (30, 25, 56)

# Top to bottom, like the copper bars of an Amiga demo.
COPPER = [
    (255, 232, 110),
    (255, 178, 74),
    (255, 107, 107),
    (255, 79, 163),
    (176, 107, 255),
    (92, 225, 230),
]

_BAYER = [
    [0, 8, 2, 10],
    [12, 4, 14, 6],
    [3, 11, 1, 9],
    [15, 7, 13, 5],
]


def threshold(column: int, row: int) -> float:
    """The ordered-dither threshold of a cell, from 0 to 1."""
    return (_BAYER[row % 4][column % 4] + 0.5) / 16


def copper(position: float, column: int, row: int) -> tuple[int, int, int]:
    """The copper colour at `position` (0 at the top, 1 at the bottom), dithered between
    neighbours so only the palette's own colours are used."""
    place = min(max(position, 0.0), 1.0) * (len(COPPER) - 1)
    index = int(place)
    if index + 1 < len(COPPER) and place - index > threshold(column, row):
        index += 1
    return COPPER[index]
