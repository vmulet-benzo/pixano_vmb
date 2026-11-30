# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""The v2 notifier on the real path: real file events, uploads and imports through the real Pixano application."""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import fs_events
import lerobot_folder
import notify_episodes
import pixano_http
import pytest
import simulate_acquisition
import watch_rsync
from conftest import (
    KIT_DIR,
    RECORDED_EPISODES,
    V21_NAME,
    V30_EACH_NAME,
    V30_NAME,
    LivePixano,
    _free_port,
    extract_recording,
    needs_ffmpeg,
    needs_pixano_command,
    pixano_process,
    running_pixano,
)

from pixano.datasets.io.engine import PIXANO_STATE_DIR
from pixano.datasets.io.jobs import JobStore
from pixano.datasets.locking import dataset_mutation_lock


DATASET = "robot_demo"
ACQUISITION = "acq-out"
# How long an episode may take to reach Pixano, and the notifier to stop.
ARRIVAL_SECONDS = 30.0
STOP_SECONDS = 10.0
V30_EACH_EPISODES = [0, 1, 2]
IMPORT_KIND = "import"
JOBS_LISTED = 200
# The command line prints "<date> <time> <event>": the event is what follows the first two words.
TIMESTAMP_WORDS = 2
# A video encoded in place, as LeRobot's batch_encoding_size does: written in this many chunks, one every
# ENCODING_CHUNK_SECONDS, well within the notifier's quiet period.
ENCODING_CHUNKS = 10
ENCODING_CHUNK_SECONDS = 0.1
# Pixano killed in the middle of an import: an ffprobe this slow keeps the import running until then.
SLOW_FFPROBE_SECONDS = 2
EXECUTABLE_MODE = 0o755


class Lines:
    """Collects event lines from any thread, and waits for the ones a test expects."""

    def __init__(self) -> None:
        """Start empty."""
        self._lines: list[str] = []
        self._condition = threading.Condition()

    def __call__(self, line: str) -> None:
        """Keep one line."""
        with self._condition:
            self._lines.append(line)
            self._condition.notify_all()

    @property
    def lines(self) -> list[str]:
        """Every line so far."""
        with self._condition:
            return list(self._lines)

    def starting(self, prefix: str) -> list[str]:
        """The lines that start with ``prefix``."""
        return [line for line in self.lines if line.startswith(prefix)]

    def wait_until(self, predicate: Callable[[list[str]], bool], what: str) -> None:
        """Block until ``predicate`` holds for the lines; fail with every line seen when it does not."""
        with self._condition:
            if not self._condition.wait_for(lambda: predicate(self._lines), ARRIVAL_SECONDS):
                pytest.fail(f"no {what}; lines:\n" + "\n".join(self._lines))

    def wait_for(self, prefix: str, count: int = 1) -> list[str]:
        """Block until ``count`` lines start with ``prefix``; return those lines."""
        self.wait_until(lambda lines: sum(line.startswith(prefix) for line in lines) >= count, repr(prefix))
        return self.starting(prefix)

    def wait_for_records(self, count: int) -> None:
        """Block until an import line says that the dataset holds ``count`` records."""
        self.wait_until(lambda lines: any(f"holds {count} record(s)" in line for line in lines), f"{count} records")


@contextmanager
def running_notifier(
    root: Path,
    url: str,
    state_dir: Path,
    lines: Lines,
    *,
    transport: Callable[[pixano_http.PixanoClient], notify_episodes.Transport] | None = None,
) -> Iterator[notify_episodes.Notifier]:
    """The notifier, in a thread of this process, until the block ends."""
    client = pixano_http.PixanoClient(url)
    journal = watch_rsync.Journal(notify_episodes.journal_path(state_dir, DATASET), DATASET, str(root))
    chosen = transport(client) if transport else notify_episodes.UploadTransport(client)
    with fs_events.open_file_watcher() as watcher:
        events = notify_episodes.ImportEventListener(url, watcher.wake, emit=lines)
        notifier = notify_episodes.Notifier(root, client, DATASET, journal, chosen, watcher, events, emit=lines)
        thread = threading.Thread(target=notifier.run, daemon=True)
        thread.start()
        try:
            yield notifier
        finally:
            notifier.stop()
            thread.join(STOP_SECONDS)
            assert not thread.is_alive(), "the notifier did not stop"


@contextmanager
def idle_notifier(
    root: Path, state_dir: Path, lines: Lines, clock: Callable[[], float] = time.monotonic
) -> Iterator[notify_episodes.Notifier]:
    """A notifier that does not run, for the rules it applies: its Pixano is never called."""
    client = pixano_http.PixanoClient(f"http://127.0.0.1:{_free_port()}")
    journal = watch_rsync.Journal(notify_episodes.journal_path(state_dir, DATASET), DATASET, str(root))
    with fs_events.open_file_watcher() as watcher:
        events = notify_episodes.ImportEventListener(client.base_url, watcher.wake, emit=lines)
        yield notify_episodes.Notifier(
            root,
            client,
            DATASET,
            journal,
            notify_episodes.UploadTransport(client),
            watcher,
            events,
            emit=lines,
            clock=clock,
        )


@contextmanager
def running_command(
    command: list[str], lines: Lines, environment: dict[str, str] | None = None
) -> Iterator[subprocess.Popen]:
    """Run the notifier's command line; its event lines go to ``lines``, without their timestamps."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=environment)

    def read() -> None:
        assert process.stdout is not None
        for raw in process.stdout:
            lines(raw.rstrip("\n").split(" ", TIMESTAMP_WORDS)[-1])

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(STOP_SECONDS)
        reader.join(STOP_SECONDS)


def _records(live: LivePixano) -> list[int]:
    client = pixano_http.PixanoClient(live.url)
    found = client.find_dataset(DATASET)
    if found is None:
        return []
    return sorted(item["episode_index"] for item in client.list_records(found["id"])["items"])


def _import_jobs(live: LivePixano) -> list[dict]:
    with urllib.request.urlopen(f"{live.url}/io/jobs?limit={JOBS_LISTED}") as response:
        return [job for job in json.load(response) if job["kind"] == IMPORT_KIND]


def _uploads_left(live: LivePixano) -> list[Path]:
    uploads = live.data_dir / PIXANO_STATE_DIR / "uploads"
    return sorted(uploads.iterdir()) if uploads.is_dir() else []


def _sent(lines: list[str]) -> list[str]:
    """What each "importing" line sent: its folder and episodes."""
    return [line.split(":")[0] for line in lines if line.startswith("importing ")]


def _list_before_its_last_video(source: Path, acquisition: Path, episode: lerobot_folder.Episode) -> str:
    """Write an episode's files but its last video, then list it, as LeRobot's batch_encoding_size does.

    Returns:
        The video not written yet, relative to the folder.
    """
    for relative in episode.files[:-1]:
        (acquisition / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, acquisition / relative)
    info = lerobot_folder.read_info(acquisition)
    info.update(total_episodes=1, total_frames=episode.length, splits={"train": "0:1"})
    (acquisition / lerobot_folder.INFO_PATH).write_text(json.dumps(info), encoding="utf-8")
    for meta in (lerobot_folder.V2_EPISODES_PATH, simulate_acquisition.V2_EPISODES_STATS_PATH):
        first_line = (source / meta).read_text(encoding="utf-8").splitlines()[0]
        with (acquisition / meta).open("a", encoding="utf-8") as handle:
            handle.write(first_line + "\n")
    return episode.files[-1]


# ----------------------------------------------------------------------
# What the notifier relies on
# ----------------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize("recording_name", [V21_NAME, V30_NAME, V30_EACH_NAME])
def test_an_upload_of_only_the_new_episodes_files_imports(
    live_pixano: LivePixano, tmp_path: Path, recording_name: str
):
    """Meta lists every episode; the upload holds the files of the episode imported, and its files only."""
    recording = extract_recording(recording_name, tmp_path / "recordings")
    client = pixano_http.PixanoClient(live_pixano.url)
    episodes = lerobot_folder.list_complete_episodes(recording).episodes
    first, last = episodes[0], episodes[-1]
    if recording_name != V30_NAME:
        # The v3 recording finalized once keeps every episode in the same files; the others do not.
        assert not set(first.files) & set(last.files)
    for mode, episode in ((watch_rsync.CREATE_MODE, first), (watch_rsync.ADD_MODE, last)):
        upload = client.open_upload()
        for relative in [*lerobot_folder.meta_files(recording), *episode.files]:
            client.put_file(upload.upload_id, relative, recording / relative)
        request = pixano_http.build_import_request(
            upload.source, DATASET, mode=mode, namespace=recording.name, episodes=[episode.index]
        )
        job = client.wait_for_job(client.start_import(request)["job_id"])
        assert job["status"] == pixano_http.DONE, job
        assert pixano_http.job_record_count(job) == 1
    assert _records(live_pixano) == [first.index, last.index]


def test_an_upload_can_be_deleted(live_pixano: LivePixano):
    client = pixano_http.PixanoClient(live_pixano.url)
    upload = client.open_upload()
    assert Path(upload.source).is_dir()

    client.delete_upload(upload.upload_id)

    assert not Path(upload.source).exists()
    with pytest.raises(pixano_http.PixanoRequestError):
        client.delete_upload(upload.upload_id)


class TestEventStreamParser:
    def test_an_import_event_as_pixano_writes_it(self):
        parser = notify_episodes.EventStreamParser()
        lines = ["retry: 3000", "", ": keep-alive", "", "event: import", "id: 7", 'data: {"job_id": "j1"}', ""]

        events = [event for event in map(parser.feed, lines) if event is not None]

        assert events == [notify_episodes.ServerSentEvent(name="import", data='{"job_id": "j1"}', event_id="7")]
        assert parser.retry_seconds == 3.0

    def test_data_lines_join_and_an_event_without_name_is_a_message(self):
        parser = notify_episodes.EventStreamParser()
        for line in ["data: first", "data:second", "data"]:
            assert parser.feed(line) is None

        assert parser.feed("") == notify_episodes.ServerSentEvent(name="message", data="first\nsecond\n")

    def test_a_blank_line_without_data_dispatches_nothing(self):
        parser = notify_episodes.EventStreamParser()
        assert parser.feed("event: import") is None
        assert parser.feed("") is None
        assert parser.feed("data: x") is None
        assert parser.feed("") == notify_episodes.ServerSentEvent(name="message", data="x")


class TestWatchTargets:
    def test_one_lerobot_folder_watches_itself_and_its_meta(self, v21_recording: Path):
        targets = notify_episodes.watch_targets(v21_recording)

        assert targets[:2] == [v21_recording, v21_recording / lerobot_folder.META_DIR]
        assert v21_recording / lerobot_folder.V2_EPISODES_PATH in targets
        assert all(path.relative_to(v21_recording).parts[:1] in ((), ("meta",)) for path in targets)

    def test_a_parent_of_sessions_watches_each_session_and_its_meta(self, v30_recording: Path, tmp_path: Path):
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        shutil.copytree(v30_recording, sessions / "session_a")
        (sessions / "session_b").mkdir()

        targets = notify_episodes.watch_targets(sessions)

        assert targets[0] == sessions
        assert sessions / "session_b" in targets
        assert sessions / "session_a" / "meta" / "episodes" / "chunk-000" in targets
        assert sessions / "session_a" / "meta" / "episodes" / "chunk-000" / "file-000.parquet" in targets
        assert sessions / "session_a" / "data" not in targets

    def test_a_folder_not_created_yet_watches_its_closest_ancestor(self, tmp_path: Path):
        assert notify_episodes.watch_targets(tmp_path / "later" / "session") == [tmp_path]


class TestMetaSnapshot:
    def test_a_line_being_written_is_cut_from_the_copy_only(self, v21_recording: Path, tmp_path: Path):
        episodes_file = v21_recording / lerobot_folder.V2_EPISODES_PATH
        with episodes_file.open("a", encoding="utf-8") as handle:
            handle.write('{"episode_index": 2, "tas')

        snapshot = notify_episodes.take_meta_snapshot(v21_recording, tmp_path / "copy")

        assert snapshot.listing.indexes == RECORDED_EPISODES
        assert snapshot.partial_line
        assert (tmp_path / "copy" / lerobot_folder.V2_EPISODES_PATH).read_bytes().endswith(b"\n")
        assert episodes_file.read_bytes().endswith(b'"tas')
        assert snapshot.files[0] == lerobot_folder.INFO_PATH
        assert snapshot.listed_at == pytest.approx(episodes_file.stat().st_mtime)

    def test_an_info_file_caught_being_rewritten_is_not_ready(self, v21_recording: Path, tmp_path: Path):
        (v21_recording / lerobot_folder.INFO_PATH).write_text('{"codebase_version": "v2.', encoding="utf-8")

        with pytest.raises(lerobot_folder.MetadataNotReadyError):
            notify_episodes.take_meta_snapshot(v21_recording, tmp_path / "copy")


def test_the_path_transport_maps_the_watched_folder_to_pixanos_path(tmp_path: Path):
    transport = notify_episodes.PathTransport(tmp_path / "recordings", "/mnt/robot/recordings")

    assert transport.server_path(tmp_path / "recordings" / "session_a") == "/mnt/robot/recordings/session_a"
    assert transport.server_path(tmp_path / "recordings") == "/mnt/robot/recordings"
    assert notify_episodes.PathTransport(tmp_path).server_path(tmp_path / "s") == str(tmp_path / "s")


def test_a_backoff_doubles_up_to_its_longest_pause_and_starts_again_after_a_success():
    backoff = notify_episodes.Backoff(1.0, longest=5.0)

    assert [backoff.pause() for _ in range(5)] == [1.0, 2.0, 4.0, 5.0, 5.0]
    backoff.reset()
    assert backoff.pause() == 1.0


def test_a_change_heard_during_an_import_keeps_its_quiet_period(tmp_path: Path):
    now = [100.0]
    with idle_notifier(tmp_path, tmp_path / "state", Lines(), clock=lambda: now[0]) as notifier:
        # LeRobot writes a meta file while an import runs; the import ends a moment later.
        notifier._changed()
        now[0] += notify_episodes.QUIET_SECONDS / 5
        notifier._schedule_scan(0.0)

        assert notifier._timeout() == pytest.approx(notify_episodes.QUIET_SECONDS * 4 / 5)


def test_info_json_caught_being_rewritten_is_reported_once_under_the_folder_s_name(
    v21_recording: Path, tmp_path: Path
):
    lines = Lines()
    (v21_recording / lerobot_folder.INFO_PATH).write_text('{"codebase_version": "v2.', encoding="utf-8")
    folder = notify_episodes.LeRobotFolder(name=V21_NAME, path=v21_recording)
    with idle_notifier(v21_recording, tmp_path / "state", lines) as notifier:
        for attempt in range(2):
            snapshot = tmp_path / f"snapshot-{attempt}"
            snapshot.mkdir()
            assert notifier._ready_batch(folder, snapshot) is None

    assert len(lines.lines) == 1, lines.lines
    assert lines.lines[0].startswith(f"waiting {V21_NAME}: {lerobot_folder.INFO_PATH} ")
    assert "snapshot" not in lines.lines[0]


# ----------------------------------------------------------------------
# The import events
# ----------------------------------------------------------------------


@needs_ffmpeg
def test_the_listener_hears_an_import_end_and_reconnects_after_a_pixano_restart(v21_recording: Path, tmp_path: Path):
    port, data_dir, lines = _free_port(), tmp_path / "pixano-data", Lines()
    wakes = threading.Semaphore(0)
    listener = notify_episodes.ImportEventListener(f"http://127.0.0.1:{port}", wakes.release, emit=lines)
    try:
        with running_pixano(data_dir, port) as live:
            listener.start()
            lines.wait_for("connected")
            assert listener.connected and listener.generation == 1
            client = pixano_http.PixanoClient(live.url)
            job_id = client.start_import(pixano_http.build_import_request(str(v21_recording), DATASET, mode="create"))[
                "job_id"
            ]
            deadline = time.monotonic() + ARRIVAL_SECONDS
            while listener.ended(job_id) is None:
                assert wakes.acquire(timeout=max(deadline - time.monotonic(), 0.0)), "the import's end was not heard"
            ended = listener.ended(job_id)
            assert ended is not None
            assert ended["status"] == pixano_http.DONE and ended["records"] == len(RECORDED_EPISODES)

        lines.wait_for("disconnected")
        assert not listener.connected
        with running_pixano(data_dir, port):
            lines.wait_for("connected", count=2)
            assert listener.connected and listener.generation == 2
    finally:
        listener.stop(STOP_SECONDS)


# ----------------------------------------------------------------------
# The notifier, end to end
# ----------------------------------------------------------------------


@needs_ffmpeg
class TestNotifier:
    def test_each_episode_reaches_pixano_once_as_it_is_recorded_and_across_a_restart(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, state, lines = tmp_path / ACQUISITION, tmp_path / "state", Lines()
        _, episodes = simulate_acquisition.start_replay(v21_recording, acquisition)
        with running_notifier(acquisition, live_pixano.url, state, lines):
            lines.wait_for("connected")
            simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
            imported = lines.wait_for(f"imported {ACQUISITION} episodes 0")
        assert "1 record(s)" in imported[0] and "after LeRobot listed it" in imported[0]
        assert lines.starting(f"importing {ACQUISITION} episodes 0: creating '{DATASET}'")

        # Recorded while the notifier was stopped: the restart catches up with it, and only with it.
        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[1])
        restarted = Lines()
        with running_notifier(acquisition, live_pixano.url, state, restarted):
            restarted.wait_for(f"imported {ACQUISITION} episodes 1")
        assert _sent(lines.lines + restarted.lines) == [
            f"importing {ACQUISITION} episodes 0",
            f"importing {ACQUISITION} episodes 1",
        ]
        assert _records(live_pixano) == RECORDED_EPISODES
        assert len(_import_jobs(live_pixano)) == len(RECORDED_EPISODES)
        assert _uploads_left(live_pixano) == []
        journal = json.loads(notify_episodes.journal_path(state, DATASET).read_text(encoding="utf-8"))
        assert journal["folders"][ACQUISITION]["imported"] == RECORDED_EPISODES
        assert journal["in_flight"] is None

    def test_episodes_recorded_while_pixano_is_unreachable_go_once_it_answers(
        self, v21_recording: Path, tmp_path: Path
    ):
        port, acquisition, lines = _free_port(), tmp_path / ACQUISITION, Lines()
        _, episodes = simulate_acquisition.start_replay(v21_recording, acquisition)
        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
        with running_notifier(acquisition, f"http://127.0.0.1:{port}", tmp_path / "state", lines):
            lines.wait_for("unreachable import events")
            lines.wait_for("waiting for Pixano")
            simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[1])
            with running_pixano(tmp_path / "pixano-data", port) as live:
                # One import or two: episode 1 may still be in its quiet period when Pixano answers.
                lines.wait_for_records(len(RECORDED_EPISODES))
                assert _records(live) == RECORDED_EPISODES
        assert len(lines.starting("waiting for Pixano")) == 1

    def test_an_episode_listed_before_its_video_is_written_waits_for_it(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        # LeRobot's batch_encoding_size lists an episode first, and encodes its videos later.
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        _, episodes = simulate_acquisition.start_replay(v21_recording, acquisition)
        with running_notifier(acquisition, live_pixano.url, tmp_path / "state", lines):
            lines.wait_for("connected")
            late_video = _list_before_its_last_video(v21_recording, acquisition, episodes[0])
            lines.wait_for(f"waiting {ACQUISITION}: episode 0: 1 file(s) not written yet ({late_video})")

            (acquisition / late_video).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(v21_recording / late_video, acquisition / late_video)
            lines.wait_for(f"imported {ACQUISITION} episodes 0")
        assert _records(live_pixano) == [episodes[0].index]

    def test_a_video_encoded_in_place_after_its_episode_is_listed_goes_once_written(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        # LeRobot's batch_encoding_size encodes the video of an episode listed earlier, in place, for seconds.
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        _, episodes = simulate_acquisition.start_replay(v21_recording, acquisition)
        with running_notifier(acquisition, live_pixano.url, tmp_path / "state", lines):
            lines.wait_for("connected")
            late_video = _list_before_its_last_video(v21_recording, acquisition, episodes[0])
            lines.wait_for(f"waiting {ACQUISITION}: episode 0: 1 file(s) not written yet ({late_video})")

            content = (v21_recording / late_video).read_bytes()
            chunk = math.ceil(len(content) / ENCODING_CHUNKS)
            (acquisition / late_video).parent.mkdir(parents=True, exist_ok=True)
            with (acquisition / late_video).open("wb") as video:
                for start in range(0, len(content), chunk):
                    video.write(content[start : start + chunk])
                    video.flush()
                    time.sleep(ENCODING_CHUNK_SECONDS)
            lines.wait_for(f"imported {ACQUISITION} episodes 0")
        assert not lines.starting("error"), lines.lines
        assert lines.starting(f"waiting {ACQUISITION}: episode 0: {late_video} is being written")
        assert len(_import_jobs(live_pixano)) == 1
        assert _records(live_pixano) == [episodes[0].index]

    def test_a_folder_whose_imports_fail_does_not_hold_back_the_live_one(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        sessions, lines = tmp_path / "sessions", Lines()
        sessions.mkdir()
        # An older session, sorted first, whose videos are cut short: every import of it fails.
        broken = sessions / "a_broken"
        shutil.copytree(v21_recording, broken)
        for episode in lerobot_folder.list_complete_episodes(broken).episodes:
            for relative in episode.files[1:]:
                video = broken / relative
                video.write_bytes(video.read_bytes()[: video.stat().st_size // 2])
        live = sessions / "b_live"
        _, episodes = simulate_acquisition.start_replay(v21_recording, live)
        with running_notifier(sessions, live_pixano.url, tmp_path / "state", lines):
            lines.wait_for("error importing a_broken")
            simulate_acquisition.replay_episode(v21_recording, live, episodes[0])
            lines.wait_for("imported b_live episodes 0")
        # The live episode went while the broken folder was still being retried.
        assert not lines.starting("giving up a_broken"), lines.lines
        assert _records(live_pixano) == [episodes[0].index]

    def test_an_unexpected_error_is_reported_and_the_notifier_goes_on(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        shutil.copytree(v21_recording, acquisition)
        find_datasets = lerobot_folder.find_datasets
        failures = [PermissionError(13, "Permission denied", str(acquisition))]

        def find_datasets_failing_once(folder: Path) -> list[Path]:
            if failures:
                raise failures.pop()
            return find_datasets(folder)

        monkeypatch.setattr(lerobot_folder, "find_datasets", find_datasets_failing_once)
        with running_notifier(acquisition, live_pixano.url, tmp_path / "state", lines):
            lines.wait_for(f"imported {ACQUISITION} episodes 0, 1")
        assert lines.starting("error PermissionError: "), lines.lines

    def test_a_dataset_deleted_while_the_notifier_was_stopped_gets_every_episode_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, state, first, lines = tmp_path / ACQUISITION, tmp_path / "state", Lines(), Lines()
        shutil.copytree(v21_recording, acquisition)
        with running_notifier(acquisition, live_pixano.url, state, first):
            first.wait_for(f"imported {ACQUISITION} episodes 0, 1")

        shutil.rmtree(live_pixano.library / DATASET)
        with running_notifier(acquisition, live_pixano.url, state, lines):
            lines.wait_for(f"imported {ACQUISITION} episodes 0, 1")
        assert lines.starting("missing")[0].startswith(f"missing '{DATASET}' is not in Pixano any more")
        assert _records(live_pixano) == RECORDED_EPISODES

    def test_a_busy_dataset_is_sent_again_after_a_growing_pause(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        _, episodes = simulate_acquisition.start_replay(v21_recording, acquisition)
        with running_notifier(acquisition, live_pixano.url, tmp_path / "state", lines) as notifier:
            simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
            lines.wait_for(f"imported {ACQUISITION} episodes 0")
            with dataset_mutation_lock(live_pixano.library / DATASET):
                simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[1])
                busy = lines.wait_for(f"busy '{DATASET}'", count=2)
            lines.wait_for(f"imported {ACQUISITION} episodes 1")
            assert notifier.journal.folder(ACQUISITION).failures == {}
        assert _records(live_pixano) == RECORDED_EPISODES
        # While the dataset stays busy, each pause is twice the one before.
        first = notify_episodes.BUSY_RETRY_FIRST_SECONDS
        assert [line.rsplit(" in ", 1)[1] for line in busy[:2]] == [f"{first:g} s", f"{2 * first:g} s"]
        # The busy import kept its upload, which the notifier deleted when it sent a fresh one.
        assert _uploads_left(live_pixano) == []

    def test_an_import_interrupted_by_a_pixano_restart_is_sent_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, state, lines = tmp_path / ACQUISITION, tmp_path / "state", Lines()
        shutil.copytree(v21_recording, acquisition)
        # The notifier had submitted a job, then Pixano restarted: its boot hook turned the job interrupted.
        store = JobStore.for_data_dir(live_pixano.data_dir)
        job = store.create_job(IMPORT_KIND, dataset=DATASET)
        assert store.mark_interrupted_on_boot(pid_check=lambda pid: False) == [job.id]
        journal = watch_rsync.Journal(notify_episodes.journal_path(state, DATASET), DATASET, str(acquisition))
        journal.in_flight = watch_rsync.InFlight(
            job_id=job.id, folder=ACQUISITION, episodes=RECORDED_EPISODES, mode="create", submitted_at=time.time()
        )
        journal.save()

        with running_notifier(acquisition, live_pixano.url, state, lines):
            lines.wait_for(f"imported {ACQUISITION} episodes 0, 1")
        assert lines.starting(f"interrupted {ACQUISITION} episodes 0, 1")
        assert _records(live_pixano) == RECORDED_EPISODES

    def test_a_job_in_flight_at_a_restart_is_settled_not_sent_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, state, lines = tmp_path / ACQUISITION, tmp_path / "state", Lines()
        shutil.copytree(v21_recording, acquisition)
        # The notifier stopped right after submitting: the journal holds the job, not its outcome.
        client = pixano_http.PixanoClient(live_pixano.url)
        request = pixano_http.build_import_request(
            str(acquisition), DATASET, mode="create", namespace=ACQUISITION, episodes=RECORDED_EPISODES
        )
        job_id = client.wait_for_job(client.start_import(request)["job_id"])["job_id"]
        journal = watch_rsync.Journal(notify_episodes.journal_path(state, DATASET), DATASET, str(acquisition))
        journal.in_flight = watch_rsync.InFlight(
            job_id=job_id, folder=ACQUISITION, episodes=RECORDED_EPISODES, mode="create", submitted_at=time.time()
        )
        journal.save()

        with running_notifier(acquisition, live_pixano.url, state, lines) as notifier:
            lines.wait_for(f"imported {ACQUISITION} episodes 0, 1")
            assert notifier.journal.folder(ACQUISITION).imported == set(RECORDED_EPISODES)
        assert not lines.starting("importing")
        assert len(_import_jobs(live_pixano)) == 1

    def test_the_path_transport_lets_pixano_read_the_folder(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        _, episodes = simulate_acquisition.start_replay(v21_recording, acquisition)
        with running_notifier(
            acquisition,
            live_pixano.url,
            tmp_path / "state",
            lines,
            transport=lambda client: notify_episodes.PathTransport(acquisition),
        ):
            lines.wait_for("connected")
            for index, episode in enumerate(episodes, start=1):
                simulate_acquisition.replay_episode(v21_recording, acquisition, episode)
                lines.wait_for("imported", count=index)
        assert not lines.starting("uploaded")
        assert not (live_pixano.data_dir / PIXANO_STATE_DIR / "uploads").exists()
        assert _records(live_pixano) == RECORDED_EPISODES

    def test_a_parent_folder_of_sessions_and_a_v3_folder_finalized_after_each_episode(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        sessions, lines = tmp_path / "sessions", Lines()
        sessions.mkdir()
        with running_notifier(sessions, live_pixano.url, tmp_path / "state", lines):
            lines.wait_for("connected")
            # A copy may bring meta/ before the episodes' files: those wait until they are written.
            shutil.copytree(v21_recording, sessions / "session_a")
            lines.wait_for_records(len(RECORDED_EPISODES))
            extract_recording(V30_EACH_NAME, sessions)
            lines.wait_for_records(len(RECORDED_EPISODES) + len(V30_EACH_EPISODES))
        sent = _sent(lines.lines)
        assert all(line.startswith(("importing session_a", f"importing {V30_EACH_NAME}")) for line in sent)
        # Each folder's name is its records' namespace: the same episode numbers do not overwrite each other.
        assert _records(live_pixano) == sorted([*RECORDED_EPISODES, *V30_EACH_EPISODES])

    def test_a_v3_folder_without_pyarrow_is_reported_and_the_other_folders_go_on(
        self, live_pixano: LivePixano, v21_recording: Path, v30_recording: Path, tmp_path: Path
    ):
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        shutil.copytree(v30_recording, sessions / "a_v3")
        shutil.copytree(v21_recording, sessions / "b_v21")
        # A pyarrow that cannot be imported, found before the real one: an acquisition machine without it.
        shadow = tmp_path / "without-pyarrow"
        (shadow / "pyarrow").mkdir(parents=True)
        (shadow / "pyarrow" / "__init__.py").write_text("raise ImportError('No module named pyarrow')\n")
        command = [
            sys.executable,
            str(KIT_DIR / "notify_episodes.py"),
            "--watch",
            str(sessions),
            "--pixano",
            live_pixano.url,
            "--dataset",
            DATASET,
            "--state-dir",
            str(tmp_path / "state"),
        ]
        lines = Lines()
        with running_command(command, lines, {**os.environ, "PYTHONPATH": str(shadow)}) as process:
            lines.wait_for("imported b_v21 episodes 0, 1")
            process.send_signal(signal.SIGTERM)
            assert process.wait(STOP_SECONDS) == 0
        error = lines.starting("error a_v3: ")
        assert len(error) == 1 and error[0].endswith(notify_episodes.PYARROW_NEEDED), lines.lines
        assert _records(live_pixano) == RECORDED_EPISODES

    def test_the_command_line_stops_on_sigterm_and_its_restart_sends_nothing_twice(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, state = tmp_path / ACQUISITION, tmp_path / "state"
        _, episodes = simulate_acquisition.start_replay(v21_recording, acquisition)
        command = [
            sys.executable,
            str(KIT_DIR / "notify_episodes.py"),
            "--watch",
            str(acquisition),
            "--pixano",
            live_pixano.url,
            "--dataset",
            DATASET,
            "--state-dir",
            str(state),
        ]
        first = Lines()
        with running_command(command, first) as process:
            first.wait_for("connected")
            simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
            first.wait_for(f"imported {ACQUISITION} episodes 0")
            refused = subprocess.run(command, capture_output=True, text=True, timeout=STOP_SECONDS, check=False)
            assert refused.returncode == 1 and "another notifier uses" in refused.stderr
            process.send_signal(signal.SIGTERM)
            assert process.wait(STOP_SECONDS) == 0
        assert first.lines[-1] == "stopped"

        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[1])
        second = Lines()
        with running_command(command, second) as process:
            second.wait_for(f"imported {ACQUISITION} episodes 1")
            process.send_signal(signal.SIGTERM)
            assert process.wait(STOP_SECONDS) == 0
        assert _sent(first.lines + second.lines) == [
            f"importing {ACQUISITION} episodes 0",
            f"importing {ACQUISITION} episodes 1",
        ]
        assert _records(live_pixano) == RECORDED_EPISODES
        assert len(_import_jobs(live_pixano)) == len(RECORDED_EPISODES)


@needs_ffmpeg
@needs_pixano_command
def test_an_import_cut_short_by_pixano_killed_is_sent_again_once_pixano_is_back(v21_recording: Path, tmp_path: Path):
    port, data_dir, acquisition, lines = _free_port(), tmp_path / "pixano-data", tmp_path / ACQUISITION, Lines()
    live = LivePixano(url=f"http://127.0.0.1:{port}", data_dir=data_dir)
    shutil.copytree(v21_recording, acquisition)
    slow_tools = tmp_path / "slow-tools"
    slow_tools.mkdir()
    slow_ffprobe = slow_tools / "ffprobe"
    slow_ffprobe.write_text(f'#!/bin/sh\nsleep {SLOW_FFPROBE_SECONDS}\nexec "{shutil.which("ffprobe")}" "$@"\n')
    slow_ffprobe.chmod(EXECUTABLE_MODE)
    slow_environment = {**os.environ, "PATH": f"{slow_tools}{os.pathsep}{os.environ['PATH']}"}
    with running_notifier(acquisition, live.url, tmp_path / "state", lines):
        with pixano_process(data_dir, port, slow_environment) as pixano:
            lines.wait_for(f"importing {ACQUISITION} episodes 0, 1")
            # SIGKILL: Pixano stops at once, its job still running in its job store.
            pixano.kill()
            pixano.wait(STOP_SECONDS)
        lines.wait_for("disconnected")
        with pixano_process(data_dir, port):
            lines.wait_for(f"imported {ACQUISITION} episodes 0, 1")
            assert _records(live) == RECORDED_EPISODES
            assert sorted(job["status"] for job in _import_jobs(live)) == [pixano_http.DONE, pixano_http.INTERRUPTED]
    assert lines.starting(f"interrupted {ACQUISITION} episodes 0, 1 (Pixano restarted)"), lines.lines
    assert _sent(lines.lines) == [f"importing {ACQUISITION} episodes 0, 1"] * 2
