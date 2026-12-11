import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sheet_to_midi.app import create_app
from sheet_to_midi.config import Settings

from .conftest import audiveris_bin


def test_health_reports_ok():
    client = TestClient(create_app(Settings(audiveris_bin=None, data_dir=Path("data"))))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "audiveris": False}


@pytest.mark.audiveris
def test_audiveris_runs():
    result = subprocess.run([audiveris_bin(), "-help"], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0
    assert "5.9.0" in result.stdout + result.stderr
