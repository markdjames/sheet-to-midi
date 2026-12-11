import json
import re
import shutil
import subprocess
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
        ("/static/files.js", "javascript", "byName"),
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


def test_the_page_takes_several_files(client):
    page = client.get("/").text
    file_input = re.search(r'<input id="file"[^>]*>', page)
    assert file_input is not None
    assert "multiple" in file_input.group(0)
    assert 'id="chosen-list"' in page
    assert 'data-max-pages="3"' in page
    # files.js defines what app.js uses, so it has to come first.
    assert page.index('src="/static/files.js"') < page.index('src="/static/app.js"')


def run_files_js(script: str) -> object:
    """Run `script` in Node with files.js as `Files`, and return what it prints as JSON."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    program = f"const Files = require({json.dumps(str(STATIC / 'files.js'))});\n{script}"
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, timeout=30, check=True
    )
    return json.loads(result.stdout)


def test_the_file_list_sorts_by_name_with_numbers_as_numbers():
    names = run_files_js(
        """
        const names = ["page 10.png", "Page 2.png", "page 1.png", "page 9.jpg", "cover.png"];
        const files = names.map((name) => ({ name, type: "image/png", size: 1 }));
        console.log(JSON.stringify(Files.byName(files).map((file) => file.name)));
        """
    )
    assert names == ["cover.png", "page 1.png", "Page 2.png", "page 9.jpg", "page 10.png"]


def test_the_file_list_moves_a_file_up_or_down_and_stays_put_at_either_end():
    moved = run_files_js(
        """
        const files = ["a", "b", "c"].map((name) => ({ name }));
        const names = (list) => list.map((file) => file.name).join("");
        console.log(JSON.stringify([
          names(Files.move(files, 2, -1)),
          names(Files.move(files, 0, 1)),
          names(Files.move(files, 0, -1)),
          names(Files.move(files, 2, 1)),
          names(files),
        ]));
        """
    )
    assert moved == ["acb", "bac", "abc", "abc", "abc"]


def test_the_page_refuses_what_the_server_would_before_uploading():
    from sheet_to_midi.input import PDF_ALONE

    answers = run_files_js(
        """
        const file = (name, type, size = 10) => ({ name, type, size });
        const limits = { maxBytes: 100, maxMb: 1, maxPages: 3 };
        const png = file("a.png", "image/png");
        const pdf = file("b.pdf", "application/pdf");
        const big = file("c.png", "image/png", 60);
        console.log(JSON.stringify({
          pdfWithImage: Files.problem([png, pdf], limits),
          twoPdfs: Files.problem([pdf, pdf], limits),
          onePdf: Files.problem([pdf], limits),
          images: Files.problem([png, png, png], limits),
          tooMany: Files.problem([png, png, png, png], limits),
          tooLarge: Files.problem([big, big], limits),
          notMusic: Files.problem([png, file("notes.txt", "text/plain")], limits),
          constant: Files.PDF_ALONE,
        }));
        """
    )
    assert answers == {
        "pdfWithImage": PDF_ALONE,
        "twoPdfs": PDF_ALONE,
        "onePdf": None,
        "images": None,
        "tooMany": "That's 4 files; the limit is 3 pages.",
        "tooLarge": "These files are too large; the limit is 1 MB.",
        "notMusic": "File 2 of 2: This file isn't a PDF, PNG or JPEG. Upload one of those.",
        "constant": PDF_ALONE,
    }
