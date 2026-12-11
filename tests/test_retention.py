"""Data retention and privacy: expiry, deleting on request, logs and response headers."""

import logging
import os
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sheet_to_midi import jobs as jobs_module
from sheet_to_midi.app import CONTENT_SECURITY_POLICY, EXPIRED, create_app, retention_text
from sheet_to_midi.config import Settings
from sheet_to_midi.jobs import EXPIRED_DIR, TOMBSTONE_DAYS, JobStore, Status
from sheet_to_midi.midi import MidiOptions
from sheet_to_midi.omr import FakeEngine

from .test_jobs import SCALE_PNG, SCALE_XML, settings, upload, wait

HOUR = 3600


class Clock:
    """A clock that only moves when a test moves it."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


def app_client(tmp_path: Path, clock: Clock, engine=None, **overrides) -> TestClient:
    app = create_app(
        settings(tmp_path, **overrides), engine=engine or FakeEngine(SCALE_XML), clock=clock
    )
    return TestClient(app)


def finished_job(client: TestClient) -> str:
    job_id = upload(client).json()["id"]
    assert wait(client, job_id)["status"] == "done"
    return job_id


def job_dir(tmp_path: Path, job_id: str) -> Path:
    return tmp_path / "data" / "jobs" / job_id


# Expiry


def test_a_job_is_kept_for_the_retention_time_after_it_finishes(tmp_path, clock):
    with app_client(tmp_path, clock, retention_minutes=60) as client:
        job_id = finished_job(client)
        clock.now += HOUR
        assert client.app.state.expire_jobs() == 0
        assert client.get(f"/api/jobs/{job_id}").status_code == 200
        assert job_dir(tmp_path, job_id).is_dir()


def test_an_expired_job_is_deleted_and_answers_410(tmp_path, clock):
    with app_client(tmp_path, clock, retention_minutes=60) as client:
        job_id = finished_job(client)
        clock.now += HOUR + 1
        assert client.app.state.expire_jobs() == 1
        assert not job_dir(tmp_path, job_id).exists()
        for path in ("", "/score.mid", "/score.musicxml", "/pages/1.png"):
            response = client.get(f"/api/jobs/{job_id}{path}")
            assert (response.status_code, response.json()) == (410, {"detail": EXPIRED})
        response = client.post(f"/api/jobs/{job_id}/midi", json={"tempo_bpm": 90})
        assert response.status_code == 410
        assert client.delete(f"/api/jobs/{job_id}").status_code == 410
    # Nothing of the upload is left, not even its name.
    leftovers = [p for p in (tmp_path / "data").rglob("*") if p.is_file()]
    assert leftovers == [tmp_path / "data" / "jobs" / EXPIRED_DIR / job_id]
    assert leftovers[0].stat().st_size == 0


def test_a_failed_job_expires_too(tmp_path, clock):
    with app_client(tmp_path, clock, engine=FakeEngine(None)) as client:
        job_id = upload(client).json()["id"]
        assert wait(client, job_id)["status"] == "failed"
        clock.now += HOUR + 1
        assert client.app.state.expire_jobs() == 1
        assert client.get(f"/api/jobs/{job_id}").status_code == 410


def test_retention_counts_from_when_the_job_finished_not_when_it_was_made(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    job = store.create(b"x", "a.png", MidiOptions())
    store.update(job.id, status=Status.PROCESSING)
    clock.now += 2 * HOUR
    assert store.expire(HOUR) == 0
    store.finish(job.id, status=Status.DONE)
    clock.now += HOUR - 1
    assert store.expire(HOUR) == 0
    clock.now += 2
    assert store.expire(HOUR) == 1


def test_queued_and_running_jobs_never_expire(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    queued = store.create(b"x", "a.png", MidiOptions())
    running = store.create(b"x", "b.png", MidiOptions())
    store.update(running.id, status=Status.PROCESSING)
    clock.now += 100 * HOUR
    assert store.expire(HOUR) == 0
    assert store.get(queued.id) and store.get(running.id)


def test_expired_jobs_are_deleted_at_startup(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    old = store.create(b"x", "a.png", MidiOptions())
    store.finish(old.id, status=Status.DONE)
    clock.now += HOUR + 1
    fresh = store.create(b"x", "b.png", MidiOptions())
    store.finish(fresh.id, status=Status.DONE)
    with app_client(tmp_path, clock) as client:
        assert client.get(f"/api/jobs/{old.id}").status_code == 410
        assert client.get(f"/api/jobs/{fresh.id}").status_code == 200


def test_a_job_interrupted_by_a_restart_expires_from_the_restart(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    job = store.create(b"x", "a.png", MidiOptions())
    clock.now += 5 * HOUR
    with app_client(tmp_path, clock) as client:
        assert client.get(f"/api/jobs/{job.id}").json()["status"] == "failed"
    clock.now += HOUR + 1
    assert store.expire(HOUR) == 1


def test_a_job_from_before_finish_times_were_kept_expires_by_its_files_age(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    job = store.create(b"x", "a.png", MidiOptions())
    store.update(job.id, status=Status.DONE)  # no finished_at, as jobs made before it were
    job_file = store.dir(job.id) / "job.json"
    os.utime(job_file, (clock.now, clock.now))
    clock.now += HOUR - 1
    assert store.expire(HOUR) == 0
    clock.now += 2
    assert store.expire(HOUR) == 1


def test_a_directory_without_a_readable_job_expires_by_its_age(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    job = store.create(b"x", "a.png", MidiOptions())
    (store.dir(job.id) / "job.json").write_text("not json")
    os.utime(store.dir(job.id), (clock.now, clock.now))
    clock.now += HOUR + 1
    assert store.expire(HOUR) == 1
    assert not store.dir(job.id).exists()


def test_a_job_whose_midi_is_being_made_again_waits_for_a_later_sweep(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    job = store.create(b"x", "a.png", MidiOptions())
    store.finish(job.id, status=Status.DONE)
    clock.now += HOUR + 1
    store._remaking.add(job.id)
    assert store.expire(HOUR) == 0
    store._remaking.discard(job.id)
    assert store.expire(HOUR) == 1


def test_expiry_markers_are_deleted_after_a_while(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    job = store.create(b"x", "a.png", MidiOptions())
    store.finish(job.id, status=Status.DONE)
    clock.now += HOUR + 1
    store.expire(HOUR)
    assert store.expired(job.id)
    clock.now += TOMBSTONE_DAYS * 86400 - 1
    store.expire(HOUR)
    assert store.expired(job.id)
    clock.now += 2
    store.expire(HOUR)
    assert not store.expired(job.id)


def test_a_deletion_left_half_done_is_finished_by_the_next_sweep(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    leftover = store.root / ".deleting-abc"
    (leftover / "pages").mkdir(parents=True)
    (leftover / "upload").write_bytes(b"music")
    store.expire(HOUR)
    assert not leftover.exists()


def test_settings_read_retention_minutes(monkeypatch):
    monkeypatch.setenv("RETENTION_MINUTES", "15")
    assert Settings.from_env().retention_minutes == 15
    monkeypatch.delenv("RETENTION_MINUTES")
    assert Settings.from_env().retention_minutes == 60
    monkeypatch.setenv("RETENTION_MINUTES", "0")
    with pytest.raises(ValueError, match="RETENTION_MINUTES"):
        Settings.from_env()


@pytest.mark.parametrize(
    ("minutes", "text"),
    [(1, "a minute"), (15, "15 minutes"), (60, "an hour"), (90, "90 minutes"),
     (120, "2 hours"), (1440, "a day"), (2880, "2 days")],
)  # fmt: skip
def test_retention_in_words(minutes, text):
    assert retention_text(minutes) == text


# Deleting on request


def test_delete_removes_a_finished_job_at_once(tmp_path, clock):
    with app_client(tmp_path, clock) as client:
        job_id = finished_job(client)
        assert client.delete(f"/api/jobs/{job_id}").status_code == 204
        assert not job_dir(tmp_path, job_id).exists()
        assert client.get(f"/api/jobs/{job_id}").status_code == 404
        assert client.get(f"/api/jobs/{job_id}/score.mid").status_code == 404
        assert client.delete(f"/api/jobs/{job_id}").status_code == 404
    # A deleted job leaves no marker: only expiry does.
    assert not (tmp_path / "data" / "jobs" / EXPIRED_DIR).exists()


def test_delete_removes_a_failed_job(tmp_path, clock):
    with app_client(tmp_path, clock, engine=FakeEngine(None)) as client:
        job_id = upload(client).json()["id"]
        assert wait(client, job_id)["status"] == "failed"
        assert client.delete(f"/api/jobs/{job_id}").status_code == 204
        assert not job_dir(tmp_path, job_id).exists()


@pytest.mark.parametrize("job_id", ["nope", "../../etc", "A" * 22])
def test_delete_of_an_unknown_job_is_not_found(tmp_path, clock, job_id):
    with app_client(tmp_path, clock) as client:
        assert client.delete(f"/api/jobs/{job_id}").status_code == 404


class Gated:
    """An engine that waits for the test before it recognises anything."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.inner = FakeEngine(SCALE_XML)

    def recognise(self, pages, workdir):
        self.started.set()
        assert self.release.wait(10)
        return self.inner.recognise(pages, workdir)


def test_a_running_job_is_deleted_as_soon_as_it_stops(tmp_path, clock):
    engine = Gated()
    with app_client(tmp_path, clock, engine=engine) as client:
        job_id = upload(client).json()["id"]
        assert engine.started.wait(10)
        assert client.delete(f"/api/jobs/{job_id}").status_code == 202
        # Gone for the user straight away, though its files wait for the run to stop.
        assert client.get(f"/api/jobs/{job_id}").status_code == 404
        assert client.delete(f"/api/jobs/{job_id}").status_code == 404
        assert job_dir(tmp_path, job_id).is_dir()
        engine.release.set()
        deadline = threading.Event()
        for _ in range(200):
            if not job_dir(tmp_path, job_id).exists():
                break
            deadline.wait(0.05)
        assert not job_dir(tmp_path, job_id).exists()


def test_a_queued_job_is_deleted_at_once_and_never_runs(tmp_path, clock):
    engine = Gated()
    with app_client(tmp_path, clock, engine=engine) as client:
        first = upload(client).json()["id"]
        assert engine.started.wait(10)
        second = upload(client).json()["id"]
        assert client.get(f"/api/jobs/{second}").json()["status"] == "queued"
        assert client.delete(f"/api/jobs/{second}").status_code == 204
        assert not job_dir(tmp_path, second).exists()
        engine.release.set()
        assert wait(client, first)["status"] == "done"
        # The runner found the second job gone and didn't recognise it.
        assert len(engine.inner.calls) == 1


def test_a_job_deleted_while_its_midi_is_remade_goes_when_the_remake_ends(
    tmp_path, clock, monkeypatch
):
    started, release = threading.Event(), threading.Event()
    real_to_midi = jobs_module.to_midi

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return real_to_midi(*args, **kwargs)

    with app_client(tmp_path, clock) as client:
        job_id = finished_job(client)
        monkeypatch.setattr(jobs_module, "to_midi", slow)
        results = []
        remake = threading.Thread(
            target=lambda: results.append(
                client.post(f"/api/jobs/{job_id}/midi", json={"tempo_bpm": 90})
            )
        )
        remake.start()
        assert started.wait(10)
        assert client.delete(f"/api/jobs/{job_id}").status_code == 202
        assert client.get(f"/api/jobs/{job_id}").status_code == 404
        release.set()
        remake.join(10)
        assert results[0].status_code == 404
        assert not job_dir(tmp_path, job_id).exists()


def test_a_job_its_owner_deleted_before_a_restart_is_deleted_at_startup(tmp_path, clock):
    store = JobStore(tmp_path / "data" / "jobs", clock=clock)
    job = store.create(b"x", "a.png", MidiOptions())
    store.update(job.id, status=Status.PROCESSING)
    assert store.delete(job.id) is False
    with app_client(tmp_path, clock):
        assert not store.dir(job.id).exists()


# Logs


def test_logs_never_name_the_uploaded_file(tmp_path, clock, caplog):
    name = "Private-Score-By-Someone.png"
    caplog.set_level(logging.DEBUG)
    with app_client(tmp_path, clock) as client:
        job_id = upload(client, name=name).json()["id"]
        assert wait(client, job_id)["status"] == "done"
        client.post(f"/api/jobs/{job_id}/midi", json={"tempo_bpm": 90})
        client.delete(f"/api/jobs/{job_id}")
    messages = [record.getMessage() for record in caplog.records]
    assert any(job_id in message for message in messages)
    for message in messages:
        assert "Private-Score" not in message


def test_a_finished_job_logs_its_id_size_and_outcome(tmp_path, clock, caplog):
    caplog.set_level(logging.INFO, logger="sheet_to_midi")
    with app_client(tmp_path, clock) as client:
        job_id = finished_job(client)
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("sheet_to_midi")]
    size = len(SCALE_PNG.read_bytes())
    assert f"Job {job_id} created: {size} bytes" in messages
    assert any(m.startswith(f"Job {job_id} done: 1 of 1 pages in ") for m in messages)


def test_audiverises_log_is_kept_out_of_the_info_logs(tmp_path, clock, caplog):
    from sheet_to_midi.omr import RecognitionFailed
    from sheet_to_midi.omr.base import NO_MUSIC

    class Noisy:
        def recognise(self, pages, workdir):
            raise RecognitionFailed(NO_MUSIC, "Book title: Private Score")

    caplog.set_level(logging.INFO)
    with app_client(tmp_path, clock, engine=Noisy()) as client:
        wait(client, upload(client).json()["id"])
    assert not any("Private Score" in r.getMessage() for r in caplog.records)


def test_a_failure_quoting_the_file_keeps_its_traceback_out_of_info(tmp_path, clock, caplog):
    from sheet_to_midi.input import InputError

    def broken(*_args, **_kwargs):
        try:
            raise ValueError("parse error near <title>Private Score</title>")
        except ValueError as error:
            raise InputError("This image couldn't be read. It may be damaged.") from error

    caplog.set_level(logging.DEBUG)
    with app_client(tmp_path, clock) as client:
        original = jobs_module.prepare_pages
        jobs_module.prepare_pages = broken
        try:
            job_id = upload(client).json()["id"]
            assert wait(client, job_id)["status"] == "failed"
        finally:
            jobs_module.prepare_pages = original
    info = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert not any(r.exc_info for r in info)
    assert not any("Private Score" in r.getMessage() for r in info)
    # Still there for whoever turns DEBUG on.
    assert any(r.exc_info and r.levelno == logging.DEBUG for r in caplog.records)


# Headers


def test_job_responses_are_never_cached(tmp_path, clock):
    with app_client(tmp_path, clock) as client:
        job_id = finished_job(client)
        for path in ("", "/score.mid", "/score.musicxml", "/pages/1.png"):
            response = client.get(f"/api/jobs/{job_id}{path}")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
        assert client.get("/api/jobs/nope").headers["cache-control"] == "no-store"
        assert upload(client).headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ["/", "/static/app.js", "/api/config", "/health", "/nope"])
def test_every_response_has_the_security_headers(tmp_path, clock, path):
    with app_client(tmp_path, clock) as client:
        response = client.get(path)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_refusals_before_the_route_have_the_security_headers_too(tmp_path, clock):
    with app_client(tmp_path, clock, max_upload_mb=1) as client:
        response = client.post(
            "/api/jobs",
            content=b"x",
            headers={
                "content-type": "multipart/form-data; boundary=x",
                "content-length": "9999999",
            },
        )
    assert response.status_code == 413
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert "content-security-policy" in response.headers


def test_the_policy_allows_only_this_apps_own_scripts():
    directives = dict(
        directive.strip().split(" ", 1) for directive in CONTENT_SECURITY_POLICY.split(";")
    )
    assert directives["script-src"] == "'self'"
    assert directives["default-src"] == "'self'"
    assert directives["object-src"] == "'none'"
    assert "unsafe" not in CONTENT_SECURITY_POLICY


def test_the_api_docs_still_load_their_scripts(tmp_path, clock):
    with app_client(tmp_path, clock) as client:
        response = client.get("/docs")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"


# The page


def test_the_page_says_what_is_kept_and_for_how_long(tmp_path, clock):
    with app_client(tmp_path, clock, retention_minutes=30) as client:
        page = client.get("/").text
    assert "deleted 30 minutes after the conversion finishes" in page
    assert "isn't shared with anyone else" in page
    assert "read on this server" in page
    assert 'href="https://github.com/Audiveris/audiveris"' in page
    assert "AGPL-3.0" in page
    assert 'id="delete"' in page and "Delete my files" in page
    # The failed view can delete a failed job's files too.
    failed = page[page.index('<section id="failed"') :]
    assert 'id="delete-failed"' in failed[: failed.index("</section>")]
