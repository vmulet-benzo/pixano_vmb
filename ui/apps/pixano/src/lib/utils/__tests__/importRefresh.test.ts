/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import { describe, expect, it, vi } from "vitest";

import type { ImportEvent, ImportEventStatus } from "$lib/api/ioApi";
import type { ImportSignal } from "$lib/stores/importEventsStore";
import {
  changesDataset,
  changesLibrary,
  deferredRefresh,
  retriesErrorPage,
} from "$lib/utils/importRefresh";

/** The signal of an import into `datasetId` that reached `status`. */
function importSignal(status: ImportEventStatus, datasetId: string | null = "ds-1"): ImportSignal {
  const event: ImportEvent = {
    job_id: "job-1",
    status,
    dataset_id: datasetId,
    dataset_name: "so100_demo",
    mode: "add",
    table_counts: {},
    records: null,
    error: null,
    at: null,
  };
  return { type: "import", event };
}

const RESYNC: ImportSignal = { type: "resync" };

describe("changesLibrary", () => {
  it("is true for an import that ended done, into any dataset", () => {
    expect(changesLibrary(importSignal("done", "ds-1"))).toBe(true);
    expect(changesLibrary(importSignal("done", "ds-2"))).toBe(true);
  });

  it("is true for events missed while the stream was down", () => {
    expect(changesLibrary(RESYNC)).toBe(true);
  });

  it("is false for an import that starts, fails or is cancelled", () => {
    expect(changesLibrary(importSignal("running", null))).toBe(false);
    expect(changesLibrary(importSignal("error", null))).toBe(false);
    expect(changesLibrary(importSignal("cancelled", null))).toBe(false);
  });
});

describe("changesDataset", () => {
  it("is true for an import into that dataset that ended done", () => {
    expect(changesDataset(importSignal("done", "ds-1"), "ds-1")).toBe(true);
  });

  it("is false for an import into another dataset", () => {
    expect(changesDataset(importSignal("done", "ds-2"), "ds-1")).toBe(false);
  });

  it("is false for an import into that dataset that has not ended done", () => {
    expect(changesDataset(importSignal("running", "ds-1"), "ds-1")).toBe(false);
    expect(changesDataset(importSignal("error", "ds-1"), "ds-1")).toBe(false);
    expect(changesDataset(importSignal("cancelled", "ds-1"), "ds-1")).toBe(false);
  });

  it("is false for an import done whose dataset the event does not name", () => {
    expect(changesDataset(importSignal("done", null), "ds-1")).toBe(false);
  });

  it("is true for events missed while the stream was down", () => {
    expect(changesDataset(RESYNC, "ds-1")).toBe(true);
  });
});

describe("retriesErrorPage", () => {
  // The page that failed to read its data again went, and its subscription with it.
  const SHOWS_ERROR = true;
  const NO_NAVIGATION = false;

  it("is true for an import that ended done, into any dataset, while an error page shows", () => {
    expect(retriesErrorPage(importSignal("done", "ds-1"), SHOWS_ERROR, NO_NAVIGATION)).toBe(true);
    expect(retriesErrorPage(importSignal("done", "ds-2"), SHOWS_ERROR, NO_NAVIGATION)).toBe(true);
  });

  it("is true for events missed while the stream was down, while an error page shows", () => {
    expect(retriesErrorPage(RESYNC, SHOWS_ERROR, NO_NAVIGATION)).toBe(true);
  });

  it("is false while no error page shows: the page shown refreshes itself", () => {
    expect(retriesErrorPage(importSignal("done"), !SHOWS_ERROR, NO_NAVIGATION)).toBe(false);
    expect(retriesErrorPage(RESYNC, !SHOWS_ERROR, NO_NAVIGATION)).toBe(false);
  });

  it("is false while a navigation loads a page, which reads its data afresh", () => {
    expect(retriesErrorPage(importSignal("done"), SHOWS_ERROR, !NO_NAVIGATION)).toBe(false);
    expect(retriesErrorPage(RESYNC, SHOWS_ERROR, !NO_NAVIGATION)).toBe(false);
  });

  it("is false for an import that starts, fails or is cancelled", () => {
    expect(retriesErrorPage(importSignal("running"), SHOWS_ERROR, NO_NAVIGATION)).toBe(false);
    expect(retriesErrorPage(importSignal("error"), SHOWS_ERROR, NO_NAVIGATION)).toBe(false);
    expect(retriesErrorPage(importSignal("cancelled"), SHOWS_ERROR, NO_NAVIGATION)).toBe(false);
  });
});

/** A deferred refresh, whether a navigation is under way, and the refreshes it ran. */
function refresher() {
  const refresh = vi.fn();
  const navigation = { underWay: false };
  return { deferred: deferredRefresh(refresh, () => navigation.underWay), refresh, navigation };
}

describe("deferredRefresh", () => {
  it("refreshes at once when no navigation is under way", () => {
    const { deferred, refresh } = refresher();

    deferred.request();

    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("waits for the navigation under way, then refreshes once for all the requests", () => {
    // Refreshing now would cancel the navigation: the page of records just clicked.
    const { deferred, refresh, navigation } = refresher();
    navigation.underWay = true;

    deferred.request();
    deferred.request();
    expect(refresh).not.toHaveBeenCalled();

    navigation.underWay = false;
    deferred.navigationEnded();
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("refreshes nothing when a navigation ends with nothing asked", () => {
    const { deferred, refresh } = refresher();

    deferred.navigationEnded();

    expect(refresh).not.toHaveBeenCalled();
  });

  it("refreshes once only when a request lands after a navigation that never said it ended", () => {
    const { deferred, refresh, navigation } = refresher();
    navigation.underWay = true;
    deferred.request();
    navigation.underWay = false;

    deferred.request();
    deferred.navigationEnded();

    expect(refresh).toHaveBeenCalledTimes(1);
  });
});
