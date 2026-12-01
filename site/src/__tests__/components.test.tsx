// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const {
  mockLoadInitialBundle,
  mockLoadSearchIndex,
  mockLoadFieldMonthlyShard,
  mockLoadFacilityMonthlyShard,
  mockQueryWellSeriesFromMirror,
  mapHandlers,
  mockQueryRenderedFeatures,
  mockSetDOMContent,
  mockPopupRemove,
} = vi.hoisted(() => ({
  mockLoadInitialBundle: vi.fn(),
  mockLoadSearchIndex: vi.fn(),
  mockLoadFieldMonthlyShard: vi.fn(),
  mockLoadFacilityMonthlyShard: vi.fn(),
  mockQueryWellSeriesFromMirror: vi.fn(),
  mapHandlers: new Map<string, (ev: unknown) => void>(),
  mockQueryRenderedFeatures: vi.fn(),
  mockSetDOMContent: vi.fn(),
  mockPopupRemove: vi.fn(),
}));

vi.mock("../lib/dataClient", async () => {
  const actual = await vi.importActual<typeof import("../lib/dataClient")>("../lib/dataClient");
  return {
    ...actual,
    loadInitialBundle: mockLoadInitialBundle,
    loadSearchIndex: mockLoadSearchIndex,
    loadFieldMonthlyShard: mockLoadFieldMonthlyShard,
    loadFacilityMonthlyShard: mockLoadFacilityMonthlyShard,
  };
});

vi.mock("../lib/duckdbWell", async () => {
  const actual = await vi.importActual<typeof import("../lib/duckdbWell")>("../lib/duckdbWell");
  return {
    ...actual,
    queryWellSeriesFromMirror: mockQueryWellSeriesFromMirror,
  };
});

vi.mock("maplibre-gl", () => {
  class FakeMap {
    on(event: string, cb: (ev: unknown) => void) {
      mapHandlers.set(event, cb);
    }
    addControl() {}
    remove() {}
    getZoom() {
      return 4;
    }
    getLayer(id: string) {
      return id === "fields-fill" || id === "facilities-symbol" || id === "wells-circle"
        ? { id }
        : undefined;
    }
    getSource() {
      return undefined;
    }
    addSource() {}
    addLayer() {}
    hasImage() {
      return true;
    }
    addImage() {}
    setProjection() {}
    setStyle() {}
    setLayoutProperty() {}
    setFilter() {}
    fitBounds() {}
    flyTo() {}
    getCanvas() {
      return {
        style: { cursor: "" },
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      };
    }
    queryRenderedFeatures(...args: unknown[]) {
      return mockQueryRenderedFeatures(...args);
    }
  }

  class FakePopup {
    setLngLat() {
      return this;
    }
    setDOMContent(node: Node) {
      mockSetDOMContent(node);
      return this;
    }
    addTo() {
      return this;
    }
    remove() {
      mockPopupRemove();
    }
  }

  class FakeControl {}

  return {
    Map: FakeMap,
    Popup: FakePopup,
    AttributionControl: FakeControl,
    NavigationControl: FakeControl,
    setWorkerUrl: vi.fn(),
    addProtocol: vi.fn(),
  };
});

vi.mock("pmtiles", () => ({
  Protocol: class {
    tile = vi.fn();
  },
}));

vi.mock("../lib/echarts", () => ({
  echarts: {
    init: () => ({
      setOption: vi.fn(),
      resize: vi.fn(),
      dispose: vi.fn(),
      on: vi.fn(),
      off: vi.fn(),
      getDataURL: () => "data:image/png;base64,abc",
    }),
    graphic: {
      LinearGradient: class {},
    },
  },
}));

import { App } from "../App";
import { DashboardHeader } from "../components/DashboardHeader";
import { MapPane } from "../components/MapPane";
import { OverviewLeaderboards } from "../components/OverviewLeaderboards";
import { TopBar } from "../components/TopBar";
import type { SearchEntry, SiteMeta, SourceMeta } from "../types/data";

function makeSource(overrides: Partial<SourceMeta> & { id: string }): SourceMeta {
  return {
    id: overrides.id,
    country: overrides.country ?? overrides.id,
    country_code: overrides.country_code ?? overrides.id.slice(0, 2).toUpperCase(),
    publisher: overrides.publisher ?? "Regulator",
    docs_url: "https://example.test",
    licence: "Open Data",
    licence_url: "https://example.test/license",
    entity_type: overrides.entity_type ?? "field",
    bbox: [-10, -10, 10, 10],
    years: overrides.years ?? [2025, 2026],
    first_period: "2025-01-01",
    last_period: "2026-01-01",
    updated_at: "2026-02-01T00:00:00Z",
    counts: {
      production_rows: 100,
      producing_entities: 5,
      fields: 2,
      facilities: 1,
      wells: 3,
    },
    latest_oil_bpd: 100_000,
    latest_gas_e3m3d: 2_000,
    available_products: ["oil_prod", "gas_prod"],
    known_gaps: [],
  };
}

const SEVEN_SOURCES: SourceMeta[] = [
  makeSource({ id: "brazil", country: "Brazil", country_code: "BR", entity_type: "well" }),
  makeSource({ id: "norway", country: "Norway", country_code: "NO" }),
  makeSource({ id: "uk", country: "United Kingdom", country_code: "GB" }),
  makeSource({ id: "mexico", country: "Mexico", country_code: "MX" }),
  makeSource({ id: "colombia", country: "Colombia", country_code: "CO" }),
  makeSource({ id: "us-gom", country: "United States", country_code: "US", entity_type: "well" }),
  makeSource({ id: "us-ak", country: "United States", country_code: "US", entity_type: "well" }),
];

const TEST_META: SiteMeta = {
  schema_version: 2,
  generated_at: "2026-02-01T00:00:00Z",
  mirror: {
    repo: "mralbu/ogprod",
    revision: "main",
    base_url: "https://huggingface.co/datasets/mralbu/ogprod/resolve/main",
  },
  units: {
    oil_prod: "bbl/d",
    condensate_prod: "bbl/d",
    ngl_prod: "bbl/d",
    gas_prod: "e3m3/d",
    water_prod: "bbl/d",
    water_inj: "bbl/d",
    gas_inj: "e3m3/d",
    co2_inj: "e3m3/d",
  },
  has_tiles: false,
  sources: SEVEN_SOURCES,
};

beforeEach(() => {
  vi.clearAllMocks();
  mapHandlers.clear();
  window.history.replaceState(null, "", "/");
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
});

afterEach(() => {
  cleanup();
});

describe("TopBar", () => {
  it("avoids duplicate country codes in dropdown options", () => {
    render(
      <TopBar
        sources={SEVEN_SOURCES}
        activeSource={null}
        onSelectSource={vi.fn()}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={vi.fn()}
      />,
    );

    const options = Array.from(screen.getAllByRole("option")).map((el) => el.textContent);
    expect(options).toContain("Brazil (BR)");
    expect(options).toContain("US (GoM)");
    expect(options).toContain("US (AK)");
    expect(options).not.toContain("US (GoM) (US)");
    expect(options).not.toContain("US (AK) (US)");
  });

  it("pre-normalizes search index, caps results at 14, and supports keyboard navigation", async () => {
    const entries: SearchEntry[] = Array.from({ length: 20 }, (_, i) => ({
      t: "field",
      s: "brazil",
      id: `F-${i}`,
      n: i === 1 ? "Búzios Prime" : `Alpha Field ${i}`,
      b: "Santos",
      lo: 1000 - i,
    }));
    mockLoadSearchIndex.mockResolvedValue(entries);
    const onSelectSearchEntry = vi.fn();

    render(
      <TopBar
        sources={SEVEN_SOURCES}
        activeSource={null}
        onSelectSource={vi.fn()}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={onSelectSearchEntry}
      />,
    );

    const input = screen.getByPlaceholderText("Search fields, FPSOs, wells…");
    expect(input.getAttribute("role")).toBe("combobox");
    fireEvent.focus(input);

    await waitFor(() => {
      const listbox = screen.getByRole("listbox");
      expect(listbox.querySelectorAll('[role="option"]')).toHaveLength(14);
    });

    fireEvent.change(input, { target: { value: "búzios" } });
    const listbox = screen.getByRole("listbox");
    const filtered = Array.from(listbox.querySelectorAll('[role="option"]'));
    expect(filtered).toHaveLength(1);
    expect(filtered[0].textContent).toContain("Búzios Prime");

    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(filtered[0].getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(input, { key: "Enter" });

    expect(onSelectSearchEntry).toHaveBeenCalledWith(entries[1]);
    expect(screen.queryByRole("listbox")).toBeNull();
  });
});

describe("DashboardHeader", () => {
  it("renders a subtitle for basin selections and gates export buttons", () => {
    const { rerender } = render(
      <DashboardHeader
        title="Santos"
        selection={{ kind: "basin", source: "brazil", basin: "Santos" }}
        selectedField={null}
        selectedFacility={null}
        activeSourcesMeta={SEVEN_SOURCES}
        wellPartitionsQueried={null}
        canExport={false}
        onBackToOverview={vi.fn()}
        onExportPng={vi.fn()}
        onExportCsv={vi.fn()}
      />,
    );

    expect(screen.getByText("Brazil · Basin / Area aggregate")).toBeTruthy();
    expect((screen.getByRole("button", { name: "PNG" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "CSV" }) as HTMLButtonElement).disabled).toBe(true);

    rerender(
      <DashboardHeader
        title="Santos"
        selection={{ kind: "basin", source: "brazil", basin: "Santos" }}
        selectedField={null}
        selectedFacility={null}
        activeSourcesMeta={SEVEN_SOURCES}
        wellPartitionsQueried={null}
        canExport={true}
        onBackToOverview={vi.fn()}
        onExportPng={vi.fn()}
        onExportCsv={vi.fn()}
      />,
    );

    expect((screen.getByRole("button", { name: "PNG" }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole("button", { name: "CSV" }) as HTMLButtonElement).disabled).toBe(false);
  });
});

describe("OverviewLeaderboards", () => {
  it("supports tablist ARIA and keyboard activation on leaderboard rows", () => {
    const onSelectEntity = vi.fn();
    render(
      <OverviewLeaderboards
        sources={SEVEN_SOURCES}
        activeSource={null}
        unitSystem="oilfield_e3m3"
        fieldsSummary={[
          {
            source: "brazil",
            field_id: "BUZIOS",
            field_name: "Búzios",
            basin: "Santos",
            region: "RJ",
            environment: "offshore",
            operator: "Petrobras",
            status: "Active",
            water_depth_m: 2000,
            area_km2: 400,
            first_year: 2018,
            last_year: 2026,
            latest_period: "2026-01-01",
            cum_oil_mmbbl: 1200,
            latest_oil_bpd: 700_000,
            latest_gas_e3m3d: 25_000,
            lon: -42.5,
            lat: -24.6,
          },
        ]}
        facilitiesSummary={[]}
        basinMonthly={{
          brazil: { Santos: [{ p: "2026-01-01", oil_prod: 1_500_000, gas_prod: 50_000 }] },
        }}
        onSelectEntity={onSelectEntity}
      />,
    );

    const fieldRow = screen.getByText("Búzios").closest("tr");
    expect(fieldRow).not.toBeNull();
    fireEvent.keyDown(fieldRow!, { key: "Enter" });
    expect(onSelectEntity).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "field", source: "brazil", id: "BUZIOS" }),
    );

    const basinsTab = screen.getByRole("tab", { name: "Basins & Areas" });
    fireEvent.click(basinsTab);
    expect(basinsTab.getAttribute("aria-selected")).toBe("true");
    const basinRow = screen.getByText("Santos").closest("tr");
    fireEvent.keyDown(basinRow!, { key: " " });
    expect(onSelectEntity).toHaveBeenCalledWith({
      kind: "basin",
      source: "brazil",
      basin: "Santos",
    });
  });
});

describe("MapPane popup DOM escaping", () => {
  it("renders feature properties via textContent without injecting HTML elements", () => {
    render(
      <MapPane
        meta={TEST_META}
        activeSource={null}
        selection={{ kind: "overview" }}
        fieldsSummary={[]}
        facilitiesSummary={[]}
        onSelectEntity={vi.fn()}
      />,
    );

    const onMouseMove = mapHandlers.get("mousemove");
    expect(onMouseMove).toBeDefined();

    const xssPayload = '<img src=x onerror="alert(1)">';
    mockQueryRenderedFeatures.mockReturnValue([
      {
        layer: { id: "wells-circle" },
        properties: {
          source: "brazil",
          well_id: "W-1",
          well_name: xssPayload,
          field_name: "<script>alert(2)</script>",
          latest_oil_bpd: 1200,
        },
      },
    ]);

    onMouseMove!({ point: { x: 10, y: 10 }, lngLat: { lng: -42.5, lat: -24.6 } });

    expect(mockSetDOMContent).toHaveBeenCalledOnce();
    const popupNode = mockSetDOMContent.mock.calls[0][0] as HTMLDivElement;
    expect(popupNode.querySelector("img")).toBeNull();
    expect(popupNode.querySelector("script")).toBeNull();
    expect(popupNode.textContent).toContain(xssPayload);
    expect(popupNode.textContent).toContain("<script>alert(2)</script>");
  });
});

describe("App integration", () => {
  it("hydrates ?entity=well:<source>/<id> deep links from search index and queries mirror", async () => {
    window.history.replaceState(null, "", "/?entity=well:brazil/7-BUZ-1-RJS");
    mockLoadInitialBundle.mockResolvedValue({
      meta: TEST_META,
      countryMonthly: { brazil: [{ p: "2026-01-01", oil_prod: 3_000_000 }] },
      basinMonthly: {},
      fieldsSummary: [],
      facilitiesSummary: [],
    });
    mockLoadSearchIndex.mockResolvedValue([
      {
        t: "well",
        s: "brazil",
        id: "7-BUZ-1-RJS",
        n: "7-BUZ-1-RJS",
        f: "Búzios",
        b: "Santos",
        fy: 2024,
        ly: 2026,
        lon: -42.52,
        lat: -24.58,
      },
    ]);
    mockQueryWellSeriesFromMirror.mockResolvedValue({
      rows: [{ p: "2026-01-01", oil_prod: 45_000, gas_prod: 1_500 }],
      partitionsQueried: 3,
    });

    render(<App />);

    await waitFor(() => {
      expect(mockQueryWellSeriesFromMirror).toHaveBeenCalledWith(
        expect.objectContaining({
          source: "brazil",
          wellId: "7-BUZ-1-RJS",
          firstYear: 2024,
          lastYear: 2026,
        }),
      );
    });

    await waitFor(() => {
      expect((screen.getByRole("button", { name: "CSV" }) as HTMLButtonElement).disabled).toBe(
        false,
      );
    });
    expect(screen.getByText("7-BUZ-1-RJS")).toBeTruthy();
  });

  it("shows error state and disables export buttons when a field shard fails to load", async () => {
    window.history.replaceState(null, "", "/?entity=field:brazil/BUZIOS");
    mockLoadInitialBundle.mockResolvedValue({
      meta: TEST_META,
      countryMonthly: { brazil: [{ p: "2026-01-01", oil_prod: 3_000_000 }] },
      basinMonthly: {},
      fieldsSummary: [],
      facilitiesSummary: [],
    });
    mockLoadFieldMonthlyShard.mockRejectedValue(new Error("Shard HTTP 503"));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText(/Shard HTTP 503/)).toBeTruthy();
    });
    expect((screen.getByRole("button", { name: "PNG" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "CSV" }) as HTMLButtonElement).disabled).toBe(true);
  });
});
