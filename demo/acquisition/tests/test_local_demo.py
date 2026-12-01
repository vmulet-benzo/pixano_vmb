# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Tests of the one-machine launcher: Pixano and the notifier side by side, stopped together."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import local_demo
import pixano_http
import pytest
from conftest import (
    KIT_DIR,
    LOCALHOST,
    RECORDED_EPISODES,
    LivePixano,
    _free_port,
    needs_ffmpeg,
    needs_pixano_command,
    running_pixano,
)


DATASET = "robot_local"
LAUNCHER = KIT_DIR / "local_demo.py"
# The notifier follows Pixano's import events: both are running, their signal handlers in place.
READY_MARK = " connected to "
START_SECONDS = 120.0
ARRIVAL_SECONDS = 60.0
STOP_SECONDS = 30.0
# A clean stop: well before the launcher's kill fallback, which would give the same exit code and no leftover.
CLEAN_STOP_SECONDS = local_demo.STOP_SECONDS / 2
POLL_SECONDS = 0.2
DOUBLE_CTRL_C_GAP_SECONDS = 0.05
SHORT_SLEEP_SECONDS = 0.1
LONG_SLEEP_SECONDS = 30
EXECUTABLE_MODE = 0o755
# Nothing listens there: a proxy set in the shell that would swallow every request.
DEAD_PROXY = "http://127.0.0.1:9"
SERVER_STOPPED_LINE = "Finished server process"

DECODERS_HEADER = """Decoders:
 V..... = Video
 A..... = Audio
 ------
 V....D h264                 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10
 A....D aac                  AAC (Advanced Audio Coding)
"""
# FFmpeg's native AV1 decoder and the CUDA one decode with hardware acceleration only.
HARDWARE_AV1_DECODERS = (
    " V....D av1                  Alliance for Open Media AV1\n"
    " V..... av1_cuvid            Nvidia CUVID AV1 decoder (codec av1)\n"
)
DAV1D_DECODER = " V....D libdav1d             dav1d AV1 decoder by VideoLAN (codec av1)\n"
AOM_DECODER = " V....D libaom-av1           libaom AV1 (codec av1)\n"


def _fake_ffmpeg(bin_dir: Path, decoders: str) -> None:
    """An ffmpeg that lists ``decoders``, and an ffprobe, first on the PATH."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "ffmpeg").write_text(f"#!/bin/sh\ncat <<'EOF'\n{decoders}EOF\n", encoding="utf-8")
    (bin_dir / "ffprobe").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for tool in ("ffmpeg", "ffprobe"):
        (bin_dir / tool).chmod(EXECUTABLE_MODE)


def _wait_for(condition: Callable[[], bool], seconds: float, what: str) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(POLL_SECONDS)


def _records(url: str) -> list[int]:
    client = pixano_http.PixanoClient(url)
    found = client.find_dataset(DATASET)
    if found is None:
        return []
    return sorted(item["episode_index"] for item in client.list_records(found["id"])["items"])


def _leftovers(marker: Path) -> list[str]:
    """The processes whose command line names ``marker``: Pixano and the notifier of one test."""
    found = subprocess.run(["pgrep", "-f", str(marker)], capture_output=True, text=True, check=False)
    return found.stdout.split()


def _wait_until_running(lines: list[str]) -> None:
    """Wait for the notifier's line saying it follows Pixano: a signal sent earlier can beat its handlers."""
    _wait_for(lambda: any(READY_MARK in line for line in lines), START_SECONDS, "the notifier connected to Pixano")


def _ignore_ctrl_c() -> None:
    """As for a command started with '&' from a script: SIGINT is ignored, and its children inherit that."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


@contextmanager
def running_launcher(
    arguments: list[str], marker: Path, preexec_fn: Callable[[], None] | None = None
) -> Iterator[tuple[subprocess.Popen[str], list[str]]]:
    """local_demo.py in a session of its own, as in a terminal: Ctrl-C there reaches its process group.

    Whatever is left at the end (the launcher, and Pixano and the notifier, which run in sessions of their own)
    is killed: their command lines name ``marker``.
    """
    process = subprocess.Popen(
        [sys.executable, str(LAUNCHER), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
        preexec_fn=preexec_fn,
    )
    lines: list[str] = []

    def collect() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.append(line.rstrip("\n"))

    threading.Thread(target=collect, daemon=True).start()
    try:
        yield process, lines
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(STOP_SECONDS)
        subprocess.run(["pkill", "-KILL", "-f", str(marker)], check=False)


def _launcher_arguments(tmp_path: Path, port: int) -> list[str]:
    return [
        "--watch",
        str(tmp_path / "acq"),
        "--dataset",
        DATASET,
        "--data",
        str(tmp_path / "pixano-data"),
        "--port",
        str(port),
        "--state-dir",
        str(tmp_path / "state"),
        "--niceness",
        "0",
    ]


def _assert_clean_stop(launcher: subprocess.Popen[str], lines: list[str], tmp_path: Path, url: str) -> None:
    """The launcher stopped both children with one signal each: no kill, the notifier's and Pixano's last words."""
    assert launcher.wait(CLEAN_STOP_SECONDS) == 0, "\n".join(lines)
    assert _leftovers(tmp_path) == []
    assert not local_demo.answers(url)
    # The notifier's lines start with the date and time.
    _wait_for(lambda: any(line.endswith(" stopped") for line in lines), POLL_SECONDS * 10, "the notifier's stop line")
    assert not any("killed" in line or "Traceback" in line for line in lines), "\n".join(lines)
    assert SERVER_STOPPED_LINE in (tmp_path / "pixano-data-server.log").read_text(encoding="utf-8")


class TestArguments:
    def test_the_defaults_serve_this_machine_only(self):
        arguments = local_demo.parse_arguments(["--watch", "rec", "--dataset", "robot"])
        assert arguments.port == local_demo.DEFAULT_PORT
        assert arguments.data == local_demo.DEFAULT_DATA_DIR
        assert arguments.niceness == local_demo.DEFAULT_NICENESS
        assert arguments.state_dir is None
        command = local_demo.server_command(Path("pixano"), Path("/data"), local_demo.server_host(arguments.lan), 7492)
        assert command[command.index("--host") + 1] == local_demo.LOCAL_HOST

    def test_lan_serves_every_interface(self):
        arguments = local_demo.parse_arguments(["--watch", "rec", "--dataset", "robot", "--lan"])
        assert local_demo.server_host(arguments.lan) == local_demo.LAN_HOST

    def test_an_empty_dataset_is_refused(self):
        with pytest.raises(SystemExit):
            local_demo.parse_arguments(["--watch", "rec", "--dataset", " "])

    def test_a_negative_niceness_is_refused(self):
        with pytest.raises(SystemExit):
            local_demo.parse_arguments(["--watch", "rec", "--dataset", "robot", "--niceness", "-5"])


class TestFfmpeg:
    def test_a_missing_tool_is_named(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(local_demo.shutil, "which", lambda tool: None if tool == "ffprobe" else f"/bin/{tool}")
        with pytest.raises(local_demo.LauncherError, match="ffprobe not found"):
            local_demo.check_ffmpeg()

    @pytest.mark.parametrize(
        "decoders", [DECODERS_HEADER, DECODERS_HEADER + HARDWARE_AV1_DECODERS], ids=["none", "hardware only"]
    )
    def test_an_ffmpeg_without_a_software_av1_decoder_is_warned_about(
        self, decoders: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _fake_ffmpeg(tmp_path / "bin", decoders)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
        [warning] = local_demo.check_ffmpeg()
        assert "no software AV1 decoder" in warning

    @pytest.mark.parametrize("decoder", [DAV1D_DECODER, AOM_DECODER], ids=["libdav1d", "libaom-av1"])
    def test_an_ffmpeg_with_a_software_av1_decoder_passes(
        self, decoder: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _fake_ffmpeg(tmp_path / "bin", DECODERS_HEADER + HARDWARE_AV1_DECODERS + decoder)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
        assert local_demo.check_ffmpeg() == []


class TestServerEnvironment:
    def test_the_server_runs_without_the_job_queue_and_with_lancedb_s_pool(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("PIXANO_DATABASE_URL", "postgresql://pixano@db/pixano")
        monkeypatch.delenv(local_demo.LANCE_MEM_POOL_VARIABLE, raising=False)
        environment = local_demo.server_environment()
        assert "PIXANO_DATABASE_URL" not in environment
        assert environment[local_demo.LANCE_MEM_POOL_VARIABLE] == str(local_demo.DEFAULT_LANCE_MEM_POOL_SIZE)

    def test_a_pool_size_set_in_the_shell_is_kept(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv(local_demo.LANCE_MEM_POOL_VARIABLE, "4294967296")
        assert local_demo.server_environment()[local_demo.LANCE_MEM_POOL_VARIABLE] == "4294967296"


def test_pixano_is_reached_directly_even_with_a_proxy_in_the_shell(
    live_pixano: LivePixano, monkeypatch: pytest.MonkeyPatch
):
    for variable in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(variable, DEAD_PROXY)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    assert local_demo.answers(live_pixano.url)


def test_the_first_process_to_exit_is_the_one_returned():
    quick = local_demo.Child(
        "quick", subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({SHORT_SLEEP_SECONDS})"])
    )
    slow = local_demo.Child(
        "slow", subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({LONG_SLEEP_SECONDS})"])
    )
    try:
        assert local_demo.first_to_exit([slow, quick]) is quick
    finally:
        slow.process.kill()
        slow.process.wait()


@needs_ffmpeg
def test_a_port_already_served_is_refused_before_anything_starts(tmp_path: Path):
    port = _free_port()
    # A proxy in the shell does not hide the server already there.
    environment = {**os.environ, "http_proxy": DEAD_PROXY, "HTTP_PROXY": DEAD_PROXY}
    with running_pixano(tmp_path / "other-data", port):
        result = subprocess.run(
            [sys.executable, str(LAUNCHER), *_launcher_arguments(tmp_path, port)],
            capture_output=True,
            text=True,
            timeout=START_SECONDS,
            env=environment,
        )
    assert result.returncode == local_demo.FAILURE_EXIT_CODE
    assert "already answers" in result.stderr
    assert not (tmp_path / "pixano-data").exists()


@needs_ffmpeg
@needs_pixano_command
def test_one_command_imports_each_new_episode_and_ctrl_c_stops_both(v21_recording: Path, tmp_path: Path):
    port = _free_port()
    url = f"http://{LOCALHOST}:{port}"
    with running_launcher(_launcher_arguments(tmp_path, port), tmp_path) as (launcher, lines):
        _wait_until_running(lines)
        # LeRobot writes a session under the watched folder: here, a real recording copied in.
        shutil.copytree(v21_recording, tmp_path / "acq" / "session_01")
        _wait_for(lambda: _records(url) == RECORDED_EPISODES, ARRIVAL_SECONDS, "both episodes in Pixano")
        # Ctrl-C in its terminal: the signal reaches the launcher's process group.
        os.killpg(launcher.pid, signal.SIGINT)
        _assert_clean_stop(launcher, lines, tmp_path, url)
    assert any(" imported session_01 episodes 0, 1: " in line for line in lines), "\n".join(lines)


@needs_ffmpeg
@needs_pixano_command
@pytest.mark.parametrize(
    "stop_signal",
    [signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT],
    ids=[
        "SIGTERM (kill, docker stop)",
        "SIGHUP",
        "SIGINT (kill -INT, docker kill -s INT)",
        "SIGQUIT (Ctrl-backslash)",
    ],
)
def test_a_signal_sent_to_the_launcher_alone_stops_pixano_and_the_notifier(stop_signal: int, tmp_path: Path):
    port = _free_port()
    url = f"http://{LOCALHOST}:{port}"
    with running_launcher(_launcher_arguments(tmp_path, port), tmp_path) as (launcher, lines):
        _wait_until_running(lines)
        launcher.send_signal(stop_signal)
        _assert_clean_stop(launcher, lines, tmp_path, url)


@needs_ffmpeg
@needs_pixano_command
def test_a_second_ctrl_c_does_not_cut_the_stop_short(tmp_path: Path):
    port = _free_port()
    url = f"http://{LOCALHOST}:{port}"
    with running_launcher(_launcher_arguments(tmp_path, port), tmp_path) as (launcher, lines):
        _wait_until_running(lines)
        os.killpg(launcher.pid, signal.SIGINT)
        time.sleep(DOUBLE_CTRL_C_GAP_SECONDS)
        os.killpg(launcher.pid, signal.SIGINT)
        _assert_clean_stop(launcher, lines, tmp_path, url)


@needs_ffmpeg
@needs_pixano_command
def test_a_launcher_started_with_ctrl_c_ignored_still_stops_both_at_once(tmp_path: Path):
    port = _free_port()
    url = f"http://{LOCALHOST}:{port}"
    with running_launcher(_launcher_arguments(tmp_path, port), tmp_path, preexec_fn=_ignore_ctrl_c) as (
        launcher,
        lines,
    ):
        _wait_until_running(lines)
        launcher.send_signal(signal.SIGTERM)
        _assert_clean_stop(launcher, lines, tmp_path, url)
