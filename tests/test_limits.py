import asyncio
import io
import os
import struct
import threading
import zlib
from pathlib import Path

import pypdf
import pytest
from fastapi.testclient import TestClient

from sheet_to_midi.app import QUEUE_FULL, create_app
from sheet_to_midi.config import Settings
from sheet_to_midi.jobs import JobRunner, JobStore
from sheet_to_midi.limits import RateLimiter, client_address
from sheet_to_midi.omr import AudiverisEngine, FakeEngine, make_engine
from sheet_to_midi.omr.audiveris import heap_bytes

from .test_jobs import (
    SCALE_PNG,
    SCALE_XML,
    settings,
    upload,
    upload_bytes,
    upload_files,
    wait,
)
from .test_omr import fake_binary, pages


def app_client(tmp_path: Path, engine=None, **overrides) -> TestClient:
    return TestClient(
        create_app(settings(tmp_path, **overrides), engine=engine or FakeEngine(SCALE_XML))
    )


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# Rate limit


def test_the_eleventh_upload_in_an_hour_gets_429_with_retry_after(tmp_path):
    with app_client(tmp_path, max_queued_jobs=100) as client:
        for _ in range(10):
            assert upload(client).status_code == 202
        response = upload(client)
    assert response.status_code == 429
    assert 3500 < int(response.headers["retry-after"]) <= 3600
    assert response.json()["detail"] == (
        "You've reached the limit of 10 uploads an hour. Please try again in 60 minutes."
    )
    assert len(list((tmp_path / "data" / "jobs").iterdir())) == 10


def test_the_limit_comes_from_the_settings_and_refused_uploads_are_not_read(tmp_path):
    read = 0

    def body():
        nonlocal read
        for _ in range(16):
            read += 1
            yield b"\0" * 1024

    with app_client(tmp_path, rate_limit_per_hour=1) as client:
        assert upload(client).status_code == 202
        response = client.post(
            "/api/jobs", content=body(), headers={"content-type": "multipart/form-data; boundary=b"}
        )
    assert response.status_code == 429
    assert "limit of 1 upload an hour" in response.json()["detail"]
    assert read <= 1


def test_other_routes_are_not_rate_limited(tmp_path):
    with app_client(tmp_path, rate_limit_per_hour=1) as client:
        job_id = upload(client).json()["id"]
        assert wait(client, job_id)["status"] == "done"
        for _ in range(5):
            assert client.get(f"/api/jobs/{job_id}").status_code == 200
            assert client.get("/api/config").status_code == 200
        midi = client.post(f"/api/jobs/{job_id}/midi", json={"tempo_bpm": 90})
        assert midi.status_code == 200


def test_the_window_slides_and_refusals_are_not_counted():
    clock = Clock()
    limiter = RateLimiter(2, window_s=3600, clock=clock)
    assert limiter.hit("a") is None
    clock.now += 600
    assert limiter.hit("a") is None
    clock.now += 600
    assert limiter.hit("a") == 2400
    assert limiter.hit("b") is None
    clock.now += 2399.5
    assert limiter.hit("a") == 1
    clock.now += 0.5
    assert limiter.hit("a") is None
    # The refusals above weren't counted: only the uploads at 1600 and 4600 are.
    assert limiter.hit("a") == 600


def test_clients_out_of_the_window_are_forgotten():
    clock = Clock()
    limiter = RateLimiter(1, window_s=3600, clock=clock)
    for n in range(100):
        limiter.hit(f"10.0.0.{n}")
    clock.now += 3600
    limiter.hit("10.0.1.1")
    assert set(limiter._uploads) == {"10.0.1.1"}


def test_x_forwarded_for_is_ignored_unless_the_proxy_is_trusted(tmp_path):
    with app_client(tmp_path, rate_limit_per_hour=1) as client:
        assert upload_xff(client, "203.0.113.1").status_code == 202
        assert upload_xff(client, "203.0.113.2").status_code == 429


def test_with_a_trusted_proxy_each_forwarded_client_has_its_own_limit(tmp_path):
    with app_client(tmp_path, rate_limit_per_hour=1, trust_proxy=True) as client:
        assert upload_xff(client, "203.0.113.1").status_code == 202
        assert upload_xff(client, "203.0.113.2").status_code == 202
        # The entries before the proxy's own are the client's to write, so they don't count.
        assert upload_xff(client, "198.51.100.7, 203.0.113.1").status_code == 429


def upload_xff(client: TestClient, forwarded_for: str):
    return client.post(
        "/api/jobs",
        files={"file": ("x.png", SCALE_PNG.read_bytes(), "image/png")},
        headers={"X-Forwarded-For": forwarded_for},
    )


@pytest.mark.parametrize(
    ("headers", "trust", "expected"),
    [
        ([], False, "10.0.0.1"),
        (["1.2.3.4"], False, "10.0.0.1"),
        ([], True, "10.0.0.1"),
        (["1.2.3.4"], True, "1.2.3.4"),
        (["9.9.9.9, 1.2.3.4"], True, "1.2.3.4"),
        (["9.9.9.9", "1.2.3.4, "], True, "1.2.3.4"),
        ([" , "], True, "10.0.0.1"),
    ],
)
def test_client_address(headers, trust, expected):
    assert client_address("10.0.0.1", headers, trust) == expected


# Queue cap


def test_a_full_queue_gets_503_and_does_not_use_up_the_rate_limit(tmp_path):
    started = threading.Event()
    go = threading.Event()

    class Blocking(FakeEngine):
        def recognise(self, pages, workdir):
            started.set()
            assert go.wait(10)
            return super().recognise(pages, workdir)

    with app_client(
        tmp_path, Blocking(SCALE_XML), max_queued_jobs=1, rate_limit_per_hour=3
    ) as client:
        running = upload(client).json()["id"]
        assert started.wait(10)
        waiting = upload(client).json()["id"]
        refused = upload(client)
        assert refused.status_code == 503
        assert refused.json()["detail"] == QUEUE_FULL == "Busy, please try again in a few minutes."
        assert len(list((tmp_path / "data" / "jobs").iterdir())) == 2
        go.set()
        assert wait(client, running)["status"] == "done"
        assert wait(client, waiting)["status"] == "done"
        # The 503 wasn't counted against the limit of 3.
        assert upload(client).status_code == 202


def test_an_upload_that_loses_the_last_place_is_not_counted(tmp_path, monkeypatch):
    # The gate saw room, but another upload took the last place before this one reserved it.
    monkeypatch.setattr(JobRunner, "reserve", lambda _self: False)
    with app_client(tmp_path, rate_limit_per_hour=1) as client:
        assert upload(client).status_code == 503
        monkeypatch.undo()
        assert upload(client).status_code == 202


def test_several_images_count_once_towards_the_rate_limit(tmp_path):
    pages = [("a.png", SCALE_PNG.read_bytes()), ("b.png", SCALE_PNG.read_bytes())]
    with app_client(tmp_path, rate_limit_per_hour=2, max_queued_jobs=10) as client:
        assert upload_files(client, pages * 2).status_code == 202
        assert upload_files(client, pages).status_code == 202
        assert upload_files(client, pages).status_code == 429
    assert len(list((tmp_path / "data" / "jobs").iterdir())) == 2


def test_several_images_take_one_place_in_the_queue(tmp_path):
    started = threading.Event()
    go = threading.Event()

    class Blocking(FakeEngine):
        def recognise(self, pages, workdir):
            started.set()
            assert go.wait(10)
            return super().recognise(pages, workdir)

    pages = [("a.png", SCALE_PNG.read_bytes()), ("b.png", SCALE_PNG.read_bytes())]
    with app_client(tmp_path, Blocking(SCALE_XML), max_queued_jobs=1) as client:
        running = upload(client).json()["id"]
        assert started.wait(10)
        waiting = upload_files(client, pages)
        assert waiting.status_code == 202
        assert upload(client).status_code == 503
        go.set()
        assert wait(client, running)["status"] == "done"
        assert wait(client, waiting.json()["id"])["pages"] == 2


def test_undo_forgets_only_the_latest_upload():
    clock = Clock()
    limiter = RateLimiter(2, window_s=3600, clock=clock)
    assert limiter.hit("a") is None
    clock.now += 10
    assert limiter.hit("a") is None
    limiter.undo("a")
    limiter.undo("b")
    assert limiter.hit("a") is None
    assert limiter.hit("a") == 3590
    limiter.undo("a")
    limiter.undo("a")
    limiter.undo("a")
    clock.now += 3600
    assert limiter.hit("c") is None


def test_a_place_in_the_queue_is_reserved_before_a_job_is_made(tmp_path):
    runner = JobRunner(
        JobStore(tmp_path), settings(tmp_path, max_queued_jobs=2), lambda: FakeEngine(SCALE_XML)
    )
    try:
        assert runner.reserve() and runner.reserve()
        assert runner.is_full()
        assert not runner.reserve()
        runner.release()
        assert not runner.is_full()
        assert runner.reserve()
    finally:
        runner.shutdown()


def test_an_upload_that_fails_after_reserving_gives_its_place_back(tmp_path, monkeypatch):
    def broken_create(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(JobStore, "create", broken_create)
    with app_client(tmp_path, max_queued_jobs=1) as client:
        client_without_raise = TestClient(client.app, raise_server_exceptions=False)
        assert (
            client_without_raise.post(
                "/api/jobs", files={"file": ("x.png", SCALE_PNG.read_bytes(), "image/png")}
            ).status_code
            == 500
        )
        monkeypatch.undo()
        assert upload(client).status_code == 202


# Upload size, while streaming


def test_a_body_over_the_limit_is_refused_without_reading_it_all(tmp_path):
    # Driven over ASGI directly, since TestClient reads a streamed body whole before sending it.
    chunk = 64 * 1024
    total = 10 * 1024 * 1024
    received = 0
    sent: list[dict] = []
    head = b'--b\r\nContent-Disposition: form-data; name="file"; filename="x.png"\r\n\r\n'

    async def receive():
        nonlocal received
        if received >= total:
            return {"type": "http.request", "body": b"", "more_body": False}
        received += chunk
        return {
            "type": "http.request",
            "body": (head if received == chunk else b"") + b"\0" * chunk,
            "more_body": True,
        }

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/jobs",
        "raw_path": b"/api/jobs",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"multipart/form-data; boundary=b"), (b"host", b"test")],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    app = create_app(settings(tmp_path, max_upload_mb=1), engine=FakeEngine(SCALE_XML))
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 413
    # Stopped within a chunk of the limit (1 MB and the multipart allowance), not after 10 MB.
    assert received <= 1024 * 1024 + 64 * 1024 + chunk
    assert not list((tmp_path / "data").glob("jobs/*"))


# Image and PDF bombs


def png_header_only(width: int, height: int) -> bytes:
    """A PNG claiming to be width x height pixels, with almost no image data behind it."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\0" * 1024))
        + chunk(b"IEND", b"")
    )


def test_a_decompression_bomb_png_is_refused_in_the_request(tmp_path):
    bomb = png_header_only(100_000, 100_000)
    assert len(bomb) < 200
    with app_client(tmp_path) as client:
        response = upload_bytes(client, bomb, "bomb.png")
    assert response.status_code == 413
    assert "too many pixels" in response.json()["detail"]
    assert not list((tmp_path / "data").glob("jobs/*"))


def test_an_image_just_over_the_pixel_limit_is_refused(tmp_path):
    with app_client(tmp_path, max_image_pixels=10_000) as client:
        response = upload_bytes(client, png_header_only(101, 100), "over.png")
    assert response.status_code == 413
    assert "101 x 100 pixels" in response.json()["detail"]


def pdf_with_page(width_pt: float, height_pt: float) -> bytes:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=width_pt, height=height_pt)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_a_pdf_with_an_absurd_page_size_is_refused_in_the_request(tmp_path):
    with app_client(tmp_path) as client:
        response = upload_bytes(client, pdf_with_page(14_400, 14_400), "poster.pdf")
    assert response.status_code == 413
    assert response.json()["detail"] == (
        "Page 1 of this PDF is 200 x 200 inches; pages can be at most 50 inches on a side."
    )
    assert not list((tmp_path / "data").glob("jobs/*"))


def test_a_pdf_page_within_the_size_limit_is_accepted(tmp_path):
    with app_client(tmp_path, max_page_inches=12) as client:
        assert upload_bytes(client, pdf_with_page(612, 792), "letter.pdf").status_code == 202
        assert upload_bytes(client, pdf_with_page(612, 13 * 72), "long.pdf").status_code == 413


# Audiveris resources


REPORTS_ITS_ENVIRONMENT = """
    out="$5"; shift 5
    echo "heap: $_JAVA_OPTIONS" > "$out/report.txt"
    echo "nice: $(ps -o nice= -p $$ | tr -d ' ')" >> "$out/report.txt"
    for page in "$@"; do echo "<score/>" > "$out/$(basename "$page" .png).mxl"; done
"""


def test_audiveris_gets_the_heap_cap_after_any_java_options_and_runs_niced(tmp_path, monkeypatch):
    monkeypatch.setenv("_JAVA_OPTIONS", "-Dsomething=1 -Xmx8G")
    engine = AudiverisEngine(
        fake_binary(tmp_path, REPORTS_ITS_ENVIRONMENT), 30, max_heap="1g", niceness=10
    )
    work = tmp_path / "work"
    engine.recognise(pages(tmp_path, 1), work)
    report = (work / "report.txt").read_text().splitlines()
    assert report[0] == "heap: -Dsomething=1 -Xmx8G -Xms512m -Xmx1g"
    base = os.nice(0)
    assert report[1] == f"nice: {min(19, base + 10)}"


def test_a_heap_under_the_launchers_initial_heap_lowers_that_too(tmp_path, monkeypatch):
    monkeypatch.delenv("_JAVA_OPTIONS", raising=False)
    engine = AudiverisEngine("audiveris", 30, max_heap="256m")
    assert engine.environment()["_JAVA_OPTIONS"] == "-Xms256m -Xmx256m"


def test_an_initial_heap_set_elsewhere_cannot_exceed_the_cap(monkeypatch):
    monkeypatch.setenv("_JAVA_OPTIONS", "-Xms4g")
    engine = AudiverisEngine("audiveris", 30, max_heap="1g")
    assert engine.environment()["_JAVA_OPTIONS"] == "-Xms4g -Xms512m -Xmx1g"


def test_without_limits_audiveris_runs_as_the_launcher_sets_it(monkeypatch):
    monkeypatch.delenv("_JAVA_OPTIONS", raising=False)
    engine = AudiverisEngine("/opt/audiveris", 30)
    assert "_JAVA_OPTIONS" not in engine.environment()
    assert engine.command(["-batch"]) == ["/opt/audiveris", "-batch"]


def test_without_nice_audiveris_still_runs(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert AudiverisEngine("/opt/audiveris", 30, niceness=10).command([]) == ["/opt/audiveris"]


def test_make_engine_passes_the_resource_limits(tmp_path):
    engine = make_engine(
        settings(tmp_path, audiveris_bin="/opt/a", audiveris_max_heap="2g", audiveris_niceness=5)
    )
    assert (engine.max_heap, engine.niceness) == ("2g", 5)


@pytest.mark.parametrize(
    ("size", "expected"),
    [("1g", 1024**3), ("768m", 768 * 1024**2), ("2048K", 2 * 1024**2), ("100", 100)],
)
def test_heap_sizes(size, expected):
    assert heap_bytes(size) == expected


# Settings and GET /api/config

LIMIT_VARS = (
    "RATE_LIMIT_PER_HOUR",
    "TRUST_PROXY",
    "MAX_QUEUED_JOBS",
    "AUDIVERIS_MAX_HEAP",
    "AUDIVERIS_NICENESS",
    "MAX_IMAGE_PIXELS",
    "MAX_PAGE_INCHES",
)


def test_limit_settings_default_to_a_small_server(monkeypatch):
    for name in LIMIT_VARS:
        monkeypatch.delenv(name, raising=False)
    loaded = Settings.from_env()
    assert (
        loaded.rate_limit_per_hour,
        loaded.trust_proxy,
        loaded.max_queued_jobs,
        loaded.audiveris_max_heap,
        loaded.audiveris_niceness,
        loaded.max_image_pixels,
        loaded.max_page_inches,
    ) == (10, False, 10, "1g", 10, 60_000_000, 50)


def test_limit_settings_are_read_from_env(monkeypatch):
    for name, value in {
        "RATE_LIMIT_PER_HOUR": "30",
        "TRUST_PROXY": "true",
        "MAX_QUEUED_JOBS": "4",
        "AUDIVERIS_MAX_HEAP": "768m",
        "AUDIVERIS_NICENESS": "0",
        "MAX_IMAGE_PIXELS": "1000000",
        "MAX_PAGE_INCHES": "20",
    }.items():
        monkeypatch.setenv(name, value)
    loaded = Settings.from_env()
    assert (
        loaded.rate_limit_per_hour,
        loaded.trust_proxy,
        loaded.max_queued_jobs,
        loaded.audiveris_max_heap,
        loaded.audiveris_niceness,
        loaded.max_image_pixels,
        loaded.max_page_inches,
    ) == (30, True, 4, "768m", 0, 1_000_000, 20)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TRUST_PROXY", "maybe"),
        ("AUDIVERIS_MAX_HEAP", "1 g"),
        ("AUDIVERIS_MAX_HEAP", "-Xmx1g"),
        ("AUDIVERIS_MAX_HEAP", "0"),
        ("AUDIVERIS_NICENESS", "20"),
        ("AUDIVERIS_NICENESS", "-1"),
        ("RATE_LIMIT_PER_HOUR", "0"),
        ("MAX_QUEUED_JOBS", "none"),
    ],
)
def test_nonsense_limit_settings_are_refused(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        Settings.from_env()


def test_config_reports_this_deployments_limits(tmp_path):
    with app_client(tmp_path, max_upload_mb=5, max_pages=3, rate_limit_per_hour=7) as client:
        response = client.get("/api/config")
    assert response.status_code == 200
    assert response.json() == {
        "max_upload_mb": 5,
        "max_upload_bytes": 5 * 1024 * 1024,
        "max_pages": 3,
        "max_image_pixels": 60_000_000,
        "max_page_inches": 50,
        "rate_limit_per_hour": 7,
        "max_queued_jobs": 10,
        "retention_minutes": 60,
    }


def test_audiverises_own_log_goes_where_the_engine_points_it(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", "/home/someone/.cache")
    engine = AudiverisEngine("audiveris", 30)
    assert engine.environment(tmp_path / "cache")["XDG_CACHE_HOME"] == str(tmp_path / "cache")
    assert engine.environment()["XDG_CACHE_HOME"] == "/home/someone/.cache"
