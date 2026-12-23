"use strict";

// What the pattern and the score city draw, worked out from a parsed MIDI file. Plain
// functions, so stage.js uses them in the page and the tests run them in Node.
(() => {
  const DRUMS = 9;
  const COLOURS = 6;
  const NAMES = ["C-", "C#", "D-", "D#", "E-", "F-", "F#", "G-", "G#", "A-", "A#", "B-"];
  const ROWS_PER_QUARTER = [4, 6, 8, 12];
  // How many of the notes have to start on a row before a finer grid is tried.
  const ON_GRID = 0.95;
  const MAX_CELL_NOTES = 3;

  const noteName = (midi) => NAMES[midi % 12] + (Math.floor(midi / 12) - 1);

  function rowsPerQuarter(starts, ppq) {
    const fit = (rows) => {
      const size = ppq / rows;
      const on = starts.filter((tick) => {
        const off = tick % size;
        return Math.min(off, size - off) <= size / 8;
      });
      return on.length / Math.max(starts.length, 1);
    };
    const enough = ROWS_PER_QUARTER.find((rows) => fit(rows) >= ON_GRID);
    return enough || ROWS_PER_QUARTER.reduce((best, rows) => (fit(rows) > fit(best) ? rows : best));
  }

  // Rows from one highlighted beat to the next: a dotted quarter in 6/8, 9/8 and 12/8.
  function rowsPerBeat(signature, perQuarter) {
    const [beats, unit] = signature || [4, 4];
    const compound = unit === 8 && beats > 3 && beats % 3 === 0;
    return Math.max(1, Math.round((perQuarter * 4 * (compound ? 3 : 1)) / unit));
  }

  function partNames(names) {
    return names.map((name, index) => {
      if (!name) return `Part ${index + 1}`;
      if (names.filter((other) => other === name).length === 1) return name;
      return `${name} ${names.slice(0, index + 1).filter((other) => other === name).length}`;
    });
  }

  // The colour of a note, 0 for the highest pitch in the piece to 5 for the lowest.
  function colour(midi, low, high) {
    return high === low ? 2 : Math.round(((high - midi) / (high - low)) * (COLOURS - 1));
  }

  // The music in `midi` (from @tonejs/midi), without the drums, which the player can't play.
  function read(midi) {
    const tracks = midi.tracks.filter((track) => track.channel !== DRUMS && track.notes.length);
    const notes = tracks
      .flatMap((track, part) =>
        track.notes.map((note) => ({
          part,
          midi: note.midi,
          time: note.time,
          duration: note.duration,
          velocity: note.velocity,
          ticks: note.ticks,
          durationTicks: note.durationTicks,
        })),
      )
      .sort((a, b) => a.time - b.time);
    const { ppq, timeSignatures } = midi.header;
    const perQuarter = rowsPerQuarter(notes.map((note) => note.ticks), ppq);
    const ends = (end) => notes.reduce((last, note) => Math.max(last, end(note)), 0);
    return {
      parts: partNames(tracks.map((track) => track.name.trim())),
      notes,
      duration: ends((note) => note.time + note.duration),
      ticks: ends((note) => note.ticks + note.durationTicks),
      ticksPerQuarter: ppq,
      ticksPerRow: ppq / perQuarter,
      rowsPerBeat: rowsPerBeat(timeSignatures[0] && timeSignatures[0].timeSignature, perQuarter),
      low: notes.reduce((low, note) => Math.min(low, note.midi), 127),
      high: notes.reduce((high, note) => Math.max(high, note.midi), 0),
      ticksAt: (seconds) => midi.header.secondsToTicks(seconds),
    };
  }

  // The pattern's rows, each with a cell for every part: the notes that start there, or
  // whether one is still sounding.
  function pattern(music) {
    const count = Math.max(1, Math.ceil(music.ticks / music.ticksPerRow));
    const rows = Array.from({ length: count }, () =>
      music.parts.map(() => ({ notes: [], more: 0, held: false })),
    );
    for (const note of music.notes) {
      const first = Math.min(count - 1, Math.round(note.ticks / music.ticksPerRow));
      const end = Math.round((note.ticks + note.durationTicks) / music.ticksPerRow);
      const cell = rows[first][note.part];
      if (cell.notes.length < MAX_CELL_NOTES) {
        cell.notes.push({
          name: noteName(note.midi),
          colour: colour(note.midi, music.low, music.high),
        });
      } else cell.more += 1;
      for (let row = first + 1; row < Math.min(end, count); row += 1) rows[row][note.part].held = true;
    }
    return rows;
  }

  const api = { read, pattern, noteName, rowsPerQuarter, rowsPerBeat, partNames, colour };
  if (typeof module === "object" && module.exports) module.exports = api;
  else globalThis.Tracker = api;
})();
