"""Transcription jobs: each kept on disk under DATA_DIR/jobs/<id>/ and run in the background.

A job's directory holds the upload (`upload`, or for several files `upload`, `upload-2`, ... in
the order they were sent), its page images (`pages/`), the recognised MusicXML
(`musicxml/`, with Audiveris's log), the MIDI with the joined MusicXML beside it, and
`job.json` with its status. Recognition takes 10-30 s a page, so jobs run on a small pool of
worker threads, never in the request.

A finished job is deleted when its owner asks, or once it has been finished for the retention
time. An expired job leaves an empty marker named after its ID in `.expired/`, so its link can
say it has expired rather than that it never existed; the marker holds nothing of the upload
and is itself deleted after TOMBSTONE_DAYS.
"""

import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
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
EXPIRED_DIR = ".expired"
# A directory being deleted is first renamed to this prefix plus its ID, so no reader ever
# sees half of one.
DELETING_PREFIX = ".deleting-"
TOMBSTONE_DAYS = 7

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
    # Seconds since the epoch. A job's files are kept for the retention time after it finished.
    created_at: float | None = None
    finished_at: float | None = None
    # Its owner asked for it to be deleted while it was running; it goes when it stops.
    deleting: bool = False
    # How many files were uploaded: one PDF or image, or several images, each a page.
    uploads: int = 1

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
            created_at=data.get("created_at"),  # type: ignore[arg-type]
            finished_at=data.get("finished_at"),  # type: ignore[arg-type]
            deleting=bool(data.get("deleting")),
            uploads=int(data.get("uploads") or 1),  # type: ignore[call-overload]
        )


class JobStore:
    """Jobs on disk. `job.json` is replaced atomically, so a reader never sees half of one.

    `clock` gives the time in seconds since the epoch; tests pass one they can move on.
    """

    def __init__(self, root: Path, clock: Callable[[], float] = time.time) -> None:
        self.root = root
        self.clock = clock
        self._lock = threading.RLock()
        # Remakes refuse rather than wait, so they never hold the request threads: one at a
        # time per job, and at most MAX_REMAKES at once.
        self._remaking: set[str] = set()

    def create(
        self,
        upload: bytes | Sequence[bytes],
        filename: str,
        options: MidiOptions,
        selected_pages: list[int] | None = None,
    ) -> Job:
        """A new queued job for one uploaded file, or several in page order. `filename` is the
        (first) file's name, which only names the downloads."""
        uploads = [upload] if isinstance(upload, bytes | bytearray) else list(upload)
        if not uploads:
            raise ValueError("A job needs at least one file.")
        self.root.mkdir(parents=True, exist_ok=True)
        # Under the lock until job.json is written, so expire() never sees the directory
        # without it and dates it by the directory's own age.
        with self._lock:
            return self._create(uploads, filename, options, selected_pages)

    def _create(
        self,
        uploads: list[bytes],
        filename: str,
        options: MidiOptions,
        selected_pages: list[int] | None,
    ) -> Job:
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
            created_at=self.clock(),
            uploads=len(uploads),
        )
        # job.json first, so a crash before the upload is written still leaves a job that the
        # next start fails as interrupted, not a directory nothing knows about.
        self.save(job)
        for path, data in zip(self.uploads(job), uploads, strict=True):
            path.write_bytes(data)
        # Never the filename: it can say whose music this is.
        size = sum(len(data) for data in uploads)
        if len(uploads) == 1:
            log.info("Job %s created: %d bytes", job_id, size)
        else:
            log.info("Job %s created: %d bytes in %d files", job_id, size, len(uploads))
        return job

    def dir(self, job_id: str) -> Path:
        if not _ID_PATTERN.fullmatch(job_id):
            raise KeyError(job_id)
        return self.root / job_id

    def get(self, job_id: str) -> Job:
        """The job, or KeyError if there is no such job or its owner has deleted it."""
        job = self._read(job_id)
        if job.deleting:
            raise KeyError(job_id)
        return job

    def _read(self, job_id: str) -> Job:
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
        """Change the job; Deleted if it is gone or its owner has asked for it to be deleted."""
        with self._lock:
            try:
                job = self._read(job_id)
            except KeyError:
                raise Deleted(job_id) from None
            if job.deleting:
                raise Deleted(job_id)
            for name, value in changes.items():
                setattr(job, name, value)
            self.save(job)
            return job

    def finish(self, job_id: str, **changes: object) -> Job:
        """Record how the job ended; its retention time starts now."""
        return self.update(job_id, finished_at=self.clock(), **changes)

    def delete(self, job_id: str) -> bool:
        """Delete the job's files: True if they are gone now, False if the job is running and
        they go when it stops. KeyError if there is no such job."""
        with self._lock:
            job = self.get(job_id)
            if job.status == Status.PROCESSING or job_id in self._remaking:
                job.deleting = True
                self.save(job)
                return False
            # A queued job hasn't started: its runner finds it gone and does nothing.
            moved = self._move_away(job_id)
        _remove_tree(moved)
        log.info("Job %s deleted by its owner", job_id)
        return True

    def purge(self, job_id: str) -> None:
        """Delete the job's files, whatever its state."""
        with self._lock:
            moved = self._move_away(job_id)
        _remove_tree(moved)

    def _move_away(self, job_id: str) -> Path | None:
        """Rename the job's directory out of the way, under the lock; None if it isn't there."""
        target = self.root / f"{DELETING_PREFIX}{job_id}"
        try:
            self.dir(job_id).rename(target)
        except FileNotFoundError:
            return None
        return target

    def expired(self, job_id: str) -> bool:
        """Whether this job's files were deleted because they had been kept long enough."""
        try:
            return (self.root / EXPIRED_DIR / self.dir(job_id).name).is_file()
        except KeyError:
            return False

    def expire(self, max_age_s: float) -> int:
        """Delete every job that finished more than `max_age_s` seconds ago, leaving a marker
        for each; return how many. Queued and running jobs are left alone, and so are ones
        whose MIDI is being made again, until a later call. Also tidies up after deletions an
        earlier run didn't finish, and deletes markers older than TOMBSTONE_DAYS."""
        if not self.root.is_dir():
            return 0
        now = self.clock()
        markers = self.root / EXPIRED_DIR
        count = 0
        for path in self.root.iterdir():
            if path.name.startswith(DELETING_PREFIX):
                _remove_tree(path)
                continue
            if not _ID_PATTERN.fullmatch(path.name) or not path.is_dir():
                continue
            with self._lock:
                finished = self._finished_at(path)
                if finished is None or now - finished <= max_age_s:
                    continue
                markers.mkdir(exist_ok=True)
                marker = markers / path.name
                marker.touch()
                # Dated by the store's clock, which is what a marker's age is measured with.
                os.utime(marker, (now, now))
                moved = self._move_away(path.name)
            _remove_tree(moved)
            count += 1
        if markers.is_dir():
            for old in markers.iterdir():
                with contextlib.suppress(OSError):
                    if now - old.stat().st_mtime > TOMBSTONE_DAYS * 86400:
                        old.unlink()
        if count:
            log.info("Deleted %d expired jobs", count)
        return count

    def _finished_at(self, path: Path) -> float | None:
        """When the job in `path` finished, or None if it hasn't or is being remade. A job from
        before finish times were kept counts from its last change, and a directory with no
        readable job.json from its own last change."""
        if path.name in self._remaking:
            return None
        try:
            job = self._read(path.name)
        except KeyError:
            with contextlib.suppress(OSError):
                return path.stat().st_mtime
            return None
        if job.status in (Status.QUEUED, Status.PROCESSING):
            return None
        if job.finished_at is not None:
            return job.finished_at
        with contextlib.suppress(OSError):
            return (path / JOB_FILE).stat().st_mtime
        return None

    def all(self) -> list[Job]:
        """Every job, including ones waiting to be deleted."""
        if not self.root.is_dir():
            return []
        jobs = []
        for path in self.root.iterdir():
            try:
                jobs.append(self._read(path.name))
            except KeyError:
                continue
        return jobs

    def fail_interrupted(self) -> int:
        """Mark jobs a previous run left queued or processing as failed, and delete the ones
        their owners asked to delete meanwhile; return how many were failed."""
        count = 0
        for job in self.all():
            if job.deleting:
                self.purge(job.id)
            elif job.status in (Status.QUEUED, Status.PROCESSING):
                self.finish(job.id, status=Status.FAILED, error=INTERRUPTED)
                count += 1
        return count

    def upload(self, job_id: str) -> Path:
        """The job's (first) uploaded file."""
        return self.dir(job_id) / UPLOAD_NAME

    def uploads(self, job: Job) -> list[Path]:
        """The job's uploaded files, in page order: `upload`, then `upload-2` and on."""
        first = self.upload(job.id)
        return [first] + [
            first.with_name(f"{UPLOAD_NAME}-{number}") for number in range(2, job.uploads + 1)
        ]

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
                try:
                    deleting = self._read(job_id).deleting
                except KeyError:
                    deleting = False
            # Its owner asked for it to be deleted while the MIDI was being made.
            if deleting:
                self.purge(job_id)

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
        started = time.monotonic()
        try:
            job = store.update(job_id, status=Status.PROCESSING, stage=Stage.RENDERING)
            pages = prepare_pages(
                [path.read_bytes() for path in store.uploads(job)], work / PAGES_DIR, self.settings
            )
            total = len(pages)
            store.update(job_id, stage=Stage.RECOGNISING, pages=total)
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
        except Deleted:
            # Its owner deleted it: a queued job's files are gone already, and a running one's
            # go now, at the end of a stage.
            store.purge(job_id)
            log.info("Job %s deleted by its owner before it finished", job_id)
        except (InputError, ConversionFailed, _Failed) as error:
            log.info("Job %s failed: %s", job_id, error)
            # A library's message can quote the file, so its traceback stays out of INFO.
            if error.__cause__ is not None:
                log.debug("Cause of job %s's failure", job_id, exc_info=error)
            self._fail(job_id, str(error), started)
        except RecognitionFailed as error:
            log.info("Job %s failed: %s", job_id, error)
            # Audiveris's log can echo what it read; keep it out of the logs a server keeps.
            log.debug("Audiveris's log for job %s:\n%s", job_id, error.log_tail)
            self._fail(job_id, str(error), started)
        except Exception:
            log.exception("Job %s failed unexpectedly", job_id)
            self._fail(job_id, UNEXPECTED, started)
        else:
            try:
                store.finish(
                    job_id, status=Status.DONE, stage=None, error=None, score_tempo_bpm=score_tempo
                )
            except Deleted:
                store.purge(job_id)
                log.info("Job %s deleted by its owner before it finished", job_id)
            else:
                log.info(
                    "Job %s done: %d of %d pages in %.1f s",
                    job_id,
                    len(pages),
                    total,
                    time.monotonic() - started,
                )

    def _fail(self, job_id: str, message: str, started: float) -> None:
        try:
            self.store.finish(job_id, status=Status.FAILED, error=message)
        except Deleted:
            self.store.purge(job_id)
            log.info("Job %s deleted by its owner before it finished", job_id)
        except Exception:
            log.exception("Couldn't record the failure of job %s", job_id)
        else:
            log.info("Job %s failed after %.1f s", job_id, time.monotonic() - started)


class Deleted(KeyError):
    """The job is gone, or its owner has asked for it to be deleted."""


class Busy(Exception):
    """This job's MIDI, or too many others, are being made again right now."""


class NotFinished(Exception):
    """The job hasn't finished, so it has no MIDI to make again."""


class _Failed(Exception):
    """A failure whose message is safe to show the user."""


def _remove_tree(path: Path | None) -> None:
    if path is not None:
        shutil.rmtree(path, ignore_errors=True)
