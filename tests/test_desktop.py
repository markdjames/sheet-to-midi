"""The desktop app: its private server, settings, lock and shutdown (the window itself is
checked by the packaging build's self-test)."""

import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sheet_to_midi import desktop
from sheet_to_midi.app import create_app
from sheet_to_midi.config import Settings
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
