# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""The v1 watcher, on the real path: rsync into a mirror, imports through the real Pixano application."""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from pathlib import Path

import create_empty_dataset
import lerobot_folder
import pixano_http
import pytest
import simulate_acquisition
import watch_rsync
from conftest import (
    PARQUET_TAIL_BYTES,
    RECORDED_EPISODES,
    RECORDED_FRAMES,
    V21_NAME,
    V30_NAME,
    LivePixano,
    _free_port,
    needs_ffmpeg,
    needs_rsync,
)

from pixano.datasets.io.jobs import JobStore
from pixano.datasets.locking import dataset_mutation_lock


DATASET = "robot_demo"
# The same dataset folder (library/robot_demo) under another display name.
DATASET_OTHER_DISPLAY_NAME = "Robot Demo"
ACQUISITION = "acq-out"
# How long before a second recording the first one was made, and the second one's task.
RECORDED_EARLIER_SECONDS = 60
OTHER_TASK = "Stack the red block on the blue one"
# How many frames longer an episode was, before it was recorded again.
SHORTER_BY_FRAMES = 5
# A video LeRobot encodes in place, as it grows: the share of its bytes written at each look.
PARTIAL_WRITE_FRACTIONS = (0.25, 0.5, 0.75)
# A LanceDB error worded like the one src/pixano/datasets/dataset.py cites, which says "does not exist".
LANCE_FRAGMENT_ERROR = {"type": "OSError", "message": "LanceError(IO): fragment id 3 does not exist"}
FAKE_SSH = """#!/bin/sh
# Stands for ssh in the tests: drops ssh's options and the host, and runs the remote command here.
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o|-l|-p) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
shift
exec "$@"
"""


class Lines:
    """Collects the watcher's event lines."""

    def __init__(self) -> None:
        """Start empty."""
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        """Keep one line."""
        self.lines.append(line)

    def starting(self, word: str) -> list[str]:
        """The lines of one event kind."""
        return [line for line in self.lines if line.startswith(f"{word} ")]


def _watcher(
    source: str, mirror: Path, live: LivePixano, lines: Lines, dataset: str = DATASET, **options
) -> watch_rsync.Watcher:
    return watch_rsync.Watcher(
        watch_rsync.Source.parse(source), mirror, pixano_http.PixanoClient(live.url), dataset, emit=lines, **options
    )


def _records(live: LivePixano, dataset: str = DATASET) -> int:
    found = pixano_http.PixanoClient(live.url).find_dataset(dataset)
    return int(found["num_records"]) if found else 0


def _tasks_by_episode(live: LivePixano) -> dict[int, list[str]]:
    client = pixano_http.PixanoClient(live.url)
    found = client.find_dataset(DATASET)
    assert found is not None
    return {item["episode_index"]: item["tasks"] for item in client.list_records(found["id"])["items"]}


def _replay_into(recording: Path, acquisition: Path) -> list[lerobot_folder.Episode]:
    _, episodes = simulate_acquisition.start_replay(recording, acquisition)
    return episodes


def _replay_all(recording: Path, acquisition: Path) -> None:
    for episode in _replay_into(recording, acquisition):
        simulate_acquisition.replay_episode(recording, acquisition, episode)


def _age(folder: Path, seconds: float) -> None:
    """Move every file's modification time back by ``seconds``: the folder was recorded that long ago."""
    for path in folder.rglob("*"):
        if path.is_file():
            status = path.stat()
            os.utime(path, (status.st_atime - seconds, status.st_mtime - seconds))


def _recorded_for(recording: Path, destination: Path, task: str) -> Path:
    """Another recording of the same robot, for another task: a copy whose episodes name that task."""
    shutil.copytree(recording, destination)
    episodes_file = destination / lerobot_folder.V2_EPISODES_PATH
    rows, _ = lerobot_folder.parse_jsonl(episodes_file.read_bytes())
    episodes_file.write_text("".join(json.dumps({**row, "tasks": [task]}) + "\n" for row in rows), encoding="utf-8")
    tasks_file = destination / simulate_acquisition.V2_TASKS_PATH
    tasks_file.write_text(json.dumps({"task_index": 0, "task": task}) + "\n", encoding="utf-8")
    return destination


def _finished_job(client: pixano_http.PixanoClient, request: dict) -> dict:
    return client.wait_for_job(client.start_import(request)["job_id"])


class TestSource:
    def test_a_remote_folder(self):
        source = watch_rsync.Source.parse("pixano@robot.local:/data/recordings/session_01/")
        assert source.is_remote
        assert (source.host, source.path, source.name) == (
            "pixano@robot.local",
            "/data/recordings/session_01",
            "session_01",
        )
        assert source.rsync_argument() == "pixano@robot.local:/data/recordings/session_01/"
        assert source.child("take_2").rsync_argument() == "pixano@robot.local:/data/recordings/session_01/take_2/"

    def test_a_local_folder_is_made_absolute(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.chdir(tmp_path)
        source = watch_rsync.Source.parse(ACQUISITION)
        assert not source.is_remote
        assert source.path == str((tmp_path / ACQUISITION).resolve())
        assert source.rsync_argument().endswith(f"/{ACQUISITION}/")

    @pytest.mark.parametrize("location", ["robot:", "robot:/", "/"])
    def test_a_location_without_folder_is_refused(self, location: str):
        with pytest.raises(ValueError, match="names no folder"):
            watch_rsync.Source.parse(location)

    def test_the_commands_keep_to_the_portable_options(self, tmp_path: Path):
        rsync = watch_rsync.Rsync()
        remote = rsync.meta_command(watch_rsync.Source.parse("robot:/rec"), tmp_path)
        assert remote == [
            "rsync",
            "-a",
            "-m",
            f"--timeout={watch_rsync.RSYNC_IO_TIMEOUT_SECONDS}",
            "--delete",
            "-e",
            "ssh -o BatchMode=yes -o ConnectTimeout=10",
            "--include=/meta/***",
            "--include=/*/",
            "--include=/*/meta/***",
            "--exclude=*",
            "robot:/rec/",
            f"{tmp_path}/",
        ]
        local = rsync.episode_files_command(watch_rsync.Source.parse(str(tmp_path / "rec")), tmp_path)
        assert "-e" not in local and "--delete" not in local
        assert local[-3:] == ["--exclude=*", f"{tmp_path / 'rec'}/", f"{tmp_path}/"]


@needs_rsync
class TestRsync:
    def test_the_meta_copy_drops_what_the_recording_no_longer_has_and_nothing_else(
        self, v21_recording: Path, tmp_path: Path
    ):
        rsync, mirror = watch_rsync.Rsync(), tmp_path / "mirror"
        source = watch_rsync.Source.parse(str(v21_recording))
        rsync.sync_meta(source, mirror)
        rsync.sync_episode_files(source, mirror)
        episode_files = sorted(path for path in mirror.rglob("*") if path.is_file() and "meta" not in path.parts)

        # The folder is deleted and recorded again: LeRobot writes meta/info.json first, no episode yet.
        (v21_recording / lerobot_folder.V2_EPISODES_PATH).unlink()
        for folder in (lerobot_folder.DATA_DIR, lerobot_folder.VIDEOS_DIR):
            shutil.rmtree(v21_recording / folder)
        rsync.sync_meta(source, mirror)

        assert not (mirror / lerobot_folder.V2_EPISODES_PATH).exists()
        assert lerobot_folder.list_complete_episodes(mirror).episodes == ()
        # data/ and videos/ are left as they were: what Pixano imported stays in the mirror.
        assert sorted(path for path in mirror.rglob("*") if path.is_file() and "meta" not in path.parts) == (
            episode_files
        )


class TestJobOutcome:
    @needs_ffmpeg
    def test_the_engines_own_refusals_switch_the_mode(self, live_pixano: LivePixano, v21_recording: Path):
        client = pixano_http.PixanoClient(live_pixano.url)
        add_missing = _finished_job(
            client, pixano_http.build_import_request(str(v21_recording), DATASET, mode="add", episodes=[0])
        )
        assert watch_rsync.job_outcome(add_missing, "add") is watch_rsync.JobOutcome.ADD_MISSING

        created = _finished_job(
            client, pixano_http.build_import_request(str(v21_recording), DATASET, mode="create", episodes=[0])
        )
        assert watch_rsync.job_outcome(created, "create") is watch_rsync.JobOutcome.IMPORTED
        conflict = _finished_job(
            client, pixano_http.build_import_request(str(v21_recording), DATASET, mode="create", episodes=[1])
        )
        assert watch_rsync.job_outcome(conflict, "create") is watch_rsync.JobOutcome.CREATE_CONFLICT

    def test_another_error_that_says_does_not_exist_is_a_failure(self):
        job = {"status": pixano_http.ERROR, "error": LANCE_FRAGMENT_ERROR}
        assert watch_rsync.job_outcome(job, "add") is watch_rsync.JobOutcome.FAILED

    def test_busy_and_interrupted_jobs_are_resubmitted(self):
        busy = {"status": pixano_http.ERROR, "error": {"type": pixano_http.DATASET_BUSY_ERROR, "message": "locked"}}
        assert watch_rsync.job_outcome(busy, "add") is watch_rsync.JobOutcome.BUSY
        assert (
            watch_rsync.job_outcome({"status": pixano_http.INTERRUPTED}, "add") is watch_rsync.JobOutcome.INTERRUPTED
        )


class TestJournal:
    def test_it_survives_a_restart(self, tmp_path: Path):
        path = watch_rsync.Journal.path_for(tmp_path, "robot demo/1")
        assert path.name == ".pixano-watch-robot_demo_1.json"
        journal = watch_rsync.Journal(path, "robot demo/1", "robot:/rec")
        journal.mark_imported("session_a", [0, 1], {0: "10@1", 1: "11@1"}, {0: RECORDED_FRAMES, 1: RECORDED_FRAMES})
        for _ in range(watch_rsync.MAX_IMPORT_ATTEMPTS - 1):
            assert journal.record_failure("session_a", [3], {3: "30@1"}) == []
        assert journal.record_failure("session_a", [3], {3: "30@1"}) == [3]
        journal.record_failure("session_a", [4], {4: "40@1"})
        journal.in_flight = watch_rsync.InFlight(
            job_id="job-1",
            folder="session_a",
            episodes=[5],
            mode="add",
            submitted_at=1.0,
            files={5: "50@1"},
            lengths={5: RECORDED_FRAMES},
        )
        journal.dataset_id = "dataset-1"
        journal.save()

        reopened = watch_rsync.Journal(path, "robot demo/1", "robot:/rec")
        assert reopened.folder("session_a") == journal.folder("session_a")
        assert reopened.in_flight == journal.in_flight
        assert reopened.dataset_id == "dataset-1"
        assert reopened.pending("session_a", [0, 1, 2, 3, 4, 5]) == [2, 4, 5]
        assert reopened.pending("session_b", [0]) == [0]

    def test_a_version_1_journal_still_reads(self, tmp_path: Path):
        path = tmp_path / "journal.json"
        folder = {"imported": [0, 1], "failures": {"2": 1}, "given_up": []}
        flight = {"job_id": "job-1", "folder": "session_a", "episodes": [3], "mode": "add", "submitted_at": 1.0}
        path.write_text(json.dumps({"version": 1, "folders": {"session_a": folder}, "in_flight": flight}))

        journal = watch_rsync.Journal(path, DATASET, "robot:/rec")
        assert journal.pending("session_a", [0, 1, 2, 3]) == [2, 3]
        assert journal.in_flight is not None and journal.in_flight.files == {}
        # Without signatures, nothing is taken for recorded again.
        assert journal.changed("session_a", {0: "1@1", 1: "1@1"}, journal.folder("session_a").imported) == []

    def test_episodes_given_up_can_be_retried(self, tmp_path: Path):
        journal = watch_rsync.Journal(tmp_path / "journal.json", DATASET, "robot:/rec")
        for _ in range(watch_rsync.MAX_IMPORT_ATTEMPTS):
            journal.record_failure("session_a", [2], {2: "20@1"})
        journal.record_failure("session_a", [3], {3: "30@1"})
        assert journal.pending("session_a", [2, 3]) == [3]

        assert journal.retry_given_up() == {"session_a": [2]}
        assert journal.pending("session_a", [2, 3]) == [2, 3]
        assert journal.folder("session_a").failures == {}

    def test_an_import_clears_the_failures(self, tmp_path: Path):
        journal = watch_rsync.Journal(tmp_path / "journal.json", DATASET, "robot:/rec")
        journal.record_failure("session_a", [7], {7: "70@1"})
        journal.mark_imported("session_a", [7], {7: "70@2"})
        assert journal.folder("session_a").failures == {}
        assert journal.pending("session_a", [7]) == []

    def test_failures_count_only_while_the_files_stay_the_same(self, tmp_path: Path):
        journal = watch_rsync.Journal(tmp_path / "journal.json", DATASET, "robot:/rec")
        # A video still being encoded: each attempt sees it larger, and none counts against it.
        for size in range(watch_rsync.MAX_IMPORT_ATTEMPTS + 1):
            assert journal.record_failure("session_a", [0], {0: f"{size}@1"}) == []
        assert journal.folder("session_a").failures == {0: 1}
        # A file that stays broken is given up.
        for _ in range(watch_rsync.MAX_IMPORT_ATTEMPTS - 2):
            assert journal.record_failure("session_a", [0], {0: f"{watch_rsync.MAX_IMPORT_ATTEMPTS}@1"}) == []
        assert journal.record_failure("session_a", [0], {0: f"{watch_rsync.MAX_IMPORT_ATTEMPTS}@1"}) == [0]

    def test_changed_files_are_found_and_forgotten(self, tmp_path: Path):
        journal = watch_rsync.Journal(tmp_path / "journal.json", DATASET, "robot:/rec")
        journal.mark_imported("session_a", [0, 1], {0: "10@1", 1: "11@1"})
        state = journal.folder("session_a")
        assert journal.changed("session_a", {0: "10@1", 1: "11@9"}, state.imported) == [1]

        journal.forget("session_a", [1])
        assert journal.pending("session_a", [0, 1]) == [1]
        assert journal.forget_imported() == 1
        assert journal.pending("session_a", [0, 1]) == [0, 1] and not journal.has_imported()


@needs_rsync
@needs_ffmpeg
class TestWatcher:
    def test_each_episode_is_imported_once_across_restarts(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror, lines = tmp_path / ACQUISITION, tmp_path / "mirror", Lines()
        episodes = _replay_into(v21_recording, acquisition)
        watcher = _watcher(str(acquisition), mirror, live_pixano, lines)

        assert watcher.run_cycle() == 0  # nothing recorded yet
        assert _records(live_pixano) == 0

        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
        assert watcher.run_cycle() == 1
        assert _records(live_pixano) == 1
        assert "creating 'robot_demo'" in lines.starting("importing")[0]
        assert watcher.run_cycle() == 0

        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[1])
        assert watcher.run_cycle() == 1
        assert _records(live_pixano) == len(RECORDED_EPISODES)
        assert "adding to 'robot_demo'" in lines.starting("importing")[1]

        restarted_lines = Lines()
        restarted = _watcher(str(acquisition), mirror, live_pixano, restarted_lines)
        assert restarted.run_cycle() == 0
        assert restarted_lines.lines == []
        assert _records(live_pixano) == len(RECORDED_EPISODES)
        assert restarted.journal.folder(ACQUISITION).imported == set(RECORDED_EPISODES)
        assert [line.split(":")[0] for line in lines.starting("seen")] == [
            f"seen {ACQUISITION} episode 0",
            f"seen {ACQUISITION} episode 1",
        ]
        assert len(lines.starting("copied")) == len(lines.starting("imported")) == len(RECORDED_EPISODES)
        assert all("1 record(s)" in line for line in lines.starting("imported"))

        client = pixano_http.PixanoClient(live_pixano.url)
        dataset = client.find_dataset(DATASET)
        assert dataset is not None
        records = client.list_records(dataset["id"])
        assert sorted(item["episode_index"] for item in records["items"]) == RECORDED_EPISODES

    def test_a_line_being_written_waits_for_its_end(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror, lines = tmp_path / ACQUISITION, tmp_path / "mirror", Lines()
        _replay_all(v21_recording, acquisition)
        episodes_file = acquisition / lerobot_folder.V2_EPISODES_PATH
        whole = episodes_file.read_bytes()
        first, second = whole.splitlines(keepends=True)
        episodes_file.write_bytes(first + second[: len(second) // 2])
        watcher = _watcher(str(acquisition), mirror, live_pixano, lines)

        assert watcher.run_cycle() == 1
        assert watcher.journal.folder(ACQUISITION).imported == {0}
        assert lines.starting("waiting")[0].startswith(f"waiting {ACQUISITION}: the last line of meta/episodes.jsonl")

        episodes_file.write_bytes(whole)
        assert watcher.run_cycle() == 1
        assert _records(live_pixano) == len(RECORDED_EPISODES)

    def test_a_busy_dataset_is_retried(self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path):
        acquisition, mirror, lines = tmp_path / ACQUISITION, tmp_path / "mirror", Lines()
        episodes = _replay_into(v21_recording, acquisition)
        watcher = _watcher(str(acquisition), mirror, live_pixano, lines)
        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
        assert watcher.run_cycle() == 1

        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[1])
        with dataset_mutation_lock(live_pixano.library / DATASET):
            assert watcher.run_cycle() == 0
        assert lines.starting("busy")
        assert watcher.journal.pending(ACQUISITION, RECORDED_EPISODES) == [1]
        assert watcher.journal.folder(ACQUISITION).failures == {}

        assert watcher.run_cycle() == 1
        assert _records(live_pixano) == len(RECORDED_EPISODES)

    def test_an_import_interrupted_by_a_pixano_restart_is_submitted_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        _replay_all(v21_recording, acquisition)
        watcher = _watcher(str(acquisition), tmp_path / "mirror", live_pixano, lines)
        # The watcher submitted a job, then Pixano restarted: its boot hook turned the job interrupted.
        store = JobStore.for_data_dir(live_pixano.data_dir)
        job = store.create_job("import", dataset=DATASET)
        assert store.mark_interrupted_on_boot(pid_check=lambda pid: False) == [job.id]
        watcher.journal.in_flight = watch_rsync.InFlight(
            job_id=job.id, folder=ACQUISITION, episodes=RECORDED_EPISODES, mode="create", submitted_at=time.time()
        )
        watcher.journal.save()

        assert watcher.run_cycle() == len(RECORDED_EPISODES)
        assert lines.starting("interrupted")[0].startswith(f"interrupted {ACQUISITION} episodes 0, 1")
        assert watcher.journal.folder(ACQUISITION).failures == {}
        assert _records(live_pixano) == len(RECORDED_EPISODES)

    def test_a_create_that_finds_the_dataset_adds_to_it_and_a_dataset_gone_is_created_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        # The library holds robot_demo/, whose display name is not the one the watcher is given.
        info = lerobot_folder.read_info(v21_recording)
        create_empty_dataset.create_empty_dataset(live_pixano.data_dir, DATASET, info)
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        episodes = _replay_into(v21_recording, acquisition)
        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
        watcher = _watcher(str(acquisition), tmp_path / "mirror", live_pixano, lines, DATASET_OTHER_DISPLAY_NAME)

        assert watcher.run_cycle() == 0
        assert lines.starting("exists")
        assert watcher.journal.force_add
        assert watcher.run_cycle() == 1
        assert _records(live_pixano) == 1

        # Someone deletes the dataset: the add finds nothing, and the dataset is created again, with every
        # episode, the one imported into the deleted dataset included.
        shutil.rmtree(live_pixano.library / DATASET)
        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[1])
        cycles = [watcher.run_cycle() for _ in range(len(RECORDED_EPISODES) + 1)]

        assert sum(cycles) == len(RECORDED_EPISODES)
        assert lines.starting("missing")
        assert not watcher.journal.force_add
        assert watcher.journal.folder(ACQUISITION).failures == {}
        assert _records(live_pixano, DATASET_OTHER_DISPLAY_NAME) == len(RECORDED_EPISODES)

    def test_a_dataset_deleted_while_the_watcher_was_stopped_gets_every_episode_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror = tmp_path / ACQUISITION, tmp_path / "mirror"
        _replay_all(v21_recording, acquisition)
        assert _watcher(str(acquisition), mirror, live_pixano, Lines()).run_cycle() == len(RECORDED_EPISODES)

        shutil.rmtree(live_pixano.library / DATASET)
        lines = Lines()
        assert _watcher(str(acquisition), mirror, live_pixano, lines).run_cycle() == len(RECORDED_EPISODES)
        assert lines.starting("missing")[0].startswith(f"missing '{DATASET}' is not in Pixano any more")
        assert _records(live_pixano) == len(RECORDED_EPISODES)

    def test_a_dataset_created_anew_under_its_name_gets_every_episode_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror = tmp_path / ACQUISITION, tmp_path / "mirror"
        _replay_all(v21_recording, acquisition)
        assert _watcher(str(acquisition), mirror, live_pixano, Lines()).run_cycle() == len(RECORDED_EPISODES)

        shutil.rmtree(live_pixano.library / DATASET)
        create_empty_dataset.create_empty_dataset(live_pixano.data_dir, DATASET, lerobot_folder.read_info(acquisition))
        lines = Lines()
        assert _watcher(str(acquisition), mirror, live_pixano, lines).run_cycle() == len(RECORDED_EPISODES)
        assert lines.starting("replaced")[0].startswith(f"replaced '{DATASET}' was created anew")
        assert _records(live_pixano) == len(RECORDED_EPISODES)

    def test_a_folder_recorded_again_under_its_name_replaces_its_episodes(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        second = _recorded_for(v21_recording, tmp_path / "second-recording", OTHER_TASK)
        _replay_all(v21_recording, acquisition)
        _age(acquisition, RECORDED_EARLIER_SECONDS)
        watcher = _watcher(str(acquisition), tmp_path / "mirror", live_pixano, lines)
        assert watcher.run_cycle() == len(RECORDED_EPISODES)
        first_task = _tasks_by_episode(live_pixano)[0]

        # The operator deletes the folder and records again under its name, while the watcher runs.
        shutil.rmtree(acquisition)
        assert watcher.run_cycle() == 0
        episodes = _replay_into(second, acquisition)
        assert watcher.run_cycle() == 0
        # The copy forgot the old episode list: nothing of the old recording is taken for new.
        assert lerobot_folder.list_complete_episodes(watcher.mirror_root).episodes == ()
        assert lines.starting("warning")[-1].startswith(f"warning {ACQUISITION} no longer lists episodes 0, 1,")

        simulate_acquisition.replay_episode(second, acquisition, episodes[0])
        assert watcher.run_cycle() == 1
        assert lines.starting("recorded again")[0].startswith(f"recorded again {ACQUISITION} episodes 0:")
        assert lines.starting("warning")[-1].startswith(f"warning {ACQUISITION} no longer lists episodes 1,")
        assert _tasks_by_episode(live_pixano) == {0: [OTHER_TASK], 1: first_task}
        assert _records(live_pixano) == len(RECORDED_EPISODES)

        simulate_acquisition.replay_episode(second, acquisition, episodes[1])
        assert watcher.run_cycle() == 1
        assert _tasks_by_episode(live_pixano) == {index: [OTHER_TASK] for index in RECORDED_EPISODES}
        assert watcher.run_cycle() == 0
        assert len(lines.starting("warning")) == len(RECORDED_EPISODES)

    def test_a_restart_after_a_folder_was_recorded_again_imports_the_new_recording(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror = tmp_path / ACQUISITION, tmp_path / "mirror"
        second = _recorded_for(v21_recording, tmp_path / "second-recording", OTHER_TASK)
        _replay_all(v21_recording, acquisition)
        _age(acquisition, RECORDED_EARLIER_SECONDS)
        assert _watcher(str(acquisition), mirror, live_pixano, Lines()).run_cycle() == len(RECORDED_EPISODES)

        # Recorded again under the same name while the watcher was stopped; the journal is kept.
        shutil.rmtree(acquisition)
        _replay_all(second, acquisition)
        lines = Lines()
        assert _watcher(str(acquisition), mirror, live_pixano, lines).run_cycle() == len(RECORDED_EPISODES)

        assert lines.starting("recorded again")[0].startswith(f"recorded again {ACQUISITION} episodes 0, 1:")
        assert _tasks_by_episode(live_pixano) == {index: [OTHER_TASK] for index in RECORDED_EPISODES}

    def test_an_episode_recorded_again_shorter_is_imported_with_a_warning(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror = tmp_path / ACQUISITION, tmp_path / "mirror"
        _replay_all(v21_recording, acquisition)
        first = _watcher(str(acquisition), mirror, live_pixano, Lines())
        assert first.run_cycle() == len(RECORDED_EPISODES)
        # As if episode 0 had first been recorded longer, from other files.
        state = first.journal.folder(ACQUISITION)
        state.lengths[0] = RECORDED_FRAMES + SHORTER_BY_FRAMES
        state.files[0] = lerobot_folder.SIGNATURE_MISSING_FILE
        first.journal.save()

        lines = Lines()
        assert _watcher(str(acquisition), mirror, live_pixano, lines).run_cycle() == 1
        assert lines.starting("recorded again")[0].startswith(f"recorded again {ACQUISITION} episodes 0:")
        assert lines.starting("warning")[0].startswith(
            f"warning {ACQUISITION} episode 0 was recorded again shorter ({RECORDED_FRAMES} frames, "
            f"{RECORDED_FRAMES + SHORTER_BY_FRAMES} in Pixano): its record keeps the last {SHORTER_BY_FRAMES} frames"
        )

    def test_starting_over_with_the_mirror_kept_imports_nothing_of_the_old_recording(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror = tmp_path / ACQUISITION, tmp_path / "mirror"
        _replay_all(v21_recording, acquisition)
        watcher = _watcher(str(acquisition), mirror, live_pixano, Lines())
        assert watcher.run_cycle() == len(RECORDED_EPISODES)

        # The dataset and the journal are deleted, the mirror kept; the robot starts a new recording.
        shutil.rmtree(live_pixano.library / DATASET)
        watcher.journal.path.unlink()
        shutil.rmtree(acquisition)
        _replay_into(v21_recording, acquisition)
        lines = Lines()

        assert _watcher(str(acquisition), mirror, live_pixano, lines).run_cycle() == 0
        assert not lines.starting("importing")
        assert pixano_http.PixanoClient(live_pixano.url).find_dataset(DATASET) is None

    def test_a_job_in_flight_at_a_restart_is_settled_not_imported_again(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        acquisition, mirror, lines = tmp_path / ACQUISITION, tmp_path / "mirror", Lines()
        _replay_all(v21_recording, acquisition)
        first = _watcher(str(acquisition), mirror, live_pixano, Lines())
        first.rsync.sync_meta(first.source, first.mirror_root)
        first.rsync.sync_episode_files(first.source, first.mirror_root)
        # The watcher stopped right after submitting: the journal holds the job, not its outcome.
        client = pixano_http.PixanoClient(live_pixano.url)
        job = client.start_import(
            pixano_http.build_import_request(
                str(first.mirror_root), DATASET, mode="create", namespace=ACQUISITION, episodes=RECORDED_EPISODES
            )
        )
        first.journal.in_flight = watch_rsync.InFlight(
            job_id=job["job_id"], folder=ACQUISITION, episodes=RECORDED_EPISODES, mode="create", submitted_at=0.0
        )
        first.journal.save()

        restarted = _watcher(str(acquisition), mirror, live_pixano, lines)
        assert restarted.run_cycle() == 0
        assert restarted.journal.folder(ACQUISITION).imported == set(RECORDED_EPISODES)
        assert restarted.journal.in_flight is None
        assert len(lines.starting("imported")) == 1 and not lines.starting("importing")
        assert _records(live_pixano) == len(RECORDED_EPISODES)

    def test_a_parent_folder_of_sessions(self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path):
        sessions, lines = tmp_path / "sessions", Lines()
        for session in ("session_a", "session_b"):
            shutil.copytree(v21_recording, sessions / session)
        watcher = _watcher(str(sessions), tmp_path / "mirror", live_pixano, lines)

        assert watcher.run_cycle() == 2 * len(RECORDED_EPISODES)
        assert _records(live_pixano) == 2 * len(RECORDED_EPISODES)
        assert (tmp_path / "mirror" / "sessions" / "session_b" / lerobot_folder.INFO_PATH).is_file()
        assert sorted(watcher.journal.folders) == ["session_a", "session_b"]
        # Only meta/, data/ and videos/ are copied.
        assert sorted(path.name for path in (tmp_path / "mirror" / "sessions" / "session_a").iterdir()) == [
            "data",
            "meta",
            "videos",
        ]

    def test_a_broken_session_does_not_stop_the_others(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        sessions, lines = tmp_path / "sessions", Lines()
        for session in ("session_a", "session_b"):
            shutil.copytree(v21_recording, sessions / session)
        # A crash in the middle of a line, then an append by a resumed recording: a complete line is corrupt.
        episodes_file = sessions / "session_a" / lerobot_folder.V2_EPISODES_PATH
        episodes_file.write_bytes(b'{"episode_index": 0, "tas\n' + episodes_file.read_bytes())
        watcher = _watcher(str(sessions), tmp_path / "mirror", live_pixano, lines)

        assert watcher.run_cycle() == len(RECORDED_EPISODES)
        assert watcher.cycle_errors == 1
        assert lines.starting("error")[0].startswith("error session_a: ")
        assert watcher.journal.folder("session_b").imported == set(RECORDED_EPISODES)
        assert watcher.run_cycle() == 0
        assert len(lines.starting("error")) == 1

    def test_a_remote_source_over_the_ssh_command(self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path):
        fake_ssh = tmp_path / "fake_ssh"
        fake_ssh.write_text(FAKE_SSH, encoding="utf-8")
        fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)
        rsync = watch_rsync.Rsync(rsh=f"{fake_ssh} -o BatchMode=yes -o ConnectTimeout=10")
        watcher = _watcher(f"robot:{v21_recording}", tmp_path / "mirror", live_pixano, Lines(), rsync=rsync)

        assert watcher.source.is_remote
        assert watcher.run_cycle() == len(RECORDED_EPISODES)
        assert (tmp_path / "mirror" / V21_NAME / lerobot_folder.INFO_PATH).is_file()
        assert _records(live_pixano) == len(RECORDED_EPISODES)

    def test_a_v3_recording_waits_for_its_finalize(self, live_pixano: LivePixano, v30_recording: Path, tmp_path: Path):
        lines = Lines()
        episodes_file = v30_recording / "meta/episodes/chunk-000/file-000.parquet"
        finalized = episodes_file.read_bytes()
        episodes_file.write_bytes(finalized[:-PARQUET_TAIL_BYTES])
        watcher = _watcher(str(v30_recording), tmp_path / "mirror", live_pixano, lines)

        assert watcher.run_cycle() == 0
        assert "cannot be read yet" in lines.starting("waiting")[0]

        episodes_file.write_bytes(finalized)
        assert watcher.run_cycle() == len(RECORDED_EPISODES)
        assert _records(live_pixano) == len(RECORDED_EPISODES)
        assert watcher.journal.folder(V30_NAME).imported == set(RECORDED_EPISODES)
        # The episodes share their files: none is taken for recorded again at the next look.
        restarted_lines = Lines()
        assert _watcher(str(v30_recording), tmp_path / "mirror", live_pixano, restarted_lines).run_cycle() == 0
        assert restarted_lines.lines == []

    def test_a_broken_episode_is_given_up_and_the_others_go_on(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        lines = Lines()
        broken = lerobot_folder.list_complete_episodes(v21_recording).episodes[1]
        (v21_recording / broken.files[-1]).write_bytes(b"not a video")
        watcher = _watcher(str(v21_recording), tmp_path / "mirror", live_pixano, lines)

        imported = sum(watcher.run_cycle() for _ in range(watch_rsync.MAX_IMPORT_ATTEMPTS + 1))

        assert imported == 1
        assert watcher.journal.folder(V21_NAME).imported == {0}
        assert watcher.journal.folder(V21_NAME).given_up == {1}
        assert lines.starting("giving")[0].startswith(f"giving up {V21_NAME} episodes 1")
        assert watcher.run_cycle() == 0
        assert _records(live_pixano) == 1

    def test_a_video_still_being_encoded_is_retried_without_counting(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        # LeRobot with batch_encoding_size > 1 lists an episode, then encodes its videos in place.
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        episodes = _replay_into(v21_recording, acquisition)
        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
        video = acquisition / episodes[0].files[-1]
        encoded = video.read_bytes()
        watcher = _watcher(str(acquisition), tmp_path / "mirror", live_pixano, lines)

        for fraction in PARTIAL_WRITE_FRACTIONS:
            video.write_bytes(encoded[: int(len(encoded) * fraction)])
            assert watcher.run_cycle() == 0
        assert len(lines.starting("error")) == len(PARTIAL_WRITE_FRACTIONS)
        assert not lines.starting("giving")
        assert watcher.journal.folder(ACQUISITION).failures == {0: 1}

        video.write_bytes(encoded)
        assert watcher.run_cycle() == 1
        assert _records(live_pixano) == 1
        # ffprobe's message spans several lines: each event stays on one.
        assert all("\n" not in line for line in lines.lines)

    def test_an_unreachable_pixano_is_reported_once_and_retried(self, v21_recording: Path, tmp_path: Path):
        lines = Lines()
        watcher = watch_rsync.Watcher(
            watch_rsync.Source.parse(str(v21_recording)),
            tmp_path / "mirror",
            pixano_http.PixanoClient(f"http://127.0.0.1:{_free_port()}"),
            DATASET,
            emit=lines,
        )
        assert watcher.run_cycle() == 0
        assert watcher.run_cycle() == 0
        assert len(lines.starting("error")) == 1
        assert "does not answer" in lines.starting("error")[0]
        assert watcher.journal.pending(V21_NAME, RECORDED_EPISODES) == RECORDED_EPISODES

    def test_a_recording_not_started_yet_is_reported_once(self, tmp_path: Path):
        lines = Lines()
        watcher = watch_rsync.Watcher(
            watch_rsync.Source.parse(str(tmp_path / "not-started")),
            tmp_path / "mirror",
            pixano_http.PixanoClient(f"http://127.0.0.1:{_free_port()}"),
            DATASET,
            emit=lines,
        )
        assert watcher.run_cycle() == 0
        assert watcher.run_cycle() == 0
        assert len(lines.starting("error")) == 1
        assert lines.starting("error")[0].startswith(f"error copying meta/ of {tmp_path / 'not-started'} failed")

    def test_files_listed_but_not_written_yet_wait_quietly(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path
    ):
        # LeRobot with batch_encoding_size > 1 lists an episode before encoding its videos.
        acquisition, lines = tmp_path / ACQUISITION, Lines()
        episodes = _replay_into(v21_recording, acquisition)
        simulate_acquisition.replay_episode(v21_recording, acquisition, episodes[0])
        video = acquisition / episodes[0].files[-1]
        encoded = video.read_bytes()
        video.unlink()
        watcher = _watcher(str(acquisition), tmp_path / "mirror", live_pixano, lines)

        assert watcher.run_cycle() == 0
        assert watcher.run_cycle() == 0
        assert len(lines.starting("waiting")) == 1
        assert "1 file(s) not copied yet" in lines.starting("waiting")[0]

        video.write_bytes(encoded)
        assert watcher.run_cycle() == 1
        assert _records(live_pixano) == 1

    def test_the_command_line_runs_one_cycle(
        self, live_pixano: LivePixano, v21_recording: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ):
        arguments = ["--source", str(v21_recording), "--mirror", str(tmp_path / "mirror"), "--pixano", live_pixano.url]
        arguments += ["--dataset", DATASET, "--once"]
        assert watch_rsync.main(arguments) == 0
        assert _records(live_pixano) == len(RECORDED_EPISODES)
        assert watch_rsync.main([*arguments, "--retry-given-up"]) == 0
        output = capsys.readouterr().out
        assert output.count(" imported ") == 1
        assert "retrying" not in output


@needs_rsync
def test_once_fails_when_the_cycle_met_an_error(tmp_path: Path, capsys: pytest.CaptureFixture):
    arguments = ["--source", str(tmp_path / "not-started"), "--mirror", str(tmp_path / "mirror")]
    arguments += ["--pixano", f"http://127.0.0.1:{_free_port()}", "--dataset", DATASET, "--once"]
    assert watch_rsync.main(arguments) == watch_rsync.FAILED_ONCE_EXIT_CODE
    assert "error copying meta/" in capsys.readouterr().out
