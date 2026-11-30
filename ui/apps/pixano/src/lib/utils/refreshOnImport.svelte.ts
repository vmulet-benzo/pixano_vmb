/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import { afterNavigate, invalidateAll } from "$app/navigation";
import { navigating } from "$app/state";
import { importEventsStore, type ImportSignal } from "$lib/stores/importEventsStore";
import { deferredRefresh } from "$lib/utils/importRefresh";

/**
 * Read the shown page's data again whenever an import may have changed it, without a reload.
 *
 * Every load function of the page runs again (`invalidateAll`, as the explorer reads its data again
 * after a job), on the same URL: the page of records, the sort and the filters the URL holds stay.
 * Never over a navigation still loading, which it would cancel: then once that navigation ends.
 *
 * Call it while a page component initialises: it listens for as long as that page is shown.
 *
 * @param changesThisPage Whether a signal may have changed what the page shows.
 */
export function refreshOnImport(changesThisPage: (signal: ImportSignal) => boolean): void {
  const refresh = deferredRefresh(
    () => void invalidateAll(),
    () => navigating.to !== null,
  );
  afterNavigate(() => refresh.navigationEnded());
  $effect(() =>
    importEventsStore.subscribe((signal) => {
      if (changesThisPage(signal)) refresh.request();
    }),
  );
}
