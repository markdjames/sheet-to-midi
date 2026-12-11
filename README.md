# Sheet to MIDI

A web app that transcribes sheet music into MIDI. Upload a PDF or an image of a printed score
and download a MIDI file, plus the MusicXML it was made from so you can fix recognition errors
in a notation editor such as MuseScore.

Status: early development. The pipeline is being built ticket by ticket; see CLAUDE.md.

## How it works

```
PDF / image → page images (pypdfium2) → Audiveris (optical music recognition) → MusicXML → MIDI (music21)
```

Recognition is best on clean, printed scores. Dense piano music, phone photos and handwriting
produce more errors.

## Running locally

Needs [uv](https://docs.astral.sh/uv/) and Linux x86_64 (Audiveris is installed from its Ubuntu
package; on other systems use the Docker image once it exists).

```sh
export AUDIVERIS_BIN="$(scripts/install-audiveris.sh)"
uv sync
uv run uvicorn sheet_to_midi.app:app --reload
```

Then open http://localhost:8000/ to upload a file in the browser. From the command line:

```sh
curl -F file=@score.pdf -F tempo_bpm=90 http://localhost:8000/api/jobs   # → 202 {"id", "status"}
curl http://localhost:8000/api/jobs/<id>                                # poll until "done"
curl -OJ http://localhost:8000/api/jobs/<id>/score.mid                  # or score.musicxml
```

`tempo_bpm` and `instrument_program` (General MIDI 0–127) are optional. Jobs are kept under
`DATA_DIR` (default `./data`); `MAX_CONCURRENT_JOBS` (default 1) sets how many run at once.
Run one server process per `DATA_DIR`: on startup it fails any job a previous run left unfinished.
Job directories are kept until you delete them; nothing cleans them up yet.

## Tests

```sh
uv run pytest          # tests marked `audiveris` are skipped unless AUDIVERIS_BIN is set
uv run ruff check . && uv run ruff format --check .
```

## Licences

Audiveris is AGPL-3.0. This app runs it, unmodified, as a separate program. If you host the
app publicly, link to the Audiveris source (https://github.com/Audiveris/audiveris).
