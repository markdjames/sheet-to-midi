import io
import json
import re
import threading
import time
from pathlib import Path

import pypdf
import pytest
from fastapi.testclient import TestClient
from music21 import converter
from PIL import Image

from sheet_to_midi import jobs as jobs_module
from sheet_to_midi.app import create_app, download_name
from sheet_to_midi.config import Settings
from sheet_to_midi.input import PDF_ALONE
from sheet_to_midi.jobs import INTERRUPTED, UNAVAILABLE, UNEXPECTED, JobStore, NotFinished, Status
from sheet_to_midi.midi import INSTRUMENT_CHOICES, WRITE_FAILED, ConversionFailed, MidiOptions
from sheet_to_midi.omr import FakeEngine, RecognitionFailed
from sheet_to_midi.omr.base import NO_MUSIC

from .conftest import audiveris_bin
from .test_input import make_pdf
from .test_midi import programs, tempos_bpm, write_score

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
        "selected_pages": None,
        "score_tempo_bpm": 100.0,
        "options": {"tempo_bpm": None, "instrument_program": None},
        "downloads": {
            "midi": f"/api/jobs/{created['id']}/score.mid",
            "musicxml": f"/api/jobs/{created['id']}/score.musicxml",
        },
    }

    midi = client.get(job["downloads"]["midi"])
    assert midi.status_code == 200
    assert midi.headers["content-type"] == "audio/midi"
    assert midi.headers["cache-control"] == "no-store"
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


def test_only_the_selected_pages_are_recognised(tmp_path):
    engine = FakeEngine(SCALE_XML)
    with TestClient(create_app(settings(tmp_path), engine=engine)) as client:
        response = upload_bytes(client, make_pdf(3), "Three pages.pdf", pages="3, 1")
        assert response.status_code == 202
        job = wait(client, response.json()["id"])
    assert job["status"] == "done"
    assert (job["pages"], job["selected_pages"]) == (3, [1, 3])
    assert [[page.name for page in call] for call in engine.calls] == [
        ["page-001.png", "page-003.png"]
    ]
    # Every page is still rendered, for the preview of the originals.
    assert all(
        client.get(f"/api/jobs/{job['id']}/pages/{n}.png").status_code == 200 for n in (1, 2, 3)
    )


def test_no_page_selection_recognises_every_page(tmp_path):
    engine = FakeEngine(SCALE_XML)
    with TestClient(create_app(settings(tmp_path), engine=engine)) as client:
        job = wait(client, upload_bytes(client, make_pdf(2), "x.pdf", pages=" ").json()["id"])
    assert (job["status"], job["selected_pages"]) == ("done", None)
    assert [[page.name for page in call] for call in engine.calls] == [
        ["page-001.png", "page-002.png"]
    ]


def test_selecting_a_page_the_file_does_not_have_fails_the_job(tmp_path):
    engine = FakeEngine(SCALE_XML)
    with TestClient(create_app(settings(tmp_path), engine=engine)) as client:
        job = wait(client, upload_bytes(client, make_pdf(2), "x.pdf", pages="1-3").json()["id"])
    assert job["status"] == "failed"
    assert job["error"] == "This file has 2 pages, so page 3 isn't in it."
    assert engine.calls == []


@pytest.mark.parametrize("pages", ["one", "1-", "2-1", "0", "1,,2", "1;2", "21"])
def test_a_malformed_page_selection_is_refused_in_the_request(client, pages):
    response = upload(client, pages=pages)
    assert response.status_code == 400
    assert response.json()["detail"]


def remake(client: TestClient, job_id: str, body: object):
    return client.post(f"/api/jobs/{job_id}/midi", json=body)


def test_the_midi_is_made_again_without_recognition_or_touching_the_musicxml(tmp_path):
    engine = FakeEngine(SCALE_XML)
    app = create_app(settings(tmp_path), engine=engine)
    with TestClient(app) as client:
        job_id = wait(client, upload(client).json()["id"])["id"]
        musicxml = client.get(f"/api/jobs/{job_id}/score.musicxml").content
        assert tempos_bpm(app.state.jobs.midi(job_id)) == [100.0]
        assert set(programs(app.state.jobs.midi(job_id))) == {0}

        response = remake(client, job_id, {"tempo_bpm": 63, "instrument_program": 73})
        assert response.status_code == 200
        assert response.json()["options"] == {"tempo_bpm": 63.0, "instrument_program": 73}
        assert response.json()["score_tempo_bpm"] == 100.0
        midi = tmp_path / "remade.mid"
        midi.write_bytes(client.get(f"/api/jobs/{job_id}/score.mid").content)
        assert tempos_bpm(midi) == [63.0]
        assert set(programs(midi)) == {73}
        assert pitches(midi) == SCALE
        assert client.get(f"/api/jobs/{job_id}/score.musicxml").content == musicxml

        # Null goes back to the score's own tempo and instrument.
        response = remake(client, job_id, {"tempo_bpm": None, "instrument_program": None})
        assert response.status_code == 200
        assert client.get(f"/api/jobs/{job_id}").json()["options"] == {
            "tempo_bpm": None,
            "instrument_program": None,
        }
        assert tempos_bpm(app.state.jobs.midi(job_id)) == [100.0]
        assert set(programs(app.state.jobs.midi(job_id))) == {0}
        assert client.get(f"/api/jobs/{job_id}/score.musicxml").content == musicxml
    assert len(engine.calls) == 1
    assert [p.name for p in app.state.jobs.dir(job_id).iterdir() if p.name.startswith(".")] == []


def test_upload_options_change_only_the_midi_so_keep_original_restores_the_score(tmp_path):
    source = write_score(tmp_path / "own.musicxml", ["C4", "D4", "E4", "F4"], bpm=72)
    app = create_app(settings(tmp_path), engine=FakeEngine(source))
    with TestClient(app) as client:
        job = wait(client, upload(client, tempo_bpm="150", instrument_program="56").json()["id"])
        assert job["status"] == "done"
        assert job["score_tempo_bpm"] == 72.0
        assert job["options"] == {"tempo_bpm": 150.0, "instrument_program": 56}
        assert tempos_bpm(app.state.jobs.midi(job["id"])) == [150.0]
        assert set(programs(app.state.jobs.midi(job["id"]))) == {56}

        response = remake(client, job["id"], {"tempo_bpm": None, "instrument_program": None})
        assert response.status_code == 200
    midi = app.state.jobs.midi(job["id"])
    assert tempos_bpm(midi) == [72.0]
    # The score's own instrument (a flute in write_score) comes back, not the upload's trumpet.
    assert set(programs(midi)) == {73}


def test_a_remake_that_fails_keeps_the_midi_from_before(client, tmp_path, monkeypatch):
    job_id = wait(client, upload(client).json()["id"])["id"]
    before = client.get(f"/api/jobs/{job_id}/score.mid").content

    def broken(*_args, **_kwargs):
        raise ConversionFailed(WRITE_FAILED)

    monkeypatch.setattr(jobs_module, "to_midi", broken)
    response = remake(client, job_id, {"tempo_bpm": 90})
    assert response.status_code == 422
    assert response.json()["detail"] == WRITE_FAILED
    assert client.get(f"/api/jobs/{job_id}/score.mid").content == before
    assert client.get(f"/api/jobs/{job_id}").json()["options"]["tempo_bpm"] is None
    job_dir = tmp_path / "data" / "jobs" / job_id
    assert [p.name for p in job_dir.iterdir() if p.name.startswith(".")] == []


def test_a_remake_already_running_is_refused_not_waited_for(client, tmp_path, monkeypatch):
    job_id = wait(client, upload(client).json()["id"])["id"]
    started = threading.Event()
    release = threading.Event()
    real = jobs_module.to_midi

    def slow(*args, **kwargs):
        started.set()
        release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(jobs_module, "to_midi", slow)
    results = []
    first = threading.Thread(
        target=lambda: results.append(remake(client, job_id, {"tempo_bpm": 90}).status_code)
    )
    first.start()
    assert started.wait(10)
    second = remake(client, job_id, {"tempo_bpm": 120})
    assert second.status_code == 429
    assert second.headers["retry-after"] == "2"
    release.set()
    first.join(10)
    assert results == [200]
    assert remake(client, job_id, {"tempo_bpm": 120}).status_code == 200


def test_at_most_a_few_remakes_run_at_once(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs")
    monkeypatch.setattr(jobs_module, "MAX_REMAKES", 1)
    busy = store.create(b"x", "a.png", MidiOptions())
    other = store.create(b"x", "b.png", MidiOptions())
    store._remaking.add(busy.id)
    with pytest.raises(jobs_module.Busy):
        store.remake_midi(other.id, MidiOptions())
    store._remaking.clear()
    with pytest.raises(NotFinished):
        store.remake_midi(other.id, MidiOptions())
    assert store._remaking == set()


def test_a_large_midi_options_body_is_refused(client):
    job_id = wait(client, upload(client).json()["id"])["id"]
    big = b'{"tempo_bpm": 90' + b" " * 5000 + b"}"
    response = client.post(f"/api/jobs/{job_id}/midi", content=big)
    assert response.status_code == 413

    def chunks():
        yield b'{"tempo_bpm": 90'
        yield b" " * 5000
        yield b"}"

    response = client.post(f"/api/jobs/{job_id}/midi", content=chunks())
    assert response.status_code == 413


def test_every_offered_instrument_can_be_chosen(client, tmp_path):
    job_id = wait(client, upload(client).json()["id"])["id"]
    for program in INSTRUMENT_CHOICES:
        assert remake(client, job_id, {"instrument_program": program}).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"tempo_bpm": 19},
        {"tempo_bpm": 301},
        {"tempo_bpm": "90"},
        {"tempo_bpm": True},
        {"instrument_program": 1},
        {"instrument_program": 128},
        {"instrument_program": "0"},
        {"instrument_program": 0.0},
        {"instrument_program": False},
        {"tempo": 90},
        [90, 0],
        "90",
        None,
    ],
)
def test_bad_midi_options_are_refused(client, body):
    job_id = wait(client, upload(client).json()["id"])["id"]
    response = remake(client, job_id, body)
    assert response.status_code == 400
    assert response.json()["detail"]


def test_a_body_that_is_not_json_is_refused(client):
    job_id = wait(client, upload(client).json()["id"])["id"]
    response = client.post(f"/api/jobs/{job_id}/midi", content=b"tempo=90")
    assert response.status_code == 400


@pytest.mark.parametrize("bpm", [20, 300, 87.5])
def test_tempo_limits_are_inclusive(client, bpm):
    job_id = wait(client, upload(client).json()["id"])["id"]
    assert remake(client, job_id, {"tempo_bpm": bpm}).status_code == 200


def test_the_midi_of_an_unfinished_job_is_not_made_again(tmp_path):
    store = JobStore(tmp_path / "data" / "jobs")
    job = store.create(SCALE_PNG.read_bytes(), "x.png", MidiOptions())
    client = TestClient(create_app(settings(tmp_path), engine=FakeEngine(SCALE_XML)))
    assert remake(client, job.id, {"tempo_bpm": 90}).status_code == 409
    with pytest.raises(NotFinished):
        store.remake_midi(job.id, MidiOptions(tempo_bpm=90))


@pytest.mark.parametrize("job_id", ["nope", "A" * 22, "..%2F..%2Fetc"])
def test_the_midi_of_an_unknown_job_is_not_found(client, job_id):
    assert remake(client, job_id, {"tempo_bpm": 90}).status_code == 404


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


def test_an_image_with_too_many_pixels_is_refused_in_the_request(tmp_path):
    app = create_app(settings(tmp_path, max_image_pixels=100), engine=FakeEngine(SCALE_XML))
    with TestClient(app) as client:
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
        health = client.get("/health")
        assert health.status_code == 503
        assert health.json()["failed"] == ["audiveris"]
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
def test_end_to_end_with_audiveris(tmp_path, monkeypatch):
    # Where Audiveris would keep its own log if the engine didn't point it into the job.
    outside = tmp_path / "user-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(outside))
    app = create_app(settings(tmp_path, audiveris_bin=audiveris_bin()))
    with TestClient(app) as client:
        job = wait(client, upload(client).json()["id"], timeout=600)
        assert job["status"] == "done", job
        midi = client.get(job["downloads"]["midi"])
    assert midi.status_code == 200
    # The JVM took the heap cap: the launcher's own -Xmx8G would otherwise win.
    log = next((tmp_path / "data" / "jobs").glob("*/musicxml/audiveris.log")).read_text()
    assert re.search(r"^Picked up _JAVA_OPTIONS: .*-Xmx1g$", log, re.MULTILINE), log
    (tmp_path / "got.mid").write_bytes(midi.content)
    assert pitches(tmp_path / "got.mid") == SCALE
    # Audiveris's own log is in the job's directory, so it is deleted with it, and nothing
    # was written outside DATA_DIR.
    assert list((tmp_path / "data" / "jobs").glob("*/musicxml/cache/AudiverisLtd/**/*.log"))
    assert not outside.exists()


# Several images as the pages of one score


def page_png(width: int, height: int) -> bytes:
    """A blank page whose size tells it apart from the others."""
    buffer = io.BytesIO()
    Image.new("L", (width, height), 255).save(buffer, format="PNG")
    return buffer.getvalue()


PORTRAIT = page_png(1600, 2000)
LANDSCAPE = page_png(2000, 1600)
SQUARE = page_png(1800, 1800)


def upload_files(client: TestClient, files: list[tuple[str, bytes]], **form):
    return client.post(
        "/api/jobs",
        files=[("file", (name, data, "application/octet-stream")) for name, data in files],
        data=form,
    )


def test_several_images_are_one_job_with_a_page_each_in_the_order_sent(tmp_path):
    engine = FakeEngine(SCALE_XML)
    with TestClient(create_app(settings(tmp_path), engine=engine)) as client:
        response = upload_files(client, [("b.png", LANDSCAPE), ("a.png", PORTRAIT)])
        assert response.status_code == 202
        job = wait(client, response.json()["id"])
        assert (job["status"], job["pages"], job["selected_pages"]) == ("done", 2, None)
        sizes = []
        for number in (1, 2):
            page = client.get(f"/api/jobs/{job['id']}/pages/{number}.png")
            assert page.status_code == 200
            with Image.open(io.BytesIO(page.content)) as image:
                sizes.append(image.size)
        midi = client.get(job["downloads"]["midi"])
        musicxml = client.get(job["downloads"]["musicxml"])
    # The pages are in the order sent, not by name.
    assert sizes == [(2000, 1600), (1600, 2000)]
    assert [[page.name for page in call] for call in engine.calls] == [
        ["page-001.png", "page-002.png"]
    ]
    # One score, joined from both pages, named after the first file.
    assert 'filename="b.mid"' in midi.headers["content-disposition"]
    (tmp_path / "got.musicxml").write_bytes(musicxml.content)
    assert pitches(tmp_path / "got.musicxml") == SCALE * 2


def test_each_uploaded_image_is_kept_in_the_job_in_order(client, tmp_path):
    job_id = upload_files(client, [("1.png", PORTRAIT), ("2.png", LANDSCAPE), ("3.png", SQUARE)])
    job_id = job_id.json()["id"]
    wait(client, job_id)
    job_dir = tmp_path / "data" / "jobs" / job_id
    assert (job_dir / "upload").read_bytes() == PORTRAIT
    assert (job_dir / "upload-2").read_bytes() == LANDSCAPE
    assert (job_dir / "upload-3").read_bytes() == SQUARE
    assert json.loads((job_dir / "job.json").read_text())["uploads"] == 3


def test_a_jpeg_and_a_png_together_are_fine(client):
    buffer = io.BytesIO()
    Image.new("L", (1600, 2000), 255).save(buffer, format="JPEG")
    job = wait(
        client,
        upload_files(client, [("a.jpg", buffer.getvalue()), ("b.png", PORTRAIT)]).json()["id"],
    )
    assert (job["status"], job["pages"]) == ("done", 2)


def test_the_page_selection_picks_among_the_images(tmp_path):
    engine = FakeEngine(SCALE_XML)
    with TestClient(create_app(settings(tmp_path), engine=engine)) as client:
        files = [("a.png", PORTRAIT), ("b.png", LANDSCAPE), ("c.png", SQUARE)]
        job = wait(client, upload_files(client, files, pages="3,1").json()["id"])
    assert (job["status"], job["pages"], job["selected_pages"]) == ("done", 3, [1, 3])
    assert [[page.name for page in call] for call in engine.calls] == [
        ["page-001.png", "page-003.png"]
    ]


@pytest.mark.parametrize(
    "files",
    [
        [("a.pdf", "pdf"), ("b.png", "png")],
        [("a.png", "png"), ("b.pdf", "pdf")],
        [("a.pdf", "pdf"), ("b.pdf", "pdf")],
    ],
)
def test_a_pdf_with_any_other_file_is_refused(client, tmp_path, files):
    data = {"pdf": make_pdf(1), "png": PORTRAIT}
    response = upload_files(client, [(name, data[kind]) for name, kind in files])
    assert response.status_code == 400
    assert response.json()["detail"] == PDF_ALONE
    assert not list((tmp_path / "data").glob("jobs/*"))


def test_more_images_than_the_page_limit_are_refused(tmp_path):
    with TestClient(create_app(settings(tmp_path, max_pages=2))) as client:
        response = upload_files(client, [("a.png", PORTRAIT)] * 3)
    assert response.status_code == 400
    assert response.json()["detail"] == "That's 3 files; the limit is 2 pages."
    assert not list((tmp_path / "data").glob("jobs/*"))


def test_images_over_the_size_limit_together_are_refused(tmp_path):
    # Each is well under 1 MB; together they are over it.
    padded = PORTRAIT + b"\0" * (600 * 1024)
    with TestClient(create_app(settings(tmp_path, max_upload_mb=1))) as client:
        assert upload_files(client, [("a.png", padded)]).status_code != 413
        response = upload_files(client, [("a.png", padded), ("b.png", padded)])
    assert response.status_code == 413
    assert "1 MB" in response.json()["detail"]


def test_images_just_over_the_size_limit_together_are_refused_by_the_route(tmp_path):
    # Under the limit plus the multipart allowance, so the route's own count refuses them.
    half = PORTRAIT + b"\0" * (520 * 1024 - len(PORTRAIT))
    with TestClient(create_app(settings(tmp_path, max_upload_mb=1))) as client:
        response = upload_files(client, [("a.png", half), ("b.png", half)])
    assert response.status_code == 413
    assert response.json()["detail"] == "These files are too large; the limit is 1 MB."


def test_a_damaged_second_image_is_refused_naming_it(client, tmp_path):
    damaged = PORTRAIT[:8] + b"not really a PNG"
    response = upload_files(client, [("a.png", PORTRAIT), ("b.png", damaged)])
    assert response.status_code == 400
    assert response.json()["detail"] == (
        "File 2 of 2: This image couldn't be read. It may be damaged."
    )
    assert not list((tmp_path / "data").glob("jobs/*"))


def test_a_second_file_of_another_type_is_refused_naming_it(client):
    response = upload_files(client, [("a.png", PORTRAIT), ("b.txt", b"just notes")])
    assert response.status_code == 400
    assert response.json()["detail"].startswith("File 2 of 2: This file isn't a PDF, PNG or JPEG")


def test_an_image_with_too_many_pixels_among_several_is_413(tmp_path):
    with TestClient(create_app(settings(tmp_path, max_image_pixels=3_500_000))) as client:
        response = upload_files(client, [("a.png", PORTRAIT), ("b.png", page_png(2000, 2000))])
    assert response.status_code == 413
    assert response.json()["detail"].startswith("File 2 of 2: This image is 2000 x 2000 pixels")
