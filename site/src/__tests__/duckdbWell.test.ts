import { describe, expect, it, vi } from "vitest";
import {
  buildWellPartitionUrls,
  buildWellQuerySql,
  executeCancellableWellQuery,
  queryWellSeriesFromMirror,
  resolveWellQueryPlan,
} from "../lib/duckdbWell";

describe("lazy DuckDB-WASM well query pruning", () => {
  it("requests only partitions between firstYear and lastYear", () => {
    const urls = buildWellPartitionUrls(
      "https://huggingface.co/datasets/mralbu/ogprod/resolve/main/",
      "brazil",
      2023,
      2025,
      [2020, 2021, 2022, 2023, 2025, 2026],
    );
    expect(urls).toEqual([
      "https://huggingface.co/datasets/mralbu/ogprod/resolve/main/production/source=brazil/year=2023/data.parquet",
      "https://huggingface.co/datasets/mralbu/ogprod/resolve/main/production/source=brazil/year=2025/data.parquet",
    ]);
  });

  it("returns empty array when year bounds are inverted", () => {
    expect(buildWellPartitionUrls("https://example.com", "brazil", 2026, 2020)).toEqual([]);
  });

  it("escapes single quotes in well IDs when constructing SQL", () => {
    const sql = buildWellQuerySql(
      ["https://example.com/production/source=brazil/year=2026/data.parquet"],
      "7-O'NEIL-1-RJS",
    );
    expect(sql).toContain("WHERE entity_type = 'well' AND entity_id = '7-O''NEIL-1-RJS'");
    expect(sql).toContain("read_parquet(['https://example.com/production/source=brazil/year=2026/data.parquet'])");
  });

  it("skips DuckDB-WASM for field-level sources and wellbores without production years", () => {
    expect(
      resolveWellQueryPlan({ sourceEntityType: "field", firstYear: 1975, lastYear: 2026 }),
    ).toEqual({ canQuery: false, reason: "field_level_source" });

    expect(resolveWellQueryPlan({ sourceEntityType: "well" })).toEqual({
      canQuery: false,
      reason: "no_well_history",
    });

    expect(
      resolveWellQueryPlan({ sourceEntityType: "well", firstYear: 2026, lastYear: 2020 }),
    ).toEqual({ canQuery: false, reason: "no_well_history" });

    expect(
      resolveWellQueryPlan({ sourceEntityType: "well", firstYear: 2021, lastYear: 2026 }),
    ).toEqual({ canQuery: true, firstYear: 2021, lastYear: 2026 });
  });

  it("rejects immediately when passed an already-aborted AbortSignal", async () => {
    const controller = new AbortController();
    controller.abort();
    await expect(
      queryWellSeriesFromMirror({
        mirrorBaseUrl: "https://example.com",
        source: "brazil",
        wellId: "W1",
        firstYear: 2024,
        lastYear: 2025,
        signal: controller.signal,
      }),
    ).rejects.toMatchObject({ name: "AbortError" });
  });

  it("streams rows via conn.send() and calls cancelSent() on abort", async () => {
    const cancelSent = vi.fn().mockResolvedValue(true);
    const send = vi.fn().mockResolvedValue({
      async *[Symbol.asyncIterator]() {
        yield {
          toArray: () => [
            { toJSON: () => ({ p: "2025-01-01", oil_prod: 1200, gas_prod: 30, water_prod: null }) },
          ],
        };
      },
    });
    const rows = await executeCancellableWellQuery({ send, cancelSent }, "SELECT 1");
    expect(send).toHaveBeenCalledWith("SELECT 1");
    expect(rows).toEqual([{ p: "2025-01-01", oil_prod: 1200, gas_prod: 30 }]);

    const controller = new AbortController();
    const cancelOnAbort = vi.fn().mockResolvedValue(true);
    const slowSend = vi.fn().mockImplementation(
      () =>
        new Promise((_resolve, reject) => {
          cancelOnAbort.mockImplementation(async () => {
            reject(new Error("cancelled"));
            return true;
          });
        }),
    );
    const pending = executeCancellableWellQuery(
      { send: slowSend, cancelSent: cancelOnAbort },
      "SELECT slow",
      controller.signal,
    );
    controller.abort();
    await expect(pending).rejects.toThrow("cancelled");
    expect(cancelOnAbort).toHaveBeenCalledTimes(1);
  });
});
