/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import { describe, expect, it } from "vitest";

import { filterDatasets, sortDatasets } from "$lib/utils/datasetSort";

const ds = (name: string, creation_date: string) => ({ name, creation_date });

describe("sortDatasets", () => {
  it("date mode puts the NEWEST dataset first", () => {
    const sorted = sortDatasets(
      [
        ds("old", "2026-01-01T00:00:00+00:00"),
        ds("newest", "2026-07-20T00:00:00+00:00"),
        ds("mid", "2026-03-15T00:00:00+00:00"),
      ],
      "creation_date",
    );
    expect(sorted.map((d) => d.name)).toEqual(["newest", "mid", "old"]);
  });

  it("date mode sorts datasets without a creation date LAST, alphabetically", () => {
    const sorted = sortDatasets(
      [ds("legacy_b", ""), ds("dated", "2026-05-01T00:00:00+00:00"), ds("legacy_a", "")],
      "creation_date",
    );
    expect(sorted.map((d) => d.name)).toEqual(["dated", "legacy_a", "legacy_b"]);
  });

  it("name mode sorts alphabetically regardless of dates", () => {
    const sorted = sortDatasets(
      [
        ds("bravo", "2026-07-01T00:00:00+00:00"),
        ds("alpha", ""),
        ds("charlie", "2026-01-01T00:00:00+00:00"),
      ],
      "name",
    );
    expect(sorted.map((d) => d.name)).toEqual(["alpha", "bravo", "charlie"]);
  });

  it("does not mutate the input list", () => {
    const input = [ds("b", ""), ds("a", "")];
    sortDatasets(input, "name");
    expect(input.map((d) => d.name)).toEqual(["b", "a"]);
  });
});

describe("filterDatasets", () => {
  const library = [ds("SO100_demo", ""), ds("koch_pick", ""), ds("so100_rehearsal", "")];

  it("keeps the datasets whose name holds the search text, ignoring case", () => {
    expect(filterDatasets(library, "so100").map((d) => d.name)).toEqual([
      "SO100_demo",
      "so100_rehearsal",
    ]);
  });

  it("keeps every dataset for no text", () => {
    expect(filterDatasets(library, "")).toEqual(library);
  });

  it("applies to a list read again, as one an import adds to", () => {
    // The search box keeps its text while the list is replaced: the new list is searched too.
    const readAgain = [...library, ds("so100_new", "2026-12-01T00:00:00+00:00")];
    expect(filterDatasets(readAgain, "SO100").map((d) => d.name)).toEqual([
      "SO100_demo",
      "so100_rehearsal",
      "so100_new",
    ]);
  });
});
