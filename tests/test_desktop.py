"""The desktop app: its private server, settings, lock and shutdown (the window itself is
checked by the packaging build's self-test)."""

import json
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sheet_to_midi import desktop
from sheet_to_midi.app import create_app
from sheet_to_midi.config import Settings
from sheet_to_midi.jobs import Status
from sheet_to_midi.midi import MidiOptions
from sheet_to_midi.omr import AudiverisEngine, RecognitionFailed

from .conftest import audiveris_bin

SCALE_PNG = Path(__file__).parent / "fixtures" / "c-major-scale.png"


@pytest.fixture
def server(tmp_path):
    server = desktop.LocalServer(desktop.desktop_settings(tmp_path))
    server.start()
    yield server
    server.stop()


def opener(*handlers):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)


def status(url: str, headers: dict[str, str] | None = None) -> int:
    try:
        with opener().open(urllib.request.Request(url, headers=headers or {}), timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as error:
        return error.code


def test_the_opening_address_shows_the_page_and_leaves_the_token_out_of_it(server):
    jar = CookieJar()
    browser = opener(urllib.request.HTTPCookieProcessor(jar))
    with browser.open(server.url, timeout=10) as response:
        page = response.read().decode()
        assert response.url == f"http://{server.address}/"
    assert "never leaves it" in page
    assert not server.guard.page_loaded.is_set()
    with browser.open(f"http://{server.address}/static/app.js", timeout=10) as response:
        assert response.status == 200
    assert server.guard.page_loaded.wait(5)
    (cookie,) = jar
    assert cookie.has_nonstandard_attr("HttpOnly")
    assert cookie.get_nonstandard_attr("SameSite") == "strict"


@pytest.mark.parametrize("path", ["/", "/api/config", "/static/app.js", "/health", "/?token=no"])
def test_anything_without_the_token_is_refused(server, path):
    assert status(f"http://{server.address}{path}") == 403


def test_a_wrong_cookie_or_another_host_name_is_refused(server):
    url = f"http://{server.address}/api/config"
    cookie = f"{desktop.COOKIE}={server.token}"
    assert status(url, {"Cookie": cookie}) == 200
    assert status(url, {"Cookie": f"{desktop.COOKIE}=wrong"}) == 403
    assert status(url, {"Cookie": cookie, "Host": "evil.example"}) == 403
    # The token opens the page only; it doesn't stand in for the cookie elsewhere.
    assert status(f"{url}?token={server.token}") == 403


def test_the_server_listens_on_this_computer_only(server):
    assert server.address.startswith("127.0.0.1:")


def test_the_hosted_page_keeps_its_own_privacy_text(tmp_path):
    with TestClient(create_app(Settings(audiveris_bin=None, data_dir=tmp_path))) as client:
        page = client.get("/").text
    assert "read on this server" in page
    assert "deleted an hour after the conversion finishes, or" in page
    assert 'data-desktop="false"' in page
    assert "{{" not in page


def test_one_copy_at_a_time_per_data_folder(tmp_path):
    held = desktop.lock(tmp_path)
    assert held is not None
    assert desktop.lock(tmp_path) is None
    held.close()
    again = desktop.lock(tmp_path)
    assert again is not None
    again.close()


def test_a_second_copy_says_so_and_exits(tmp_path, capsys):
    held = desktop.lock(tmp_path)
    assert desktop.main(["--data-dir", str(tmp_path)]) == 1
    assert "already running" in capsys.readouterr().err
    held.close()


def test_stop_kills_a_running_audiveris_and_starts_no_more(tmp_path):
    binary = tmp_path / "slow-audiveris"
    binary.write_text(f'#!/bin/sh\ntouch "{tmp_path}/started"\nsleep 60\n')
    binary.chmod(0o755)
    engine = AudiverisEngine(str(binary), timeout_s=60)
    errors = []

    def recognise():
        try:
            engine.recognise([SCALE_PNG], tmp_path / "work")
        except RecognitionFailed as error:
            errors.append(error)

    thread = threading.Thread(target=recognise)
    thread.start()
    deadline = time.monotonic() + 10
    while not (tmp_path / "started").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    engine.stop()
    thread.join(10)
    assert not thread.is_alive()
    assert len(errors) == 1
    with pytest.raises(RecognitionFailed):
        engine.recognise([SCALE_PNG], tmp_path / "work")


@pytest.mark.parametrize("platform, moved", [("darwin", True), ("linux", False)])
def test_audiveris_gets_a_home_folder_in_the_job_on_a_mac_only(
    tmp_path, monkeypatch, platform, moved
):
    monkeypatch.setattr(sys, "platform", platform)
    env = AudiverisEngine("/opt/Audiveris", 30).environment(tmp_path)
    assert env["XDG_CACHE_HOME"] == str(tmp_path)
    assert (env.get("HOME") == str(tmp_path)) is moved


def test_the_desktop_module_runs_without_the_window_library():
    code = "import sys, sheet_to_midi.desktop; sys.exit('webview' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], timeout=60).returncode == 0


@pytest.mark.audiveris
def test_the_self_test_converts_a_score(tmp_path):
    settings = desktop.desktop_settings(tmp_path)
    assert settings.audiveris_bin == audiveris_bin()
    server = desktop.LocalServer(settings)
    server.start()
    try:
        server.guard.page_loaded.set()
        assert desktop.self_test(server, SCALE_PNG) is None
    finally:
        server.stop()


def test_another_programs_unreadable_cookie_doesnt_hide_ours(server):
    cookie = f'prefs={{"a":1}}; {desktop.COOKIE}={server.token}'
    assert status(f"http://{server.address}/", {"Cookie": cookie}) == 200


def finished(server):
    store = server.guard.app.state.jobs
    job = store.create(b"x", "Für Elise.pdf", MidiOptions())
    store.midi(job.id).write_bytes(b"MThd new")
    store.musicxml(job.id).write_text("<score-partwise/>")
    store.finish(job.id, status=Status.DONE)
    return job


def save(server, job_id, kind="midi"):
    request = urllib.request.Request(
        f"http://{server.address}/desktop/save/{job_id}/{kind}",
        b"",
        {"Cookie": f"{desktop.COOKIE}={server.token}"},
    )
    try:
        with opener().open(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_saving_replaces_the_file_the_person_chose(server, tmp_path):
    job = finished(server)
    target = tmp_path / "song.mid"
    target.write_bytes(b"an older and longer file")
    asked = []
    server.ask_where = lambda name: asked.append(name) or target
    assert save(server, job.id) == (200, {"saved": "song.mid"})
    assert target.read_bytes() == b"MThd new"
    save(server, job.id, "musicxml")
    assert asked == ["Für Elise.mid", "Für Elise.musicxml"]


def test_saving_can_be_cancelled_or_fail_or_have_no_window(server, tmp_path):
    job = finished(server)
    assert save(server, job.id)[0] == 501
    server.ask_where = lambda name: None
    assert save(server, job.id) == (200, {"saved": None})
    server.ask_where = lambda name: tmp_path / "missing" / name
    assert save(server, job.id) == (500, {"detail": desktop.SAVE_FAILED})
    assert save(server, "nope")[0] == 404


def test_jobs_are_deleted_on_starting_and_on_quitting(tmp_path):
    left = tmp_path / "jobs" / "left-by-a-crash"
    left.mkdir(parents=True)
    server = desktop.LocalServer(desktop.desktop_settings(tmp_path))
    server.start()
    assert not left.exists()
    finished(server)
    assert (tmp_path / "jobs").exists()
    server.stop()
    server.stop()
    assert not (tmp_path / "jobs").exists()


class FakeWindowLibrary(types.ModuleType):
    """Enough of pywebview: start() closes the window at once, or can't open one."""

    class WebViewException(Exception):
        pass

    def __init__(self, works):
        super().__init__("webview")
        self.works = works
        self.closing = []
        events = types.SimpleNamespace(closing=self)
        self.window = types.SimpleNamespace(events=events)

    def __iadd__(self, handler):
        self.closing.append(handler)
        return self

    def create_window(self, *args, **kwargs):
        return self.window

    def start(self):
        if not self.works:
            raise self.WebViewException("no GTK or Qt")
        for handler in self.closing:
            handler()


def test_closing_the_window_stops_everything_before_the_window_library_returns(
    server, tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "webview", FakeWindowLibrary(works=True))
    finished(server)
    assert desktop._show_window(server)
    assert not (tmp_path / "jobs").exists()
    with pytest.raises(urllib.error.URLError):
        status(f"http://{server.address}/")


def test_the_browser_is_used_when_no_window_can_open(server, monkeypatch):
    monkeypatch.setitem(sys.modules, "webview", FakeWindowLibrary(works=False))
    opened = []
    monkeypatch.setattr(desktop.webbrowser, "open", opened.append)

    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(desktop.threading.Event, "wait", interrupted)
    desktop.show(server)
    monkeypatch.undo()
    assert opened == [server.url]
    assert server.ask_where is None
