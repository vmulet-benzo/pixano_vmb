# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Wait for changes in folders without polling: Linux inotify or macOS kqueue, standard library only.

The notifier that runs on the acquisition machine must learn that LeRobot wrote a file without reading the
folder again on a timer. Both kernels tell a process about it: Linux through inotify, reached here through
ctypes since the standard library has no binding for it, macOS and the BSDs through kqueue
(``select.kqueue``). This module puts the two behind one small interface::

    with open_file_watcher() as watcher:
        watcher.watch([folder, folder / "meta", folder / "meta" / "episodes.jsonl"])
        changed = watcher.wait()  # blocks until something changed: the paths that did
        changed = watcher.wait(timeout=0.3)  # or until the timeout: [] when nothing changed

``watch`` sets the paths to watch: it adds the new ones and drops those left out. ``wait`` blocks on the
kernel's descriptor until an event arrives, which is not polling: the process sleeps until the kernel
wakes it. ``wake``, from another thread, ends a blocked ``wait``. ``close`` releases the descriptors.

What is heard:

- a watched directory: an entry created, deleted, or moved in or out; with inotify, also a file in it
  written, or closed after writing (``IN_MODIFY``, ``IN_CLOSE_WRITE``);
- a watched file: its content written or extended, its attributes changed, the file deleted or renamed.
  inotify hears a file's writes through its directory, so it watches the file's directory; kqueue watches
  the file itself (``EVFILT_VNODE`` on a descriptor opened with ``O_EVTONLY``, which does not keep its
  volume from being unmounted). Reading a file or listing a directory is never heard, so a reader that
  reacts to the events does not wake itself.

Neither backend recurses: the caller passes every directory it wants to hear, and passes them again after
a new subdirectory appears (the event of its creation says so). A path that does not exist is skipped; a
watched path that is deleted or moved away is dropped, and added back by the next ``watch`` that names it
once it exists again.

When neither inotify nor kqueue can be used, `open_file_watcher` raises `FileEventsUnavailableError`: it
never falls back to reading the folders on a timer.

Run it alone to check that the events work on a machine (one line per change, Ctrl-C to stop)::

    python3 fs_events.py /path/to/folder [...]
"""

from __future__ import annotations

import ctypes
import errno
import math
import os
import select
import stat
import struct
import sys
from abc import ABC, abstractmethod
from collections.abc import Iterable
from pathlib import Path
from types import TracebackType


# inotify(7) bits, from <sys/inotify.h>.
IN_MODIFY = 0x00000002
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
# What a watched directory reports: an entry created, deleted or moved in or out, a file in it written or
# closed after writing, and the directory itself deleted or moved away (its watch is then dropped).
# IN_ONLYDIR refuses a path that turned into a file meanwhile.
INOTIFY_DIRECTORY_MASK = (
    IN_CLOSE_WRITE
    | IN_MOVED_TO
    | IN_MOVED_FROM
    | IN_CREATE
    | IN_DELETE
    | IN_MODIFY
    | IN_DELETE_SELF
    | IN_MOVE_SELF
    | IN_ONLYDIR
)
# The header of each event the kernel writes: int wd, uint32 mask, uint32 cookie, uint32 len, then len
# bytes of the entry's name, padded with NUL bytes.
INOTIFY_EVENT_HEADER = struct.Struct("iIII")
# One read takes many events: each is a header and a name of at most NAME_MAX + 1 bytes.
INOTIFY_READ_BYTES = 64 * 1024
# The watch descriptor of the kernel's queue overflow event, which names no watch.
INOTIFY_NO_WATCH = -1

# How many kqueue events one wait takes at most; more stay queued for the next wait.
KQUEUE_MAX_EVENTS_PER_WAIT = 256

MILLISECONDS_PER_SECOND = 1000
WAKE_BYTE = b"\0"
WAKE_PIPE_READ_BYTES = 4096


class FileEventsUnavailableError(Exception):
    """This system offers neither inotify nor kqueue: the folders cannot be watched without polling."""


class FileWatcher(ABC):
    """Watches paths, and blocks until one of them changes.

    One thread calls `watch`, `wait` and `close`; another thread may call `wake` until `close`.

    Attributes:
        backend: The kernel interface: "inotify" or "kqueue".
    """

    backend = ""

    def __init__(self) -> None:
        """Create the pipe that `wake` writes to, which every `wait` watches too."""
        self._wake_reader, self._wake_writer = os.pipe()
        os.set_blocking(self._wake_reader, False)
        os.set_blocking(self._wake_writer, False)
        self._closed = False

    @property
    @abstractmethod
    def watched(self) -> frozenset[Path]:
        """The paths watched now: directories, and files for a backend that watches files themselves."""

    def watch(self, paths: Iterable[Path]) -> None:
        """Watch these paths from now on, and only them.

        Args:
            paths: Directories, whose entries are heard, and files, whose writes are heard. A path that
                does not exist, or is neither a directory nor a regular file, is skipped.

        Raises:
            OSError: The system refuses one more watch (a limit on descriptors or watches is reached).
        """
        wanted = {target for target in (self._target(Path(path)) for path in paths) if target is not None}
        for path in self.watched - wanted:
            self._remove(path)
        for path in sorted(wanted - self.watched):
            self._add(path)

    @abstractmethod
    def wait(self, timeout: float | None = None) -> list[Path]:
        """Block until something watched changes, or the timeout ends, or `wake` is called.

        Args:
            timeout: The longest wait, in seconds; None waits for as long as it takes.

        Returns:
            The paths that changed, as far as the backend says: an entry of a watched directory, or a
            watched path itself. Empty when the wait ended without a change.
        """

    def wake(self) -> None:
        """End a `wait` blocked in another thread: it returns what changed so far, maybe nothing."""
        if self._closed:
            return
        try:
            os.write(self._wake_writer, WAKE_BYTE)
        except BlockingIOError:
            # The pipe is full: a wake is pending already.
            pass

    def close(self) -> None:
        """Stop watching and release the descriptors."""
        if self._closed:
            return
        self._closed = True
        self._close_backend()
        os.close(self._wake_reader)
        os.close(self._wake_writer)

    def __enter__(self) -> FileWatcher:
        """Use the watcher for the length of a block."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the watcher once the block ends, however it ends."""
        self.close()

    @abstractmethod
    def _target(self, path: Path) -> Path | None:
        """What to watch for ``path``: itself, its directory, or None when it cannot be watched."""

    @abstractmethod
    def _add(self, path: Path) -> None:
        """Start watching ``path``; a path that vanished meanwhile is skipped."""

    @abstractmethod
    def _remove(self, path: Path) -> None:
        """Stop watching ``path``."""

    @abstractmethod
    def _close_backend(self) -> None:
        """Release the backend's own descriptors."""

    def _drain_wake_pipe(self) -> None:
        try:
            while os.read(self._wake_reader, WAKE_PIPE_READ_BYTES):
                pass
        except BlockingIOError:
            pass


def _file_type(path: Path) -> int | None:
    """The type bits of a path (``stat.S_IFDIR``, ``stat.S_IFREG``...), or None when it does not exist."""
    try:
        return stat.S_IFMT(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return None


# ----------------------------------------------------------------------
# Linux: inotify, through ctypes
# ----------------------------------------------------------------------


def _inotify_library() -> ctypes.CDLL:
    """The C library this Python runs on (glibc or musl), with its three inotify functions typed.

    Raises:
        OSError: The C library has no inotify.
    """
    library = ctypes.CDLL(None, use_errno=True)
    try:
        functions = (library.inotify_init1, library.inotify_add_watch, library.inotify_rm_watch)
    except AttributeError:
        raise OSError(errno.ENOSYS, "the C library has no inotify functions") from None
    init, add_watch, remove_watch = functions
    init.argtypes = [ctypes.c_int]
    init.restype = ctypes.c_int
    add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    add_watch.restype = ctypes.c_int
    remove_watch.argtypes = [ctypes.c_int, ctypes.c_int]
    remove_watch.restype = ctypes.c_int
    return library


class InotifyWatcher(FileWatcher):
    """Linux inotify: one watch per directory; a file is heard through its directory."""

    backend = "inotify"

    def __init__(self) -> None:
        """Open an inotify instance, non-blocking: `wait` sleeps in poll(2) on it and on the wake pipe.

        Raises:
            OSError: inotify cannot be used (no C function, or the limit of instances is reached).
        """
        super().__init__()
        try:
            self._library = _inotify_library()
            # IN_NONBLOCK and IN_CLOEXEC are O_NONBLOCK and O_CLOEXEC, as <sys/inotify.h> defines them.
            descriptor = self._library.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if descriptor < 0:
                code = ctypes.get_errno()
                raise OSError(code, f"inotify_init1 failed: {os.strerror(code)}")
        except OSError:
            super().close()
            raise
        self._descriptor = descriptor
        self._watches: dict[Path, int] = {}
        self._paths: dict[int, Path] = {}
        self._poller = select.poll()
        self._poller.register(self._descriptor, select.POLLIN)
        self._poller.register(self._wake_reader, select.POLLIN)

    @property
    def watched(self) -> frozenset[Path]:
        """The directories watched now."""
        return frozenset(self._watches)

    def wait(self, timeout: float | None = None) -> list[Path]:
        """Sleep in poll(2) until the kernel queues events, or the timeout, or a wake; read every event."""
        milliseconds = None if timeout is None else math.ceil(max(timeout, 0.0) * MILLISECONDS_PER_SECOND)
        ready = {descriptor for descriptor, _ in self._poller.poll(milliseconds)}
        if self._wake_reader in ready:
            self._drain_wake_pipe()
        if self._descriptor not in ready:
            return []
        changed: list[Path] = []
        while True:
            try:
                data = os.read(self._descriptor, INOTIFY_READ_BYTES)
            except BlockingIOError:
                return changed
            changed.extend(self._parse(data))

    def _parse(self, data: bytes) -> list[Path]:
        """The paths named by a buffer of inotify events; forget the watches the kernel dropped."""
        changed: list[Path] = []
        offset = 0
        while offset + INOTIFY_EVENT_HEADER.size <= len(data):
            descriptor, mask, _cookie, name_length = INOTIFY_EVENT_HEADER.unpack_from(data, offset)
            offset += INOTIFY_EVENT_HEADER.size
            name = data[offset : offset + name_length].rstrip(b"\0")
            offset += name_length
            if mask & IN_Q_OVERFLOW or descriptor == INOTIFY_NO_WATCH:
                # Events were lost: anything watched may have changed.
                changed.extend(self._watches)
                continue
            directory = self._paths.get(descriptor)
            if directory is None:
                continue
            changed.append(directory / os.fsdecode(name) if name else directory)
            if mask & IN_IGNORED:
                # The directory was deleted, or its file system unmounted: the kernel dropped the watch.
                self._forget(directory, descriptor)
            elif mask & IN_MOVE_SELF:
                # The watch would follow the directory to its new place: it no longer watches this path.
                self._remove(directory)
        return changed

    def _target(self, path: Path) -> Path | None:
        file_type = _file_type(path)
        if file_type == stat.S_IFDIR:
            return path
        if file_type == stat.S_IFREG:
            return path.parent
        return None

    def _add(self, path: Path) -> None:
        descriptor = self._library.inotify_add_watch(self._descriptor, os.fsencode(path), INOTIFY_DIRECTORY_MASK)
        if descriptor < 0:
            code = ctypes.get_errno()
            if code in (errno.ENOENT, errno.ENOTDIR):
                # Deleted, or replaced by a file, since it was listed: nothing to watch.
                return
            if code == errno.ENOSPC:
                raise OSError(code, "the inotify watch limit is reached: raise the sysctl fs.inotify.max_user_watches")
            raise OSError(code, f"cannot watch {path}: {os.strerror(code)}")
        self._watches[path] = descriptor
        self._paths[descriptor] = path

    def _remove(self, path: Path) -> None:
        descriptor = self._watches.get(path)
        if descriptor is None:
            return
        self._forget(path, descriptor)
        if descriptor not in self._watches.values():
            # Another path naming the same directory keeps the watch; otherwise it goes. An error means the
            # kernel dropped it already.
            self._library.inotify_rm_watch(self._descriptor, descriptor)

    def _forget(self, path: Path, descriptor: int) -> None:
        if self._watches.get(path) == descriptor:
            del self._watches[path]
        if self._paths.get(descriptor) == path:
            del self._paths[descriptor]

    def _close_backend(self) -> None:
        os.close(self._descriptor)
        self._watches.clear()
        self._paths.clear()


# ----------------------------------------------------------------------
# macOS and the BSDs: kqueue
# ----------------------------------------------------------------------


class KqueueWatcher(FileWatcher):
    """kqueue: one descriptor per watched directory or file, each with an EVFILT_VNODE filter."""

    backend = "kqueue"

    def __init__(self) -> None:
        """Open a kqueue that holds the wake pipe's read end; `wait` sleeps in kevent(2) on it."""
        super().__init__()
        self._kqueue = select.kqueue()
        # Written or extended, attributes changed (a truncation, or a rewrite in place), deleted, renamed, or
        # its volume revoked. The last three mean the path no longer names this file.
        self._gone_flags = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
        self._vnode_flags = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB | self._gone_flags
        # O_EVTONLY (macOS) opens for events only: the descriptor does not keep the volume from unmounting.
        self._open_flags = getattr(os, "O_EVTONLY", os.O_RDONLY) | os.O_CLOEXEC
        self._descriptors: dict[Path, int] = {}
        self._paths: dict[int, Path] = {}
        self._kqueue.control(
            [select.kevent(self._wake_reader, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)], 0
        )

    @property
    def watched(self) -> frozenset[Path]:
        """The directories and files watched now."""
        return frozenset(self._descriptors)

    def wait(self, timeout: float | None = None) -> list[Path]:
        """Sleep in kevent(2) until a watched vnode changes, or the timeout, or a wake."""
        events = self._kqueue.control(None, KQUEUE_MAX_EVENTS_PER_WAIT, None if timeout is None else max(timeout, 0.0))
        changed: list[Path] = []
        for event in events:
            if event.ident == self._wake_reader:
                self._drain_wake_pipe()
                continue
            path = self._paths.get(event.ident)
            if path is None:
                continue
            changed.append(path)
            if event.fflags & self._gone_flags:
                self._remove(path)
        return changed

    def _target(self, path: Path) -> Path | None:
        return path if _file_type(path) in (stat.S_IFDIR, stat.S_IFREG) else None

    def _add(self, path: Path) -> None:
        try:
            descriptor = os.open(path, self._open_flags)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as error:
            if error.errno == errno.EMFILE:
                raise OSError(
                    error.errno, "too many open files: kqueue holds one descriptor per watched path (ulimit -n)"
                ) from None
            raise
        event = select.kevent(
            descriptor,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=self._vnode_flags,
        )
        try:
            self._kqueue.control([event], 0)
        except OSError:
            os.close(descriptor)
            raise
        self._descriptors[path] = descriptor
        self._paths[descriptor] = path

    def _remove(self, path: Path) -> None:
        descriptor = self._descriptors.pop(path, None)
        if descriptor is None:
            return
        self._paths.pop(descriptor, None)
        # Closing the descriptor removes its filter from the kqueue.
        os.close(descriptor)

    def _close_backend(self) -> None:
        for descriptor in self._descriptors.values():
            os.close(descriptor)
        self._descriptors.clear()
        self._paths.clear()
        self._kqueue.close()


def open_file_watcher() -> FileWatcher:
    """The file events of this system: inotify on Linux, kqueue on macOS and the BSDs.

    Raises:
        FileEventsUnavailableError: Neither can be used here. There is no fallback that reads the folders
            on a timer.
    """
    if sys.platform.startswith("linux"):
        try:
            return InotifyWatcher()
        except OSError as error:
            raise FileEventsUnavailableError(f"inotify cannot be used on this machine: {error}") from None
    if hasattr(select, "kqueue"):
        return KqueueWatcher()
    raise FileEventsUnavailableError(
        f"no file event interface on {sys.platform}: the notifier needs Linux inotify or macOS kqueue, and does "
        "not fall back to reading the folders on a timer"
    )


def main(argv: list[str] | None = None) -> int:
    """Print one line per change in the given directories, until Ctrl-C: a check of the events on a machine."""
    folders = [Path(argument).expanduser().resolve() for argument in (sys.argv[1:] if argv is None else argv)]
    if not folders:
        print("usage: python3 fs_events.py <folder> [<folder>...]", file=sys.stderr)
        return 2
    try:
        watcher = open_file_watcher()
    except FileEventsUnavailableError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    with watcher:
        watcher.watch(folders)
        print(f"{watcher.backend}: watching {', '.join(str(path) for path in sorted(watcher.watched))}", flush=True)
        try:
            while True:
                for path in watcher.wait():
                    print(f"changed {path}", flush=True)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    sys.exit(main())
