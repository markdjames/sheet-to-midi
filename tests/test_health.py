import os
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sheet_to_midi.app import create_app
from sheet_to_midi.config import Settings

from .conftest import audiveris_bin


def launcher(tmp_path: Path, mode: int = 0o755) -> Path:
    """A stand-in for the Audiveris launcher. /health must never run it."""
    path = tmp_path / "Audiveris"
    path.write_text('#!/bin/sh\ntouch "$0.ran"\n')
    path.chmod(mode)
    return path


def health(audiveris: str | None, data_dir: Path):
    client = TestClient(create_app(Settings(audiveris_bin=audiveris, data_dir=data_dir)))
    return client.get("/health")


def test_health_reports_ok(tmp_path):
    bin_ = launcher(tmp_path)
    response = health(str(bin_), tmp_path / "data")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"audiveris": "ok", "data_dir": "ok"}}
    assert not Path(f"{bin_}.ran").exists()
    assert list((tmp_path / "data").iterdir()) == [tmp_path / "data" / "jobs"]


def test_health_finds_audiveris_on_path(tmp_path, monkeypatch):
    launcher(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    assert health("Audiveris", tmp_path / "data").status_code == 200


@pytest.mark.parametrize(
    ("make_bin", "status"),
    [
        (lambda tmp: None, "not configured"),
        (lambda tmp: str(tmp / "nowhere" / "Audiveris"), "missing"),
        (lambda tmp: str(launcher(tmp, 0o644)), "not executable"),
        (lambda tmp: str(tmp), "not executable"),
    ],
    ids=["unset", "missing", "not-executable", "directory"],
)
def test_health_is_503_without_a_runnable_audiveris(tmp_path, make_bin, status):
    response = health(make_bin(tmp_path), tmp_path / "data")
    assert response.status_code == 503
    assert response.json() == {
        "status": "unhealthy",
        "checks": {"audiveris": status, "data_dir": "ok"},
        "failed": ["audiveris"],
    }


def test_health_is_503_when_data_dir_is_not_writable(tmp_path):
    app = create_app(Settings(audiveris_bin=str(launcher(tmp_path)), data_dir=tmp_path / "data"))
    # A file where the directory should be: even root can't create anything under it.
    (tmp_path / "data").write_text("not a directory")
    response = TestClient(app).get("/health")
    assert response.status_code == 503
    assert response.json() == {
        "status": "unhealthy",
        "checks": {"audiveris": "ok", "data_dir": "not writable"},
        "failed": ["data_dir"],
    }


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only directory")
def test_health_is_503_when_data_dir_is_read_only(tmp_path):
    data = tmp_path / "data"
    app = create_app(Settings(audiveris_bin=str(launcher(tmp_path)), data_dir=data))
    data.mkdir()
    data.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        response = TestClient(app).get("/health")
    finally:
        data.chmod(0o755)
    assert response.status_code == 503
    assert response.json()["checks"]["data_dir"] == "not writable"


def test_health_reports_both_failures(tmp_path):
    (tmp_path / "data").write_text("not a directory")
    app = create_app(Settings(audiveris_bin=None, data_dir=tmp_path / "data"))
    response = TestClient(app).get("/health")
    assert response.status_code == 503
    assert response.json()["failed"] == ["audiveris", "data_dir"]


@pytest.mark.audiveris
def test_health_is_ok_with_the_real_audiveris(tmp_path):
    assert health(audiveris_bin(), tmp_path / "data").status_code == 200


@pytest.mark.audiveris
def test_audiveris_runs():
    result = subprocess.run([audiveris_bin(), "-help"], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0
    assert "5.9.0" in result.stdout + result.stderr
