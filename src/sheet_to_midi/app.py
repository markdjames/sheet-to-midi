"""FastAPI application factory."""

import asyncio
import json
import logging
import re
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, NoReturn
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sheet_to_midi.config import Settings
from sheet_to_midi.input import (
    FileTooLarge,
    InputError,
    check_file_count,
    check_uploads,
    parse_page_selection,
)
from sheet_to_midi.jobs import Busy, Job, JobRunner, JobStore, NotFinished, Status
from sheet_to_midi.limits import RateLimiter, client_address
from sheet_to_midi.midi import (
    INSTRUMENT_CHOICES,
    TEMPO_CHOICE_MAX_BPM,
    TEMPO_CHOICE_MIN_BPM,
    ConversionFailed,
    MidiOptions,
)
from sheet_to_midi.omr import OmrEngine, make_engine

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
READ_CHUNK = 1024 * 1024
# Room for the multipart boundaries, headers and the three small option fields, and for the
# boundary and headers of each file part, of which there may be one per page.
MULTIPART_OVERHEAD = 64 * 1024
FILE_PART_OVERHEAD = 1024
DOWNLOAD_STEM_MAX = 80
MIDI_TYPE = "audio/midi"
MUSICXML_TYPE = "application/vnd.recordare.musicxml+xml"
PAGE_NUMBER = re.compile(r"[1-9][0-9]{0,3}")

NOT_FOUND = "There is no job with this ID."
NOT_READY = "This job hasn't finished yet."
NO_PAGE = "This job has no such page."
EXPIRED = "This result has expired, please upload again."
# How often expired jobs are looked for, at most; a job may outlive its retention by this much.
SWEEP_INTERVAL_S = 300
JOBS_PATH = "/api/jobs"
# Only this app's own files: its scripts, including the vendored ones, are all under /static.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
FILE_USE = "Your file is read on this server and isn't shared with anyone else."
FILE_USE_DESKTOP = "Your file is read on this computer and never leaves it."
FILES_KEPT = "{retention} after the conversion finishes"
FILES_KEPT_DESKTOP = (
    "when you quit the app, or {retention} after the conversion finishes if it is still open"
)
OK = "ok"
BUSY = "The MIDI is already being updated. Try again in a moment."
QUEUE_FULL = "Busy, please try again in a few minutes."
# The key under which UploadGate leaves the client it counted, in the request's state.
RATE_CLIENT = "rate_limited_client"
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


def create_app(
    settings: Settings | None = None,
    engine: OmrEngine | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """The app. `engine` replaces the one `settings` names, for tests (FakeEngine, say), and
    `clock` the time jobs are dated and expired by."""
    settings = settings or Settings.from_env()
    # Pillow's guard is process-wide; one app runs per process.
    Image.MAX_IMAGE_PIXELS = settings.max_image_pixels
    store = JobStore(settings.data_dir / "jobs", clock=clock)
    runner = JobRunner(
        store, settings, lambda: engine if engine is not None else make_engine(settings)
    )
    retention_s = settings.retention_minutes * 60

    def expire_jobs() -> int:
        return store.expire(retention_s)

    async def keep_expiring() -> None:
        interval = min(SWEEP_INTERVAL_S, retention_s)
        while True:
            await asyncio.sleep(interval)
            try:
                await run_in_threadpool(expire_jobs)
            except Exception:
                log.exception("Couldn't delete expired jobs")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        store.fail_interrupted()
        expire_jobs()
        sweeper = asyncio.create_task(keep_expiring())
        yield
        sweeper.cancel()
        runner.shutdown()

    app = FastAPI(title="Sheet to MIDI", lifespan=lifespan)
    app.add_middleware(
        UploadLimit,
        path="/api/jobs",
        max_bytes=settings.max_upload_bytes
        + MULTIPART_OVERHEAD
        + settings.max_pages * FILE_PART_OVERHEAD,
        message=_too_large(settings),
    )
    limiter = RateLimiter(settings.rate_limit_per_hour)
    # Added last, so it runs first: a refused upload is answered before any of it is read.
    app.add_middleware(
        UploadGate,
        path="/api/jobs",
        runner=runner,
        limiter=limiter,
        trust_proxy=settings.trust_proxy,
    )
    # Added last of all, so even a refusal from the middleware above carries the headers.
    app.add_middleware(
        SecurityHeaders,
        exempt=frozenset(
            path
            for path in (app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url)
            if path
        ),
    )
    app.state.settings = settings
    app.state.jobs = store
    app.state.expire_jobs = expire_jobs
    page = index_page(settings)

    # Registered before the mount, so the template is never served with its placeholders.
    @app.get("/", response_class=HTMLResponse)
    @app.get("/static/index.html", response_class=HTMLResponse, include_in_schema=False)
    def index() -> HTMLResponse:
        return HTMLResponse(page)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/health")
    def health() -> JSONResponse:
        """Whether this instance can take jobs, for a container's health check. Cheap enough
        to run every few seconds: it never starts Audiveris."""
        checks = {
            "audiveris": audiveris_status(settings.audiveris_bin),
            "data_dir": data_dir_status(settings.data_dir),
        }
        failed = sorted(name for name, status in checks.items() if status != OK)
        body: dict[str, object] = {"status": "unhealthy" if failed else OK, "checks": checks}
        if failed:
            body["failed"] = failed
        return JSONResponse(body, status_code=503 if failed else 200)

    @app.get("/api/config")
    def config() -> dict[str, object]:
        """This deployment's limits, as the upload page shows them."""
        return public_limits(settings)

    @app.post("/api/jobs", status_code=202)
    def create_job(
        request: Request,
        file: Annotated[list[UploadFile], File()],
        tempo_bpm: Annotated[str | None, Form()] = None,
        instrument_program: Annotated[str | None, Form()] = None,
        pages: Annotated[str | None, Form()] = None,
    ) -> dict[str, str]:
        """Start a job for one PDF or image, or for several images (the `file` field sent once
        for each), which are the score's pages in the order they are sent."""
        options = _options(tempo_bpm, instrument_program)
        try:
            selected_pages = parse_page_selection(pages, settings.max_pages)
        except InputError as error:
            raise HTTPException(400, str(error)) from error
        try:
            # Before any file is read.
            check_file_count(len(file), settings)
        except InputError as error:
            raise HTTPException(400, str(error)) from error
        data = _read_capped(file, settings)
        try:
            check_uploads(data, settings)
        except FileTooLarge as error:
            raise HTTPException(413, str(error)) from error
        except InputError as error:
            raise HTTPException(400, str(error)) from error
        # The gate turned this away if the queue was already full; another upload may have
        # taken the last place since.
        if not runner.reserve():
            # The gate counted this upload; a 503 doesn't count.
            client = request.scope.get("state", {}).get(RATE_CLIENT)
            if client is not None:
                limiter.undo(client)
            raise HTTPException(503, QUEUE_FULL)
        try:
            job = store.create(data, file[0].filename or "", options, selected_pages)
            runner.submit(job.id)
        except BaseException:
            runner.release()
            raise
        return {"id": job.id, "status": job.status}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, object]:
        return _describe(_job(store, job_id))

    @app.delete(
        "/api/jobs/{job_id}",
        status_code=204,
        responses={202: {"description": "Running: deleted as soon as its current stage ends."}},
    )
    def delete_job(job_id: str) -> Response:
        """Delete the job's files now (204), or, if it is running, as soon as it stops (202)."""
        try:
            gone = store.delete(job_id)
        except KeyError:
            _missing(store, job_id)
        return Response(status_code=204 if gone else 202)

    @app.post("/api/jobs/{job_id}/midi")
    async def remake_midi(job_id: str, request: Request) -> dict[str, object]:
        """Make a finished job's MIDI again with another tempo or instrument, from its MusicXML."""
        _job(store, job_id)
        body = _json_body(await _read_small(request, MIDI_OPTIONS_MAX_BYTES))
        options = _midi_choice(body)
        try:
            job = await run_in_threadpool(store.remake_midi, job_id, options)
        except (KeyError, FileNotFoundError):
            # Deleted or expired while the MIDI was being made.
            _missing(store, job_id)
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
        job = finished_job(store, job_id)
        return _download(store.midi(job.id), MIDI_TYPE, job.filename, ".mid")

    @app.get("/api/jobs/{job_id}/score.musicxml")
    def download_musicxml(job_id: str) -> FileResponse:
        job = finished_job(store, job_id)
        return _download(store.musicxml(job.id), MUSICXML_TYPE, job.filename, ".musicxml")

    return app


class SecurityHeaders:
    """Add `X-Content-Type-Options: nosniff` and a Content-Security-Policy that allows only
    this app's own files to every response but those for `exempt` paths (FastAPI's API docs,
    which load their scripts from a CDN), and `Cache-Control: no-store` to everything about a
    job, since it is someone's music."""

    def __init__(self, app: ASGIApp, exempt: frozenset[str]) -> None:
        self.app = app
        self.exempt = exempt

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                if path not in self.exempt:
                    headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
                if path == JOBS_PATH or path.startswith(JOBS_PATH + "/"):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, with_headers)


def audiveris_status(audiveris_bin: str | None) -> str:
    """ "ok" if the Audiveris launcher exists and may be run, else what is wrong with it."""
    if not audiveris_bin:
        return "not configured"
    if shutil.which(audiveris_bin):
        return OK
    return "not executable" if Path(audiveris_bin).exists() else "missing"


def data_dir_status(data_dir: Path) -> str:
    """ "ok" if a file can be created where jobs are kept, as every upload needs; the
    directory is made if it isn't there yet, as the first upload would."""
    jobs = data_dir / "jobs"
    try:
        jobs.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=jobs, prefix=".health-"):
            pass
    except OSError:
        return "not writable"
    return OK


def retention_text(minutes: int) -> str:
    """The retention time in words: "an hour", "90 minutes", "2 days"."""
    for size, unit, one in (
        (1440, "day", "a day"),
        (60, "hour", "an hour"),
        (1, "minute", "a minute"),
    ):
        if minutes % size == 0:
            count = minutes // size
            return one if count == 1 else f"{count} {unit}s"
    raise AssertionError("unreachable")


def public_limits(settings: Settings) -> dict[str, object]:
    return {
        "max_upload_mb": settings.max_upload_mb,
        "max_upload_bytes": settings.max_upload_bytes,
        "max_pages": settings.max_pages,
        "max_image_pixels": settings.max_image_pixels,
        "max_page_inches": settings.max_page_inches,
        "rate_limit_per_hour": settings.rate_limit_per_hour,
        "max_queued_jobs": settings.max_queued_jobs,
        "retention_minutes": settings.retention_minutes,
    }


def index_page(settings: Settings) -> str:
    """The upload page, with this deployment's limits filled in."""
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for name, value in {
        "max_upload_mb": settings.max_upload_mb,
        "max_upload_bytes": settings.max_upload_bytes,
        "max_pages": settings.max_pages,
        "file_use": FILE_USE_DESKTOP if settings.desktop else FILE_USE,
        "files_kept": (FILES_KEPT_DESKTOP if settings.desktop else FILES_KEPT).format(
            retention=retention_text(settings.retention_minutes)
        ),
        "desktop": str(settings.desktop).lower(),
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


class UploadGate:
    """Turn away a POST to `path` before its body is read: 503 while the job queue is full,
    and 429 once its client has made `limiter.limit` uploads in the last hour.

    Every upload let through counts, even one refused later as too large or unreadable, since
    those cost the server too. One turned away here doesn't.
    """

    def __init__(
        self,
        app: ASGIApp,
        path: str,
        runner: JobRunner,
        limiter: RateLimiter,
        trust_proxy: bool,
    ) -> None:
        self.app = app
        self.path = path
        self.runner = runner
        self.limiter = limiter
        self.trust_proxy = trust_proxy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return
        if self.runner.is_full():
            response = JSONResponse({"detail": QUEUE_FULL}, status_code=503)
            await response(scope, receive, send)
            return
        peer = scope.get("client")
        client = client_address(
            peer[0] if peer else None,
            Headers(scope=scope).getlist("x-forwarded-for"),
            self.trust_proxy,
        )
        wait_s = self.limiter.hit(client)
        if wait_s is not None:
            response = JSONResponse(
                {"detail": _rate_limited(self.limiter.limit, wait_s)},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})[RATE_CLIENT] = client
        await self.app(scope, receive, send)


def _rate_limited(limit: int, wait_s: int) -> str:
    minutes = max(1, -(-wait_s // 60))
    when = "a minute" if minutes == 1 else f"{minutes} minutes"
    uploads = "upload" if limit == 1 else "uploads"
    return f"You've reached the limit of {limit} {uploads} an hour. Please try again in {when}."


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
    # Never cached: the MIDI is made again when its options change, and either file is
    # someone's music.
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Content-Disposition": disposition, "Cache-Control": "no-store"},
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


def _read_capped(files: list[UploadFile], settings: Settings) -> list[bytes]:
    """The uploaded files, refusing them with 413 as soon as together they pass the size
    limit."""
    limit = settings.max_upload_bytes
    size = 0
    uploads = []
    for file in files:
        chunks: list[bytes] = []
        while chunk := file.file.read(READ_CHUNK):
            size += len(chunk)
            if size > limit:
                raise HTTPException(413, _too_large(settings, len(files)))
            chunks.append(chunk)
        uploads.append(b"".join(chunks))
    return uploads


def _too_large(settings: Settings, files: int = 1) -> str:
    what = "This file is" if files == 1 else "These files are"
    return f"{what} too large; the limit is {settings.max_upload_mb} MB."


def _job(store: JobStore, job_id: str) -> Job:
    try:
        return store.get(job_id)
    except KeyError:
        _missing(store, job_id)


def _missing(store: JobStore, job_id: str) -> NoReturn:
    """410 for a job whose files were deleted when they expired, 404 for any other."""
    if store.expired(job_id):
        raise HTTPException(410, EXPIRED) from None
    raise HTTPException(404, NOT_FOUND) from None


def finished_job(store: JobStore, job_id: str) -> Job:
    job = _job(store, job_id)
    if job.status != Status.DONE:
        raise HTTPException(409, NOT_READY)
    return job


app = create_app()
