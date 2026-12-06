import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearDataClientCaches,
  loadFacilityMonthlyShard,
  loadFieldMonthlyShard,
  loadInitialBundle,
  loadLocalWellSeries,
  loadSearchIndex,
} from "../lib/dataClient";

describe("dataClient cache eviction and 404 handling", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    clearDataClientCaches();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("evicts failed field shard fetches so transient errors can recover on retry", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("server error", { status: 500 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ BUZIOS: [{ p: "2026-01-01", oil_prod: 500000 }] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    globalThis.fetch = fetchMock;

    await expect(loadFieldMonthlyShard("brazil")).rejects.toThrow(/500/);
    const recovered = await loadFieldMonthlyShard("brazil");
    expect(recovered.BUZIOS).toHaveLength(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("maps HTTP 404 facility shards to empty object but evicts 500 errors for retry", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("not found", { status: 404 }))
      .mockResolvedValueOnce(new Response("unavailable", { status: 503 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ FPSO1: [{ p: "2026-01-01", oil_prod: 100000 }] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    globalThis.fetch = fetchMock;

    const missing = await loadFacilityMonthlyShard("colombia");
    expect(missing).toEqual({});
    // Cached 404 does not refetch.
    expect(await loadFacilityMonthlyShard("colombia")).toEqual({});

    await expect(loadFacilityMonthlyShard("brazil")).rejects.toThrow(/503/);
    const recovered = await loadFacilityMonthlyShard("brazil");
    expect(recovered.FPSO1).toHaveLength(1);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("evicts search index promise on transient network error and succeeds on retry", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockRejectedValueOnce(new TypeError("network down"))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify([{ t: "well", s: "brazil", id: "W1", n: "Well 1", fy: 2024, ly: 2026 }]),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
    globalThis.fetch = fetchMock;

    await expect(loadSearchIndex()).rejects.toThrow(/network down/);
    const entries = await loadSearchIndex();
    expect(entries).toHaveLength(1);
    expect(entries[0].id).toBe("W1");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("URL-encodes source segments and treats 404 field shards as empty", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("not found", { status: 404 }));
    globalThis.fetch = fetchMock;

    const shard = await loadFieldMonthlyShard("../country_monthly");
    expect(shard).toEqual({});
    const requestedUrl = String(fetchMock.mock.calls[0]?.[0] ?? "");
    expect(requestedUrl).toContain("rollups/field_monthly/..%2Fcountry_monthly.json");
  });

  it("loads all 5 initial bundle JSON assets and rejects on HTTP failure", async () => {
    const payloads: Record<string, unknown> = {
      "meta.json": { schema_version: 2, sources: [] },
      "rollups/country_monthly.json": { brazil: [] },
      "rollups/basin_monthly.json": {},
      "rollups/fields_summary.json": [],
      "rollups/facilities_summary.json": [],
    };
    globalThis.fetch = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      const match = Object.entries(payloads).find(([suffix]) => url.endsWith(suffix));
      if (!match) return new Response("missing", { status: 404 });
      return new Response(JSON.stringify(match[1]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const bundle = await loadInitialBundle();
    expect(bundle.meta.schema_version).toBe(2);
    expect(bundle.countryMonthly).toEqual({ brazil: [] });
    expect(bundle.fieldsSummary).toEqual([]);

    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValue(new Response("bad gateway", { status: 502 }));
    await expect(loadInitialBundle()).rejects.toThrow(/502/);
  });

  it("queries local well series with encoded query params and maps 404 to empty", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(JSON.stringify([{ p: "2025-01-01", oil_prod: 1234.5 }]), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(new Response("not found", { status: 404 }))
      .mockResolvedValueOnce(new Response("boom", { status: 500 }));
    globalThis.fetch = fetchMock;

    const rows = await loadLocalWellSeries("brazil", "35/11-12 A");
    expect(rows).toEqual([{ p: "2025-01-01", oil_prod: 1234.5 }]);
    const requestedUrl = String(fetchMock.mock.calls[0]?.[0] ?? "");
    expect(requestedUrl).toContain("data/well.json?source=brazil&id=35%2F11-12+A");

    expect(await loadLocalWellSeries("brazil", "MISSING")).toEqual([]);
    await expect(loadLocalWellSeries("brazil", "ERR")).rejects.toThrow(/500/);
  });
});
