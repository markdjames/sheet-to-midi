# Sheet to MIDI

Web app: upload a PDF or image of printed sheet music, get back MIDI and MusicXML.
This repo is built by the software factory (markdjames/software-factory, Repo key
`sheet-to-midi`, risk: low): each Jira ticket in project SF becomes one PR.

## Pipeline

```
upload ──► input (PDF → page PNGs @300 DPI, images validated) ──► OMR engine ──► MusicXML ──► MIDI
```

- **Input**: pypdfium2 (PDFium) renders PDF pages. Not PyMuPDF, which is AGPL and would be
  imported in-process. Images (PNG, JPEG) are checked and normalised.
- **OMR engine**: an `OmrEngine` interface (`omr/`), chosen by `OMR_ENGINE` (default
  `audiveris`) through `make_engine`. Audiveris is the default implementation, run as a
  subprocess (`Audiveris -batch -transcribe -export -output <dir> <page>...`, with a timeout of
  `OMR_TIMEOUT_S` per page). Never modify or vendor Audiveris (AGPL); only call the binary.
  Audiveris treats each input image as its own book and writes `<page>.mxl` per page (or
  `<page>.mvt<N>.mxl` for several movements), and nothing for a blank page. So
  `recognise(pages, workdir)` returns a **list** of MusicXML files in page order, one Audiveris
  run for all pages; merging them into one piece is the MIDI step's job. `FakeEngine` keeps
  the same contract for unit tests.
- **MIDI**: `to_midi(musicxml, out, options)` (`midi.py`) joins the per-page MusicXML files in
  order into one score with music21, matching parts by position (a page with fewer parts rests
  in the missing ones), and writes the MIDI plus the joined `score.musicxml` beside it.
  `MidiOptions` can override the tempo (default: the score's own, else 100 bpm) and set one
  General MIDI program for every part (default: each part's own, else piano). Unreadable input
  or a score with no notes raises `ConversionFailed`, whose message is safe to show the user.
- **Web**: FastAPI serves a JSON API and a static page. Jobs run in the background, with their
  files under `DATA_DIR`.

## Layout

```
src/sheet_to_midi/
  app.py        FastAPI app factory (create_app) and routes
  config.py     Settings from environment variables
  input.py      upload → page PNGs (prepare_pages)
  omr/          OmrEngine protocol, AudiverisEngine, FakeEngine, make_engine
  midi.py       MusicXML files → one joined score → MIDI + score.musicxml (to_midi)
tests/          pytest; tests needing Audiveris are marked @pytest.mark.audiveris
scripts/install-audiveris.sh   pinned Audiveris install (unpacks the .deb; prints the binary path)
scripts/make-fixtures.py       regenerates tests/fixtures (MusicXML with known notes + 300 DPI PNG)
tests/fixtures/c-major-scale.* one-part C major scale; Audiveris reads the PNG back as C4..C5
```

New modules go in `src/sheet_to_midi/` (for example `input.py`, `omr/`, `midi.py`, `jobs.py`,
`static/`).

## Conventions

- Python 3.12, uv for dependencies (`uv add <pkg>`; commit `uv.lock`).
- All configuration through environment variables read in `config.py`, with safe defaults, so
  the app stays deployable to any container host. Never hard-code paths or secrets.
- Keep the core (input, OMR, MIDI) free of web code, so it can be tested without HTTP.
- Tests: unit tests use a fake `OmrEngine`; only a few integration tests run real Audiveris
  (mark them `audiveris`). Keep test fixtures small and generated or public domain.
- Before opening a PR: `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest`.
- CI (`.github/workflows/ci.yml`, job `ci`) installs Audiveris and sets `AUDIVERIS_BIN`, so
  `audiveris` tests run there. Don't change `.github/`: the factory gate won't auto-merge it.
- Audiveris takes ~10–30 s per page and a lot of CPU and memory; never run it in the request
  thread.
