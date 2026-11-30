# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

r"""Watch a LeRobot recording on an acquisition machine and import each episode into Pixano once complete.

The v1 watcher runs on the machine that runs Pixano. It PULLS the recording with rsync (over SSH for
``user@host:/path``, without for a local path), into a mirror folder that Pixano reads, then imports the new
complete episodes through Pixano's HTTP API, in add mode. The acquisition software sends no end-of-recording
signal: an episode is complete once LeRobot lists it in its metadata (see ``lerobot_folder``).

Each cycle, every ``--interval`` seconds:

1. rsync meta/ of each LeRobot folder (the source itself, or each of its session subfolders), deletions
   included, so that the copy's episode list is always the recording's own;
2. read the complete episodes from the COPIED meta (LeRobot lists an episode once its files are written);
3. rsync data/ and videos/ of the folders that have episodes to import, or whose meta/ changed;
4. import, in one add import per LeRobot folder, the complete episodes not imported yet: source = the
   folder's mirror, ``options.episodes`` = their indexes, ``ids.namespace`` = the LeRobot folder's name (so
   record ids match an import made by hand). A dataset that does not exist yet is created by a create
   import of these episodes;
5. wait for the job. A busy dataset (DatasetBusyError) or an interrupted job is retried next cycle; another
   error is printed, and the episodes are retried alone (see "Failures" below).

An episode is known by its folder's name and its index, as Pixano's record ids are, and by the signature of
its files (`lerobot_folder.files_signature`). An imported episode whose files changed since was recorded
again: its folder was deleted and recorded anew under the same name. It is imported again, over its record;
an add deletes no frame, so an episode recorded again shorter keeps the old one's last frames, and a warning
says so.

Failures: a failed import counts one failure for each of its episodes, but only while their files stay the
same; a file still being written (LeRobot encoding its videos in batches) starts the count again. After
MAX_IMPORT_ATTEMPTS failures on the same files an episode is given up, until its files change or the watcher
restarts with ``--retry-given-up``.

A journal in the mirror (``.pixano-watch-<dataset>.json``) keeps, per folder, the episodes imported with the
signature of their files, the failures, and the job in flight, so a restart never imports twice and resumes
what was pending. When the Pixano dataset is gone, or was created anew under its name, the episodes the
journal holds are imported again. Each event prints one line; ``--once`` runs one cycle and exits with 1 when
it printed an error.

Run it with the repository's environment (pyarrow is needed for LeRobot v3 folders)::

    uv run python demo/acquisition/watch_rsync.py --source user@robot:/data/recordings/session_01 \
        --mirror ~/pixano-mirror --pixano http://127.0.0.1:7492 --dataset robot_demo
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import lerobot_folder
import pixano_http


DEFAULT_INTERVAL_SECONDS = 3.0
DEFAULT_RSYNC = "rsync"
SSH_CONNECT_TIMEOUT_SECONDS = 10
# BatchMode: a missing SSH key fails at once instead of waiting for a password nobody types.
DEFAULT_RSH = f"ssh -o BatchMode=yes -o ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}"
RSYNC_IO_TIMEOUT_SECONDS = 60
MAX_EPISODES_PER_IMPORT = 20
MAX_IMPORT_ATTEMPTS = 3
JOURNAL_VERSION = 2
JOURNAL_PREFIX = ".pixano-watch-"
JOURNAL_SUFFIX = ".json"
JOURNAL_JSON_INDENT = 2
BYTES_PER_MEGABYTE = 1024 * 1024
ERROR_EXCERPT_CHARS = 300
# What joins the lines of a message quoted in an event line (rsync and ffprobe write several).
LINE_SEPARATOR = " | "
CREATE_MODE = "create"
ADD_MODE = "add"
FAILED_ONCE_EXIT_CODE = 1

# rsync filters of the two phases. The meta phase takes meta/ of the source when it is one LeRobot dataset,
# and meta/ of each subfolder when it is a parent of sessions; the episode phase takes data/ and videos/ of
# one dataset. Everything else (LeRobot's temporary images/, encoder folders) stays on the machine.
META_FILTERS = (
    f"--include=/{lerobot_folder.META_DIR}/***",
    "--include=/*/",
    f"--include=/*/{lerobot_folder.META_DIR}/***",
    "--exclude=*",
)
EPISODE_FILTERS = (
    f"--include=/{lerobot_folder.DATA_DIR}/***",
    f"--include=/{lerobot_folder.VIDEOS_DIR}/***",
    "--exclude=*",
)
# The archive options of the portable subset (rsync 3, and macOS's openrsync): recurse, keep times, and
# leave out the folders the filters emptied.
RSYNC_OPTIONS = ("-a", "-m", f"--timeout={RSYNC_IO_TIMEOUT_SECONDS}")
# The meta phase also deletes what the recording no longer has, so that the episode list of a folder
# deleted and recorded again under the same name cannot survive in the copy. The deletion stays inside
# meta/: rsync never deletes the files its filters exclude (data/, videos/). The episode phase deletes
# nothing.
META_DELETE_OPTION = "--delete"

# How the engine words the two refusals the watcher recovers from by switching the import mode, matched
# with the error type (src/pixano/datasets/io/engine.py): another error that happens to say "does not
# exist" (a LanceDB fragment, a file) is an ordinary failure.
SPEC_ERROR_TYPE = "SpecValidationError"
CREATE_CONFLICT_MARKER = "already exists at"
ADD_MISSING_MARKER = "does not exist; use mode 'create'"
REMOTE_SOURCE = re.compile(r"^(?P<host>[^/:]+):(?P<path>.*)$")
JOURNAL_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")
RSYNC_PROCESS_ID = re.compile(r"\brsync\(\d+\)")


class RsyncError(Exception):
    """An rsync run failed."""


class JobOutcome(Enum):
    """What became of an import job, as the watcher acts on it."""

    IMPORTED = "imported"
    # The dataset was locked by another write: resubmit, without counting a failure.
    BUSY = "busy"
    # Pixano restarted during the import: resubmit, without counting a failure.
    INTERRUPTED = "interrupted"
    # A create found the dataset there already: add to it.
    CREATE_CONFLICT = "create_conflict"
    # An add found no dataset: create it.
    ADD_MISSING = "add_missing"
    # Anything else: one failure for each of its episodes.
    FAILED = "failed"


def job_outcome(job: dict[str, Any], mode: str) -> JobOutcome:
    """Classify a finished import job.

    Args:
        job: The job, as ``GET /io/jobs/{job_id}`` gives it.
        mode: The mode it was submitted with ("create" or "add").

    Returns:
        What the watcher does about it.
    """
    status = str(job.get("status"))
    if status == pixano_http.DONE:
        return JobOutcome.IMPORTED
    error_type = pixano_http.job_error_type(job)
    message = pixano_http.job_error_message(job)
    if error_type == pixano_http.DATASET_BUSY_ERROR:
        return JobOutcome.BUSY
    if status == pixano_http.INTERRUPTED:
        return JobOutcome.INTERRUPTED
    if error_type == SPEC_ERROR_TYPE and mode == CREATE_MODE and CREATE_CONFLICT_MARKER in message:
        return JobOutcome.CREATE_CONFLICT
    if error_type == SPEC_ERROR_TYPE and mode == ADD_MODE and ADD_MISSING_MARKER in message:
        return JobOutcome.ADD_MISSING
    return JobOutcome.FAILED


def one_line(message: str) -> str:
    """A message on one line: its lines joined, since an event is one line."""
    return LINE_SEPARATOR.join(line.strip() for line in message.splitlines() if line.strip())


def log(message: str) -> None:
    """Print one timestamped line."""
    print(f"{datetime.now().isoformat(sep=' ', timespec='seconds')} {message}", flush=True)


# ----------------------------------------------------------------------
# rsync
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    """Where the recording is: a folder on the acquisition machine (``host:path``) or a local folder.

    Attributes:
        host: ``user@host`` for a remote folder, empty for a local one.
        path: The folder's path, on that host.
    """

    host: str
    path: str

    @classmethod
    def parse(cls, location: str) -> Source:
        """Read ``user@host:/path`` (rsync over SSH) or a local path (a colon before any slash means remote).

        Raises:
            ValueError: The location names no folder.
        """
        match = REMOTE_SOURCE.match(location)
        if match and match.group("host"):
            path = match.group("path").rstrip("/") or "."
            source = cls(host=match.group("host"), path=path)
        else:
            source = cls(host="", path=str(Path(location).expanduser().resolve()))
        if not source.name:
            raise ValueError(f"'{location}' names no folder: give the recording folder itself.")
        return source

    @property
    def is_remote(self) -> bool:
        """Whether rsync reaches it over SSH."""
        return bool(self.host)

    @property
    def name(self) -> str:
        """The folder's name: the mirror's folder, and the LeRobot dataset's name when it is one."""
        return posixpath.basename(self.path.rstrip("/")) if self.path not in (".", "~") else ""

    def child(self, relative: str) -> Source:
        """A folder inside this one."""
        return Source(host=self.host, path=posixpath.join(self.path, relative))

    def rsync_argument(self) -> str:
        """The folder as an rsync source: its content (trailing slash), prefixed by the host when remote."""
        folder = f"{self.path.rstrip('/')}/"
        return f"{self.host}:{folder}" if self.is_remote else folder

    def __str__(self) -> str:
        """As the user wrote it."""
        return f"{self.host}:{self.path}" if self.is_remote else self.path


class Rsync:
    """Runs the two rsync phases of a cycle."""

    def __init__(self, binary: str = DEFAULT_RSYNC, rsh: str = DEFAULT_RSH):
        """Use ``binary`` (rsync, or macOS's openrsync) and, for remote sources, ``rsh`` as the SSH command."""
        self.binary = binary
        self.rsh = rsh

    def command(
        self, source: Source, destination: Path, filters: tuple[str, ...], *, delete: bool = False
    ) -> list[str]:
        """The command copying the content of ``source`` into ``destination`` through ``filters``.

        With ``delete``, what the source no longer has is deleted from ``destination``, among the files the
        filters take.
        """
        command = [self.binary, *RSYNC_OPTIONS]
        if delete:
            command.append(META_DELETE_OPTION)
        if source.is_remote:
            command += ["-e", self.rsh]
        return [*command, *filters, source.rsync_argument(), f"{destination}/"]

    def meta_command(self, source: Source, destination: Path) -> list[str]:
        """The meta phase: meta/ of the dataset, or of each session subfolder, copied exactly."""
        return self.command(source, destination, META_FILTERS, delete=True)

    def episode_files_command(self, source: Source, destination: Path) -> list[str]:
        """The episode phase: data/ and videos/ of one dataset, nothing deleted."""
        return self.command(source, destination, EPISODE_FILTERS)

    def sync_meta(self, source: Source, destination: Path) -> None:
        """Copy meta/ of the source dataset, or of each of its session subfolders."""
        self._run(self.meta_command(source, destination), f"meta/ of {source}")

    def sync_episode_files(self, source: Source, destination: Path) -> None:
        """Copy data/ and videos/ of one dataset."""
        self._run(self.episode_files_command(source, destination), f"data/ and videos/ of {source}")

    @staticmethod
    def _run(command: list[str], what: str) -> None:
        Path(command[-1]).mkdir(parents=True, exist_ok=True)
        try:
            completed = subprocess.run(command, capture_output=True, text=True, check=False)
        except OSError as error:
            raise RsyncError(f"cannot run {command[0]}: {error}") from None
        if completed.returncode != 0:
            # openrsync names its process ("rsync(4213): error: ..."): without it, a repeated error reads the same.
            output = RSYNC_PROCESS_ID.sub("rsync", (completed.stderr or completed.stdout).strip())
            raise RsyncError(
                f"copying {what} failed (rsync exit {completed.returncode}): {output[:ERROR_EXCERPT_CHARS]}"
            )


# ----------------------------------------------------------------------
# Journal
# ----------------------------------------------------------------------


@dataclass
class FolderState:
    """What the watcher did with the episodes of one LeRobot folder.

    Attributes:
        imported: The episodes imported into the Pixano dataset.
        failures: The failed import attempts of each episode not imported yet, on the same files.
        given_up: The episodes left aside after MAX_IMPORT_ATTEMPTS failures on the same files.
        files: The signature of each episode's files (`lerobot_folder.files_signature`) when it was
            imported, or when its last import failed.
        lengths: The frame count of each imported episode, as its record in Pixano has it.
    """

    imported: set[int] = field(default_factory=set)
    failures: dict[int, int] = field(default_factory=dict)
    given_up: set[int] = field(default_factory=set)
    files: dict[int, str] = field(default_factory=dict)
    lengths: dict[int, int] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        """As the journal stores it."""
        return {
            "imported": sorted(self.imported),
            "failures": {str(index): count for index, count in sorted(self.failures.items())},
            "given_up": sorted(self.given_up),
            "files": {str(index): signature for index, signature in sorted(self.files.items())},
            "lengths": {str(index): length for index, length in sorted(self.lengths.items())},
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> FolderState:
        """Read it back (a journal of version 1 has no signatures nor lengths)."""
        return cls(
            imported={int(index) for index in payload.get("imported", [])},
            failures={int(index): int(count) for index, count in (payload.get("failures") or {}).items()},
            given_up={int(index) for index in payload.get("given_up", [])},
            files={int(index): str(signature) for index, signature in (payload.get("files") or {}).items()},
            lengths={int(index): int(length) for index, length in (payload.get("lengths") or {}).items()},
        )


@dataclass
class InFlight:
    """An import submitted and not seen finished yet.

    Attributes:
        job_id: Its job.
        folder: The LeRobot folder it imports from.
        episodes: The episodes it imports.
        mode: "create" or "add".
        submitted_at: When it was submitted (unix seconds).
        files: The signature of each episode's files when it was submitted.
        lengths: The frame count of each episode.
    """

    job_id: str
    folder: str
    episodes: list[int]
    mode: str
    submitted_at: float
    files: dict[int, str] = field(default_factory=dict)
    lengths: dict[int, int] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        """As the journal stores it."""
        return {
            "job_id": self.job_id,
            "folder": self.folder,
            "episodes": list(self.episodes),
            "mode": self.mode,
            "submitted_at": self.submitted_at,
            "files": {str(index): signature for index, signature in sorted(self.files.items())},
            "lengths": {str(index): length for index, length in sorted(self.lengths.items())},
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> InFlight:
        """Read it back."""
        return cls(
            job_id=str(payload["job_id"]),
            folder=str(payload["folder"]),
            episodes=[int(index) for index in payload.get("episodes", [])],
            mode=str(payload.get("mode", ADD_MODE)),
            submitted_at=float(payload.get("submitted_at", 0.0)),
            files={int(index): str(signature) for index, signature in (payload.get("files") or {}).items()},
            lengths={int(index): int(length) for index, length in (payload.get("lengths") or {}).items()},
        )


class Journal:
    """The watcher's memory, one JSON file in the mirror, rewritten whole after each change.

    It records, per LeRobot folder, the episodes imported, the failed attempts, the episodes given up and
    the signatures of their files; the import in flight; the last job's outcome; and the id of the Pixano
    dataset the episodes went into. Deleting the file makes the watcher import everything again (into a
    dataset that already holds the records, an add only rewrites them).
    """

    def __init__(self, path: Path, dataset: str, source: str):
        """Open the journal at ``path`` for the Pixano dataset ``dataset``, creating it if missing."""
        self.path = Path(path)
        self.dataset = dataset
        self.source = source
        self.folders: dict[str, FolderState] = {}
        self.in_flight: InFlight | None = None
        self.last_job: dict[str, Any] = {}
        self.force_add = False
        self.dataset_id = ""
        if self.path.is_file():
            self._load()

    @staticmethod
    def path_for(mirror: Path, dataset: str) -> Path:
        """The journal of a Pixano dataset in a mirror folder."""
        return Path(mirror) / f"{JOURNAL_PREFIX}{JOURNAL_NAME_UNSAFE.sub('_', dataset)}{JOURNAL_SUFFIX}"

    def folder(self, name: str) -> FolderState:
        """The state of one LeRobot folder."""
        return self.folders.setdefault(name, FolderState())

    def pending(self, name: str, complete: list[int]) -> list[int]:
        """The complete episodes of a folder that are neither imported nor given up, by index."""
        state = self.folder(name)
        return sorted(set(complete) - state.imported - state.given_up)

    def changed(self, name: str, signatures: dict[int, str], episodes: set[int]) -> list[int]:
        """Those of ``episodes`` whose files have another signature now than the one the journal keeps.

        An episode without a kept signature (a journal of version 1) is never reported.
        """
        state = self.folder(name)
        return sorted(
            index
            for index in episodes
            if index in signatures and index in state.files and state.files[index] != signatures[index]
        )

    def forget(self, name: str, episodes: list[int]) -> None:
        """Make episodes pending again, as if the watcher had never tried them."""
        state = self.folder(name)
        for index in episodes:
            state.imported.discard(index)
            state.given_up.discard(index)
            state.failures.pop(index, None)
            state.files.pop(index, None)
            state.lengths.pop(index, None)

    def has_imported(self) -> bool:
        """Whether some episode of some folder is recorded as imported."""
        return any(state.imported for state in self.folders.values())

    def forget_imported(self) -> int:
        """Make every imported episode pending again (their dataset is gone); return how many there were."""
        count = 0
        for name, state in self.folders.items():
            count += len(state.imported)
            self.forget(name, sorted(state.imported))
        return count

    def retry_given_up(self) -> dict[str, list[int]]:
        """Put the episodes given up back to pending, failures forgotten; return them by folder."""
        retried = {name: sorted(state.given_up) for name, state in self.folders.items() if state.given_up}
        for name, episodes in retried.items():
            self.forget(name, episodes)
        for state in self.folders.values():
            state.failures.clear()
        return retried

    def mark_imported(
        self,
        name: str,
        episodes: list[int],
        signatures: dict[int, str] | None = None,
        lengths: dict[int, int] | None = None,
    ) -> None:
        """Record episodes as imported, with the signatures of the files they came from and their lengths."""
        state = self.folder(name)
        state.imported.update(episodes)
        for index in episodes:
            state.failures.pop(index, None)
            if signatures and index in signatures:
                state.files[index] = signatures[index]
            else:
                state.files.pop(index, None)
            if lengths and index in lengths:
                state.lengths[index] = lengths[index]
            else:
                state.lengths.pop(index, None)

    def record_failure(self, name: str, episodes: list[int], signatures: dict[int, str] | None = None) -> list[int]:
        """Count one failed attempt for each episode; return those that reached MAX_IMPORT_ATTEMPTS.

        The count starts again at one when an episode's files changed since its last failed attempt: they
        were still being written, and the earlier failure says nothing about them now. Without a signature,
        every failure counts.
        """
        state = self.folder(name)
        given_up = []
        for index in episodes:
            signature = (signatures or {}).get(index)
            same_files = signature is None or state.files.get(index) == signature
            state.failures[index] = state.failures.get(index, 0) + 1 if same_files else 1
            if signature is not None:
                state.files[index] = signature
            if state.failures[index] >= MAX_IMPORT_ATTEMPTS:
                state.failures.pop(index)
                state.given_up.add(index)
                given_up.append(index)
        return given_up

    def save(self) -> None:
        """Write the journal atomically (a temporary file, then a rename)."""
        payload = {
            "version": JOURNAL_VERSION,
            "pixano_dataset": self.dataset,
            "pixano_dataset_id": self.dataset_id,
            "source": self.source,
            "force_add": self.force_add,
            "folders": {name: state.to_json() for name, state in sorted(self.folders.items())},
            "in_flight": self.in_flight.to_json() if self.in_flight else None,
            "last_job": self.last_job,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=JOURNAL_JSON_INDENT)
        os.replace(temporary, self.path)

    def _load(self) -> None:
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.folders = {name: FolderState.from_json(state) for name, state in (payload.get("folders") or {}).items()}
        self.in_flight = InFlight.from_json(payload["in_flight"]) if payload.get("in_flight") else None
        self.last_job = dict(payload.get("last_job") or {})
        self.force_add = bool(payload.get("force_add", False))
        self.dataset_id = str(payload.get("pixano_dataset_id") or "")


# ----------------------------------------------------------------------
# The watcher
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class MirroredDataset:
    """One LeRobot dataset: its folder on the acquisition machine and its copy in the mirror.

    Attributes:
        name: The LeRobot folder's name: the records' id namespace, and the journal's key.
        source: Its folder on the acquisition machine.
        mirror: Its copy, the folder Pixano imports from.
    """

    name: str
    source: Source
    mirror: Path


class Watcher:
    """Pulls a LeRobot recording into a mirror and imports its complete episodes into a Pixano dataset.

    Attributes:
        cycle_errors: How many errors the last cycle met (printed or not, since a repeated error prints
            once).
    """

    def __init__(
        self,
        source: Source,
        mirror: Path,
        client: pixano_http.PixanoClient,
        dataset: str,
        *,
        rsync: Rsync | None = None,
        job_wait_seconds: float = pixano_http.DEFAULT_JOB_WAIT_SECONDS,
        emit: Callable[[str], None] = log,
    ):
        """Bind the watcher; nothing runs until `run_cycle` or `run_forever`.

        Args:
            source: The recording: one LeRobot dataset folder, or a parent folder of sessions.
            mirror: The local folder the recording is copied into; the source lands in ``mirror/<name>``.
            client: The Pixano server.
            dataset: The Pixano dataset the episodes go into, created at the first import if missing.
            rsync: How to copy; the default runs ``rsync``.
            job_wait_seconds: How long to wait for one import job.
            emit: Where event lines go.
        """
        self.source = source
        self.mirror = Path(mirror).expanduser().resolve()
        self.mirror_root = self.mirror / source.name
        self.client = client
        self.dataset = dataset
        self.rsync = rsync or Rsync()
        self.job_wait_seconds = job_wait_seconds
        self.emit = emit
        self.journal = Journal(Journal.path_for(self.mirror, dataset), dataset, str(source))
        self.cycle_errors = 0
        self._seen: set[tuple[str, int]] = set()
        self._copied: set[tuple[str, int]] = set()
        self._shown: dict[str, str] = {}
        # The signature of each folder's copied meta/ when its episodes' files were last compared.
        self._meta_compared: dict[str, str] = {}
        self._dataset_checked = False
        self._last_error = ""

    # -- the loop -------------------------------------------------------

    def run_forever(self, interval_seconds: float) -> None:
        """Run cycles every ``interval_seconds`` until interrupted (Ctrl-C)."""
        self._say(
            f"watching {self.source} into {self.mirror_root}, importing into '{self.dataset}' at "
            f"{self.client.base_url} every {interval_seconds:g} s (journal {self.journal.path})"
        )
        while True:
            started = time.monotonic()
            self.run_cycle()
            time.sleep(max(interval_seconds - (time.monotonic() - started), 0.0))

    def run_cycle(self) -> int:
        """One cycle: settle the job in flight, copy, import. Returns the episodes imported.

        Errors are printed, never raised: the next cycle tries again. ``cycle_errors`` counts them.
        """
        imported = 0
        self.cycle_errors = 0
        try:
            if not self._settle_in_flight():
                return imported
            if not self._dataset_checked:
                # The dataset may have been deleted, or created anew, while the watcher was stopped.
                if self.journal.has_imported() and not self.journal.force_add:
                    self._check_dataset()
                self._dataset_checked = True
            self.rsync.sync_meta(self.source, self.mirror_root)
            for dataset in self._datasets():
                imported += self._import_folder(dataset)
            self._last_error = ""
        except (RsyncError, pixano_http.PixanoError, lerobot_folder.LeRobotFolderError, OSError) as error:
            self._error(str(error))
        return imported

    # -- steps ----------------------------------------------------------

    def _datasets(self) -> list[MirroredDataset]:
        """The LeRobot datasets of the mirror: its root, or each session subfolder."""
        if lerobot_folder.is_lerobot_dataset(self.mirror_root):
            return [MirroredDataset(name=self.source.name, source=self.source, mirror=self.mirror_root)]
        return [
            MirroredDataset(name=folder.name, source=self.source.child(folder.name), mirror=folder)
            for folder in lerobot_folder.find_datasets(self.mirror_root)
        ]

    def _import_folder(self, dataset: MirroredDataset) -> int:
        """Import one folder's new episodes; a folder that cannot be read or copied does not stop the others.

        Pixano's own errors still end the cycle: every folder would meet them.
        """
        error_key = f"{dataset.name}/error"
        try:
            imported = self._import_new_episodes(dataset)
        except (RsyncError, lerobot_folder.LeRobotFolderError, OSError) as error:
            self.cycle_errors += 1
            self._once(error_key, f"error {dataset.name}: {error}")
            return 0
        self._shown.pop(error_key, None)
        return imported

    def _import_new_episodes(self, dataset: MirroredDataset) -> int:
        listing = self._list_episodes(dataset)
        if listing is None:
            return 0
        complete = {episode.index: episode for episode in listing.episodes}
        self._report_left_over(dataset.name, complete)
        meta_signature = lerobot_folder.files_signature(dataset.mirror, lerobot_folder.meta_files(dataset.mirror))
        # A meta/ that changed since the last comparison (or was never compared by this run) may come from a
        # folder recorded again under its name: its episodes' files are then copied and compared even when
        # none of them is new.
        nothing_new = not self.journal.pending(dataset.name, list(complete))
        if nothing_new and self._meta_compared.get(dataset.name) == meta_signature:
            return 0

        self.rsync.sync_episode_files(dataset.source, dataset.mirror)
        signatures = {
            index: lerobot_folder.files_signature(dataset.mirror, episode.files) for index, episode in complete.items()
        }
        self._take_back_changed(dataset.name, signatures, complete)
        self._meta_compared[dataset.name] = meta_signature
        pending = self.journal.pending(dataset.name, list(complete))
        self._report_seen(dataset.name, pending, complete)
        ready = self._ready(dataset, pending, complete)
        if not ready:
            return 0
        batch_size = 1 if self.journal.folder(dataset.name).failures else MAX_EPISODES_PER_IMPORT
        batch = [complete[index] for index in ready[:batch_size]]
        newest = max((dataset.mirror / relative).stat().st_mtime for episode in batch for relative in episode.files)
        return self._import(dataset, batch, newest, signatures)

    def _list_episodes(self, dataset: MirroredDataset) -> lerobot_folder.EpisodeListing | None:
        """The folder's complete episodes in the mirror, or None while its metadata is not importable."""
        meta_key = f"{dataset.name}/meta"
        if lerobot_folder.truncate_partial_last_line(dataset.mirror / lerobot_folder.V2_EPISODES_PATH):
            self._say(
                f"waiting {dataset.name}: the last line of meta/episodes.jsonl was being written; left out of the copy"
            )
        try:
            listing = lerobot_folder.list_complete_episodes(dataset.mirror)
        except lerobot_folder.MetadataNotReadyError as error:
            self._wait(meta_key, dataset.name, str(error))
            return None
        if not listing.importable:
            self._wait(
                meta_key,
                dataset.name,
                f"{', '.join(listing.unreadable_files)} cannot be read yet: a LeRobot v3 recording writes its "
                "episode list when it is finalized",
            )
            return None
        self._shown.pop(meta_key, None)
        return listing

    def _take_back_changed(
        self, name: str, signatures: dict[int, str], complete: dict[int, lerobot_folder.Episode]
    ) -> None:
        """Make pending again the episodes whose files changed since they were imported, or given up.

        An add rewrites the frames of an episode imported again, by frame number, and deletes none: an
        episode recorded again shorter keeps the last frames of the old one, which a warning says.
        """
        state = self.journal.folder(name)
        recorded_again = self.journal.changed(name, signatures, state.imported)
        rewritten = self.journal.changed(name, signatures, state.given_up)
        if not recorded_again and not rewritten:
            return
        if recorded_again:
            self._say(
                f"recorded again {name} episodes {_indexes(recorded_again)}: their files changed since they were "
                f"imported; importing them again, over their records in '{self.dataset}'"
            )
        for index in recorded_again:
            old_length, new_length = state.lengths.get(index, 0), complete[index].length
            if new_length < old_length:
                self._say(
                    f"warning {name} episode {index} was recorded again shorter ({new_length} frames, "
                    f"{old_length} in Pixano): its record keeps the last {old_length - new_length} frames of the "
                    "old recording; give a new recording under this name a new --dataset and --mirror"
                )
        if rewritten:
            self._say(f"retrying {name} episodes {_indexes(rewritten)}: their files changed since they were given up")
        self.journal.forget(name, recorded_again + rewritten)
        self.journal.save()
        for index in recorded_again + rewritten:
            self._seen.discard((name, index))
            self._copied.discard((name, index))

    def _report_left_over(self, name: str, complete: dict[int, lerobot_folder.Episode]) -> None:
        """Warn, while it lasts, that a folder no longer lists episodes imported from a folder of its name.

        LeRobot only appends episodes: a folder that lists fewer was deleted and recorded again. The
        earlier recording's episodes stay in the dataset until the new one reaches their numbers.
        """
        key = f"{name}/left over"
        left_over = sorted(self.journal.folder(name).imported - set(complete))
        if not left_over:
            self._shown.pop(key, None)
            return
        self._once(
            key,
            f"warning {name} no longer lists episodes {_indexes(left_over)}, imported from a folder of that name: "
            f"it was recorded again, and these episodes of the earlier recording stay in '{self.dataset}' until "
            "the new recording replaces them (a new --dataset and --mirror keep recordings apart)",
        )

    def _report_seen(self, name: str, pending: list[int], complete: dict[int, lerobot_folder.Episode]) -> None:
        for index in pending:
            if (name, index) not in self._seen:
                self._seen.add((name, index))
                episode = complete[index]
                tasks = "; ".join(episode.tasks)
                self._say(f"seen {name} episode {index}: {episode.length} frames, task '{tasks}'")

    def _ready(
        self, dataset: MirroredDataset, pending: list[int], complete: dict[int, lerobot_folder.Episode]
    ) -> list[int]:
        """The pending episodes whose files are all in the mirror."""
        ready = []
        for index in pending:
            episode = complete[index]
            missing = lerobot_folder.missing_files(dataset.mirror, episode)
            files_key = f"{dataset.name}/episode {index}"
            if missing:
                self._wait(
                    files_key, dataset.name, f"episode {index}: {len(missing)} file(s) not copied yet ({missing[0]})"
                )
                continue
            self._shown.pop(files_key, None)
            ready.append(index)
            if (dataset.name, index) not in self._copied:
                self._copied.add((dataset.name, index))
                size = sum((dataset.mirror / relative).stat().st_size for relative in episode.files)
                self._say(
                    f"copied {dataset.name} episode {index}: {len(episode.files)} file(s), "
                    f"{size / BYTES_PER_MEGABYTE:.1f} MB"
                )
        return ready

    def _import(
        self,
        dataset: MirroredDataset,
        batch: list[lerobot_folder.Episode],
        newest_file_time: float,
        signatures: dict[int, str],
    ) -> int:
        """Import ``batch`` from the folder's mirror and wait for it; return the episodes imported."""
        mode = self._import_mode()
        if mode is None:
            return 0
        episodes = [episode.index for episode in batch]
        request = pixano_http.build_import_request(
            str(dataset.mirror), self.dataset, mode=mode, namespace=dataset.name, episodes=episodes
        )
        job = self.client.start_import(request)
        self.journal.in_flight = InFlight(
            job_id=str(job["job_id"]),
            folder=dataset.name,
            episodes=episodes,
            mode=mode,
            submitted_at=time.time(),
            files={index: signatures[index] for index in episodes},
            lengths={episode.index: episode.length for episode in batch},
        )
        self.journal.save()
        verb = "creating" if mode == CREATE_MODE else "adding to"
        self._say(
            f"importing {dataset.name} episodes {_indexes(episodes)}: {verb} '{self.dataset}' (job {job['job_id']})"
        )
        finished = self.client.wait_for_job(str(job["job_id"]), timeout_seconds=self.job_wait_seconds)
        return self._record_outcome(finished, newest_file_time)

    def _import_mode(self) -> str | None:
        """Add when the dataset exists, create when it does not; None when the journal was taken back first.

        When the journal is taken back (see `_check_dataset`), this cycle imports nothing: the next one
        imports the episodes made pending with the others.
        """
        if self.journal.force_add:
            return ADD_MODE
        found, taken_back = self._check_dataset()
        if taken_back:
            return None
        return ADD_MODE if found is not None else CREATE_MODE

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
                f"replaced '{self.dataset}' was created anew (id {found_id}, was {self.journal.dataset_id}): "
                f"the {count} episode(s) imported into the old one are imported again"
            )
        else:
            self._say(
                f"missing '{self.dataset}' is not in Pixano any more: the {count} episode(s) imported into it "
                "are imported again"
            )
        self.journal.dataset_id = found_id
        self.journal.save()
        self._seen.clear()
        self._copied.clear()
        return found, True

    def _settle_in_flight(self) -> bool:
        """Finish the bookkeeping of a job submitted earlier (by this run or one before a restart).

        Returns:
            Whether the cycle can go on: False while the job still runs.
        """
        flight = self.journal.in_flight
        if flight is None:
            return True
        try:
            job = self.client.get_job(flight.job_id)
        except pixano_http.PixanoRequestError as error:
            if error.status != pixano_http.HTTP_NOT_FOUND:
                raise
            self._say(f"error job {flight.job_id} is unknown to Pixano; its episodes will be imported again")
            self.journal.in_flight = None
            self.journal.save()
            return True
        if job.get("status") not in pixano_http.FINISHED_JOB_STATES:
            try:
                job = self.client.wait_for_job(flight.job_id, timeout_seconds=self.job_wait_seconds)
            except pixano_http.JobWaitTimeoutError as error:
                self._error(f"{error} Still waiting for it.")
                return False
        self._record_outcome(job, newest_file_time=None)
        return True

    def _record_outcome(self, job: dict[str, Any], newest_file_time: float | None) -> int:
        """Record a finished job in the journal and print what became of its episodes; return those imported."""
        flight = self.journal.in_flight
        assert flight is not None
        outcome = job_outcome(job, flight.mode)
        if outcome is JobOutcome.ADD_MISSING and self.client.find_dataset(self.dataset) is not None:
            # The engine found no folder for the name, yet a dataset of that name is listed: creating it
            # would not help, so this counts as a failure.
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
        if outcome is JobOutcome.IMPORTED:
            self.journal.mark_imported(flight.folder, flight.episodes, flight.files, flight.lengths)
            self.journal.dataset_id = str(job.get("dataset") or self.journal.dataset_id)
            self.journal.save()
            self._report_imported(flight, job, where, newest_file_time)
            return len(flight.episodes)
        if outcome is JobOutcome.BUSY:
            self._say(f"busy '{self.dataset}' is being modified; {where} retried next cycle")
        elif outcome is JobOutcome.INTERRUPTED:
            self._say(f"interrupted {where} (Pixano restarted); retried next cycle")
        elif outcome is JobOutcome.CREATE_CONFLICT:
            self.journal.force_add = True
            self._say(f"exists '{self.dataset}' was there already; {where} added to it next cycle")
        elif outcome is JobOutcome.ADD_MISSING:
            self.journal.force_add = False
            self._say(f"missing '{self.dataset}' is gone; {where} creates it next cycle")
        else:
            self.cycle_errors += 1
            self._say(f"error importing {where}: {status} {error_type}: {message}")
            given_up = self.journal.record_failure(flight.folder, flight.episodes, flight.files)
            if given_up:
                self._say(
                    f"giving up {flight.folder} episodes {_indexes(given_up)} after {MAX_IMPORT_ATTEMPTS} failures "
                    "on the same files; tried again when their files change, or when the watcher restarts with "
                    "--retry-given-up"
                )
        self.journal.save()
        return 0

    def _report_imported(
        self, flight: InFlight, job: dict[str, Any], where: str, newest_file_time: float | None
    ) -> None:
        """Print an import done: its records, how long it took, and the dataset's size now."""
        records = pixano_http.job_record_count(job)
        now = time.time()
        line = f"imported {where}: {records} record(s) in {max(now - flight.submitted_at, 0.0):.1f} s"
        if newest_file_time is not None:
            # The mirror keeps the acquisition machine's file times: the two clocks must agree.
            line += f", {now - newest_file_time:.1f} s after the recording wrote it"
        try:
            dataset = self.client.find_dataset(self.dataset)
        except pixano_http.PixanoError:
            dataset = None
        if dataset is not None:
            line += f"; '{self.dataset}' holds {dataset.get('num_records')} record(s)"
        self._say(line)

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
        """Print why a folder waits, once while the same thing (``key``) waits for the same reason."""
        self._once(key, f"waiting {folder}: {reason}")

    def _error(self, message: str) -> None:
        """Print an error of the whole cycle, once while it repeats."""
        self.cycle_errors += 1
        if message != self._last_error:
            self._last_error = message
            self._say(f"error {message}")


def _indexes(episodes: list[int]) -> str:
    return ", ".join(str(index) for index in sorted(episodes))


# ----------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument(
        "--source",
        required=True,
        help="The recording: user@host:/path (rsync over SSH) or a local path; one LeRobot dataset, or a "
        "parent folder of sessions.",
    )
    parser.add_argument("--mirror", type=Path, required=True, help="The local folder the recording is copied into.")
    parser.add_argument("--pixano", required=True, help="The Pixano URL, e.g. http://127.0.0.1:7492.")
    parser.add_argument("--dataset", required=True, help="The Pixano dataset, created at the first import if missing.")
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"Seconds between two cycles (default {DEFAULT_INTERVAL_SECONDS:g}).",
    )
    parser.add_argument("--rsync", default=DEFAULT_RSYNC, help=f"The rsync program (default {DEFAULT_RSYNC}).")
    parser.add_argument("--rsh", default=DEFAULT_RSH, help=f"The SSH command of rsync (default: {DEFAULT_RSH}).")
    parser.add_argument(
        "--once",
        action="store_true",
        help=f"Run one cycle and stop; the exit status is {FAILED_ONCE_EXIT_CODE} if it printed an error.",
    )
    parser.add_argument(
        "--retry-given-up",
        action="store_true",
        help=f"Try again the episodes given up after {MAX_IMPORT_ATTEMPTS} failed imports of the same files.",
    )
    arguments = parser.parse_args(argv)
    if shutil.which(arguments.rsync) is None:
        print(f"error: {arguments.rsync} is not installed (or not on PATH).", file=sys.stderr)
        return 1
    try:
        source = Source.parse(arguments.source)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    watcher = Watcher(
        source,
        arguments.mirror,
        pixano_http.PixanoClient(arguments.pixano),
        arguments.dataset,
        rsync=Rsync(arguments.rsync, arguments.rsh),
    )
    if arguments.retry_given_up:
        for folder, episodes in watcher.journal.retry_given_up().items():
            log(f"retrying {folder} episodes {_indexes(episodes)}")
        watcher.journal.save()
    try:
        if arguments.once:
            watcher.run_cycle()
            return FAILED_ONCE_EXIT_CODE if watcher.cycle_errors else 0
        watcher.run_forever(arguments.interval)
    except KeyboardInterrupt:
        log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
