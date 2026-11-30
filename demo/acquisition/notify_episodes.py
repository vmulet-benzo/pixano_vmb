# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

r"""Push each LeRobot episode to Pixano as soon as it is recorded: the v2 notifier, on the acquisition machine.

The v1 watcher (`watch_rsync`) runs next to Pixano and pulls the recording every few seconds. This notifier
runs on the acquisition machine, next to the recording, and pushes. Nothing is read on a timer: the kernel
says when LeRobot writes its metadata (`fs_events`: inotify on Linux, kqueue on macOS), and Pixano says when
an import ends (the Server-Sent Events of ``GET /io/events``).

What happens to an episode:

1. LeRobot writes the episode's files, then lists it in its metadata (``meta/episodes.jsonl`` in v2.x, a
   ``meta/episodes`` parquet file in v3.x). The kernel reports the metadata write. Once the folder has been
   quiet for QUIET_SECONDS, the notifier copies ``meta/`` into a temporary snapshot and lists the complete
   episodes from that copy (`lerobot_folder`): a last line still being written is left out of it. An episode
   listed before its files are written (LeRobot's ``batch_encoding_size`` encodes the videos later, in place)
   waits until its files exist and have not changed for QUIET_SECONDS.
2. For each LeRobot folder (the watched folder itself, or each of its session subfolders), the complete
   episodes neither imported nor given up are pushed. An upload is opened (``POST /io/uploads``); the
   snapshot's meta files and the new episodes' files go into it under their LeRobot paths (meta/, data/,
   videos/), each byte count checked; one import is posted (``POST /io/imports``) with
   ``options.episodes`` = the new episodes, ``ids.namespace`` = the LeRobot folder's name, and the Pixano
   dataset of ``--dataset``, created by the first import and added to afterwards. Pixano's LeRobot importer
   reads only the selected episodes' files, so the upload holds only theirs while meta lists them all.
   With ``--transport path``, Pixano reads the folder itself (same machine, or a shared mount): no upload,
   and the import's source is the folder as Pixano sees it (``--server-path``).
3. The end of the import comes from ``GET /io/events``, which a background thread follows from before the
   first import is posted, and reconnects to when it drops. The job is then read once
   (``GET /io/jobs/{job_id}``) for its details. A busy dataset (DatasetBusyError) is resubmitted after a
   pause that grows while it stays busy; an import cut short by a Pixano restart (interrupted) is
   resubmitted once Pixano is back; Pixano unreachable (the SSH tunnel down, Pixano restarting) keeps the
   episodes pending and retries with a bounded backoff; another error is logged and counted, and the
   episodes are given up after MAX_IMPORT_ATTEMPTS failures on the same files, as the v1 watcher does.
   Meanwhile their folder waits FAILED_IMPORT_RETRY_SECONDS between two tries and comes after the other
   folders, so that a folder whose imports fail does not hold back the live recording.

The journal (``<state dir>/notify-<dataset>.json``) is the v1 watcher's, in the same format: per LeRobot
folder, the episodes imported with the signature of their files, the failures, the episodes given up; and
the import in flight. A restart sends nothing twice, settles the import in flight, then catches up with the
complete episodes already in the folder. A second notifier on the same journal is refused. Each event
prints one line.

It runs with Python 3.10 or later, standard library only (pyarrow for LeRobot v3 folders only), with
fs_events.py, lerobot_folder.py, pixano_http.py and watch_rsync.py next to it::

    python3 notify_episodes.py --watch /data/recordings --dataset robot_demo
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import IO, Any

import fs_events
import lerobot_folder
import pixano_http
from watch_rsync import (
    ADD_MODE,
    BYTES_PER_MEGABYTE,
    CREATE_MODE,
    JOURNAL_NAME_UNSAFE,
    MAX_EPISODES_PER_IMPORT,
    MAX_IMPORT_ATTEMPTS,
    InFlight,
    JobOutcome,
    Journal,
    job_outcome,
    log,
    one_line,
)


# The far end of the SSH reverse tunnel (ssh -R 17492:127.0.0.1:7492 user@robot), on the robot.
DEFAULT_PIXANO_URL = "http://127.0.0.1:17492"
DEFAULT_STATE_DIR = "~/.pixano-notifier"
JOURNAL_PREFIX = "notify-"
JOURNAL_SUFFIX = ".json"
LOCK_SUFFIX = ".lock"
SNAPSHOT_PREFIX = "pixano-notify-meta-"
UPLOAD_TRANSPORT = "upload"
PATH_TRANSPORT = "path"
FAILED_CHECK_EXIT_CODE = 1

# A change is acted on once the folder has been quiet this long: LeRobot writes meta/info.json, then the
# episode's line, then its statistics, within a few milliseconds. A burst that never quiets down is read
# anyway this long after its first change.
QUIET_SECONDS = 0.5
MAX_SETTLE_SECONDS = 2.0

# The pauses before trying again after a failure. Each is the first pause of a backoff that doubles at each
# failure in a row, up to RETRY_BACKOFF_MAX_SECONDS, and starts again from it after a success:
# - Pixano unreachable (the SSH tunnel down, Pixano restarting) or answering an error, or an error nothing
#   else expected;
RETRY_FIRST_SECONDS = 1.0
# - the dataset being modified by another write (DatasetBusyError).
BUSY_RETRY_FIRST_SECONDS = 2.0
RETRY_BACKOFF_MAX_SECONDS = 5.0
# A failed import: its folder waits this long before its episodes are sent again, while the other folders go
# on. These retries end: an episode is given up after MAX_IMPORT_ATTEMPTS failures on the same files.
FAILED_IMPORT_RETRY_SECONDS = 3.0

# The import event stream: Pixano writes a comment every 15 s, so a stream silent for three of them is dead
# (a half-open tunnel), and is opened again.
EVENTS_PATH = "/io/events"
EVENT_STREAM_CONTENT_TYPE = "text/event-stream"
IMPORT_EVENT = "import"
STREAM_CONNECT_TIMEOUT_SECONDS = 10.0
STREAM_READ_TIMEOUT_SECONDS = 45.0
STREAM_MAX_LINE_BYTES = 1024 * 1024
STREAM_RECONNECT_INITIAL_SECONDS = 1.0
STREAM_RECONNECT_MAX_SECONDS = 5.0
# How long a stop waits for the stream's thread, which may be connecting; it is a daemon thread anyway.
STREAM_STOP_WAIT_SECONDS = 2.0
# The statuses of an import event after which the job changes no more (interrupted is set at Pixano's next
# start, and never streamed).
TERMINAL_EVENT_STATES = frozenset({pixano_http.DONE, pixano_http.ERROR, pixano_http.CANCELLED})
# How many ended imports the listener remembers, for a job whose id the main loop has not learnt yet.
ENDED_IMPORTS_KEPT = 200
SSE_COMMENT_PREFIX = ":"
SSE_DEFAULT_EVENT_NAME = "message"
MILLISECONDS_PER_SECOND = 1000

PYARROW_NEEDED = (
    "a LeRobot v3 folder is read with pyarrow: run the notifier with the Python of the LeRobot environment, "
    "which has it, or install it (python3 -m pip install pyarrow)"
)

# --check: how long the file event and the event stream checks wait for their answer.
CHECK_EVENT_WAIT_SECONDS = 3.0
CHECK_FILE_NAME = "notifier-check.txt"

# The key of the line that reports an error nothing else expected, shown once while it lasts.
UNEXPECTED_ERROR_KEY = "unexpected"


def _indexes(episodes: Iterable[int]) -> str:
    return ", ".join(str(index) for index in sorted(episodes))


def _nearest_existing_directory(path: Path) -> Path:
    """``path`` if it is a directory, else its closest ancestor that is one."""
    for candidate in (path, *path.parents):
        if candidate.is_dir():
            return candidate
    return Path(path.anchor or "/")


def still_written(folder: Path, episode: lerobot_folder.Episode, now: float) -> tuple[str, float] | None:
    """A file of an episode written less than QUIET_SECONDS ago, if there is one: it may still be growing.

    A modification time further ahead of ``now`` than QUIET_SECONDS is a clock set back, not a write going
    on: it counts as quiet, so that such a file never waits.

    Args:
        folder: The LeRobot folder.
        episode: The episode, whose files all exist.
        now: The time, in seconds since the epoch.

    Returns:
        The file, relative to the folder, and how long until it has been quiet for QUIET_SECONDS; None when
        every file has been.
    """
    for relative in episode.files:
        try:
            age = now - (folder / relative).stat().st_mtime
        except FileNotFoundError:
            continue
        if abs(age) < QUIET_SECONDS:
            return relative, QUIET_SECONDS - age
    return None


class Backoff:
    """The pauses before trying again after failures in a row: the first one, then doubling up to the longest.

    It paces a retry after a failure, which is not polling: nothing is tried again once the failure is over,
    and `reset`, after a success, starts the next series from the first pause.
    """

    def __init__(self, first: float, longest: float = RETRY_BACKOFF_MAX_SECONDS) -> None:
        """Start a series at ``first`` seconds."""
        self.first = first
        self.longest = longest
        self._next = first

    def pause(self) -> float:
        """The pause before the next try, in seconds; the one after it is twice as long, up to the longest."""
        pause = self._next
        self._next = min(self._next * 2, self.longest)
        return pause

    def reset(self) -> None:
        """A success: the next failure waits the first pause again."""
        self._next = self.first


# ----------------------------------------------------------------------
# The import events of Pixano (Server-Sent Events)
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ServerSentEvent:
    """One event of a Server-Sent Events stream.

    Attributes:
        name: Its ``event`` field ("message" when it has none).
        data: Its ``data`` lines, joined by newlines.
        event_id: Its ``id`` field.
    """

    name: str
    data: str
    event_id: str = ""


class EventStreamParser:
    """Turns the lines of a Server-Sent Events stream into events, as the specification reads them.

    Feed it each line without its line ending: an empty line ends an event, a line starting with ":" is a
    comment (Pixano's keep-alive), ``retry`` sets `retry_seconds`.

    Attributes:
        retry_seconds: The reconnection delay the server asked for, None until it does.
    """

    def __init__(self) -> None:
        """Start with no event under way."""
        self._name = ""
        self._data: list[str] = []
        self._event_id = ""
        self.retry_seconds: float | None = None

    def feed(self, line: str) -> ServerSentEvent | None:
        """Read one line; return the event it ends, if it ends one."""
        if not line:
            return self._dispatch()
        if line.startswith(SSE_COMMENT_PREFIX):
            return None
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._name = value
        elif field == "data":
            self._data.append(value)
        elif field == "id":
            self._event_id = value
        elif field == "retry" and value.isdigit():
            self.retry_seconds = int(value) / MILLISECONDS_PER_SECOND
        return None

    def _dispatch(self) -> ServerSentEvent | None:
        if not self._data:
            self._name = ""
            return None
        event = ServerSentEvent(
            name=self._name or SSE_DEFAULT_EVENT_NAME, data="\n".join(self._data), event_id=self._event_id
        )
        self._name, self._data = "", []
        return event


class EventStreamRefusedError(Exception):
    """The server answered the event stream request, but not with a stream."""


class ImportEventListener:
    """Follows ``GET /io/events`` in a background thread, and keeps the end of each import it hears.

    The thread blocks on the stream's socket until Pixano writes a line: that is waiting, not polling.
    Pixano subscribes the stream before it writes the stream's first line, so once that line is read every
    later change of an import is heard: `connected` turns true then, and `generation` counts these
    connections. When the stream ends or fails (Pixano stopped, the tunnel dropped, nothing heard for
    STREAM_READ_TIMEOUT_SECONDS), the thread opens it again; after a failed attempt it waits a backoff that
    doubles up to STREAM_RECONNECT_MAX_SECONDS, which is a retry after a failure, not polling. Pixano
    replays nothing, so whoever waits for an import reads the job once after each new connection.

    ``on_change`` is called, from the thread, at each connection and each end of an import; it must be
    quick (the notifier passes the file watcher's ``wake``). It is never called after `stop`.

    Attributes:
        url: The stream's URL.
    """

    def __init__(
        self,
        base_url: str,
        on_change: Callable[[], None],
        *,
        emit: Callable[[str], None] = log,
        read_timeout: float = STREAM_READ_TIMEOUT_SECONDS,
        reconnect_max: float = STREAM_RECONNECT_MAX_SECONDS,
    ) -> None:
        """Bind the listener to a Pixano URL such as ``http://127.0.0.1:17492``; `start` opens the stream."""
        self.url = f"{base_url.rstrip('/')}{EVENTS_PATH}"
        parts = urllib.parse.urlsplit(self.url)
        self._https = parts.scheme == "https"
        self._host = parts.hostname or ""
        self._port = parts.port
        self._path = parts.path
        self._on_change = on_change
        self._emit = emit
        self._read_timeout = read_timeout
        self._reconnect_max = reconnect_max
        self._lock = threading.Lock()
        self._ended: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._generation = 0
        self._connected = False
        self._stopped = False
        self._socket: socket.socket | None = None
        self._stop_requested = threading.Event()
        self._first_attempt_over = threading.Event()
        self._last_failure = ""
        self._thread = threading.Thread(target=self._run, name="pixano-import-events", daemon=True)

    @property
    def connected(self) -> bool:
        """Whether the stream is open and subscribed: every import's change from now on is heard."""
        with self._lock:
            return self._connected

    @property
    def generation(self) -> int:
        """How many times the stream was opened and subscribed; 0 before the first time."""
        with self._lock:
            return self._generation

    def ended(self, job_id: str) -> dict[str, Any] | None:
        """The event that ended this import (done, error or cancelled), if the stream carried it."""
        with self._lock:
            return self._ended.get(job_id)

    def start(self) -> None:
        """Open the stream in the background thread."""
        self._thread.start()

    def wait_first_attempt(self, timeout: float) -> bool:
        """Wait until the first attempt to open the stream connected or failed; return whether it is over."""
        return self._first_attempt_over.wait(timeout)

    def stop(self, timeout: float | None = None) -> None:
        """Close the stream and end the thread; ``on_change`` is not called any more."""
        with self._lock:
            self._stopped = True
            stream_socket = self._socket
        self._stop_requested.set()
        if stream_socket is not None:
            try:
                # Wakes the thread from its blocking read.
                stream_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._thread.is_alive():
            self._thread.join(timeout)

    def _run(self) -> None:
        delay = STREAM_RECONNECT_INITIAL_SECONDS
        while not self._stop_requested.is_set():
            try:
                self._follow()
                reason = "Pixano ended the stream"
            except (OSError, http.client.HTTPException, EventStreamRefusedError) as error:
                reason = str(error) or type(error).__name__
            except Exception as error:
                # Anything else would end this thread silently, and the notifier would wait for import ends that
                # nobody hears: say it, and open the stream again.
                reason = f"unexpected {type(error).__name__}: {error}"
            was_connected = self._disconnected()
            self._first_attempt_over.set()
            if self._stop_requested.is_set():
                return
            if was_connected:
                delay = STREAM_RECONNECT_INITIAL_SECONDS
                self._emit(f"disconnected from {self.url}: {reason}; opening it again")
            elif reason != self._last_failure:
                self._emit(
                    f"unreachable import events at {self.url}: {reason}; trying again, every "
                    f"{self._reconnect_max:g} s at most"
                )
            self._last_failure = reason
            # A pause after a failed or dropped connection, cut short by stop().
            self._stop_requested.wait(delay)
            delay = min(delay * 2, self._reconnect_max)

    def _follow(self) -> None:
        """Open the stream and read it until it ends; raise when it cannot be opened or fails."""
        connection_class = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        connection = connection_class(self._host, self._port, timeout=STREAM_CONNECT_TIMEOUT_SECONDS)
        try:
            connection.connect()
            stream_socket = connection.sock
            with self._lock:
                if self._stopped:
                    return
                # From now on, stop() can wake this thread from its reads.
                self._socket = stream_socket
            connection.request(
                "GET", self._path, headers={"Accept": EVENT_STREAM_CONTENT_TYPE, "Cache-Control": "no-cache"}
            )
            response = connection.getresponse()
            content_type = response.getheader("Content-Type", "") or ""
            if response.status != pixano_http.HTTP_OK or not content_type.startswith(EVENT_STREAM_CONTENT_TYPE):
                raise EventStreamRefusedError(
                    f"GET {self._path} answered {response.status} {content_type or '(no content type)'}: this "
                    "Pixano does not stream import events (start the one of the acquisition demo)"
                )
            stream_socket.settimeout(self._read_timeout)
            parser = EventStreamParser()
            subscribed = False
            while True:
                raw = response.readline(STREAM_MAX_LINE_BYTES)
                if not raw:
                    return
                if not subscribed:
                    subscribed = True
                    self._subscribed()
                event = parser.feed(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
                if event is not None and event.name == IMPORT_EVENT:
                    self._heard(event)
        finally:
            with self._lock:
                self._socket = None
            connection.close()

    def _subscribed(self) -> None:
        with self._lock:
            self._connected = True
            self._generation += 1
        self._first_attempt_over.set()
        self._last_failure = ""
        self._emit(f"connected to {self.url}: Pixano tells this notifier when an import ends")
        self._notify()

    def _heard(self, event: ServerSentEvent) -> None:
        try:
            payload = json.loads(event.data)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        job_id = str(payload.get("job_id") or "")
        if not job_id or payload.get("status") not in TERMINAL_EVENT_STATES:
            return
        with self._lock:
            self._ended[job_id] = payload
            self._ended.move_to_end(job_id)
            while len(self._ended) > ENDED_IMPORTS_KEPT:
                self._ended.popitem(last=False)
        self._notify()

    def _disconnected(self) -> bool:
        with self._lock:
            was_connected = self._connected
            self._connected = False
            return was_connected

    def _notify(self) -> None:
        with self._lock:
            if not self._stopped:
                self._on_change()


# ----------------------------------------------------------------------
# What to watch, and what a folder holds
# ----------------------------------------------------------------------


def watch_targets(root: Path) -> list[Path]:
    """The directories and files whose changes may mean that LeRobot listed an episode.

    The watched folder itself (a new session folder, a new meta/), then for each LeRobot folder (the root
    when it is one, else each of its subfolders) the folder, its meta/ and everything under meta/: the
    episode list grows there, and a v3 layout adds parquet files under meta/episodes/. data/, videos/ and
    LeRobot's temporary images/ are not watched: their writes come before the episode is listed.

    Args:
        root: One LeRobot folder, or a parent folder of session folders. When it does not exist yet, its
            closest existing ancestor is watched, to hear it appear.

    Returns:
        The paths, directories first for each folder.
    """
    if not root.is_dir():
        return [_nearest_existing_directory(root)]
    if lerobot_folder.is_lerobot_dataset(root):
        candidates = [root]
    else:
        # The root itself too: it may be a LeRobot folder being created, whose meta/info.json is not there yet.
        candidates = [root, *sorted(child for child in root.iterdir() if child.is_dir())]
    targets: list[Path] = []
    for candidate in candidates:
        targets.append(candidate)
        meta = candidate / lerobot_folder.META_DIR
        if meta.is_dir():
            targets.append(meta)
            targets.extend(sorted(meta.rglob("*")))
    return targets


@dataclass(frozen=True)
class LeRobotFolder:
    """One LeRobot folder the notifier pushes from.

    Attributes:
        name: The folder's name: the records' id namespace, and the journal's key.
        path: The folder, on this machine.
    """

    name: str
    path: Path


@dataclass(frozen=True)
class MetaSnapshot:
    """A copy of a LeRobot folder's meta/, taken at one moment, and the complete episodes it lists.

    Attributes:
        directory: The folder holding the copy, as ``<directory>/meta/...``.
        files: The copied files, relative to ``directory``, meta/info.json first.
        listing: The complete episodes the copy lists.
        listed_at: When LeRobot last wrote one of the meta files, in seconds since the epoch.
        partial_line: A last line of meta/episodes.jsonl was being written, and was cut from the copy.
    """

    directory: Path
    files: tuple[str, ...]
    listing: lerobot_folder.EpisodeListing
    listed_at: float
    partial_line: bool = False


def take_meta_snapshot(folder: Path, destination: Path) -> MetaSnapshot:
    """Copy the meta files of a LeRobot folder, and list the complete episodes of the copy.

    The episodes the copy lists have their files on disk already, since LeRobot lists an episode once its
    files are written. A last line of meta/episodes.jsonl caught while LeRobot wrote it is cut from the
    copy, which Pixano's importer would refuse.

    Args:
        folder: The LeRobot folder.
        destination: An empty folder for the copy.

    Raises:
        lerobot_folder.MetadataNotReadyError: meta/info.json was caught being rewritten.
        lerobot_folder.LeRobotFolderError: The folder is not a LeRobot folder Pixano reads, or its metadata
            is corrupt.
        OSError: A meta file cannot be read.
    """
    copied: list[str] = []
    listed_at = 0.0
    for relative in lerobot_folder.meta_files(folder):
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            listed_at = max(listed_at, (folder / relative).stat().st_mtime)
            shutil.copyfile(folder / relative, target)
        except FileNotFoundError:
            # Replaced through a rename since it was listed: the rename is heard, and read next time.
            continue
        copied.append(relative)
    partial_line = lerobot_folder.truncate_partial_last_line(destination / lerobot_folder.V2_EPISODES_PATH)
    listing = lerobot_folder.list_complete_episodes(destination)
    return MetaSnapshot(
        directory=destination, files=tuple(copied), listing=listing, listed_at=listed_at, partial_line=partial_line
    )


# ----------------------------------------------------------------------
# How the episodes reach Pixano
# ----------------------------------------------------------------------


class FilesChangedError(Exception):
    """An episode's files changed while they were being sent."""


@dataclass(frozen=True)
class PreparedSource:
    """What an import reads its episodes from.

    Attributes:
        source: The folder, as Pixano reads it: an upload's staging folder, or a path on Pixano's machine.
        upload_id: The upload holding the files, empty when Pixano reads the folder itself.
        files: How many files were uploaded.
        size: How many bytes were uploaded.
        seconds: How long the upload took.
    """

    source: str
    upload_id: str = ""
    files: int = 0
    size: int = 0
    seconds: float = 0.0


class Transport(ABC):
    """How an import gets to read a LeRobot folder's episodes."""

    name = ""

    @abstractmethod
    def prepare(self, folder: Path, snapshot: MetaSnapshot, batch: list[lerobot_folder.Episode]) -> PreparedSource:
        """Make the episodes of ``batch`` readable by Pixano; return the import's source."""

    def discard(self, prepared: PreparedSource) -> None:
        """Let go of what `prepare` made, once the import cannot use it any more."""


class UploadTransport(Transport):
    """Sends the files through Pixano's uploads: meta/ as the snapshot holds it, and the batch's own files."""

    name = UPLOAD_TRANSPORT

    def __init__(self, client: pixano_http.PixanoClient, clock: Callable[[], float] = time.monotonic) -> None:
        """Upload to the Pixano of ``client``."""
        self.client = client
        self.clock = clock

    def prepare(self, folder: Path, snapshot: MetaSnapshot, batch: list[lerobot_folder.Episode]) -> PreparedSource:
        """Open an upload and put the snapshot's meta files, then the batch's files, at the upload's root.

        Raises:
            FilesChangedError: An episode file was written while it was sent.
            pixano_http.UploadSizeMismatchError: Pixano stored a file with another size.
            pixano_http.PixanoError: Pixano refused a request, or does not answer.
        """
        started = self.clock()
        episode_files = list(dict.fromkeys(relative for episode in batch for relative in episode.files))
        before = lerobot_folder.files_signature(folder, episode_files)
        upload = self.client.open_upload()
        prepared = PreparedSource(source=upload.source, upload_id=upload.upload_id)
        try:
            size = 0
            for relative in snapshot.files:
                size += self.client.put_file(upload.upload_id, relative, snapshot.directory / relative)
            for relative in episode_files:
                size += self.client.put_file(upload.upload_id, relative, folder / relative)
            if lerobot_folder.files_signature(folder, episode_files) != before:
                raise FilesChangedError("files were written while they were sent")
        except BaseException:
            self.discard(prepared)
            raise
        return replace(
            prepared, files=len(snapshot.files) + len(episode_files), size=size, seconds=self.clock() - started
        )

    def discard(self, prepared: PreparedSource) -> None:
        """Delete the upload, when Pixano still has it (a failed import keeps its upload)."""
        if not prepared.upload_id:
            return
        try:
            self.client.delete_upload(prepared.upload_id)
        except pixano_http.PixanoError:
            # Gone already, or Pixano unreachable: Pixano removes stale uploads when it starts.
            pass


class PathTransport(Transport):
    """Lets Pixano read the folder itself: the same machine, or a folder Pixano's machine mounts."""

    name = PATH_TRANSPORT

    def __init__(self, root: Path, server_root: str | None = None) -> None:
        """Map the watched folder ``root`` to ``server_root``, the path Pixano sees it at (itself if None)."""
        self.root = root
        self.server_root = server_root

    def prepare(self, folder: Path, snapshot: MetaSnapshot, batch: list[lerobot_folder.Episode]) -> PreparedSource:
        """The folder's path as Pixano sees it."""
        return PreparedSource(source=self.server_path(folder))

    def server_path(self, folder: Path) -> str:
        """Where Pixano sees ``folder``, which is the watched folder or one of its subfolders."""
        if self.server_root is None:
            return str(folder)
        relative = folder.relative_to(self.root)
        return str(PurePosixPath(self.server_root).joinpath(*relative.parts))


# ----------------------------------------------------------------------
# The notifier
# ----------------------------------------------------------------------


class Notifier:
    """Watches a recording folder and pushes each complete episode to a Pixano dataset.

    One thread does everything but following the import events: it sleeps in ``watcher.wait`` until a file
    event, a wake from the listener (a connection, an import's end), or the end of a pause it set itself.
    None of these pauses is polling, since each one follows something that happened:

    - the quiet period after a change heard (a debounce), or after the last write of a file an episode
      needs (LeRobot may still be writing it);
    - the pause before trying again after a failure: a bounded backoff (`Backoff`) while Pixano is
      unreachable, answers an error or finds the dataset busy, or after an error nothing else expected;
      FAILED_IMPORT_RETRY_SECONDS for the folder of a failed import, whose retries end after
      MAX_IMPORT_ATTEMPTS failures on the same files.

    With no change heard and nothing failing, it reads neither the folder nor Pixano.

    Attributes:
        errors: How many errors were met since the start.
    """

    def __init__(
        self,
        root: Path,
        client: pixano_http.PixanoClient,
        dataset: str,
        journal: Journal,
        transport: Transport,
        watcher: fs_events.FileWatcher,
        events: ImportEventListener,
        *,
        emit: Callable[[str], None] = log,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind the notifier; nothing runs until `run`.

        Args:
            root: The recording: one LeRobot folder, or a parent folder of session folders.
            client: The Pixano server.
            dataset: The Pixano dataset the episodes go into, created by the first import if missing.
            journal: What was sent already.
            transport: How the files reach Pixano.
            watcher: The file events; the notifier sets what it watches.
            events: The import events, not started yet; `run` starts and stops it.
            emit: Where event lines go.
            clock: The monotonic clock of the pauses.
        """
        self.root = root
        self.client = client
        self.dataset = dataset
        self.journal = journal
        self.transport = transport
        self.watcher = watcher
        self.events = events
        self.emit = emit
        self.clock = clock
        self.errors = 0
        self._stopped = False
        # When to read the folder next (monotonic seconds), None until something calls for it.
        self._scan_at: float | None = 0.0
        self._burst_started: float | None = None
        # When to read the job in flight again, after a read that failed.
        self._job_read_at: float | None = None
        # The listener's generation when the job in flight was last read, or submitted.
        self._checked_generation = 0
        self._last_generation = 0
        self._blocked_on_events = False
        # The pauses before trying again: Pixano unreachable or answering an error, the dataset busy, an error
        # nothing else expected.
        self._pixano_backoff = Backoff(RETRY_FIRST_SECONDS)
        self._busy_backoff = Backoff(BUSY_RETRY_FIRST_SECONDS)
        self._unexpected_backoff = Backoff(RETRY_FIRST_SECONDS)
        # When each folder whose last import failed may send again (monotonic seconds); the others go on meanwhile.
        self._folder_retry_at: dict[str, float] = {}
        self._prepared: PreparedSource | None = None
        self._listed_at: float | None = None
        # Watched besides watch_targets: the closest folders of the files an episode waits for, and the files
        # still being written.
        self._awaited: frozenset[Path] = frozenset()
        self._dataset_checked = False
        self._seen: set[tuple[str, int]] = set()
        self._shown: dict[str, str] = {}

    # -- the loop -------------------------------------------------------

    def run(self) -> None:
        """Push episodes until `stop` is called, or Ctrl-C; the import events start and stop with it."""
        self.events.start()
        try:
            self._say(
                f"watching {self.root} ({self.watcher.backend}) for '{self.dataset}' at {self.client.base_url}, "
                f"sending by {self.transport.name} (journal {self.journal.path})"
            )
            self._refresh_watches()
            # Once, so that the catch-up below finds the stream open when Pixano answers.
            self.events.wait_first_attempt(STREAM_CONNECT_TIMEOUT_SECONDS)
            while not self._stopped:
                try:
                    self._act()
                except Exception as error:
                    # A surprise (a folder that cannot be listed, an answer nothing expected) must not end the
                    # notifier in the middle of a demo: it says so, and tries again after a backoff.
                    self._recover(error)
                changed = self.watcher.wait(self._timeout())
                if changed:
                    self._changed()
        finally:
            self.events.stop(timeout=STREAM_STOP_WAIT_SECONDS)

    def stop(self) -> None:
        """End `run`, from another thread."""
        self._stopped = True
        self.watcher.wake()

    def _act(self) -> None:
        """Settle the import in flight, then read the folder and send what is due."""
        generation = self.events.generation
        if generation != self._last_generation:
            self._last_generation = generation
            if self._scan_at is not None:
                # Pixano is back: what waited for it goes now, not at the end of its backoff.
                self._schedule_scan(0.0)
        if self.journal.in_flight is not None:
            self._settle_in_flight()
            if self.journal.in_flight is not None:
                return
        if self._blocked_on_events and self.events.connected:
            self._blocked_on_events = False
            self._scan()
        elif self._scan_at is not None and self.clock() >= self._scan_at:
            self._scan()

    def _timeout(self) -> float | None:
        """How long the loop may sleep before a pause it set ends; None to sleep until an event."""
        deadline = self._job_read_at if self.journal.in_flight is not None else self._scan_at
        if deadline is None:
            return None
        return max(deadline - self.clock(), 0.0)

    def _changed(self) -> None:
        """Something watched changed: read the folder once it has been quiet for QUIET_SECONDS.

        The pause is a debounce after an event: LeRobot writes several meta files per episode.
        """
        now = self.clock()
        if self._burst_started is None:
            self._burst_started = now
        self._scan_at = min(now + QUIET_SECONDS, self._burst_started + MAX_SETTLE_SECONDS)

    def _schedule_scan(self, delay: float) -> None:
        """Read the folders in ``delay`` seconds, but not before the quiet period of a change heard meanwhile.

        A change heard during an import may be LeRobot writing its metadata at this very moment: reading it
        before the folder is quiet would catch a file half written.
        """
        scan_at = self.clock() + delay
        if self._burst_started is not None and self._scan_at is not None:
            scan_at = max(scan_at, self._scan_at)
        self._scan_at = scan_at

    def _scan_by(self, deadline: float) -> None:
        """Read the folders at ``deadline`` (monotonic seconds) at the latest."""
        self._scan_at = deadline if self._scan_at is None else min(self._scan_at, deadline)

    # -- reading the folder ---------------------------------------------

    def _scan(self) -> None:
        """Read every LeRobot folder; send the first batch of episodes ready, if Pixano can hear of it."""
        self._scan_at = None
        self._burst_started = None
        # Watches first: a write after this read is heard, and read again.
        self._refresh_watches()
        previous_awaited = self._awaited
        self._awaited = frozenset()
        try:
            if not self._dataset_checked and self.events.connected:
                self._check_dataset_once()
            self._send_first_batch()
        except pixano_http.PixanoUnreachableError as error:
            self._unreachable(error)
        except pixano_http.PixanoError as error:
            self._error(str(error))
            self._schedule_scan(self._pixano_backoff.pause())
        else:
            # The folders were read through: an error nothing else expected is over.
            self._unexpected_backoff.reset()
            self._shown.pop(UNEXPECTED_ERROR_KEY, None)
        finally:
            if self._awaited != previous_awaited:
                self._refresh_watches()

    def _send_first_batch(self) -> None:
        """Send the first batch of episodes ready, folder by folder in `_in_turn` order."""
        for folder in self._in_turn(self._folders()):
            with tempfile.TemporaryDirectory(prefix=SNAPSHOT_PREFIX) as scratch:
                found = self._ready_batch(folder, Path(scratch))
                if found is None:
                    continue
                if not self.events.connected:
                    # An import posted now could end unheard: wait for the stream (the listener wakes us).
                    self._once(
                        "events",
                        f"waiting for Pixano at {self.client.base_url}: episodes are ready, and go once its "
                        "import events are connected",
                    )
                    self._blocked_on_events = True
                    return
                self._shown.pop("events", None)
                snapshot, batch, signatures = found
                self._submit(folder, snapshot, batch, signatures)
                return

    def _folders(self) -> list[LeRobotFolder]:
        return [LeRobotFolder(name=path.name, path=path) for path in lerobot_folder.find_datasets(self.root)]

    def _in_turn(self, folders: list[LeRobotFolder]) -> list[LeRobotFolder]:
        """The folders to read now, in the order their episodes go.

        A folder whose last import failed is not read again before FAILED_IMPORT_RETRY_SECONDS (a read is
        planned for then), and comes after the folders without failures: a folder whose imports keep failing
        does not hold back the live recording.
        """
        now = self.clock()
        due = []
        for folder in folders:
            retry_at = self._folder_retry_at.get(folder.name)
            if retry_at is not None and retry_at > now:
                self._scan_by(retry_at)
                continue
            due.append(folder)
        return sorted(due, key=lambda folder: bool(self.journal.folder(folder.name).failures))

    def _refresh_watches(self) -> None:
        try:
            self.watcher.watch([*watch_targets(self.root), *sorted(self._awaited)])
        except OSError as error:
            self.errors += 1
            self._once("watch", f"error cannot watch {self.root}: {error}")
            return
        self._shown.pop("watch", None)
        if not self.root.is_dir():
            self._once("root", f"waiting {self.root} does not exist yet")
        else:
            self._shown.pop("root", None)

    def _ready_batch(
        self, folder: LeRobotFolder, scratch: Path
    ) -> tuple[MetaSnapshot, list[lerobot_folder.Episode], dict[int, str]] | None:
        """The episodes of a folder to send now, with the meta snapshot that lists them; None when none."""
        meta_key, error_key = f"{folder.name}/meta", f"{folder.name}/error"
        try:
            snapshot = take_meta_snapshot(folder.path, scratch)
        except lerobot_folder.MetadataNotReadyError:
            # Caught while LeRobot rewrote it in place: the end of the write is heard, and the folder read again.
            # The line names the folder's own file, not the snapshot's, and shows once while this lasts.
            self._wait(meta_key, folder.name, f"{lerobot_folder.INFO_PATH} was being written; read again once it is")
            return None
        except (lerobot_folder.LeRobotFolderError, OSError) as error:
            self.errors += 1
            self._once(error_key, f"error {folder.name}: {error}")
            return None
        except ImportError as error:
            # Only a LeRobot v3 folder imports a module beyond the standard library.
            self.errors += 1
            self._once(error_key, f"error {folder.name}: {error}; {PYARROW_NEEDED}")
            return None
        self._shown.pop(error_key, None)
        listing = snapshot.listing
        if not listing.importable:
            self._wait(
                meta_key,
                folder.name,
                f"{', '.join(listing.unreadable_files)} cannot be read yet: a LeRobot v3 recording writes its "
                "episode list when it is finalized",
            )
            return None
        if snapshot.partial_line:
            # The end of the line's write is heard, and the folder read again.
            self._wait(meta_key, folder.name, "the last line of meta/episodes.jsonl was being written; left out")
        else:
            self._shown.pop(meta_key, None)
        complete = {episode.index: episode for episode in listing.episodes}
        self._report_left_over(folder.name, complete)
        signatures = {
            index: lerobot_folder.files_signature(folder.path, episode.files) for index, episode in complete.items()
        }
        self._take_back_changed(folder.name, signatures, complete)
        pending = self.journal.pending(folder.name, list(complete))
        self._report_seen(folder.name, pending, complete)
        ready = self._ready(folder, pending, complete)
        if not ready:
            return None
        batch_size = 1 if self.journal.folder(folder.name).failures else MAX_EPISODES_PER_IMPORT
        return snapshot, [complete[index] for index in ready[:batch_size]], signatures

    def _ready(
        self, folder: LeRobotFolder, pending: list[int], complete: dict[int, lerobot_folder.Episode]
    ) -> list[int]:
        """The pending episodes whose files are all written; the others' files are watched until they are.

        LeRobot lists an episode once its files are written, except with ``batch_encoding_size`` above one,
        which encodes the videos later, in place, for a few seconds. A file not there yet is awaited in its
        closest existing folder. A file written less than QUIET_SECONDS ago may still be growing: it is
        watched itself, and a read is planned for when it has been quiet that long, in case its last write
        came before the watch.
        """
        ready = []
        awaited = set(self._awaited)
        missing_ones: list[lerobot_folder.Episode] = []
        now = time.time()
        for index in pending:
            episode = complete[index]
            key = f"{folder.name}/episode {index}"
            missing = lerobot_folder.missing_files(folder.path, episode)
            if missing:
                self._wait(key, folder.name, f"episode {index}: {len(missing)} file(s) not written yet ({missing[0]})")
                awaited.update(_nearest_existing_directory((folder.path / relative).parent) for relative in missing)
                missing_ones.append(episode)
                continue
            written = still_written(folder.path, episode, now)
            if written is not None:
                relative, quiet_in = written
                self._wait(key, folder.name, f"episode {index}: {relative} is being written")
                awaited.add(folder.path / relative)
                self._scan_by(self.clock() + quiet_in)
                continue
            self._shown.pop(key, None)
            ready.append(index)
        if awaited != self._awaited:
            self._awaited = frozenset(awaited)
            self._refresh_watches()
            # A file created between the check and the new watch is not heard: look once more.
            if any(not lerobot_folder.missing_files(folder.path, episode) for episode in missing_ones):
                self._schedule_scan(0.0)
        return ready

    # -- sending --------------------------------------------------------

    def _submit(
        self,
        folder: LeRobotFolder,
        snapshot: MetaSnapshot,
        batch: list[lerobot_folder.Episode],
        signatures: dict[int, str],
    ) -> None:
        """Send one batch: its files (unless Pixano reads the folder), then its import."""
        mode = self._import_mode()
        if mode is None:
            self._schedule_scan(0.0)
            return
        episodes = [episode.index for episode in batch]
        where = f"{folder.name} episodes {_indexes(episodes)}"
        try:
            prepared = self.transport.prepare(folder.path, snapshot, batch)
        except pixano_http.PixanoUnreachableError:
            raise
        except (FilesChangedError, pixano_http.PixanoError, OSError) as error:
            current = {episode.index: lerobot_folder.files_signature(folder.path, episode.files) for episode in batch}
            self._failed(folder.name, episodes, current, f"error sending {where}: {error}")
            return
        if prepared.upload_id:
            self._say(
                f"uploaded {where}: {prepared.files} file(s), {prepared.size / BYTES_PER_MEGABYTE:.1f} MB in "
                f"{prepared.seconds:.1f} s"
            )
        request = pixano_http.build_import_request(
            prepared.source, self.dataset, mode=mode, namespace=folder.name, episodes=episodes
        )
        generation = self.events.generation
        try:
            job = self.client.start_import(request)
        except pixano_http.PixanoUnreachableError:
            self.transport.discard(prepared)
            raise
        except pixano_http.PixanoRequestError as error:
            self.transport.discard(prepared)
            self._failed(folder.name, episodes, signatures, f"error importing {where}: {error}")
            return
        self._reachable()
        self.journal.in_flight = InFlight(
            job_id=str(job["job_id"]),
            folder=folder.name,
            episodes=episodes,
            mode=mode,
            submitted_at=time.time(),
            files={index: signatures[index] for index in episodes},
            lengths={episode.index: episode.length for episode in batch},
        )
        self.journal.save()
        self._prepared = prepared
        self._listed_at = snapshot.listed_at
        self._checked_generation = generation
        verb = "creating" if mode == CREATE_MODE else "adding to"
        self._say(f"importing {where}: {verb} '{self.dataset}' (job {job['job_id']})")

    def _import_mode(self) -> str | None:
        """Add when the dataset exists, create when it does not; None when the journal was taken back first."""
        if self.journal.force_add:
            return ADD_MODE
        found, taken_back = self._check_dataset()
        if taken_back:
            return None
        return ADD_MODE if found is not None else CREATE_MODE

    def _check_dataset_once(self) -> None:
        """At the first contact, take the journal back if the dataset went away while the notifier was stopped."""
        if self.journal.has_imported() and not self.journal.force_add:
            self._check_dataset()
        self._dataset_checked = True

    def _check_dataset(self) -> tuple[dict[str, Any] | None, bool]:
        """Find the Pixano dataset; take the journal back when its imports went into another one.

        The episodes the journal holds as imported went into the dataset it last imported into. When that
        dataset is gone, or was deleted and created anew under its name, they are made pending again.

        Returns:
            The dataset as ``GET /datasets`` lists it (None when there is none), and whether the journal's
            imported episodes were made pending again.
        """
        found = self.client.find_dataset(self.dataset)
        found_id = str(found.get("id") or "") if found is not None else ""
        replaced = bool(found_id and self.journal.dataset_id and found_id != self.journal.dataset_id)
        if (found is not None and not replaced) or not self.journal.has_imported():
            return found, False
        count = self.journal.forget_imported()
        if replaced:
            self._say(
                f"replaced '{self.dataset}' was created anew (id {found_id}, was {self.journal.dataset_id}): the "
                f"{count} episode(s) imported into the old one are sent again"
            )
        else:
            self._say(
                f"missing '{self.dataset}' is not in Pixano any more: the {count} episode(s) imported into it are "
                "sent again"
            )
        self.journal.dataset_id = found_id
        self.journal.save()
        self._seen.clear()
        return found, True

    # -- the end of an import -------------------------------------------

    def _settle_in_flight(self) -> None:
        """Read the job in flight once its end was heard, or once the stream reconnected since it was read.

        Pixano subscribes the stream before its first line, and the job is read after that line: an end that
        comes after the read is heard on the stream, one that came before it is in the read.
        """
        flight = self.journal.in_flight
        assert flight is not None
        heard = self.events.ended(flight.job_id) is not None
        generation = self.events.generation
        reconnected = self.events.connected and generation != self._checked_generation
        retry_due = self._job_read_at is not None and self.clock() >= self._job_read_at
        if not (heard or reconnected or retry_due):
            return
        self._job_read_at = None
        try:
            job = self.client.get_job(flight.job_id)
        except pixano_http.PixanoUnreachableError as error:
            self._unreachable(error, retry_job_read=True)
            return
        except pixano_http.PixanoRequestError as error:
            if error.status != pixano_http.HTTP_NOT_FOUND:
                self._error(str(error))
                self._job_read_at = self.clock() + self._pixano_backoff.pause()
                return
            self._say(f"error job {flight.job_id} is unknown to Pixano; its episodes are sent again")
            self.journal.in_flight = None
            self.journal.save()
            self._discard_prepared()
            self._schedule_scan(0.0)
            return
        self._reachable()
        self._checked_generation = generation
        if job.get("status") not in pixano_http.FINISHED_JOB_STATES:
            return
        self._record_outcome(job)

    def _record_outcome(self, job: dict[str, Any]) -> None:
        """Record a finished job in the journal, say what became of its episodes, and plan what comes next."""
        flight = self.journal.in_flight
        assert flight is not None
        outcome = job_outcome(job, flight.mode)
        if outcome is JobOutcome.ADD_MISSING and self._dataset_is_listed():
            # The engine found no folder for the name, yet a dataset of that name is listed: creating it would
            # not help, so this counts as a failure.
            outcome = JobOutcome.FAILED
        status = str(job.get("status"))
        error_type = pixano_http.job_error_type(job)
        message = one_line(pixano_http.job_error_message(job))
        self.journal.in_flight = None
        self.journal.last_job = {
            "job_id": flight.job_id,
            "folder": flight.folder,
            "episodes": flight.episodes,
            "mode": flight.mode,
            "status": status,
            "records": pixano_http.job_record_count(job),
            "error": message,
            "finished_at": time.time(),
        }
        where = f"{flight.folder} episodes {_indexes(flight.episodes)}"
        if outcome is not JobOutcome.BUSY:
            self._busy_backoff.reset()
        if outcome is JobOutcome.IMPORTED:
            self.journal.mark_imported(flight.folder, flight.episodes, flight.files, flight.lengths)
            self.journal.dataset_id = str(job.get("dataset") or self.journal.dataset_id)
            self.journal.save()
            self._prepared = None
            self._folder_retry_at.pop(flight.folder, None)
            self._report_imported(flight, job, where)
            # More may be waiting: a long catch-up, another session folder, an episode listed meanwhile (that one
            # keeps its quiet period).
            self._schedule_scan(0.0)
            return
        self._discard_prepared()
        if outcome is JobOutcome.BUSY:
            pause = self._busy_backoff.pause()
            self._say(f"busy '{self.dataset}' is being modified; {where} sent again in {pause:g} s")
            self._schedule_scan(pause)
        elif outcome is JobOutcome.INTERRUPTED:
            self._say(f"interrupted {where} (Pixano restarted); sent again")
            self._schedule_scan(0.0)
        elif outcome is JobOutcome.CREATE_CONFLICT:
            self.journal.force_add = True
            self._say(f"exists '{self.dataset}' was there already; {where} added to it")
            self._schedule_scan(0.0)
        elif outcome is JobOutcome.ADD_MISSING:
            self.journal.force_add = False
            self._say(f"missing '{self.dataset}' is gone; {where} creates it")
            self._schedule_scan(0.0)
        else:
            self._failed(
                flight.folder,
                flight.episodes,
                flight.files,
                f"error importing {where}: {status} {error_type}: {message}",
            )
            return
        self.journal.save()

    def _failed(self, name: str, episodes: list[int], signatures: dict[int, str], line: str) -> None:
        """Count one failure of each episode, give up those that reached MAX_IMPORT_ATTEMPTS, retry the others.

        The folder waits FAILED_IMPORT_RETRY_SECONDS before it sends again; the other folders are read now.
        """
        self.errors += 1
        self._say(line)
        given_up = self.journal.record_failure(name, episodes, signatures)
        self.journal.save()
        if given_up:
            self._say(
                f"giving up {name} episodes {_indexes(given_up)} after {MAX_IMPORT_ATTEMPTS} failures on the same "
                "files; tried again when their files change, or when the notifier restarts with --retry-given-up"
            )
        self._folder_retry_at[name] = self.clock() + FAILED_IMPORT_RETRY_SECONDS
        self._schedule_scan(0.0)

    def _report_imported(self, flight: InFlight, job: dict[str, Any], where: str) -> None:
        """Print an import done: its records, how long it took, and the dataset's size now."""
        now = time.time()
        records = pixano_http.job_record_count(job)
        line = f"imported {where}: {records} record(s) in {max(now - flight.submitted_at, 0.0):.1f} s"
        if self._listed_at:
            line += f", {now - self._listed_at:.1f} s after LeRobot listed it"
        self._listed_at = None
        try:
            dataset = self.client.find_dataset(self.dataset)
        except pixano_http.PixanoError:
            dataset = None
        if dataset is not None:
            line += f"; '{self.dataset}' holds {dataset.get('num_records')} record(s)"
        self._say(line)

    def _dataset_is_listed(self) -> bool:
        try:
            return self.client.find_dataset(self.dataset) is not None
        except pixano_http.PixanoError:
            return False

    def _discard_prepared(self) -> None:
        if self._prepared is not None:
            self.transport.discard(self._prepared)
            self._prepared = None

    # -- Pixano's reachability ------------------------------------------

    def _unreachable(self, error: pixano_http.PixanoError, *, retry_job_read: bool = False) -> None:
        """Keep the episodes pending, and try again after a backoff (or as soon as the stream reconnects)."""
        self._once(
            "unreachable",
            f"unreachable {error} The episodes wait, and go as soon as Pixano answers again.",
        )
        pause = self._pixano_backoff.pause()
        if retry_job_read:
            self._job_read_at = self.clock() + pause
        else:
            self._schedule_scan(pause)

    def _reachable(self) -> None:
        self._pixano_backoff.reset()
        self._shown.pop("unreachable", None)

    def _recover(self, error: Exception) -> None:
        """Report an error nothing else expected, and try again after a backoff: the notifier keeps running.

        The journal is saved after each step, so what was done before the error stays done.
        """
        self.errors += 1
        self._once(
            UNEXPECTED_ERROR_KEY,
            f"error {type(error).__name__}: {error}; trying again, every {RETRY_BACKOFF_MAX_SECONDS:g} s at most",
        )
        pause = self._unexpected_backoff.pause()
        if self.journal.in_flight is not None:
            self._job_read_at = self.clock() + pause
        else:
            self._schedule_scan(pause)

    # -- episodes recorded again, left over, seen -----------------------

    def _take_back_changed(
        self, name: str, signatures: dict[int, str], complete: dict[int, lerobot_folder.Episode]
    ) -> None:
        """Make pending again the episodes whose files changed since they were imported, or given up.

        A folder deleted and recorded again under its name: the new episodes replace the old ones' records.
        An add rewrites the frames of an episode imported again, by frame number, and deletes none: an episode
        recorded again shorter keeps the last frames of the old one, which a warning says.
        """
        state = self.journal.folder(name)
        recorded_again = self.journal.changed(name, signatures, state.imported)
        rewritten = self.journal.changed(name, signatures, state.given_up)
        if not recorded_again and not rewritten:
            return
        if recorded_again:
            self._say(
                f"recorded again {name} episodes {_indexes(recorded_again)}: their files changed since they were "
                f"imported; sending them again, over their records in '{self.dataset}'"
            )
        for index in recorded_again:
            old_length, new_length = state.lengths.get(index, 0), complete[index].length
            if new_length < old_length:
                self._say(
                    f"warning {name} episode {index} was recorded again shorter ({new_length} frames, {old_length} "
                    f"in Pixano): its record keeps the last {old_length - new_length} frames of the old recording; "
                    "give a new recording under this name a new --dataset"
                )
        if rewritten:
            self._say(f"retrying {name} episodes {_indexes(rewritten)}: their files changed since they were given up")
        self.journal.forget(name, recorded_again + rewritten)
        self.journal.save()
        for index in recorded_again + rewritten:
            self._seen.discard((name, index))

    def _report_left_over(self, name: str, complete: dict[int, lerobot_folder.Episode]) -> None:
        """Warn, while it lasts, that a folder no longer lists episodes imported from a folder of its name."""
        key = f"{name}/left over"
        left_over = sorted(self.journal.folder(name).imported - set(complete))
        if not left_over:
            self._shown.pop(key, None)
            return
        self._once(
            key,
            f"warning {name} no longer lists episodes {_indexes(left_over)}, imported from a folder of that name: it "
            f"was recorded again, and these episodes of the earlier recording stay in '{self.dataset}' until the new "
            "recording replaces them (a new --dataset keeps recordings apart)",
        )

    def _report_seen(self, name: str, pending: list[int], complete: dict[int, lerobot_folder.Episode]) -> None:
        for index in pending:
            if (name, index) not in self._seen:
                self._seen.add((name, index))
                episode = complete[index]
                self._say(f"seen {name} episode {index}: {episode.length} frames, task '{'; '.join(episode.tasks)}'")

    # -- messages -------------------------------------------------------

    def _say(self, line: str) -> None:
        """Emit one event, on one line whatever the messages it quotes."""
        self.emit(one_line(line))

    def _once(self, key: str, line: str) -> None:
        """Emit a line once while the same thing (``key``) stays in the same state (``line``)."""
        if self._shown.get(key) != line:
            self._shown[key] = line
            self._say(line)

    def _wait(self, key: str, folder: str, reason: str) -> None:
        self._once(key, f"waiting {folder}: {reason}")

    def _error(self, message: str) -> None:
        self.errors += 1
        self._once("error", f"error {message}")


# ----------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------


class JournalLockedError(Exception):
    """Another notifier holds the journal."""


def journal_path(state_dir: Path, dataset: str) -> Path:
    """The journal of the notifier that pushes into the Pixano dataset ``dataset``."""
    return state_dir / f"{JOURNAL_PREFIX}{JOURNAL_NAME_UNSAFE.sub('_', dataset)}{JOURNAL_SUFFIX}"


def lock_journal(journal_file: Path) -> IO[str]:
    """Take the journal for this process; the lock lasts as long as the returned file stays open.

    Raises:
        JournalLockedError: Another notifier runs with the same state directory and dataset.
    """
    journal_file.parent.mkdir(parents=True, exist_ok=True)
    handle = open(journal_file.with_name(journal_file.name + LOCK_SUFFIX), "a", encoding="utf-8")  # noqa: SIM115
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise JournalLockedError(
            f"another notifier uses {journal_file} (same --state-dir and --dataset): stop it first"
        ) from None
    return handle


def check_setup(root: Path, client: pixano_http.PixanoClient, state_dir: Path) -> int:
    """Check, before a demo, what the notifier needs on this machine; print one line per check.

    The file events (a real write, heard or not), the recording folder, Pixano's answer at the URL (through
    the SSH tunnel), and its import event stream.

    Returns:
        0 when every check passed, FAILED_CHECK_EXIT_CODE otherwise.
    """
    failures = 0

    def report(passed: bool, line: str) -> None:
        nonlocal failures
        failures += 0 if passed else 1
        log(f"{'ok' if passed else 'FAILED'} {line}")

    try:
        with fs_events.open_file_watcher() as watcher:
            state_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=state_dir) as scratch:
                watcher.watch([Path(scratch)])
                (Path(scratch) / CHECK_FILE_NAME).write_text("check\n", encoding="utf-8")
                heard = bool(watcher.wait(timeout=CHECK_EVENT_WAIT_SECONDS))
            report(heard, f"file events: {watcher.backend} {'heard' if heard else 'did not hear'} a file written")
    except (fs_events.FileEventsUnavailableError, OSError) as error:
        report(False, f"file events: {error}")

    try:
        folders: list[Path] | None = lerobot_folder.find_datasets(root)
    except OSError as error:
        folders = None
        report(False, f"folder {root}: {error}")
    if folders:
        for folder in folders:
            try:
                info = lerobot_folder.read_info(folder)
                listing = lerobot_folder.list_complete_episodes(folder, info)
                report(
                    True,
                    f"folder {folder}: LeRobot {lerobot_folder.codebase_version(info)}, "
                    f"{len(listing.episodes)} complete episode(s)",
                )
            except (lerobot_folder.LeRobotFolderError, OSError) as error:
                report(False, f"folder {folder}: {error}")
            except ImportError as error:
                report(False, f"folder {folder}: {error}; {PYARROW_NEEDED}")
    elif folders is not None:
        # Not a failure: the recording may start after the notifier.
        log(f"ok folder {root}: no LeRobot folder yet (the notifier waits for one)")

    try:
        datasets = client.list_datasets()
        report(True, f"Pixano answers at {client.base_url} ({len(datasets)} dataset(s))")
    except pixano_http.PixanoError as error:
        report(False, f"Pixano at {client.base_url}: {error}")

    connected = threading.Event()
    listener = ImportEventListener(client.base_url, connected.set, emit=lambda line: None)
    listener.start()
    heard_stream = connected.wait(CHECK_EVENT_WAIT_SECONDS)
    listener.stop(timeout=CHECK_EVENT_WAIT_SECONDS)
    report(heard_stream, f"import events at {listener.url}: {'streaming' if heard_stream else 'no stream'}")
    return FAILED_CHECK_EXIT_CODE if failures else 0


def _stop_on_terminate(signum: int, frame: FrameType | None) -> None:
    """SIGTERM (kill, docker stop) stops the notifier as Ctrl-C does."""
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument(
        "--watch",
        type=Path,
        required=True,
        help="The recording: one LeRobot folder, or a parent folder of session folders (it may not exist yet).",
    )
    parser.add_argument("--dataset", required=True, help="The Pixano dataset, created by the first import if missing.")
    parser.add_argument(
        "--pixano",
        default=DEFAULT_PIXANO_URL,
        help=f"The Pixano URL (default {DEFAULT_PIXANO_URL}, the end of the SSH reverse tunnel).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(DEFAULT_STATE_DIR),
        help=f"The journal's folder (default {DEFAULT_STATE_DIR}).",
    )
    parser.add_argument(
        "--transport",
        choices=(UPLOAD_TRANSPORT, PATH_TRANSPORT),
        default=UPLOAD_TRANSPORT,
        help="upload: send the files over HTTP (default); path: Pixano reads the folder itself (same machine, NFS).",
    )
    parser.add_argument(
        "--server-path",
        help="With --transport path: the watched folder's path as Pixano sees it (default: the same path).",
    )
    parser.add_argument(
        "--retry-given-up",
        action="store_true",
        help=f"Send again the episodes given up after {MAX_IMPORT_ATTEMPTS} failed imports of the same files.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check the file events, the folder, Pixano and its import events, then stop (exit 1 on a failure).",
    )
    arguments = parser.parse_args(argv)
    if arguments.server_path and arguments.transport != PATH_TRANSPORT:
        parser.error("--server-path goes with --transport path")
    if not arguments.dataset.strip():
        parser.error("--dataset is empty")

    # The notifier talks to Pixano only, at the end of the tunnel: a proxy set in this shell must not carry it.
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    root = arguments.watch.expanduser().absolute()
    state_dir = arguments.state_dir.expanduser()
    client = pixano_http.PixanoClient(arguments.pixano)
    if arguments.check:
        return check_setup(root, client, state_dir)

    journal_file = journal_path(state_dir, arguments.dataset)
    try:
        lock = lock_journal(journal_file)
    except (JournalLockedError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    try:
        watcher = fs_events.open_file_watcher()
    except fs_events.FileEventsUnavailableError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    with lock, watcher:
        journal = Journal(journal_file, arguments.dataset, str(root))
        if arguments.retry_given_up:
            for folder, episodes in journal.retry_given_up().items():
                log(f"retrying {folder} episodes {_indexes(episodes)}")
            journal.save()
        transport: Transport = (
            PathTransport(root, arguments.server_path)
            if arguments.transport == PATH_TRANSPORT
            else UploadTransport(client)
        )
        events = ImportEventListener(client.base_url, watcher.wake)
        notifier = Notifier(root, client, arguments.dataset, journal, transport, watcher, events)
        signal.signal(signal.SIGTERM, _stop_on_terminate)
        try:
            notifier.run()
        except KeyboardInterrupt:
            log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
