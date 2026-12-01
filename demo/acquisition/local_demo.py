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
to that Python, and the notifier with that Python. The terminal shows the notifier, one line per step of each
episode; Pixano's own output goes to a log file next to the data directory.

Ctrl-C stops both. The two processes run in sessions of their own: Ctrl-C, SIGTERM, SIGQUIT and SIGHUP
(terminal closed) reach this launcher, which passes one SIGTERM on to each, and kills what is still running
after STOP_SECONDS. On Linux, they also receive SIGTERM if the launcher itself dies (kill -9).

With ``--lan``, Pixano also answers the other machines of the local network (no password: a demo only).
"""

from __future__ import annotations

import argparse
import ctypes
import http.client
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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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

# Passed on to Pixano and the notifier. uvicorn shuts down gracefully on SIGTERM even after another signal
# (a second SIGINT would force it to quit), and the notifier stops on SIGTERM as on Ctrl-C.
STOP_SIGNAL = signal.SIGTERM
# The signals that stop the demo besides Ctrl-C: kill or systemd, Ctrl-\, and a closed terminal.
STOPPING_SIGNALS = (signal.SIGTERM, signal.SIGQUIT, signal.SIGHUP)
# prctl(2): the signal a child receives when its parent dies (Linux only).
PR_SET_PDEATHSIG = 1

# LeRobot encodes its videos in AV1 by default, and Pixano extracts their frames with ffmpeg. FFmpeg's native
# "av1" decoder, and av1_cuvid or av1_qsv, decode with hardware acceleration only: they do not count.
SOFTWARE_AV1_DECODERS = ("libdav1d", "libaom-av1")
# A UDP socket "connected" to an address outside any local network names the interface of the default route,
# without sending anything.
ROUTE_PROBE_ADDRESS = ("10.255.255.255", 1)

# Pixano is on this machine: a proxy set in the shell (for apt, pip or the hub) must not carry these requests.
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

FAILURE_EXIT_CODE = 1


class LauncherError(Exception):
    """The demo cannot start: the message says why and what to do."""


@dataclass(frozen=True)
class Child:
    """A process the launcher started.

    Attributes:
        name: Its name in the launcher's messages.
        process: The process.
    """

    name: str
    process: subprocess.Popen[bytes]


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
    """Check that ffmpeg and ffprobe are installed, and say whether ffmpeg decodes AV1 in software.

    Returns:
        Warnings to print: none when ffmpeg has libdav1d or libaom-av1.

    Raises:
        LauncherError: ffmpeg or ffprobe is missing.
    """
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise LauncherError(
            f"{' and '.join(missing)} not found: Pixano extracts the video frames with them. Install ffmpeg "
            "(sudo apt install ffmpeg), or start this script from the activated LeRobot environment, which has it."
        )
    listing = subprocess.run(["ffmpeg", "-hide_banner", "-decoders"], capture_output=True, text=True, check=False)
    # A decoder line: its capability flags ("V....D" for a video decoder), its name, then its description.
    for line in listing.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].startswith("V") and fields[1] in SOFTWARE_AV1_DECODERS:
            return []
    return [
        "this ffmpeg has no software AV1 decoder (libdav1d or libaom-av1): LeRobot encodes its videos in AV1 "
        "by default, and their import would fail. Prefer the LeRobot environment's ffmpeg, or sudo apt install "
        "ffmpeg."
    ]


def lan_address() -> str | None:
    """This machine's address on the local network, or None when none is found."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(ROUTE_PROBE_ADDRESS)
            return str(probe.getsockname()[0])
        except OSError:
            pass
    # No default route (an isolated switch): the address the machine's own name resolves to, if not loopback.
    try:
        address = socket.gethostbyname(socket.gethostname())
    except OSError:
        return None
    return None if address.startswith("127.") else address


def server_host(lan: bool) -> str:
    """The address Pixano listens on: this machine only, or every interface with --lan."""
    return LAN_HOST if lan else LOCAL_HOST


def server_command(pixano: Path, data_dir: Path, host: str, port: int) -> list[str]:
    """The command that serves Pixano over ``data_dir``."""
    return [str(pixano), "server", "run", str(data_dir), "--host", host, "--port", str(port)]


def server_environment() -> dict[str, str]:
    """The environment of the Pixano server: this one, with LanceDB's pool and without the job queue."""
    environment = dict(os.environ)
    environment.setdefault(LANCE_MEM_POOL_VARIABLE, str(DEFAULT_LANCE_MEM_POOL_SIZE))
    for name in DEPLOYMENT_VARIABLES:
        environment.pop(name, None)
    return environment


def answers(url: str) -> bool:
    """Whether a Pixano server answers at ``url`` (directly, never through a proxy)."""
    try:
        with DIRECT_OPENER.open(f"{url}/datasets", timeout=PIXANO_ANSWER_TIMEOUT_SECONDS):
            return True
    except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError):
        return False


def log_tail(log_path: Path) -> str:
    """The end of a log file, or an empty string when there is none."""
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")[-LOG_TAIL_CHARACTERS:]
    except OSError:
        return ""


def say(message: str, error: bool = False) -> None:
    """Print a line of the launcher; a terminal closed under it (SIGHUP) must not stop the shutdown."""
    try:
        print(message, file=sys.stderr if error else sys.stdout, flush=True)
    except OSError:
        pass


def child_setup(niceness: int, launcher_pid: int) -> Callable[[], None]:
    """What each child does before it runs: yield to the recording, and stop if the launcher dies (Linux)."""

    def setup() -> None:
        if niceness:
            os.nice(niceness)
        if sys.platform.startswith("linux"):
            ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, STOP_SIGNAL)
            # The launcher died between the fork and prctl: nobody would stop this child.
            if os.getppid() != launcher_pid:
                os._exit(FAILURE_EXIT_CODE)

    return setup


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


def interrupt(children: Sequence[Child]) -> None:
    """Send STOP_SIGNAL to the children still running: once, they stop cleanly."""
    for child in children:
        if child.process.poll() is None:
            child.process.send_signal(STOP_SIGNAL)


def wait_or_kill(children: Sequence[Child]) -> list[str]:
    """Wait for the children to stop, kill those still running after STOP_SECONDS, and return their names."""
    killed = []
    deadline = time.monotonic() + STOP_SECONDS
    for child in children:
        try:
            child.process.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            child.process.kill()
            child.process.wait()
            killed.append(child.name)
    return killed


def first_to_exit(children: Sequence[Child]) -> Child:
    """Block until one of the children exits (one waiting thread each, no polling), and return it."""
    exited: queue.Queue[Child] = queue.Queue()

    def report_exit(child: Child) -> None:
        child.process.wait()
        exited.put(child)

    for child in children:
        threading.Thread(target=report_exit, args=(child,), daemon=True).start()
    return exited.get()


def _stop_on_signal(signum: int, frame: FrameType | None) -> None:
    """SIGTERM, SIGQUIT and SIGHUP stop the demo as Ctrl-C does."""
    raise KeyboardInterrupt


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument(
        "--watch",
        type=Path,
        required=True,
        help="The recording: the LeRobot folder (it may not exist yet), or its direct parent folder.",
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
    if arguments.niceness < 0:
        parser.error("--niceness must be 0 or more (a negative niceness needs root)")
    return arguments


def prepare(data_dir: Path, local_url: str) -> Path:
    """Check what the demo needs, initialise the data directory if needed, and return the ``pixano`` command.

    Raises:
        LauncherError: Something is missing, or a server already answers at ``local_url``.
    """
    pixano = pixano_command()
    for warning in check_ffmpeg():
        say(f"warning: {warning}")
    if answers(local_url):
        raise LauncherError(
            f"a server already answers at {local_url}: stop it (an earlier launch? pkill -f 'pixano server run'), "
            "or choose another --port."
        )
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
    local_url = f"http://{LOCAL_HOST}:{arguments.port}"
    log_path = data_dir.with_name(f"{data_dir.name}-server.log")
    children: list[Child] = []
    for stopping in STOPPING_SIGNALS:
        # nohup's SIG_IGN stays: whoever ran it under nohup wants it to outlive the terminal.
        if signal.getsignal(stopping) is not signal.SIG_IGN:
            signal.signal(stopping, _stop_on_signal)
    try:
        pixano = prepare(data_dir, local_url)
        setup = child_setup(arguments.niceness, os.getpid())
        try:
            log_file = log_path.open("ab")
        except OSError as error:
            raise LauncherError(f"cannot write Pixano's log {log_path}: {error}") from error
        with log_file:
            server = subprocess.Popen(
                server_command(pixano, data_dir, server_host(arguments.lan), arguments.port),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=server_environment(),
                # Out of the terminal's process group: Ctrl-C reaches this launcher alone, which passes it on.
                start_new_session=True,
                preexec_fn=setup,
            )
        children.append(Child("Pixano", server))
        say(f"Pixano is starting (its log: {log_path})...")
        wait_until_answering(server, local_url, log_path)
        say(f"Pixano: {local_url}  (open it in a browser on this machine)")
        if arguments.lan:
            address = lan_address()
            reachable = f"http://{address}:{arguments.port}" if address else f"port {arguments.port} of this machine"
            say(f"From the local network: {reachable}  (no password)")
        notifier_command = [sys.executable, str(NOTIFIER_SCRIPT), "--watch", str(watch)]
        notifier_command += ["--dataset", arguments.dataset, "--pixano", local_url]
        if arguments.state_dir is not None:
            notifier_command += ["--state-dir", str(arguments.state_dir.expanduser())]
        notifier = subprocess.Popen(notifier_command, start_new_session=True, preexec_fn=child_setup(0, os.getpid()))
        children.append(Child("the notifier", notifier))
        say(f"Watching {watch}: each new episode goes to '{arguments.dataset}'. Ctrl-C stops both.")
        exited = first_to_exit(children)
        detail = f"\n{log_tail(log_path)}" if exited.process is server else ""
        say(f"error: {exited.name} stopped (exit {exited.process.returncode}); stopping the demo.{detail}", error=True)
        return FAILURE_EXIT_CODE
    except LauncherError as error:
        say(f"error: {error}", error=True)
        return FAILURE_EXIT_CODE
    except KeyboardInterrupt:
        return 0
    finally:
        # A second Ctrl-C must not cut the shutdown short: from here on, the launcher ignores them.
        for stopping in (signal.SIGINT, *STOPPING_SIGNALS):
            signal.signal(stopping, signal.SIG_IGN)
        interrupt(children)
        if children:
            say("stopping Pixano and the notifier...")
        for name in wait_or_kill(children):
            say(f"{name} did not stop within {STOP_SECONDS:.0f} s: killed.", error=True)


if __name__ == "__main__":
    sys.exit(main())
