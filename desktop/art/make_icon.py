"""Draws the app's icon, desktop/icon.icns. Run on a Mac: uv run python desktop/art/make_icon.py"""

import subprocess
import sys
import tempfile
from pathlib import Path

from palette import MIDNIGHT, STAFF, copper
from PIL import Image, ImageDraw

OUT = Path(__file__).parents[1] / "icon.icns"
CANVAS = 1024
# Apple's grid: an 824-point rounded square in a 1024-point canvas.
TILE = 824
RADIUS = 185
# The row of the clef its curl circles, which sits on the staff's G line.
CURL_ROW = 15

CLEF = """
......##....
.....####...
.....#..##..
....##..##..
....##..##..
....##.##...
.....####...
....####....
...####.....
..###.#.....
.###..#.....
.##...#.....
##..######..
##.########.
##.##.#..##.
##.##.#...##
##..##.#..##
.##....#.##.
..########..
....####....
.......#....
..##...#....
.####..#....
.####.##....
..#####.....
""".strip().splitlines()

# The full clef turns to mush below 64 pixels, so small icons get their own drawing.
SMALL_CLEF = """
...##..
..#.##.
..#.##.
..###..
.###...
##.#...
#.####.
#.#.#.#
##..#.#
.#####.
....#..
.###...
""".strip().splitlines()


def draw_icon(size: int) -> Image.Image:
    small = size <= 32
    clef = SMALL_CLEF if small else CLEF
    cells = 16 if small else 30
    # Small icons fill more of the canvas, so that one cell is a whole number of pixels.
    cell = CANVAS / cells if small else TILE / cells
    origin = 0 if small else (CANVAS - TILE) / 2
    canvas = Image.new("RGB", (CANVAS, CANVAS), MIDNIGHT)
    draw = ImageDraw.Draw(canvas)

    def fill(column: int, row: int, colour: tuple[int, int, int], inset: float = 0) -> None:
        left, top = origin + column * cell, origin + row * cell
        draw.rectangle(
            (left + inset, top + inset, left + cell - 1 - inset, top + cell - 1 - inset), colour
        )

    left = (cells - len(clef[0])) // 2
    top = (cells - len(clef)) // 2
    marks = {
        (left + x, top + y)
        for y, line in enumerate(clef)
        for x, mark in enumerate(line)
        if mark == "#"
    }
    if not small:
        for line in range(-3, 2):
            row = top + CURL_ROW + line * 4
            for column in range(cells):
                near = any((column + x, row + y) in marks for x in (-1, 0, 1) for y in (-1, 0, 1))
                if not near:
                    fill(column, row, STAFF)
    for column, row in marks:
        colour = copper((row - top) / (len(clef) - 1), column, row)
        fill(column, row, colour, inset=0 if size < 256 else 1)

    mask = Image.new("L", (CANVAS * 2, CANVAS * 2))
    margin = CANVAS / 16 if small else (CANVAS - TILE) / 2
    radius = RADIUS * (CANVAS - 2 * margin) / TILE
    ImageDraw.Draw(mask).rounded_rectangle(
        (margin * 2, margin * 2, (CANVAS - margin) * 2 - 1, (CANVAS - margin) * 2 - 1),
        radius * 2,
        255,
    )
    canvas.putalpha(mask.resize((CANVAS, CANVAS), Image.Resampling.LANCZOS))
    return canvas.resize((size, size), Image.Resampling.BOX) if size < CANVAS else canvas


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        iconset = Path(folder) / "icon.iconset"
        iconset.mkdir()
        for points in (16, 32, 128, 256, 512):
            draw_icon(points).save(iconset / f"icon_{points}x{points}.png")
            draw_icon(points * 2).save(iconset / f"icon_{points}x{points}@2x.png")
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(OUT)], check=True)
    if len(sys.argv) > 1:
        draw_icon(CANVAS).save(sys.argv[1])


if __name__ == "__main__":
    main()
