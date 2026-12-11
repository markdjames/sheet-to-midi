import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sheet_to_midi.app import create_app
from sheet_to_midi.config import Settings


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        audiveris_bin=None, data_dir=tmp_path / "data", max_upload_mb=7, max_pages=3
    )
    with TestClient(create_app(settings)) as client:
        yield client


def test_root_serves_the_upload_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    page = response.text
    assert "<title>Sheet to MIDI</title>" in page
    assert 'href="/static/style.css"' in page
    assert 'src="/static/app.js"' in page
    assert 'type="file"' in page
    assert 'aria-live="polite"' in page


def test_page_shows_this_deployments_limits(client):
    page = client.get("/").text
    assert "up to 7 MB and 3 pages" in page
    assert f'data-max-upload-bytes="{7 * 1024 * 1024}"' in page
    assert "{{" not in page


@pytest.mark.parametrize(
    ("path", "content_type", "marker"),
    [
        ("/static/style.css", "text/css", ".drop"),
        ("/static/app.js", "javascript", "/api/jobs"),
    ],
)
def test_static_assets_are_served(client, path, content_type, marker):
    response = client.get(path)
    assert response.status_code == 200
    assert content_type in response.headers["content-type"]
    assert marker in response.text


def test_page_uses_no_external_resources():
    static = Path(__file__).parents[1] / "src" / "sheet_to_midi" / "static"
    external = re.compile(r'src="(https?:)?//|<link[^>]*href="(https?:)?//|url\(|@import')
    for path in static.iterdir():
        text = path.read_text(encoding="utf-8")
        assert not external.search(text), f"{path.name} loads something from elsewhere"


def test_unknown_static_file_is_404(client):
    assert client.get("/static/nope.js").status_code == 404


def test_the_template_is_never_served_unfilled(client):
    response = client.get("/static/index.html")
    assert response.status_code == 200
    assert "{{" not in response.text
    assert "up to 7 MB" in response.text
