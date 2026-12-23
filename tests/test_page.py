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
        ("/static/tracker.js", "javascript", "rowsPerBeat"),
        ("/static/stage.js", "javascript", "dissolve"),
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
        if path.suffix in {".html", ".css", ".js"}:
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
    # They define what app.js uses, so they have to come first.
    for name in ("files.js", "tracker.js", "stage.js"):
        assert page.index(f'src="/static/{name}"') < page.index('src="/static/app.js"')


def test_the_pages_art_is_served(client):
    paths = re.findall(r'(?:src|href)="(/static/art/[^"]+)"', client.get("/").text)
    assert len(paths) == 3
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"


def run_in_node(script: str, **modules: Path) -> object:
    """Run `script` in Node with each module under its name, and return the JSON it prints."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    requires = [
        f"const {name} = require({json.dumps(str(path))});" for name, path in modules.items()
    ]
    program = "\n".join([*requires, script])
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, timeout=30, check=True
    )
    return json.loads(result.stdout)


def run_files_js(script: str) -> object:
    return run_in_node(script, Files=STATIC / "files.js")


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


def run_tracker_js(script: str) -> object:
    return run_in_node(
        script,
        Tracker=STATIC / "tracker.js",
        Tone=VENDOR / "tonejs-midi-2.0.28" / "Midi.js",
    )


def test_the_pattern_shows_a_real_midi_files_notes(tmp_path):
    from sheet_to_midi.midi import MidiOptions, to_midi

    midi = tmp_path / "score.mid"
    fixture = Path(__file__).parent / "fixtures" / "c-major-scale.musicxml"
    to_midi([fixture], midi, MidiOptions())
    answer = run_tracker_js(
        f"""
        const midi = new Tone.Midi(require("fs").readFileSync({json.dumps(str(midi))}));
        const music = Tracker.read(midi);
        const cells = Tracker.pattern(music).map((row) => row[0]);
        console.log(JSON.stringify({{
          names: cells.flatMap((cell) => cell.notes.map((note) => note.name)),
          held: cells.slice(0, 5).map((cell) => cell.held),
          colours: cells.flatMap((cell) => cell.notes.map((note) => note.colour)),
          rowsPerBeat: music.rowsPerBeat,
        }}));
        """
    )
    assert answer == {
        "names": ["C-4", "D-4", "E-4", "F-4", "G-4", "A-4", "B-4", "C-5"],
        "held": [False, True, True, True, False],
        "colours": [5, 4, 3, 3, 2, 1, 0, 0],
        "rowsPerBeat": 4,
    }


def test_the_pattern_leaves_out_drums_and_counts_the_notes_a_cell_has_no_room_for():
    answer = run_tracker_js(
        """
        const note = (midi) => ({
          midi, time: 0, duration: 1, velocity: 1, ticks: 0, durationTicks: 480,
        });
        const track = (name, channel, notes) => ({ name, channel, notes: notes.map(note) });
        const music = Tracker.read({
          header: { ppq: 480, timeSignatures: [], secondsToTicks: () => 0 },
          tracks: [
            track("Kit", 9, [35]),
            track("Piano", 0, [60, 64, 67, 72, 76]),
            track("", 1, []),
            track("Piano", 1, [48]),
          ],
        });
        const [first] = Tracker.pattern(music);
        const cells = first.map((cell) => [cell.notes.length, cell.more]);
        console.log(JSON.stringify([music.parts, cells]));
        """
    )
    assert answer == [["Piano 1", "Piano 2"], [[3, 2], [1, 0]]]


def test_the_pattern_picks_rows_that_fit_the_rhythm():
    answer = run_tracker_js(
        """
        const every = (step) => Array.from({ length: 24 }, (_, index) => index * step);
        console.log(JSON.stringify({
          sixteenths: Tracker.rowsPerQuarter(every(120), 480),
          triplets: Tracker.rowsPerQuarter(every(160), 480),
          thirtySeconds: Tracker.rowsPerQuarter(every(60), 480),
          none: Tracker.rowsPerQuarter([], 480),
          fourFour: Tracker.rowsPerBeat([4, 4], 4),
          sixEight: Tracker.rowsPerBeat([6, 8], 4),
          threeEight: Tracker.rowsPerBeat([3, 8], 4),
          twoTwo: Tracker.rowsPerBeat([2, 2], 4),
        }));
        """
    )
    assert answer == {
        "sixteenths": 4,
        "triplets": 6,
        "thirtySeconds": 8,
        "none": 4,
        "fourFour": 4,
        "sixEight": 6,
        "threeEight": 2,
        "twoTwo": 8,
    }
