"""The desktop app: the same server and page, on this computer only, in a window of its own.

    python -m sheet_to_midi.desktop

It serves the web app on a free port of 127.0.0.1 and shows it with pywebview (the `desktop`
extra), or in the default browser where pywebview isn't installed. The packaged Mac app
(`desktop/`) starts here too, with Audiveris and its OCR data inside the bundle.
"""

import argparse
import fcntl
import hmac
import json
import logging
import logging.handlers
import os
import secrets
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import IO, Literal
from urllib.parse import parse_qs

import uvicorn
from fastapi import FastAPI, HTTPException
from starlette.datastructures import Headers
from starlette.requests import cookie_parser
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from sheet_to_midi.app import create_app, download_name, finished_job
from sheet_to_midi.config import Settings
from sheet_to_midi.omr import AudiverisEngine, make_engine

log = logging.getLogger(__name__)

APP_NAME = "Sheet to MIDI"
HOST = "127.0.0.1"
COOKIE = "sheet_to_midi_token"
START_TIMEOUT_S = 30
STOP_TIMEOUT_S = 5
SELF_TEST_TIMEOUT_S = 300
LOG_MAX_BYTES = 1_000_000
SAVE_FAILED = "Couldn't save the file there. Try another folder."


class LocalOnly:
    """Answer only the window this app opened.

    Any web page or program on the computer can reach a port on 127.0.0.1. The window is
    opened at `/?token=<token>`, which is exchanged for a cookie; every other request needs
    that cookie, and the right Host, so a site whose name is pointed at 127.0.0.1 is refused.
    """

    def __init__(self, app: ASGIApp, token: str, host: str) -> None:
        self.app = app
        self.token = token
        self.host = host
        # Set once the page has loaded its script with the cookie; the self-test waits for it.
        self.page_loaded = threading.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        headers = Headers(scope=scope)
        if headers.get("host") != self.host:
            await PlainTextResponse("Forbidden", 403)(scope, receive, send)
            return
        if self._matches(_cookie(headers)):
            await self.app(scope, receive, send)
            if scope["path"] == "/static/app.js":
                self.page_loaded.set()
            return
        query = parse_qs(scope["query_string"].decode("latin-1"))
        if scope["path"] == "/" and self._matches(query.get("token", [""])[0]):
            # A redirect, so the token doesn't stay in the page's address.
            response = RedirectResponse("/", 303, headers={"Cache-Control": "no-store"})
            response.set_cookie(COOKIE, self.token, httponly=True, samesite="strict")
            await response(scope, receive, send)
            return
        await PlainTextResponse("Forbidden", 403)(scope, receive, send)

    def _matches(self, given: str) -> bool:
        return hmac.compare_digest(given.encode(), self.token.encode())


def _cookie(headers: Headers) -> str:
    # Not SimpleCookie, which drops them all when it can't read one: a browser also sends the
    # cookies of every other program on 127.0.0.1, whatever its port.
    return cookie_parser(headers.get("cookie", "")).get(COOKIE, "")


class LocalServer:
    """The web app on a free port of 127.0.0.1, in a thread."""

    def __init__(self, settings: Settings) -> None:
        engine = make_engine(settings) if settings.audiveris_bin else None
        self.engine = engine if isinstance(engine, AudiverisEngine) else None
        self.token = secrets.token_urlsafe(32)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind((HOST, 0))
        self.address = f"{HOST}:{self._socket.getsockname()[1]}"
        self._jobs_dir = settings.data_dir / "jobs"
        # Asks where to save a file of this name: a path, or None if the person cancels. Set
        # once there is a window to ask in.
        self.ask_where: Callable[[str], Path | None] | None = None
        self._saving = threading.Lock()
        app = create_app(settings, engine=engine)
        self._add_save(app)
        self.guard = LocalOnly(app, self.token, self.address)
        # No access log: it would hold the token.
        self._server = uvicorn.Server(
            uvicorn.Config(
                self.guard,
                log_config=None,
                access_log=False,
                ws="none",
                timeout_graceful_shutdown=2,
            )
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._socket]}, daemon=True
        )

    @property
    def url(self) -> str:
        """The address that opens the page; it holds the token, so never log it."""
        return f"http://{self.address}/?token={self.token}"

    def _add_save(self, app: FastAPI) -> None:
        store = app.state.jobs

        @app.post("/desktop/save/{job_id}/{kind}")
        def save(job_id: str, kind: Literal["midi", "musicxml"]) -> dict[str, str | None]:
            """Ask where to save a result and write it there, replacing what is there (the
            dialog has asked). `saved` is the name it got, or null if the person cancelled."""
            job = finished_job(store, job_id)
            if self.ask_where is None:
                raise HTTPException(501, "There is no window to ask in.")
            path, suffix = (
                (store.midi(job.id), ".mid")
                if kind == "midi"
                else (store.musicxml(job.id), ".musicxml")
            )
            # A second click while the dialog is open.
            if not self._saving.acquire(blocking=False):
                return {"saved": None}
            try:
                data = path.read_bytes()
                target = self.ask_where(download_name(job.filename, suffix, ascii_only=False))
                if target is None:
                    return {"saved": None}
                target.write_bytes(data)
            except OSError as error:
                # Its text would name the file.
                log.warning("Couldn't save a result: %s", type(error).__name__)
                raise HTTPException(500, SAVE_FAILED) from None
            finally:
                self._saving.release()
            return {"saved": target.name}

    def start(self) -> None:
        # What a crash left behind: no page leads to an earlier run's jobs.
        self._delete_jobs()
        self._thread.start()
        deadline = time.monotonic() + START_TIMEOUT_S
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("The app's server didn't start.")
            time.sleep(0.02)

    def stop(self) -> None:
        """Stop Audiveris if it is running, then the server, and delete every job. Harmless to
        call again."""
        if self.engine is not None:
            self.engine.stop()
        self._server.should_exit = True
        if self._thread.is_alive():
            self._thread.join(STOP_TIMEOUT_S)
        self._delete_jobs()

    def _delete_jobs(self) -> None:
        shutil.rmtree(self._jobs_dir, ignore_errors=True)


def bundled(name: str) -> Path | None:
    """Something packaged in the Mac app's Resources folder, or None when run from source."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    path = Path(sys.executable).resolve().parent.parent / "Resources" / name
    return path if path.exists() else None


def data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "sheet-to-midi"


def desktop_settings(data: Path) -> Settings:
    """Limits for one person on their own computer, not for a server strangers can reach."""
    audiveris = bundled("Audiveris.app/Contents/MacOS/Audiveris")
    return Settings(
        audiveris_bin=str(audiveris) if audiveris else Settings.from_env().audiveris_bin,
        data_dir=data,
        max_upload_mb=200,
        max_pages=100,
        max_queued_jobs=100,
        rate_limit_per_hour=1_000_000,
        audiveris_max_heap="4g",
        # For an app left open: quitting deletes every job.
        retention_minutes=7 * 24 * 60,
        desktop=True,
    )


def lock(data: Path) -> IO[str] | None:
    """Hold `data` for this process, or None if another copy has it: at startup the app fails
    every unfinished job there, which would break the other copy's. Released on exit."""
    data.mkdir(parents=True, exist_ok=True)
    handle = (data / "lock").open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def show(server: LocalServer) -> None:
    """Show the page until its window is closed (or, in the browser, until Ctrl-C)."""
    if _show_window(server):
        return
    webbrowser.open(server.url)
    print(f"{APP_NAME} is open in your browser. Press Ctrl-C here to quit.")
    with suppress(KeyboardInterrupt):
        threading.Event().wait()


def _show_window(server: LocalServer) -> bool:
    """Show the window until it is closed; False if this computer can't show one."""
    try:
        import webview
    except ImportError:
        return False
    window = webview.create_window(
        APP_NAME,
        server.url,
        width=1080,
        height=880,
        min_size=(480, 480),
        # The page's own, so the window doesn't flash white while the page loads.
        background_color="#17133d",
    )
    # Quitting from the menu or with Cmd-Q ends the process on a Mac without returning from
    # webview.start(), so the clean-up has to happen here, however the window is closed.
    window.events.closing += server.stop

    def ask_where(name: str) -> Path | None:
        downloads = Path.home() / "Downloads"
        chosen = window.create_file_dialog(
            webview.FileDialog.SAVE, directory=str(downloads), save_filename=name
        )
        if not chosen:
            return None
        return Path(chosen if isinstance(chosen, str) else chosen[0])

    server.ask_where = ask_where
    try:
        webview.start()
    except webview.WebViewException as error:
        # Installed, but without a GUI toolkit it can use (GTK or Qt, on Linux).
        log.warning("Can't open a window: %s", error)
        server.ask_where = None
        return False
    return True


def self_test(server: LocalServer, image: Path, *, quit_midway: bool = False) -> str | None:
    """Convert `image` through the running app and check that the window loaded the page.
    Returns what went wrong, or None. The packaging build runs this on the finished app.

    With `quit_midway`, quit the Mac app as Cmd-Q does once Audiveris is running; the build
    then checks that it left nothing behind."""
    if not server.guard.page_loaded.wait(60):
        return "The window didn't load the page."

    def request(path: str, body: bytes | None = None, content_type: str = "") -> bytes:
        headers = {"Cookie": f"{COOKIE}={server.token}"}
        if body is not None:
            headers["Content-Type"] = content_type
        call = urllib.request.Request(f"http://{server.address}{path}", body, headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(call, timeout=30) as response:
            return response.read()

    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="test.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()
    body += image.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    try:
        job = json.loads(request("/api/jobs", body, f"multipart/form-data; boundary={boundary}"))
        deadline = time.monotonic() + SELF_TEST_TIMEOUT_S
        while job["status"] not in ("done", "failed"):
            if quit_midway and server.engine is not None and server.engine.running:
                _quit_like_cmd_q()
                time.sleep(30)
                return "The app didn't quit."
            if time.monotonic() > deadline:
                return "The conversion took too long."
            time.sleep(0.1 if quit_midway else 1)
            job = json.loads(request(f"/api/jobs/{job['id']}"))
        if job["status"] == "failed":
            return f"The conversion failed: {job['error']}"
        if not request(job["downloads"]["midi"]).startswith(b"MThd"):
            return "The result isn't a MIDI file."
        if b"<score-partwise" not in request(job["downloads"]["musicxml"]):
            return "The result isn't a MusicXML file."
        if quit_midway:
            return "The conversion finished before the app could quit."
    except (urllib.error.URLError, TimeoutError) as error:
        return f"A request failed: {error}"
    return None


def _quit_like_cmd_q() -> None:
    from AppKit import NSApp
    from PyObjCTools import AppHelper

    print("Quitting while Audiveris is running.", flush=True)
    AppHelper.callAfter(NSApp.terminate_, None)


def _run_self_test(
    server: LocalServer, image: Path, quit_midway: bool, result: list[str | None]
) -> None:
    try:
        result[0] = self_test(server, image, quit_midway=quit_midway)
    except Exception as error:
        result[0] = repr(error)
    finally:
        import webview

        for window in list(webview.windows):
            window.destroy()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sheet-to-midi", description=APP_NAME)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=data_dir(),
        help="where the app keeps its files; the jobs in it are deleted on starting and quitting",
    )
    parser.add_argument("--self-test", type=Path, metavar="IMAGE", help=argparse.SUPPRESS)
    parser.add_argument("--quit-midway", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    held = lock(args.data_dir)
    if held is None:
        print(f"{APP_NAME} is already running.", file=sys.stderr)
        return 1
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.handlers.RotatingFileHandler(
                args.data_dir / "app.log", maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8"
            )
        ],
    )
    tessdata = bundled("tessdata")
    if tessdata:
        os.environ["TESSDATA_PREFIX"] = str(tessdata)

    server = LocalServer(desktop_settings(args.data_dir))
    result: list[str | None] = [None]
    try:
        server.start()
        if args.self_test:
            result = ["The window was closed before the test finished."]
            threading.Thread(
                target=_run_self_test,
                args=(server, args.self_test, args.quit_midway, result),
                daemon=True,
            ).start()
        show(server)
    finally:
        server.stop()
    if result[0]:
        print(f"Self-test failed: {result[0]}", file=sys.stderr)
        return 1
    if args.self_test:
        print("Self-test passed.")
    return 0


def run() -> None:
    """main(), then exit without waiting for a job thread that is still rendering or making
    MIDI: the next start marks its job as interrupted."""
    try:
        code = main()
    except SystemExit as error:  # argparse
        code = error.code if isinstance(error.code, int) else 1
    except BaseException:
        log.exception("The app stopped unexpectedly")
        sys.excepthook(*sys.exc_info())
        code = 1
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    os._exit(code)


if __name__ == "__main__":
    run()
