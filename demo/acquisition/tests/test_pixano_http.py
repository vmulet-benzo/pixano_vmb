# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""The HTTP client against the real Pixano application: request bodies, uploads, imports, jobs, errors."""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import lerobot_folder
import pixano_http
import pytest
from conftest import LOCALHOST, RECORDED_EPISODES, V21_NAME, LivePixano, _free_port, needs_ffmpeg

from pixano.api.routers.data_io import ImportRequestIO
from pixano.datasets.io.spec import ImportSpec
from pixano.datasets.locking import dataset_mutation_lock


DATASET = "robot_demo"
# A server that answers one request with bytes chosen by the test.
REQUEST_END = b"\r\n\r\n"
RECEIVE_BYTES = 65536
ANSWER_SECONDS = 5.0


class TestImportRequest:
    def test_the_server_reads_the_body_as_meant(self):
        body = pixano_http.build_import_request(
            "/mirror/session_01", DATASET, mode="add", namespace="session_01", episodes=[3, 1]
        )

        request = ImportRequestIO.model_validate(body)
        spec = ImportSpec.model_validate(request.spec)
        assert request.source == "/mirror/session_01"
        assert request.compute_embeddings is False and request.compute_statistics is False
        assert spec.format == pixano_http.LEROBOT_FORMAT
        assert spec.mode == "add"
        assert spec.dataset.name == DATASET
        assert spec.ids.namespace == "session_01"
        assert spec.options == {"episodes": [1, 3]}

    def test_without_episodes_nor_namespace_the_importer_defaults_apply(self):
        spec = ImportSpec.model_validate(pixano_http.build_import_request("/src", DATASET, mode="create")["spec"])
        assert spec.ids.namespace is None
        assert spec.options == {}

    @pytest.mark.parametrize(("mode", "name"), [("append", DATASET), ("add", "  ")])
    def test_an_unknown_mode_or_an_empty_name_is_refused(self, mode: str, name: str):
        with pytest.raises(ValueError):
            pixano_http.build_import_request("/src", name, mode=mode)


@needs_ffmpeg
def test_upload_then_import_through_the_real_server(live_pixano: LivePixano, v21_recording: Path):
    client = pixano_http.PixanoClient(live_pixano.url)
    assert client.list_datasets() == []

    upload = client.open_upload()
    files = lerobot_folder.meta_files(v21_recording)
    files += [
        relative
        for episode in lerobot_folder.list_complete_episodes(v21_recording).episodes
        for relative in episode.files
    ]
    for relative in files:
        assert (
            client.put_file(upload.upload_id, relative, v21_recording / relative)
            == (v21_recording / relative).stat().st_size
        )

    job = client.start_import(
        pixano_http.build_import_request(upload.source, DATASET, mode="create", namespace=V21_NAME)
    )
    assert job["status"] in ("pending", "running")
    finished = client.wait_for_job(job["job_id"])

    assert finished["status"] == pixano_http.DONE, finished
    assert pixano_http.job_record_count(finished) == len(RECORDED_EPISODES)
    dataset = client.find_dataset(DATASET)
    assert dataset is not None and dataset["num_records"] == len(RECORDED_EPISODES)
    records = client.list_records(dataset["id"])
    assert sorted(item["episode_index"] for item in records["items"]) == RECORDED_EPISODES
    assert client.get_job(job["job_id"])["dataset"] == dataset["id"]


@needs_ffmpeg
def test_an_add_into_a_locked_dataset_fails_busy(live_pixano: LivePixano, v21_recording: Path):
    client = pixano_http.PixanoClient(live_pixano.url)
    created = client.wait_for_job(
        client.start_import(
            pixano_http.build_import_request(
                str(v21_recording), DATASET, mode="create", namespace=V21_NAME, episodes=[0]
            )
        )["job_id"]
    )
    assert created["status"] == pixano_http.DONE, created

    add = pixano_http.build_import_request(str(v21_recording), DATASET, mode="add", namespace=V21_NAME, episodes=[1])
    # Another write (an annotation saved from the UI, a CLI import) holds the dataset's lock.
    with dataset_mutation_lock(live_pixano.library / DATASET):
        busy = client.wait_for_job(client.start_import(add)["job_id"])
    assert busy["status"] == pixano_http.ERROR
    assert pixano_http.job_error_type(busy) == pixano_http.DATASET_BUSY_ERROR

    retried = client.wait_for_job(client.start_import(add)["job_id"])
    assert retried["status"] == pixano_http.DONE
    dataset = client.find_dataset(DATASET)
    assert dataset is not None and dataset["num_records"] == len(RECORDED_EPISODES)


def test_an_unknown_job_is_a_request_error(live_pixano: LivePixano):
    with pytest.raises(pixano_http.PixanoRequestError) as raised:
        pixano_http.PixanoClient(live_pixano.url).get_job("no-such-job")
    assert raised.value.status == pixano_http.HTTP_NOT_FOUND
    assert "no-such-job" in str(raised.value.detail)


def test_the_test_server_keeps_its_folders_in_its_data_directory(live_pixano: LivePixano):
    # The application creates models/ at start: in the test's data directory, not in the working one.
    assert (live_pixano.data_dir / "models").is_dir()


def test_no_server_is_unreachable():
    client = pixano_http.PixanoClient(f"http://127.0.0.1:{_free_port()}")
    with pytest.raises(pixano_http.PixanoUnreachableError, match="does not answer"):
        client.list_datasets()


@contextmanager
def answering_once(answer: bytes) -> Iterator[str]:
    """A server on a free local port that reads one request, sends ``answer`` as it is, and closes; its URL."""
    listener = socket.create_server((LOCALHOST, 0))
    listener.settimeout(ANSWER_SECONDS)

    def answer_one_request() -> None:
        connection, _ = listener.accept()
        with connection:
            request = b""
            while REQUEST_END not in request:
                received = connection.recv(RECEIVE_BYTES)
                if not received:
                    return
                request += received
            connection.sendall(answer)

    thread = threading.Thread(target=answer_one_request, daemon=True)
    thread.start()
    try:
        yield f"http://{LOCALHOST}:{listener.getsockname()[1]}"
    finally:
        thread.join(ANSWER_SECONDS)
        listener.close()


def test_an_answer_cut_short_is_unreachable():
    # The tunnel cut, or Pixano killed, in the middle of an answer: a few bytes of the 100 announced.
    cut = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n[{"id":'
    with answering_once(cut) as url:
        with pytest.raises(pixano_http.PixanoUnreachableError, match="does not answer"):
            pixano_http.PixanoClient(url).list_datasets()


def test_an_answer_that_is_not_json_is_unreachable():
    # Another program answers at the address of the tunnel.
    body = b"<html>not Pixano</html>"
    page = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
    with answering_once(page) as url:
        with pytest.raises(pixano_http.PixanoUnreachableError, match="not JSON"):
            pixano_http.PixanoClient(url).list_datasets()
