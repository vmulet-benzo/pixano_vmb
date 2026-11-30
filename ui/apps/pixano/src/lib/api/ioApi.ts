/*-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------*/

import { JSON_HEADERS, requestJson } from "./apiClient";
import type {
  ImportEmbeddingsOffer,
  ImportPlanResponse,
  ImportStatisticsOffer,
  IoFormatResponse,
  IoJobResponse,
  UploadSessionResponse,
} from "./restTypes";

/** List the registered data formats (import wizard format picker). */
export async function listIoFormats(): Promise<IoFormatResponse[]> {
  return requestJson<IoFormatResponse[]>("/io/formats", {}, "listIoFormats");
}

/** Create a staging session for a client-side folder upload. */
export async function createUploadSession(): Promise<UploadSessionResponse> {
  return requestJson<UploadSessionResponse>(
    "/io/uploads",
    { method: "POST" },
    "createUploadSession",
  );
}

/** Discard a staged upload (wizard cancelled before importing). */
export async function deleteUploadSession(uploadId: string): Promise<void> {
  const response = await fetch(`/io/uploads/${uploadId}`, { method: "DELETE" });
  if (!response.ok && response.status !== 404) {
    throw new Error(`deleteUploadSession failed (${response.status}).`);
  }
}

/** Analyze a source without side effects; returns the plan (+ plan_id). */
export async function analyzeImportSource(
  source: string,
  spec: Record<string, unknown> = {},
): Promise<ImportPlanResponse> {
  return requestJson<ImportPlanResponse>(
    "/io/analyze",
    { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ source, spec }) },
    "analyzeImportSource",
  );
}

/**
 * Queue an import job (202) from a saved plan_id and/or a spec+source pair.
 *
 * `compute_embeddings` and `compute_statistics` left out follow the server's defaults, which only
 * apply where their jobs can run; `embeddings_model` left out is the server's.
 */
export async function startIoImport(request: {
  plan_id?: string;
  source: string;
  spec?: Record<string, unknown>;
  compute_embeddings?: boolean;
  embeddings_model?: string;
  compute_statistics?: boolean;
}): Promise<IoJobResponse> {
  return requestJson<IoJobResponse>(
    "/io/imports",
    {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({
        plan_id: request.plan_id ?? "",
        source: request.source,
        spec: request.spec ?? {},
        compute_embeddings: request.compute_embeddings,
        embeddings_model: request.embeddings_model,
        compute_statistics: request.compute_statistics,
      }),
    },
    "startIoImport",
  );
}

/** Whether an import can queue the embeddings job of what it imports, and with which models. */
export async function getImportEmbeddingsOffer(): Promise<ImportEmbeddingsOffer> {
  return requestJson<ImportEmbeddingsOffer>(
    "/io/imports/embeddings",
    {},
    "getImportEmbeddingsOffer",
  );
}

/** Whether an import can queue the statistics job of its default statistics, for the dataset's overview. */
export async function getImportStatisticsOffer(): Promise<ImportStatisticsOffer> {
  return requestJson<ImportStatisticsOffer>(
    "/io/imports/statistics",
    {},
    "getImportStatisticsOffer",
  );
}

/** Poll one job. */
export async function getIoJob(jobId: string): Promise<IoJobResponse> {
  return requestJson<IoJobResponse>(`/io/jobs/${jobId}`, {}, "getIoJob");
}

/** Request cooperative cancellation (observed at the next flush boundary). */
export async function cancelIoJob(jobId: string): Promise<IoJobResponse> {
  return requestJson<IoJobResponse>(`/io/jobs/${jobId}/cancel`, { method: "POST" }, "cancelIoJob");
}

// ─── Import events ─────────────────────────────────────────────────────────────

/** The name of the server-sent event that carries an import job's change of state. */
export const IMPORT_EVENT_TYPE = "import";

/** The states an import job's events report: its run starting, and how it ended. */
export const IMPORT_EVENT_STATUSES = ["running", "done", "error", "cancelled"] as const;
export type ImportEventStatus = (typeof IMPORT_EVENT_STATUSES)[number];

/** How an import writes its dataset. */
export const IMPORT_MODES = ["create", "add", "overwrite"] as const;
export type ImportMode = (typeof IMPORT_MODES)[number];

/** The table whose count is the number of records an import wrote. */
const RECORDS_TABLE = "records";

/** An import job's change of state, as `GET /io/events` sends it. */
export type ImportEvent = {
  job_id: string;
  status: ImportEventStatus;
  /** The dataset's identifier — what the explorer's route names it by — once the job is done. */
  dataset_id: string | null;
  /** The dataset's name, as the import asked for it. */
  dataset_name: string | null;
  mode: ImportMode | null;
  /** The rows the import wrote, by table. */
  table_counts: Record<string, number>;
  /** The records the import wrote, when known: `table_counts.records`. */
  records: number | null;
  /** Why the import failed, when it did. */
  error: string | null;
  /** When the state changed, in Unix seconds. */
  at: number | null;
};

/**
 * Read the data of an `import` event.
 *
 * An event that names no job, or no state among `IMPORT_EVENT_STATUSES`, is malformed: null, for
 * the caller to ignore. Any other field of an unexpected type is read as unknown — null, or no
 * counts — rather than losing the whole event: what the event says of its job is still true.
 */
export function parseImportEvent(data: string): ImportEvent | null {
  let payload: unknown;
  try {
    payload = JSON.parse(data);
  } catch {
    return null;
  }
  if (typeof payload !== "object" || payload === null || Array.isArray(payload)) return null;
  const fields = payload as Record<string, unknown>;
  const jobId = textOrNull(fields.job_id);
  if (jobId === null || !isOneOf(IMPORT_EVENT_STATUSES, fields.status)) return null;
  const tableCounts = countsOf(fields.table_counts);
  return {
    job_id: jobId,
    status: fields.status,
    dataset_id: textOrNull(fields.dataset_id),
    dataset_name: textOrNull(fields.dataset_name),
    mode: isOneOf(IMPORT_MODES, fields.mode) ? fields.mode : null,
    table_counts: tableCounts,
    records: countOrNull(fields.records) ?? tableCounts[RECORDS_TABLE] ?? null,
    error: textOrNull(fields.error),
    at: typeof fields.at === "number" && Number.isFinite(fields.at) ? fields.at : null,
  };
}

/**
 * Open the stream of the import events of this server.
 *
 * One stream per tab is enough for every page: browsers allow few concurrent connections per host.
 * It reconnects on its own after an outage, but replays nothing it missed: a client that
 * reconnects must read what it shows again.
 */
export function openImportEventStream(): EventSource {
  return new EventSource("/io/events");
}

function isOneOf<T extends string>(values: readonly T[], value: unknown): value is T {
  return typeof value === "string" && (values as readonly string[]).includes(value);
}

/** A non-empty string, or null. */
function textOrNull(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/** A count — a whole number, zero or more —, or null. */
function countOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
}

/** The counts of an object of counts by table, leaving out what is not a count. */
function countsOf(value: unknown): Record<string, number> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return {};
  const counts: Record<string, number> = {};
  for (const [table, count] of Object.entries(value)) {
    const known = countOrNull(count);
    if (known !== null) counts[table] = known;
  }
  return counts;
}
