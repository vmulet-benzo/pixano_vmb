# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""A small HTTP client for the Pixano routes an acquisition feed needs.

The dataset list, folder uploads, imports and their jobs: ``GET /datasets``, ``POST /io/uploads``,
``PUT /io/uploads/{upload_id}/files/{path}``, ``DELETE /io/uploads/{upload_id}``, ``POST /io/imports`` and
``GET /io/jobs/{job_id}``.
Standard library only (Python 3.10+): the notifier that will run on the acquisition machine reuses it.

Errors are typed: `PixanoUnreachableError` when no server answers (or its answer is cut short, or is not
JSON), `PixanoRequestError` when the server refuses a request (its status and detail kept),
`UploadSizeMismatchError` when an uploaded file did not arrive whole, `JobWaitTimeoutError` when a job
outlasts the wait.
"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_JOB_POLL_SECONDS = 0.5
DEFAULT_JOB_WAIT_SECONDS = 900.0
DEFAULT_RECORDS_PAGE_SIZE = 100

LEROBOT_FORMAT = "lerobot"
IMPORT_MODES = ("create", "add", "overwrite")

# A job in one of these states changes no more: done, failed, cancelled, rolled back, or cut short by a
# server restart (interrupted).
FINISHED_JOB_STATES = frozenset({"done", "error", "cancelled", "interrupted", "rolled_back"})
DONE = "done"
ERROR = "error"
INTERRUPTED = "interrupted"
CANCELLED = "cancelled"
# The error type of an import that found the dataset locked by another write: resubmit it later.
DATASET_BUSY_ERROR = "DatasetBusyError"

JSON_CONTENT_TYPE = "application/json"
BINARY_CONTENT_TYPE = "application/octet-stream"
HTTP_OK = 200
HTTP_CREATED = 201
HTTP_ACCEPTED = 202
HTTP_NO_CONTENT = 204
HTTP_NOT_FOUND = 404
ERROR_BODY_MAX_CHARS = 500
# How much of an answer that is not JSON an error message quotes.
NOT_JSON_EXCERPT_BYTES = 80
# The field of an upload's answer that says how many bytes the server stored.
UPLOAD_BYTES_FIELD = "bytes"


class PixanoError(Exception):
    """A Pixano request did not give what was asked."""


class PixanoUnreachableError(PixanoError):
    """No Pixano server answered at the URL (stopped, wrong port, network down, an answer cut short)."""


class PixanoRequestError(PixanoError):
    """The server answered with an error status.

    Attributes:
        status: The HTTP status.
        detail: The server's explanation, as it sent it.
    """

    def __init__(self, method: str, url: str, status: int, detail: Any):
        """Keep the status and the detail; the message names the request."""
        super().__init__(f"{method} {url} answered {status}: {detail}")
        self.status = status
        self.detail = detail


class UploadSizeMismatchError(PixanoError):
    """The server stored a file with another size than the local one."""


class JobWaitTimeoutError(PixanoError):
    """The job did not finish within the wait."""


@dataclass(frozen=True)
class UploadSession:
    """A staging folder on the server that files stream into before an import.

    Attributes:
        upload_id: The session's identifier, in its upload URLs.
        source: The folder's path on the server, the import's source.
    """

    upload_id: str
    source: str


def build_import_request(
    source: str,
    dataset_name: str,
    *,
    mode: str,
    namespace: str | None = None,
    episodes: list[int] | None = None,
    data_format: str = LEROBOT_FORMAT,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The body of ``POST /io/imports`` for an import that computes nothing after it.

    Args:
        source: The folder to import, as the server reads it: an upload's source, or a server path.
        dataset_name: The Pixano dataset; an add finds it by this name.
        mode: "create" (the dataset must not exist), "add" (it must) or "overwrite".
        namespace: The id namespace. For LeRobot, records are keyed by (namespace, "train",
            episode_index): give the LeRobot folder's name, so that the ids match an import made by hand.
        episodes: The LeRobot episodes to import; all of the folder's when None.
        data_format: The format of the source.
        options: Further importer options; ``episodes`` overrides an ``episodes`` entry there.

    Returns:
        The request body, as JSON-ready data.

    Raises:
        ValueError: An unknown mode, or an empty dataset name.
    """
    if mode not in IMPORT_MODES:
        raise ValueError(f"Unknown import mode '{mode}' (one of {', '.join(IMPORT_MODES)}).")
    if not dataset_name.strip():
        raise ValueError("The dataset name is empty.")
    spec: dict[str, Any] = {"format": data_format, "mode": mode, "dataset": {"name": dataset_name}}
    if namespace:
        spec["ids"] = {"namespace": namespace}
    merged_options = dict(options or {})
    if episodes is not None:
        merged_options["episodes"] = sorted(int(index) for index in episodes)
    if merged_options:
        spec["options"] = merged_options
    return {"source": source, "spec": spec, "compute_embeddings": False, "compute_statistics": False}


def job_record_count(job: dict[str, Any]) -> int | None:
    """The records a finished import wrote, when the job says."""
    counts = (job.get("progress") or {}).get("table_counts") or {}
    records = counts.get("records")
    return int(records) if records is not None else None


def job_error_type(job: dict[str, Any]) -> str:
    """The error class a failed job recorded ("DatasetBusyError", ...), empty if none."""
    return str((job.get("error") or {}).get("type") or "")


def job_error_message(job: dict[str, Any]) -> str:
    """The error message a failed job recorded, empty if none."""
    return str((job.get("error") or {}).get("message") or "")


class PixanoClient:
    """Calls one Pixano server.

    Attributes:
        base_url: The server's URL, without a trailing slash.
        timeout: The socket timeout of each request, in seconds.
    """

    def __init__(self, base_url: str, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        """Bind the client to a server URL such as ``http://127.0.0.1:7492``."""
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # ------------------------------------------------------------------
    # Datasets
    # ------------------------------------------------------------------

    def list_datasets(self) -> list[dict[str, Any]]:
        """The datasets of the library, each with its ``id``, ``name`` and ``num_records``."""
        return list(self._request("GET", "/datasets"))

    def find_dataset(self, name: str) -> dict[str, Any] | None:
        """The dataset of that name, or None."""
        return next((dataset for dataset in self.list_datasets() if dataset.get("name") == name), None)

    def list_records(
        self, dataset_id: str, *, limit: int = DEFAULT_RECORDS_PAGE_SIZE, offset: int = 0
    ) -> dict[str, Any]:
        """One page of a dataset's records: ``items``, ``total``, ``limit``, ``offset``."""
        query = urllib.parse.urlencode({"limit": limit, "offset": offset})
        return dict(self._request("GET", f"/datasets/{_quote(dataset_id)}/records?{query}"))

    # ------------------------------------------------------------------
    # Uploads
    # ------------------------------------------------------------------

    def open_upload(self) -> UploadSession:
        """Create a staging folder on the server for the files of one import."""
        payload = self._request("POST", "/io/uploads", expected=(HTTP_CREATED,))
        return UploadSession(upload_id=str(payload["upload_id"]), source=str(payload["source"]))

    def put_file(self, upload_id: str, relative_path: str, local_path: Path) -> int:
        """Stream one file into an upload session, under its relative path, and check it arrived whole.

        Args:
            upload_id: The session.
            relative_path: Where the file goes in the session, with "/" separators (``meta/info.json``).
            local_path: The file to send.

        Returns:
            The bytes the server stored.

        Raises:
            UploadSizeMismatchError: The server stored another size than the file's, or did not say.
        """
        local_path = Path(local_path)
        size = local_path.stat().st_size
        path = f"/io/uploads/{_quote(upload_id)}/files/{_quote(relative_path, safe='/')}"
        with local_path.open("rb") as body:
            payload = self._request(
                "PUT",
                path,
                body=body,
                headers={"Content-Type": BINARY_CONTENT_TYPE, "Content-Length": str(size)},
            )
        stored = payload.get(UPLOAD_BYTES_FIELD) if isinstance(payload, dict) else None
        if stored is None:
            raise UploadSizeMismatchError(
                f"{relative_path}: sent {size} bytes, the server did not say what it stored."
            )
        if int(stored) != size:
            raise UploadSizeMismatchError(f"{relative_path}: sent {size} bytes, the server stored {stored}.")
        return int(stored)

    def delete_upload(self, upload_id: str) -> None:
        """Discard an upload session and its files.

        The server deletes a session itself once an import of it is done or cancelled; a failed import
        keeps it, so that the import can resume. A client that submits a fresh upload instead discards
        the old one.
        """
        self._request("DELETE", f"/io/uploads/{_quote(upload_id)}", expected=(HTTP_NO_CONTENT,))

    # ------------------------------------------------------------------
    # Imports and jobs
    # ------------------------------------------------------------------

    def start_import(self, request: dict[str, Any]) -> dict[str, Any]:
        """Queue an import (see `build_import_request`); returns its job, pending or running.

        The server answers before the import runs: an import refused later (the dataset busy, or missing
        in add mode) shows as the job's error.
        """
        return dict(self._request("POST", "/io/imports", json_body=request, expected=(HTTP_ACCEPTED,)))

    def get_job(self, job_id: str) -> dict[str, Any]:
        """One job: ``status``, ``error`` {type, message}, ``progress``, ``dataset`` (its id, once done)."""
        return dict(self._request("GET", f"/io/jobs/{_quote(job_id)}"))

    def wait_for_job(
        self,
        job_id: str,
        *,
        poll_seconds: float = DEFAULT_JOB_POLL_SECONDS,
        timeout_seconds: float = DEFAULT_JOB_WAIT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> dict[str, Any]:
        """Poll a job until it finishes (done, error, cancelled, interrupted or rolled back).

        Raises:
            JobWaitTimeoutError: The job was still pending or running after ``timeout_seconds``.
        """
        deadline = clock() + timeout_seconds
        while True:
            job = self.get_job(job_id)
            if job.get("status") in FINISHED_JOB_STATES:
                return job
            if clock() >= deadline:
                raise JobWaitTimeoutError(f"Job {job_id} is still {job.get('status')} after {timeout_seconds:.0f} s.")
            sleep(poll_seconds)

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        expected: tuple[int, ...] = (HTTP_OK,),
    ) -> Any:
        url = f"{self.base_url}{path}"
        request_headers = {"Accept": JSON_CONTENT_TYPE, **(headers or {})}
        data = body
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            request_headers["Content-Type"] = JSON_CONTENT_TYPE
        request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise PixanoRequestError(method, url, error.code, _error_detail(_read_error_body(error))) from None
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError) as error:
            # http.client.HTTPException: an answer cut short (IncompleteRead: the tunnel cut, Pixano killed), or
            # no HTTP at all (BadStatusLine).
            reason = getattr(error, "reason", error)
            raise PixanoUnreachableError(f"Pixano does not answer at {self.base_url} ({reason}).") from None
        if status not in expected:
            raise PixanoRequestError(method, url, status, _error_detail(raw))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            # Another program answers at this address (a port taken on the far end of the tunnel).
            raise PixanoUnreachableError(
                f"Pixano does not answer at {self.base_url}: {method} {path} answered something that is not JSON "
                f"({raw[:NOT_JSON_EXCERPT_BYTES]!r})."
            ) from None


def _quote(value: str, safe: str = "") -> str:
    return urllib.parse.quote(value, safe=safe)


def _read_error_body(error: urllib.error.HTTPError) -> bytes:
    """The body of an error answer, or nothing when it was cut short."""
    try:
        return error.read()
    except (http.client.HTTPException, ConnectionError, TimeoutError):
        return b""


def _error_detail(raw: bytes) -> Any:
    """The ``detail`` of a FastAPI error body, else the body's start."""
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")[:ERROR_BODY_MAX_CHARS]
    if isinstance(payload, dict) and "detail" in payload:
        return payload["detail"]
    return payload
