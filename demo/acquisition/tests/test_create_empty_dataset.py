# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""The empty dataset has the importer's schema exactly: later add imports go into it, by Python or HTTP."""

from __future__ import annotations

from pathlib import Path

import create_empty_dataset
import lerobot_folder
import pixano_http
import pytest
from conftest import CAMERAS, RECORDED_EPISODES, RECORDED_FRAMES, V21_NAME, LivePixano, needs_ffmpeg

from pixano.datasets import Dataset
from pixano.datasets.io.api import import_dataset
from pixano.datasets.io.spec import ImportSpec


DATASET = "robot_demo"
REFERENCE = "robot_reference"


def _lerobot_spec(name: str, mode: str, namespace: str, episodes: list[int] | None = None) -> ImportSpec:
    payload = pixano_http.build_import_request("unused", name, mode=mode, namespace=namespace, episodes=episodes)
    return ImportSpec.model_validate(payload["spec"])


def _table_schemas(dataset: Dataset) -> dict[str, str]:
    return {name: str(dataset.open_table(name).schema) for name in dataset.info.tables}


@needs_ffmpeg
@pytest.mark.parametrize("recording", ["v21_recording", "v30_recording"])
def test_adds_go_into_the_empty_dataset_as_into_an_imported_one(
    recording: str, request: pytest.FixtureRequest, tmp_path: Path
):
    folder: Path = request.getfixturevalue(recording)
    data_dir = tmp_path / "data"
    (data_dir / "library").mkdir(parents=True)

    empty = create_empty_dataset.create_empty_dataset(data_dir, DATASET, lerobot_folder.read_info(folder))
    assert empty.num_rows == 0
    assert empty.path == data_dir / "library" / DATASET
    assert sorted(empty.info.views) == sorted(CAMERAS)

    for index in RECORDED_EPISODES:
        result = import_dataset(str(folder), data_dir, _lerobot_spec(DATASET, "add", folder.name, [index]))
        assert result.table_counts["records"] == 1
        assert result.table_counts["sequence_frames"] == RECORDED_FRAMES * len(CAMERAS)

    import_dataset(str(folder), data_dir, _lerobot_spec(REFERENCE, "create", folder.name))
    filled, reference = Dataset(data_dir / "library" / DATASET), Dataset(data_dir / "library" / REFERENCE)
    assert filled.num_rows == reference.num_rows == len(RECORDED_EPISODES)
    assert _table_schemas(filled) == _table_schemas(reference)
    assert filled.info.workspace == reference.info.workspace
    assert filled.info.storage_mode == reference.info.storage_mode
    # The same record ids as an import of the whole folder: (folder name, "train", episode index).
    assert sorted(row.id for row in filled.get_data("records")) == sorted(
        row.id for row in reference.get_data("records")
    )


@needs_ffmpeg
def test_an_http_add_into_the_empty_dataset_succeeds(live_pixano: LivePixano, v21_recording: Path):
    create_empty_dataset.create_empty_dataset(live_pixano.data_dir, DATASET, lerobot_folder.read_info(v21_recording))
    client = pixano_http.PixanoClient(live_pixano.url)
    listed = client.find_dataset(DATASET)
    assert listed is not None and listed["num_records"] == 0

    for index in RECORDED_EPISODES:
        job = client.wait_for_job(
            client.start_import(
                pixano_http.build_import_request(
                    str(v21_recording), DATASET, mode="add", namespace=V21_NAME, episodes=[index]
                )
            )["job_id"]
        )
        assert job["status"] == pixano_http.DONE, job
        filled = client.find_dataset(DATASET)
        assert filled is not None and filled["num_records"] == index + 1


def test_the_command_line_reads_an_info_file(v21_recording: Path, tmp_path: Path, capsys: pytest.CaptureFixture):
    data_dir = tmp_path / "data"
    (data_dir / "library").mkdir(parents=True)
    info_file = v21_recording / lerobot_folder.INFO_PATH

    arguments = ["--data-dir", str(data_dir), "--name", DATASET, "--lerobot", str(info_file)]
    assert create_empty_dataset.main(arguments) == 0
    assert "0 record(s)" in capsys.readouterr().out
    assert Dataset(data_dir / "library" / DATASET).num_rows == 0

    assert create_empty_dataset.main(arguments) == 1
    assert "exists already" in capsys.readouterr().err


def test_a_folder_that_is_not_a_data_directory_is_refused(v21_recording: Path, tmp_path: Path):
    with pytest.raises(create_empty_dataset.EmptyDatasetError, match="pixano init"):
        create_empty_dataset.create_empty_dataset(tmp_path, DATASET, lerobot_folder.read_info(v21_recording))


def test_a_parent_folder_of_sessions_gives_its_first_session(v21_recording: Path, tmp_path: Path):
    parent = tmp_path / "sessions"
    parent.mkdir()
    v21_recording.rename(parent / "session_a")
    assert create_empty_dataset.load_lerobot_info(parent)["codebase_version"] == "v2.1"
    with pytest.raises(create_empty_dataset.EmptyDatasetError):
        create_empty_dataset.load_lerobot_info(tmp_path / "nothing")
