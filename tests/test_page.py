import re
from pathlib import Path, PurePosixPath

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


STATIC = Path(__file__).parents[1] / "src" / "sheet_to_midi" / "static"
VENDOR = STATIC / "vendor"


def test_page_uses_no_external_resources():
    external = re.compile(r'src="(https?:)?//|<link[^>]*href="(https?:)?//|url\(|@import')
    for path in STATIC.iterdir():
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert not external.search(text), f"{path.name} loads something from elsewhere"


def vendored_scripts() -> list[str]:
    """The /static/ paths of the vendored scripts the page's JavaScript loads."""
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    return re.findall(r'"(/static/vendor/[^"]+\.js)"', app_js)


def test_the_page_loads_both_vendored_libraries():
    names = [PurePosixPath(path).parent.name for path in vendored_scripts()]
    assert sorted(names) == ["opensheetmusicdisplay-2.3.1", "tonejs-midi-2.0.28"]


@pytest.mark.parametrize("path", vendored_scripts())
def test_vendored_scripts_are_served(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert len(response.content) > 10_000


@pytest.mark.parametrize("path", vendored_scripts())
def test_vendored_scripts_keep_their_licences(path):
    folder = VENDOR / PurePosixPath(path).parent.name
    assert any(child.name.startswith("LICENSE") for child in folder.iterdir())


@pytest.mark.parametrize("path", vendored_scripts())
def test_vendored_scripts_fetch_nothing_from_a_cdn(path):
    text = (STATIC / PurePosixPath(path).relative_to("/static")).read_text(encoding="utf-8")
    for host in ("cdn.", "unpkg.com", "googleapis.com", "jsdelivr"):
        assert host not in text, f"{path} mentions {host}"


def test_unknown_static_file_is_404(client):
    assert client.get("/static/nope.js").status_code == 404


def test_the_template_is_never_served_unfilled(client):
    response = client.get("/static/index.html")
    assert response.status_code == 200
    assert "{{" not in response.text
    assert "up to 7 MB" in response.text


def test_the_instrument_list_is_the_one_the_server_accepts(client):
    from sheet_to_midi.midi import INSTRUMENT_CHOICES

    page = client.get("/").text
    select = re.search(r'<select id="instrument">(.*?)</select>', page, re.S)
    assert select is not None
    options = re.findall(r'<option value="([0-9]*)">([^<]+)</option>', select.group(1))
    assert options[0] == ("", "Keep original")
    assert {int(value): name for value, name in options[1:]} == INSTRUMENT_CHOICES


def test_the_tempo_control_has_the_servers_limits(client):
    from sheet_to_midi.midi import TEMPO_CHOICE_MAX_BPM, TEMPO_CHOICE_MIN_BPM

    page = client.get("/").text
    assert f'min="{TEMPO_CHOICE_MIN_BPM}" max="{TEMPO_CHOICE_MAX_BPM}"' in page


def test_the_page_has_a_labelled_pages_field(client):
    page = client.get("/").text
    assert '<label for="pages-choice">' in page
    assert 'id="pages-choice" name="pages"' in page
