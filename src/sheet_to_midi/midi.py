"""MusicXML to MIDI: join recognised pages into one score and write it as MIDI and MusicXML."""

import copy
import math
from dataclasses import dataclass
from pathlib import Path

from music21 import bar, converter, instrument, layout, note, repeat, stream, tempo

MERGED_MUSICXML = "score.musicxml"
DEFAULT_TEMPO_BPM = 100

# What the result page offers for changing the MIDI after recognition.
TEMPO_CHOICE_MIN_BPM = 20
TEMPO_CHOICE_MAX_BPM = 300
# General MIDI programs, counted from 0.
INSTRUMENT_CHOICES = {
    0: "Piano",
    48: "Strings",
    73: "Flute",
    71: "Clarinet",
    56: "Trumpet",
    24: "Guitar",
    19: "Organ",
    52: "Choir aahs",
}

UNREADABLE = "The recognised music couldn't be read. Try a clearer scan of a printed score."
NO_NOTES = "No notes were found in this file. Try a clearer scan of a printed score."
WRITE_FAILED = "The MIDI file couldn't be written from this score. Try another file."


class ConversionFailed(RuntimeError):
    """MusicXML couldn't be turned into MIDI. `str()` is safe to show the user."""


@dataclass(frozen=True)
class MidiOptions:
    """How to play the score back. Every option defaults to what the score itself says.

    tempo_bpm: quarter notes a minute, replacing every tempo mark in the score. Unset keeps
        the score's own tempo marks, or plays at DEFAULT_TEMPO_BPM if it has none.
    instrument_program: General MIDI program (0-127) for every part. Unset keeps each part's
        own instrument, or piano if it has none.
    """

    tempo_bpm: float | None = None
    instrument_program: int | None = None

    def __post_init__(self) -> None:
        bpm = self.tempo_bpm
        if bpm is not None and (
            isinstance(bpm, bool)
            or not isinstance(bpm, int | float)
            or not (math.isfinite(bpm) and bpm > 0)
        ):
            raise ValueError(f"tempo_bpm must be above 0, not {self.tempo_bpm}")
        program = self.instrument_program
        if program is not None and (
            isinstance(program, bool) or not isinstance(program, int) or not 0 <= program <= 127
        ):
            raise ValueError(
                f"instrument_program must be from 0 to 127, not {self.instrument_program}"
            )


def to_midi(
    musicxml: list[Path],
    out: Path,
    options: MidiOptions | None = None,
    *,
    write_musicxml: bool = True,
) -> Path:
    """Join MusicXML files, in order, into one score and write it to `out` as MIDI.

    Parts are matched by position across files; a file with fewer parts leaves the missing
    ones resting for its length. Unless `write_musicxml` is False, the joined score is also
    written next to `out` as `score.musicxml`, with its own tempo and instruments: `options`
    change the MIDI alone. Raises ConversionFailed if a file can't be
    parsed or there are no notes.
    """
    options = options or MidiOptions()
    if not musicxml:
        raise ConversionFailed(NO_NOTES)
    pages = [page for path in musicxml for page in _parse(path)]
    try:
        score = _join(pages)
        if not any(True for _ in score.recurse().notes):
            raise ConversionFailed(NO_NOTES)
        # The score's own tempo, or the default, is written into the MusicXML; the options
        # change only the MIDI, so the MusicXML stays as recognised and can be played again
        # with other options.
        _apply_tempo(score, None)
    except ConversionFailed:
        raise
    except Exception as error:
        raise ConversionFailed(UNREADABLE) from error

    out.parent.mkdir(parents=True, exist_ok=True)
    merged = out.parent / MERGED_MUSICXML if write_musicxml else None
    if merged is not None:
        try:
            _write_musicxml(score, merged)
        except Exception as error:
            merged.unlink(missing_ok=True)
            raise ConversionFailed(WRITE_FAILED) from error
    try:
        if options.tempo_bpm is not None:
            _apply_tempo(score, options.tempo_bpm)
        _apply_instruments(score, options.instrument_program)
    except Exception as error:
        if merged is not None:
            merged.unlink(missing_ok=True)
        raise ConversionFailed(UNREADABLE) from error
    try:
        _write_midi(score, out)
    except Exception as error:
        if merged is not None:
            merged.unlink(missing_ok=True)
        out.unlink(missing_ok=True)
        raise ConversionFailed(WRITE_FAILED) from error
    return out


def score_tempo_bpm(musicxml: Path) -> float | None:
    """The tempo a score starts at, in quarter notes a minute, or None if it has no mark."""
    try:
        score = converter.parse(musicxml, forceSource=True)
        marks = sorted(
            score.recurse().getElementsByClass(tempo.MetronomeMark),
            key=lambda mark: mark.getOffsetInHierarchy(score),
        )
        for mark in marks:
            bpm = mark.getQuarterBPM()
            if bpm is not None and math.isfinite(bpm) and bpm > 0:
                return float(bpm)
    except Exception:
        return None
    return None


def _parse(path: Path) -> list[stream.Score]:
    """The scores in one file: usually one, or several if it holds an opus."""
    try:
        parsed = converter.parse(path, forceSource=True)
    except Exception as error:
        raise ConversionFailed(UNREADABLE) from error
    if isinstance(parsed, stream.Opus):
        return list(parsed.scores)
    if isinstance(parsed, stream.Score):
        return [parsed]
    raise ConversionFailed(UNREADABLE)


def _join(pages: list[stream.Score]) -> stream.Score:
    pages = [page for page in pages if page.parts]
    if not pages:
        raise ConversionFailed(NO_NOTES)
    part_count = max(len(page.parts) for page in pages)
    joined = stream.Score()
    if pages[0].metadata is not None:
        joined.metadata = copy.deepcopy(pages[0].metadata)
    parts = [_new_part(pages, index) for index in range(part_count)]
    for part in parts:
        joined.insert(0, part)
    _add_staff_groups(joined, pages, parts)

    offset = 0.0
    first_measure = pages[0].parts[0].getElementsByClass(stream.Measure).first()
    measure_number = first_measure.number if first_measure is not None else 1
    for page in pages:
        page_parts = list(page.parts)
        length = max(part.highestTime for part in page_parts)
        template = page_parts[0].getElementsByClass(stream.Measure)
        counts = [len(template)]
        for index, part in enumerate(parts):
            if index < len(page_parts):
                counts.append(_append_part(part, page_parts[index], offset, measure_number))
            else:
                _append_rests(part, template, length, offset, measure_number)
        offset += length
        measure_number += max(counts)

    for index, part in enumerate(parts):
        if part.getInstrument(returnDefault=False) is None:
            part.insert(0, instrument.Piano())
        if not part.partName:
            part.partName = _first_name(pages, index)
    return joined


def _new_part(pages: list[stream.Score], index: int) -> stream.Part:
    """A PartStaff where the first page with this part has one, so grand staves stay joined."""
    for page in pages:
        page_parts = list(page.parts)
        if index < len(page_parts):
            if isinstance(page_parts[index], stream.PartStaff):
                return stream.PartStaff()
            return stream.Part()
    return stream.Part()


def _add_staff_groups(
    joined: stream.Score, pages: list[stream.Score], parts: list[stream.Part]
) -> None:
    """Brace the joined parts as the pages brace theirs (a piano's two staves, say)."""
    taken: set[int] = set()
    for page in pages:
        page_parts = list(page.parts)
        for group in page.getElementsByClass(layout.StaffGroup):
            indices = [i for i, part in enumerate(page_parts) if any(s is part for s in group)]
            if not indices or taken.intersection(indices):
                continue
            taken.update(indices)
            joined.insert(
                0,
                layout.StaffGroup(
                    [parts[i] for i in indices],
                    name=group.name,
                    abbreviation=group.abbreviation,
                    symbol=group.symbol,
                    barTogether=group.barTogether,
                ),
            )


def _append_part(part: stream.Part, page_part: stream.Part, offset: float, number: int) -> int:
    """Append a page's part at `offset`, numbering from `number`; return how many measures."""
    page_part = copy.deepcopy(page_part)
    if part.getInstrument(returnDefault=False) is None:
        found = page_part.getInstrument(returnDefault=False)
        if found is not None:
            # Channels were chosen per page; let music21 choose them again for the whole score.
            found.midiChannel = None
            part.insert(0, found)
    measures = list(page_part.getElementsByClass(stream.Measure))
    for count, measure in enumerate(measures):
        measure.number = number + count
        part.insert(offset + measure.offset, measure)
    for spanner in page_part.spannerBundle:
        part.insert(offset, spanner)
    return len(measures)


def _append_rests(
    part: stream.Part,
    template: stream.iterator.StreamIterator,
    length: float,
    offset: float,
    number: int,
) -> None:
    """Rest through a page that has no part here, measure for measure where it can."""
    measures = list(template)
    if not measures:
        measures_spec = [(0.0, length)]
    else:
        measures_spec = [(m.offset, m.highestTime) for m in measures]
    for measure_offset, duration in measures_spec:
        measure = stream.Measure(number=number)
        number += 1
        if duration > 0:
            measure.append(note.Rest(quarterLength=duration))
        part.insert(offset + measure_offset, measure)


def _first_name(pages: list[stream.Score], index: int) -> str | None:
    for page in pages:
        page_parts = list(page.parts)
        if index < len(page_parts) and page_parts[index].partName:
            return page_parts[index].partName
    return None


def _apply_tempo(score: stream.Score, tempo_bpm: float | None) -> None:
    """Replace every metronome mark with `tempo_bpm`, or make sure the score starts with one."""
    marks = list(score.recurse().getElementsByClass(tempo.MetronomeMark))
    if tempo_bpm is None:
        if any(mark.getOffsetInHierarchy(score) == 0 for mark in marks):
            return
        tempo_bpm = DEFAULT_TEMPO_BPM
    else:
        for mark in marks:
            mark.activeSite.remove(mark)
    first_measure = score.parts[0].getElementsByClass(stream.Measure).first()
    target = first_measure if first_measure is not None else score.parts[0]
    target.insert(0, tempo.MetronomeMark(number=tempo_bpm))


def _apply_instruments(score: stream.Score, program: int | None) -> None:
    if program is None:
        return
    for part in score.parts:
        for found in list(part.recurse().getElementsByClass(instrument.Instrument)):
            found.activeSite.remove(found)
        part.insert(0, _pitched(program))


def _write_musicxml(score: stream.Score, out: Path) -> None:
    """Write `score` as MusicXML, without music21's notation clean-up if that fails.

    The clean-up pads voices with rests to the bar line and ties what overflows into the same
    voice of the next measure, and it crashes when a measure is longer than its time signature
    and that voice isn't in the next measure. Recognised music is already notated, so the
    clean-up isn't needed.
    """
    try:
        score.write("musicxml", fp=out)
    except Exception:
        score.write("musicxml", fp=out, makeNotation=False)


def _write_midi(score: stream.Score, out: Path) -> None:
    """Write `score` as MIDI, playing it straight through if its repeats can't be expanded.

    music21 expands repeats before writing MIDI and gives up on any it can't resolve, such as
    a start repeat or a D.S. whose other half is on a page that wasn't uploaded or recognised.
    """
    try:
        score.write("midi", fp=out)
    except repeat.ExpanderException:
        _remove_repeats(score)
        score.write("midi", fp=out)


def _remove_repeats(score: stream.Score) -> None:
    for measure in list(score.recurse().getElementsByClass(stream.Measure)):
        if isinstance(measure.leftBarline, bar.Repeat):
            measure.leftBarline = bar.Barline(measure.leftBarline.type)
        if isinstance(measure.rightBarline, bar.Repeat):
            measure.rightBarline = bar.Barline(measure.rightBarline.type)
    for expression in list(score.recurse().getElementsByClass(repeat.RepeatExpression)):
        expression.activeSite.remove(expression)


def _pitched(program: int) -> instrument.Instrument:
    """The General MIDI instrument `program`, always pitched.

    music21 maps a few programs (113 Agogo, 115 Woodblock, 116 Taiko, 117 Melodic Tom) to
    unpitched percussion, which it then plays on the drum channel.
    """
    chosen = instrument.Instrument(instrument.instrumentFromMidiProgram(program).instrumentName)
    chosen.midiProgram = program
    return chosen
