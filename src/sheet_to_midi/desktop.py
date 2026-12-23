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
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from contextlib import suppress
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import IO
from urllib.parse import parse_qs

import uvicorn
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from sheet_to_midi.app import create_app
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
    try:
        morsel = SimpleCookie(headers.get("cookie", "")).get(COOKIE)
    except CookieError:
        return ""
    return morsel.value if morsel else ""


class LocalServer:
    """The web app on a free port of 127.0.0.1, in a thread."""

    def __init__(self, settings: Settings) -> None:
        engine = make_engine(settings) if settings.audiveris_bin else None
        self.engine = engine if isinstance(engine, AudiverisEngine) else None
        self.token = secrets.token_urlsafe(32)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind((HOST, 0))
        self.address = f"{HOST}:{self._socket.getsockname()[1]}"
        self.guard = LocalOnly(create_app(settings, engine=engine), self.token, self.address)
        # No access log: it would hold the token.
        self._server = uvicorn.Server(
            uvicorn.Config(self.guard, log_config=None, access_log=False, ws="none")
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._socket]}, daemon=True
        )

    @property
    def url(self) -> str:
        """The address that opens the page; it holds the token, so never log it."""
        return f"http://{self.address}/?token={self.token}"

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + START_TIMEOUT_S
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("The app's server didn't start.")
            time.sleep(0.02)

    def stop(self) -> None:
        """Stop Audiveris if it is running, then the server."""
        if self.engine is not None:
            self.engine.stop()
        self._server.should_exit = True
        self._thread.join(STOP_TIMEOUT_S)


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
        # The page has no list of past jobs, so this only clears up after a window left open.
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
    try:
        import webview
    except ImportError:
        webbrowser.open(server.url)
        print(f"{APP_NAME} is open in your browser. Press Ctrl-C here to quit.")
        with suppress(KeyboardInterrupt):
            threading.Event().wait()
        return
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.create_window(APP_NAME, server.url, width=1000, height=820, min_size=(480, 480))
    webview.start()


def self_test(server: LocalServer, image: Path) -> str | None:
    """Convert `image` through the running app and check that the window loaded the page.
    Returns what went wrong, or None. The packaging build runs this on the finished app."""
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
            if time.monotonic() > deadline:
                return "The conversion took too long."
            time.sleep(1)
            job = json.loads(request(f"/api/jobs/{job['id']}"))
        if job["status"] == "failed":
            return f"The conversion failed: {job['error']}"
        if not request(job["downloads"]["midi"]).startswith(b"MThd"):
            return "The result isn't a MIDI file."
    except (urllib.error.URLError, TimeoutError) as error:
        return f"A request failed: {error}"
    return None


def _run_self_test(server: LocalServer, image: Path, result: list[str | None]) -> None:
    try:
        result[0] = self_test(server, image)
    except Exception as error:
        result[0] = repr(error)
    finally:
        import webview

        for window in list(webview.windows):
            window.destroy()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sheet-to-midi", description=APP_NAME)
    parser.add_argument("--data-dir", type=Path, default=data_dir(), help="where jobs are kept")
    parser.add_argument("--self-test", type=Path, metavar="IMAGE", help=argparse.SUPPRESS)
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
                target=_run_self_test, args=(server, args.self_test, result), daemon=True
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
