/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import type { ImportEvent } from "$lib/api/ioApi";

export type ImportNoticeTone = "success" | "error";

/** A line saying how an import ended, shown for a while. */
export type ImportNotice = {
  id: number;
  tone: ImportNoticeTone;
  text: string;
};

/** How long a notice stays before it goes by itself, by tone: a failure has a reason to read. */
export const NOTICE_DURATION_MS: Record<ImportNoticeTone, number> = { success: 6000, error: 12000 };

/**
 * The notices shown at once: past them, the oldest one gives way. Two keep the stack low over the
 * page: the cards it covers take no clicks while it shows.
 */
export const MAX_NOTICES = 2;

/** What a notice calls the dataset of an event that names none. */
const UNNAMED_DATASET = "a dataset";

/** What a failure notice says when the event gives no reason. */
const NO_REASON = "no reason given";

/**
 * What a notice says of an import's event, or null when it deserves none: an import that starts,
 * or one cancelled, which whoever cancelled it knows of.
 */
export function noticeOf(event: ImportEvent): Omit<ImportNotice, "id"> | null {
  const dataset = event.dataset_name ?? event.dataset_id ?? UNNAMED_DATASET;
  if (event.status === "done") {
    return { tone: "success", text: `New recording in ${dataset}${recordCount(event.records)}` };
  }
  if (event.status === "error") {
    return { tone: "error", text: `Import into ${dataset} failed: ${event.error ?? NO_REASON}` };
  }
  return null;
}

/** The records an import wrote, in words after the notice's sentence, when known. */
function recordCount(records: number | null): string {
  if (records === null) return "";
  return ` (${records} ${records === 1 ? "record" : "records"})`;
}

/** The notices on screen, each gone after its tone's duration or once dismissed. */
class ImportNoticesStore {
  items = $state.raw<ImportNotice[]>([]);
  #nextId = 1;
  #timers = new Map<number, ReturnType<typeof setTimeout>>();

  /** Show the notice an import's event deserves, if any. */
  show(event: ImportEvent): void {
    const content = noticeOf(event);
    if (content === null) return;
    const notice: ImportNotice = { id: this.#nextId++, ...content };
    const shown = [...this.items, notice];
    for (const dropped of shown.slice(0, -MAX_NOTICES)) this.#forget(dropped.id);
    this.items = shown.slice(-MAX_NOTICES);
    const timer = setTimeout(() => this.dismiss(notice.id), NOTICE_DURATION_MS[notice.tone]);
    this.#timers.set(notice.id, timer);
  }

  /** Take a notice away, before its time if need be. */
  dismiss(id: number): void {
    this.#forget(id);
    this.items = this.items.filter((notice) => notice.id !== id);
  }

  #forget(id: number): void {
    clearTimeout(this.#timers.get(id));
    this.#timers.delete(id);
  }
}

export const importNotices = new ImportNoticesStore();
