/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import type { ImportSignal } from "$lib/stores/importEventsStore";

/**
 * Whether a signal may have changed the library's list of datasets: an import that ended done —
 * a dataset created, or records added to one — or events missed while the stream was down.
 */
export function changesLibrary(signal: ImportSignal): boolean {
  return signal.type === "resync" || signal.event.status === "done";
}

/**
 * Whether a signal may have changed what the explorer shows of a dataset: an import into that
 * dataset that ended done, or events missed while the stream was down.
 */
export function changesDataset(signal: ImportSignal, datasetId: string): boolean {
  if (signal.type === "resync") return true;
  return signal.event.status === "done" && signal.event.dataset_id === datasetId;
}

/**
 * Whether a signal should make the error page shown try its page's loads again.
 *
 * A page that read its data again after an import, and failed, gives way to its error page, and
 * its own subscription goes with it: the next import that ends done, or events missed, may have
 * made readable what it could not read. Not while a navigation loads: the page it leads to reads
 * its data afresh.
 *
 * @param showsError Whether an error page is shown in place of a page.
 * @param navigating Whether a navigation is loading a page.
 */
export function retriesErrorPage(
  signal: ImportSignal,
  showsError: boolean,
  navigating: boolean,
): boolean {
  return showsError && !navigating && changesLibrary(signal);
}

/** A refresh that waits for the navigation under way, if any. */
export interface DeferredRefresh {
  /** Refresh now, or once the navigation under way has ended. */
  request(): void;
  /** Tell it a navigation has ended: a refresh asked meanwhile runs now. */
  navigationEnded(): void;
}

/**
 * Refresh a page, never over a navigation still loading.
 *
 * Reading a page's data again while a navigation loads takes the navigation's place: SvelteKit
 * drops it, and the click that started it — another page of records, a filter — is lost. A refresh
 * asked meanwhile runs once the navigation has ended — once, however many were asked.
 */
export function deferredRefresh(refresh: () => void, isNavigating: () => boolean): DeferredRefresh {
  let pending = false;
  return {
    request() {
      if (isNavigating()) {
        pending = true;
        return;
      }
      // Stands for one still pending too, if a navigation ended without saying so.
      pending = false;
      refresh();
    },
    navigationEnded() {
      if (!pending) return;
      pending = false;
      refresh();
    },
  };
}
