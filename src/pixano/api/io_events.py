# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""The events of the imports this process runs, handed to every stream that follows them.

An import of the HTTP API runs in a thread of this process (`pixano.datasets.io.jobs.JobRunner`).
Each time the runner changes the status of its job to running, done, error or cancelled, it hands the
job to `IMPORT_EVENTS`, which builds the event and hands it to every open `GET /io/events` stream: an
interface refreshes its library or its explorer once an import ends, instead of polling. A job
cancelled while it waits is heard when the runner reaches it; one cancelled while interrupted, which
no runner runs, is never heard.

The hub lives in the memory of this process. That is a shortcut taken for a demo, against the target
rules of `specs/architecture.md`: ARCH-8 keeps shared state out of the memory of one process of
`pixano-api`, and ARCH-20 wants a change that makes cached data stale to reach every replica the way
the events of the jobs do, through PostgreSQL. ARCH-9, already in force, says so of the events of
every job; the processing jobs follow it (`pixano.api.jobs.events`), these do not. The shortcut holds
only because the imports run in this process too: an import that another process runs, the command
line or another replica, is never heard here. And a stream hears only what happens while it is open:
nothing is replayed, so a client that reconnects refreshes once by itself.
"""

import asyncio
import json
import threading
from dataclasses import dataclass
from typing import Any, get_args

from pixano.datasets.io import ImportSpec
from pixano.datasets.io.jobs import JobRecord
from pixano.schemas import SchemaGroup


# The name of every import event in a stream (its `event:` field), which a browser listens for.
IMPORT_EVENT_TYPE = "import"

# How many events a stream holds for a client that has not read them yet. Past that, the oldest are
# dropped: an interface acts on the latest end of an import, so the newest events are the ones to keep.
SUBSCRIPTION_BACKLOG = 100

_MODE_FIELD = ImportSpec.model_fields["mode"]
# The modes an import runs in, and the one it runs in when its spec names none.
IMPORT_MODES = frozenset(get_args(_MODE_FIELD.annotation))
DEFAULT_IMPORT_MODE = _MODE_FIELD.default

_RECORDS_TABLE = SchemaGroup.RECORD.value


def import_event_payload(job: JobRecord) -> dict[str, Any]:
    """The event of an import job's status, as `GET /io/events` sends it.

    Args:
        job: The import job, as its store holds it after the change.

    Returns:
        `job_id` and `status`; `dataset_id`, the dataset's id once the import is done (before that,
        the job knows only the name its spec asks for); `dataset_name`, the name its spec asks for;
        `mode`, the mode the import runs in; `table_counts`, the rows it wrote per table, and
        `records`, those of the records table, once it is done; `error`, why it failed or stopped;
        `at`, when the change was recorded, in seconds since the Unix epoch.

        Until an import is done, and when it fails or is cancelled, `table_counts` is empty and
        `records` null: counts taken part way do not say what the library holds. An add that stops
        keeps the rows it has flushed, since only a completed import rolls back; a create that stops
        leaves the library as it was; a resumed import starts with the counts of its first attempt.
        The job's progress keeps them, at `GET /io/jobs/{job_id}`.
    """
    done = job.status == "done"
    dataset = job.spec.get("dataset")
    dataset_name = dataset.get("name") if isinstance(dataset, dict) else None
    mode = job.spec.get("mode", DEFAULT_IMPORT_MODE)
    counts = job.progress.get("table_counts")
    table_counts = dict(counts) if done and isinstance(counts, dict) else {}
    error = job.error.get("message") or job.error.get("type")
    return {
        "job_id": job.id,
        "status": job.status,
        "dataset_id": (job.dataset or None) if done else None,
        "dataset_name": str(dataset_name) if dataset_name else None,
        "mode": mode if isinstance(mode, str) and mode in IMPORT_MODES else None,
        "table_counts": table_counts,
        "records": table_counts.get(_RECORDS_TABLE),
        "error": str(error) if error else None,
        "at": job.updated_at,
    }


@dataclass(frozen=True)
class ImportEvent:
    """One import event.

    Attributes:
        id: Its identifier, increasing within this process.
        payload: What it says, built by `import_event_payload`.
    """

    id: int
    payload: dict[str, Any]

    def to_sse(self) -> str:
        """Render as a Server-Sent Event: its name, its identifier, its payload as one line of JSON."""
        return f"event: {IMPORT_EVENT_TYPE}\nid: {self.id}\ndata: {json.dumps(self.payload)}\n\n"


class ImportEventSubscription:
    """The events published since a stream opened, in their order: an async iterator.

    It ends only when the hub ends it, as the server stops (`ImportEventHub.end_streams`). Its queue
    is bounded: a client that falls behind loses its oldest events, never the newest, and never slows
    the import that publishes them. Close it when the stream ends; as a context manager, it closes
    itself.

    Attributes:
        dropped: How many events were dropped because the client fell behind.
    """

    def __init__(self, hub: "ImportEventHub", loop: asyncio.AbstractEventLoop, backlog: int) -> None:
        """Create a subscription read on `loop`, holding at most `backlog` events."""
        self._hub = hub
        self._loop = loop
        # None, queued after the last event, marks the end.
        self._queue: asyncio.Queue[ImportEvent | None] = asyncio.Queue(maxsize=backlog)
        self._ended = False
        self.dropped = 0

    def deliver(self, event: ImportEvent) -> None:
        """Hand an event over from any thread, without waiting for the stream to read it.

        Raises:
            RuntimeError: The event loop that reads the subscription is closed.
        """
        self._loop.call_soon_threadsafe(self._offer, event)

    def end(self) -> None:
        """End the subscription from any thread: its reader gets the events it holds, then the end.

        Raises:
            RuntimeError: The event loop that reads the subscription is closed.
        """
        self._loop.call_soon_threadsafe(self._offer, None)

    def _offer(self, item: ImportEvent | None) -> None:
        """Queue an event, or the end, on the subscription's own loop, dropping the oldest when full."""
        if self._queue.full():
            self._queue.get_nowait()
            self.dropped += 1
        self._queue.put_nowait(item)

    def close(self) -> None:
        """Stop following the events."""
        self._hub.unsubscribe(self)

    def __enter__(self) -> "ImportEventSubscription":
        """Use the subscription for the length of a block."""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Close the subscription once the block ends, however it ends."""
        self.close()

    def __aiter__(self) -> "ImportEventSubscription":
        """Iterate over the events as they come."""
        return self

    async def __anext__(self) -> ImportEvent:
        """Wait for the next event.

        Raises:
            StopAsyncIteration: The hub ended the subscription.
        """
        if not self._ended:
            event = await self._queue.get()
            if event is not None:
                return event
            self._ended = True
        raise StopAsyncIteration


class ImportEventHub:
    """Hands each import event to every open subscription, from whichever thread publishes it."""

    def __init__(self, backlog: int = SUBSCRIPTION_BACKLOG) -> None:
        """Create a hub whose subscriptions each hold at most `backlog` events."""
        self._backlog = backlog
        # The imports publish from their own threads, the streams subscribe from the server's loop.
        self._lock = threading.Lock()
        self._subscriptions: set[ImportEventSubscription] = set()
        self._last_id = 0

    @property
    def subscription_count(self) -> int:
        """How many subscriptions are open."""
        with self._lock:
            return len(self._subscriptions)

    def subscribe(self) -> ImportEventSubscription:
        """Follow the events published from now on, read on the running event loop.

        Raises:
            RuntimeError: No event loop is running in this thread.
        """
        subscription = ImportEventSubscription(self, asyncio.get_running_loop(), self._backlog)
        with self._lock:
            self._subscriptions.add(subscription)
        return subscription

    def unsubscribe(self, subscription: ImportEventSubscription) -> None:
        """Stop handing events to a subscription; one already closed is left as it is."""
        with self._lock:
            self._subscriptions.discard(subscription)

    def publish(self, payload: dict[str, Any]) -> ImportEvent:
        """Give the next identifier to an event and hand it to every subscription, without waiting.

        The lock is held while the event is handed over, so that every subscription receives the
        events in the order of their identifiers, whichever threads publish them.
        """
        with self._lock:
            self._last_id += 1
            event = ImportEvent(id=self._last_id, payload=payload)
            for subscription in tuple(self._subscriptions):
                try:
                    subscription.deliver(event)
                except RuntimeError:
                    # Its event loop is closed: the stream that read it ended without closing it.
                    self._subscriptions.discard(subscription)
        return event

    def publish_job(self, job: JobRecord) -> None:
        """Publish the status of an import job: what the API's import runners are told to call."""
        self.publish(import_event_payload(job))

    def end_streams(self) -> None:
        """End every open subscription, as the server stops: each stream sends what it holds, then ends.

        A stream never ends by itself, and a server waits for its open responses before it stops: left
        open, one browser tab would hold it until its graceful shutdown bound cancels the stream. The
        hub lets go of the subscriptions it ends, and is not closed: a subscription opened afterwards,
        as a server started later in the same process opens one, is heard as before.
        """
        with self._lock:
            ending = tuple(self._subscriptions)
            self._subscriptions.clear()
            for subscription in ending:
                try:
                    subscription.end()
                except RuntimeError:
                    # Its event loop is closed: nothing reads it any more.
                    pass


IMPORT_EVENTS = ImportEventHub()
"""The hub of this process: the API's import runners publish to it, and `GET /io/events` reads it."""
