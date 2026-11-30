# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Rehearse an acquisition without the robot: write a LeRobot folder episode by episode, as a robot does.

Two ways:

- ``--replay <LeRobot v2.x folder> --to <new folder> --every <seconds>`` replays the episodes of an
  existing recording. For each one, in LeRobot's own order: the episode's files first (data parquet, one
  video per camera), then meta/info.json updated, then the episode's line appended to meta/episodes.jsonl
  (and its statistics line). Standard library only.
- ``--record --to <new folder> --every <seconds>`` records with the real LeRobot library, as an acquisition
  program does: ``LeRobotDataset.create`` with two cameras and float state and action, frames added in real
  time with ``add_frame``, then ``save_episode``. The images are synthetic moving patterns. v3 layouts need
  ``finalize`` at the end, which the recorder calls; ``--finalize-each-episode`` finalizes after every
  episode and resumes, so that each episode's metadata is readable as soon as it is saved.
  ``--batch-encoding-size N`` records as LeRobot's ``batch_encoding_size`` does: each episode listed at
  once, its videos encoded later, N episodes together. Run it with the Python of an environment where
  LeRobot is installed.

Each saved episode prints one line with the time it was saved, to measure how long Pixano takes to show it.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import lerobot_folder


DEFAULT_PERIOD_SECONDS = 15.0
DEFAULT_EPISODES = 5
DEFAULT_EPISODE_SECONDS = 3.0
DEFAULT_FPS = 30
DEFAULT_WIDTH = 320
DEFAULT_HEIGHT = 240
DEFAULT_TASK = "Pick the cube and place it in the box"
DEFAULT_REPO_ID = "pixano/acquisition-rehearsal"
DEFAULT_ROBOT_TYPE = "rehearsal_arm"
DEFAULT_IMAGE_WRITER_THREADS = 4
# LeRobot's own default: each episode's videos are encoded as it is saved.
DEFAULT_BATCH_ENCODING_SIZE = 1
JOINTS = ("shoulder_pan", "shoulder_lift", "elbow", "wrist_flex", "wrist_roll", "gripper")
CAMERAS = ("front", "wrist")
CAMERA_KEY_PREFIX = "observation.images."
STATE_KEY = "observation.state"
ACTION_KEY = "action"
RGB_CHANNELS = 3
PIXEL_MAX = 255
# One sweep of the moving patterns, and the size of the moving shape, relative to the image.
PATTERN_PERIOD_SECONDS = 2.0
SHAPE_SIZE_RATIO = 0.2
SWEEP_CENTER_RATIO = 0.5
SWEEP_AMPLITUDE_RATIO = 0.35
# The background tint moves by this much per episode, so that consecutive episodes look different.
TINT_STEP_PER_EPISODE = 47
ACTION_LEAD_SECONDS = 0.1
JSON_INDENT = 4

V2_TASKS_PATH = "meta/tasks.jsonl"
V2_EPISODES_STATS_PATH = "meta/episodes_stats.jsonl"


class SimulationError(Exception):
    """The simulation cannot run with these arguments."""


def log(message: str) -> None:
    """Print one timestamped line."""
    print(f"{datetime.now().isoformat(sep=' ', timespec='seconds')} {message}", flush=True)


# ----------------------------------------------------------------------
# Replay (standard library only)
# ----------------------------------------------------------------------


def start_replay(source: Path, target: Path) -> tuple[dict[str, Any], list[lerobot_folder.Episode]]:
    """Create the replay folder with its metadata and no episode; return the source's info and episodes.

    meta/info.json is the source's with its counters at zero, as ``LeRobotDataset.create`` writes it, and
    meta/tasks.jsonl is copied whole.

    Raises:
        SimulationError: The source is not a LeRobot v2.x folder, or the target exists already.
    """
    source_info = lerobot_folder.read_info(source)
    if lerobot_folder.layout_family(source_info) != lerobot_folder.V2_PREFIX:
        raise SimulationError(
            f"{source} is LeRobot {lerobot_folder.codebase_version(source_info)}: replay reads v2.x folders."
        )
    if target.exists():
        raise SimulationError(f"{target} exists already: replay writes a new folder, as LeRobot does.")
    episodes = list(lerobot_folder.list_complete_episodes(source, source_info).episodes)
    info = {
        **source_info,
        "total_episodes": 0,
        "total_frames": 0,
        "total_videos": 0,
        "total_chunks": 0,
        "splits": {},
    }
    _write_json(target / lerobot_folder.INFO_PATH, info)
    if (source / V2_TASKS_PATH).is_file():
        shutil.copyfile(source / V2_TASKS_PATH, target / V2_TASKS_PATH)
    return source_info, episodes


def replay_episode(source: Path, target: Path, episode: lerobot_folder.Episode) -> None:
    """Write one episode of the source into the replay folder, in the order LeRobot's save_episode does.

    Its files first, then meta/info.json, then its meta/episodes.jsonl line, then its statistics line.
    """
    for relative in episode.files:
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        # A fresh copy, written in place like LeRobot writes, with the time of the replay.
        shutil.copyfile(source / relative, destination)

    info = lerobot_folder.read_info(target)
    keys = lerobot_folder.video_keys(info)
    chunks_size = int(info.get("chunks_size") or lerobot_folder.V2_DEFAULT_CHUNKS_SIZE)
    info["total_episodes"] = int(info.get("total_episodes", 0)) + 1
    info["total_frames"] = int(info.get("total_frames", 0)) + episode.length
    info["total_chunks"] = max(int(info.get("total_chunks", 0)), episode.index // chunks_size + 1)
    info["total_videos"] = int(info.get("total_videos", 0)) + len(keys)
    info["splits"] = {"train": f"0:{info['total_episodes']}"}
    _write_json(target / lerobot_folder.INFO_PATH, info)

    _append_line(
        target / lerobot_folder.V2_EPISODES_PATH, _source_line(source / lerobot_folder.V2_EPISODES_PATH, episode)
    )
    stats_line = _source_line(source / V2_EPISODES_STATS_PATH, episode)
    if stats_line is not None:
        _append_line(target / V2_EPISODES_STATS_PATH, stats_line)


def replay(source: Path, target: Path, period_seconds: float) -> None:
    """Replay every episode of ``source`` into ``target``, one every ``period_seconds``."""
    _, episodes = start_replay(source, target)
    log(f"replaying {len(episodes)} episode(s) of {source} into {target}, one every {period_seconds:g} s")
    started = time.monotonic()
    for ordinal, episode in enumerate(episodes):
        _sleep_until(started + ordinal * period_seconds)
        replay_episode(source, target, episode)
        log(f"saved episode {episode.index} at {time.time():.3f} ({episode.length} frames, replayed)")
    log("replay finished")


def _source_line(path: Path, episode: lerobot_folder.Episode) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    rows, _ = lerobot_folder.parse_jsonl(path.read_bytes(), source=str(path))
    return next((row for row in rows if int(row.get("episode_index", -1)) == episode.index), None)


def _append_line(path: Path, row: dict[str, Any] | None) -> None:
    if row is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    # In place, as LeRobot's write_info does: a reader may see the file cut short meanwhile.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=JSON_INDENT, ensure_ascii=False)


def _sleep_until(deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)


# ----------------------------------------------------------------------
# Record (the real LeRobot library)
# ----------------------------------------------------------------------


def record_features(width: int, height: int) -> dict[str, dict[str, Any]]:
    """The features of the rehearsal robot: two cameras stored as videos, a joint state and an action."""
    camera = {"dtype": "video", "shape": (height, width, RGB_CHANNELS), "names": ["height", "width", "channels"]}
    joints = {"dtype": "float32", "shape": (len(JOINTS),), "names": list(JOINTS)}
    return {
        **{f"{CAMERA_KEY_PREFIX}{name}": dict(camera) for name in CAMERAS},
        STATE_KEY: dict(joints),
        ACTION_KEY: dict(joints),
    }


def synthetic_frame(np: Any, width: int, height: int, seconds: float, episode_index: int) -> dict[str, Any]:
    """One frame of the rehearsal robot at ``seconds`` into an episode: moving images, state and action.

    The front camera shows a square sweeping left and right, the wrist camera a disc going up and down,
    each over a gradient whose tint changes with the episode, so that episodes look different.
    """
    phase = 2 * math.pi * seconds / PATTERN_PERIOD_SECONDS
    rows, columns = np.mgrid[0:height, 0:width]
    tint = (episode_index * TINT_STEP_PER_EPISODE) % (PIXEL_MAX + 1)
    background = np.stack(
        [
            (columns * PIXEL_MAX // max(width - 1, 1)).astype(np.uint8),
            (rows * PIXEL_MAX // max(height - 1, 1)).astype(np.uint8),
            np.full((height, width), tint, dtype=np.uint8),
        ],
        axis=-1,
    )
    half = max(int(min(width, height) * SHAPE_SIZE_RATIO / 2), 1)

    front = background.copy()
    center_x = int((SWEEP_CENTER_RATIO + SWEEP_AMPLITUDE_RATIO * math.sin(phase)) * width)
    center_y = height // 2
    front[max(center_y - half, 0) : center_y + half, max(center_x - half, 0) : center_x + half] = PIXEL_MAX

    wrist = background[::-1].copy()
    disc_x = width // 2
    disc_y = int((SWEEP_CENTER_RATIO + SWEEP_AMPLITUDE_RATIO * math.cos(phase)) * height)
    wrist[(columns - disc_x) ** 2 + (rows - disc_y) ** 2 <= half**2] = (PIXEL_MAX, 0, 0)

    state = np.array([math.sin(phase + joint) for joint in range(len(JOINTS))], dtype=np.float32)
    action = np.array(
        [
            math.sin(phase + joint + 2 * math.pi * ACTION_LEAD_SECONDS / PATTERN_PERIOD_SECONDS)
            for joint in range(len(JOINTS))
        ],
        dtype=np.float32,
    )
    return {
        f"{CAMERA_KEY_PREFIX}{CAMERAS[0]}": front,
        f"{CAMERA_KEY_PREFIX}{CAMERAS[1]}": wrist,
        STATE_KEY: state,
        ACTION_KEY: action,
    }


def record(
    target: Path,
    *,
    period_seconds: float,
    episodes: int,
    episode_seconds: float,
    fps: int,
    width: int,
    height: int,
    task: str,
    repo_id: str,
    robot_type: str,
    finalize_each_episode: bool,
    realtime: bool = True,
    batch_encoding_size: int = DEFAULT_BATCH_ENCODING_SIZE,
) -> None:
    """Record ``episodes`` episodes into a new LeRobot folder with the installed LeRobot library.

    Episode k starts ``k * period_seconds`` after the first (at once if the previous one ran late); its
    frames are added at ``fps`` in real time, unless ``realtime`` is off. With ``batch_encoding_size`` above
    one, LeRobot lists each episode at once and encodes the videos of that many episodes together, later;
    the videos left at the end are encoded as LeRobot's own recording script does.
    """
    import numpy as np
    from lerobot.datasets.lerobot_dataset import CODEBASE_VERSION, LeRobotDataset

    is_v3 = str(CODEBASE_VERSION).startswith(lerobot_folder.V3_PREFIX)
    if finalize_each_episode and not is_v3:
        raise SimulationError("--finalize-each-episode is for the v3 library: v2.x writes each episode whole.")
    if is_v3 and batch_encoding_size > DEFAULT_BATCH_ENCODING_SIZE:
        # Seen with lerobot 0.7.0: _batch_save_episode_video reads meta.episodes, still None while the
        # episode metadata is buffered, and save_episode raises a TypeError at the first full batch.
        raise SimulationError(
            "--batch-encoding-size is rehearsed with the v2.x library: LeRobot v3 fails at its first batch "
            "while its episode metadata is still buffered."
        )
    if target.exists():
        raise SimulationError(f"{target} exists already: LeRobot records into a new folder.")
    dataset = LeRobotDataset.create(
        repo_id=repo_id,
        fps=fps,
        features=record_features(width, height),
        root=target,
        robot_type=robot_type,
        use_videos=True,
        image_writer_threads=DEFAULT_IMAGE_WRITER_THREADS,
        batch_encoding_size=batch_encoding_size,
    )
    frames_per_episode = max(int(round(episode_seconds * fps)), 1)
    log(
        f"recording {episodes} episode(s) of {frames_per_episode} frames with LeRobot {CODEBASE_VERSION} into "
        f"{target}, one every {period_seconds:g} s"
    )
    started = time.monotonic()
    for episode_index in range(episodes):
        _sleep_until(started + episode_index * period_seconds)
        episode_started = time.monotonic()
        for frame_index in range(frames_per_episode):
            if realtime:
                _sleep_until(episode_started + frame_index / fps)
            frame = synthetic_frame(np, width, height, frame_index / fps, episode_index)
            if is_v3:
                dataset.add_frame({**frame, "task": task})
            else:
                dataset.add_frame(frame, task=task)
        save_started = time.monotonic()
        dataset.save_episode()
        if finalize_each_episode:
            dataset.finalize()
            dataset = LeRobotDataset.resume(
                repo_id=repo_id,
                root=target,
                image_writer_threads=DEFAULT_IMAGE_WRITER_THREADS,
                batch_encoding_size=batch_encoding_size,
            )
        log(
            f"saved episode {episode_index} at {time.time():.3f} ({frames_per_episode} frames, "
            f"save took {time.monotonic() - save_started:.1f} s)"
        )
    if is_v3:
        # finalize() also encodes the videos a batch left (LeRobot's VideoEncodingManager relies on it).
        dataset.finalize()
        log(f"finalized at {time.time():.3f}")
    elif dataset.episodes_since_last_encoding > 0:
        # What LeRobot's VideoEncodingManager does when a recording stops in the middle of a batch.
        start_episode = dataset.num_episodes - dataset.episodes_since_last_encoding
        dataset.batch_encode_videos(start_episode, dataset.num_episodes)
        log(f"encoded the videos of episodes {start_episode} to {dataset.num_episodes - 1} at {time.time():.3f}")
    log("recording finished")


# ----------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--replay", type=Path, help="An existing LeRobot v2.x folder whose episodes to replay.")
    source.add_argument("--record", action="store_true", help="Record with the installed LeRobot library.")
    parser.add_argument("--to", type=Path, required=True, help="The new LeRobot folder to write.")
    parser.add_argument(
        "--every",
        type=float,
        default=DEFAULT_PERIOD_SECONDS,
        help=f"Seconds between two episodes (default {DEFAULT_PERIOD_SECONDS:g}).",
    )
    parser.add_argument("--episodes", type=int, default=DEFAULT_EPISODES, help="Record: how many episodes.")
    parser.add_argument(
        "--episode-seconds", type=float, default=DEFAULT_EPISODE_SECONDS, help="Record: seconds per episode."
    )
    parser.add_argument("--fps", type=int, default=DEFAULT_FPS, help="Record: frames per second.")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH, help="Record: image width.")
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT, help="Record: image height.")
    parser.add_argument("--task", default=DEFAULT_TASK, help="Record: the episodes' task.")
    parser.add_argument("--repo-id", default=DEFAULT_REPO_ID, help="Record: the LeRobot repo id.")
    parser.add_argument("--robot-type", default=DEFAULT_ROBOT_TYPE, help="Record: the robot type.")
    parser.add_argument(
        "--finalize-each-episode",
        action="store_true",
        help="Record, v3 only: finalize after each episode and resume, so each is readable when saved.",
    )
    parser.add_argument(
        "--no-realtime", action="store_true", help="Record: add frames as fast as possible (fixtures, tests)."
    )
    parser.add_argument(
        "--batch-encoding-size",
        type=int,
        default=DEFAULT_BATCH_ENCODING_SIZE,
        help="Record: encode the videos of this many episodes together, after listing them, as LeRobot's "
        f"batch_encoding_size does (default {DEFAULT_BATCH_ENCODING_SIZE}: each episode as it is saved).",
    )
    arguments = parser.parse_args(argv)
    try:
        if arguments.replay is not None:
            replay(arguments.replay, arguments.to, arguments.every)
        else:
            record(
                arguments.to,
                period_seconds=arguments.every,
                episodes=arguments.episodes,
                episode_seconds=arguments.episode_seconds,
                fps=arguments.fps,
                width=arguments.width,
                height=arguments.height,
                task=arguments.task,
                repo_id=arguments.repo_id,
                robot_type=arguments.robot_type,
                finalize_each_episode=arguments.finalize_each_episode,
                realtime=not arguments.no_realtime,
                batch_encoding_size=arguments.batch_encoding_size,
            )
    except (SimulationError, lerobot_folder.LeRobotFolderError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
