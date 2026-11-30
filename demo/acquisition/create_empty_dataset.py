# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

r"""Create an empty Pixano dataset with the schema the LeRobot importer gives a LeRobot folder.

For a clean start: the dataset shows in the library before the first episode arrives, and the episodes
then come in by add imports, which need the dataset to exist and its schema to be the importer's, exactly.

How the schema is found: Pixano's own LeRobot importer resolves it (``LeRobotImporter.resolve_info``) from a
temporary copy of the folder's meta/info.json, beside an episode list with no episode in it:

- v2.x: an empty meta/episodes.jsonl;
- v3.x: an empty meta/episodes parquet file holding the episode_index column alone, written with pyarrow
  (the importer reads every meta/episodes/**/*.parquet and needs at least one).

Then the info is named as an import names it (dataset name, description), and the dataset is created with
``Dataset.create`` under ``<data_dir>/library/<folder>``, the folder an add import looks for. It runs on the
machine that holds the Pixano data directory, with the repository's environment::

    uv run python demo/acquisition/create_empty_dataset.py --data-dir <data_dir> --name <dataset> \
        --lerobot <LeRobot folder, or its meta/info.json>

The server may be running: it lists a dataset created meanwhile at once.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import lerobot_folder

from pixano.datasets import Dataset
from pixano.datasets.dataset_info import DatasetInfo
from pixano.datasets.io.formats.lerobot.importer import LeRobotImporter
from pixano.datasets.io.importer import SourceRef
from pixano.datasets.io.spec import ImportSpec
from pixano.utils import to_snake_case


LIBRARY_DIR = "library"
EMPTY_V3_EPISODES_FILE = "meta/episodes/chunk-000/file-000.parquet"
# An import of extracted frames embeds their JPEG bytes in the rows, and stamps the dataset "embedded"
# when it writes its first ones. An empty dataset has no row to observe: it is stamped with what its
# imports will write, or the first add would label it "mixed".
EXTRACTED_FRAMES_STORAGE_MODE = "embedded"


class EmptyDatasetError(Exception):
    """The empty dataset cannot be created."""


def load_lerobot_info(location: Path) -> dict[str, Any]:
    """Read the meta/info.json of a LeRobot folder, a parent folder of sessions, or the file itself.

    Raises:
        EmptyDatasetError: Nothing LeRobot there.
    """
    location = Path(location)
    if location.is_file():
        return json.loads(location.read_text(encoding="utf-8"))
    datasets = lerobot_folder.find_datasets(location)
    if not datasets:
        raise EmptyDatasetError(f"No LeRobot dataset at {location} (no meta/info.json, nor in a subfolder).")
    return lerobot_folder.read_info(datasets[0])


def resolve_empty_info(info: dict[str, Any], name: str, description: str = "") -> DatasetInfo:
    """The DatasetInfo a LeRobot import of a folder with this meta/info.json creates, named ``name``.

    Args:
        info: The folder's meta/info.json.
        name: The Pixano dataset's name.
        description: Its description.

    Returns:
        The schema of the importer's default import (frames extracted), with the name an import gives it.
    """
    family = lerobot_folder.layout_family(info)
    with tempfile.TemporaryDirectory(prefix="pixano-empty-lerobot-") as temporary:
        root = Path(temporary)
        (root / lerobot_folder.INFO_PATH).parent.mkdir(parents=True)
        (root / lerobot_folder.INFO_PATH).write_text(json.dumps(info), encoding="utf-8")
        if family == lerobot_folder.V2_PREFIX:
            (root / lerobot_folder.V2_EPISODES_PATH).write_text("", encoding="utf-8")
        else:
            _write_empty_v3_episodes(root / EMPTY_V3_EPISODES_FILE)
        spec = ImportSpec.model_validate(
            {
                "format": "lerobot",
                "mode": "create",
                "dataset": {"name": name, "description": description},
            }
        )
        resolved = LeRobotImporter().resolve_info(spec, SourceRef.from_string(str(root)))
    # What import_dataset does with the spec's name and description.
    resolved.name = name
    if description:
        resolved.description = description
    resolved.storage_mode = EXTRACTED_FRAMES_STORAGE_MODE
    return resolved


def create_empty_dataset(data_dir: Path, name: str, info: dict[str, Any], description: str = "") -> Dataset:
    """Create the dataset ``name`` with no record, ready for LeRobot add imports.

    Raises:
        EmptyDatasetError: The data directory is not initialised, or the dataset exists already.
    """
    library = Path(data_dir) / LIBRARY_DIR
    if not library.is_dir():
        raise EmptyDatasetError(f"{data_dir} is not a Pixano data directory (no {LIBRARY_DIR}/; run pixano init).")
    folder_name = to_snake_case(name)
    if not folder_name:
        raise EmptyDatasetError(f"The dataset name '{name}' holds no letter or digit.")
    target = library / folder_name
    if target.exists():
        raise EmptyDatasetError(f"The dataset folder {target} exists already: add imports can go into it.")
    return Dataset.create(target, resolve_empty_info(info, name, description))


def _write_empty_v3_episodes(path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    path.parent.mkdir(parents=True)
    pq.write_table(pa.table({"episode_index": pa.array([], type=pa.int64())}), path)


def main(argv: list[str] | None = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--data-dir", type=Path, required=True, help="The Pixano data directory (holds library/).")
    parser.add_argument("--name", required=True, help="The Pixano dataset's name, as the watcher is given it.")
    parser.add_argument(
        "--lerobot",
        type=Path,
        required=True,
        help="A LeRobot dataset folder, a parent folder of sessions, or a meta/info.json file.",
    )
    parser.add_argument("--description", default="", help="The dataset's description.")
    arguments = parser.parse_args(argv)
    try:
        info = load_lerobot_info(arguments.lerobot)
        dataset = create_empty_dataset(arguments.data_dir, arguments.name, info, arguments.description)
    except (EmptyDatasetError, lerobot_folder.LeRobotFolderError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    views = ", ".join(sorted(dataset.info.views))
    print(
        f"created the empty dataset '{dataset.info.name}' (id {dataset.info.id}) at {dataset.path}: "
        f"LeRobot {lerobot_folder.codebase_version(info)}, views {views}, {dataset.num_rows} record(s)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
