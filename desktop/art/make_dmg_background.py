"""Draws the disk image's window background, desktop/dmg-background.png and @2x.png: an engraved
score breaking down into pixels. Run: uv run python desktop/art/make_dmg_background.py

score.png is bars 3 to 5 of Bach's Prelude in C, BWV 846, engraved with OpenSheetMusicDisplay."""

import random
from pathlib import Path

from palette import COPPER, INK, MIDNIGHT, PAPER, copper, threshold
from PIL import Image, ImageDraw

HERE = Path(__file__).parent
OUT = HERE.parent
SCALE = 2
# Points; dmg-settings.py gives the window and the icons the same places.
WINDOW = (680, 440)
APP_ICON = (170, 290)
APPLICATIONS_ICON = (510, 290)
SCORE_AT = (30, 26)
BLOCK = 32
GROUND_CELL = 8
ARROW = """
......#...
......##..
......###.
##########
##########
......###.
......##..
......#...
""".strip().splitlines()


def smooth(value: float, start: float, end: float) -> float:
    place = min(max((value - start) / (end - start), 0.0), 1.0)
    return place * place * (3 - 2 * place)


def draw_background() -> Image.Image:
    width, height = WINDOW[0] * SCALE, WINDOW[1] * SCALE
    image = Image.new("RGB", (width, height), PAPER)
    draw = ImageDraw.Draw(image)
    rng = random.Random(846)

    def square(x: int, y: int, size: int, colour: tuple[int, int, int], gap: int = 0) -> None:
        draw.rectangle((x, y, x + size - 1 - gap, y + size - 1 - gap), colour)

    for y in range(0, height, GROUND_CELL):
        for x in range(0, width, GROUND_CELL):
            night = smooth(x / width + 0.12 * (0.5 - y / height), 0.42, 0.62)
            if night > threshold(x // GROUND_CELL, y // GROUND_CELL):
                square(x, y, GROUND_CELL, MIDNIGHT)

    ink = Image.new("L", (width, height), 0)
    score = Image.open(HERE / "score.png").convert("L").point(lambda value: 255 - value)
    ink.paste(score, (SCORE_AT[0] * SCALE, SCORE_AT[1] * SCALE))
    bottom = SCORE_AT[1] * SCALE + score.height

    def dissolve(x: int, y: int, size: int) -> None:
        """Draw this square of the score as one pixel, or as four smaller squares."""
        coarse = smooth(x / width, 0.26, 1.0)
        wanted = BLOCK * coarse * rng.uniform(0.5, 1.3)
        if size > 4 and size > wanted:
            half = size // 2
            for left, top in ((x, y), (x + half, y), (x, y + half), (x + half, y + half)):
                dissolve(left, top, half)
            return
        box = (x, y, x + size, y + size)
        if size == 4 and wanted < 2:
            image.paste(INK, box, ink.crop(box))
            return
        coverage = ink.crop(box).resize((1, 1), Image.Resampling.BOX).getpixel((0, 0)) / 255
        if coverage < 0.24 - 0.12 * coarse:
            return
        lit = smooth(x / width, 0.27, 0.48) > threshold(x // size, y // size)
        colour = copper(y / bottom, x // size, y // size) if lit else INK
        square(x, y, size, colour, gap=1 if size > 4 else 0)
        # Some of the largest pixels shake loose and fall.
        if size >= 8 and rng.random() < 0.3 * coarse:
            fall = y + rng.randrange(2, 7) * BLOCK // 2
            if fall < (APPLICATIONS_ICON[1] - 74) * SCALE:
                square(x, fall, 8, colour, gap=1)

    for y in range(0, bottom, BLOCK):
        for x in range(0, width, BLOCK):
            dissolve(x, y, BLOCK)

    cell = 8
    left = (APP_ICON[0] + APPLICATIONS_ICON[0]) * SCALE // 2 - len(ARROW[0]) * cell // 2
    top = APP_ICON[1] * SCALE - len(ARROW) * cell // 2
    left, top = left // cell * cell, top // cell * cell
    marks = {(x, y) for y, line in enumerate(ARROW) for x, mark in enumerate(line) if mark == "#"}
    for x, y in {(x + i, y + j) for x, y in marks for i in (-1, 0, 1) for j in (-1, 0, 1)}:
        square(left + x * cell, top + y * cell, cell, MIDNIGHT)
    for x, y in marks:
        square(left + x * cell, top + y * cell, cell, COPPER[min(x // 3, 3)], gap=1)

    # Finder writes icon names in black over a background picture, in dark mode too.
    middle, name = APPLICATIONS_ICON[0] * SCALE, (APPLICATIONS_ICON[1] + 83) * SCALE
    draw.rectangle((middle - 96, name - 24, middle + 95, name + 23), PAPER)
    for x in (middle - 96, middle + 88):
        for y in (name - 24, name + 16):
            square(x, y, 8, MIDNIGHT)
    return image


def main() -> None:
    image = draw_background()
    image.save(OUT / "dmg-background@2x.png", dpi=(144, 144), optimize=True)
    image.resize(WINDOW, Image.Resampling.BOX).save(
        OUT / "dmg-background.png", dpi=(72, 72), optimize=True
    )


if __name__ == "__main__":
    main()
