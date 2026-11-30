# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""The rehearsal simulator: a replay writes episodes in LeRobot's order; a recording uses LeRobot itself."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import lerobot_folder
import pytest
import simulate_acquisition
from conftest import KIT_DIR, RECORDED_EPISODES

from pixano.datasets.io.formats.lerobot.layout import parse_layout


# The Python of an environment where LeRobot is installed, to test the recorder (skipped when unset).
LEROBOT_PYTHON_VARIABLE = "PIXANO_DEMO_LEROBOT_PYTHON"
RECORDER_TIMEOUT_SECONDS = 600
RECORD_EPISODES = 2
RECORD_FPS = 10
RECORD_WIDTH = 128
RECORD_HEIGHT = 96
# The end of the recorder's error output a failed assertion shows.
STDERR_TAIL_CHARS = 2000
BATCH_ENCODING_SIZE = 2
LEROBOT_VERSION_PROBE = "from lerobot.datasets.lerobot_dataset import CODEBASE_VERSION; print(CODEBASE_VERSION)"


def _info(folder: Path) -> dict:
    return json.loads((folder / lerobot_folder.INFO_PATH).read_text(encoding="utf-8"))


def test_a_replay_starts_with_no_episode(v21_recording: Path, tmp_path: Path):
    target = tmp_path / "acq-out"
    _, episodes = simulate_acquisition.start_replay(v21_recording, target)

    assert [episode.index for episode in episodes] == RECORDED_EPISODES
    info = _info(target)
    assert (info["total_episodes"], info["total_frames"], info["splits"]) == (0, 0, {})
    assert info["features"] == _info(v21_recording)["features"]
    assert lerobot_folder.list_complete_episodes(target).episodes == ()
    assert (target / simulate_acquisition.V2_TASKS_PATH).is_file()


def test_a_replayed_episode_has_its_files_before_its_line(v21_recording: Path, tmp_path: Path):
    target = tmp_path / "acq-out"
    _, episodes = simulate_acquisition.start_replay(v21_recording, target)

    simulate_acquisition.replay_episode(v21_recording, target, episodes[0])

    listing = lerobot_folder.list_complete_episodes(target)
    assert listing.indexes == [0]
    assert lerobot_folder.missing_files(target, listing.episodes[0]) == []
    episodes_line = (target / lerobot_folder.V2_EPISODES_PATH).stat().st_mtime_ns
    assert all((target / relative).stat().st_mtime_ns <= episodes_line for relative in episodes[0].files)
    info = _info(target)
    assert (info["total_episodes"], info["total_frames"]) == (1, episodes[0].length)
    assert info["splits"] == {"train": "0:1"}
    assert len((target / simulate_acquisition.V2_EPISODES_STATS_PATH).read_text().splitlines()) == 1

    simulate_acquisition.replay_episode(v21_recording, target, episodes[1])
    assert [episode.index for episode in parse_layout(target).episodes] == RECORDED_EPISODES
    assert _info(target)["total_episodes"] == len(RECORDED_EPISODES)


def test_a_replay_refuses_a_v3_source_or_an_existing_target(v21_recording: Path, v30_recording: Path, tmp_path: Path):
    with pytest.raises(simulate_acquisition.SimulationError, match="v3.0"):
        simulate_acquisition.start_replay(v30_recording, tmp_path / "out")
    with pytest.raises(simulate_acquisition.SimulationError, match="exists already"):
        simulate_acquisition.start_replay(v21_recording, v30_recording)


def test_the_command_line_replays_every_episode(v21_recording: Path, tmp_path: Path, capsys: pytest.CaptureFixture):
    target = tmp_path / "acq-out"
    assert simulate_acquisition.main(["--replay", str(v21_recording), "--to", str(target), "--every", "0"]) == 0
    assert lerobot_folder.list_complete_episodes(target).indexes == RECORDED_EPISODES
    assert capsys.readouterr().out.count("saved episode") == len(RECORDED_EPISODES)


needs_lerobot = pytest.mark.skipif(
    not os.environ.get(LEROBOT_PYTHON_VARIABLE), reason=f"set {LEROBOT_PYTHON_VARIABLE} to a Python with LeRobot"
)


def _record(target: Path, episodes: int, *options: str) -> subprocess.CompletedProcess:
    """Run the recorder with the LeRobot environment's Python, frames as fast as possible."""
    command = [
        os.environ[LEROBOT_PYTHON_VARIABLE],
        str(KIT_DIR / "simulate_acquisition.py"),
        "--record",
        "--to",
        str(target),
        "--every",
        "0",
        "--episodes",
        str(episodes),
        "--episode-seconds",
        "1",
        "--fps",
        str(RECORD_FPS),
        "--width",
        str(RECORD_WIDTH),
        "--height",
        str(RECORD_HEIGHT),
        "--no-realtime",
        *options,
    ]
    return subprocess.run(command, capture_output=True, text=True, timeout=RECORDER_TIMEOUT_SECONDS)


@needs_lerobot
def test_the_recorder_writes_a_folder_pixano_reads(tmp_path: Path):
    target = tmp_path / "recorded"
    completed = _record(target, RECORD_EPISODES)

    assert completed.returncode == 0, completed.stderr[-STDERR_TAIL_CHARS:]
    assert completed.stdout.count("saved episode") == RECORD_EPISODES
    listing = lerobot_folder.list_complete_episodes(target)
    assert listing.indexes == list(range(RECORD_EPISODES))
    assert all(episode.length == RECORD_FPS for episode in listing.episodes)
    assert [episode.index for episode in parse_layout(target).episodes] == listing.indexes


def _lerobot_codebase_version() -> str:
    """The layout version the LeRobot environment's library writes."""
    completed = subprocess.run(
        [os.environ[LEROBOT_PYTHON_VARIABLE], "-c", LEROBOT_VERSION_PROBE],
        capture_output=True,
        text=True,
        timeout=RECORDER_TIMEOUT_SECONDS,
        check=True,
    )
    return completed.stdout.strip().splitlines()[-1]


@needs_lerobot
def test_the_recorder_encodes_videos_in_batches_and_the_last_ones_at_the_end(tmp_path: Path):
    # One batch, then one episode left over when the recording stops.
    target = tmp_path / "recorded"
    episodes = BATCH_ENCODING_SIZE + 1
    completed = _record(target, episodes, "--batch-encoding-size", str(BATCH_ENCODING_SIZE))
    if _lerobot_codebase_version().startswith(lerobot_folder.V3_PREFIX):
        # LeRobot v3 fails at its first batch: the recorder refuses before it creates anything.
        assert completed.returncode != 0
        assert "rehearsed with the v2.x library" in completed.stderr
        assert not target.exists()
        return

    assert completed.returncode == 0, completed.stderr[-STDERR_TAIL_CHARS:]
    listing = lerobot_folder.list_complete_episodes(target)
    assert listing.indexes == list(range(episodes))
    assert all(lerobot_folder.missing_files(target, episode) == [] for episode in listing.episodes)
    assert [episode.index for episode in parse_layout(target).episodes] == listing.indexes
