import io
import json
import threading
import time
from pathlib import Path

import pypdf
import pytest
from fastapi.testclient import TestClient
from music21 import converter

from sheet_to_midi.app import create_app, download_name
from sheet_to_midi.config import Settings
from sheet_to_midi.jobs import INTERRUPTED, UNAVAILABLE, UNEXPECTED, JobStore, Status
from sheet_to_midi.midi import MidiOptions
from sheet_to_midi.omr import FakeEngine, RecognitionFailed
from sheet_to_midi.omr.base import NO_MUSIC

from .conftest import audiveris_bin
from .test_input import make_pdf
from .test_midi import programs, tempos_bpm

FIXTURES = Path(__file__).parent / "fixtures"
SCALE_XML = FIXTURES / "c-major-scale.musicxml"
SCALE_PNG = FIXTURES / "c-major-scale.png"
SCALE = ["C4", "D4", "E4", "F4", "G4", "A4", "B4", "C5"]


def settings(tmp_path: Path, **overrides) -> Settings:
    return Settings(**{"audiveris_bin": None, "data_dir": tmp_path / "data", **overrides})


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(settings(tmp_path), engine=FakeEngine(SCALE_XML))) as client:
        yield client


def upload(client: TestClient, path: Path = SCALE_PNG, name: str | None = None, **form):
    return upload_bytes(client, path.read_bytes(), name or path.name, **form)


def upload_bytes(client: TestClient, data: bytes, name: str, **form):
    return client.post(
        "/api/jobs", files={"file": (name, data, "application/octet-stream")}, data=form
    )


def wait(client: TestClient, job_id: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        body = client.get(f"/api/jobs/{job_id}").json()
        if body["status"] in ("done", "failed") or time.monotonic() > deadline:
            return body
        time.sleep(0.05)


def pitches(path: Path) -> list[str]:
    return [n.nameWithOctave for n in converter.parse(path, forceSource=True).flatten().notes]


def test_upload_poll_and_download_both_files(client, tmp_path):
    response = upload(client, name="Bach: Minuet in G.png")
    assert response.status_code == 202
    created = response.json()
    assert created["status"] == "queued"

    job = wait(client, created["id"])
    assert job == {
        "id": created["id"],
        "status": "done",
        "stage": None,
        "error": None,
        "pages": 1,
        "downloads": {
            "midi": f"/api/jobs/{created['id']}/score.mid",
            "musicxml": f"/api/jobs/{created['id']}/score.musicxml",
        },
    }

    midi = client.get(job["downloads"]["midi"])
    assert midi.status_code == 200
    assert midi.headers["content-type"] == "audio/midi"
    assert 'filename="Bach- Minuet in G.mid"' in midi.headers["content-disposition"]
    (tmp_path / "got.mid").write_bytes(midi.content)
    assert pitches(tmp_path / "got.mid") == SCALE

    xml = client.get(job["downloads"]["musicxml"])
    assert xml.status_code == 200
    assert 'filename="Bach- Minuet in G.musicxml"' in xml.headers["content-disposition"]
    (tmp_path / "got.musicxml").write_bytes(xml.content)
    assert pitches(tmp_path / "got.musicxml") == SCALE


def test_job_directory_keeps_every_step(client, tmp_path):
    job_id = upload(client).json()["id"]
    wait(client, job_id)
    job_dir = tmp_path / "data" / "jobs" / job_id
    assert (job_dir / "upload").read_bytes() == SCALE_PNG.read_bytes()
    assert [p.name for p in (job_dir / "pages").iterdir()] == ["page-001.png"]
    assert [p.name for p in (job_dir / "musicxml").iterdir()] == ["page-001.musicxml"]
    assert (job_dir / "score.mid").is_file()
    assert (job_dir / "score.musicxml").is_file()
    assert json.loads((job_dir / "job.json").read_text())["status"] == "done"


def test_job_ids_are_random_and_unguessable(client):
    ids = {upload(client).json()["id"] for _ in range(3)}
    assert len(ids) == 3
    assert all(len(job_id) >= 22 for job_id in ids)


def test_tempo_and_instrument_reach_the_midi(tmp_path):
    engine = FakeEngine(SCALE_XML)
    app = create_app(settings(tmp_path), engine=engine)
    with TestClient(app) as client:
        job_id = upload(client, tempo_bpm="72", instrument_program="40").json()["id"]
        assert wait(client, job_id)["status"] == "done"
    stored = app.state.jobs.get(job_id)
    assert stored.options == MidiOptions(tempo_bpm=72.0, instrument_program=40)
    midi_path = app.state.jobs.midi(job_id)
    assert tempos_bpm(midi_path) == [72.0]
    assert set(programs(midi_path)) == {40}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tempo_bpm", "fast"),
        ("tempo_bpm", "0"),
        ("tempo_bpm", "nan"),
        ("instrument_program", "128"),
        ("instrument_program", "piano"),
        ("instrument_program", "4.5"),
    ],
)
def test_bad_options_are_refused(client, field, value):
    response = upload(client, **{field: value})
    assert response.status_code == 400
    assert response.json()["detail"]


def test_blank_options_mean_the_scores_own(client):
    assert upload(client, tempo_bpm="", instrument_program=" ").status_code == 202


def test_a_bad_file_type_is_refused(client, tmp_path):
    text = tmp_path / "notes.txt"
    text.write_text("not music")
    response = upload(client, text)
    assert response.status_code == 400
    assert "isn't a PDF, PNG or JPEG" in response.json()["detail"]
    assert not list((tmp_path / "data").glob("jobs/*"))


def test_a_too_large_file_is_refused(tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(SCALE_PNG.read_bytes()[:8] + b"\0" * (1024 * 1024 + 1))
    with TestClient(
        create_app(settings(tmp_path, max_upload_mb=1), engine=FakeEngine(SCALE_XML))
    ) as client:
        response = upload(client, big)
    assert response.status_code == 413
    assert "1 MB" in response.json()["detail"]


def test_a_body_far_over_the_limit_is_refused_while_it_is_received(tmp_path):
    app = create_app(settings(tmp_path, max_upload_mb=1), engine=FakeEngine(SCALE_XML))
    with TestClient(app) as client:
        response = upload_bytes(client, SCALE_PNG.read_bytes() + b"\0" * (3 * 1024 * 1024), "x.png")
    assert response.status_code == 413
    assert response.json()["detail"] == "This file is too large; the limit is 1 MB."
    assert not list((tmp_path / "data").glob("jobs/*"))


def test_a_streamed_body_without_a_length_is_cut_off_at_the_limit(tmp_path):
    # No Content-Length, so the limit is enforced on the bytes as they arrive.
    def body():
        boundary = b"--b\r\n"
        yield boundary + b'Content-Disposition: form-data; name="file"; filename="x.png"\r\n\r\n'
        for _ in range(64):
            yield b"\0" * 64 * 1024

    app = create_app(settings(tmp_path, max_upload_mb=1), engine=FakeEngine(SCALE_XML))
    with TestClient(app) as client:
        response = client.post(
            "/api/jobs", content=body(), headers={"content-type": "multipart/form-data; boundary=b"}
        )
    assert response.status_code == 413
    assert response.json()["detail"] == "This file is too large; the limit is 1 MB."


def test_a_pdf_is_transcribed_page_by_page(client):
    job = wait(client, upload_bytes(client, make_pdf(2), "Two pages.pdf").json()["id"])
    assert (job["status"], job["pages"]) == ("done", 2)
    midi = client.get(job["downloads"]["midi"])
    assert 'filename="Two pages.mid"' in midi.headers["content-disposition"]


def test_too_many_pages_is_refused_in_the_request(tmp_path):
    app = create_app(settings(tmp_path, max_pages=2), engine=FakeEngine(SCALE_XML))
    with TestClient(app) as client:
        response = upload_bytes(client, make_pdf(3), "long.pdf")
    assert response.status_code == 400
    assert response.json()["detail"] == "This PDF has 3 pages; the limit is 2."


def test_a_password_protected_pdf_is_refused_in_the_request(client):
    writer = pypdf.PdfWriter(clone_from=io.BytesIO(make_pdf(1)))
    writer.encrypt(user_password="secret", owner_password="owner", algorithm="RC4-128")
    buffer = io.BytesIO()
    writer.write(buffer)
    response = upload_bytes(client, buffer.getvalue(), "locked.pdf")
    assert response.status_code == 400
    assert "password" in response.json()["detail"]


@pytest.mark.parametrize("data", [b"%PDF-1.7 nonsense", b"\x89PNG\r\n\x1a\nnonsense"])
def test_a_file_whose_header_is_unreadable_is_refused_in_the_request(client, data):
    response = upload_bytes(client, data, "broken")
    assert response.status_code == 400
    assert "couldn't be read" in response.json()["detail"]


def test_an_image_with_too_many_pixels_is_refused_in_the_request(client, monkeypatch):
    monkeypatch.setattr("sheet_to_midi.input.MAX_PIXELS", 100)
    response = upload(client)
    assert response.status_code == 413
    assert "pixels" in response.json()["detail"]


def test_an_unreadable_upload_fails_the_job_with_the_input_message(client, tmp_path):
    broken = tmp_path / "broken.png"
    broken.write_bytes(SCALE_PNG.read_bytes()[:100])
    job = wait(client, upload(client, broken).json()["id"])
    assert job["status"] == "failed"
    assert job["stage"] == "rendering"
    assert job["error"] == "This image couldn't be read. It may be damaged."


def test_an_engine_failure_fails_the_job_with_its_message(tmp_path):
    with TestClient(create_app(settings(tmp_path), engine=FakeEngine(None))) as client:
        job = wait(client, upload(client).json()["id"])
    assert job["status"] == "failed"
    assert job["stage"] == "recognising"
    assert job["error"] == NO_MUSIC
    assert job["downloads"] is None


def test_an_unexpected_error_fails_the_job_without_details(tmp_path):
    class Broken:
        def recognise(self, pages, workdir):
            raise RuntimeError("/secret/path exploded")

    with TestClient(create_app(settings(tmp_path), engine=Broken())) as client:
        job = wait(client, upload(client).json()["id"])
    assert (job["status"], job["error"]) == ("failed", UNEXPECTED)


def test_recognition_log_is_not_shown_to_the_user(tmp_path):
    class Noisy:
        def recognise(self, pages, workdir):
            raise RecognitionFailed(NO_MUSIC, "java.lang.Exception at /opt/secret")

    with TestClient(create_app(settings(tmp_path), engine=Noisy())) as client:
        job = wait(client, upload(client).json()["id"])
    assert job["error"] == NO_MUSIC


def test_no_engine_installed_fails_the_job_but_not_the_app(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.get("/health").status_code == 200
        job = wait(client, upload(client).json()["id"])
    assert (job["status"], job["error"]) == ("failed", UNAVAILABLE)


def test_a_name_in_another_script_is_kept_in_filename_star(client):
    job = wait(client, upload(client, name="Für Elise.png").json()["id"])
    disposition = client.get(job["downloads"]["midi"]).headers["content-disposition"]
    assert disposition == (
        "attachment; filename=\"F-r Elise.mid\"; filename*=UTF-8''F%C3%BCr%20Elise.mid"
    )


@pytest.mark.parametrize("job_id", ["nope", "A" * 22, "..%2F..%2Fetc", "%2E%2E"])
def test_unknown_ids_are_not_found(client, job_id):
    for path in ("", "/score.mid", "/score.musicxml"):
        assert client.get(f"/api/jobs/{job_id}{path}").status_code == 404


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def test_each_rendered_page_is_served(client):
    job = wait(client, upload_bytes(client, make_pdf(2), "Two pages.pdf").json()["id"])
    for number in (1, 2):
        response = client.get(f"/api/jobs/{job['id']}/pages/{number}.png")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(PNG_SIGNATURE)


def test_an_image_upload_is_served_as_page_one(client):
    job = wait(client, upload(client).json()["id"])
    response = client.get(f"/api/jobs/{job['id']}/pages/1.png")
    assert response.status_code == 200
    assert response.content.startswith(PNG_SIGNATURE)


@pytest.mark.parametrize("page", ["0", "2", "3", "-1", "01", "1.0", "x", "99999", "1.png"])
def test_a_page_out_of_range_is_not_found(client, page):
    job = wait(client, upload(client).json()["id"])
    response = client.get(f"/api/jobs/{job['id']}/pages/{page}.png")
    assert response.status_code == 404
    assert response.json()["detail"] == "This job has no such page."


@pytest.mark.parametrize("job_id", ["nope", "A" * 22, "..%2F..%2Fetc", "%2E%2E"])
def test_pages_of_unknown_jobs_are_not_found(client, job_id):
    assert client.get(f"/api/jobs/{job_id}/pages/1.png").status_code == 404


def test_pages_are_not_found_before_they_are_rendered(tmp_path):
    store = JobStore(tmp_path / "data" / "jobs")
    job = store.create(SCALE_PNG.read_bytes(), "x.png", MidiOptions())
    client = TestClient(create_app(settings(tmp_path), engine=FakeEngine(SCALE_XML)))
    assert client.get(f"/api/jobs/{job.id}/pages/1.png").status_code == 404


def test_a_page_whose_image_is_missing_is_not_found(client, tmp_path):
    job = wait(client, upload(client).json()["id"])
    JobStore(tmp_path / "data" / "jobs").page(job["id"], 1).unlink()
    response = client.get(f"/api/jobs/{job['id']}/pages/1.png")
    assert response.status_code == 404
    assert response.json()["detail"] == "This job has no such page."


def test_pages_of_a_job_that_failed_to_render_are_not_found(client, tmp_path):
    broken = tmp_path / "broken.png"
    broken.write_bytes(SCALE_PNG.read_bytes()[:100])
    job = wait(client, upload(client, broken).json()["id"])
    assert job["status"] == "failed"
    assert client.get(f"/api/jobs/{job['id']}/pages/1.png").status_code == 404


def test_downloads_wait_for_the_job_to_finish(tmp_path):
    store = JobStore(tmp_path / "data" / "jobs")
    job = store.create(SCALE_PNG.read_bytes(), "x.png", MidiOptions())
    app = create_app(settings(tmp_path), engine=FakeEngine(SCALE_XML))
    client = TestClient(app)  # no lifespan: the queued job is left as it is
    assert client.get(f"/api/jobs/{job.id}").json()["status"] == "queued"
    assert client.get(f"/api/jobs/{job.id}/score.mid").status_code == 409


def test_jobs_interrupted_by_a_restart_are_failed(tmp_path):
    store = JobStore(tmp_path / "data" / "jobs")
    queued = store.create(SCALE_PNG.read_bytes(), "a.png", MidiOptions())
    processing = store.create(SCALE_PNG.read_bytes(), "b.png", MidiOptions())
    store.update(processing.id, status=Status.PROCESSING, stage="recognising")

    with TestClient(create_app(settings(tmp_path), engine=FakeEngine(SCALE_XML))) as client:
        for job_id in (queued.id, processing.id):
            job = client.get(f"/api/jobs/{job_id}").json()
            assert (job["status"], job["error"]) == ("failed", INTERRUPTED)


def test_a_damaged_job_file_is_not_found_and_does_not_stop_the_app(tmp_path):
    store = JobStore(tmp_path / "data" / "jobs")
    bad_status = store.create(b"x", "a.png", MidiOptions())
    (store.dir(bad_status.id) / "job.json").write_text('{"id": "x", "status": "lost"}')
    not_a_dict = store.create(b"x", "b.png", MidiOptions())
    (store.dir(not_a_dict.id) / "job.json").write_text("[]")
    with TestClient(create_app(settings(tmp_path), engine=FakeEngine(SCALE_XML))) as client:
        for job_id in (bad_status.id, not_a_dict.id):
            assert client.get(f"/api/jobs/{job_id}").status_code == 404


@pytest.mark.parametrize("limit", [1, 2])
def test_no_more_jobs_run_at_once_than_the_limit(tmp_path, limit):
    lock = threading.Lock()
    running = 0
    most = 0

    class Slow(FakeEngine):
        def recognise(self, pages, workdir):
            nonlocal running, most
            with lock:
                running += 1
                most = max(most, running)
            time.sleep(0.2)
            with lock:
                running -= 1
            return super().recognise(pages, workdir)

    app = create_app(settings(tmp_path, max_concurrent_jobs=limit), engine=Slow(SCALE_XML))
    with TestClient(app) as client:
        ids = [upload(client).json()["id"] for _ in range(4)]
        assert all(wait(client, job_id)["status"] == "done" for job_id in ids)
    assert most == limit


def test_settings_read_max_concurrent_jobs(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_JOBS", "3")
    assert Settings.from_env().max_concurrent_jobs == 3
    monkeypatch.delenv("MAX_CONCURRENT_JOBS")
    assert Settings.from_env().max_concurrent_jobs == 1
    monkeypatch.setenv("MAX_CONCURRENT_JOBS", "0")
    with pytest.raises(ValueError):
        Settings.from_env()


@pytest.mark.parametrize(
    ("uploaded", "expected"),
    [
        ("Minuet.pdf", "Minuet.mid"),
        ("C:\\Users\\me\\Scores\\Minuet.pdf", "Minuet.mid"),
        ("../../etc/passwd", "passwd.mid"),
        ('evil"; filename="x.exe.png', "evil- filename-x.exe.mid"),
        ("Für Elise.png", "F-r Elise.mid"),
        ("", "score.mid"),
        ("....", "score.mid"),
        (".hidden", "hidden.mid"),
        ("a" * 300 + ".pdf", "a" * 80 + ".mid"),
    ],
)
def test_download_names_are_sanitised(uploaded, expected):
    assert download_name(uploaded, ".mid") == expected


@pytest.mark.audiveris
def test_end_to_end_with_audiveris(tmp_path):
    app = create_app(settings(tmp_path, audiveris_bin=audiveris_bin()))
    with TestClient(app) as client:
        job = wait(client, upload(client).json()["id"], timeout=600)
        assert job["status"] == "done", job
        midi = client.get(job["downloads"]["midi"])
    assert midi.status_code == 200
    (tmp_path / "got.mid").write_bytes(midi.content)
    assert pitches(tmp_path / "got.mid") == SCALE
