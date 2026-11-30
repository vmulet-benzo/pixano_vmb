/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import {
  IMPORT_EVENT_TYPE,
  openImportEventStream,
  parseImportEvent,
  type ImportEvent,
} from "$lib/api/ioApi";

/**
 * What a page hears of the imports: one changed state, or — `resync` — the stream came back after
 * an outage, and whatever happened meanwhile went unheard.
 */
export type ImportSignal = { type: "import"; event: ImportEvent } | { type: "resync" };

export type ImportSignalListener = (signal: ImportSignal) => void;

/** The document's event for a tab put out of sight, or back in sight. */
const VISIBILITY_CHANGE = "visibilitychange";

/** Whether the tab is out of sight: behind another tab of its window, or its window minimised. */
function tabHidden(): boolean {
  return document.visibilityState === "hidden";
}

/**
 * The imports this server runs, heard as they change state, for every page of the tab.
 *
 * Polling is deliberately absent: the server pushes an event as each import starts and ends. The
 * stream reconnects on its own after an outage but does not replay what it missed, so its listeners
 * hear `resync` once on each reconnection, and read what they show again — once, not on a timer.
 *
 * One stream per tab, opened by the root layout: pages subscribe to it rather than open their own.
 * It carries the imports the server's own HTTP API runs, the only ones the server hears: an import
 * run from the command line goes unheard.
 *
 * And a stream only while the tab is in sight. Over HTTP/1.1, which the Pixano server speaks, a
 * browser opens at most six connections to it, for all its tabs together, and an open stream keeps
 * one to itself: six tabs each holding a stream would leave every other request of every tab — a
 * page of records, a video frame — waiting for one of them to close. A tab put out of sight closes
 * its stream; back in sight, it opens a new one, which says `resync` once open: whatever ended
 * meanwhile went unheard.
 */
class ImportEventsStore {
  /** Started, and not stopped since: a stream is open, or opening, whenever the tab is in sight. */
  #started = false;
  #stream: EventSource | null = null;
  /** Events went unheard since a stream last opened: the next one to open says `resync`. */
  #missedEvents = false;
  #listeners = new Set<ImportSignalListener>();
  readonly #onVisibilityChange = () => this.#followVisibility();

  /**
   * Hear the imports from now on, whenever the tab is in sight: at once, or once it is shown.
   * Does nothing when started already, or where there is no EventSource, as on the server.
   */
  start(): void {
    if (this.#started || typeof EventSource === "undefined") return;
    this.#started = true;
    document.addEventListener(VISIBILITY_CHANGE, this.#onVisibilityChange);
    this.#followVisibility();
  }

  /** Close the stream, if one is open, and stop following the tab in and out of sight. */
  stop(): void {
    if (!this.#started) return;
    this.#started = false;
    document.removeEventListener(VISIBILITY_CHANGE, this.#onVisibilityChange);
    this.#close();
    this.#missedEvents = false;
  }

  /** Hear every signal from now on, until the returned function is called. */
  subscribe(listener: ImportSignalListener): () => void {
    this.#listeners.add(listener);
    return () => {
      this.#listeners.delete(listener);
    };
  }

  /** A stream while the tab is in sight, none while it is out of sight. */
  #followVisibility(): void {
    if (tabHidden()) {
      this.#close();
      // The pages show what they read before the tab went out of sight, or while it was: what ends
      // from now on goes unheard until a stream opens again.
      this.#missedEvents = true;
    } else if (this.#stream === null) {
      this.#open();
    }
  }

  #open(): void {
    const stream = openImportEventStream();
    this.#stream = stream;
    // A stream closed since — its tab went out of sight — has nothing more to say.
    const isCurrent = () => this.#stream === stream;

    stream.onopen = () => {
      if (!isCurrent() || !this.#missedEvents) return;
      this.#missedEvents = false;
      this.#emit({ type: "resync" });
    };
    // EventSource retries on its own: a drop is not an error to report, only events to catch up on.
    stream.onerror = () => {
      if (isCurrent()) this.#missedEvents = true;
    };
    stream.addEventListener(IMPORT_EVENT_TYPE, (message: MessageEvent<string>) => {
      if (!isCurrent()) return;
      const event = parseImportEvent(message.data);
      if (event !== null) this.#emit({ type: "import", event });
    });
  }

  #close(): void {
    this.#stream?.close();
    this.#stream = null;
  }

  #emit(signal: ImportSignal): void {
    // The listeners there when the signal came, each once: one that a listener subscribes while it
    // hears the signal hears the next one, and one it unsubscribes still hears this one.
    for (const listener of [...this.#listeners]) listener(signal);
  }
}

export const importEventsStore = new ImportEventsStore();
