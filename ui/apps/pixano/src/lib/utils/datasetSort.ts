/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

/** The library page's dataset ordering and search. */

export type DatasetSortMode = "name" | "creation_date";

interface SortableDataset {
  name: string;
  creation_date: string; // ISO string, or "" for datasets predating the field
}

/**
 * Sort datasets for the library grid.
 *
 * Name mode: alphabetical. Date mode: NEWEST first (ISO strings compare
 * chronologically); datasets without a creation_date (imported before the
 * field existed and not yet backfilled by `pixano dataset
 * fix-creation-dates`) sort LAST, alphabetically among themselves.
 */
export function sortDatasets<T extends SortableDataset>(list: T[], mode: DatasetSortMode): T[] {
  return [...list].sort((a, b) => {
    if (mode === "name") return a.name.localeCompare(b.name);
    if (!a.creation_date && !b.creation_date) return a.name.localeCompare(b.name);
    if (!a.creation_date) return 1;
    if (!b.creation_date) return -1;
    return b.creation_date.localeCompare(a.creation_date);
  });
}

/**
 * The datasets whose name holds the library's search text, ignoring case: all of them for no text.
 *
 * Worked out from the text each time, rather than flagged on the datasets: the list is replaced
 * each time it is read again — once an import ends — and flags set on the one before would go
 * with it, leaving the search box's text applied to nothing.
 */
export function filterDatasets<T extends { name: string }>(list: T[], text: string): T[] {
  const searched = text.toLocaleLowerCase();
  return list.filter((dataset) => dataset.name.toLocaleLowerCase().includes(searched));
}
