/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  analyzeImportSource,
  cancelIoJob,
  createUploadSession,
  getImportEmbeddingsOffer,
  getImportStatisticsOffer,
  getIoJob,
  listIoFormats,
  openImportEventStream,
  parseImportEvent,
  startIoImport,
} from "../ioApi";

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const jsonResponse = (payload: unknown, status = 200) =>
  new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });

describe("ioApi", () => {
  it("lists formats", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse([{ name: "coco", title: "COCO", can_import: true }]),
    );
    await expect(listIoFormats()).resolves.toMatchObject([{ name: "coco" }]);
    expect(fetchMock).toHaveBeenCalledWith("/io/formats", expect.anything());
  });

  it("creates an upload session", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ upload_id: "u1", source: "/data/.pixano/uploads/u1" }, 201),
    );
    await expect(createUploadSession()).resolves.toMatchObject({ upload_id: "u1" });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/io/uploads");
    expect(init.method).toBe("POST");
  });

  it("analyzes with a source + spec body", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ format: "coco", plan_id: "p1", totals: { records: 3 } }),
    );
    const plan = await analyzeImportSource("/data/src", { format: "coco" });
    expect(plan.plan_id).toBe("p1");
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      source: "/data/src",
      spec: { format: "coco" },
    });
  });

  it("starts an import (202) and returns the job", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ job_id: "j1", status: "pending" }, 202));
    const job = await startIoImport({ plan_id: "p1", source: "/data/src" });
    expect(job.job_id).toBe("j1");
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      plan_id: "p1",
      source: "/data/src",
      spec: {},
    });
  });

  it("starts an import asking for the embeddings with a model", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ job_id: "j1", status: "pending" }, 202));
    await startIoImport({
      plan_id: "p1",
      source: "/data/src",
      compute_embeddings: true,
      embeddings_model: "clip",
    });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      plan_id: "p1",
      source: "/data/src",
      spec: {},
      compute_embeddings: true,
      embeddings_model: "clip",
    });
  });

  it("asks whether an import can queue the embeddings job", async () => {
    const offer = {
      queue_configured: true,
      available: false,
      reason: "no worker runs the embeddings job — start pixano-worker",
      enabled_by_default: true,
      models: ["clip"],
      default_model: "clip",
    };
    fetchMock.mockResolvedValueOnce(jsonResponse(offer));
    await expect(getImportEmbeddingsOffer()).resolves.toEqual(offer);
    expect(fetchMock).toHaveBeenCalledWith("/io/imports/embeddings", expect.anything());
  });

  it("starts an import saying no to the statistics", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ job_id: "j1", status: "pending" }, 202));
    await startIoImport({ plan_id: "p1", source: "/data/src", compute_statistics: false });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      plan_id: "p1",
      source: "/data/src",
      spec: {},
      compute_statistics: false,
    });
  });

  it("asks whether an import can queue the statistics job", async () => {
    const offer = {
      queue_configured: true,
      available: true,
      reason: null,
      enabled_by_default: true,
    };
    fetchMock.mockResolvedValueOnce(jsonResponse(offer));
    await expect(getImportStatisticsOffer()).resolves.toEqual(offer);
    expect(fetchMock).toHaveBeenCalledWith("/io/imports/statistics", expect.anything());
  });

  it("polls a job", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ job_id: "j1", status: "running", progress: { done: 5 } }),
    );
    await expect(getIoJob("j1")).resolves.toMatchObject({ status: "running" });
    expect(fetchMock).toHaveBeenCalledWith("/io/jobs/j1", expect.anything());
  });

  it("cancels with POST (not DELETE)", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ job_id: "j1", status: "running" }));
    await cancelIoJob("j1");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/io/jobs/j1/cancel");
    expect(init.method).toBe("POST");
  });

  it("propagates ApiError with status and body", async () => {
    fetchMock.mockResolvedValueOnce(new Response("plan not found", { status: 409 }));
    await expect(startIoImport({ plan_id: "ghost", source: "/x" })).rejects.toMatchObject({
      name: "ApiError",
      status: 409,
    });
  });
});

/** An import event as the server sends it when an add into the demo dataset ends. */
const DONE_EVENT = {
  job_id: "job-1",
  status: "done",
  dataset_id: "ds-1",
  dataset_name: "so100_demo",
  mode: "add",
  table_counts: { records: 1, frames: 300 },
  records: 1,
  error: null,
  at: 1796000000.5,
};

describe("parseImportEvent", () => {
  it("reads an event the server sends", () => {
    expect(parseImportEvent(JSON.stringify(DONE_EVENT))).toEqual(DONE_EVENT);
  });

  it("reads a failure with its reason, before the dataset has an id", () => {
    const failed = {
      ...DONE_EVENT,
      status: "error",
      dataset_id: null,
      table_counts: {},
      records: null,
      error: "Dataset 'so100_demo' is being written by another process.",
    };

    expect(parseImportEvent(JSON.stringify(failed))).toEqual(failed);
  });

  it.each([
    ["not JSON", "{oops"],
    ["not an object", '"done"'],
    ["a list", "[]"],
    ["null", "null"],
    ["no job", JSON.stringify({ ...DONE_EVENT, job_id: undefined })],
    ["an empty job", JSON.stringify({ ...DONE_EVENT, job_id: "" })],
    ["a job that is no string", JSON.stringify({ ...DONE_EVENT, job_id: 7 })],
    ["no state", JSON.stringify({ ...DONE_EVENT, status: undefined })],
    ["a state no import reports", JSON.stringify({ ...DONE_EVENT, status: "pending" })],
  ])("finds an event with %s malformed", (_case, data) => {
    expect(parseImportEvent(data)).toBeNull();
  });

  it("reads a field of an unexpected type as unknown, and keeps the event", () => {
    const odd = {
      job_id: "job-1",
      status: "done",
      dataset_id: 12,
      dataset_name: "",
      mode: "append",
      table_counts: { records: 2, frames: "many", views: -1, media: 1.5 },
      records: "two",
      error: { message: "no" },
      at: "yesterday",
    };

    expect(parseImportEvent(JSON.stringify(odd))).toEqual({
      job_id: "job-1",
      status: "done",
      dataset_id: null,
      dataset_name: null,
      mode: null,
      table_counts: { records: 2 },
      records: 2,
      error: null,
      at: null,
    });
  });

  it("reads no counts where the event has none", () => {
    const bare = { job_id: "job-1", status: "running" };

    expect(parseImportEvent(JSON.stringify(bare))).toMatchObject({
      table_counts: {},
      records: null,
    });
  });
});

describe("openImportEventStream", () => {
  it("follows the server's import events", () => {
    const opened: string[] = [];
    vi.stubGlobal(
      "EventSource",
      class {
        constructor(url: string) {
          opened.push(url);
        }
      },
    );

    openImportEventStream();

    expect(opened).toEqual(["/io/events"]);
  });
});
