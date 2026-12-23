"""Draws the page's own art, in src/sheet_to_midi/static/art. Run after a change:
uv run python desktop/art/make_page_art.py"""

from pathlib import Path

from make_icon import draw_icon
from palette import INK, copper
from PIL import Image, ImageDraw

HERE = Path(__file__).parent
OUT = HERE.parents[1] / "src" / "sheet_to_midi" / "static" / "art"
CELL = 6

LETTERS = {
    "S": ".#####|##....|##....|.####.|....##|....##|#####.",
    "H": "##..##|##..##|##..##|######|##..##|##..##|##..##",
    "E": "######|##....|##....|#####.|##....|##....|######",
    "T": "######|..##..|..##..|..##..|..##..|..##..|..##..",
    "O": ".####.|##..##|##..##|##..##|##..##|##..##|.####.",
    "M": "##...##|###.###|#######|##.#.##|##...##|##...##|##...##",
    "I": "##|##|##|##|##|##|##",
    "D": "#####.|##..##|##..##|##..##|##..##|##..##|#####.",
    " ": "...|...|...|...|...|...|...",
}


def draw_wordmark() -> Image.Image:
    rows = [
        ".".join(LETTERS[letter].split("|")[row] for letter in "SHEET TO MIDI") for row in range(7)
    ]
    image = Image.new("RGBA", (len(rows[0]) * CELL, len(rows) * CELL))
    draw = ImageDraw.Draw(image)
    for y, row in enumerate(rows):
        for x, mark in enumerate(row):
            if mark == "#":
                left, top = x * CELL, y * CELL
                draw.rectangle((left, top, left + CELL - 2, top + CELL - 2), copper(y / 6, 3, 3))
    return image


def main() -> None:
    OUT.mkdir(exist_ok=True)
    draw_wordmark().save(OUT / "wordmark.png", optimize=True)
    draw_icon(64).save(OUT / "icon.png", optimize=True)
    score = Image.open(HERE / "score.png").convert("L")
    ink = Image.new("RGBA", score.size, INK)
    ink.putalpha(score.point(lambda value: 255 - value))
    ink.save(OUT / "score.png", optimize=True)


if __name__ == "__main__":
    main()
