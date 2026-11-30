/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ImportSignal } from "../importEventsStore";

/** A stand-in for the browser's EventSource, driven by the test. */
class FakeStream {
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  #listeners = new Map<string, (message: MessageEvent) => void>();

  addEventListener(type: string, listener: (message: MessageEvent) => void): void {
    this.#listeners.set(type, listener);
  }

  /** Send an event whose data is `data` as JSON. */
  emit(type: string, data: unknown): void {
    this.emitRaw(type, JSON.stringify(data));
  }

  /** Send an event whose data is exactly `data`, as a server could. */
  emitRaw(type: string, data: string): void {
    this.#listeners.get(type)?.({ data } as MessageEvent);
  }

  close(): void {
    this.closed = true;
  }
}

/** A stand-in for the tab's document: whether the tab is in sight, as the browser says it. */
class FakeTab {
  visibilityState: DocumentVisibilityState = "visible";
  #listeners = new Set<() => void>();

  addEventListener(type: string, listener: () => void): void {
    if (type === "visibilitychange") this.#listeners.add(listener);
  }

  removeEventListener(type: string, listener: () => void): void {
    if (type === "visibilitychange") this.#listeners.delete(listener);
  }

  /** Put the tab out of sight, or back in sight, as switching tabs or minimising a window does. */
  turn(state: DocumentVisibilityState): void {
    this.visibilityState = state;
    for (const listener of [...this.#listeners]) listener();
  }

  /** How many listeners follow the tab in and out of sight. */
  get followers(): number {
    return this.#listeners.size;
  }
}

const api = vi.hoisted(() => ({ openImportEventStream: vi.fn() }));

// The real event parsing, with only the stream replaced: the store reads what a server would send.
vi.mock("$lib/api/ioApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("$lib/api/ioApi")>()),
  openImportEventStream: api.openImportEventStream,
}));

type Store = (typeof import("../importEventsStore"))["importEventsStore"];

/** A store of its own, in a browser tab in sight, and every stream it opens, in order. */
async function freshStore(): Promise<{ store: Store; streams: FakeStream[]; tab: FakeTab }> {
  vi.resetModules();
  const streams: FakeStream[] = [];
  api.openImportEventStream.mockImplementation(() => {
    const stream = new FakeStream();
    streams.push(stream);
    return stream;
  });
  const tab = new FakeTab();
  vi.stubGlobal("EventSource", FakeStream);
  vi.stubGlobal("document", tab);
  const { importEventsStore } = await import("../importEventsStore");
  return { store: importEventsStore, streams, tab };
}

/** A started store, the stream it opened, and every signal it hands one listener. */
async function listenedStore(): Promise<{
  store: Store;
  stream: FakeStream;
  streams: FakeStream[];
  tab: FakeTab;
  heard: ImportSignal[];
}> {
  const { store, streams, tab } = await freshStore();
  store.start();
  const heard: ImportSignal[] = [];
  store.subscribe((signal) => heard.push(signal));
  return { store, stream: streams[0], streams, tab, heard };
}

/** An event as the server sends it when an add into the demo dataset ends. */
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

beforeEach(() => {
  api.openImportEventStream.mockReset();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("importEventsStore opening its stream", () => {
  it("opens one stream per tab, however many times it is started", async () => {
    const { store, streams } = await freshStore();

    store.start();
    store.start();

    expect(streams).toHaveLength(1);
  });

  it("opens nothing where there is no EventSource, as on the server", async () => {
    const { store } = await freshStore();
    vi.stubGlobal("EventSource", undefined);

    store.start();

    expect(api.openImportEventStream).not.toHaveBeenCalled();
  });
});

describe("importEventsStore hearing an import", () => {
  it("hands every subscriber the event, read from the server's JSON", async () => {
    const { store, stream, heard } = await listenedStore();
    const alsoHeard: ImportSignal[] = [];
    store.subscribe((signal) => alsoHeard.push(signal));

    stream.emit("import", DONE_EVENT);

    expect(heard).toEqual([{ type: "import", event: DONE_EVENT }]);
    expect(alsoHeard).toEqual(heard);
  });

  it("hands over an import that starts or fails too, for the listeners to sort out", async () => {
    const { stream, heard } = await listenedStore();

    stream.emit("import", { ...DONE_EVENT, status: "running", table_counts: {}, records: null });
    stream.emit("import", { ...DONE_EVENT, status: "error", error: "the dataset is busy" });

    expect(heard.map((signal) => signal.type === "import" && signal.event.status)).toEqual([
      "running",
      "error",
    ]);
  });

  it("ignores a malformed event, and still hears the next one", async () => {
    const { stream, heard } = await listenedStore();

    stream.emitRaw("import", "{not json");
    stream.emitRaw("import", '["a", "list"]');
    stream.emitRaw("import", "null");
    stream.emit("import", { ...DONE_EVENT, job_id: undefined });
    stream.emit("import", { ...DONE_EVENT, status: "exploded" });
    stream.emit("import", DONE_EVENT);

    expect(heard).toEqual([{ type: "import", event: DONE_EVENT }]);
  });
});

describe("importEventsStore subscriptions", () => {
  it("stops handing signals to a listener once it unsubscribes", async () => {
    const { store, stream, heard } = await listenedStore();
    const leaving = vi.fn();
    const unsubscribe = store.subscribe(leaving);
    stream.emit("import", DONE_EVENT);

    unsubscribe();
    stream.emit("import", { ...DONE_EVENT, job_id: "job-2" });

    expect(leaving).toHaveBeenCalledTimes(1);
    expect(heard).toHaveLength(2);
  });

  it("hands a signal to the listeners there when it came, each once", async () => {
    // A listener subscribed while a signal is handed out hears the next one, not that one.
    const { store, stream } = await listenedStore();
    const late = vi.fn();
    store.subscribe(() => store.subscribe(late));

    stream.emit("import", DONE_EVENT);
    expect(late).not.toHaveBeenCalled();

    stream.emit("import", { ...DONE_EVENT, job_id: "job-2" });
    expect(late).toHaveBeenCalledTimes(1);
  });

  it("still hands a signal to a listener unsubscribed by another while it is handed out", async () => {
    const { store, stream } = await listenedStore();
    const second = vi.fn();
    let unsubscribeSecond = () => {};
    store.subscribe(() => unsubscribeSecond());
    unsubscribeSecond = store.subscribe(second);

    stream.emit("import", DONE_EVENT);
    stream.emit("import", { ...DONE_EVENT, job_id: "job-2" });

    expect(second).toHaveBeenCalledTimes(1);
  });
});

describe("importEventsStore after a stream outage", () => {
  it("says nothing when the stream first opens: the pages have just read their data", async () => {
    const { stream, heard } = await listenedStore();

    stream.onopen?.();

    expect(heard).toEqual([]);
  });

  it("says resync once when the stream opens again after an error", async () => {
    // The server replays nothing: an import that ended during the outage is heard of no other way.
    const { stream, heard } = await listenedStore();
    stream.onopen?.();

    stream.onerror?.();
    stream.onerror?.();
    stream.onopen?.();

    expect(heard).toEqual([{ type: "resync" }]);
  });

  it("says resync again after the next outage, and only then", async () => {
    const { stream, heard } = await listenedStore();
    stream.onopen?.();
    stream.onerror?.();
    stream.onopen?.();

    stream.onopen?.();
    stream.onerror?.();
    stream.onopen?.();

    expect(heard).toEqual([{ type: "resync" }, { type: "resync" }]);
  });
});

describe("importEventsStore and the tab in and out of sight", () => {
  // A browser opens six connections at most to the server, for all its tabs: one stream per tab
  // would leave no connection to the seventh request of any tab, once six tabs are open.
  it("closes its stream when the tab goes out of sight, and opens none meanwhile", async () => {
    const { stream, streams, tab } = await listenedStore();

    tab.turn("hidden");

    expect(stream.closed).toBe(true);
    expect(streams).toHaveLength(1);
  });

  it("opens a stream again when the tab is back in sight, which says resync once open", async () => {
    // What ended while the tab was out of sight went unheard.
    const { stream, streams, tab, heard } = await listenedStore();
    stream.onopen?.();

    tab.turn("hidden");
    tab.turn("visible");
    expect(streams).toHaveLength(2);
    expect(heard).toEqual([]);

    streams[1].onopen?.();
    expect(heard).toEqual([{ type: "resync" }]);
  });

  it("started in a tab out of sight, opens its stream once the tab is shown, and says resync", async () => {
    // A tab opened in the background read its page then: what ended since went unheard.
    const { store, streams, tab } = await freshStore();
    tab.visibilityState = "hidden";
    const heard: ImportSignal[] = [];
    store.subscribe((signal) => heard.push(signal));

    store.start();
    expect(streams).toHaveLength(0);

    tab.turn("visible");
    expect(streams).toHaveLength(1);
    streams[0].onopen?.();
    expect(heard).toEqual([{ type: "resync" }]);
  });

  it("keeps the stream it has when told again that the tab is in sight", async () => {
    const { stream, streams, tab } = await listenedStore();

    tab.turn("visible");

    expect(streams).toHaveLength(1);
    expect(stream.closed).toBe(false);
  });

  it("hears nothing more from the stream it closed", async () => {
    const { stream, tab, heard } = await listenedStore();
    stream.onopen?.();
    tab.turn("hidden");

    stream.emit("import", DONE_EVENT);
    stream.onerror?.();
    stream.onopen?.();

    expect(heard).toEqual([]);
  });

  it("stops following the tab once stopped: back in sight, it opens nothing", async () => {
    const { store, streams, tab } = await listenedStore();

    store.stop();
    tab.turn("hidden");
    tab.turn("visible");

    expect(streams).toHaveLength(1);
    expect(tab.followers).toBe(0);
  });
});

describe("importEventsStore closed", () => {
  it("closes its stream, and opens a new one when started again", async () => {
    const { store, stream, streams } = await listenedStore();

    store.stop();
    store.stop();

    expect(stream.closed).toBe(true);
    store.start();
    expect(streams).toHaveLength(2);
  });

  it("starts afresh after a stop: the next stream's first opening is no reconnection", async () => {
    const { store, stream, streams, heard } = await listenedStore();
    stream.onerror?.();
    store.stop();

    store.start();
    streams[1].onopen?.();

    expect(heard).toEqual([]);
  });
});
