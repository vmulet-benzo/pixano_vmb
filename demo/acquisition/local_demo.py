# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Run the acquisition demo on one machine: Pixano and the notifier side by side, without SSH.

Pixano runs on the acquisition machine itself. The notifier watches the recording folder (inotify on Linux,
kqueue on macOS: no polling) and, as soon as LeRobot has written an episode, sends it to Pixano over HTTP on
this machine: an upload of the episode's files, then an import into the dataset. Pixano announces the end of
each import to the open pages (``GET /io/events``), which show the new record by themselves::

    python local_demo.py --watch /path/to/recording --dataset robot_demo

Run it with the Python of the environment where Pixano is installed: it starts the ``pixano`` command next
to that Python, and the notifier with that Python. The notifier prints one line per episode; Pixano's own
output goes to a log file next to the data directory. Ctrl-C stops both: the two processes run in sessions of
their own, and the launcher passes each signal on once (a second Ctrl-C would force Pixano to quit at once).

With ``--lan``, Pixano also answers the other machines of the local network (no password: a demo only).
"""

from __future__ import annotations

import argparse
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from types import FrameType


KIT_DIR = Path(__file__).resolve().parent
NOTIFIER_SCRIPT = KIT_DIR / "notify_episodes.py"

DEFAULT_PORT = 7492
LOCAL_HOST = "127.0.0.1"
# Every interface of this machine, behind --lan: the other machines of the local network reach Pixano too.
LAN_HOST = "0.0.0.0"
DEFAULT_DATA_DIR = Path("~/pixano-demo-data")

# An add import whose new rows exceed about 100 MB in one table fails inside LanceDB with its default pool, and
# leaves a record without frames. 2 GiB carried an add of 209 MB (the value start_pixano.sh sets).
LANCE_MEM_POOL_VARIABLE = "LANCE_MEM_POOL_SIZE"
DEFAULT_LANCE_MEM_POOL_SIZE = 2 * 1024**3
# Variables of a full deployment: with the job queue's database set, the server would hand its imports to a
# worker that this demo does not run.
DEPLOYMENT_VARIABLES = ("PIXANO_DATABASE_URL",)

# Pixano yields to the recording: its imports extract frames with ffmpeg, which must not slow LeRobot down.
DEFAULT_NICENESS = 10

# The first start imports LanceDB and builds the application: slow on a small machine.
PIXANO_START_SECONDS = 180.0
PIXANO_ANSWER_TIMEOUT_SECONDS = 5.0
PIXANO_START_RETRY_SECONDS = 0.5
# Pixano ends its event streams, then finishes the requests in flight; the notifier stops at once.
STOP_SECONDS = 15.0
LOG_TAIL_CHARACTERS = 3000

# LeRobot encodes its videos in AV1 by default; Pixano extracts their frames with ffmpeg.
AV1_DECODER_MARKERS = ("av1", "dav1d")
# A UDP socket "connected" to an address outside any local network names the interface of the default route,
# without sending anything.
ROUTE_PROBE_ADDRESS = ("10.255.255.255", 1)

FAILURE_EXIT_CODE = 1


class LauncherError(Exception):
    """The demo cannot start: the message says why and what to do."""


def pixano_command() -> Path:
    """The ``pixano`` command of the environment this Python belongs to.

    Raises:
        LauncherError: This Python's environment has no ``pixano`` command.
    """
    candidate = Path(sys.executable).with_name("pixano")
    if candidate.is_file():
        return candidate
    found = shutil.which("pixano")
    if found:
        return Path(found)
    raise LauncherError(
        f"no 'pixano' command next to {sys.executable}: run this script with the Python of the environment "
        "where Pixano is installed (for example ~/pixano-demo-venv/bin/python)."
    )


def check_ffmpeg() -> list[str]:
    """Check that ffmpeg and ffprobe are installed, and say whether ffmpeg decodes AV1.

    Returns:
        Warnings to print: none when ffmpeg decodes AV1.

    Raises:
        LauncherError: ffmpeg or ffprobe is missing.
    """
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise LauncherError(
            f"{' and '.join(missing)} not found: Pixano extracts the video frames with them. Install ffmpeg "
            "(sudo apt install ffmpeg), or start this script from the activated LeRobot environment, which has it."
        )
    listing = subprocess.run(
        ["ffmpeg", "-hide_banner", "-decoders"], capture_output=True, text=True, check=False
    ).stdout.lower()
    video_decoders = [line for line in listing.splitlines() if line.lstrip().startswith("v")]
    if any(marker in line for line in video_decoders for marker in AV1_DECODER_MARKERS):
        return []
    return [
        "this ffmpeg lists no AV1 decoder: LeRobot encodes its videos in AV1 by default, and their import "
        "would fail. Prefer an ffmpeg with dav1d (the LeRobot environment's, or sudo apt install ffmpeg)."
    ]


def lan_address() -> str | None:
    """This machine's address on the local network, or None when it has no network."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(ROUTE_PROBE_ADDRESS)
            return str(probe.getsockname()[0])
        except OSError:
            return None


def server_environment() -> dict[str, str]:
    """The environment of the Pixano server: this one, with LanceDB's pool and without the job queue."""
    environment = dict(os.environ)
    environment.setdefault(LANCE_MEM_POOL_VARIABLE, str(DEFAULT_LANCE_MEM_POOL_SIZE))
    for name in DEPLOYMENT_VARIABLES:
        environment.pop(name, None)
    return environment


def answers(url: str) -> bool:
    """Whether a Pixano server answers at ``url``."""
    try:
        with urllib.request.urlopen(f"{url}/datasets", timeout=PIXANO_ANSWER_TIMEOUT_SECONDS):
            return True
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return False


def log_tail(log_path: Path) -> str:
    """The end of a log file, or an empty string when there is none."""
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")[-LOG_TAIL_CHARACTERS:]
    except OSError:
        return ""


def wait_until_answering(process: subprocess.Popen[bytes], url: str, log_path: Path) -> None:
    """Wait for the starting server to answer: a start-up wait, not a watch on the recording.

    Raises:
        LauncherError: The server stopped, or did not answer within PIXANO_START_SECONDS.
    """
    deadline = time.monotonic() + PIXANO_START_SECONDS
    while not answers(url):
        if process.poll() is not None:
            raise LauncherError(f"Pixano stopped while starting (see {log_path}):\n{log_tail(log_path)}")
        if time.monotonic() > deadline:
            raise LauncherError(f"Pixano did not answer within {PIXANO_START_SECONDS:.0f} s (see {log_path}).")
        time.sleep(PIXANO_START_RETRY_SECONDS)


def interrupt(processes: Sequence[subprocess.Popen[bytes]]) -> None:
    """Send Ctrl-C (SIGINT) to the processes still running: once, they stop cleanly."""
    for process in processes:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)


def wait_or_kill(processes: Sequence[subprocess.Popen[bytes]]) -> None:
    """Wait for the processes to stop, and kill those still running after STOP_SECONDS."""
    deadline = time.monotonic() + STOP_SECONDS
    for process in processes:
        try:
            process.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def first_to_exit(processes: Sequence[subprocess.Popen[bytes]]) -> subprocess.Popen[bytes]:
    """Block until one of the processes exits (one waiting thread each, no polling), and return it."""
    exited: queue.Queue[subprocess.Popen[bytes]] = queue.Queue()

    def report_exit(process: subprocess.Popen[bytes]) -> None:
        process.wait()
        exited.put(process)

    for process in processes:
        threading.Thread(target=report_exit, args=(process,), daemon=True).start()
    return exited.get()


def _stop_on_signal(signum: int, frame: FrameType | None) -> None:
    """SIGTERM (kill, systemd) and SIGHUP (terminal closed) stop the demo as Ctrl-C does."""
    raise KeyboardInterrupt


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument(
        "--watch",
        type=Path,
        required=True,
        help="The recording: one LeRobot folder, or a parent folder of session folders (it may not exist yet).",
    )
    parser.add_argument("--dataset", required=True, help="The Pixano dataset, created by the first episode.")
    parser.add_argument(
        "--data", type=Path, default=DEFAULT_DATA_DIR, help=f"Pixano's data directory (default {DEFAULT_DATA_DIR})."
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Pixano's port (default {DEFAULT_PORT}).")
    parser.add_argument(
        "--lan",
        action="store_true",
        help="Also answer the other machines of the local network (no password: a trusted network only).",
    )
    parser.add_argument(
        "--niceness",
        type=int,
        default=DEFAULT_NICENESS,
        help=f"How much Pixano yields to the recording (nice, default {DEFAULT_NICENESS}; 0 to disable).",
    )
    parser.add_argument("--state-dir", type=Path, help="The notifier's journal folder (default ~/.pixano-notifier).")
    arguments = parser.parse_args(argv)
    if not arguments.dataset.strip():
        parser.error("--dataset is empty")
    return arguments


def prepare(data_dir: Path, local_url: str) -> Path:
    """Check what the demo needs, initialise the data directory if needed, and return the ``pixano`` command.

    Raises:
        LauncherError: Something is missing, or a server already answers at ``local_url``.
    """
    pixano = pixano_command()
    for warning in check_ffmpeg():
        print(f"warning: {warning}", flush=True)
    if answers(local_url):
        raise LauncherError(f"a server already answers at {local_url}: stop it, or choose another --port.")
    if not (data_dir / "library").is_dir():
        initialised = subprocess.run([str(pixano), "init", str(data_dir)], check=False)
        if initialised.returncode != 0:
            raise LauncherError(f"'pixano init {data_dir}' failed (exit {initialised.returncode}).")
    return pixano


def main(argv: Sequence[str] | None = None) -> int:
    """Command line entry point."""
    arguments = parse_arguments(argv)
    data_dir = arguments.data.expanduser().absolute()
    watch = arguments.watch.expanduser().absolute()
    host = LAN_HOST if arguments.lan else LOCAL_HOST
    local_url = f"http://{LOCAL_HOST}:{arguments.port}"
    log_path = data_dir.with_name(f"{data_dir.name}-server.log")
    processes: list[subprocess.Popen[bytes]] = []
    signal.signal(signal.SIGTERM, _stop_on_signal)
    signal.signal(signal.SIGHUP, _stop_on_signal)
    try:
        pixano = prepare(data_dir, local_url)
        niceness = arguments.niceness
        with log_path.open("ab") as log_file:
            server = subprocess.Popen(
                [str(pixano), "server", "run", str(data_dir), "--host", host, "--port", str(arguments.port)],
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=server_environment(),
                # Out of the terminal's process group: Ctrl-C reaches this launcher alone, which passes it on.
                start_new_session=True,
                preexec_fn=(lambda: os.nice(niceness)) if niceness else None,
            )
        processes.append(server)
        print(f"Pixano is starting (its log: {log_path})...", flush=True)
        wait_until_answering(server, local_url, log_path)
        print(f"Pixano: {local_url}  (open it in a browser on this machine)", flush=True)
        if arguments.lan:
            address = lan_address()
            reachable = f"http://{address}:{arguments.port}" if address else f"port {arguments.port} of this machine"
            print(f"From the local network: {reachable}  (no password)", flush=True)
        notifier_command = [sys.executable, str(NOTIFIER_SCRIPT), "--watch", str(watch)]
        notifier_command += ["--dataset", arguments.dataset, "--pixano", local_url]
        if arguments.state_dir is not None:
            notifier_command += ["--state-dir", str(arguments.state_dir.expanduser())]
        processes.append(subprocess.Popen(notifier_command, start_new_session=True))
        print(f"Watching {watch}: each new episode goes to '{arguments.dataset}'. Ctrl-C stops both.", flush=True)
        exited = first_to_exit(processes)
        name, detail = ("Pixano", f"\n{log_tail(log_path)}") if exited is server else ("The notifier", "")
        print(f"error: {name} stopped (exit {exited.returncode}); stopping the demo.{detail}", file=sys.stderr)
        return FAILURE_EXIT_CODE
    except LauncherError as error:
        print(f"error: {error}", file=sys.stderr, flush=True)
        return FAILURE_EXIT_CODE
    except KeyboardInterrupt:
        return 0
    finally:
        # First, so that a terminal closed under the launcher (its prints failing) still stops them.
        interrupt(processes)
        if processes:
            try:
                print("stopping Pixano and the notifier...", flush=True)
            except OSError:
                pass  # The terminal is gone (SIGHUP): stop them all the same.
        wait_or_kill(processes)


if __name__ == "__main__":
    sys.exit(main())
