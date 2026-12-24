# Sheet to MIDI

Turn printed sheet music into MIDI. Give it a PDF, or an image of each page, and get back a MIDI
file, plus the MusicXML it was made from so you can fix recognition errors in a notation editor
such as MuseScore. Use it as a Mac app, or run it on your own server.

**Website:** [sheettomidi.markjamesweb.dev](https://sheettomidi.markjamesweb.dev/)

![A finished conversion, playing: the notes of each part scroll by row by row, as in a 90s music tracker](docs/pattern.png)

You can listen to the result and check it against the original pages, or watch it go by as Score
City:

![Score City: the notes as coloured towers along a road](docs/city.png)

## How it works

```
PDF / image → page images (pypdfium2) → Audiveris (optical music recognition) → MusicXML → MIDI (music21)
```

Recognition is best on clean, printed scores. Dense piano music, phone photos and handwriting
produce more errors.

## Mac app

For Apple silicon Macs with macOS 14 or later. Everything is inside, so there is nothing else to install, and your
files stay on your computer.

1. Download the `.dmg` from [Releases](https://github.com/markdjames/sheet-to-midi/releases).
2. Open it and drag Sheet to MIDI to Applications.
3. The app isn't signed with an Apple account, so macOS refuses to open it the first time. Go to
   System Settings → Privacy & Security, scroll down and choose Open Anyway.

Its limits are looser than the server's: 200 MB and 100 pages an upload, and no hourly
limit. Quitting the app deletes the files of every conversion, so save the results you want first
(an app left open deletes them after 7 days). Until then they are kept, with its log
(`app.log`), in
`~/Library/Application Support/Sheet to MIDI`.

To build it yourself, run `desktop/build-mac.sh` on an Apple silicon Mac with
[uv](https://docs.astral.sh/uv/).

To run the desktop version from source, `uv run python -m sheet_to_midi.desktop` (add
`--extra desktop` for a window of its own instead of your browser).

## Running from source

Needs [uv](https://docs.astral.sh/uv/) and Audiveris. On Linux x86_64 a script installs it from
its Ubuntu package:

```sh
export AUDIVERIS_BIN="$(scripts/install-audiveris.sh)"
```

On a Mac, use the copy inside the Sheet to MIDI app, or
[Audiveris's own download](https://github.com/Audiveris/audiveris/releases):

```sh
export AUDIVERIS_BIN="/Applications/Sheet to MIDI.app/Contents/Resources/Audiveris.app/Contents/MacOS/Audiveris"
```

On anything else, [run it with Docker](#run-with-docker). Then:

```sh
export TESSDATA_PREFIX="$(scripts/install-ocr-data.sh)"
uv sync
uv run uvicorn sheet_to_midi.app:app --reload
```

`TESSDATA_PREFIX` is optional: it gives Audiveris the English language data for the text on
the page, so the title, lyrics, chord names and tempo words such as "Moderately" reach the
MusicXML. Without it the notes are recognised and the text is left out. It has to be the
model from [tesseract-ocr/tessdata](https://github.com/tesseract-ocr/tessdata), which the script
downloads and checks: Ubuntu's `tesseract-ocr-eng` package is LSTM-only, and Audiveris 5.9 uses
Tesseract's legacy engine, so it finds that language but can't load it. Only English is
installed, so lyrics in other languages aren't recognised.

Then open http://localhost:8000/ to upload files in the browser: choose or drop one PDF, or
an image of each page, check their order in the list (images are sorted by name, `page 2`
before `page 10`, and can be moved up or down or removed), then Convert. From the command line:

```sh
curl -F file=@score.pdf -F tempo_bpm=90 http://localhost:8000/api/jobs   # → 202 {"id", "status"}
curl http://localhost:8000/api/jobs/<id>                                # poll until "done"
curl -OJ http://localhost:8000/api/jobs/<id>/score.mid                  # or score.musicxml
```

A score scanned or photographed a page at a time is sent as several images, by repeating
`file`; they are joined into one score in the order sent:

```sh
curl -F file=@page1.png -F file=@page2.png http://localhost:8000/api/jobs
```

They must all be PNG or JPEG (a PDF has to be sent on its own), at most `MAX_PAGES` of them and
`MAX_UPLOAD_MB` in all. A job of several images is one upload for the rate limit.

`tempo_bpm` and `instrument_program` (General MIDI 0–127) are optional, and so is `pages`
(for example `1-3,5`), which recognises only those pages of a PDF, or those of the images,
counted in the order sent. Once a job is done its MIDI
can be made again with another tempo or instrument, without recognising the music again; the
MusicXML is left as it is:

```sh
curl -H 'Content-Type: application/json' -d '{"tempo_bpm": 90, "instrument_program": 73}' \
  http://localhost:8000/api/jobs/<id>/midi    # null keeps the score's own
```

There `tempo_bpm` is 20–300 and `instrument_program` one of the instruments the page offers
(`INSTRUMENT_CHOICES` in `midi.py`); a key left out counts as null. A remake already running
for the job answers 429. The upload's own `tempo_bpm` and `instrument_program` change the MIDI
only: the MusicXML download keeps the score's own tempo and instruments. Jobs are kept under
`DATA_DIR` (see [Settings](#settings)).
Run one server process per `DATA_DIR`: on startup it fails any job a previous run left unfinished.

### What is kept, and for how long

A job's directory holds the upload (every file of it), its page images, the MusicXML, the MIDI and Audiveris's log.
It is deleted `RETENTION_MINUTES` after the job finishes (or fails): the app looks for expired
jobs at startup and every five minutes, so a job may outlast its retention by up to that much.
An expired job answers `410 Gone` with "This result has expired, please upload again." For
seven days it leaves an empty file named after its ID in `DATA_DIR/jobs/.expired/`, which is
what tells an expired job from one that never existed; nothing of the upload is in it.

`DELETE /api/jobs/<id>` deletes a job's files at once and answers `204`. A job that is still
being recognised isn't cancelled: it answers `202`, disappears from the API straight away, and
its files are deleted as soon as its current stage ends, which may take up to `OMR_TIMEOUT_S`
per page. A queued job is deleted at once and never runs. A deleted job answers `404`.

The app logs job IDs, upload sizes, page counts, durations and outcomes, never the uploaded
file's name or contents; a failed job's traceback and Audiveris's log tail are logged only at
DEBUG level. Audiveris's logs stay in the job's directory and are deleted with it: the one the
app captures, and the one Audiveris keeps in its cache folder, which the app points into the job
with `XDG_CACHE_HOME`.

Every response carries `X-Content-Type-Options: nosniff` and a Content-Security-Policy that
allows only the app's own files (FastAPI's `/docs` and `/redoc` are left without it, since they
load from a CDN), and everything under `/api/jobs` carries `Cache-Control: no-store`.

## Run with Docker

The image holds the app and Audiveris, and runs on any container host.

```sh
docker build --platform linux/amd64 -t sheet-to-midi .
docker run -d --name sheet-to-midi -p 8000:8000 -v sheet-to-midi-data:/data sheet-to-midi
```

Then open http://localhost:8000/. Settings are passed as environment variables
(`-e RETENTION_MINUTES=30`); see [Settings](#settings).

- **linux/amd64 only.** Audiveris is installed from its x86_64 Ubuntu package, so the build
  refuses any other platform rather than make an image that can't recognise anything. On Apple
  Silicon the image runs under emulation: turn on Docker Desktop's "Use Rosetta for
  x86_64/amd64 emulation" (Settings → General), or it falls back to QEMU, which is much
  slower.
- **Jobs are kept in the `/data` volume.** The app runs as user `app` (uid 10001), so a host
  directory mounted there must be writable by that uid (`chown 10001 <dir>`); a named volume,
  as above, needs nothing.
- **Text is read in English only.** The image carries Tesseract's English data, so titles,
  lyrics, chord names and tempo words reach the MusicXML, but lyrics in other languages
  aren't recognised.
- **Health check.** `GET /health` answers `200` when the Audiveris launcher exists and may be
  run and `DATA_DIR` is writable, and `503` naming the check that failed otherwise, so Docker
  marks the container unhealthy. It never starts Audiveris itself.
- **Hardware.** At least 2 GB of RAM, and 1–2 CPUs for each job recognised at once
  (`MAX_CONCURRENT_JOBS`). Audiveris takes 10–30 seconds a page, more under emulation; raise
  `AUDIVERIS_MAX_HEAP` with the memory for dense scores.

## Settings

Everything is set with environment variables. The defaults suit a small server running one
instance of the app. The Docker image sets `DATA_DIR` to `/data` and `AUDIVERIS_BIN` to its own
Audiveris.

| Variable | Default | What it does |
| --- | --- | --- |
| `PORT` | `8000` | The port the Docker image listens on. Running locally, `uvicorn --port` sets it instead. |
| `DATA_DIR` | `./data` | Where jobs are kept, one directory each. |
| `AUDIVERIS_BIN` | `Audiveris` on `PATH` | The Audiveris launcher. |
| `OMR_ENGINE` | `audiveris` | The recognition engine; Audiveris is the only one. |
| `OMR_TIMEOUT_S` | `300` | Seconds Audiveris may take per page before the job fails. |
| `AUDIVERIS_MAX_HEAP` | `1g` | Audiveris's Java heap cap, as `-Xmx` takes it (`768m`, `2g`). Passed in `_JAVA_OPTIONS`: the Linux launcher sets `-Xmx8G` itself, which overrides `JAVA_TOOL_OPTIONS`. |
| `AUDIVERIS_NICENESS` | `10` | How much to lower Audiveris's CPU priority with `nice` (0–19; 0 leaves it). Skipped where there is no `nice`. |
| `MAX_CONCURRENT_JOBS` | `1` | Jobs recognised at once. |
| `MAX_QUEUED_JOBS` | `10` | Jobs that may wait for a turn. When the queue is full, uploads get `503` "Busy, please try again in a few minutes". |
| `RATE_LIMIT_PER_HOUR` | `10` | Uploads one client may make in any hour; more get `429` with `Retry-After`. Counted in memory, so a restart forgets them. Uploads refused as too large or unreadable count too; ones refused with `429` or `503` don't. Each address counts on its own, so an IPv6 client with many addresses gets a limit for each. |
| `TRUST_PROXY` | `false` | Count uploads against the last address in `X-Forwarded-For` rather than the connection's. Set it only behind a proxy that adds that header, or anyone can choose their own address. |
| `MAX_UPLOAD_MB` | `20` | Largest upload, counting every file in it. A bigger body is refused as it arrives, before the rest is read. |
| `MAX_PAGES` | `20` | Most pages in a PDF, and most images in one upload. |
| `MAX_IMAGE_PIXELS` | `60000000` | Most pixels in an uploaded image (refused from its header, before decoding) or a rendered PDF page (rendered at a lower DPI to fit). Also Pillow's own `MAX_IMAGE_PIXELS`. |
| `MAX_PAGE_INCHES` | `50` | Longest side of a PDF page, in inches. |
| `RETENTION_MINUTES` | `60` | How long a finished job's files are kept before they are deleted. The upload page states it. |

`GET /api/config` returns this deployment's upload limits as JSON, and the upload page is
filled in with the same values.

## Tests

```sh
uv run pytest          # tests marked `audiveris` are skipped unless AUDIVERIS_BIN is set
uv run ruff check . && uv run ruff format --check .
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), and [SECURITY.md](SECURITY.md) for reporting a
vulnerability.

## Licences

Sheet to MIDI is released under the [MIT licence](LICENSE). The software it uses has its own:

Audiveris is AGPL-3.0. This app runs it, unmodified, as a separate program. If you host the
app publicly, link to the Audiveris source (https://github.com/Audiveris/audiveris).

The English OCR data the Docker image carries (`eng.traineddata`, downloaded by
`scripts/install-ocr-data.sh`) is Tesseract's model from
[tesseract-ocr/tessdata](https://github.com/tesseract-ocr/tessdata), Apache-2.0.

The Mac app also contains Python and the packages the app needs; their licences are in
`Contents/Resources/licenses` inside it. The page's vendored scripts are listed in
[static/vendor](src/sheet_to_midi/static/vendor/README.md).
