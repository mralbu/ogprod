import { describe, expect, it, vi } from "vitest";
import { buildComparisonCsv, buildSeriesCsv, downloadCsv, escapeCsvCell } from "../lib/csvExport";
import { buildSourceComparisonTable } from "../lib/timeSeriesOption";
import type { SourceMeta } from "../types/data";

describe("CSV export", () => {
  it("exports converted units and optional FPSO utilization", () => {
    const csv = buildSeriesCsv(
      [
        { p: "2026-01-01", oil_prod: 100_000, gas_prod: 1_000, oil_util: 0.8 },
        { p: "2026-02-01", oil_prod: 90_000 },
      ],
      ["oil_prod", "gas_prod"],
      "oilfield_mmcf",
      { includeUtilization: true },
    );
    const lines = csv.trim().split("\n");
    expect(lines[0]).toBe("period,Oil (bbl/d),Gas (MMcf/d),Oil Utilization (%)");
    expect(lines[1]).toBe("2026-01-01,100000.00,35.31,80.00");
    expect(lines[2]).toBe("2026-02-01,90000.00,,");
  });

  it("exports derived GOR and Water Cut columns in active units", () => {
    const csv = buildSeriesCsv(
      [
        { p: "2026-01-01", oil_prod: 10_000, gas_prod: 300, water_prod: 10_000 },
        { p: "2026-02-01", oil_prod: 10_000 },
      ],
      ["oil_prod", "gor", "water_cut"],
      "oilfield_mmcf",
    );
    const lines = csv.trim().split("\n");
    expect(lines[0]).toBe("period,Oil (bbl/d),GOR (scf/bbl),WCUT (%)");
    expect(lines[1]).toBe("2026-01-01,10000.00,1059.44,50.00");
    expect(lines[2]).toBe("2026-02-01,10000.00,,");
  });

  it("exports per-source columns with empty cells for lagging months", () => {
    const table = buildSourceComparisonTable({
      countryMonthly: {
        brazil: [
          { p: "2026-01-01", oil_prod: 3_000_000 },
          { p: "2026-02-01", oil_prod: 3_100_000 },
        ],
        uk: [{ p: "2026-01-01", oil_prod: 600_000 }],
      },
      sources: [
        { id: "brazil", country: "Brazil" },
        { id: "uk", country: "United Kingdom" },
      ] as unknown as SourceMeta[],
      product: "oil_prod",
      unitSystem: "oilfield_e3m3",
    });
    const lines = buildComparisonCsv(table).trim().split("\n");
    expect(lines[0]).toBe("period,Brazil (bbl/d),United Kingdom (bbl/d)");
    expect(lines[1]).toBe("2026-01-01,3000000.00,600000.00");
    expect(lines[2]).toBe("2026-02-01,3100000.00,");
  });

  it("quotes commas, quotes, LF, and CR and neutralizes spreadsheet formula prefixes", () => {
    expect(escapeCsvCell("plain")).toBe("plain");
    expect(escapeCsvCell("-42.50")).toBe("-42.50");
    expect(escapeCsvCell("a,b")).toBe('"a,b"');
    expect(escapeCsvCell('a"b')).toBe('"a""b"');
    expect(escapeCsvCell("line1\nline2")).toBe('"line1\nline2"');
    expect(escapeCsvCell("line1\rline2")).toBe('"line1\rline2"');
    expect(escapeCsvCell("=CMD|' /C calc'!A0")).toBe("'=CMD|' /C calc'!A0");
    expect(escapeCsvCell("+1+1")).toBe("'+1+1");
    expect(escapeCsvCell("-1+1")).toBe("'-1+1");
    expect(escapeCsvCell("@SUM(A1:A2)")).toBe("'@SUM(A1:A2)");
    expect(escapeCsvCell("\t=1")).toBe("'\t=1");
    expect(escapeCsvCell("\r=1")).toBe(`"'\r=1"`);
  });

  it("defers URL.revokeObjectURL until after click completes", () => {
    vi.useFakeTimers();
    const createObjectURL = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock");
    const revokeObjectURL = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const fakeAnchor = { href: "", download: "", click: vi.fn() };
    const origDoc = globalThis.document;
    globalThis.document = {
      createElement: vi.fn(() => fakeAnchor),
      body: { appendChild: vi.fn(), removeChild: vi.fn() },
    } as unknown as Document;

    try {
      downloadCsv("test.csv", "a,b\n1,2\n");
      expect(fakeAnchor.click).toHaveBeenCalledOnce();
      expect(revokeObjectURL).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1000);
      expect(revokeObjectURL).toHaveBeenCalledWith("blob:mock");
    } finally {
      globalThis.document = origDoc;
      createObjectURL.mockRestore();
      revokeObjectURL.mockRestore();
      vi.useRealTimers();
    }
  });
});
