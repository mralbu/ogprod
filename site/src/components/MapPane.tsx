import type { FeatureCollection } from "geojson";
import { Layers, Map as MapIcon, Satellite, Waves } from "lucide-react";
import * as maplibregl from "maplibre-gl";
import maplibreWorkerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?url";
import { Protocol } from "pmtiles";
import { useEffect, useRef, useState } from "react";
import { geoJsonUrl, pmtilesUrl } from "../lib/dataClient";
import {
  type BasemapMode,
  type BasemapSpec,
  buildFallbackLayers,
  buildLocalGeoJsonLayers,
  buildOceanTerrainLayers,
  buildSatelliteLayer,
  buildSelectionFilter,
  buildSourceFocusPaint,
  buildVectorLayers,
  computeOverviewBounds,
  createDiamondSdfImage,
  FACILITY_ICON_ID,
  FALLBACK_BASEMAP,
  findOceanInsertBeforeId,
  findSatelliteInsertBeforeId,
  getOverlayContrastForBasemap,
  getOverviewView,
  INITIAL_MAP_ZOOM,
  isLayerZoomHidden,
  LOCAL_GEOJSON_SOURCES,
  MAP_MAX_ZOOM,
  OCEAN_DEM_SOURCE_ID,
  OCEAN_DEM_SOURCE_SPEC,
  OCEAN_LAYER_IDS,
  PRIMARY_BASEMAP,
  SATELLITE_LAYER_ID,
  SATELLITE_SOURCE_ID,
  SATELLITE_SOURCE_SPEC,
  shouldTriggerBasemapFallback,
} from "../lib/mapStyle";
import { formatCountryName } from "../lib/sourceLabels";
import { convertRate, formatCompactNumber, formatPercent, unitLabelFor } from "../lib/units";
import type {
  EntitySelection,
  FacilitySummary,
  FieldSummary,
  SiteMeta,
  SourceFilter,
  UnitSystem,
} from "../types/data";

interface MapPaneProps {
  meta: SiteMeta;
  activeSource: SourceFilter;
  selection: EntitySelection;
  fieldsSummary: FieldSummary[];
  facilitiesSummary: FacilitySummary[];
  unitSystem?: UnitSystem;
  onSelectEntity: (selection: EntitySelection) => void;
}

let mapLibreConfigured = false;

function ensureMapLibreConfigured(): void {
  if (mapLibreConfigured) return;
  maplibregl.setWorkerUrl(maplibreWorkerUrl);
  const protocol = new Protocol();
  maplibregl.addProtocol("pmtiles", protocol.tile);
  mapLibreConfigured = true;
}

function absolutePmtilesUrl(): string {
  const rel = pmtilesUrl();
  if (rel.startsWith("http://") || rel.startsWith("https://")) {
    return rel;
  }
  return new URL(rel, window.location.origin).href;
}

function buildFallbackGeoJson(
  items: { lon: number | null; lat: number | null; [key: string]: unknown }[],
): FeatureCollection {
  return {
    type: "FeatureCollection",
    features: items
      .filter((i) => i.lon !== null && i.lat !== null)
      .map((item) => ({
        type: "Feature",
        geometry: { type: "Point", coordinates: [item.lon as number, item.lat as number] },
        properties: { ...item },
      })),
  };
}

export function MapPane({
  meta,
  activeSource,
  selection,
  fieldsSummary,
  facilitiesSummary,
  unitSystem = "oilfield_e3m3",
  onSelectEntity,
}: MapPaneProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const popupRef = useRef<maplibregl.Popup | null>(null);
  const onSelectRef = useRef(onSelectEntity);
  onSelectRef.current = onSelectEntity;
  const sourcesRef = useRef(meta.sources);
  sourcesRef.current = meta.sources;
  const unitSystemRef = useRef<UnitSystem>(unitSystem);
  unitSystemRef.current = unitSystem;

  const [showFields, setShowFields] = useState(true);
  const [showFacilities, setShowFacilities] = useState(true);
  const [showWells, setShowWells] = useState(true);
  const [basemapMode, setBasemapMode] = useState<BasemapMode>("light");
  const [mapReady, setMapReady] = useState(false);
  const [styleRevision, setStyleRevision] = useState(0);
  const [currentZoom, setCurrentZoom] = useState(INITIAL_MAP_ZOOM);

  useEffect(() => {
    if (!containerRef.current) return;
    ensureMapLibreConfigured();

    const initialWidth = containerRef.current.clientWidth;
    const overview = getOverviewView(initialWidth);
    let activeBasemap: BasemapSpec = PRIMARY_BASEMAP;
    let styleLoaded = false;
    let fallbackTriggered = false;

    const map = new maplibregl.Map({
      container: containerRef.current,
      style: activeBasemap.styleUrl,
      center: overview.center,
      zoom: overview.zoom,
      minZoom: 0.6,
      maxZoom: MAP_MAX_ZOOM,
      attributionControl: false,
    });
    map.addControl(
      new maplibregl.AttributionControl({ compact: initialWidth < 900 }),
      "bottom-right",
    );
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
    mapRef.current = map;
    popupRef.current = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 10 });

    const syncZoomBand = () => {
      const z = map.getZoom();
      setCurrentZoom((prev) =>
        isLayerZoomHidden("facilities", prev) === isLayerZoomHidden("facilities", z) &&
        isLayerZoomHidden("wells", prev) === isLayerZoomHidden("wells", z)
          ? prev
          : z,
      );
    };
    map.on("zoom", syncZoomBand);

    const attachDataLayers = () => {
      map.setProjection({ type: "mercator" });
      if (!map.hasImage(FACILITY_ICON_ID)) {
        map.addImage(FACILITY_ICON_ID, createDiamondSdfImage(), { pixelRatio: 2, sdf: true });
      }

      if (meta.has_tiles) {
        if (!map.getSource("ogprod")) {
          map.addSource("ogprod", {
            type: "vector",
            url: `pmtiles://${absolutePmtilesUrl()}`,
          });
        }
        for (const layer of buildVectorLayers(activeBasemap.labelFont)) {
          if (!map.getLayer(layer.id)) {
            map.addLayer(layer);
          }
        }
      } else if (meta.local) {
        if (!map.getSource(LOCAL_GEOJSON_SOURCES.fields)) {
          map.addSource(LOCAL_GEOJSON_SOURCES.fields, {
            type: "geojson",
            data: geoJsonUrl("fields.geojson"),
          });
        }
        if (!map.getSource(LOCAL_GEOJSON_SOURCES.field_centroids)) {
          map.addSource(LOCAL_GEOJSON_SOURCES.field_centroids, {
            type: "geojson",
            data: buildFallbackGeoJson(
              fieldsSummary as unknown as { lon: number | null; lat: number | null }[],
            ),
          });
        }
        if (!map.getSource(LOCAL_GEOJSON_SOURCES.facilities)) {
          map.addSource(LOCAL_GEOJSON_SOURCES.facilities, {
            type: "geojson",
            data: buildFallbackGeoJson(
              facilitiesSummary as unknown as { lon: number | null; lat: number | null }[],
            ),
          });
        }
        if (!map.getSource(LOCAL_GEOJSON_SOURCES.wells)) {
          map.addSource(LOCAL_GEOJSON_SOURCES.wells, {
            type: "geojson",
            data: geoJsonUrl("wells.geojson"),
          });
        }
        for (const layer of buildLocalGeoJsonLayers(activeBasemap.labelFont)) {
          if (!map.getLayer(layer.id)) {
            map.addLayer(layer);
          }
        }
      } else {
        if (!map.getSource("fields-fallback")) {
          map.addSource("fields-fallback", {
            type: "geojson",
            data: buildFallbackGeoJson(
              fieldsSummary as unknown as { lon: number | null; lat: number | null }[],
            ),
          });
        }
        if (!map.getSource("facilities-fallback")) {
          map.addSource("facilities-fallback", {
            type: "geojson",
            data: buildFallbackGeoJson(
              facilitiesSummary as unknown as { lon: number | null; lat: number | null }[],
            ),
          });
        }
        for (const layer of buildFallbackLayers()) {
          if (!map.getLayer(layer.id)) {
            map.addLayer(layer);
          }
        }
      }

      styleLoaded = true;
      setCurrentZoom(map.getZoom());
      setMapReady(true);
      setStyleRevision((v) => v + 1);
    };

    map.on("style.load", attachDataLayers);

    map.on("error", (ev) => {
      if (fallbackTriggered) return;
      const errEvent = ev as { sourceId?: string; error?: { name?: string; message?: string } };
      if (!shouldTriggerBasemapFallback(errEvent, styleLoaded)) return;
      fallbackTriggered = true;
      activeBasemap = FALLBACK_BASEMAP;
      styleLoaded = false;
      map.setStyle(FALLBACK_BASEMAP.styleUrl);
    });

    const getInteractiveLayers = () =>
      ["facilities-symbol", "wells-circle", "fields-fill"].filter((id) =>
        Boolean(map.getLayer(id)),
      );

    const buildPopupDom = (
      title: string,
      subtitle: string,
      metric?: string,
    ): HTMLDivElement => {
      const root = document.createElement("div");
      const heading = document.createElement("div");
      heading.className = "font-semibold text-slate-900";
      heading.textContent = title;
      root.appendChild(heading);

      const sub = document.createElement("div");
      sub.className = "text-[11px] text-slate-500";
      sub.textContent = subtitle;
      root.appendChild(sub);

      if (metric) {
        const line = document.createElement("div");
        line.className = "font-tabular mt-1 text-[11px]";
        line.textContent = metric;
        root.appendChild(line);
      }
      return root;
    };

    map.on("mousemove", (e) => {
      const interactiveLayers = getInteractiveLayers();
      if (!interactiveLayers.length) return;
      const feats = map.queryRenderedFeatures(e.point, { layers: interactiveLayers });
      if (!feats.length) {
        map.getCanvas().style.cursor = "";
        popupRef.current?.remove();
        return;
      }
      map.getCanvas().style.cursor = "pointer";
      const top = feats[0];
      const props = top.properties ?? {};
      const layerId = top.layer.id;
      const country = formatCountryName(String(props.source ?? ""), sourcesRef.current);
      const oilUnit = unitLabelFor("oil_prod", unitSystemRef.current);
      const fmtOil = (bpd: number) =>
        `${formatCompactNumber(convertRate(bpd, "oil_prod", unitSystemRef.current))} ${oilUnit}`;
      let node: HTMLDivElement;
      if (layerId === "wells-circle") {
        const title = String(props.well_name ?? props.well_id ?? "");
        const subtitle = `Well · ${country}${props.field_name ? ` · ${String(props.field_name)}` : ""}`;
        const metric =
          props.latest_oil_bpd != null && Number.isFinite(Number(props.latest_oil_bpd))
            ? `Latest Oil: ${fmtOil(Number(props.latest_oil_bpd))}`
            : undefined;
        node = buildPopupDom(title, subtitle, metric);
      } else if (layerId === "facilities-symbol") {
        const title = String(props.facility_name ?? props.facility_id ?? "");
        const subtitle = `${String(props.facility_type ?? "Facility")} · ${country}`;
        let metric: string | undefined;
        if (props.oil_capacity_bpd != null && Number.isFinite(Number(props.oil_capacity_bpd))) {
          const utilText =
            props.oil_utilization != null && Number.isFinite(Number(props.oil_utilization))
              ? ` · Util: ${formatPercent(Number(props.oil_utilization))}`
              : "";
          metric = `Cap: ${fmtOil(Number(props.oil_capacity_bpd))}${utilText}`;
        }
        node = buildPopupDom(title, subtitle, metric);
      } else {
        const area = props.basin ?? props.region;
        const title = String(props.field_name ?? props.field_id ?? "");
        const subtitle = `Field · ${country}${area ? ` · ${String(area)}` : ""}`;
        const metric =
          props.latest_oil_bpd != null && Number.isFinite(Number(props.latest_oil_bpd))
            ? `Latest Oil: ${fmtOil(Number(props.latest_oil_bpd))}`
            : undefined;
        node = buildPopupDom(title, subtitle, metric);
      }
      popupRef.current?.setLngLat(e.lngLat).setDOMContent(node).addTo(map);
    });

    const handleCanvasLeave = () => {
      map.getCanvas().style.cursor = "";
      popupRef.current?.remove();
    };
    map.getCanvas().addEventListener("mouseleave", handleCanvasLeave);

    map.on("click", (e) => {
      const interactiveLayers = getInteractiveLayers();
      if (!interactiveLayers.length) return;
      const feats = map.queryRenderedFeatures(e.point, { layers: interactiveLayers });
      if (!feats.length) return;
      const top = feats[0];
      const props = top.properties ?? {};
      const src = String(props.source ?? "");
      if (!src) return;
      const lng = e.lngLat.lng;
      const lat = e.lngLat.lat;

      if (top.layer.id === "wells-circle") {
        onSelectRef.current({
          kind: "well",
          source: src,
          id: String(props.well_id),
          name: String(props.well_name ?? props.well_id),
          fieldName: props.field_name ? String(props.field_name) : undefined,
          basin: props.basin ? String(props.basin) : undefined,
          status: props.status ? String(props.status) : undefined,
          liftMethod: props.lift_method ? String(props.lift_method) : undefined,
          firstYear: props.first_year ? Number(props.first_year) : undefined,
          lastYear: props.last_year ? Number(props.last_year) : undefined,
          lon: lng,
          lat,
        });
      } else if (top.layer.id === "facilities-symbol") {
        onSelectRef.current({
          kind: "facility",
          source: src,
          id: String(props.facility_id),
          name: String(props.facility_name ?? props.facility_id),
          lon: lng,
          lat,
        });
      } else {
        onSelectRef.current({
          kind: "field",
          source: src,
          id: String(props.field_id),
          name: String(props.field_name ?? props.field_id),
          lon: lng,
          lat,
        });
      }
    });

    return () => {
      map.getCanvas().removeEventListener("mouseleave", handleCanvasLeave);
      popupRef.current?.remove();
      map.remove();
      mapRef.current = null;
      setMapReady(false);
    };
  }, [meta.has_tiles, meta.local, fieldsSummary, facilitiesSummary]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || styleRevision === 0) return;

    const toggles: [string, boolean][] = [
      ["fields-fill", showFields],
      ["fields-outline", showFields],
      ["fields-label", showFields],
      ["facilities-symbol", showFacilities],
      ["wells-circle", showWells],
    ];
    for (const [id, visible] of toggles) {
      if (!map.getLayer(id)) continue;
      map.setLayoutProperty(id, "visibility", visible ? "visible" : "none");
    }

    const selectionToggles: [string, "field" | "facility" | "well", boolean][] = [
      ["fields-selected", "field", showFields],
      ["facilities-selected", "facility", showFacilities],
      ["wells-selected", "well", showWells],
    ];
    for (const [id, kind, visible] of selectionToggles) {
      if (!map.getLayer(id)) continue;
      map.setLayoutProperty(id, "visibility", visible ? "visible" : "none");
      map.setFilter(id, buildSelectionFilter(kind, selection, activeSource));
    }
  }, [activeSource, showFields, showFacilities, showWells, selection, mapReady, styleRevision]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || styleRevision === 0) return;
    const focus = buildSourceFocusPaint(activeSource, basemapMode);

    const fieldsLayer = map.getLayer("fields-fill");
    if (fieldsLayer?.type === "fill") {
      map.setPaintProperty("fields-fill", "fill-opacity", focus.fieldFillOpacity);
    } else if (fieldsLayer?.type === "circle") {
      map.setPaintProperty("fields-fill", "circle-opacity", focus.fieldFallbackCircleOpacity);
      map.setPaintProperty("fields-fill", "circle-stroke-opacity", focus.fieldFallbackStrokeOpacity);
    }
    if (map.getLayer("fields-outline")) {
      map.setPaintProperty("fields-outline", "line-opacity", focus.fieldOutlineOpacity);
    }
    if (map.getLayer("fields-label")) {
      map.setPaintProperty("fields-label", "text-opacity", focus.fieldLabelOpacity);
    }
    if (map.getLayer("facilities-symbol")) {
      map.setPaintProperty("facilities-symbol", "icon-opacity", focus.facilityIconOpacity);
    }
    if (map.getLayer("wells-circle")) {
      map.setPaintProperty("wells-circle", "circle-opacity", focus.wellCircleOpacity);
      map.setPaintProperty("wells-circle", "circle-stroke-opacity", focus.wellStrokeOpacity);
    }
  }, [activeSource, basemapMode, mapReady, styleRevision]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || styleRevision === 0) return;

    if (basemapMode === "ocean") {
      if (!map.getSource(OCEAN_DEM_SOURCE_ID)) {
        map.addSource(OCEAN_DEM_SOURCE_ID, OCEAN_DEM_SOURCE_SPEC);
      }
      const beforeId = findOceanInsertBeforeId(map.getStyle()?.layers);
      for (const layer of buildOceanTerrainLayers()) {
        if (!map.getLayer(layer.id)) {
          map.addLayer(layer, beforeId);
        }
      }
    } else if (basemapMode === "satellite") {
      if (!map.getSource(SATELLITE_SOURCE_ID)) {
        map.addSource(SATELLITE_SOURCE_ID, SATELLITE_SOURCE_SPEC);
      }
      if (!map.getLayer(SATELLITE_LAYER_ID)) {
        const beforeId = findSatelliteInsertBeforeId(map.getStyle()?.layers);
        map.addLayer(buildSatelliteLayer(), beforeId);
      }
    }

    const oceanVisibility = basemapMode === "ocean" ? "visible" : "none";
    for (const id of OCEAN_LAYER_IDS) {
      if (map.getLayer(id)) {
        map.setLayoutProperty(id, "visibility", oceanVisibility);
      }
    }
    if (map.getLayer(SATELLITE_LAYER_ID)) {
      map.setLayoutProperty(
        SATELLITE_LAYER_ID,
        "visibility",
        basemapMode === "satellite" ? "visible" : "none",
      );
    }

    const contrast = getOverlayContrastForBasemap(basemapMode);
    if (map.getLayer("fields-outline")) {
      map.setPaintProperty("fields-outline", "line-color", contrast.fieldOutlineColor);
    }
    const fieldsSelected = map.getLayer("fields-selected");
    if (fieldsSelected?.type === "line") {
      map.setPaintProperty("fields-selected", "line-color", contrast.fieldSelectedColor);
    } else if (fieldsSelected?.type === "circle") {
      map.setPaintProperty("fields-selected", "circle-stroke-color", contrast.fieldSelectedColor);
    }
    if (map.getLayer("facilities-symbol")) {
      map.setPaintProperty("facilities-symbol", "icon-halo-width", contrast.facilityHaloWidth);
    }
    if (map.getLayer("wells-circle")) {
      map.setPaintProperty("wells-circle", "circle-stroke-width", contrast.wellStrokeWidth);
    }
    if (map.getLayer("wells-selected")) {
      map.setPaintProperty("wells-selected", "circle-stroke-color", contrast.wellSelectedColor);
    }
  }, [basemapMode, mapReady, styleRevision]);

  const didInitialOverviewFitRef = useRef(false);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady || selection.kind !== "overview") return;
    if (activeSource === null) {
      const width = containerRef.current?.clientWidth ?? 0;
      const bounds = computeOverviewBounds(meta.sources);
      const duration = didInitialOverviewFitRef.current ? 700 : 0;
      didInitialOverviewFitRef.current = true;
      if (bounds) {
        map.fitBounds(bounds, {
          padding: width > 0 && width < 640 ? 20 : 40,
          duration,
          maxZoom: 4,
        });
      } else {
        const overview = getOverviewView(width);
        map.flyTo({ center: overview.center, zoom: overview.zoom, duration });
      }
      return;
    }
    didInitialOverviewFitRef.current = true;
    const metaSrc = meta.sources.find((s) => s.id === activeSource);
    if (metaSrc?.bbox) {
      const [minx, miny, maxx, maxy] = metaSrc.bbox;
      map.fitBounds(
        [
          [minx, miny],
          [maxx, maxy],
        ],
        { padding: 48, duration: 750, maxZoom: 8 },
      );
    }
  }, [activeSource, selection.kind, meta.sources, mapReady]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;
    if (selection.kind === "basin") {
      const basinCoords = fieldsSummary.filter(
        (f) =>
          f.source === selection.source &&
          f.basin === selection.basin &&
          f.lon !== null &&
          f.lat !== null,
      );
      if (basinCoords.length >= 2) {
        let minLon = Infinity;
        let minLat = Infinity;
        let maxLon = -Infinity;
        let maxLat = -Infinity;
        for (const f of basinCoords) {
          const flon = f.lon as number;
          const flat = f.lat as number;
          if (flon < minLon) minLon = flon;
          if (flat < minLat) minLat = flat;
          if (flon > maxLon) maxLon = flon;
          if (flat > maxLat) maxLat = flat;
        }
        map.fitBounds(
          [
            [minLon, minLat],
            [maxLon, maxLat],
          ],
          { padding: 56, duration: 700, maxZoom: 8 },
        );
      } else if (basinCoords.length === 1) {
        map.flyTo({
          center: [basinCoords[0].lon as number, basinCoords[0].lat as number],
          zoom: Math.max(map.getZoom(), 7.5),
          duration: 650,
        });
      } else {
        const metaSrc = meta.sources.find((s) => s.id === selection.source);
        if (metaSrc?.bbox) {
          const [minx, miny, maxx, maxy] = metaSrc.bbox;
          map.fitBounds(
            [
              [minx, miny],
              [maxx, maxy],
            ],
            { padding: 48, duration: 700, maxZoom: 8 },
          );
        }
      }
      return;
    }
    if (selection.kind !== "field" && selection.kind !== "facility" && selection.kind !== "well") {
      return;
    }
    let lon = selection.lon;
    let lat = selection.lat;
    if (lon === undefined || lat === undefined) {
      if (selection.kind === "field") {
        const hit = fieldsSummary.find(
          (f) => f.source === selection.source && f.field_id === selection.id,
        );
        lon = hit?.lon ?? undefined;
        lat = hit?.lat ?? undefined;
      } else if (selection.kind === "facility") {
        const hit = facilitiesSummary.find(
          (f) => f.source === selection.source && f.facility_id === selection.id,
        );
        lon = hit?.lon ?? undefined;
        lat = hit?.lat ?? undefined;
      }
    }
    if (lon !== undefined && lat !== undefined) {
      const targetZoom = selection.kind === "well" ? 10.5 : selection.kind === "facility" ? 9.5 : 8;
      map.flyTo({
        center: [lon, lat],
        zoom: Math.max(map.getZoom(), targetZoom),
        duration: 650,
      });
    }
  }, [selection, mapReady, fieldsSummary, facilitiesSummary, meta.sources]);

  return (
    <section
      aria-label="Interactive production map"
      className="relative h-[46vh] min-h-[340px] w-full overflow-hidden border-b border-slate-200 bg-slate-100 lg:h-full lg:border-b-0 lg:border-r"
    >
      <div ref={containerRef} className="h-full w-full" />

      <LayerTogglePanel
        showFields={showFields}
        showFacilities={showFacilities}
        showWells={showWells}
        facilitiesZoomHidden={isLayerZoomHidden("facilities", currentZoom)}
        wellsZoomHidden={isLayerZoomHidden("wells", currentZoom)}
        onToggleFields={setShowFields}
        onToggleFacilities={setShowFacilities}
        onToggleWells={setShowWells}
      />

      <BasemapSwitcher mode={basemapMode} onChange={setBasemapMode} />

      <MapLegend unitSystem={unitSystem} />
    </section>
  );
}

const BASEMAP_OPTIONS: {
  mode: BasemapMode;
  label: string;
  title: string;
  activeClass: string;
  Icon: typeof MapIcon;
}[] = [
  {
    mode: "light",
    label: "Light basemap",
    title: "Light map",
    activeClass: "bg-slate-800 text-white hover:bg-slate-900",
    Icon: MapIcon,
  },
  {
    mode: "ocean",
    label: "Ocean terrain basemap",
    title: "Ocean terrain",
    activeClass: "bg-sky-600 text-white hover:bg-sky-700",
    Icon: Waves,
  },
  {
    mode: "satellite",
    label: "Satellite basemap",
    title: "Satellite imagery (Esri)",
    activeClass: "bg-emerald-700 text-white hover:bg-emerald-800",
    Icon: Satellite,
  },
];

function BasemapSwitcher({
  mode,
  onChange,
}: {
  mode: BasemapMode;
  onChange: (mode: BasemapMode) => void;
}) {
  return (
    <div
      role="group"
      aria-label="Basemap style"
      className="absolute right-[10px] top-[78px] z-10 flex flex-col divide-y divide-slate-200 overflow-hidden rounded-[4px] bg-white shadow-[0_0_0_2px_rgba(0,0,0,0.1)]"
    >
      {BASEMAP_OPTIONS.map(({ mode: optionMode, label, title, activeClass, Icon }) => {
        const active = mode === optionMode;
        return (
          <button
            key={optionMode}
            type="button"
            aria-label={label}
            aria-pressed={active}
            title={title}
            onClick={() => onChange(optionMode)}
            className={
              active
                ? `flex h-[29px] w-[29px] cursor-pointer items-center justify-center transition-colors ${activeClass}`
                : "flex h-[29px] w-[29px] cursor-pointer items-center justify-center bg-white text-slate-700 transition-colors hover:bg-slate-50"
            }
          >
            <Icon className="h-4 w-4" />
          </button>
        );
      })}
    </div>
  );
}

interface LayerTogglePanelProps {
  showFields: boolean;
  showFacilities: boolean;
  showWells: boolean;
  facilitiesZoomHidden: boolean;
  wellsZoomHidden: boolean;
  onToggleFields: (visible: boolean) => void;
  onToggleFacilities: (visible: boolean) => void;
  onToggleWells: (visible: boolean) => void;
}

function LayerTogglePanel({
  showFields,
  showFacilities,
  showWells,
  facilitiesZoomHidden,
  wellsZoomHidden,
  onToggleFields,
  onToggleFacilities,
  onToggleWells,
}: LayerTogglePanelProps) {
  return (
    <div className="absolute left-2.5 top-2.5 z-10 rounded-lg border border-slate-200/90 bg-white/95 px-2.5 py-1.5 shadow-sm backdrop-blur-xs sm:left-3 sm:top-3 sm:px-3 sm:py-2">
      <div className="mb-1 flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-500 sm:mb-1.5 sm:text-[11px]">
        <Layers className="h-3 w-3 sm:h-3.5 sm:w-3.5" />
        Layers
      </div>
      <div className="flex flex-col gap-0.5 text-[11px] text-slate-700 sm:gap-1 sm:text-xs">
        <label className="flex cursor-pointer items-center gap-1.5 sm:gap-2">
          <input
            type="checkbox"
            checked={showFields}
            onChange={(e) => onToggleFields(e.target.checked)}
            className="accent-amber-600"
          />
          <span className="h-2.5 w-2.5 rounded-xs bg-amber-600/80" />
          <span>Fields</span>
        </label>
        <label className="flex cursor-pointer items-center gap-1.5 sm:gap-2">
          <input
            type="checkbox"
            checked={showFacilities}
            onChange={(e) => onToggleFacilities(e.target.checked)}
            className="accent-cyan-700"
          />
          <span className="h-2.5 w-2.5 rotate-45 border border-white bg-cyan-700 ring-1 ring-cyan-700" />
          <span className={showFacilities && facilitiesZoomHidden ? "text-slate-400" : undefined}>
            FPSOs / Platforms{showFacilities && facilitiesZoomHidden ? " (zoom in)" : ""}
          </span>
        </label>
        <label className="flex cursor-pointer items-center gap-1.5 sm:gap-2">
          <input
            type="checkbox"
            checked={showWells}
            onChange={(e) => onToggleWells(e.target.checked)}
            className="accent-slate-700"
          />
          <span className="h-2 w-2 rounded-full bg-slate-700" />
          <span className={showWells && wellsZoomHidden ? "text-slate-400" : undefined}>
            Wells{showWells && wellsZoomHidden ? " (zoom in)" : ""}
          </span>
        </label>
      </div>
    </div>
  );
}

const MAP_LEGEND_STOPS_BPD = [
  { bpd: 5_000, color: "#fbbf24" },
  { bpd: 50_000, color: "#d97706" },
  { bpd: 250_000, color: "#9a3412", suffix: "+" },
] as const;

function formatLegendThreshold(value: number): string {
  if (value >= 1_000) {
    const k = value / 1_000;
    return `${k >= 10 || Math.abs(k - Math.round(k)) < 0.05 ? Math.round(k) : k.toFixed(1)}k`;
  }
  return String(Math.round(value / 10) * 10);
}

function MapLegend({ unitSystem }: { unitSystem: UnitSystem }) {
  const unitLabel = unitLabelFor("oil_prod", unitSystem);
  return (
    <div className="absolute bottom-10 left-2.5 z-10 rounded-lg border border-slate-200/90 bg-white/92 px-2.5 py-1 text-[10px] text-slate-600 shadow-xs backdrop-blur-xs sm:bottom-3 sm:left-3 sm:px-3 sm:py-1.5 sm:text-[11px]">
      <div className="flex items-center gap-3">
        <span className="flex items-center gap-1">
          {MAP_LEGEND_STOPS_BPD.map((stop, idx) => {
            const converted = convertRate(stop.bpd, "oil_prod", unitSystem) ?? stop.bpd;
            const label = formatLegendThreshold(converted);
            const isLast = idx === MAP_LEGEND_STOPS_BPD.length - 1;
            return (
              <span key={stop.bpd} className="inline-flex items-center gap-1">
                <span
                  className="inline-block h-2.5 w-2.5 rounded-xs"
                  style={{ backgroundColor: stop.color }}
                />
                <span>
                  {label}
                  {"suffix" in stop ? stop.suffix : ""}
                  {isLast ? ` ${unitLabel}` : ""}
                </span>
              </span>
            );
          })}
        </span>
        <span className="hidden text-slate-300 sm:inline">|</span>
        <span className="hidden sm:inline">Click well to query HF Parquet via DuckDB-WASM</span>
      </div>
    </div>
  );
}
