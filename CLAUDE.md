# Sheet to MIDI

Web app: upload a PDF or images of printed sheet music, get back MIDI and MusicXML.
Open source under the MIT licence. The maintainer's private automation, the software factory
(markdjames/software-factory, Repo key `sheet-to-midi`, risk: low), also works here: each Jira
ticket in project SF becomes one PR.

## Pipeline

```
upload ──► input (PDF → page PNGs @300 DPI, images validated) ──► OMR engine ──► MusicXML ──► MIDI
(one PDF or image, or several images as the pages of one score)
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
  `POST /api/jobs/{id}/midi` remakes a finished job's MIDI from its joined `score.musicxml`
  with another tempo (20–300) or instrument (`INSTRUMENT_CHOICES`), writing the MIDI only
  (`to_midi(..., write_musicxml=False)`), so the MusicXML stays as recognised.
- **Page selection**: the optional `pages` form field (`1-3,5`) is parsed in the request
  (`parse_page_selection`, malformed or past `MAX_PAGES` is a 400) and checked against the
  rendered page count in the job (`select_pages`). Every page is still rendered, for the
  preview; only the selected ones reach the engine.
- **Several images**: `POST /api/jobs` takes the `file` field once per file. One file of any
  type works as it always has; several must all be PNG or JPEG (a PDF with anything is a 400,
  `PDF_ALONE`), at most `MAX_PAGES` of them and `MAX_UPLOAD_MB` together. `check_uploads` and
  `prepare_pages` take the list: each image is checked and prepared as a single image is, as
  page `page_name(n)` in the order sent, and a message about one says "File n of m: ...". The
  job's `filename` is the first file's, and `job.uploads` counts the files. Still one upload for
  the rate limit and one queue place. The page lists the chosen files, sorted by name with
  numbers as numbers (`static/files.js`, plain functions the tests run in Node), and uploads
  them with its Convert button.
- **Jobs** (`jobs.py`): `JobStore` keeps each job in `DATA_DIR/jobs/<id>/` (the upload as
  `upload`, or several as `upload`, `upload-2`, ... in order,
  `pages/`, `musicxml/`, `score.mid`, `score.musicxml` and `job.json`, replaced atomically);
  IDs are `secrets.token_urlsafe(16)` and anything else is a 404 before a path is built.
  `JobRunner` runs them on `MAX_CONCURRENT_JOBS` threads (default 1): `queued` → `processing`
  (stage `rendering`, `recognising`, `converting`) → `done` or `failed` with a user-readable
  `error`. The engine is made when a job needs it, so the app starts without Audiveris. On
  startup (the app's lifespan) jobs left queued or processing are failed as interrupted, which
  assumes one process per `DATA_DIR`.
- **Web**: FastAPI serves a JSON API (`POST /api/jobs`, `GET /api/jobs/{id}`,
  `GET /api/jobs/{id}/score.mid` and `/score.musicxml`) and the upload page at `/`: plain
  HTML, CSS and JavaScript in `static/` (no build step, nothing from a CDN), served from
  `/static/`, with `index.html`'s `{{max_upload_mb}}`-style placeholders filled from `Settings`.
  The page keeps the job ID in the URL hash (`#job=<id>`) and polls every 2 s.
  A finished job is previewed on the page: its MusicXML drawn with OpenSheetMusicDisplay, the
  original pages from `GET /api/jobs/{id}/pages/{n}.png`, and the MIDI played with Web Audio
  oscillators (parsed by @tonejs/midi). Both libraries are vendored in `static/vendor/` (see
  its README) and loaded only when a job is done. `input.check_upload`
  refuses what can be seen without rendering in the request (413 for size and pixels, 400 for
  the type, a damaged header, a password or too many pages), and `UploadLimit` (a
  small ASGI middleware) stops an oversized body while it is received, answering in the same
  JSON as every other error; a page that fails to render fails the job.
- **Look:** the page is styled after 90s music trackers, in the icon's colours
  (`desktop/art/palette.py`, `style.css`). While a job runs `Stage.dissolve` pixelates the job's
  own pages; it shows activity, not progress. A finished job opens on the Pattern, with Score
  City, the drawn score and the original pages as other views. Pattern, city and the
  oscilloscopes (an analyser per part) are drawn by `Stage.playback` from `Tracker.read(midi)`,
  at each position the player shows. The CSP blocks `style` attributes in markup, so set styles
  from script or `style.css`; `url(` is refused by a test, so pictures are `<img>`.
- **`/health`** is the Docker image's health check: 200 when the Audiveris launcher exists and
  is executable and a file can be created in `DATA_DIR/jobs`, else 503 with `failed` naming the
  checks. It runs every 30 s, so it must never start Audiveris (a JVM, maybe under emulation).
- **PDFium is not thread-safe**, even across documents, and PDFs are opened in request threads
  as well as job threads: every pypdfium2 call in `input.py` holds `_PDFIUM`.
- **Abuse limits:** `UploadGate` (app.py) turns an upload away before its body is read: `503`
  when `JobRunner`'s queue holds `MAX_QUEUED_JOBS`, and `429` with `Retry-After` once the client
  has made `RATE_LIMIT_PER_HOUR` uploads (`limits.RateLimiter`, in memory; the client is the
  peer address, or the last `X-Forwarded-For` entry only with `TRUST_PROXY`). The route
  reserves its queue place with `runner.reserve()`, so two uploads can't both take the last.
  Audiveris runs under `nice` with its heap capped through `_JAVA_OPTIONS`: the 5.9.0 Linux
  launcher passes `-Xmx8G` itself, which beats `JAVA_TOOL_OPTIONS`. Images over
  `MAX_IMAGE_PIXELS` and PDF pages over `MAX_PAGE_INCHES` are refused in the request.
- **Retention and privacy:** `JobStore.expire` deletes jobs finished more than
  `RETENTION_MINUTES` ago (run at startup and every `SWEEP_INTERVAL_S` from the lifespan),
  leaving an empty marker in `jobs/.expired/` so the job answers 410; `DELETE /api/jobs/{id}`
  deletes at once (204), or flags a running job (`deleting`, 202) so its runner deletes it at
  the end of the stage. A directory is renamed to `.deleting-<id>` before it is removed.
  `JobStore` takes a `clock` (and `create_app` passes one) so tests can move time on. Never
  log the uploaded filename or contents. Audiveris keeps a log of its own in
  `$XDG_CACHE_HOME`, which `AudiverisEngine` points into the job's `musicxml/cache/`. Text
  recognition needs `TESSDATA_PREFIX` set to the tessdata folder itself (the Docker image sets
  `/opt/tessdata`), holding data with Tesseract's legacy engine, which Audiveris 5.9 always uses.
  `SecurityHeaders` adds the CSP, `nosniff` and `no-store` on `/api/jobs`; a vendored script that needs anything beyond `'self'` breaks it.
- **Desktop app** (`desktop.py`, packaged by `desktop/`): the same app and page on a free port of
  127.0.0.1 in a pywebview window (the `desktop` extra; the browser without it). `LocalOnly`
  refuses every request without the per-launch token's cookie. `desktop_settings` sets looser
  limits, `lock` allows one copy per data folder, and quitting kills Audiveris
  (`AudiverisEngine.stop`) and deletes every job, from the window's `closing` event, because on a
  Mac Cmd-Q never returns from `webview.start()`. Starting deletes what a crash left. The window
  saves results through `POST /desktop/save/{id}/{kind}`, not pywebview's downloads, which can't
  replace a file. `desktop/build-mac.sh` puts the unmodified Audiveris.app and the OCR
  data in the bundle's Resources; the "Mac app" workflow runs it and then `--self-test` on the
  result. On a Mac Audiveris finds its log and settings folders by `$HOME`, so the engine points
  that into the job as well. Links out of the page need `target="_blank"`, or they replace the
  app in its window.
- **Licences and releases:** `desktop/collect_licenses.py` copies the licence of every Python
  package into the Mac app and fails the build if one has none (add its text to
  `desktop/licenses/`). Pushing a `v<version>` tag runs `release.yml`, which drafts a release
  from the "Mac app" workflow's build of the same commit, with Audiveris's source beside it.
- **Not yet handled:** shutdown drops queued jobs (the
  next start fails them as interrupted) but waits for a running one to finish.
  `create_app(settings, engine=...)` takes a `FakeEngine` in tests; use `TestClient` as a
  context manager so the lifespan runs.

## Layout

```
src/sheet_to_midi/
  app.py        FastAPI app factory (create_app) and routes
  config.py     Settings from environment variables
  input.py      upload → page PNGs (prepare_pages)
  omr/          OmrEngine protocol, AudiverisEngine, FakeEngine, make_engine
  midi.py       MusicXML files → one joined score → MIDI + score.musicxml (to_midi)
  jobs.py       JobStore (jobs on disk) and JobRunner (background worker threads)
  desktop.py    the desktop app: private local server, window, lock, self-test
  limits.py     RateLimiter and client_address for the upload gate
  static/       the page (index.html, style.css, app.js), files.js and tracker.js (plain functions
                tested in Node), stage.js (canvas and pattern drawing), art/ (drawn by desktop/art)
tests/          pytest; tests needing Audiveris are marked @pytest.mark.audiveris
Dockerfile                     linux/amd64 image (ubuntu:24.04, Audiveris, non-root, /data
                               volume, HEALTHCHECK on /health); tests/test_docker.py checks it
                               without Docker, since CI doesn't build it
desktop/                       the Mac app: PyInstaller recipe and build-mac.sh (needs a Mac);
                               dmg-settings.py lays out the disk image's window (dmgbuild)
desktop/licenses/              licence texts that packages leave out, and those of Python's own libraries
docs/                          the README's screenshots
desktop/art/                   draws icon.icns and dmg-background*.png, which are committed: run
                               make_icon.py (needs a Mac), make_dmg_background.py and
                               make_page_art.py after a change
scripts/install-audiveris.sh   pinned Audiveris install (unpacks the .deb; prints the binary path)
scripts/install-ocr-data.sh    pinned English OCR data (tesseract-ocr/tessdata, not Ubuntu's LSTM-only
                               package: Audiveris 5.9 needs the legacy engine); prints TESSDATA_PREFIX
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
