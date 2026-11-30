/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ImportEvent } from "$lib/api/ioApi";

/** An add into the demo dataset that ended done, with one record. */
function importEvent(overrides: Partial<ImportEvent> = {}): ImportEvent {
  return {
    job_id: "job-1",
    status: "done",
    dataset_id: "ds-1",
    dataset_name: "so100_demo",
    mode: "add",
    table_counts: { records: 1 },
    records: 1,
    error: null,
    at: 1796000000.5,
    ...overrides,
  };
}

type Module = typeof import("../importNoticesStore.svelte");

/** The notices module afresh: its store keeps its notices for the whole app. */
async function freshModule(): Promise<Module> {
  vi.resetModules();
  return await import("../importNoticesStore.svelte");
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("noticeOf", () => {
  it("says a recording arrived, in which dataset, with its records", async () => {
    const { noticeOf } = await freshModule();

    expect(noticeOf(importEvent())).toEqual({
      tone: "success",
      text: "New recording in so100_demo (1 record)",
    });
    expect(noticeOf(importEvent({ records: 3 }))?.text).toBe(
      "New recording in so100_demo (3 records)",
    );
  });

  it("leaves the count out when the event does not know it", async () => {
    const { noticeOf } = await freshModule();

    expect(noticeOf(importEvent({ records: null }))?.text).toBe("New recording in so100_demo");
  });

  it("says a failure with its reason", async () => {
    const { noticeOf } = await freshModule();

    expect(
      noticeOf(importEvent({ status: "error", dataset_id: null, error: "ffprobe not found" })),
    ).toEqual({ tone: "error", text: "Import into so100_demo failed: ffprobe not found" });
    expect(noticeOf(importEvent({ status: "error", error: null }))?.text).toBe(
      "Import into so100_demo failed: no reason given",
    );
  });

  it("names the dataset by its id, or as a dataset, when the event gives no name", async () => {
    const { noticeOf } = await freshModule();

    expect(noticeOf(importEvent({ dataset_name: null }))?.text).toBe(
      "New recording in ds-1 (1 record)",
    );
    expect(
      noticeOf(importEvent({ status: "error", dataset_name: null, dataset_id: null }))?.text,
    ).toBe("Import into a dataset failed: no reason given");
  });

  it("says nothing of an import that starts or is cancelled", async () => {
    const { noticeOf } = await freshModule();

    expect(noticeOf(importEvent({ status: "running" }))).toBeNull();
    expect(noticeOf(importEvent({ status: "cancelled" }))).toBeNull();
  });
});

describe("importNotices", () => {
  it("shows the notice an event deserves, and none for one that deserves none", async () => {
    const { importNotices } = await freshModule();

    importNotices.show(importEvent({ status: "running" }));
    importNotices.show(importEvent());

    expect(importNotices.items.map((notice) => notice.text)).toEqual([
      "New recording in so100_demo (1 record)",
    ]);
  });

  it("takes a notice away by itself after a while, a failure later than a success", async () => {
    // A failure has a reason to read.
    const { importNotices, NOTICE_DURATION_MS } = await freshModule();
    importNotices.show(importEvent());
    importNotices.show(importEvent({ job_id: "job-2", status: "error", error: "busy" }));
    const tones = () => importNotices.items.map((notice) => notice.tone);

    vi.advanceTimersByTime(NOTICE_DURATION_MS.success - 1);
    expect(tones()).toEqual(["success", "error"]);

    vi.advanceTimersByTime(1);
    expect(tones()).toEqual(["error"]);

    vi.advanceTimersByTime(NOTICE_DURATION_MS.error - NOTICE_DURATION_MS.success);
    expect(tones()).toEqual([]);
  });

  it("takes a notice away when dismissed, and leaves the others", async () => {
    const { importNotices } = await freshModule();
    importNotices.show(importEvent());
    importNotices.show(importEvent({ job_id: "job-2", records: 2 }));

    importNotices.dismiss(importNotices.items[0].id);

    expect(importNotices.items.map((notice) => notice.text)).toEqual([
      "New recording in so100_demo (2 records)",
    ]);
    // The dismissed notice's own timer is gone with it: only the other one's is left.
    expect(vi.getTimerCount()).toBe(1);
  });

  it("keeps the newest notices when more arrive than show at once", async () => {
    const { importNotices, MAX_NOTICES, noticeOf } = await freshModule();
    const texts: string[] = [];

    for (let count = 1; count <= MAX_NOTICES + 2; count++) {
      const event = importEvent({ job_id: `job-${count}`, records: count });
      texts.push(noticeOf(event)?.text ?? "");
      importNotices.show(event);
    }

    expect(importNotices.items.map((notice) => notice.text)).toEqual(texts.slice(-MAX_NOTICES));
    // The notices that gave way take their timers with them.
    expect(vi.getTimerCount()).toBe(MAX_NOTICES);
  });
});
