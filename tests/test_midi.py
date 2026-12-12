from pathlib import Path

import pytest
from music21 import (
    bar,
    converter,
    instrument,
    layout,
    metadata,
    meter,
    midi,
    note,
    repeat,
    stream,
    tempo,
)

from sheet_to_midi.midi import (
    DEFAULT_TEMPO_BPM,
    MERGED_MUSICXML,
    ConversionFailed,
    MidiOptions,
    score_tempo_bpm,
    to_midi,
)

FIXTURES = Path(__file__).parent / "fixtures"
SCALE_XML = FIXTURES / "c-major-scale.musicxml"
SCALE = ["C4", "D4", "E4", "F4", "G4", "A4", "B4", "C5"]


def pitches(path: Path) -> list[str]:
    score = converter.parse(path, forceSource=True)
    return [n.nameWithOctave for n in score.flatten().notes]


def midi_events(path: Path) -> list[midi.MidiEvent]:
    mf = midi.MidiFile()
    mf.open(str(path))
    mf.read()
    mf.close()
    return [event for track in mf.tracks for event in track.events]


def tempos_bpm(path: Path) -> list[float]:
    """The tempo of every set-tempo event, in quarter notes a minute."""
    events = [e for e in midi_events(path) if e.type == midi.MetaEvents.SET_TEMPO]
    return [round(60_000_000 / int.from_bytes(e.data, "big"), 3) for e in events]


def programs(path: Path) -> list[int]:
    return [e.data for e in midi_events(path) if e.type == midi.ChannelVoiceMessages.PROGRAM_CHANGE]


def write_score(path: Path, *parts: list[str], bpm: float | None = None) -> Path:
    """A one-measure-per-four-notes score with a part per list of pitches."""
    score = stream.Score()
    for index, part_pitches in enumerate(parts):
        part = stream.Part()
        part.partName = f"Part {index + 1}"
        part.insert(0, instrument.Violin() if index else instrument.Flute())
        part.append(meter.TimeSignature("4/4"))
        if bpm is not None and index == 0:
            part.append(tempo.MetronomeMark(number=bpm))
        for name in part_pitches:
            part.append(note.Note(name, quarterLength=1))
        score.insert(0, part)
    score.write("musicxml", fp=path)
    return path


def test_round_trips_the_scale(tmp_path):
    out = to_midi([SCALE_XML], tmp_path / "out.mid", MidiOptions())
    assert out == tmp_path / "out.mid"
    assert pitches(out) == SCALE


def test_writes_the_merged_musicxml_next_to_the_midi(tmp_path):
    to_midi([SCALE_XML, SCALE_XML], tmp_path / "job" / "out.mid")
    merged = tmp_path / "job" / MERGED_MUSICXML
    assert pitches(merged) == SCALE + SCALE


def test_joining_two_copies_gives_sixteen_notes_in_order(tmp_path):
    out = to_midi([SCALE_XML, SCALE_XML], tmp_path / "out.mid")
    assert pitches(out) == SCALE + SCALE


def test_joined_measures_are_numbered_through(tmp_path):
    to_midi([SCALE_XML, SCALE_XML], tmp_path / "out.mid")
    score = converter.parse(tmp_path / MERGED_MUSICXML, forceSource=True)
    numbers = [m.number for m in score.parts[0].getElementsByClass(stream.Measure)]
    assert numbers == [1, 2, 3, 4]


def test_order_of_inputs_is_kept(tmp_path):
    first = write_score(tmp_path / "a.musicxml", ["G4", "G4", "G4", "G4"])
    out = to_midi([first, SCALE_XML], tmp_path / "out.mid")
    assert pitches(out) == ["G4"] * 4 + SCALE


def test_parts_are_matched_by_position_and_padded_with_rests(tmp_path):
    two = write_score(tmp_path / "two.musicxml", ["C5"] * 4, ["C3"] * 4)
    one = write_score(tmp_path / "one.musicxml", ["D5"] * 4)
    to_midi([two, one, two], tmp_path / "out.mid")
    score = converter.parse(tmp_path / MERGED_MUSICXML, forceSource=True)
    upper, lower = score.parts
    assert [n.nameWithOctave for n in upper.flatten().notes] == ["C5"] * 4 + ["D5"] * 4 + ["C5"] * 4
    lower_flat = lower.flatten()
    assert [(n.offset, n.nameWithOctave) for n in lower_flat.notes] == [
        (float(i), "C3") for i in range(4)
    ] + [(float(i), "C3") for i in range(8, 12)]
    rests = lower_flat.getElementsByClass(note.Rest)
    assert sum(r.quarterLength for r in rests if 4 <= r.offset < 8) == 4
    assert len(lower.getElementsByClass(stream.Measure)) == 3


def test_tempo_defaults_to_the_scores_own(tmp_path):
    source = write_score(tmp_path / "a.musicxml", SCALE[:4], bpm=72)
    assert tempos_bpm(to_midi([source], tmp_path / "out.mid")) == [72]


def test_tempo_defaults_to_100_without_a_mark(tmp_path):
    assert tempos_bpm(to_midi([SCALE_XML], tmp_path / "out.mid")) == [DEFAULT_TEMPO_BPM]


def test_tempo_override_replaces_the_scores_tempo(tmp_path):
    source = write_score(tmp_path / "a.musicxml", SCALE[:4], bpm=72)
    out = to_midi([source], tmp_path / "out.mid", MidiOptions(tempo_bpm=150))
    assert tempos_bpm(out) == [150]


def test_instrument_override_sets_the_program_change(tmp_path):
    two = write_score(tmp_path / "two.musicxml", ["C5"] * 4, ["C3"] * 4)
    out = to_midi([two], tmp_path / "out.mid", MidiOptions(instrument_program=40))
    assert programs(out) and set(programs(out)) == {40}


def test_each_part_keeps_its_own_instrument_by_default(tmp_path):
    two = write_score(tmp_path / "two.musicxml", ["C5"] * 4, ["C3"] * 4)
    out = to_midi([two], tmp_path / "out.mid")
    assert set(programs(out)) == {instrument.Flute().midiProgram, instrument.Violin().midiProgram}


def test_a_part_without_an_instrument_plays_piano(tmp_path):
    assert set(programs(to_midi([SCALE_XML], tmp_path / "out.mid"))) == {0}


@pytest.mark.parametrize(
    "options",
    [
        {"tempo_bpm": 0},
        {"tempo_bpm": -5},
        {"tempo_bpm": float("inf")},
        {"tempo_bpm": float("nan")},
        {"tempo_bpm": True},
        {"tempo_bpm": "fast"},
        {"instrument_program": -1},
        {"instrument_program": 128},
        {"instrument_program": True},
    ],
)
def test_options_out_of_range_are_rejected(options):
    with pytest.raises(ValueError):
        MidiOptions(**options)


def test_unparseable_musicxml_fails_with_a_user_message(tmp_path):
    bad = tmp_path / "bad.musicxml"
    bad.write_text("<score-partwise><part")
    with pytest.raises(ConversionFailed) as caught:
        to_midi([bad], tmp_path / "out.mid")
    assert "couldn't be read" in str(caught.value)
    assert not (tmp_path / "out.mid").exists()


def test_musicxml_without_notes_fails(tmp_path):
    empty = write_score(tmp_path / "empty.musicxml", [])
    with pytest.raises(ConversionFailed, match="No notes"):
        to_midi([empty], tmp_path / "out.mid")


def test_no_inputs_fails(tmp_path):
    with pytest.raises(ConversionFailed, match="No notes"):
        to_midi([], tmp_path / "out.mid")


def test_reads_compressed_mxl(tmp_path):
    mxl = tmp_path / "page-001.mxl"
    converter.parse(SCALE_XML).write("mxl", fp=mxl)
    assert pitches(to_midi([mxl], tmp_path / "out.mid")) == SCALE


def midi_notes(path: Path) -> list[tuple[float, str]]:
    """(offset, pitch) of every note in a MIDI file, across all its tracks."""
    score = converter.parse(path, forceSource=True)
    return sorted(
        (float(n.getOffsetInHierarchy(score)), n.nameWithOctave) for n in score.recurse().notes
    )


def test_padding_keeps_the_parts_aligned_in_the_midi(tmp_path):
    two = write_score(tmp_path / "two.musicxml", ["C5"] * 4, ["C3"] * 4)
    one = write_score(tmp_path / "one.musicxml", ["D5"] * 4)
    out = to_midi([two, one, two], tmp_path / "out.mid")
    notes = midi_notes(out)
    assert [o for o, p in notes if p == "C3"] == [0, 1, 2, 3, 8, 9, 10, 11]
    assert [o for o, p in notes if p == "D5"] == [4, 5, 6, 7]


def test_a_part_that_first_appears_on_a_later_page_rests_before_it(tmp_path):
    one = write_score(tmp_path / "one.musicxml", ["D5"] * 4)
    two = write_score(tmp_path / "two.musicxml", ["C5"] * 4, ["C3"] * 4)
    out = to_midi([one, two], tmp_path / "out.mid")
    assert [o for o, p in midi_notes(out) if p == "C3"] == [4, 5, 6, 7]
    score = converter.parse(tmp_path / MERGED_MUSICXML, forceSource=True)
    lower = score.parts[1]
    assert lower.partName == "Part 2"
    assert lower.getInstrument().midiProgram == instrument.Violin().midiProgram


def write_piano(path: Path) -> Path:
    """One piano: a grand staff of two PartStaffs braced by a StaffGroup."""
    score = stream.Score()
    staves = []
    for pitch in ("C5", "C3"):
        staff = stream.PartStaff()
        staff.insert(0, instrument.Piano())
        for _ in range(4):
            staff.append(note.Note(pitch, quarterLength=1))
        score.insert(0, staff)
        staves.append(staff)
    score.insert(0, layout.StaffGroup(staves, name="Piano", symbol="brace"))
    score.write("musicxml", fp=path)
    return path


def test_a_grand_staff_stays_one_instrument(tmp_path):
    piano = write_piano(tmp_path / "piano.musicxml")
    to_midi([piano, piano], tmp_path / "out.mid")
    merged = (tmp_path / MERGED_MUSICXML).read_text()
    assert merged.count("<score-part ") == 1
    assert "<staves>2</staves>" in merged
    score = converter.parse(tmp_path / MERGED_MUSICXML, forceSource=True)
    assert [n.nameWithOctave for n in score.parts[1].flatten().notes] == ["C3"] * 8


def test_measure_numbers_start_where_the_first_page_does(tmp_path):
    source = converter.parse(SCALE_XML)
    for measure in source.parts[0].getElementsByClass(stream.Measure):
        measure.number -= 1
    pickup = tmp_path / "pickup.musicxml"
    source.write("musicxml", fp=pickup)
    to_midi([pickup, pickup], tmp_path / "out.mid")
    score = converter.parse(tmp_path / MERGED_MUSICXML, forceSource=True)
    numbers = [m.number for m in score.parts[0].getElementsByClass(stream.Measure)]
    assert numbers == [0, 1, 2, 3]


def test_the_first_pages_title_and_composer_are_kept(tmp_path):
    source = converter.parse(SCALE_XML)
    source.metadata = metadata.Metadata(title="Scale", composer="Anon")
    titled = tmp_path / "titled.musicxml"
    source.write("musicxml", fp=titled)
    to_midi([titled, SCALE_XML], tmp_path / "out.mid")
    merged = converter.parse(tmp_path / MERGED_MUSICXML, forceSource=True)
    assert merged.metadata.bestTitle == "Scale"
    assert merged.metadata.composer == "Anon"


def test_tempo_override_on_the_fixture(tmp_path):
    out = to_midi([SCALE_XML], tmp_path / "out.mid", MidiOptions(tempo_bpm=90))
    assert tempos_bpm(out) == [90]
    assert pitches(out) == SCALE


def test_instrument_override_on_the_fixture(tmp_path):
    out = to_midi([SCALE_XML], tmp_path / "out.mid", MidiOptions(instrument_program=73))
    assert set(programs(out)) == {73}


def test_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch):
    real_write = stream.Score.write

    def write(self, fmt=None, fp=None, **kwargs):
        if fmt == "midi":
            Path(fp).write_bytes(b"partial")
            raise OSError("disk full")
        return real_write(self, fmt, fp=fp, **kwargs)

    monkeypatch.setattr(stream.Score, "write", write)
    with pytest.raises(ConversionFailed, match="couldn't be written"):
        to_midi([SCALE_XML], tmp_path / "out.mid")
    assert list(tmp_path.iterdir()) == []


def test_a_score_with_no_parts_fails_with_a_user_message(tmp_path):
    no_parts = tmp_path / "no-parts.musicxml"
    no_parts.write_text(
        '<?xml version="1.0"?><score-partwise version="4.0"><part-list/></score-partwise>'
    )
    with pytest.raises(ConversionFailed, match="No notes"):
        to_midi([no_parts], tmp_path / "out.mid")


def test_an_error_while_joining_fails_with_a_user_message(tmp_path, monkeypatch):
    import sheet_to_midi.midi as midi_module

    def broken(*_args, **_kwargs):
        raise IndexError("unexpected structure")

    monkeypatch.setattr(midi_module, "_apply_tempo", broken)
    with pytest.raises(ConversionFailed, match="couldn't be read") as caught:
        to_midi([SCALE_XML], tmp_path / "out.mid")
    assert isinstance(caught.value.__cause__, IndexError)


def note_channels(path: Path) -> dict[int, set[int]]:
    """For each track, the MIDI channels its notes are played on."""
    mf = midi.MidiFile()
    mf.open(str(path))
    mf.read()
    mf.close()
    return {
        i: {e.channel for e in track.events if e.type == midi.ChannelVoiceMessages.NOTE_ON}
        for i, track in enumerate(mf.tracks)
    }


@pytest.mark.parametrize("program", range(128))
def test_every_program_override_is_pitched(tmp_path, program):
    out = to_midi([SCALE_XML], tmp_path / "out.mid", MidiOptions(instrument_program=program))
    assert set(programs(out)) == {program}
    channels = set().union(*note_channels(out).values())
    assert channels and 10 not in channels
    assert pitches(out) == SCALE


def test_parts_from_different_pages_get_their_own_channels(tmp_path):
    violin = write_score(tmp_path / "one.musicxml", ["D5"] * 4)
    piano = write_piano(tmp_path / "piano.musicxml")
    out = to_midi([violin, piano], tmp_path / "out.mid")
    channels = [c for c in note_channels(out).values() if c]
    assert len(channels) == 2
    assert all(len(c) == 1 for c in channels)
    assert channels[0] != channels[1]


def test_measure_numbers_follow_the_longest_part_on_a_page(tmp_path):
    long_lower = write_score(tmp_path / "a.musicxml", ["C5"] * 4, ["C3"] * 8)
    to_midi([long_lower, SCALE_XML], tmp_path / "out.mid")
    score = converter.parse(tmp_path / MERGED_MUSICXML, forceSource=True)
    upper = [m.number for m in score.parts[0].getElementsByClass(stream.Measure)]
    lower = [m.number for m in score.parts[1].getElementsByClass(stream.Measure)]
    # The scale on page 2 starts after both of page 1's lower measures, not at 2.
    assert lower == [1, 2, 3, 4]
    assert upper[-2:] == [3, 4]


def test_the_joined_musicxml_can_be_left_unwritten(tmp_path):
    out = to_midi([SCALE_XML], tmp_path / "out.mid", write_musicxml=False)
    assert out.is_file()
    assert not (tmp_path / MERGED_MUSICXML).exists()


def test_a_joined_score_can_be_made_into_midi_again(tmp_path):
    to_midi([SCALE_XML], tmp_path / "first" / "out.mid")
    joined = tmp_path / "first" / MERGED_MUSICXML
    out = to_midi(
        [joined],
        tmp_path / "again.mid",
        MidiOptions(tempo_bpm=140, instrument_program=19),
        write_musicxml=False,
    )
    assert pitches(out) == SCALE
    assert tempos_bpm(out) == [140]
    assert set(programs(out)) == {19}


def test_score_tempo_is_the_first_mark(tmp_path):
    assert score_tempo_bpm(write_score(tmp_path / "s.musicxml", ["C4"], bpm=72)) == 72


def test_score_tempo_is_none_without_a_mark_or_a_score(tmp_path):
    assert score_tempo_bpm(SCALE_XML) is None
    broken = tmp_path / "broken.musicxml"
    broken.write_text("not music")
    assert score_tempo_bpm(broken) is None


def test_options_change_the_midi_but_not_the_joined_musicxml(tmp_path):
    source = write_score(tmp_path / "s.musicxml", ["C4", "D4"], bpm=72)
    to_midi([source], tmp_path / "out.mid", MidiOptions(tempo_bpm=150, instrument_program=56))
    joined = tmp_path / MERGED_MUSICXML
    assert score_tempo_bpm(joined) == 72
    instruments = (
        converter.parse(joined, forceSource=True)
        .recurse()
        .getElementsByClass(instrument.Instrument)
    )
    assert {found.midiProgram for found in instruments} == {73}
    assert tempos_bpm(tmp_path / "out.mid") == [150]


def test_the_joined_musicxml_carries_the_default_tempo_when_the_score_has_none(tmp_path):
    to_midi([SCALE_XML], tmp_path / "out.mid", MidiOptions(tempo_bpm=60))
    assert score_tempo_bpm(tmp_path / MERGED_MUSICXML) == DEFAULT_TEMPO_BPM


def write_repeats(
    path: Path,
    names: list[str],
    *,
    start: int | None = None,
    end: int | None = None,
    expression: repeat.RepeatExpression | None = None,
) -> Path:
    """One note a measure, with a start repeat, end repeat or repeat expression at measure n."""
    part = stream.Part()
    for number, name in enumerate(names, start=1):
        measure = stream.Measure(number=number)
        if number == 1:
            measure.append(meter.TimeSignature("1/4"))
        measure.append(note.Note(name, quarterLength=1))
        if number == start:
            measure.leftBarline = bar.Repeat(direction="start")
        if number == end:
            measure.rightBarline = bar.Repeat(direction="end")
        if expression is not None and number == len(names):
            measure.append(expression)
        part.append(measure)
    stream.Score([part]).write("musicxml", fp=path)
    return path


def repeats_in(path: Path) -> list[str]:
    score = converter.parse(path, forceSource=True)
    return [b.direction for b in score.recurse().getElementsByClass(bar.Repeat)]


def test_a_repeat_is_played_twice(tmp_path):
    page = write_repeats(tmp_path / "page.musicxml", ["C4", "D4", "E4", "F4"], start=2, end=3)
    out = to_midi([page], tmp_path / "out.mid")
    assert [p for _, p in midi_notes(out)] == ["C4", "D4", "E4", "D4", "E4", "F4"]


def test_a_repeat_split_across_pages_is_played_twice(tmp_path):
    one = write_repeats(tmp_path / "one.musicxml", ["C4", "D4"], start=2)
    two = write_repeats(tmp_path / "two.musicxml", ["E4", "F4"], end=1)
    out = to_midi([one, two], tmp_path / "out.mid")
    assert [p for _, p in midi_notes(out)] == ["C4", "D4", "E4", "D4", "E4", "F4"]


def test_a_start_repeat_without_its_end_plays_straight_through(tmp_path):
    page = write_repeats(tmp_path / "page.musicxml", ["C4", "D4", "E4", "F4"], start=2)
    out = to_midi([page], tmp_path / "out.mid")
    assert [p for _, p in midi_notes(out)] == ["C4", "D4", "E4", "F4"]
    assert repeats_in(tmp_path / MERGED_MUSICXML) == ["start"]


def test_a_dal_segno_without_a_segno_plays_straight_through(tmp_path):
    page = write_repeats(
        tmp_path / "page.musicxml", ["C4", "D4", "E4", "F4"], expression=repeat.DalSegno()
    )
    out = to_midi([page], tmp_path / "out.mid")
    assert [p for _, p in midi_notes(out)] == ["C4", "D4", "E4", "F4"]


def write_overfull(path: Path, *, time_signature: bool) -> Path:
    """A measure read as five beats, in a voice that the next measure, with voices of its own,
    doesn't have."""
    part = stream.Part()
    first = stream.Measure(number=1)
    if time_signature:
        first.append(meter.TimeSignature("4/4"))
    top = stream.Voice(id="1")
    top.append(note.Note("C5", quarterLength=1))
    lower = stream.Voice(id="2")
    for name, length in [("C3", 1), ("D3", 1), ("E3", 1), ("F3", 2)]:
        lower.append(note.Note(name, quarterLength=length))
    first.insert(0, top)
    first.insert(0, lower)
    second = stream.Measure(number=2)
    for voice_id, name in [("1", "A4"), ("3", "A2")]:
        voice = stream.Voice(id=voice_id)
        voice.append(note.Note(name, quarterLength=4))
        second.insert(0, voice)
    part.append([first, second])
    stream.Score([part]).write("musicxml", fp=path, makeNotation=False)
    return path


def all_pitches(path: Path) -> list[str]:
    score = converter.parse(path, forceSource=True).stripTies()
    return sorted(p.nameWithOctave for n in score.recurse().notes for p in n.pitches)


@pytest.mark.parametrize("time_signature", [True, False])
def test_a_measure_longer_than_its_time_signature_still_converts(tmp_path, time_signature):
    page = write_overfull(tmp_path / "page.musicxml", time_signature=time_signature)
    out = to_midi([page], tmp_path / "out.mid")
    expected = sorted(["C5", "C3", "D3", "E3", "F3", "A4", "A2"])
    assert all_pitches(out) == expected
    assert all_pitches(tmp_path / MERGED_MUSICXML) == expected
