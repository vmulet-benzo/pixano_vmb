# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path

import fastapi
import httpx
import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from pixano.api import serve
from pixano.api.routers.data_io import IMPORT_EVENTS_RETRY_MS


NEW_UI_TITLE = "<title>Pixano v1.0</title>"
LEGACY_UI_TITLE = "<title>Pixano</title>"

# Lets the system choose a free port for a server a test runs.
ANY_FREE_PORT = 0
SERVER_START_TIMEOUT_S = 10.0
POLL_INTERVAL_S = 0.05

# A grace short enough for a test to wait for it, and how much longer than it a stop may take.
SHORT_GRACEFUL_SHUTDOWN_S = 1
STOP_MARGIN_S = 5.0

# A grace far longer than a stop may take: a server that stops within STOP_MARGIN_S did not wait for it.
LONG_GRACEFUL_SHUTDOWN_S = 60

# A stream that nothing ends as the server stops, as the stream of the processing jobs is.
NEVER_ENDING_PATH = "/test-never-ending-stream"
NEVER_ENDING_FIRST_LINE = "started"


def _serve_bundles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install a fake build of both UIs and return the legacy UI's bundle directory.

    As in the real build, favicon.ico and robots.txt ship in the legacy bundle only.
    """
    bundle = tmp_path / "dist"
    (bundle / "_app").mkdir(parents=True)
    (bundle / "index.html").write_text(f"<!doctype html>{NEW_UI_TITLE}")
    legacy_bundle = tmp_path / "legacy_dist"
    (legacy_bundle / "_legacy_app").mkdir(parents=True)
    (legacy_bundle / "index.html").write_text(f"<!doctype html>{LEGACY_UI_TITLE}")
    (legacy_bundle / "favicon.ico").write_bytes(b"\x00\x00\x01\x00pixano-icon")
    (legacy_bundle / "robots.txt").write_text("User-agent: *\nDisallow:\n")
    monkeypatch.setattr(serve, "TEMPLATE_PATH", str(bundle))
    monkeypatch.setattr(serve, "ASSETS_PATH", str(bundle / "_app"))
    monkeypatch.setattr(serve, "LEGACY_TEMPLATE_PATH", str(legacy_bundle))
    monkeypatch.setattr(serve, "LEGACY_ASSETS_PATH", str(legacy_bundle / "_legacy_app"))
    monkeypatch.setattr(serve.App, "get_env", lambda _: "none")
    monkeypatch.setitem(serve.task_functions, "none", lambda coro: coro.close())
    return legacy_bundle


def _client(tmp_path: Path) -> TestClient:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return TestClient(serve.App(data_dir=str(data_dir)).app, follow_redirects=False)


@pytest.fixture
def bundled_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ACTIVATE_UI_V1_0", raising=False)
    bundle = _serve_bundles(tmp_path, monkeypatch)
    with _client(tmp_path) as client:
        yield client, bundle


@pytest.fixture
def new_ui_enabled_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ACTIVATE_UI_V1_0", "true")
    _serve_bundles(tmp_path, monkeypatch)
    with _client(tmp_path) as client:
        yield client


@pytest.mark.parametrize("filename,media_type", [("favicon.ico", "image/x-icon"), ("robots.txt", "text/plain")])
def test_root_static_files_serve_packaged_bytes(bundled_app, filename: str, media_type: str):
    client, bundle = bundled_app
    expected = (bundle / filename).read_bytes()

    response = client.get(f"/{filename}")

    assert response.status_code == 200
    assert response.content == expected
    assert response.headers["content-type"].split(";")[0] == media_type
    assert "location" not in response.headers

    head = client.head(f"/{filename}")
    assert head.status_code == 200
    assert head.content == b""
    assert int(head.headers["content-length"]) == len(expected)


@pytest.mark.parametrize("filename", ["favicon.ico", "robots.txt"])
def test_missing_root_static_files_return_404(bundled_app, filename: str):
    client, bundle = bundled_app
    (bundle / filename).unlink()

    response = client.get(f"/{filename}")

    assert response.status_code == 404
    assert "location" not in response.headers


def test_root_static_routes_preserve_spa_and_api_routing(bundled_app):
    client, _ = bundled_app

    home = client.get("/")
    assert home.status_code == 200
    assert LEGACY_UI_TITLE in home.text
    assert client.get("/health").json() == {"status": "ok"}

    route = client.get("/dataset/example?tab=records")
    assert route.status_code == 307
    assert route.headers["location"] == "/#/dataset/example?tab=records"

    for path in ("/io/missing-route", "/_app/missing.js"):
        response = client.get(path)
        assert response.status_code == 404
        assert "location" not in response.headers


def test_health_routes_are_not_pages_of_the_spa(bundled_app):
    """The fallback that sends an unknown path to the SPA takes none of the health routes."""
    client, _ = bundled_app

    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/health/live").json() == {"status": "ok"}

    # The data directory of this app holds no library: the readiness is asked, and says so.
    ready = client.get("/health/ready")
    assert ready.status_code == 503
    assert ready.json()["missing"] == ["storage"]

    unknown = client.get("/health/unknown")
    assert unknown.status_code == 404
    assert "location" not in unknown.headers


@pytest.mark.parametrize("ui_version_cookie", [None, serve.NEW_UI_COOKIE_VALUE, "legacy"])
def test_root_serves_the_legacy_ui_while_the_new_one_is_disabled(bundled_app, ui_version_cookie: str | None):
    client, _ = bundled_app
    if ui_version_cookie is not None:
        client.cookies.set(serve.UI_VERSION_COOKIE, ui_version_cookie)

    home = client.get("/")

    assert home.status_code == 200
    assert LEGACY_UI_TITLE in home.text


def test_root_serves_the_new_ui_once_enabled_and_requested(new_ui_enabled_app):
    client = new_ui_enabled_app

    assert LEGACY_UI_TITLE in client.get("/").text

    client.cookies.set(serve.UI_VERSION_COOKIE, serve.NEW_UI_COOKIE_VALUE)
    assert NEW_UI_TITLE in client.get("/").text

    client.cookies.set(serve.UI_VERSION_COOKIE, "legacy")
    assert LEGACY_UI_TITLE in client.get("/").text


@pytest.mark.parametrize("activate_ui_v1_0,expected", [(None, False), ("false", False), ("true", True), ("1", True)])
def test_ui_options_follow_the_deployment_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, activate_ui_v1_0: str | None, expected: bool
):
    if activate_ui_v1_0 is None:
        monkeypatch.delenv("ACTIVATE_UI_V1_0", raising=False)
    else:
        monkeypatch.setenv("ACTIVATE_UI_V1_0", activate_ui_v1_0)
    _serve_bundles(tmp_path, monkeypatch)

    with _client(tmp_path) as client:
        assert client.get("/app/ui").json() == {"new_ui_enabled": expected}


@pytest.mark.parametrize(
    "new_ui_enabled,ui_version_cookie,expected",
    [
        (False, None, False),
        (False, serve.NEW_UI_COOKIE_VALUE, False),
        (True, None, False),
        (True, "legacy", False),
        (True, serve.NEW_UI_COOKIE_VALUE, True),
    ],
)
def test_serves_new_ui_needs_both_the_setting_and_the_request(
    new_ui_enabled: bool, ui_version_cookie: str | None, expected: bool
):
    assert serve.serves_new_ui(new_ui_enabled, ui_version_cookie) is expected


def _app(tmp_path: Path) -> serve.App:
    """The app of an empty data directory, on a port the system chooses, not yet serving."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return serve.App(data_dir=str(data_dir), port=ANY_FREE_PORT)


def _start(pixano: serve.App) -> tuple[threading.Thread, int]:
    """Serve the app in a thread of its own, as `pixano server run` serves it; return the thread and the port."""
    thread = threading.Thread(target=pixano.server.run, name="serve-test-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + SERVER_START_TIMEOUT_S
    while not pixano.server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the server did not start"
        time.sleep(POLL_INTERVAL_S)
    return thread, pixano.server.servers[0].sockets[0].getsockname()[1]


def _serve_a_never_ending_stream(app: fastapi.FastAPI) -> None:
    """Add a route whose answer never ends, and that nothing ends as the server stops."""

    async def body() -> AsyncIterator[str]:
        yield f"{NEVER_ENDING_FIRST_LINE}\n"
        await asyncio.Event().wait()

    async def never_ending_stream() -> StreamingResponse:
        return StreamingResponse(body(), media_type="text/plain")

    app.add_api_route(NEVER_ENDING_PATH, never_ending_stream, methods=["GET"])
    # Ahead of the app's catch-all route, which answers every other path with the UI.
    app.router.routes.insert(0, app.router.routes.pop())


def test_the_server_ends_the_import_event_streams_as_it_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Asked to stop, the server ends each import event stream itself, at once and without an error.

    Every tab of the legacy app follows one. Left for the bound to cancel, each would hold the server
    for the whole bound, then log an error and a traceback.
    """
    _serve_bundles(tmp_path, monkeypatch)
    monkeypatch.setattr(serve, "GRACEFUL_SHUTDOWN_TIMEOUT_S", LONG_GRACEFUL_SHUTDOWN_S)
    pixano = _app(tmp_path)
    thread, port = _start(pixano)

    with httpx.stream("GET", f"http://127.0.0.1:{port}/io/events", timeout=STOP_MARGIN_S) as stream:
        # Held until the end: a line iterator collected early closes the connection, and the server
        # would see the client leave.
        lines = stream.iter_lines()
        assert next(lines) == f"retry: {IMPORT_EVENTS_RETRY_MS}"
        pixano.server.should_exit = True  # what the first Ctrl+C does
        # Raises if the stream is cut instead of ended, or times out if it never ends.
        rest = list(lines)
    thread.join(STOP_MARGIN_S)

    assert rest == [""], "the blank line that ends the first message, then the end of the stream"
    assert not thread.is_alive(), "the server is still waiting for the stream to end"


def test_the_server_stops_within_its_bound_while_a_request_never_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """What nothing ends as the server stops, such as the stream of the processing jobs, is cut at the bound.

    Without the bound, one tab left open on such a stream kept `pixano server run` from stopping,
    even at a second Ctrl+C.
    """
    _serve_bundles(tmp_path, monkeypatch)
    monkeypatch.setattr(serve, "GRACEFUL_SHUTDOWN_TIMEOUT_S", SHORT_GRACEFUL_SHUTDOWN_S)
    pixano = _app(tmp_path)
    _serve_a_never_ending_stream(pixano.app)
    thread, port = _start(pixano)

    with httpx.stream("GET", f"http://127.0.0.1:{port}{NEVER_ENDING_PATH}", timeout=SERVER_START_TIMEOUT_S) as stream:
        lines = stream.iter_lines()
        assert next(lines) == NEVER_ENDING_FIRST_LINE
        pixano.server.should_exit = True  # what the first Ctrl+C does
        thread.join(SHORT_GRACEFUL_SHUTDOWN_S + STOP_MARGIN_S)

        assert not thread.is_alive(), "the server is still waiting for the request to end"
