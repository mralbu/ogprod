import { describe, expect, it } from "vitest";
import {
  buildFallbackLayers,
  buildLocalGeoJsonLayers,
  buildOceanTerrainLayers,
  buildSatelliteLayer,
  buildSelectionFilter,
  buildSourceFocusPaint,
  buildVectorLayers,
  computeOverviewBounds,
  createDiamondSdfImage,
  DIMMED_SOURCE_OPACITY_FACTOR,
  FACILITY_ICON_ID,
  FALLBACK_BASEMAP,
  findOceanInsertBeforeId,
  findSatelliteInsertBeforeId,
  getOverlayContrastForBasemap,
  getOverviewView,
  INITIAL_MAP_ZOOM,
  isLayerZoomHidden,
  MAP_LAYER_MIN_ZOOM,
  MOBILE_OVERVIEW_ZOOM,
  OCEAN_DEM_SOURCE_ID,
  OCEAN_HILLSHADE_LAYER_ID,
  OCEAN_RELIEF_LAYER_ID,
  PRIMARY_BASEMAP,
  SATELLITE_LAYER_ID,
  SATELLITE_SOURCE_ID,
  SATELLITE_SOURCE_SPEC,
  shouldTriggerBasemapFallback,
} from "../lib/mapStyle";

describe("mapStyle layer zoom thresholds and specs", () => {
  it("applies progressive minzooms across fields, labels, facilities, and wells", () => {
    expect(MAP_LAYER_MIN_ZOOM.fields).toBe(0);
    expect(MAP_LAYER_MIN_ZOOM.fieldLabels).toBe(6);
    expect(MAP_LAYER_MIN_ZOOM.facilities).toBe(7);
    expect(MAP_LAYER_MIN_ZOOM.wells).toBe(8);

    const byId = new Map(buildVectorLayers().map((layer) => [layer.id, layer]));
    expect(byId.get("fields-fill")?.minzoom).toBeUndefined();
    expect(byId.get("facilities-symbol")?.minzoom).toBe(MAP_LAYER_MIN_ZOOM.facilities);
    expect(byId.get("fields-label")?.minzoom).toBe(MAP_LAYER_MIN_ZOOM.fieldLabels);
    expect(byId.get("wells-circle")?.minzoom).toBe(MAP_LAYER_MIN_ZOOM.wells);

    const fallbackById = new Map(buildFallbackLayers().map((layer) => [layer.id, layer]));
    expect(fallbackById.get("facilities-symbol")?.minzoom).toBe(MAP_LAYER_MIN_ZOOM.facilities);
  });

  it("renders facilities as an overlapping SDF diamond symbol and uses basemap label fonts", () => {
    const byId = new Map(buildVectorLayers().map((layer) => [layer.id, layer]));
    const fac = byId.get("facilities-symbol");
    expect(fac?.type).toBe("symbol");
    if (fac?.type === "symbol") {
      expect(fac.layout?.["icon-image"]).toBe(FACILITY_ICON_ID);
      expect(fac.layout?.["icon-allow-overlap"]).toBe(true);
      expect(fac.layout?.["icon-ignore-placement"]).toBe(true);
    }

    const labels = byId.get("fields-label");
    expect(labels?.type).toBe("symbol");
    if (labels?.type === "symbol") {
      expect(labels["source-layer"]).toBe("field_centroids");
      expect(labels.layout?.["text-font"]).toEqual(PRIMARY_BASEMAP.labelFont);
    }

    const versaLabels = new Map(
      buildVectorLayers(FALLBACK_BASEMAP.labelFont).map((layer) => [layer.id, layer]),
    ).get("fields-label");
    expect(versaLabels?.type).toBe("symbol");
    if (versaLabels?.type === "symbol") {
      expect(versaLabels.layout?.["text-font"]).toEqual(FALLBACK_BASEMAP.labelFont);
    }
  });

  it("tracks zoom-hidden state cleanly at each layer threshold", () => {
    expect(isLayerZoomHidden("facilities", 6.99)).toBe(true);
    expect(isLayerZoomHidden("facilities", 7)).toBe(false);
    expect(isLayerZoomHidden("wells", 7.99)).toBe(true);
    expect(isLayerZoomHidden("wells", 8)).toBe(false);
  });
});

describe("basemap fallback and mobile overview framing", () => {
  it("triggers fallback only for primary basemap failures, never aborts or ogprod sources", () => {
    expect(shouldTriggerBasemapFallback({ sourceId: "openmaptiles" }, true)).toBe(true);
    expect(shouldTriggerBasemapFallback({ sourceId: "ne2_shaded" }, true)).toBe(true);
    expect(shouldTriggerBasemapFallback({ error: { message: "Failed to fetch" } }, false)).toBe(
      true,
    );
    expect(
      shouldTriggerBasemapFallback(
        { error: { message: "HTTP 503 https://tiles.openfreemap.org/planet" } },
        true,
      ),
    ).toBe(true);

    expect(
      shouldTriggerBasemapFallback({ sourceId: "openmaptiles", error: { name: "AbortError" } }, true),
    ).toBe(false);
    expect(
      shouldTriggerBasemapFallback(
        { sourceId: "openmaptiles", error: { message: "The user aborted a request." } },
        true,
      ),
    ).toBe(false);
    expect(shouldTriggerBasemapFallback({ sourceId: "ogprod" }, true)).toBe(false);
    expect(shouldTriggerBasemapFallback({ sourceId: "fields-fallback" }, true)).toBe(false);
    expect(shouldTriggerBasemapFallback({ error: { message: "Unrelated error" } }, true)).toBe(
      false,
    );
  });

  it("zooms out overview framing on narrow mobile screens while preserving desktop default", () => {
    expect(getOverviewView(390)).toEqual({ center: [-30, 18], zoom: MOBILE_OVERVIEW_ZOOM });
    expect(getOverviewView(800)).toEqual({ center: [-30, 14], zoom: INITIAL_MAP_ZOOM });
    expect(getOverviewView(0)).toEqual({ center: [-30, 14], zoom: INITIAL_MAP_ZOOM });
  });

  it("derives union overview bounds from valid source bboxes and falls back when global or empty", () => {
    expect(computeOverviewBounds([])).toBeNull();
    expect(computeOverviewBounds([{ bbox: null }])).toBeNull();
    expect(
      computeOverviewBounds([
        { bbox: [-48, -28, -34, 4] },
        { bbox: [1, 56, 25, 72] },
        { bbox: null },
      ]),
    ).toEqual([
      [-48, -28],
      [25, 72],
    ]);
    // Span > 300 deg longitude falls back to full-world overview view.
    expect(
      computeOverviewBounds([
        { bbox: [-165, 58, -140, 71] },
        { bbox: [140, -35, 155, -10] },
      ]),
    ).toBeNull();
  });
});

describe("createDiamondSdfImage", () => {
  it("produces a symmetric MapLibre SDF with inside=255, boundary~191, and padded transparent corners", () => {
    const size = 48;
    const halfDiag = 14;
    const img = createDiamondSdfImage(size, halfDiag);
    expect(img.width).toBe(size);
    expect(img.height).toBe(size);
    expect(img.data).toHaveLength(size * size * 4);

    const alphaAt = (x: number, y: number) => img.data[(y * size + x) * 4 + 3];

    // Center is deep inside; outer corners are well outside the 8px SDF falloff.
    expect(alphaAt(size / 2, size / 2)).toBe(255);
    expect(alphaAt(0, 0)).toBe(0);
    expect(alphaAt(size - 1, size - 1)).toBe(0);

    // Right-tip boundary (ax=13.5, ay=0.5 => ax+ay=14) hits MapLibre's 0.75 edge (191),
    // with strictly higher alpha inside and lower alpha outside.
    expect(alphaAt(size / 2 + halfDiag - 2, size / 2)).toBeGreaterThan(191);
    expect(alphaAt(size / 2 + halfDiag - 1, size / 2)).toBe(191);
    expect(alphaAt(size / 2 + halfDiag, size / 2)).toBeLessThan(191);

    // 4-fold symmetry across axes and transpose.
    for (let y = 0; y < size; y++) {
      for (let x = 0; x < size; x++) {
        const a = alphaAt(x, y);
        expect(alphaAt(size - 1 - x, y)).toBe(a);
        expect(alphaAt(x, size - 1 - y)).toBe(a);
        expect(alphaAt(y, x)).toBe(a);
      }
    }
  });
});

describe("buildSelectionFilter", () => {
  it("matches only the selected entity kind and respects activeSource", () => {
    const facSel = { kind: "facility" as const, source: "brazil", id: "FPSO-1" };
    expect(buildSelectionFilter("facility", facSel, null)).toEqual([
      "all",
      ["==", ["get", "source"], "brazil"],
      ["==", ["get", "facility_id"], "FPSO-1"],
    ]);
    expect(buildSelectionFilter("field", facSel, null)).toEqual([
      "==",
      ["get", "source"],
      "__none__",
    ]);
    expect(buildSelectionFilter("facility", facSel, "norway")).toEqual([
      "==",
      ["get", "source"],
      "__none__",
    ]);
  });
});

describe("ocean terrain basemap layers", () => {
  it("builds color-relief and hillshade layers backed by the Seascape DEM source", () => {
    const layers = buildOceanTerrainLayers();
    expect(layers.map((l) => l.id)).toEqual([OCEAN_RELIEF_LAYER_ID, OCEAN_HILLSHADE_LAYER_ID]);
    expect(layers[0]?.type).toBe("color-relief");
    expect(layers[1]?.type).toBe("hillshade");
    for (const layer of layers) {
      if ("source" in layer) {
        expect(layer.source).toBe(OCEAN_DEM_SOURCE_ID);
      }
    }
  });

  it("inserts ocean bathymetry immediately after water fill on Positron and VersaTiles", () => {
    expect(
      findOceanInsertBeforeId([{ id: "background" }, { id: "water" }, { id: "waterway" }]),
    ).toBe("waterway");
    expect(
      findOceanInsertBeforeId([{ id: "water-ocean" }, { id: "water-river" }]),
    ).toBe("water-river");
    expect(
      findOceanInsertBeforeId([{ id: "custom" }, { id: "fields-fill" }]),
    ).toBe("fields-fill");
    expect(findOceanInsertBeforeId([])).toBeUndefined();
  });

  it("ignores seascape-dem errors for basemap fallback and boosts contrast in ocean mode", () => {
    expect(shouldTriggerBasemapFallback({ sourceId: OCEAN_DEM_SOURCE_ID }, true)).toBe(false);
    const light = getOverlayContrastForBasemap("light");
    const ocean = getOverlayContrastForBasemap("ocean");
    expect(ocean.fieldFillOpacity).toBeGreaterThan(light.fieldFillOpacity);
    expect(ocean.facilityHaloWidth).toBeGreaterThan(light.facilityHaloWidth);
    expect(ocean.wellStrokeWidth).toBeGreaterThan(light.wellStrokeWidth);
  });
});

describe("satellite basemap layer", () => {
  it("builds a raster layer backed by Esri World Imagery with attribution", () => {
    const layer = buildSatelliteLayer();
    expect(layer.id).toBe(SATELLITE_LAYER_ID);
    expect(layer.type).toBe("raster");
    if ("source" in layer) {
      expect(layer.source).toBe(SATELLITE_SOURCE_ID);
    }
    expect(SATELLITE_SOURCE_SPEC.tiles?.[0]).toContain("arcgisonline.com");
    expect(SATELLITE_SOURCE_SPEC.attribution).toContain("Esri");
  });

  it("inserts satellite imagery beneath basemap borders and labels while skipping ogprod layers", () => {
    expect(
      findSatelliteInsertBeforeId([
        { id: "background", type: "background" },
        { id: "water", type: "fill" },
        { id: "boundary_country", type: "line" },
        { id: "place_city", type: "symbol" },
      ]),
    ).toBe("boundary_country");
    expect(
      findSatelliteInsertBeforeId([
        { id: "background", type: "background" },
        { id: "place_city", type: "symbol" },
      ]),
    ).toBe("place_city");
    expect(
      findSatelliteInsertBeforeId([
        { id: "background", type: "background" },
        { id: "fields-fill", type: "fill" },
        { id: "fields-label", type: "symbol" },
      ]),
    ).toBe("fields-fill");
    expect(findSatelliteInsertBeforeId([])).toBeUndefined();
  });

  it("ignores esri-world-imagery errors for basemap fallback and adapts overlay contrast", () => {
    expect(shouldTriggerBasemapFallback({ sourceId: SATELLITE_SOURCE_ID }, true)).toBe(false);
    const light = getOverlayContrastForBasemap("light");
    const sat = getOverlayContrastForBasemap("satellite");
    expect(sat.fieldFillOpacity).toBeGreaterThan(light.fieldFillOpacity);
    expect(sat.facilityHaloWidth).toBeGreaterThan(light.facilityHaloWidth);
    expect(sat.wellStrokeWidth).toBeGreaterThan(light.wellStrokeWidth);
    expect(sat.fieldOutlineColor).not.toBe(light.fieldOutlineColor);
    expect(sat.fieldSelectedColor).toBe("#ffffff");
    expect(sat.wellSelectedColor).toBe("#ffffff");
  });
});

describe("buildSourceFocusPaint", () => {
  it("uses full uniform opacity when no single source is focused", () => {
    const light = buildSourceFocusPaint(null, "light");
    const ocean = buildSourceFocusPaint(null, "ocean");

    expect(light.fieldFillOpacity).toBe(0.48);
    expect(ocean.fieldFillOpacity).toBe(0.62);
    expect(light.fieldOutlineOpacity).toBe(0.85);
    expect(light.fieldFallbackCircleOpacity).toBe(0.72);
    expect(light.fieldFallbackStrokeOpacity).toBe(1);
    expect(light.fieldLabelOpacity).toEqual([
      "interpolate",
      ["linear"],
      ["zoom"],
      MAP_LAYER_MIN_ZOOM.fieldLabels,
      0,
      MAP_LAYER_MIN_ZOOM.fieldLabels + 0.6,
      0.9,
    ]);
  });

  it("dims non-selected sources while keeping zoom interpolation at top level", () => {
    const light = buildSourceFocusPaint("norway", "light");
    const ocean = buildSourceFocusPaint("norway", "ocean");

    expect(light.fieldFillOpacity).toEqual([
      "case",
      ["==", ["get", "source"], "norway"],
      0.48,
      0.16,
    ]);
    expect(ocean.fieldFillOpacity).toEqual([
      "case",
      ["==", ["get", "source"], "norway"],
      0.62,
      0.2,
    ]);
    expect(light.fieldOutlineOpacity).toEqual([
      "case",
      ["==", ["get", "source"], "norway"],
      0.85,
      0.28,
    ]);

    for (const expr of [
      light.fieldLabelOpacity,
      light.facilityIconOpacity,
      light.wellCircleOpacity,
      light.wellStrokeOpacity,
    ]) {
      expect(Array.isArray(expr)).toBe(true);
      const arr = expr as unknown[];
      expect(arr.slice(0, 3)).toEqual(["interpolate", ["linear"], ["zoom"]]);
    }

    const wellArr = light.wellCircleOpacity as unknown[];
    expect(wellArr[6]).toEqual([
      "*",
      ["case", [">", ["coalesce", ["get", "latest_oil_bpd"], 0], 0], 0.9, 0.55],
      ["case", ["==", ["get", "source"], "norway"], 1, DIMMED_SOURCE_OPACITY_FACTOR],
    ]);
  });
});

describe("buildLocalGeoJsonLayers", () => {
  it("preserves all vector layer IDs and types while binding local GeoJSON sources", () => {
    const vectorLayers = buildVectorLayers();
    const localLayers = buildLocalGeoJsonLayers();
    expect(localLayers.map((l) => l.id)).toEqual(vectorLayers.map((l) => l.id));
    expect(localLayers.map((l) => l.type)).toEqual(vectorLayers.map((l) => l.type));
    for (const layer of localLayers) {
      expect("source-layer" in layer).toBe(false);
    }
    const fieldsFill = localLayers.find((l) => l.id === "fields-fill");
    const wellsCircle = localLayers.find((l) => l.id === "wells-circle");
    expect(fieldsFill && "source" in fieldsFill ? fieldsFill.source : null).toBe("local-fields");
    expect(wellsCircle && "source" in wellsCircle ? wellsCircle.source : null).toBe("local-wells");
  });
});
