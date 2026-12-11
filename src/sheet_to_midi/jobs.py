"""Transcription jobs: each kept on disk under DATA_DIR/jobs/<id>/ and run in the background.

A job's directory holds the upload, its page images (`pages/`), the recognised MusicXML
(`musicxml/`), the MIDI with the joined MusicXML beside it, and `job.json` with its status.
Recognition takes 10-30 s a page, so jobs run on a small pool of worker threads, never in
the request.
"""

import json
import logging
import os
import re
import secrets
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from sheet_to_midi.config import Settings
from sheet_to_midi.input import InputError, page_name, prepare_pages, select_pages
from sheet_to_midi.midi import (
    MERGED_MUSICXML,
    ConversionFailed,
    MidiOptions,
    score_tempo_bpm,
    to_midi,
)
from sheet_to_midi.omr import OmrEngine, RecognitionFailed

log = logging.getLogger(__name__)

JOB_FILE = "job.json"
UPLOAD_NAME = "upload"
PAGES_DIR = "pages"
MUSICXML_DIR = "musicxml"
MIDI_NAME = "score.mid"
MAX_REMAKES = 2

INTERRUPTED = "Interrupted, please retry."
UNAVAILABLE = "Music recognition isn't available on this server right now. Please try later."
UNEXPECTED = "Something went wrong while transcribing this file. Please retry."

# secrets.token_urlsafe(16): 22 characters of the URL-safe base64 alphabet.
_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{22}")


class Status(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


class Stage(StrEnum):
    RENDERING = "rendering"
    RECOGNISING = "recognising"
    CONVERTING = "converting"


@dataclass
class Job:
    id: str
    filename: str
    status: Status = Status.QUEUED
    stage: Stage | None = None
    error: str | None = None
    pages: int | None = None
    tempo_bpm: float | None = None
    instrument_program: int | None = None
    # The pages to recognise, counting from 1; None for all of them.
    selected_pages: list[int] | None = None
    # The tempo the recognised score starts at, which `tempo_bpm` overrides in the MIDI.
    score_tempo_bpm: float | None = None

    @property
    def options(self) -> MidiOptions:
        return MidiOptions(tempo_bpm=self.tempo_bpm, instrument_program=self.instrument_program)

    def to_json(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "Job":
        stage = data.get("stage")
        return cls(
            id=str(data["id"]),
            filename=str(data.get("filename") or ""),
            status=Status(data["status"]),
            stage=Stage(stage) if stage else None,
            error=data.get("error"),  # type: ignore[arg-type]
            pages=data.get("pages"),  # type: ignore[arg-type]
            tempo_bpm=data.get("tempo_bpm"),  # type: ignore[arg-type]
            instrument_program=data.get("instrument_program"),  # type: ignore[arg-type]
            selected_pages=data.get("selected_pages"),  # type: ignore[arg-type]
            score_tempo_bpm=data.get("score_tempo_bpm"),  # type: ignore[arg-type]
        )


class JobStore:
    """Jobs on disk. `job.json` is replaced atomically, so a reader never sees half of one."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.RLock()
        # Remakes refuse rather than wait, so they never hold the request threads: one at a
        # time per job, and at most MAX_REMAKES at once.
        self._remaking: set[str] = set()

    def create(
        self,
        upload: bytes,
        filename: str,
        options: MidiOptions,
        selected_pages: list[int] | None = None,
    ) -> Job:
        self.root.mkdir(parents=True, exist_ok=True)
        while True:
            job_id = secrets.token_urlsafe(16)
            try:
                self.dir(job_id).mkdir()
                break
            except FileExistsError:
                continue
        job = Job(
            id=job_id,
            filename=filename,
            tempo_bpm=options.tempo_bpm,
            instrument_program=options.instrument_program,
            selected_pages=selected_pages,
        )
        # job.json first, so a crash before the upload is written still leaves a job that the
        # next start fails as interrupted, not a directory nothing knows about.
        self.save(job)
        (self.dir(job_id) / UPLOAD_NAME).write_bytes(upload)
        return job

    def dir(self, job_id: str) -> Path:
        if not _ID_PATTERN.fullmatch(job_id):
            raise KeyError(job_id)
        return self.root / job_id

    def get(self, job_id: str) -> Job:
        """The job, or KeyError if there is no such job."""
        try:
            return Job.from_json(json.loads((self.dir(job_id) / JOB_FILE).read_text()))
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise KeyError(job_id) from error

    def save(self, job: Job) -> None:
        with self._lock:
            path = self.dir(job.id) / JOB_FILE
            handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".job-", suffix=".tmp")
            try:
                with os.fdopen(handle, "w") as file:
                    file.write(json.dumps(job.to_json()))
                os.replace(temp, path)
            except BaseException:
                Path(temp).unlink(missing_ok=True)
                raise

    def update(self, job_id: str, **changes: object) -> Job:
        with self._lock:
            job = self.get(job_id)
            for name, value in changes.items():
                setattr(job, name, value)
            self.save(job)
            return job

    def all(self) -> list[Job]:
        if not self.root.is_dir():
            return []
        jobs = []
        for path in self.root.iterdir():
            try:
                jobs.append(self.get(path.name))
            except KeyError:
                continue
        return jobs

    def fail_interrupted(self) -> int:
        """Mark jobs a previous run left queued or processing as failed; return how many."""
        count = 0
        for job in self.all():
            if job.status in (Status.QUEUED, Status.PROCESSING):
                self.update(job.id, status=Status.FAILED, error=INTERRUPTED)
                count += 1
        return count

    def upload(self, job_id: str) -> Path:
        return self.dir(job_id) / UPLOAD_NAME

    def page(self, job_id: str, number: int) -> Path:
        """Page `number` (from 1) as rendered for recognition. It may not exist."""
        return self.dir(job_id) / PAGES_DIR / page_name(number)

    def midi(self, job_id: str) -> Path:
        return self.dir(job_id) / MIDI_NAME

    def musicxml(self, job_id: str) -> Path:
        return self.dir(job_id) / MERGED_MUSICXML

    def remake_midi(self, job_id: str, options: MidiOptions) -> Job:
        """Write a finished job's MIDI again from its joined MusicXML, with other options.

        No recognition runs and the MusicXML is left as it is. Raises KeyError for an unknown
        job, NotFinished for one that isn't done, Busy if it or too many others are being
        remade, and ConversionFailed if the MIDI can't be made, in which case the MIDI from
        before is kept.
        """
        self.dir(job_id)  # KeyError for an ID that can't be a job's
        with self._lock:
            if job_id in self._remaking or len(self._remaking) >= MAX_REMAKES:
                raise Busy(job_id)
            self._remaking.add(job_id)
        try:
            return self._remake_midi(job_id, options)
        finally:
            with self._lock:
                self._remaking.discard(job_id)

    def _remake_midi(self, job_id: str, options: MidiOptions) -> Job:
        job = self.get(job_id)
        if job.status != Status.DONE:
            raise NotFinished(job_id)
        handle, temp = tempfile.mkstemp(dir=self.dir(job_id), prefix=".score-", suffix=".mid")
        os.close(handle)
        try:
            to_midi([self.musicxml(job_id)], Path(temp), options, write_musicxml=False)
            os.replace(temp, self.midi(job_id))
        finally:
            Path(temp).unlink(missing_ok=True)
        return self.update(
            job_id,
            tempo_bpm=options.tempo_bpm,
            instrument_program=options.instrument_program,
        )


class JobRunner:
    """Runs queued jobs on at most `settings.max_concurrent_jobs` threads, with at most
    `settings.max_queued_jobs` waiting for one.

    A job takes a place in the queue with reserve() before it is created, and gives it up when
    it starts running (or with release(), if it is never submitted).

    `engine` is a callable so the engine is only made when a job needs it: an app without
    Audiveris still starts, and its jobs fail with a message instead.
    """

    def __init__(
        self, store: JobStore, settings: Settings, engine: Callable[[], OmrEngine]
    ) -> None:
        self.store = store
        self.settings = settings
        self._engine = engine
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_concurrent_jobs, thread_name_prefix="job"
        )
        self._queue_lock = threading.Lock()
        self._waiting = 0

    def is_full(self) -> bool:
        with self._queue_lock:
            return self._waiting >= self.settings.max_queued_jobs

    def reserve(self) -> bool:
        """Take a place in the queue for a job about to be submitted; False if it is full."""
        with self._queue_lock:
            if self._waiting >= self.settings.max_queued_jobs:
                return False
            self._waiting += 1
            return True

    def release(self) -> None:
        """Give back a place reserved for a job that won't be submitted."""
        with self._queue_lock:
            self._waiting -= 1

    def submit(self, job_id: str) -> None:
        """Queue a job, in a place taken with reserve()."""
        self._executor.submit(self._start, job_id)

    def _start(self, job_id: str) -> None:
        self.release()
        self.run(job_id)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def run(self, job_id: str) -> None:
        store = self.store
        work = store.dir(job_id)
        try:
            job = store.update(job_id, status=Status.PROCESSING, stage=Stage.RENDERING)
            pages = prepare_pages(
                store.upload(job_id).read_bytes(), work / PAGES_DIR, self.settings
            )
            store.update(job_id, stage=Stage.RECOGNISING, pages=len(pages))
            pages = select_pages(pages, job.selected_pages)
            try:
                engine = self._engine()
            except ValueError as error:
                log.error("No OMR engine for job %s: %s", job_id, error)
                raise _Failed(UNAVAILABLE) from error
            musicxml = engine.recognise(pages, work / MUSICXML_DIR)
            store.update(job_id, stage=Stage.CONVERTING)
            to_midi(musicxml, store.midi(job_id), job.options)
            score_tempo = score_tempo_bpm(store.musicxml(job_id))
        except (InputError, ConversionFailed, _Failed) as error:
            log.info("Job %s failed: %s", job_id, error, exc_info=error.__cause__ is not None)
            self._fail(job_id, str(error))
        except RecognitionFailed as error:
            log.info("Job %s failed: %s\n%s", job_id, error, error.log_tail)
            self._fail(job_id, str(error))
        except Exception:
            log.exception("Job %s failed unexpectedly", job_id)
            self._fail(job_id, UNEXPECTED)
        else:
            store.update(
                job_id, status=Status.DONE, stage=None, error=None, score_tempo_bpm=score_tempo
            )

    def _fail(self, job_id: str, message: str) -> None:
        try:
            self.store.update(job_id, status=Status.FAILED, error=message)
        except Exception:
            log.exception("Couldn't record the failure of job %s", job_id)


class Busy(Exception):
    """This job's MIDI, or too many others, are being made again right now."""


class NotFinished(Exception):
    """The job hasn't finished, so it has no MIDI to make again."""


class _Failed(Exception):
    """A failure whose message is safe to show the user."""
