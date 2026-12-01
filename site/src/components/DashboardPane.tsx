import { AlertTriangle, ExternalLink, Loader2 } from "lucide-react";
import { useMemo, useRef } from "react";
import { trackEvent } from "../lib/analytics";
import { buildComparisonCsv, buildSeriesCsv, downloadCsv } from "../lib/csvExport";
import { llmsTxtUrl } from "../lib/dataClient";
import { type ScopedKnownGap, selectApplicableGaps } from "../lib/knownGaps";
import { formatCountryName } from "../lib/sourceLabels";
import { buildSourceComparisonTable } from "../lib/timeSeriesOption";
import {
  computeSeriesValue,
  DERIVED_SPECS,
  formatPercent,
  getSeriesSpec,
  unitLabelFor,
} from "../lib/units";
import type {
  ChartSeriesKey,
  EntitySelection,
  FacilitySummary,
  FieldSummary,
  MonthlyPoint,
  RateColumn,
  SiteMeta,
  SourceFilter,
  SourceMeta,
  UnitSystem,
} from "../types/data";
import { ALL_DERIVED_SERIES, ALL_RATE_COLUMNS } from "../types/data";
import { DashboardHeader } from "./DashboardHeader";
import { type AllSourcesKpiSummary, KpiStrip } from "./KpiStrip";
import { OverviewLeaderboards } from "./OverviewLeaderboards";
import { TimeSeriesChart, type TimeSeriesChartHandle } from "./TimeSeriesChart";
import { UtilizationChart } from "./UtilizationChart";

export function toggleProductSelection(
  current: readonly ChartSeriesKey[],
  col: ChartSeriesKey,
  isAllSourcesOverview: boolean,
): ChartSeriesKey[] {
  if (isAllSourcesOverview) {
    return [col];
  }
  if (current.includes(col)) {
    return current.length > 1 ? current.filter((c) => c !== col) : [...current];
  }
  return [...current, col];
}

interface DashboardPaneProps {
  meta: SiteMeta;
  activeSource: SourceFilter;
  selection: EntitySelection;
  series: MonthlyPoint[];
  countryMonthly: Record<string, MonthlyPoint[]>;
  loadingSeries: boolean;
  seriesError: string | null;
  wellPartitionsQueried: number | null;
  wellNoSeriesReason: "field_level_source" | "no_well_history" | null;
  activeProducts: ChartSeriesKey[];
  onToggleProduct: (col: ChartSeriesKey, visibleProducts?: readonly ChartSeriesKey[]) => void;
  unitSystem: UnitSystem;
  fieldsSummary: FieldSummary[];
  facilitiesSummary: FacilitySummary[];
  basinMonthly: Record<string, Record<string, MonthlyPoint[]>>;
  onSelectEntity: (sel: EntitySelection) => void;
}

export function DashboardPane({
  meta,
  activeSource,
  selection,
  series,
  countryMonthly,
  loadingSeries,
  seriesError,
  wellPartitionsQueried,
  wellNoSeriesReason,
  activeProducts,
  onToggleProduct,
  unitSystem,
  fieldsSummary,
  facilitiesSummary,
  basinMonthly,
  onSelectEntity,
}: DashboardPaneProps) {
  const chartRef = useRef<TimeSeriesChartHandle>(null);
  const isAllSourcesOverview = activeSource === null && selection.kind === "overview";

  const activeSourcesMeta = useMemo(() => {
    const scopeSource = selection.kind === "overview" ? activeSource : selection.source;
    if (scopeSource === null) return meta.sources;
    return meta.sources.filter((s) => s.id === scopeSource);
  }, [meta.sources, activeSource, selection]);

  const selectedField = useMemo(() => {
    if (selection.kind !== "field") return null;
    return (
      fieldsSummary.find(
        (f) => f.source === selection.source && f.field_id === selection.id,
      ) ?? null
    );
  }, [selection, fieldsSummary]);

  const selectedFacility = useMemo(() => {
    if (selection.kind !== "facility") return null;
    return (
      facilitiesSummary.find(
        (f) => f.source === selection.source && f.facility_id === selection.id,
      ) ?? null
    );
  }, [selection, facilitiesSummary]);

  const allCountryRows = useMemo(
    () => (isAllSourcesOverview ? Object.values(countryMonthly).flat() : series),
    [isAllSourcesOverview, countryMonthly, series],
  );

  const availableRateProducts = useMemo(() => {
    const present = new Set<RateColumn>();
    for (const row of allCountryRows) {
      for (const col of ALL_RATE_COLUMNS) {
        if (row[col] !== undefined && row[col] !== null) {
          present.add(col);
        }
      }
    }
    if (present.size === 0) {
      for (const src of activeSourcesMeta) {
        for (const col of src.available_products) present.add(col);
      }
    }
    return ALL_RATE_COLUMNS.filter((c) => present.has(c));
  }, [allCountryRows, activeSourcesMeta]);

  const availableDerivedSeries = useMemo(() => {
    if (allCountryRows.length === 0) {
      return ALL_DERIVED_SERIES.filter((key) =>
        DERIVED_SPECS[key].dependsOn.every((dep) => availableRateProducts.includes(dep)),
      );
    }
    return ALL_DERIVED_SERIES.filter((key) =>
      allCountryRows.some((row) => computeSeriesValue(row, key, unitSystem) !== null),
    );
  }, [allCountryRows, availableRateProducts, unitSystem]);

  const availableProducts = useMemo<ChartSeriesKey[]>(
    () => [...availableRateProducts, ...availableDerivedSeries],
    [availableRateProducts, availableDerivedSeries],
  );

  const visibleProducts = useMemo(() => {
    const filtered = activeProducts.filter((c) => availableProducts.includes(c));
    if (isAllSourcesOverview) {
      const single = filtered[0] ?? availableRateProducts[0];
      return single ? [single] : [];
    }
    return filtered.length > 0 ? filtered : availableRateProducts.slice(0, 2);
  }, [activeProducts, availableProducts, availableRateProducts, isAllSourcesOverview]);

  const comparisonTable = useMemo(() => {
    if (!isAllSourcesOverview || visibleProducts.length === 0) return null;
    return buildSourceComparisonTable({
      countryMonthly,
      sources: meta.sources,
      product: visibleProducts[0],
      unitSystem,
    });
  }, [isAllSourcesOverview, visibleProducts, countryMonthly, meta.sources, unitSystem]);

  const allSourcesOverview = useMemo<AllSourcesKpiSummary | null>(() => {
    if (!isAllSourcesOverview) return null;
    let oilSum = 0;
    let hasOil = false;
    let gasSum = 0;
    let hasGas = false;
    let firstPeriod: string | null = null;
    let lastPeriod: string | null = null;

    for (const src of meta.sources) {
      if (src.latest_oil_bpd !== null) {
        oilSum += src.latest_oil_bpd;
        hasOil = true;
      }
      if (src.latest_gas_e3m3d !== null) {
        gasSum += src.latest_gas_e3m3d;
        hasGas = true;
      }
      if (src.first_period && (!firstPeriod || src.first_period < firstPeriod)) {
        firstPeriod = src.first_period;
      }
      if (src.last_period && (!lastPeriod || src.last_period > lastPeriod)) {
        lastPeriod = src.last_period;
      }
    }

    if (!firstPeriod && comparisonTable && comparisonTable.periods.length > 0) {
      firstPeriod = comparisonTable.periods[0];
      lastPeriod = comparisonTable.periods[comparisonTable.periods.length - 1];
    }

    return {
      latestOilBpd: hasOil ? oilSum : null,
      latestGasE3m3d: hasGas ? gasSum : null,
      firstPeriod,
      lastPeriod,
      sourceCount: meta.sources.length,
    };
  }, [isAllSourcesOverview, meta.sources, comparisonTable]);

  const latestRow = series.length > 0 ? series[series.length - 1] : null;
  const firstRow = series.length > 0 ? series[0] : null;
  const hasChartData = isAllSourcesOverview
    ? Boolean(comparisonTable && comparisonTable.periods.length > 0)
    : series.length > 0;

  const applicableGaps = useMemo<ScopedKnownGap[]>(() => {
    const gapSeries = isAllSourcesOverview
      ? (comparisonTable?.periods.map((p) => ({ p })) ?? [])
      : series;
    return selectApplicableGaps({
      sourcesMeta: activeSourcesMeta,
      selectionKind: selection.kind,
      visibleProducts,
      series: gapSeries,
    });
  }, [activeSourcesMeta, selection.kind, visibleProducts, series, isAllSourcesOverview, comparisonTable]);

  const title = useMemo(() => {
    if (selection.kind === "field") return selectedField?.field_name ?? selection.name ?? selection.id;
    if (selection.kind === "facility")
      return selectedFacility?.facility_name ?? selection.name ?? selection.id;
    if (selection.kind === "well") return selection.name ?? selection.id;
    if (selection.kind === "basin") return selection.basin;
    if (activeSource === null) return "All Sources Overview";
    const s = meta.sources.find((item) => item.id === activeSource);
    return s ? `${formatCountryName(s.id, meta.sources)} (${s.publisher})` : activeSource;
  }, [selection, selectedField, selectedFacility, activeSource, meta.sources]);

  const emptySeriesMessage = useMemo(() => {
    if (selection.kind === "well" && wellNoSeriesReason === "field_level_source") {
      const src = activeSourcesMeta[0];
      if (src) {
        return `${formatCountryName(src.id, meta.sources)} (${src.publisher}) reports monthly production at field level. Select a field to view production history.`;
      }
      return "This source reports monthly production at field level rather than per well.";
    }
    if (selection.kind === "well" && wellNoSeriesReason === "no_well_history") {
      return "No well-level monthly production records reported for this wellbore.";
    }
    return "No monthly production records available for this selection.";
  }, [selection.kind, wellNoSeriesReason, activeSourcesMeta, meta.sources]);

  const exportSlug =
    title
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "") || "ogprod";

  const handleExportCsv = () => {
    trackEvent("export/csv");
    if (comparisonTable) {
      const csv = buildComparisonCsv(comparisonTable);
      downloadCsv(`${exportSlug}-${comparisonTable.product}.csv`, csv);
      return;
    }
    const csv = buildSeriesCsv(series, visibleProducts, unitSystem, {
      includeUtilization: selection.kind === "facility",
    });
    downloadCsv(`${exportSlug}-production.csv`, csv);
  };

  const handleExportPng = () => {
    trackEvent("export/png");
    chartRef.current?.exportPng(`${exportSlug}-chart.png`);
  };

  return (
    <aside className="flex h-full flex-col overflow-y-auto bg-[#f8f9fb]">
      <div className="flex flex-col gap-4 p-4 sm:p-5">
        <DashboardHeader
          title={title}
          selection={selection}
          selectedField={selectedField}
          selectedFacility={selectedFacility}
          activeSourcesMeta={activeSourcesMeta}
          wellPartitionsQueried={wellPartitionsQueried}
          canExport={hasChartData && !loadingSeries && !seriesError}
          onBackToOverview={() => onSelectEntity({ kind: "overview" })}
          onExportPng={handleExportPng}
          onExportCsv={handleExportCsv}
        />

        <KpiStrip
          selection={selection}
          selectedField={selectedField}
          selectedFacility={selectedFacility}
          firstRow={firstRow}
          latestRow={latestRow}
          seriesLength={series.length}
          unitSystem={unitSystem}
          allSourcesOverview={allSourcesOverview}
        />

        {applicableGaps.length > 0 && <KnownGapsBanner gaps={applicableGaps} />}

        <div className="rounded-lg border border-slate-200/90 bg-white p-3.5 shadow-[0_1px_2px_rgba(15,23,42,0.03)]">
          <div className="mb-3 flex flex-wrap items-center gap-1.5">
            {availableRateProducts.map((col) => {
              const spec = getSeriesSpec(col);
              const active = visibleProducts.includes(col);
              return (
                <button
                  key={col}
                  type="button"
                  aria-pressed={active}
                  title={`${spec.label} (${unitLabelFor(col, unitSystem)})`}
                  onClick={() => onToggleProduct(col, visibleProducts)}
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[11px] font-medium transition-colors ${
                    active
                      ? "border-slate-800 bg-slate-900 text-white"
                      : "border-slate-200 bg-slate-50 text-slate-600 hover:bg-slate-100"
                  }`}
                >
                  <span
                    className="h-2 w-2 rounded-full"
                    style={{ backgroundColor: spec.color }}
                  />
                  {spec.shortLabel}
                </button>
              );
            })}
            {availableRateProducts.length > 0 && availableDerivedSeries.length > 0 && (
              <span className="mx-0.5 h-4 w-px bg-slate-200" aria-hidden="true" />
            )}
            {availableDerivedSeries.map((col) => {
              const spec = getSeriesSpec(col);
              const active = visibleProducts.includes(col);
              return (
                <button
                  key={col}
                  type="button"
                  aria-pressed={active}
                  title={`${spec.label} (${unitLabelFor(col, unitSystem)})`}
                  onClick={() => onToggleProduct(col, visibleProducts)}
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[11px] font-medium transition-colors ${
                    active
                      ? "border-slate-800 bg-slate-900 text-white"
                      : "border-slate-200 bg-slate-50 text-slate-600 hover:bg-slate-100"
                  }`}
                >
                  <span
                    className="h-2 w-2 rounded-full"
                    style={{ backgroundColor: spec.color }}
                  />
                  {spec.shortLabel}
                </button>
              );
            })}
          </div>

          {loadingSeries ? (
            <div
              role="status"
              aria-live="polite"
              className="flex h-[330px] flex-col items-center justify-center gap-2 text-xs text-slate-500"
            >
              <Loader2 aria-hidden="true" className="h-5 w-5 animate-spin text-cyan-700" />
              <span>
                {selection.kind === "well"
                  ? "Initializing DuckDB-WASM & querying HF Parquet over HTTP Range…"
                  : "Loading monthly series…"}
              </span>
            </div>
          ) : seriesError ? (
            <div
              role="alert"
              className="flex h-[240px] flex-col items-center justify-center gap-1 text-center text-xs text-red-700"
            >
              <p className="font-medium">Unable to load production series</p>
              <p className="max-w-md text-slate-500">{seriesError}</p>
            </div>
          ) : !hasChartData ? (
            <div
              role="status"
              aria-live="polite"
              className="flex h-[220px] items-center justify-center px-4 text-center text-xs text-slate-500"
            >
              {emptySeriesMessage}
            </div>
          ) : (
            <TimeSeriesChart
              ref={chartRef}
              rows={series}
              activeProducts={visibleProducts}
              unitSystem={unitSystem}
              oilCapacityBpd={
                selection.kind === "facility" ? selectedFacility?.oil_capacity_bpd : null
              }
              knownGaps={applicableGaps}
              comparisonTable={comparisonTable}
            />
          )}
        </div>

        {selection.kind === "facility" &&
          selectedFacility?.oil_capacity_bpd &&
          series.some((r) => r.oil_util !== undefined) && (
            <FacilityUtilizationCard facility={selectedFacility} rows={series} />
          )}

        {selection.kind === "overview" && (
          <OverviewLeaderboards
            sources={meta.sources}
            activeSource={activeSource}
            unitSystem={unitSystem}
            fieldsSummary={fieldsSummary}
            facilitiesSummary={facilitiesSummary}
            basinMonthly={basinMonthly}
            onSelectEntity={onSelectEntity}
          />
        )}

        <DashboardFooter meta={meta} activeSourcesMeta={activeSourcesMeta} />
      </div>
    </aside>
  );
}

function KnownGapsBanner({ gaps }: { gaps: ScopedKnownGap[] }) {
  return (
    <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50/90 px-3 py-2 text-xs text-amber-900">
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-700" />
      <div>
        {gaps.map((g) => (
          <p key={`${g.sourceId}-${g.column}-${g.start}`}>
            <span className="font-semibold">
              {g.sourceLabel} — Known reporting gap ({g.start.slice(0, 7)} to {g.end.slice(0, 7)}):
            </span>{" "}
            {g.description}
          </p>
        ))}
      </div>
    </div>
  );
}

function FacilityUtilizationCard({
  facility,
  rows,
}: {
  facility: FacilitySummary;
  rows: MonthlyPoint[];
}) {
  return (
    <div className="rounded-lg border border-slate-200/90 bg-white p-3.5">
      <div className="mb-1 flex items-center justify-between">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-600">
          Oil Capacity Utilization (Actual / Nameplate)
        </h3>
        <span className="font-tabular text-xs font-medium text-cyan-800">
          Latest: {formatPercent(facility.oil_utilization)}
        </span>
      </div>
      <UtilizationChart rows={rows} />
    </div>
  );
}

function DashboardFooter({
  meta,
  activeSourcesMeta,
}: {
  meta: SiteMeta;
  activeSourcesMeta: SourceMeta[];
}) {
  const methodologyNote =
    activeSourcesMeta.length === 1 ? activeSourcesMeta[0].methodology_note : null;

  return (
    <footer className="space-y-1.5 border-t border-slate-200 pt-3 text-[11px] text-slate-500">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {activeSourcesMeta.map((s) => (
            <span key={s.id} className="inline-flex flex-wrap items-center gap-1">
              {s.docs_url ? (
                <a
                  href={s.docs_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-0.5 font-medium text-slate-600 hover:text-slate-900"
                >
                  {s.publisher}
                  <ExternalLink className="h-2.5 w-2.5" />
                </a>
              ) : (
                <span className="font-medium text-slate-600">{s.publisher}</span>
              )}
              <span className="text-slate-400">·</span>
              {s.licence_url ? (
                <a
                  href={s.licence_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="underline decoration-slate-300 hover:text-slate-800"
                >
                  {s.licence}
                </a>
              ) : (
                <span>{s.licence}</span>
              )}
            </span>
          ))}
        </div>
        <div className="font-tabular">
          Mirror:{" "}
          <a
            href={`https://huggingface.co/datasets/${meta.mirror.repo}`}
            target="_blank"
            rel="noopener noreferrer"
            className="underline hover:text-slate-800"
          >
            {meta.mirror.repo}@{meta.mirror.revision}
          </a>{" "}
          ·{" "}
          <a
            href={llmsTxtUrl()}
            target="_blank"
            rel="noopener noreferrer"
            className="underline hover:text-slate-800"
          >
            llms.txt
          </a>{" "}
          · Built {meta.generated_at.slice(0, 10)}
        </div>
      </div>
      {methodologyNote && (
        <p className="text-[11px] leading-relaxed text-slate-500">
          <span className="font-medium text-slate-600">Note:</span> {methodologyNote}
        </p>
      )}
      <p className="text-[10px] leading-relaxed text-slate-400">
        Normalized to calendar-day rates (bbl/d, e3m3/d) and GeoParquet 1.1 (EPSG:4326) by{" "}
        <a
          href="https://github.com/mralbu/ogprod"
          target="_blank"
          rel="noopener noreferrer"
          className="underline hover:text-slate-600"
        >
          ogprod
        </a>
        . Upstream open-government data remains subject to each publisher&apos;s terms and is
        provided as is without endorsement.
      </p>
    </footer>
  );
}
