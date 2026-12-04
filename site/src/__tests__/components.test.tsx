// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const {
  mockLoadInitialBundle,
  mockLoadSearchIndex,
  mockLoadFieldMonthlyShard,
  mockLoadFacilityMonthlyShard,
  mockQueryWellSeriesFromMirror,
  mapHandlers,
  mockQueryRenderedFeatures,
  mockSetFilter,
  mockSetPaintProperty,
  mockSetDOMContent,
  mockPopupRemove,
  mockChartSetOption,
  mockChartDispose,
} = vi.hoisted(() => ({
  mockLoadInitialBundle: vi.fn(),
  mockLoadSearchIndex: vi.fn(),
  mockLoadFieldMonthlyShard: vi.fn(),
  mockLoadFacilityMonthlyShard: vi.fn(),
  mockQueryWellSeriesFromMirror: vi.fn(),
  mapHandlers: new Map<string, (ev: unknown) => void>(),
  mockQueryRenderedFeatures: vi.fn(),
  mockSetFilter: vi.fn(),
  mockSetPaintProperty: vi.fn(),
  mockSetDOMContent: vi.fn(),
  mockPopupRemove: vi.fn(),
  mockChartSetOption: vi.fn(),
  mockChartDispose: vi.fn(),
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
      const types: Record<string, string> = {
        "fields-fill": "fill",
        "fields-outline": "line",
        "fields-label": "symbol",
        "facilities-symbol": "symbol",
        "wells-circle": "circle",
        "fields-selected": "line",
      };
      return id in types ? { id, type: types[id] } : undefined;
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
    getStyle() {
      return { layers: [{ id: "water" }, { id: "waterway" }] };
    }
    setLayoutProperty() {}
    setPaintProperty(...args: unknown[]) {
      mockSetPaintProperty(...args);
    }
    setFilter(...args: unknown[]) {
      mockSetFilter(...args);
    }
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
      setOption: mockChartSetOption,
      resize: vi.fn(),
      dispose: mockChartDispose,
      on: vi.fn(),
      off: vi.fn(),
      getDataURL: () => "data:image/png;base64,abc",
    }),
    graphic: {
      LinearGradient: class {},
    },
  },
}));

import { App, hydrateWellSelection } from "../App";
import { DashboardHeader } from "../components/DashboardHeader";
import { DashboardPane, toggleProductSelection } from "../components/DashboardPane";
import { KpiStrip } from "../components/KpiStrip";
import { MapPane } from "../components/MapPane";
import { OverviewLeaderboards } from "../components/OverviewLeaderboards";
import { TopBar } from "../components/TopBar";
import { UtilizationChart } from "../components/UtilizationChart";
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

  it("returns to the all-sources overview through the logo or Control+Home", async () => {
    mockLoadSearchIndex.mockResolvedValue([]);
    const onSelectSource = vi.fn();
    render(
      <TopBar
        sources={SEVEN_SOURCES.slice(0, 2)}
        activeSource="norway"
        onSelectSource={onSelectSource}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={vi.fn()}
      />,
    );

    const input = screen.getByRole("combobox", {
      name: "Search countries, fields, FPSOs, and wells",
    });
    fireEvent.change(input, { target: { value: "Norway" } });
    await waitFor(() => {
      expect(screen.getByRole("listbox")).toBeTruthy();
    });

    const homeLink = screen.getByRole("link", { name: "Go to ogprod overview" });
    expect(homeLink.getAttribute("href")).toBe("/");
    expect(homeLink.getAttribute("aria-keyshortcuts")).toBe("Control+Home");
    fireEvent.click(homeLink);

    expect(onSelectSource).toHaveBeenCalledWith(null);
    expect((input as HTMLInputElement).value).toBe("");
    expect(screen.queryByRole("listbox")).toBeNull();

    fireEvent.change(input, { target: { value: "Norway" } });
    await waitFor(() => {
      expect(screen.getByRole("listbox")).toBeTruthy();
    });
    fireEvent.keyDown(input, { key: "Home", ctrlKey: true });

    expect(onSelectSource).toHaveBeenNthCalledWith(2, null);
    expect((input as HTMLInputElement).value).toBe("");
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("focuses and clears search with slash and removes focus with Escape", async () => {
    mockLoadSearchIndex.mockResolvedValue([]);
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

    const input = screen.getByRole("combobox", {
      name: "Search countries, fields, FPSOs, and wells",
    });
    expect(input.getAttribute("aria-keyshortcuts")).toBe("/");
    expect(screen.getByText("/").getAttribute("aria-hidden")).toBe("true");
    fireEvent.change(input, { target: { value: "Norway" } });
    expect(screen.queryByText("/")).toBeNull();
    fireEvent.keyDown(document, { key: "/" });

    expect(document.activeElement).toBe(input);
    expect(screen.getByText("/")).toBeTruthy();
    expect((input as HTMLInputElement).value).toBe("");
    await waitFor(() => {
      expect(screen.getByText("No matching countries or entities.")).toBeTruthy();
    });
    expect(mockLoadSearchIndex).toHaveBeenCalledOnce();

    fireEvent.change(input, { target: { value: "Norway" } });
    fireEvent.keyDown(input, { key: "/" });
    expect((input as HTMLInputElement).value).toBe("");
    expect(document.activeElement).toBe(input);

    fireEvent.keyDown(input, { key: "Escape" });
    expect(document.activeElement).not.toBe(input);
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("does not steal slash from editable controls or modified shortcuts", () => {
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

    const units = screen.getByRole("combobox", { name: "Units" });
    (units as HTMLElement).focus();
    fireEvent.keyDown(units, { key: "/" });
    fireEvent.keyDown(document, { key: "/", ctrlKey: true });
    fireEvent.keyDown(document, { key: "/", metaKey: true });
    fireEvent.keyDown(document, { key: "/", altKey: true });

    expect(document.activeElement).toBe(units);
    expect(mockLoadSearchIndex).not.toHaveBeenCalled();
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

    const input = screen.getByPlaceholderText("Search…");
    expect(input.getAttribute("role")).toBe("combobox");
    expect(input.getAttribute("aria-label")).toBe("Search countries, fields, FPSOs, and wells");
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

  it("selects a country search result through the source toggle handler", async () => {
    mockLoadSearchIndex.mockResolvedValue([]);
    const onSelectSource = vi.fn();
    const onSelectSearchEntry = vi.fn();
    const twoSources = SEVEN_SOURCES.slice(0, 2);
    const { rerender } = render(
      <TopBar
        sources={twoSources}
        activeSource={null}
        onSelectSource={onSelectSource}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={onSelectSearchEntry}
      />,
    );

    const input = screen.getByRole("combobox", {
      name: "Search countries, fields, FPSOs, and wells",
    });
    fireEvent.change(input, { target: { value: "Norway" } });
    await waitFor(() => {
      expect(screen.getByText("COUNTRY")).toBeTruthy();
    });
    expect(screen.getByRole("option", { name: /Norway/ }).textContent).toContain("Norway (NO)");

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSelectSource).toHaveBeenCalledWith("norway");
    expect(onSelectSearchEntry).not.toHaveBeenCalled();
    expect((input as HTMLInputElement).value).toBe("Norway (NO)");
    expect(screen.queryByRole("listbox")).toBeNull();

    rerender(
      <TopBar
        sources={twoSources}
        activeSource="norway"
        onSelectSource={onSelectSource}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={onSelectSearchEntry}
      />,
    );
    expect(screen.getByRole("button", { name: /Norway/ }).getAttribute("aria-pressed")).toBe(
      "true",
    );
  });

  it("matches sub-national sources by full country name", async () => {
    mockLoadSearchIndex.mockResolvedValue([]);
    const onSelectSource = vi.fn();
    render(
      <TopBar
        sources={SEVEN_SOURCES}
        activeSource={null}
        onSelectSource={onSelectSource}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={vi.fn()}
      />,
    );

    const input = screen.getByRole("combobox", {
      name: "Search countries, fields, FPSOs, and wells",
    });
    fireEvent.change(input, { target: { value: "United States" } });
    await waitFor(() => {
      expect(screen.getByRole("listbox")).toBeTruthy();
    });
    const listbox = within(screen.getByRole("listbox"));
    expect(listbox.getByRole("option", { name: /US \(GoM\)/ })).toBeTruthy();
    const akOption = listbox.getByRole("option", { name: /US \(AK\)/ });
    expect(akOption).toBeTruthy();

    fireEvent.click(akOption);
    expect(onSelectSource).toHaveBeenCalledWith("us-ak");
  });

  it("sets aria-pressed on source switcher pills and surfaces retryable search errors", async () => {
    const twoSources = SEVEN_SOURCES.slice(0, 2);
    mockLoadSearchIndex
      .mockRejectedValueOnce(new Error("network timeout"))
      .mockResolvedValueOnce([
        { t: "field", s: "brazil", id: "BUZIOS", n: "Búzios", lo: 500_000 },
      ]);

    render(
      <TopBar
        sources={twoSources}
        activeSource="brazil"
        onSelectSource={vi.fn()}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={vi.fn()}
      />,
    );

    expect(screen.getByRole("button", { name: "All" }).getAttribute("aria-pressed")).toBe("false");
    expect(screen.getByRole("button", { name: /Brazil/ }).getAttribute("aria-pressed")).toBe(
      "true",
    );
    expect(screen.getByRole("button", { name: /Norway/ }).getAttribute("aria-pressed")).toBe(
      "false",
    );

    const input = screen.getByRole("combobox", {
      name: "Search countries, fields, FPSOs, and wells",
    });
    fireEvent.focus(input);

    await waitFor(() => {
      expect(screen.getByText("Unable to load search index.")).toBeTruthy();
    });
    expect(screen.queryByText("No matching countries or entities.")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => {
      expect(screen.getByText("Búzios")).toBeTruthy();
    });
  });

  it("searches globally across all countries even when a single source is focused", async () => {
    const entries: SearchEntry[] = [
      { t: "field", s: "norway", id: "SVERDRUP", n: "Johan Sverdrup", lo: 530_000 },
      { t: "field", s: "brazil", id: "BUZIOS", n: "Búzios", lo: 700_000 },
      { t: "field", s: "uk", id: "FORTIES", n: "Forties", lo: 20_000 },
    ];
    mockLoadSearchIndex.mockResolvedValueOnce(entries);
    const onSelectSearchEntry = vi.fn();

    render(
      <TopBar
        sources={SEVEN_SOURCES}
        activeSource="norway"
        onSelectSource={vi.fn()}
        unitSystem="oilfield_e3m3"
        onChangeUnits={vi.fn()}
        onSelectSearchEntry={onSelectSearchEntry}
      />,
    );

    const input = screen.getByRole("combobox", {
      name: "Search countries, fields, FPSOs, and wells",
    });
    fireEvent.focus(input);
    await waitFor(() => {
      const listbox = screen.getByRole("listbox", { name: "Search results" });
      expect(listbox.querySelectorAll('[role="option"]')).toHaveLength(3);
    });

    fireEvent.change(input, { target: { value: "Búzios" } });
    const listbox = screen.getByRole("listbox", { name: "Search results" });
    const filtered = listbox.querySelectorAll('[role="option"]');
    expect(filtered).toHaveLength(1);
    fireEvent.click(filtered[0]);
    expect(onSelectSearchEntry).toHaveBeenCalledWith(entries[1]);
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

    const fieldsTab = screen.getByRole("tab", { name: "Top Fields" });
    const basinsTab = screen.getByRole("tab", { name: "Basins & Areas" });
    expect(fieldsTab.id).toBe("overview-tab-fields");
    expect(fieldsTab.getAttribute("aria-controls")).toBe("overview-tabpanel-fields");
    expect(screen.getByRole("tabpanel").getAttribute("aria-labelledby")).toBe("overview-tab-fields");

    fireEvent.click(basinsTab);
    expect(basinsTab.getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("tabpanel").id).toBe("overview-tabpanel-basins");
    expect(screen.getByRole("tabpanel").getAttribute("aria-labelledby")).toBe("overview-tab-basins");
    const basinRow = screen.getByText("Santos").closest("tr");
    fireEvent.keyDown(basinRow!, { key: " " });
    expect(onSelectEntity).toHaveBeenCalledWith({
      kind: "basin",
      source: "brazil",
      basin: "Santos",
    });
  });

  it("renders empty states across tabs and sorts gas-only basins cleanly with null oil", () => {
    render(
      <OverviewLeaderboards
        sources={SEVEN_SOURCES}
        activeSource="italy"
        unitSystem="oilfield_e3m3"
        fieldsSummary={[]}
        facilitiesSummary={[]}
        basinMonthly={{
          italy: {
            "Gas Basin A": [{ p: "2026-01-01", gas_prod: 100 }],
            "Gas Basin B": [{ p: "2026-01-01", gas_prod: 500 }],
          },
        }}
        onSelectEntity={vi.fn()}
      />,
    );

    expect(screen.getByText("No fields available for this selection.")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "FPSOs & Platforms" }));
    expect(screen.getByText("No facilities available for this selection.")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "Basins & Areas" }));
    const bodyRows = Array.from(document.querySelectorAll("tbody tr"));
    expect(bodyRows).toHaveLength(2);
    expect(bodyRows[0].textContent).toContain("Gas Basin B");
    expect(bodyRows[0].textContent).toContain("—");
    expect(bodyRows[1].textContent).toContain("Gas Basin A");
  });

  it("ranks active basins ahead of retired basins with older last periods", () => {
    render(
      <OverviewLeaderboards
        sources={SEVEN_SOURCES}
        activeSource="brazil"
        unitSystem="oilfield_e3m3"
        fieldsSummary={[]}
        facilitiesSummary={[]}
        basinMonthly={{
          brazil: {
            "Retired Giant": [{ p: "2008-06-01", oil_prod: 900_000, gas_prod: 40_000 }],
            "Active Basin": [{ p: "2026-01-01", oil_prod: 120_000, gas_prod: 5_000 }],
          },
        }}
        onSelectEntity={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Basins & Areas" }));
    const bodyRows = Array.from(document.querySelectorAll("tbody tr"));
    expect(bodyRows).toHaveLength(2);
    expect(bodyRows[0].textContent).toContain("Active Basin");
    expect(bodyRows[1].textContent).toContain("Retired Giant");
    expect(bodyRows[1].textContent).toContain("—");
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

  it("switches mutually exclusively between Light, Ocean, and Satellite basemap modes", () => {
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

    const group = screen.getByRole("group", { name: "Basemap style" });
    const lightBtn = within(group).getByRole("button", { name: "Light basemap" });
    const oceanBtn = within(group).getByRole("button", { name: "Ocean terrain basemap" });
    const satBtn = within(group).getByRole("button", { name: "Satellite basemap" });

    expect(lightBtn.getAttribute("aria-pressed")).toBe("true");
    expect(oceanBtn.getAttribute("aria-pressed")).toBe("false");
    expect(satBtn.getAttribute("aria-pressed")).toBe("false");

    fireEvent.click(oceanBtn);
    expect(lightBtn.getAttribute("aria-pressed")).toBe("false");
    expect(oceanBtn.getAttribute("aria-pressed")).toBe("true");
    expect(satBtn.getAttribute("aria-pressed")).toBe("false");

    fireEvent.click(satBtn);
    expect(lightBtn.getAttribute("aria-pressed")).toBe("false");
    expect(oceanBtn.getAttribute("aria-pressed")).toBe("false");
    expect(satBtn.getAttribute("aria-pressed")).toBe("true");

    fireEvent.click(lightBtn);
    expect(lightBtn.getAttribute("aria-pressed")).toBe("true");
    expect(oceanBtn.getAttribute("aria-pressed")).toBe("false");
    expect(satBtn.getAttribute("aria-pressed")).toBe("false");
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

    // Hydrating a map-clicked well from search/index.json must preserve tile-supplied status and liftMethod.
    const hydrated = hydrateWellSelection(
      {
        kind: "well",
        source: "brazil",
        id: "7-BUZ-1-RJS",
        name: "7-BUZ-1-RJS",
        status: "Produzindo",
        liftMethod: "Gás Lift Contínuo",
      },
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
    );
    expect(hydrated.status).toBe("Produzindo");
    expect(hydrated.liftMethod).toBe("Gás Lift Contínuo");
    expect(hydrated.firstYear).toBe(2024);
    expect(hydrated.lastYear).toBe(2026);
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

describe("DashboardPane, KpiStrip, and UtilizationChart", () => {
  it("shows ADR 0013 methodology_note only on single-source views and formats footer/ARIA", () => {
    const italySource: SourceMeta = {
      ...makeSource({
        id: "italy",
        country: "Italy",
        country_code: "IT",
        publisher: "MASE / UNMIG",
      }),
      docs_url: "",
      methodology_note: "Liquids converted from UNMIG mass (kg) using 7.33 bbl/t crude.",
    };
    const gomSource: SourceMeta = {
      ...makeSource({
        id: "us-gom",
        country: "United States",
        country_code: "US",
        publisher: "BSEE",
      }),
      methodology_note: "GoM note",
    };
    const meta: SiteMeta = { ...TEST_META, sources: [italySource, gomSource] };

    const { rerender } = render(
      <DashboardPane
        meta={meta}
        activeSource={null}
        selection={{ kind: "overview" }}
        series={[]}
        countryMonthly={{
          italy: [{ p: "2026-01-01", oil_prod: 1000, gas_prod: 200 }],
          "us-gom": [{ p: "2026-01-01", oil_prod: 5000, gas_prod: 300 }],
        }}
        loadingSeries={false}
        seriesError={null}
        wellPartitionsQueried={null}
        wellNoSeriesReason={null}
        activeProducts={["oil_prod"]}
        onToggleProduct={vi.fn()}
        unitSystem="oilfield_e3m3"
        fieldsSummary={[]}
        facilitiesSummary={[]}
        basinMonthly={{}}
        onSelectEntity={vi.fn()}
      />,
    );

    // Never show methodology_note on All Sources overview.
    expect(screen.queryByText(/Liquids converted from UNMIG mass/)).toBeNull();
    expect(screen.queryByText(/GoM note/)).toBeNull();
    // Empty docs_url renders <span> instead of href="#".
    expect(document.querySelector('a[href="#"]')).toBeNull();
    expect(screen.getByText("MASE / UNMIG").tagName).toBe("SPAN");

    // External target=_blank links use rel="noopener noreferrer".
    const blankLinks = Array.from(document.querySelectorAll('a[target="_blank"]'));
    expect(blankLinks.length).toBeGreaterThan(0);
    expect(blankLinks.every((el) => el.getAttribute("rel") === "noopener noreferrer")).toBe(true);

    // Single-source selection renders methodology_note, formatted country, and aria-pressed toggles.
    rerender(
      <DashboardPane
        meta={meta}
        activeSource="us-gom"
        selection={{ kind: "well", source: "us-gom", id: "W-1" }}
        series={[]}
        countryMonthly={{}}
        loadingSeries={false}
        seriesError={null}
        wellPartitionsQueried={null}
        wellNoSeriesReason="field_level_source"
        activeProducts={["oil_prod"]}
        onToggleProduct={vi.fn()}
        unitSystem="oilfield_e3m3"
        fieldsSummary={[]}
        facilitiesSummary={[]}
        basinMonthly={{}}
        onSelectEntity={vi.fn()}
      />,
    );

    expect(screen.getByText(/GoM note/)).toBeTruthy();
    expect(screen.getByText(/US \(GoM\) \(BSEE\) reports monthly production/)).toBeTruthy();

    // Switch to italy single-source overview with series data to check toggles & title.
    rerender(
      <DashboardPane
        meta={meta}
        activeSource="italy"
        selection={{ kind: "overview" }}
        series={[{ p: "2026-01-01", oil_prod: 1000, gas_prod: 200 }]}
        countryMonthly={{}}
        loadingSeries={false}
        seriesError={null}
        wellPartitionsQueried={null}
        wellNoSeriesReason={null}
        activeProducts={["oil_prod", "gor"]}
        onToggleProduct={vi.fn()}
        unitSystem="oilfield_e3m3"
        fieldsSummary={[]}
        facilitiesSummary={[]}
        basinMonthly={{}}
        onSelectEntity={vi.fn()}
      />,
    );

    expect(screen.getByText(/Liquids converted from UNMIG mass/)).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Italy (MASE / UNMIG)" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Oil" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("button", { name: "Gas" }).getAttribute("aria-pressed")).toBe("false");
    expect(screen.getByRole("button", { name: "GOR" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("renders KpiStrip values for allSourcesOverview, field, and facility selections", () => {
    const { rerender } = render(
      <KpiStrip
        selection={{ kind: "overview" }}
        selectedField={null}
        selectedFacility={null}
        firstRow={null}
        latestRow={null}
        seriesLength={0}
        unitSystem="oilfield_e3m3"
        allSourcesOverview={{
          latestOilBpd: 2_500_000,
          latestGasE3m3d: 50_000,
          firstPeriod: "1941-01-01",
          lastPeriod: "2026-02-01",
          sourceCount: 11,
        }}
      />,
    );
    expect(screen.getByText("2.5M")).toBeTruthy();
    expect(screen.getByText("1941–2026")).toBeTruthy();
    expect(screen.getByText("11")).toBeTruthy();

    rerender(
      <KpiStrip
        selection={{ kind: "field", source: "brazil", id: "BUZIOS" }}
        selectedField={{
          source: "brazil",
          field_id: "BUZIOS",
          field_name: "Búzios",
          basin: "Santos",
          region: "RJ",
          environment: "offshore",
          operator: "Petrobras",
          status: "Active",
          water_depth_m: 1900,
          area_km2: 416.5,
          first_year: 2018,
          last_year: 2026,
          latest_period: "2026-02-01",
          cum_oil_mmbbl: 1234.5,
          latest_oil_bpd: 700_000,
          latest_gas_e3m3d: 25_000,
          lon: -42.5,
          lat: -24.6,
        }}
        selectedFacility={null}
        firstRow={{ p: "2018-04-01", oil_prod: 20_000 }}
        latestRow={{ p: "2026-02-01", oil_prod: 700_000, gas_prod: 25_000 }}
        seriesLength={95}
        unitSystem="oilfield_e3m3"
      />,
    );
    expect(screen.getByText("1234.5 MMbbl")).toBeTruthy();

    rerender(
      <KpiStrip
        selection={{ kind: "facility", source: "brazil", id: "P-78" }}
        selectedField={null}
        selectedFacility={{
          source: "brazil",
          facility_id: "P-78",
          facility_name: "P-78",
          facility_type: "FPSO",
          fields: "BÚZIOS",
          basin: "Santos",
          operator: "Petrobras",
          status: "Active",
          start_year: 2025,
          water_depth_m: 1950,
          oil_capacity_bpd: 180_000,
          gas_capacity_e3m3d: 7200,
          first_year: 2025,
          last_year: 2026,
          latest_period: "2026-02-01",
          latest_oil_bpd: 150_000,
          latest_gas_e3m3d: 5000,
          oil_utilization: 0.833,
          gas_utilization: 0.694,
          lon: -42.5,
          lat: -24.6,
        }}
        firstRow={{ p: "2025-10-01", oil_prod: 80_000 }}
        latestRow={{ p: "2026-02-01", oil_prod: 150_000 }}
        seriesLength={5}
        unitSystem="oilfield_e3m3"
      />,
    );
    expect(screen.getByText("83.3%")).toBeTruthy();
    expect(screen.getByText("1950 m")).toBeTruthy();
    expect(screen.getByText("Start 2025")).toBeTruthy();
  });

  it("initializes, updates, and disposes UtilizationChart", () => {
    const { unmount } = render(
      <UtilizationChart
        rows={[
          { p: "2026-01-01", oil_util: 0.5 },
          { p: "2026-02-01", oil_util: 0.925 },
        ]}
      />,
    );
    expect(mockChartSetOption).toHaveBeenCalledOnce();
    const [opt] = mockChartSetOption.mock.calls[0] as [{ series: { data: number[]; markLine: { data: { yAxis: number }[] } }[] }];
    expect(opt.series[0].data).toEqual([50, 92.5]);
    expect(opt.series[0].markLine.data).toEqual([{ yAxis: 100 }]);
    unmount();
    expect(mockChartDispose).toHaveBeenCalledOnce();
  });

  it("toggles products based on displayed fallback rather than stale activeProducts", () => {
    let active: import("../types/data").ChartSeriesKey[] = ["water_inj"];
    const onToggle = vi.fn(
      (
        col: import("../types/data").ChartSeriesKey,
        displayed?: readonly import("../types/data").ChartSeriesKey[],
      ) => {
        active = toggleProductSelection(displayed && displayed.length > 0 ? displayed : active, col, false);
      },
    );
    render(
      <DashboardPane
        meta={TEST_META}
        activeSource="brazil"
        selection={{ kind: "overview" }}
        unitSystem="oilfield_e3m3"
        activeProducts={active}
        onToggleProduct={onToggle}
        onSelectEntity={vi.fn()}
        countryMonthly={{
          brazil: [{ p: "2026-01-01", oil_prod: 100_000, gas_prod: 5_000, water_prod: 20_000 }],
        }}
        basinMonthly={{}}
        fieldsSummary={[]}
        facilitiesSummary={[]}
        series={[{ p: "2026-01-01", oil_prod: 100_000, gas_prod: 5_000, water_prod: 20_000 }]}
        loadingSeries={false}
        seriesError={null}
        wellNoSeriesReason={null}
        wellPartitionsQueried={null}
      />,
    );

    // Fallback displays Oil and Gas as pressed while activeProducts only held unavailable water_inj.
    const oilBtn = screen.getByRole("button", { name: "Oil" });
    const gasBtn = screen.getByRole("button", { name: "Gas" });
    expect(oilBtn.getAttribute("aria-pressed")).toBe("true");
    expect(gasBtn.getAttribute("aria-pressed")).toBe("true");

    // Clicking Oil must turn Oil off and keep Gas on (not hide Gas).
    fireEvent.click(oilBtn);
    expect(onToggle).toHaveBeenCalledWith("oil_prod", ["oil_prod", "gas_prod"]);
    expect(active).toEqual(["gas_prod"]);
  });

  it("exposes accessible labels on charts, leaderboard rows, loading/error states, and converts metric units", () => {
    // 1. TimeSeriesChart & UtilizationChart expose role="img" + aria-label.
    const { rerender } = render(
      <DashboardPane
        meta={TEST_META}
        activeSource="brazil"
        selection={{ kind: "overview" }}
        unitSystem="metric_m3"
        activeProducts={["oil_prod"]}
        onToggleProduct={vi.fn()}
        onSelectEntity={vi.fn()}
        countryMonthly={{ brazil: [{ p: "2026-01-01", oil_prod: 100_000 }] }}
        basinMonthly={{}}
        fieldsSummary={[
          {
            source: "brazil",
            field_id: "BUZIOS",
            field_name: "BÚZIOS",
            basin: "Santos",
            region: "Rio de Janeiro",
            environment: "offshore",
            operator: "Petrobras",
            status: "Produzindo",
            water_depth_m: 1900,
            area_km2: 200,
            first_year: 2018,
            last_year: 2026,
            latest_period: "2026-01-01",
            cum_oil_mmbbl: 100.0,
            latest_oil_bpd: 700_000,
            latest_gas_e3m3d: 25_000,
            lon: -42.5,
            lat: -24.6,
          },
        ]}
        facilitiesSummary={[]}
        series={[{ p: "2026-01-01", oil_prod: 100_000 }]}
        loadingSeries={false}
        seriesError={null}
        wellNoSeriesReason={null}
        wellPartitionsQueried={null}
      />,
    );
    expect(screen.getByRole("img", { name: /Monthly production time-series chart/i })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Inspect field BÚZIOS" })).toBeTruthy();
    expect(screen.getByText("Cum. Oil (Mm³)")).toBeTruthy();
    expect(screen.getByText("15.9M")).toBeTruthy();

    // 2. Loading and error states use role="status" and role="alert".
    rerender(
      <DashboardPane
        meta={TEST_META}
        activeSource="brazil"
        selection={{ kind: "overview" }}
        unitSystem="metric_m3"
        activeProducts={["oil_prod"]}
        onToggleProduct={vi.fn()}
        onSelectEntity={vi.fn()}
        countryMonthly={{}}
        basinMonthly={{}}
        fieldsSummary={[]}
        facilitiesSummary={[]}
        series={[]}
        loadingSeries={true}
        seriesError={null}
        wellNoSeriesReason={null}
        wellPartitionsQueried={null}
      />,
    );
    expect(screen.getByRole("status").textContent).toContain("Loading monthly series");

    rerender(
      <DashboardPane
        meta={TEST_META}
        activeSource="brazil"
        selection={{ kind: "overview" }}
        unitSystem="metric_m3"
        activeProducts={["oil_prod"]}
        onToggleProduct={vi.fn()}
        onSelectEntity={vi.fn()}
        countryMonthly={{}}
        basinMonthly={{}}
        fieldsSummary={[]}
        facilitiesSummary={[]}
        series={[]}
        loadingSeries={false}
        seriesError="Network timeout"
        wellNoSeriesReason={null}
        wellPartitionsQueried={null}
      />,
    );
    expect(screen.getByRole("alert").textContent).toContain("Network timeout");

    // 3. KpiStrip field cumulative oil respects metric_m3, and MapPane legend converts stops.
    const { container: mapContainer } = render(
      <MapPane
        meta={TEST_META}
        activeSource={null}
        selection={{ kind: "overview" }}
        unitSystem="metric_m3"
        fieldsSummary={[]}
        facilitiesSummary={[]}
        onSelectEntity={vi.fn()}
      />,
    );
    expect(mapContainer.textContent).toContain("40k+ m³/d");
    expect(mapContainer.textContent).not.toContain("250k+ bbl/d");
  });

  it("keeps other countries visible and applies subtle dimming when a single source is focused", async () => {
    render(
      <MapPane
        meta={TEST_META}
        activeSource="norway"
        selection={{ kind: "overview" }}
        unitSystem="oilfield_e3m3"
        fieldsSummary={[]}
        facilitiesSummary={[]}
        onSelectEntity={vi.fn()}
      />,
    );

    const onStyleLoad = mapHandlers.get("style.load");
    expect(onStyleLoad).toBeDefined();
    onStyleLoad?.({});

    await waitFor(() => {
      expect(mockSetPaintProperty).toHaveBeenCalledWith(
        "fields-fill",
        "fill-opacity",
        ["case", ["==", ["get", "source"], "norway"], 0.48, 0.16],
      );
    });

    // Data layers must never be filtered by activeSource so neighboring countries stay clickable.
    const filteredLayerIds = mockSetFilter.mock.calls.map(([id]) => id);
    expect(filteredLayerIds).not.toContain("fields-fill");
    expect(filteredLayerIds).not.toContain("fields-outline");
    expect(filteredLayerIds).not.toContain("fields-label");
    expect(filteredLayerIds).not.toContain("facilities-symbol");
    expect(filteredLayerIds).not.toContain("wells-circle");
  });
});
