"""Regenerate the test score fixtures in tests/fixtures/.

Each fixture is a MusicXML file with known notes and a 300 DPI PNG engraving of it, so
tests can run real recognition and compare against the source. Rendering needs extra
packages that the app doesn't, so run it with:

    uv run --with verovio --with cairosvg --with music21 python scripts/make-fixtures.py
"""

from pathlib import Path

import cairosvg
import music21
import verovio

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def c_major_scale() -> music21.stream.Score:
    part = music21.stream.Part()
    part.append(music21.meter.TimeSignature("4/4"))
    for name in ["C4", "D4", "E4", "F4", "G4", "A4", "B4", "C5"]:
        part.append(music21.note.Note(name, quarterLength=1))
    score = music21.stream.Score()
    score.append(part)
    return score


def render_png(musicxml: Path, png: Path) -> None:
    tk = verovio.toolkit()
    tk.setOptions(
        {
            "scale": 100,
            "pageWidth": 2100,
            "pageHeight": 800,
            "adjustPageHeight": True,
            "header": "none",
            "footer": "none",
        }
    )
    tk.loadFile(str(musicxml))
    cairosvg.svg2png(
        bytestring=tk.renderToSVG(1).encode(),
        write_to=str(png),
        output_width=2480,
        background_color="white",
    )


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    xml = FIXTURES / "c-major-scale.musicxml"
    c_major_scale().write("musicxml", xml)
    render_png(xml, FIXTURES / "c-major-scale.png")


if __name__ == "__main__":
    main()
