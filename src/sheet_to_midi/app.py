"""FastAPI application factory."""

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sheet_to_midi.config import Settings
from sheet_to_midi.input import FileTooLarge, InputError, check_upload, parse_page_selection
from sheet_to_midi.jobs import Busy, Job, JobRunner, JobStore, NotFinished, Status
from sheet_to_midi.midi import (
    INSTRUMENT_CHOICES,
    TEMPO_CHOICE_MAX_BPM,
    TEMPO_CHOICE_MIN_BPM,
    ConversionFailed,
    MidiOptions,
)
from sheet_to_midi.omr import OmrEngine, make_engine

STATIC_DIR = Path(__file__).parent / "static"
READ_CHUNK = 1024 * 1024
# Room for the multipart boundaries, headers and the three small option fields.
MULTIPART_OVERHEAD = 64 * 1024
DOWNLOAD_STEM_MAX = 80
MIDI_TYPE = "audio/midi"
MUSICXML_TYPE = "application/vnd.recordare.musicxml+xml"
PAGE_NUMBER = re.compile(r"[1-9][0-9]{0,3}")

NOT_FOUND = "There is no job with this ID."
NOT_READY = "This job hasn't finished yet."
NO_PAGE = "This job has no such page."
BUSY = "The MIDI is already being updated. Try again in a moment."
# The body of POST /api/jobs/{id}/midi is two numbers.
MIDI_OPTIONS_MAX_BYTES = 4096
MIDI_OPTION_NAMES = frozenset({"tempo_bpm", "instrument_program"})
MIDI_OPTIONS_SHAPE = (
    'Send a JSON object such as {"tempo_bpm": 90, "instrument_program": 0}; '
    "null keeps the score's own."
)
TEMPO_CHOICE = (
    f"Tempo must be a number of beats a minute from {TEMPO_CHOICE_MIN_BPM} "
    f"to {TEMPO_CHOICE_MAX_BPM}, or null to keep the score's own."
)
INSTRUMENT_CHOICE = (
    "Instrument must be one of the General MIDI programs "
    + ", ".join(str(program) for program in sorted(INSTRUMENT_CHOICES))
    + ", or null to keep the score's own."
)


def create_app(settings: Settings | None = None, engine: OmrEngine | None = None) -> FastAPI:
    """The app. `engine` replaces the one `settings` names, for tests (FakeEngine, say)."""
    settings = settings or Settings.from_env()
    store = JobStore(settings.data_dir / "jobs")
    runner = JobRunner(
        store, settings, lambda: engine if engine is not None else make_engine(settings)
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        store.fail_interrupted()
        yield
        runner.shutdown()

    app = FastAPI(title="Sheet to MIDI", lifespan=lifespan)
    app.add_middleware(
        UploadLimit,
        path="/api/jobs",
        max_bytes=settings.max_upload_bytes + MULTIPART_OVERHEAD,
        message=_too_large(settings),
    )
    app.state.settings = settings
    app.state.jobs = store
    page = index_page(settings)

    # Registered before the mount, so the template is never served with its placeholders.
    @app.get("/", response_class=HTMLResponse)
    @app.get("/static/index.html", response_class=HTMLResponse, include_in_schema=False)
    def index() -> HTMLResponse:
        return HTMLResponse(page)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/health")
    def health() -> dict[str, object]:
        return {"status": "ok", "audiveris": settings.audiveris_bin is not None}

    @app.post("/api/jobs", status_code=202)
    def create_job(
        file: Annotated[UploadFile, File()],
        tempo_bpm: Annotated[str | None, Form()] = None,
        instrument_program: Annotated[str | None, Form()] = None,
        pages: Annotated[str | None, Form()] = None,
    ) -> dict[str, str]:
        options = _options(tempo_bpm, instrument_program)
        try:
            selected_pages = parse_page_selection(pages, settings.max_pages)
        except InputError as error:
            raise HTTPException(400, str(error)) from error
        data = _read_capped(file, settings)
        try:
            check_upload(data, settings)
        except FileTooLarge as error:
            raise HTTPException(413, str(error)) from error
        except InputError as error:
            raise HTTPException(400, str(error)) from error
        job = store.create(data, file.filename or "", options, selected_pages)
        runner.submit(job.id)
        return {"id": job.id, "status": job.status}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, object]:
        return _describe(_job(store, job_id))

    @app.post("/api/jobs/{job_id}/midi")
    async def remake_midi(job_id: str, request: Request) -> dict[str, object]:
        """Make a finished job's MIDI again with another tempo or instrument, from its MusicXML."""
        _job(store, job_id)
        body = _json_body(await _read_small(request, MIDI_OPTIONS_MAX_BYTES))
        options = _midi_choice(body)
        try:
            job = await run_in_threadpool(store.remake_midi, job_id, options)
        except KeyError:
            raise HTTPException(404, NOT_FOUND) from None
        except NotFinished:
            raise HTTPException(409, NOT_READY) from None
        except Busy:
            raise HTTPException(429, BUSY, headers={"Retry-After": "2"}) from None
        except ConversionFailed as error:
            raise HTTPException(422, str(error)) from error
        return _describe(job)

    @app.get("/api/jobs/{job_id}/pages/{number}.png")
    def page_image(job_id: str, number: str) -> FileResponse:
        """A page of the upload as it was rendered for recognition, numbered from 1."""
        job = _job(store, job_id)
        if not PAGE_NUMBER.fullmatch(number) or not job.pages or int(number) > job.pages:
            raise HTTPException(404, NO_PAGE)
        path = store.page(job.id, int(number))
        if not path.is_file():
            raise HTTPException(404, NO_PAGE)
        return FileResponse(path, media_type="image/png")

    @app.get("/api/jobs/{job_id}/score.mid")
    def download_midi(job_id: str) -> FileResponse:
        job = _finished(store, job_id)
        return _download(store.midi(job.id), MIDI_TYPE, job.filename, ".mid")

    @app.get("/api/jobs/{job_id}/score.musicxml")
    def download_musicxml(job_id: str) -> FileResponse:
        job = _finished(store, job_id)
        return _download(store.musicxml(job.id), MUSICXML_TYPE, job.filename, ".musicxml")

    return app


def index_page(settings: Settings) -> str:
    """The upload page, with this deployment's limits filled in."""
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for name, value in {
        "max_upload_mb": settings.max_upload_mb,
        "max_upload_bytes": settings.max_upload_bytes,
        "max_pages": settings.max_pages,
    }.items():
        page = page.replace("{{" + name + "}}", str(value))
    return page


class UploadLimit:
    """Refuse a POST to `path` whose body passes `max_bytes`, while it is being received.

    Starlette parses (and spools to disk) the whole multipart body before the route runs, so
    the route's own check alone would still take in a body of any size. A declared length over
    the limit is refused before any of it is read; a body that passes it mid-stream fails the
    parse with an HTTPException, which FastAPI answers as JSON like every other error.
    """

    def __init__(self, app: ASGIApp, path: str, max_bytes: int, message: str) -> None:
        self.app = app
        self.path = path
        self.max_bytes = max_bytes
        self.message = message

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return
        length = Headers(scope=scope).get("content-length")
        if length is not None and length.isdigit() and int(length) > self.max_bytes:
            await JSONResponse({"detail": self.message}, status_code=413)(scope, receive, send)
            return
        received = 0

        async def limited() -> Message:
            nonlocal received
            event = await receive()
            if event["type"] == "http.request":
                received += len(event.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(413, self.message)
            return event

        await self.app(scope, limited, send)


def download_name(uploaded: str, suffix: str, *, ascii_only: bool = True) -> str:
    """A safe download name from the uploaded file's: its stem, or "score".

    With `ascii_only` the stem keeps only plain letters, digits, spaces and `._-`, so it can sit
    in a quoted header value as it is. Without it, letters and digits of any script are kept too.
    """
    # Browsers may send a full path, with either kind of separator.
    name = PureWindowsPath(PurePosixPath(uploaded).name).name
    stem = name.rsplit(".", 1)[0] if "." in name.lstrip(".") else name
    allowed = r"[^A-Za-z0-9 ._-]+" if ascii_only else r"[^\w ._-]+"
    stem = re.sub(allowed, "-", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .-_")[:DOWNLOAD_STEM_MAX].strip(" .-_")
    return f"{stem or 'score'}{suffix}"


def _download(path: Path, media_type: str, uploaded: str, suffix: str) -> FileResponse:
    """The file as an attachment named after the upload: plain ASCII in `filename`, and the
    name with its own letters ("Für Elise") percent-encoded in `filename*` when they differ."""
    plain = download_name(uploaded, suffix)
    disposition = f'attachment; filename="{plain}"'
    full = download_name(uploaded, suffix, ascii_only=False)
    if full != plain:
        disposition += f"; filename*=UTF-8''{quote(full, safe='')}"
    # The MIDI is made again when its options change, so a cached copy may be out of date.
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Content-Disposition": disposition, "Cache-Control": "no-cache"},
    )


def _describe(job: Job) -> dict[str, object]:
    downloads = None
    if job.status == Status.DONE:
        downloads = {
            "midi": f"/api/jobs/{job.id}/score.mid",
            "musicxml": f"/api/jobs/{job.id}/score.musicxml",
        }
    return {
        "id": job.id,
        "status": job.status,
        "stage": job.stage,
        "error": job.error,
        "pages": job.pages,
        "selected_pages": job.selected_pages,
        "score_tempo_bpm": job.score_tempo_bpm,
        "options": {"tempo_bpm": job.tempo_bpm, "instrument_program": job.instrument_program},
        "downloads": downloads,
    }


async def _read_small(request: Request, limit: int) -> bytes:
    """The request body, refused with 413 once it passes `limit` bytes."""
    length = request.headers.get("content-length")
    if length is not None and length.isdigit() and int(length) > limit:
        raise HTTPException(413, MIDI_OPTIONS_SHAPE)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413, MIDI_OPTIONS_SHAPE)
    return bytes(data)


def _json_body(data: bytes) -> object:
    try:
        return json.loads(data)
    except ValueError:
        raise HTTPException(400, MIDI_OPTIONS_SHAPE) from None


def _midi_choice(body: object) -> MidiOptions:
    """The options POST /api/jobs/{id}/midi asks for, held to what the result page offers."""
    if not isinstance(body, dict) or not set(body) <= MIDI_OPTION_NAMES:
        raise HTTPException(400, MIDI_OPTIONS_SHAPE)
    bpm = body.get("tempo_bpm")
    if bpm is not None and (
        isinstance(bpm, bool)
        or not isinstance(bpm, int | float)
        or not TEMPO_CHOICE_MIN_BPM <= bpm <= TEMPO_CHOICE_MAX_BPM
    ):
        raise HTTPException(400, TEMPO_CHOICE)
    program = body.get("instrument_program")
    if program is not None and (
        isinstance(program, bool)
        or not isinstance(program, int)
        or program not in INSTRUMENT_CHOICES
    ):
        raise HTTPException(400, INSTRUMENT_CHOICE)
    return MidiOptions(
        tempo_bpm=float(bpm) if bpm is not None else None, instrument_program=program
    )


def _options(tempo_bpm: str | None, instrument_program: str | None) -> MidiOptions:
    bpm = program = None
    if tempo_bpm is not None and tempo_bpm.strip():
        try:
            bpm = float(tempo_bpm)
            MidiOptions(tempo_bpm=bpm)
        except ValueError:
            raise HTTPException(400, "Tempo must be a number of beats a minute above 0.") from None
    if instrument_program is not None and instrument_program.strip():
        try:
            program = int(instrument_program)
            MidiOptions(instrument_program=program)
        except ValueError:
            raise HTTPException(
                400, "Instrument must be a General MIDI program from 0 to 127."
            ) from None
    return MidiOptions(tempo_bpm=bpm, instrument_program=program)


def _read_capped(file: UploadFile, settings: Settings) -> bytes:
    """The upload, refusing it with 413 as soon as it passes the size limit."""
    limit = settings.max_upload_bytes
    chunks: list[bytes] = []
    size = 0
    while chunk := file.file.read(READ_CHUNK):
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, _too_large(settings))
        chunks.append(chunk)
    return b"".join(chunks)


def _too_large(settings: Settings) -> str:
    return f"This file is too large; the limit is {settings.max_upload_mb} MB."


def _job(store: JobStore, job_id: str) -> Job:
    try:
        return store.get(job_id)
    except KeyError:
        raise HTTPException(404, NOT_FOUND) from None


def _finished(store: JobStore, job_id: str) -> Job:
    job = _job(store, job_id)
    if job.status != Status.DONE:
        raise HTTPException(409, NOT_READY)
    return job


app = create_app()
