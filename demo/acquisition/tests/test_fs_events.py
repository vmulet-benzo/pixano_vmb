# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""The file events, with real writes: kqueue on macOS, inotify on Linux.

On a Mac, the last test runs this same file inside a throwaway Linux container (python:3.10-slim), so that
inotify and Python 3.10 are tested too.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path

import fs_events
import pytest
from conftest import KIT_DIR


# How long a write may take to be heard, and how long a wait lasts that must hear nothing.
HEARD_WITHIN_SECONDS = 5.0
SILENCE_SECONDS = 0.3
WAKE_AFTER_SECONDS = 0.2
THREAD_JOIN_SECONDS = 5.0

LINUX_IMAGE = "python:3.10-slim"
# The containers these tests start, told apart from every other container on the machine by their name.
CONTAINER_NAME_PREFIX = "claude-demo-fs-events-"
CONTAINER_KIT = "/kit"
CONTAINER_SECONDS = 300
# The container's exit code when pip cannot install pytest (no network): the test is skipped, not failed.
PIP_FAILED_EXIT_CODE = 97
# What the container runs: pytest on this file, then the notifier's command line, which imports every module
# the acquisition machine needs.
CONTAINER_SCRIPT = (
    "set -e; "
    f"pip install -q --disable-pip-version-check --root-user-action=ignore pytest || exit {PIP_FAILED_EXIT_CODE}; "
    f"python -m pytest -q -p no:cacheprovider {CONTAINER_KIT}/tests/test_fs_events.py; "
    f"python {CONTAINER_KIT}/notify_episodes.py --help > /dev/null; "
    "echo python $(python -c 'import platform; print(platform.python_version())') imports the notifier"
)
OUTPUT_TAIL_CHARS = 3000


@pytest.fixture()
def watcher() -> Iterator[fs_events.FileWatcher]:
    """The file watcher of this system."""
    with fs_events.open_file_watcher() as opened:
        yield opened


def _heard(watcher: fs_events.FileWatcher) -> list[Path]:
    changed = watcher.wait(timeout=HEARD_WITHIN_SECONDS)
    assert changed, "nothing was heard"
    return changed


def _drain(watcher: fs_events.FileWatcher) -> None:
    while watcher.wait(timeout=SILENCE_SECONDS):
        pass


def test_this_system_has_its_backend(watcher: fs_events.FileWatcher):
    assert watcher.backend == ("inotify" if sys.platform.startswith("linux") else "kqueue")


def test_a_file_created_in_a_watched_folder_is_heard(watcher: fs_events.FileWatcher, tmp_path: Path):
    watcher.watch([tmp_path])

    (tmp_path / "episodes.jsonl").write_text('{"episode_index": 0}\n', encoding="utf-8")

    changed = _heard(watcher)
    assert tmp_path in changed or tmp_path / "episodes.jsonl" in changed


def test_a_line_appended_to_a_watched_file_is_heard(watcher: fs_events.FileWatcher, tmp_path: Path):
    episodes = tmp_path / "episodes.jsonl"
    episodes.write_text('{"episode_index": 0}\n', encoding="utf-8")
    watcher.watch([tmp_path, episodes])
    _drain(watcher)

    with episodes.open("a", encoding="utf-8") as handle:
        handle.write('{"episode_index": 1}\n')

    assert episodes in _heard(watcher)


def test_a_file_rewritten_in_place_is_heard(watcher: fs_events.FileWatcher, tmp_path: Path):
    info = tmp_path / "info.json"
    info.write_text('{"total_episodes": 0}', encoding="utf-8")
    watcher.watch([tmp_path, info])
    _drain(watcher)

    # As LeRobot's write_info does: the file is truncated, then written.
    with info.open("w", encoding="utf-8") as handle:
        handle.write('{"total_episodes": 1}')

    assert info in _heard(watcher)


def test_reading_listing_or_stating_is_not_heard(watcher: fs_events.FileWatcher, tmp_path: Path):
    episodes = tmp_path / "episodes.jsonl"
    episodes.write_text('{"episode_index": 0}\n', encoding="utf-8")
    watcher.watch([tmp_path, episodes])
    _drain(watcher)

    episodes.read_bytes()
    os.listdir(tmp_path)
    episodes.stat()

    assert watcher.wait(timeout=SILENCE_SECONDS) == []


def test_a_new_subfolder_is_heard_then_its_files_once_watched(watcher: fs_events.FileWatcher, tmp_path: Path):
    watcher.watch([tmp_path])

    session = tmp_path / "session_01"
    session.mkdir()
    # kqueue names the folder whose entries changed, inotify the entry.
    changed = _heard(watcher)
    assert tmp_path in changed or session in changed
    watcher.watch([tmp_path, session])
    _drain(watcher)

    (session / "info.json").write_text("{}", encoding="utf-8")
    changed = _heard(watcher)
    assert session in changed or session / "info.json" in changed


def test_a_watched_folder_deleted_is_heard_and_dropped(watcher: fs_events.FileWatcher, tmp_path: Path):
    meta = tmp_path / "meta"
    meta.mkdir()
    watcher.watch([tmp_path, meta])
    _drain(watcher)

    meta.rmdir()

    _heard(watcher)
    _drain(watcher)
    assert meta not in watcher.watched
    assert tmp_path in watcher.watched


def test_watch_keeps_only_the_paths_it_is_given(watcher: fs_events.FileWatcher, tmp_path: Path):
    kept, dropped = tmp_path / "kept", tmp_path / "dropped"
    kept.mkdir()
    dropped.mkdir()
    watcher.watch([kept, dropped])
    watcher.watch([kept, tmp_path / "missing"])

    assert watcher.watched == {kept}
    (dropped / "file.txt").write_text("not heard", encoding="utf-8")
    assert watcher.wait(timeout=SILENCE_SECONDS) == []


def test_wake_ends_a_wait_blocked_in_another_thread(watcher: fs_events.FileWatcher, tmp_path: Path):
    watcher.watch([tmp_path])
    results: list[list[Path]] = []
    waiting = threading.Thread(target=lambda: results.append(watcher.wait()))
    waiting.start()

    threading.Timer(WAKE_AFTER_SECONDS, watcher.wake).start()
    waiting.join(THREAD_JOIN_SECONDS)

    assert not waiting.is_alive()
    assert results == [[]]


def test_without_inotify_nor_kqueue_it_refuses_to_start(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(fs_events.sys, "platform", "sunos5")
    monkeypatch.delattr(fs_events.select, "kqueue", raising=False)

    with pytest.raises(fs_events.FileEventsUnavailableError, match="does not fall back"):
        fs_events.open_file_watcher()


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="the Linux backend is the one tested here already")
@pytest.mark.skipif(shutil.which("docker") is None, reason="docker runs the Linux container")
def test_the_linux_backend_and_python_3_10_in_a_container():
    if subprocess.run(["docker", "image", "inspect", LINUX_IMAGE], capture_output=True, check=False).returncode:
        pytest.skip(f"the image {LINUX_IMAGE} is not on this machine (docker pull {LINUX_IMAGE})")
    name = f"{CONTAINER_NAME_PREFIX}{uuid.uuid4().hex[:12]}"
    try:
        completed = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--name",
                name,
                "--volume",
                f"{KIT_DIR}:{CONTAINER_KIT}:ro",
                "--env",
                "PYTHONDONTWRITEBYTECODE=1",
                LINUX_IMAGE,
                "sh",
                "-c",
                CONTAINER_SCRIPT,
            ],
            capture_output=True,
            text=True,
            timeout=CONTAINER_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # The timeout kills the docker client only: the container would run on.
        subprocess.run(["docker", "rm", "--force", name], capture_output=True, check=False)
        raise
    output = (completed.stdout + completed.stderr)[-OUTPUT_TAIL_CHARS:]
    if completed.returncode == PIP_FAILED_EXIT_CODE:
        pytest.skip(f"pip could not install pytest in the container (no network?):\n{output}")
    assert completed.returncode == 0, output
    assert "passed" in output and "skipped" in output, output
    assert "python 3.10" in output, output
