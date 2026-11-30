# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Shared fixtures of the acquisition kit's tests.

The LeRobot folders are real recordings: ``simulate_acquisition.py --record`` wrote them with the LeRobot
library itself (lerobot 0.3.3 for v2.1, lerobot 0.7.0 for v3.0), two episodes of 15 frames from two cameras,
kept as archives in ``recordings/``. The Pixano server is the real application, served on a free local port.
"""

from __future__ import annotations

import os
import shutil
import socket
import sys
import tarfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest


KIT_DIR = Path(__file__).resolve().parents[1]
# Not "data/": the repository ignores every folder of that name.
RECORDINGS_DIR = Path(__file__).resolve().parent / "recordings"
sys.path.insert(0, str(KIT_DIR))

V21_NAME = "recording_v21"
V30_NAME = "recording_v30"
RECORDED_EPISODES = [0, 1]
RECORDED_FRAMES = 15
CAMERAS = ("front", "wrist")
LOCALHOST = "127.0.0.1"
SERVER_START_SECONDS = 30.0
SERVER_STOP_SECONDS = 10.0
SERVER_POLL_SECONDS = 0.05
# The bytes of a parquet file's end: its footer length and the closing magic, written when the file closes.
PARQUET_TAIL_BYTES = 8

# A developer running the stack has these exported; read by every Settings, they would send the test
# server's imports to the stack's queue. Removed before the application is imported, as tests/conftest.py does.
DEPLOYMENT_VARIABLES = (
    "PIXANO_DATABASE_URL",
    "PIXANO_EMBEDDINGS_AFTER_IMPORT",
    "PIXANO_EMBEDDINGS_MODEL",
    "PIXANO_STATISTICS_AFTER_IMPORT",
)
for _variable in DEPLOYMENT_VARIABLES:
    os.environ.pop(_variable, None)

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="the LeRobot import extracts frames with ffmpeg and ffprobe",
)
needs_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="the watcher copies with rsync")


def extract_recording(name: str, destination: Path) -> Path:
    """Unpack the archived recording ``name`` into ``destination``; return its folder."""
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(RECORDINGS_DIR / f"{name}.tar.gz") as archive:
        archive.extractall(destination, filter="data")
    return destination / name


@pytest.fixture()
def v21_recording(tmp_path: Path) -> Path:
    """A LeRobot v2.1 folder recorded by lerobot 0.3.3."""
    return extract_recording(V21_NAME, tmp_path / "recordings")


@pytest.fixture()
def v30_recording(tmp_path: Path) -> Path:
    """A LeRobot v3.0 folder recorded and finalized by lerobot 0.7.0."""
    return extract_recording(V30_NAME, tmp_path / "recordings")


@dataclass(frozen=True)
class LivePixano:
    """A Pixano server running for one test.

    Attributes:
        url: Its URL.
        data_dir: Its data directory (holds library/).
    """

    url: str
    data_dir: Path

    @property
    def library(self) -> Path:
        """Its library folder."""
        return self.data_dir / "library"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((LOCALHOST, 0))
        return int(probe.getsockname()[1])


@pytest.fixture()
def live_pixano(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[LivePixano]:
    """The Pixano application on a free local port, over a fresh data directory."""
    import uvicorn

    from pixano.api.main import create_app
    from pixano.api.settings import Settings, get_settings

    for name in DEPLOYMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "pixano-data"
    (data_dir / "library").mkdir(parents=True)
    # Every folder the application derives from its data directory, named: models/ would otherwise default
    # to the working directory, and the arguments win over a LIBRARY_DIR or MODELS_DIR in the environment.
    settings = Settings(
        data_dir=str(data_dir), library_dir=str(data_dir / "library"), models_dir=str(data_dir / "models")
    )
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host=LOCALHOST, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + SERVER_START_SECONDS
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("The test Pixano server did not start.")
        time.sleep(SERVER_POLL_SECONDS)
    try:
        yield LivePixano(url=f"http://{LOCALHOST}:{port}", data_dir=data_dir)
    finally:
        server.should_exit = True
        thread.join(SERVER_STOP_SECONDS)
