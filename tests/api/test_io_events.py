# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================

"""Tests for the hub of the import events, and for the payload it builds from a job."""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from pixano.api.io_events import (
    DEFAULT_IMPORT_MODE,
    IMPORT_EVENT_TYPE,
    ImportEvent,
    ImportEventHub,
    ImportEventSubscription,
    import_event_payload,
)
from pixano.datasets.io.jobs import JobRecord, JobStore


# Long enough for an event handed from another thread to arrive, short enough that a lost event fails
# the test rather than hold it.
EVENT_TIMEOUT_S = 5.0

# How long a subscription is watched for an event that must not come.
SILENCE_S = 0.2

# A subscription's backlog, small enough to overflow in a test.
SMALL_BACKLOG = 3


def _publish_from_another_thread(hub: ImportEventHub, payloads: list[dict]) -> None:
    """Publish the payloads in order from a thread of their own, as an import's thread does."""

    def publish_all() -> None:
        for payload in payloads:
            hub.publish(payload)

    thread = threading.Thread(target=publish_all)
    thread.start()
    thread.join()


class TestTheHub:
    def test_an_event_published_from_another_thread_reaches_an_async_subscriber(self) -> None:
        hub = ImportEventHub()

        async def scenario() -> list[ImportEvent]:
            with hub.subscribe() as events:
                _publish_from_another_thread(hub, [{"job_id": "first"}, {"job_id": "second"}])
                return [await asyncio.wait_for(anext(events), timeout=EVENT_TIMEOUT_S) for _ in range(2)]

        first, second = asyncio.run(scenario())

        assert (first.payload, second.payload) == ({"job_id": "first"}, {"job_id": "second"})
        assert first.id < second.id, "the identifiers increase in the order of publication"

    def test_every_subscription_hears_the_same_event(self) -> None:
        hub = ImportEventHub()

        async def scenario() -> list[ImportEvent]:
            with hub.subscribe() as one, hub.subscribe() as other:
                _publish_from_another_thread(hub, [{"job_id": "j"}])
                return [await asyncio.wait_for(anext(events), timeout=EVENT_TIMEOUT_S) for events in (one, other)]

        heard_by_one, heard_by_other = asyncio.run(scenario())

        assert heard_by_one == heard_by_other

    def test_a_subscriber_that_falls_behind_loses_the_oldest_events(self) -> None:
        hub = ImportEventHub(backlog=SMALL_BACKLOG)
        published = [{"index": index} for index in range(SMALL_BACKLOG + 2)]

        async def scenario() -> tuple[list[dict], int]:
            with hub.subscribe() as events:
                _publish_from_another_thread(hub, published)
                # The deliveries are queued on this loop: yielding once lets them all run.
                await asyncio.sleep(0)
                kept = [await asyncio.wait_for(anext(events), timeout=EVENT_TIMEOUT_S) for _ in range(SMALL_BACKLOG)]
                return [event.payload for event in kept], events.dropped

        kept, dropped = asyncio.run(scenario())

        assert kept == published[-SMALL_BACKLOG:]
        assert dropped == len(published) - SMALL_BACKLOG

    def test_a_closed_subscription_hears_nothing_more(self) -> None:
        hub = ImportEventHub()

        async def scenario() -> int:
            events = hub.subscribe()
            assert hub.subscription_count == 1
            events.close()
            _publish_from_another_thread(hub, [{"job_id": "j"}])
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(anext(events), timeout=SILENCE_S)
            return hub.subscription_count

        assert asyncio.run(scenario()) == 0

    def test_a_subscription_leaving_its_block_is_closed(self) -> None:
        hub = ImportEventHub()

        async def scenario() -> None:
            with hub.subscribe():
                assert hub.subscription_count == 1

        asyncio.run(scenario())

        assert hub.subscription_count == 0

    def test_a_subscription_whose_event_loop_has_closed_is_let_go(self) -> None:
        """Its stream ended without closing it: publishing must neither fail nor keep it."""
        hub = ImportEventHub()

        async def subscribe_and_leave() -> None:
            hub.subscribe()

        asyncio.run(subscribe_and_leave())
        hub.publish({"job_id": "j"})

        assert hub.subscription_count == 0

    def test_subscribing_outside_an_event_loop_is_refused(self) -> None:
        with pytest.raises(RuntimeError):
            ImportEventHub().subscribe()


async def _drain(events: ImportEventSubscription) -> list[dict]:
    """Read a subscription to its end, or fail the test if it never ends."""

    async def read_all() -> list[dict]:
        return [event.payload async for event in events]

    return await asyncio.wait_for(read_all(), timeout=EVENT_TIMEOUT_S)


class TestEndingTheStreams:
    """What the server does as it stops, so that no open stream holds it."""

    def test_each_subscription_hears_the_events_it_holds_then_ends(self) -> None:
        hub = ImportEventHub()

        async def scenario() -> tuple[list[dict], list[dict], int]:
            with hub.subscribe() as one, hub.subscribe() as other:
                _publish_from_another_thread(hub, [{"job_id": "last before the stop"}])
                hub.end_streams()
                return await _drain(one), await _drain(other), hub.subscription_count

        heard_by_one, heard_by_other, still_open = asyncio.run(scenario())

        assert heard_by_one == heard_by_other == [{"job_id": "last before the stop"}]
        assert still_open == 0, "the hub lets go of the subscriptions it ended"

    def test_an_ended_subscription_stays_ended(self) -> None:
        hub = ImportEventHub()

        async def scenario() -> list[dict]:
            with hub.subscribe() as events:
                hub.end_streams()
                await _drain(events)
                _publish_from_another_thread(hub, [{"job_id": "after the stop"}])
                return await _drain(events)

        assert asyncio.run(scenario()) == []

    def test_a_subscription_whose_backlog_is_full_still_ends(self) -> None:
        """The end displaces the oldest event rather than wait for room: the server is stopping."""
        hub = ImportEventHub(backlog=SMALL_BACKLOG)
        published = [{"index": index} for index in range(SMALL_BACKLOG)]

        async def scenario() -> tuple[list[dict], int]:
            with hub.subscribe() as events:
                _publish_from_another_thread(hub, published)
                # The deliveries are queued on this loop: yielding once lets them all run.
                await asyncio.sleep(0)
                hub.end_streams()
                # And once more for the end, so that it reaches a full queue before anything is read.
                await asyncio.sleep(0)
                return await _drain(events), events.dropped

        heard, dropped = asyncio.run(scenario())

        assert heard == published[1:]
        assert dropped == 1

    def test_a_subscription_opened_after_the_end_is_not_ended(self) -> None:
        """The hub outlives a server: a server started later in the same process is heard again."""
        hub = ImportEventHub()

        async def scenario() -> dict:
            hub.end_streams()
            with hub.subscribe() as events:
                _publish_from_another_thread(hub, [{"job_id": "next server"}])
                event = await asyncio.wait_for(anext(events), timeout=EVENT_TIMEOUT_S)
                return event.payload

        assert asyncio.run(scenario()) == {"job_id": "next server"}


class TestRendering:
    def test_an_event_is_named_and_identified_and_its_payload_is_one_line_of_json(self) -> None:
        payload = {"job_id": "j", "status": "error", "error": "line one\nline two"}

        rendered = ImportEvent(id=7, payload=payload).to_sse()

        event_line, id_line, data_line, *rest = rendered.split("\n")
        assert (event_line, id_line) == (f"event: {IMPORT_EVENT_TYPE}", "id: 7")
        assert json.loads(data_line.removeprefix("data: ")) == payload
        assert rest == ["", ""], "an SSE message ends with a blank line"


@pytest.fixture()
def store(tmp_path: Path) -> JobStore:
    return JobStore.for_data_dir(tmp_path)


def _stored(store: JobStore, spec: dict, **change: object) -> JobRecord:
    """An import job created with `spec`, then changed as the runner changes it, read back from the store."""
    job = store.create_job("import", dataset=str(spec.get("dataset", {}).get("name", "")), spec=spec)
    store.update_job(job.id, **change)
    stored = store.get_job(job.id)
    assert stored is not None
    return stored


class TestThePayload:
    def test_a_done_import_names_the_dataset_it_wrote_and_what_it_wrote(self, store: JobStore) -> None:
        spec = {"format": "lerobot", "mode": "add", "dataset": {"name": "robot"}, "__source": "/data/robot"}
        job = _stored(
            store,
            spec,
            status="done",
            dataset="dataset-id",
            progress={"phase": "done", "table_counts": {"records": 2, "sequence_frames": 40}, "final": True},
        )

        assert import_event_payload(job) == {
            "job_id": job.id,
            "status": "done",
            "dataset_id": "dataset-id",
            "dataset_name": "robot",
            "mode": "add",
            "table_counts": {"records": 2, "sequence_frames": 40},
            "records": 2,
            "error": None,
            "at": job.updated_at,
        }

    def test_before_it_is_done_an_import_has_no_dataset_id(self, store: JobStore) -> None:
        """The job holds the name its spec asks for until then, never an id."""
        job = _stored(store, {"mode": "add", "dataset": {"name": "robot"}}, status="running")

        payload = import_event_payload(job)

        assert (payload["status"], payload["dataset_id"], payload["dataset_name"]) == ("running", None, "robot")
        assert (payload["table_counts"], payload["records"], payload["error"]) == ({}, None, None)

    def test_a_failed_import_says_why(self, store: JobStore) -> None:
        job = _stored(
            store,
            {"mode": "add", "dataset": {"name": "robot"}},
            status="error",
            error={"type": "DatasetBusyError", "message": "Dataset 'robot' is busy."},
        )

        payload = import_event_payload(job)

        assert (payload["status"], payload["dataset_id"], payload["error"]) == (
            "error",
            None,
            "Dataset 'robot' is busy.",
        )

    @pytest.mark.parametrize("status", ["running", "error", "cancelled"])
    def test_an_import_that_is_not_done_sends_no_counts(self, store: JobStore, status: str) -> None:
        """Counted part way, its rows do not say what the library holds.

        An add that stops keeps the rows it flushed, a create that stops leaves the library as it
        was, and a resumed import starts running with the counts of its first attempt still in its
        progress: whoever reads "1 record" in such an event cannot tell which.
        """
        job = _stored(
            store,
            {"mode": "add", "dataset": {"name": "robot"}},
            status=status,
            progress={"phase": "rows", "table_counts": {"records": 1, "sequence_frames": 300}},
        )

        payload = import_event_payload(job)

        assert (payload["table_counts"], payload["records"]) == ({}, None)

    def test_a_failure_without_a_message_is_named_by_its_type(self, store: JobStore) -> None:
        job = _stored(store, {}, status="error", error={"type": "RuntimeError", "message": ""})

        assert import_event_payload(job)["error"] == "RuntimeError"

    def test_an_import_whose_spec_names_no_mode_runs_in_the_default_one(self, store: JobStore) -> None:
        job = _stored(store, {"dataset": {"name": "robot"}}, status="running")

        assert import_event_payload(job)["mode"] == DEFAULT_IMPORT_MODE

    def test_what_the_spec_does_not_say_is_null(self, store: JobStore) -> None:
        """A spec without a dataset name, or with a mode no import runs in, as a malformed request sends."""
        job = _stored(store, {"mode": ["add"]}, status="running")

        payload = import_event_payload(job)

        assert (payload["dataset_name"], payload["mode"]) == (None, None)
