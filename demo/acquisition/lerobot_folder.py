# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Read a LeRobot dataset folder while an acquisition program writes it.

It answers four questions: which episodes are complete, which files each episode needs, which meta files
a copy brings first, and whether files were written again since a given moment (`files_signature`).
Standard library only (Python 3.10+), so that it also runs on the acquisition machine; pyarrow is imported
lazily, for the v3 layouts only, whose episode list is parquet.

Two folder shapes are accepted, since the acquisition software may write either:

- one LeRobot dataset: the folder holds ``meta/info.json``;
- a parent folder whose subfolders are LeRobot datasets, one per session.

What "complete" means depends on the layout:

- v2.x: an episode is complete once its line is in ``meta/episodes.jsonl``. LeRobot's ``save_episode``
  writes the episode's data parquet and videos first, then that line, so its files are on disk by then.
  A last line still being written (no newline yet, not valid JSON) is not an episode yet, and Pixano's
  importer fails on it: a copy must leave it out (`truncate_partial_last_line`).
- v3.x: an episode is complete once its row is in a readable ``meta/episodes`` parquet file. LeRobot keeps
  that file open while it records and writes its footer only when the file is closed (``finalize``, or a
  file rotation): until then the file cannot be read, and Pixano's importer, which reads every file of
  ``meta/episodes``, fails. The listing reports such files as unreadable.

The file paths follow the templates of ``meta/info.json``, as Pixano's LeRobot importer resolves them
(``src/pixano/datasets/io/formats/lerobot/layout.py``).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


META_DIR = "meta"
INFO_PATH = "meta/info.json"
V2_EPISODES_PATH = "meta/episodes.jsonl"
V3_EPISODES_DIR = "meta/episodes"
DATA_DIR = "data"
VIDEOS_DIR = "videos"

V2_PREFIX = "v2"
V3_PREFIX = "v3"
VIDEO_DTYPE = "video"

# The defaults Pixano's importer applies when meta/info.json leaves a template out.
V2_DEFAULT_CHUNKS_SIZE = 1000
V2_DEFAULT_DATA_PATH = "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet"
V2_DEFAULT_VIDEO_PATH = "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
V3_DEFAULT_DATA_PATH = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
V3_DEFAULT_VIDEO_PATH = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"

NEWLINE = b"\n"

# How `files_signature` writes the files: "<size>@<modification time>" each, or this word for a missing one.
SIGNATURE_SEPARATOR = ";"
SIGNATURE_MISSING_FILE = "missing"


class LeRobotFolderError(Exception):
    """The folder is not a LeRobot dataset, or its metadata is corrupt."""


class MetadataNotReadyError(LeRobotFolderError):
    """The metadata is being written: read it again a moment later."""


@dataclass(frozen=True)
class Episode:
    """One complete episode and the files an import of it reads.

    Attributes:
        index: The episode index, as LeRobot numbers it.
        length: Its number of frames.
        tasks: Its tasks, in natural language.
        files: The paths, relative to the dataset folder, of the files it needs: its data parquet, then one
            video per camera. In a v3 layout, several episodes share these files.
    """

    index: int
    length: int
    tasks: tuple[str, ...]
    files: tuple[str, ...]


@dataclass(frozen=True)
class EpisodeListing:
    """The complete episodes of a dataset folder, and what is not complete yet.

    Attributes:
        episodes: The complete episodes, by index.
        partial_line: v2.x: the last line of meta/episodes.jsonl was being written and is not counted.
        unreadable_files: v3.x: the meta/episodes parquet files that cannot be read yet, relative to the
            dataset folder. While there is one, Pixano cannot import the folder.
    """

    episodes: tuple[Episode, ...]
    partial_line: bool = False
    unreadable_files: tuple[str, ...] = ()

    @property
    def importable(self) -> bool:
        """Whether Pixano's importer can read the folder's episode metadata as it stands."""
        return not self.unreadable_files

    @property
    def indexes(self) -> list[int]:
        """The indexes of the complete episodes."""
        return [episode.index for episode in self.episodes]


def is_lerobot_dataset(folder: Path) -> bool:
    """Whether the folder is one LeRobot dataset (it holds meta/info.json)."""
    return (Path(folder) / INFO_PATH).is_file()


def find_datasets(folder: Path) -> list[Path]:
    """The LeRobot datasets of a folder: the folder itself, or its subfolders that are datasets.

    Args:
        folder: One LeRobot dataset, or a parent folder of datasets (one per session).

    Returns:
        The dataset folders, sorted by name; empty when there is none yet.
    """
    folder = Path(folder)
    if is_lerobot_dataset(folder):
        return [folder]
    if not folder.is_dir():
        return []
    return sorted(child for child in folder.iterdir() if child.is_dir() and is_lerobot_dataset(child))


def read_info(dataset: Path) -> dict[str, Any]:
    """Read meta/info.json.

    Raises:
        LeRobotFolderError: The folder holds no meta/info.json.
        MetadataNotReadyError: The file does not parse: LeRobot rewrites it in place after each episode,
            so a copy taken meanwhile can be cut short.
    """
    info_file = Path(dataset) / INFO_PATH
    if not info_file.is_file():
        raise LeRobotFolderError(f"Not a LeRobot dataset: {info_file} is missing.")
    try:
        info = json.loads(info_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise MetadataNotReadyError(f"{info_file} does not parse yet ({error}).") from None
    if not isinstance(info, dict):
        raise LeRobotFolderError(f"{info_file} is not a JSON object.")
    return info


def codebase_version(info: dict[str, Any]) -> str:
    """The layout version LeRobot wrote ("v2.1", "v3.0", ...)."""
    return str(info.get("codebase_version", ""))


def layout_family(info: dict[str, Any]) -> str:
    """The layout family, "v2" or "v3", which decides how episodes are listed.

    Raises:
        LeRobotFolderError: A codebase_version Pixano's importer does not read.
    """
    version = codebase_version(info)
    for prefix in (V2_PREFIX, V3_PREFIX):
        if version.startswith(prefix):
            return prefix
    raise LeRobotFolderError(f"Unsupported LeRobot codebase_version '{version}' (Pixano reads v2.x and v3.x).")


def video_keys(info: dict[str, Any]) -> list[str]:
    """The camera features stored as videos, sorted as Pixano's importer sorts them."""
    features = info.get("features", {}) or {}
    return sorted(key for key, feature in features.items() if (feature or {}).get("dtype") == VIDEO_DTYPE)


def complete_jsonl_prefix(content: bytes) -> bytes:
    """The leading part of a JSON Lines file made of complete lines only.

    A line is complete when a newline ends it. A last line without one is kept only if it parses as JSON:
    LeRobot writes each line in one go with its newline, so a last line that does not parse is one being
    written, never a corrupt one.

    Args:
        content: The file's bytes.

    Returns:
        The prefix to keep: ``content`` itself, or ``content`` without its partial last line.
    """
    last_newline = content.rfind(NEWLINE)
    tail = content[last_newline + 1 :]
    if not tail.strip():
        return content
    try:
        json.loads(tail)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return content[: last_newline + 1]
    return content


def parse_jsonl(content: bytes, source: str = "") -> tuple[list[dict[str, Any]], bool]:
    """Parse the complete lines of a JSON Lines file.

    Args:
        content: The file's bytes.
        source: The file's name, for error messages.

    Returns:
        The objects of the complete lines, and whether a partial last line was left out.

    Raises:
        LeRobotFolderError: A complete line does not parse: the file is corrupt.
    """
    complete = complete_jsonl_prefix(content)
    objects: list[dict[str, Any]] = []
    for number, line in enumerate(complete.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            objects.append(json.loads(line))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise LeRobotFolderError(f"{source or 'JSON Lines'} line {number} is corrupt: {error}") from None
    return objects, len(complete) != len(content)


def truncate_partial_last_line(path: Path) -> bool:
    """Cut a JSON Lines file after its last complete line, in place.

    Meant for a copy of meta/episodes.jsonl taken while LeRobot appended to it: Pixano's importer fails on
    a partial last line. A later copy restores the line once it is complete.

    Returns:
        Whether a partial line was cut.
    """
    path = Path(path)
    if not path.is_file():
        return False
    content = path.read_bytes()
    complete = complete_jsonl_prefix(content)
    if len(complete) == len(content):
        return False
    with path.open("r+b") as handle:
        handle.truncate(len(complete))
    return True


def list_complete_episodes(dataset: Path, info: dict[str, Any] | None = None) -> EpisodeListing:
    """The episodes LeRobot has finished writing, with the files each needs.

    Args:
        dataset: A LeRobot dataset folder.
        info: Its meta/info.json, when already read.

    Returns:
        The listing: the complete episodes, and what is still being written.

    Raises:
        LeRobotFolderError: The folder is not a dataset, its version is not supported, or its metadata is
            corrupt.
        MetadataNotReadyError: meta/info.json is being rewritten.
    """
    dataset = Path(dataset)
    info = read_info(dataset) if info is None else info
    if layout_family(info) == V2_PREFIX:
        return _list_v2_episodes(dataset, info)
    return _list_v3_episodes(dataset, info)


def meta_files(dataset: Path) -> list[str]:
    """The files of meta/, relative to the dataset folder, in the order a copy brings them.

    They come before the episodes' files: an episode listed in a copied meta/ has its files on the
    acquisition machine already. meta/info.json comes first.
    """
    dataset = Path(dataset)
    meta = dataset / META_DIR
    if not meta.is_dir():
        return []
    files = sorted(path.relative_to(dataset).as_posix() for path in meta.rglob("*") if path.is_file())
    return sorted(files, key=lambda relative: relative != INFO_PATH)


def missing_files(dataset: Path, episode: Episode) -> list[str]:
    """The files of an episode not present in a dataset folder (a copy still incomplete)."""
    return [relative for relative in episode.files if not (Path(dataset) / relative).is_file()]


def files_signature(dataset: Path, relative_paths: Iterable[str]) -> str:
    """The sizes and modification times of some files, as one text that changes when any of them is written.

    Two signatures of the same files differ when one of them was written in between: a video LeRobot is
    still encoding, or a folder recorded again under the same name. Modification times are taken in whole
    seconds, which every rsync copy keeps. A missing file is written as such, so that its arrival changes
    the signature too.

    Args:
        dataset: The folder the paths are relative to.
        relative_paths: The files, in a stable order (an episode's ``files``, or `meta_files`).

    Returns:
        ``<size>@<modification time>`` per file, in the given order, separated by ``;``.
    """
    parts = []
    for relative in relative_paths:
        try:
            status = (Path(dataset) / relative).stat()
        except FileNotFoundError:
            parts.append(SIGNATURE_MISSING_FILE)
            continue
        parts.append(f"{status.st_size}@{int(status.st_mtime)}")
    return SIGNATURE_SEPARATOR.join(parts)


def _list_v2_episodes(dataset: Path, info: dict[str, Any]) -> EpisodeListing:
    episodes_file = dataset / V2_EPISODES_PATH
    if not episodes_file.is_file():
        # LeRobot creates it with the first episode.
        return EpisodeListing(episodes=())
    rows, partial_line = parse_jsonl(episodes_file.read_bytes(), source=str(episodes_file))
    chunks_size = int(info.get("chunks_size", V2_DEFAULT_CHUNKS_SIZE) or V2_DEFAULT_CHUNKS_SIZE)
    data_template = str(info.get("data_path") or V2_DEFAULT_DATA_PATH)
    video_template = str(info.get("video_path") or V2_DEFAULT_VIDEO_PATH)
    keys = video_keys(info)
    episodes: dict[int, Episode] = {}
    for row in rows:
        index = int(row["episode_index"])
        chunk = index // chunks_size
        files = [data_template.format(episode_chunk=chunk, episode_index=index)]
        files += [video_template.format(episode_chunk=chunk, video_key=key, episode_index=index) for key in keys]
        episodes[index] = Episode(index=index, length=_length(row), tasks=_tasks(row), files=tuple(files))
    return EpisodeListing(episodes=tuple(episodes[index] for index in sorted(episodes)), partial_line=partial_line)


def _list_v3_episodes(dataset: Path, info: dict[str, Any]) -> EpisodeListing:
    episodes_dir = dataset / V3_EPISODES_DIR
    parquet_files = sorted(episodes_dir.rglob("*.parquet")) if episodes_dir.is_dir() else []
    if not parquet_files:
        # LeRobot writes the first one when its metadata buffer flushes, or at finalize.
        return EpisodeListing(episodes=())
    import pyarrow as pa
    import pyarrow.parquet as pq

    data_template = str(info.get("data_path") or V3_DEFAULT_DATA_PATH)
    video_template = str(info.get("video_path") or V3_DEFAULT_VIDEO_PATH)
    keys = video_keys(info)
    wanted = ["episode_index", "length", "tasks", "data/chunk_index", "data/file_index"]
    wanted += [f"videos/{key}/{column}" for key in keys for column in ("chunk_index", "file_index")]
    episodes: dict[int, Episode] = {}
    unreadable: list[str] = []
    for parquet_file in parquet_files:
        try:
            present = set(pq.read_schema(parquet_file).names)
            table = pq.read_table(parquet_file, columns=[name for name in wanted if name in present])
        except (pa.ArrowInvalid, OSError):
            # No footer yet: LeRobot writes it when it closes the file.
            unreadable.append(parquet_file.relative_to(dataset).as_posix())
            continue
        for row in table.to_pylist():
            index = int(row["episode_index"])
            files = [
                data_template.format(
                    chunk_index=int(row.get("data/chunk_index") or 0), file_index=int(row.get("data/file_index") or 0)
                )
            ]
            files += [
                video_template.format(
                    video_key=key,
                    chunk_index=int(row.get(f"videos/{key}/chunk_index") or 0),
                    file_index=int(row.get(f"videos/{key}/file_index") or 0),
                )
                for key in keys
            ]
            episodes[index] = Episode(index=index, length=_length(row), tasks=_tasks(row), files=tuple(files))
    return EpisodeListing(
        episodes=tuple(episodes[index] for index in sorted(episodes)), unreadable_files=tuple(unreadable)
    )


def _length(row: dict[str, Any]) -> int:
    return int(row.get("length", 0) or 0)


def _tasks(row: dict[str, Any]) -> tuple[str, ...]:
    tasks = row.get("tasks", [])
    if isinstance(tasks, (list, tuple)):
        return tuple(str(task) for task in tasks)
    return (str(tasks),)
