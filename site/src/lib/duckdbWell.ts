import type { MonthlyPoint } from "../types/data";

export type WellQueryPlan =
  | {
      canQuery: true;
      firstYear: number;
      lastYear: number;
    }
  | {
      canQuery: false;
      reason: "field_level_source" | "no_well_history";
    };

/**
 * Decide whether a selected well has well-level production partitions to query.
 * Avoids booting DuckDB-WASM or scanning full history for field-only sources and dry wellbores.
 */
export function resolveWellQueryPlan(params: {
  sourceEntityType?: "well" | "field";
  firstYear?: number;
  lastYear?: number;
}): WellQueryPlan {
  if (params.sourceEntityType && params.sourceEntityType !== "well") {
    return { canQuery: false, reason: "field_level_source" };
  }
  if (
    params.firstYear === undefined ||
    params.lastYear === undefined ||
    !Number.isInteger(params.firstYear) ||
    !Number.isInteger(params.lastYear) ||
    params.firstYear > params.lastYear
  ) {
    return { canQuery: false, reason: "no_well_history" };
  }
  return { canQuery: true, firstYear: params.firstYear, lastYear: params.lastYear };
}

/** Build the pruned list of HF Parquet URLs covering ONLY year=firstYear..lastYear. */
export function buildWellPartitionUrls(
  mirrorBaseUrl: string,
  source: string,
  firstYear: number,
  lastYear: number,
  availableYears?: readonly number[],
): string[] {
  if (!Number.isInteger(firstYear) || !Number.isInteger(lastYear) || firstYear > lastYear) {
    return [];
  }
  const cleanBase = mirrorBaseUrl.replace(/\/+$/, "");
  const allowed = availableYears ? new Set(availableYears) : null;
  const urls: string[] = [];
  for (let y = firstYear; y <= lastYear; y += 1) {
    if (allowed && !allowed.has(y)) {
      continue;
    }
    urls.push(`${cleanBase}/production/source=${encodeURIComponent(source)}/year=${y}/data.parquet`);
  }
  return urls;
}

function escapeSqlLiteral(value: string): string {
  return `'${value.replaceAll("'", "''")}'`;
}

/** Build the DuckDB SQL query over pruned remote Parquet partitions for a single well. */
export function buildWellQuerySql(urls: readonly string[], wellId: string): string {
  const listSql = urls.map(escapeSqlLiteral).join(", ");
  const idSql = escapeSqlLiteral(wellId);
  return `
    SELECT strftime(period, '%Y-%m-%d') AS p,
           SUM(CAST(oil_prod AS DOUBLE)) AS oil_prod,
           SUM(CAST(condensate_prod AS DOUBLE)) AS condensate_prod,
           SUM(CAST(ngl_prod AS DOUBLE)) AS ngl_prod,
           SUM(CAST(gas_prod AS DOUBLE)) AS gas_prod,
           SUM(CAST(water_prod AS DOUBLE)) AS water_prod,
           SUM(CAST(water_inj AS DOUBLE)) AS water_inj,
           SUM(CAST(gas_inj AS DOUBLE)) AS gas_inj,
           SUM(CAST(co2_inj AS DOUBLE)) AS co2_inj
    FROM read_parquet([${listSql}])
    WHERE entity_type = 'well' AND entity_id = ${idSql}
    GROUP BY period
    ORDER BY period
  `.trim();
}

interface DuckDbHandle {
  query(sql: string, signal?: AbortSignal): Promise<MonthlyPoint[]>;
  cancel(): Promise<void>;
}

export interface DuckDbSendConnection {
  send(sql: string): Promise<AsyncIterable<{ toArray(): { toJSON(): unknown }[] }>>;
  cancelSent(): Promise<boolean>;
}

const WELL_RATE_COLS = [
  "oil_prod",
  "condensate_prod",
  "ngl_prod",
  "gas_prod",
  "water_prod",
  "water_inj",
  "gas_inj",
  "co2_inj",
] as const;

export async function executeCancellableWellQuery(
  conn: DuckDbSendConnection,
  sql: string,
  signal?: AbortSignal,
): Promise<MonthlyPoint[]> {
  const onAbort = () => {
    void conn.cancelSent().catch(() => undefined);
  };
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    if (signal?.aborted) {
      throw new DOMException("Aborted", "AbortError");
    }
    const reader = await conn.send(sql);
    const rows: MonthlyPoint[] = [];
    for await (const batch of reader) {
      if (signal?.aborted) {
        await conn.cancelSent().catch(() => undefined);
        throw new DOMException("Aborted", "AbortError");
      }
      for (const raw of batch.toArray()) {
        const obj = raw.toJSON() as Record<string, unknown>;
        const point: MonthlyPoint = { p: String(obj.p ?? "") };
        for (const col of WELL_RATE_COLS) {
          const v = obj[col];
          if (typeof v === "number" && Number.isFinite(v)) {
            point[col] = v;
          }
        }
        rows.push(point);
      }
    }
    if (signal?.aborted) {
      throw new DOMException("Aborted", "AbortError");
    }
    return rows;
  } finally {
    signal?.removeEventListener("abort", onAbort);
  }
}

let duckdbPromise: Promise<DuckDbHandle> | null = null;

/** Lazily initialize DuckDB-WASM only on first well click (never on initial page load). */
async function getDuckDb(): Promise<DuckDbHandle> {
  if (duckdbPromise) {
    return duckdbPromise;
  }
  duckdbPromise = (async () => {
    const duckdb = await import("@duckdb/duckdb-wasm");
    const bundles = duckdb.getJsDelivrBundles();
    const bundle = await duckdb.selectBundle(bundles);
    if (!bundle.mainWorker) {
      throw new Error("DuckDB-WASM bundle is missing a mainWorker URL");
    }
    const workerUrl = URL.createObjectURL(
      new Blob([`importScripts(${JSON.stringify(bundle.mainWorker)});`], {
        type: "text/javascript",
      }),
    );
    let worker: Worker | null = null;
    try {
      worker = new Worker(workerUrl);
      const logger = new duckdb.ConsoleLogger(duckdb.LogLevel.WARNING);
      const db = new duckdb.AsyncDuckDB(logger, worker);
      await db.instantiate(bundle.mainModule, bundle.pthreadWorker);
      const conn = await db.connect();

      return {
        async query(sql: string, signal?: AbortSignal): Promise<MonthlyPoint[]> {
          return executeCancellableWellQuery(conn, sql, signal);
        },
        async cancel(): Promise<void> {
          try {
            await conn.cancelSent();
          } catch {
            // Ignore cancel errors when no query is currently executing.
          }
        },
      };
    } catch (err) {
      worker?.terminate();
      throw err;
    } finally {
      URL.revokeObjectURL(workerUrl);
    }
  })().catch((err: unknown) => {
    duckdbPromise = null;
    throw err;
  });
  return duckdbPromise;
}

const wellSeriesCache = new Map<string, MonthlyPoint[]>();
let connQueue: Promise<void> = Promise.resolve();

export async function queryWellSeriesFromMirror(params: {
  mirrorBaseUrl: string;
  source: string;
  wellId: string;
  firstYear: number;
  lastYear: number;
  availableYears?: readonly number[];
  signal?: AbortSignal;
}): Promise<{ rows: MonthlyPoint[]; partitionsQueried: number }> {
  const { signal } = params;
  if (signal?.aborted) {
    throw new DOMException("Aborted", "AbortError");
  }
  const cacheKey = `${params.source}:${params.wellId}:${params.firstYear}-${params.lastYear}`;
  const urls = buildWellPartitionUrls(
    params.mirrorBaseUrl,
    params.source,
    params.firstYear,
    params.lastYear,
    params.availableYears,
  );
  if (urls.length === 0) {
    return { rows: [], partitionsQueried: 0 };
  }
  const cached = wellSeriesCache.get(cacheKey);
  if (cached) {
    return { rows: cached, partitionsQueried: urls.length };
  }

  const db = await getDuckDb();
  if (signal?.aborted) {
    throw new DOMException("Aborted", "AbortError");
  }

  // Cancel any stale query on the shared connection and serialize execution.
  await db.cancel();
  const prev = connQueue;
  let release!: () => void;
  connQueue = new Promise<void>((resolve) => {
    release = resolve;
  });
  await prev;

  const onAbort = () => {
    void db.cancel();
  };
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    if (signal?.aborted) {
      throw new DOMException("Aborted", "AbortError");
    }
    const sql = buildWellQuerySql(urls, params.wellId);
    const rows = await db.query(sql, signal);
    if (signal?.aborted) {
      throw new DOMException("Aborted", "AbortError");
    }
    wellSeriesCache.set(cacheKey, rows);
    return { rows, partitionsQueried: urls.length };
  } finally {
    signal?.removeEventListener("abort", onAbort);
    release();
  }
}
