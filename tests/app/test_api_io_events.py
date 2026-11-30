# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""GET /io/events, read over HTTP from the app served by uvicorn, while imports run through the API.

A test client cannot read it: both Starlette's and httpx's ASGI transports wait for the whole answer
before handing it over, and a stream of events never ends. So the app is served for real, on a free
port of the loopback interface, and read the way a browser reads it.
"""

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import PIL.Image
import pytest
import uvicorn
import yaml

from pixano.api.io_events import IMPORT_EVENT_TYPE, IMPORT_EVENTS
from pixano.api.main import create_app
from pixano.api.routers import data_io as data_io_router
from pixano.api.settings import Settings, get_settings
from pixano.datasets import Dataset


LOOPBACK = "127.0.0.1"

# Lets the system choose a free port for the test server.
ANY_FREE_PORT = 0

# How long the test server may take to start, and to stop once asked.
SERVER_START_TIMEOUT_S = 10.0
SERVER_STOP_TIMEOUT_S = 10.0

# How long an import of a few images may take to be heard ending: past it, the test fails rather than
# hold. Also the longest a read of the stream may wait for a byte.
IMPORT_HEARD_TIMEOUT_S = 60.0

# How long the server may take to notice a client that left.
DISCONNECT_NOTICED_TIMEOUT_S = 5.0
POLL_INTERVAL_S = 0.05

# A keep-alive period short enough for a test to wait for it.
SHORT_KEEP_ALIVE_S = 0.1

DATASET_NAME = "io_events_ds"
IMAGE_SIDE = 16
IMAGE_COLOR = (200, 30, 40)


@contextmanager
def _served(app) -> Iterator[str]:
    """Serve the app with uvicorn in a thread of its own, and yield its base URL."""
    config = uvicorn.Config(app, host=LOOPBACK, port=ANY_FREE_PORT, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="io-events-test-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + SERVER_START_TIMEOUT_S
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise AssertionError("the test server did not start")
        time.sleep(POLL_INTERVAL_S)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://{LOOPBACK}:{port}"
    finally:
        server.should_exit = True
        thread.join(SERVER_STOP_TIMEOUT_S)


def _image_source(folder: Path, stems: tuple[str, ...], mode: str = "create") -> Path:
    """A folder of images with its dataset.yaml, as the import tests of the API build one."""
    (folder / "train").mkdir(parents=True)
    for stem in stems:
        PIL.Image.new("RGB", (IMAGE_SIDE, IMAGE_SIDE), IMAGE_COLOR).save(folder / "train" / f"{stem}.jpg")
    spec = {
        "pixano": 2,
        "format": "pixano_jsonl",
        "mode": mode,
        "dataset": {"name": DATASET_NAME, "workspace": "image"},
    }
    (folder / "dataset.yaml").write_text(yaml.safe_dump(spec))
    return folder


@pytest.fixture()
def served(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """The base URL of a served app whose library is empty, and its data directory."""
    data_dir = tmp_path / "data"
    (data_dir / "library").mkdir(parents=True)
    settings = Settings(library_dir=str(data_dir / "library"))
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    with _served(app) as base_url:
        yield base_url, data_dir


def _messages(lines: Iterator[str]) -> Iterator[dict[str, str]]:
    """The messages of an event stream, each as its fields. A comment is a message of its own."""
    fields: dict[str, str] = {}
    for line in lines:
        if not line:
            if fields:
                yield fields
            fields = {}
        elif line.startswith(":"):
            yield {"comment": line[1:].strip()}
        else:
            name, _, value = line.partition(":")
            fields[name] = value.removeprefix(" ")


def _events_of_job(messages: Iterator[dict[str, str]], job_id: str) -> list[tuple[int, dict]]:
    """Read the import events of one job, with their identifiers, until it ends.

    The hub is the process's: the events of the imports other tests left running may come too.
    """
    heard: list[tuple[int, dict]] = []
    deadline = time.monotonic() + IMPORT_HEARD_TIMEOUT_S
    for message in messages:
        if time.monotonic() > deadline:
            break
        if message.get("event") != IMPORT_EVENT_TYPE:
            continue
        payload = json.loads(message["data"])
        if payload["job_id"] != job_id:
            continue
        heard.append((int(message["id"]), payload))
        if payload["status"] != "running":
            return heard
    raise AssertionError(f"job {job_id} was not heard ending: {heard}")


def _start_import(base_url: str, source: Path) -> str:
    response = httpx.post(f"{base_url}/io/imports", json={"source": str(source), "spec": {}})
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def _wait_done(base_url: str, job_id: str) -> None:
    """Poll an import until it ends, and check it ended done."""
    deadline = time.monotonic() + IMPORT_HEARD_TIMEOUT_S
    while (job := httpx.get(f"{base_url}/io/jobs/{job_id}").json())["status"] in ("pending", "running"):
        if time.monotonic() > deadline:
            raise AssertionError(f"job {job_id} did not end: {job}")
        time.sleep(POLL_INTERVAL_S)
    assert job["status"] == "done", job


@contextmanager
def _following(base_url: str) -> Iterator[Iterator[dict[str, str]]]:
    """Open the stream and read its first message, the reconnection delay; yield the messages after it.

    The client asks for gzip, as browsers do: a compressed stream would never deliver its first byte.
    """
    with httpx.stream(
        "GET", f"{base_url}/io/events", headers={"Accept-Encoding": "gzip"}, timeout=IMPORT_HEARD_TIMEOUT_S
    ) as stream:
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert (stream.headers["cache-control"], stream.headers["x-accel-buffering"]) == ("no-cache", "no")
        assert "content-encoding" not in stream.headers
        messages = _messages(stream.iter_lines())
        assert next(messages) == {"retry": str(data_io_router.IMPORT_EVENTS_RETRY_MS)}
        yield messages


class TestTheImportEventStream:
    def test_an_import_is_heard_running_then_done_with_the_dataset_it_created(self, served, tmp_path: Path):
        base_url, data_dir = served
        source = _image_source(tmp_path / "first", ("a", "b", "c"))

        with _following(base_url) as messages:
            job_id = _start_import(base_url, source)
            (running_id, running), (done_id, done) = _events_of_job(messages, job_id)

        assert running_id < done_id
        assert (running["status"], running["dataset_id"], running["dataset_name"], running["mode"]) == (
            "running",
            None,
            DATASET_NAME,
            "create",
        )
        dataset_id = Dataset(data_dir / "library" / DATASET_NAME).info.id
        assert done == {
            "job_id": job_id,
            "status": "done",
            "dataset_id": dataset_id,
            "dataset_name": DATASET_NAME,
            "mode": "create",
            "table_counts": {"records": 3, "images": 3},
            "records": 3,
            "error": None,
            "at": done["at"],
        }
        assert done["at"] >= running["at"]
        assert httpx.get(f"{base_url}/io/jobs/{job_id}").json()["dataset"] == dataset_id

    def test_an_import_adding_to_a_dataset_is_heard_with_what_it_added(self, served, tmp_path: Path):
        """What an acquisition does once its dataset exists: each new episode is an import in add mode."""
        base_url, data_dir = served
        _wait_done(base_url, _start_import(base_url, _image_source(tmp_path / "first", ("a", "b"))))

        with _following(base_url) as messages:
            job_id = _start_import(base_url, _image_source(tmp_path / "second", ("c",), mode="add"))
            (_, running), (_, done) = _events_of_job(messages, job_id)

        assert (running["status"], running["mode"]) == ("running", "add")
        assert (done["status"], done["mode"], done["table_counts"], done["records"]) == (
            "done",
            "add",
            {"records": 1, "images": 1},
            1,
        ), done
        assert done["dataset_id"] == Dataset(data_dir / "library" / DATASET_NAME).info.id

    def test_a_failed_import_is_heard_with_why(self, served, tmp_path: Path):
        base_url, _ = served

        with _following(base_url) as messages:
            response = httpx.post(
                f"{base_url}/io/imports",
                json={
                    "source": str(tmp_path / "missing"),
                    "spec": {"format": "pixano_jsonl", "dataset": {"name": "x"}},
                },
            )
            assert response.status_code == 202, response.text
            (_, running), (_, failed) = _events_of_job(messages, response.json()["job_id"])

        assert running["status"] == "running"
        assert (failed["status"], failed["dataset_id"], failed["dataset_name"]) == ("error", None, "x")
        assert failed["error"]

    def test_a_silent_stream_sends_keep_alive_comments(self, served, monkeypatch: pytest.MonkeyPatch):
        base_url, _ = served
        monkeypatch.setattr(data_io_router, "IMPORT_EVENTS_KEEP_ALIVE_S", SHORT_KEEP_ALIVE_S)

        with _following(base_url) as messages:
            # An event of an import another test left running may come first.
            comment = next(message for message in messages if "comment" in message)

        assert comment == {"comment": "keep-alive"}

    def test_a_client_that_leaves_closes_its_subscription(self, served):
        base_url, _ = served
        before = IMPORT_EVENTS.subscription_count

        with _following(base_url):
            assert IMPORT_EVENTS.subscription_count == before + 1, "subscribed before the first line"

        deadline = time.monotonic() + DISCONNECT_NOTICED_TIMEOUT_S
        while IMPORT_EVENTS.subscription_count != before and time.monotonic() < deadline:
            time.sleep(POLL_INTERVAL_S)
        assert IMPORT_EVENTS.subscription_count == before
