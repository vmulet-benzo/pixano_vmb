# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Reading LeRobot folders while they are written: complete episodes, their files, the folder shapes."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import lerobot_folder
import pytest
from conftest import PARQUET_TAIL_BYTES, RECORDED_EPISODES, RECORDED_FRAMES

from pixano.datasets.io.errors import MetadataError
from pixano.datasets.io.formats.lerobot.layout import parse_layout


EPISODE_LINE = b'{"episode_index": 0, "tasks": ["pick"], "length": 15}\n'
NEXT_LINE = b'{"episode_index": 1, "tasks": ["pick"], "length": 15}'
# How much later a file is written again, in a test of signatures.
WRITTEN_LATER_SECONDS = 60


def _pixano_files(root: Path) -> dict[int, tuple[str, ...]]:
    """The files of each episode as Pixano's own importer resolves them."""
    return {
        episode.index: (episode.data_path, *(camera.video_path for _, camera in sorted(episode.cameras.items())))
        for episode in parse_layout(root).episodes
    }


class TestCompleteLines:
    def test_a_partial_last_line_is_left_out(self):
        content = EPISODE_LINE + NEXT_LINE[: len(NEXT_LINE) // 2]
        assert lerobot_folder.complete_jsonl_prefix(content) == EPISODE_LINE
        rows, partial = lerobot_folder.parse_jsonl(content)
        assert [row["episode_index"] for row in rows] == [0]
        assert partial

    def test_a_complete_last_line_without_newline_is_kept(self):
        content = EPISODE_LINE + NEXT_LINE
        assert lerobot_folder.complete_jsonl_prefix(content) == content
        rows, partial = lerobot_folder.parse_jsonl(content)
        assert [row["episode_index"] for row in rows] == [0, 1]
        assert not partial

    def test_a_single_partial_line_leaves_nothing(self):
        assert lerobot_folder.complete_jsonl_prefix(NEXT_LINE[:10]) == b""

    def test_a_corrupt_complete_line_is_an_error(self):
        with pytest.raises(lerobot_folder.LeRobotFolderError, match="line 1 is corrupt"):
            lerobot_folder.parse_jsonl(b"{not json}\n" + EPISODE_LINE)


class TestV21:
    def test_complete_episodes_and_files_match_pixano(self, v21_recording: Path):
        listing = lerobot_folder.list_complete_episodes(v21_recording)

        assert listing.indexes == RECORDED_EPISODES
        assert listing.importable and not listing.partial_line
        assert {episode.index: episode.files for episode in listing.episodes} == _pixano_files(v21_recording)
        assert listing.episodes[1].files == (
            "data/chunk-000/episode_000001.parquet",
            "videos/chunk-000/observation.images.front/episode_000001.mp4",
            "videos/chunk-000/observation.images.wrist/episode_000001.mp4",
        )
        assert all(episode.length == RECORDED_FRAMES for episode in listing.episodes)
        assert lerobot_folder.codebase_version(lerobot_folder.read_info(v21_recording)) == "v2.1"

    def test_a_line_being_written_is_not_an_episode_and_is_cut_from_a_copy(self, v21_recording: Path):
        episodes_file = v21_recording / lerobot_folder.V2_EPISODES_PATH
        first, second = episodes_file.read_bytes().splitlines(keepends=True)
        episodes_file.write_bytes(first + second[: len(second) // 2])

        listing = lerobot_folder.list_complete_episodes(v21_recording)
        assert listing.indexes == [0]
        assert listing.partial_line
        # Pixano's importer fails on such a file: a copy must not hand it over as it is.
        with pytest.raises(json.JSONDecodeError):
            parse_layout(v21_recording)

        assert lerobot_folder.truncate_partial_last_line(episodes_file)
        assert episodes_file.read_bytes() == first
        assert [episode.index for episode in parse_layout(v21_recording).episodes] == [0]
        assert not lerobot_folder.truncate_partial_last_line(episodes_file)

    def test_a_dataset_just_created_has_no_episode(self, v21_recording: Path):
        # LeRobotDataset.create writes meta/info.json; meta/episodes.jsonl comes with the first episode.
        (v21_recording / lerobot_folder.V2_EPISODES_PATH).unlink()
        assert lerobot_folder.list_complete_episodes(v21_recording).episodes == ()

    def test_missing_files_names_what_a_copy_lacks(self, v21_recording: Path):
        episode = lerobot_folder.list_complete_episodes(v21_recording).episodes[0]
        (v21_recording / episode.files[-1]).unlink()
        assert lerobot_folder.missing_files(v21_recording, episode) == [episode.files[-1]]

    def test_meta_files_come_info_first(self, v21_recording: Path):
        assert lerobot_folder.meta_files(v21_recording) == [
            "meta/info.json",
            "meta/episodes.jsonl",
            "meta/episodes_stats.jsonl",
            "meta/tasks.jsonl",
        ]

    def test_an_info_file_cut_short_is_not_ready(self, v21_recording: Path):
        info_file = v21_recording / lerobot_folder.INFO_PATH
        info_file.write_text(info_file.read_text(encoding="utf-8")[:100], encoding="utf-8")
        with pytest.raises(lerobot_folder.MetadataNotReadyError):
            lerobot_folder.list_complete_episodes(v21_recording)

    def test_an_unknown_version_is_refused(self, v21_recording: Path):
        info_file = v21_recording / lerobot_folder.INFO_PATH
        info = json.loads(info_file.read_text(encoding="utf-8"))
        info_file.write_text(json.dumps({**info, "codebase_version": "v1.6"}), encoding="utf-8")
        with pytest.raises(lerobot_folder.LeRobotFolderError, match="v1.6"):
            lerobot_folder.list_complete_episodes(v21_recording)


class TestV30:
    def test_complete_episodes_and_files_match_pixano(self, v30_recording: Path):
        listing = lerobot_folder.list_complete_episodes(v30_recording)

        assert listing.indexes == RECORDED_EPISODES
        assert listing.importable
        assert {episode.index: episode.files for episode in listing.episodes} == _pixano_files(v30_recording)
        # v3 concatenates the episodes into shared files.
        assert (
            listing.episodes[0].files
            == listing.episodes[1].files
            == (
                "data/chunk-000/file-000.parquet",
                "videos/observation.images.front/chunk-000/file-000.mp4",
                "videos/observation.images.wrist/chunk-000/file-000.mp4",
            )
        )
        assert lerobot_folder.codebase_version(lerobot_folder.read_info(v30_recording)) == "v3.0"

    def test_an_episode_file_still_open_is_unreadable(self, v30_recording: Path):
        # While LeRobot records, its ParquetWriter has not written the footer yet.
        episodes_file = v30_recording / "meta/episodes/chunk-000/file-000.parquet"
        episodes_file.write_bytes(episodes_file.read_bytes()[:-PARQUET_TAIL_BYTES])

        listing = lerobot_folder.list_complete_episodes(v30_recording)
        assert listing.episodes == ()
        assert listing.unreadable_files == ("meta/episodes/chunk-000/file-000.parquet",)
        assert not listing.importable
        # Pixano's importer reads every file of meta/episodes, and fails on it.
        with pytest.raises(Exception, match="(?i)parquet"):
            parse_layout(v30_recording)

    def test_meta_files_come_info_first(self, v30_recording: Path):
        assert lerobot_folder.meta_files(v30_recording) == [
            "meta/info.json",
            "meta/episodes/chunk-000/file-000.parquet",
            "meta/stats.json",
            "meta/tasks.parquet",
        ]

    def test_no_episode_file_yet_means_no_episode(self, v30_recording: Path):
        # LeRobot v3 buffers the episode metadata and writes the first file when it flushes.
        shutil.rmtree(v30_recording / lerobot_folder.V3_EPISODES_DIR)
        assert lerobot_folder.list_complete_episodes(v30_recording).episodes == ()
        with pytest.raises(MetadataError):
            parse_layout(v30_recording)


class TestFilesSignature:
    def test_it_holds_while_the_files_stay_the_same(self, v21_recording: Path):
        episode = lerobot_folder.list_complete_episodes(v21_recording).episodes[0]
        signature = lerobot_folder.files_signature(v21_recording, episode.files)
        assert signature == lerobot_folder.files_signature(v21_recording, episode.files)
        assert signature.count(lerobot_folder.SIGNATURE_SEPARATOR) == len(episode.files) - 1

    def test_a_file_growing_changes_it(self, v21_recording: Path):
        episode = lerobot_folder.list_complete_episodes(v21_recording).episodes[0]
        video = v21_recording / episode.files[-1]
        encoded = video.read_bytes()
        video.write_bytes(encoded[: len(encoded) // 2])
        partial = lerobot_folder.files_signature(v21_recording, episode.files)
        video.write_bytes(encoded)
        assert lerobot_folder.files_signature(v21_recording, episode.files) != partial

    def test_the_same_bytes_written_later_change_it(self, v21_recording: Path):
        episode = lerobot_folder.list_complete_episodes(v21_recording).episodes[0]
        signature = lerobot_folder.files_signature(v21_recording, episode.files)
        data = v21_recording / episode.files[0]
        later = data.stat().st_mtime + WRITTEN_LATER_SECONDS
        os.utime(data, (later, later))
        assert lerobot_folder.files_signature(v21_recording, episode.files) != signature

    def test_a_missing_file_is_written_as_such(self, v21_recording: Path):
        episode = lerobot_folder.list_complete_episodes(v21_recording).episodes[0]
        (v21_recording / episode.files[-1]).unlink()
        signature = lerobot_folder.files_signature(v21_recording, episode.files)
        assert signature.endswith(f"{lerobot_folder.SIGNATURE_SEPARATOR}{lerobot_folder.SIGNATURE_MISSING_FILE}")


class TestFolderShapes:
    def test_one_dataset_or_a_parent_of_sessions(self, v21_recording: Path, tmp_path: Path):
        assert lerobot_folder.find_datasets(v21_recording) == [v21_recording]

        parent = tmp_path / "sessions"
        for session in ("session_b", "session_a"):
            shutil.copytree(v21_recording, parent / session)
        (parent / "notes").mkdir()
        assert lerobot_folder.find_datasets(parent) == [parent / "session_a", parent / "session_b"]

        assert lerobot_folder.find_datasets(tmp_path / "nothing") == []
        assert not lerobot_folder.is_lerobot_dataset(parent)
