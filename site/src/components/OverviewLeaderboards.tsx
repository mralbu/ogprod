import { type KeyboardEvent, useMemo, useState } from "react";
import { formatCountryName } from "../lib/sourceLabels";
import {
  convertRate,
  cumOilUnitLabel,
  formatCompactNumber,
  formatCumOil,
  formatPercent,
  unitLabelFor,
} from "../lib/units";
import type {
  EntitySelection,
  FacilitySummary,
  FieldSummary,
  MonthlyPoint,
  SourceFilter,
  SourceMeta,
  UnitSystem,
} from "../types/data";

type OverviewTab = "fields" | "facilities" | "basins";

interface OverviewLeaderboardsProps {
  sources: SourceMeta[];
  activeSource: SourceFilter;
  unitSystem: UnitSystem;
  fieldsSummary: FieldSummary[];
  facilitiesSummary: FacilitySummary[];
  basinMonthly: Record<string, Record<string, MonthlyPoint[]>>;
  onSelectEntity: (sel: EntitySelection) => void;
}

function handleRowKeyDown(e: KeyboardEvent<HTMLTableRowElement>, onActivate: () => void): void {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    onActivate();
  }
}

export function OverviewLeaderboards({
  sources,
  activeSource,
  unitSystem,
  fieldsSummary,
  facilitiesSummary,
  basinMonthly,
  onSelectEntity,
}: OverviewLeaderboardsProps) {
  const [tab, setTab] = useState<OverviewTab>("fields");

  const filteredFields = useMemo(
    () =>
      fieldsSummary
        .filter((f) => activeSource === null || f.source === activeSource)
        .slice(0, 25),
    [fieldsSummary, activeSource],
  );

  const filteredFacilities = useMemo(
    () =>
      facilitiesSummary
        .filter((f) => activeSource === null || f.source === activeSource)
        .slice(0, 25),
    [facilitiesSummary, activeSource],
  );

  const basinRows = useMemo(() => {
    const latestPeriodBySource = new Map<string, string>();
    for (const s of sources) {
      if (s.last_period) latestPeriodBySource.set(s.id, s.last_period);
    }
    const list: { source: string; basin: string; latestOil: number | null; latestGas: number | null }[] = [];
    for (const [src, basins] of Object.entries(basinMonthly)) {
      if (activeSource !== null && src !== activeSource) continue;
      let srcLastPeriod = latestPeriodBySource.get(src) ?? null;
      if (!srcLastPeriod) {
        for (const pts of Object.values(basins)) {
          const p = pts.length ? pts[pts.length - 1].p : null;
          if (p && (!srcLastPeriod || p > srcLastPeriod)) srcLastPeriod = p;
        }
      }
      for (const [basin, pts] of Object.entries(basins)) {
        if (!pts.length) continue;
        const last = pts[pts.length - 1];
        const isCurrent = !srcLastPeriod || last.p === srcLastPeriod;
        list.push({
          source: src,
          basin,
          latestOil: isCurrent ? (last.oil_prod ?? null) : null,
          latestGas: isCurrent ? (last.gas_prod ?? null) : null,
        });
      }
    }
    return list
      .sort(
        (a, b) =>
          (b.latestOil ?? -1) - (a.latestOil ?? -1) ||
          (b.latestGas ?? -1) - (a.latestGas ?? -1) ||
          a.basin.localeCompare(b.basin),
      )
      .slice(0, 25);
  }, [basinMonthly, activeSource, sources]);

  return (
    <div className="rounded-lg border border-slate-200/90 bg-white">
      <div className="flex items-center justify-between border-b border-slate-200 px-3.5 pt-2">
        <div role="tablist" aria-label="Overview leaderboards" className="flex gap-4">
          {(
            [
              ["fields", "Top Fields"],
              ["facilities", "FPSOs & Platforms"],
              ["basins", "Basins & Areas"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              id={`overview-tab-${key}`}
              type="button"
              role="tab"
              aria-selected={tab === key}
              aria-controls={`overview-tabpanel-${key}`}
              onClick={() => setTab(key)}
              className={`border-b-2 pb-2 text-xs font-medium transition-colors ${
                tab === key
                  ? "border-cyan-700 text-slate-900"
                  : "border-transparent text-slate-500 hover:text-slate-800"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <div
        id={`overview-tabpanel-${tab}`}
        role="tabpanel"
        aria-labelledby={`overview-tab-${tab}`}
        className="max-h-72 overflow-y-auto"
      >
        {tab === "fields" && (
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 bg-slate-50 text-[11px] text-slate-500">
              <tr>
                <th className="px-3.5 py-2 font-medium">Field</th>
                <th className="px-2 py-2 font-medium">Basin / Area</th>
                <th className="px-2 py-2 text-right font-medium">
                  Oil ({unitLabelFor("oil_prod", unitSystem)})
                </th>
                <th className="px-3.5 py-2 text-right font-medium">
                  Cum. Oil ({cumOilUnitLabel(unitSystem)})
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {filteredFields.length === 0 ? (
                <tr>
                  <td colSpan={4} className="px-3.5 py-6 text-center text-slate-400">
                    No fields available for this selection.
                  </td>
                </tr>
              ) : (
                filteredFields.map((f) => {
                  const selectField = () =>
                    onSelectEntity({
                      kind: "field",
                      source: f.source,
                      id: f.field_id,
                      name: f.field_name,
                      lon: f.lon ?? undefined,
                      lat: f.lat ?? undefined,
                    });
                  return (
                    <tr
                      key={`${f.source}:${f.field_id}`}
                      role="button"
                      tabIndex={0}
                      aria-label={`Inspect field ${f.field_name}`}
                      onClick={selectField}
                      onKeyDown={(e) => handleRowKeyDown(e, selectField)}
                      className="cursor-pointer hover:bg-slate-50 focus-visible:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-700"
                    >
                      <td className="px-3.5 py-2 font-medium text-slate-900">
                        {f.field_name}
                        <span className="ml-1.5 text-[10px] font-normal text-slate-400">
                          {formatCountryName(f.source, sources)}
                        </span>
                      </td>
                      <td className="px-2 py-2 text-slate-500">{f.basin ?? f.region ?? "—"}</td>
                      <td className="font-tabular px-2 py-2 text-right text-slate-800">
                        {formatCompactNumber(convertRate(f.latest_oil_bpd, "oil_prod", unitSystem))}
                      </td>
                      <td className="font-tabular px-3.5 py-2 text-right text-slate-500">
                        {formatCumOil(f.cum_oil_mmbbl, unitSystem, true)}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        )}

        {tab === "facilities" && (
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 bg-slate-50 text-[11px] text-slate-500">
              <tr>
                <th className="px-3.5 py-2 font-medium">Facility</th>
                <th className="px-2 py-2 text-right font-medium">
                  Oil ({unitLabelFor("oil_prod", unitSystem)})
                </th>
                <th className="px-2 py-2 text-right font-medium">Capacity</th>
                <th className="px-3.5 py-2 text-right font-medium">Util %</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {filteredFacilities.length === 0 ? (
                <tr>
                  <td colSpan={4} className="px-3.5 py-6 text-center text-slate-400">
                    No facilities available for this selection.
                  </td>
                </tr>
              ) : (
                filteredFacilities.map((fac) => {
                  const selectFacility = () =>
                    onSelectEntity({
                      kind: "facility",
                      source: fac.source,
                      id: fac.facility_id,
                      name: fac.facility_name,
                      lon: fac.lon ?? undefined,
                      lat: fac.lat ?? undefined,
                    });
                  return (
                    <tr
                      key={`${fac.source}:${fac.facility_id}`}
                      role="button"
                      tabIndex={0}
                      aria-label={`Inspect facility ${fac.facility_name}`}
                      onClick={selectFacility}
                      onKeyDown={(e) => handleRowKeyDown(e, selectFacility)}
                      className="cursor-pointer hover:bg-slate-50 focus-visible:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-700"
                    >
                      <td className="px-3.5 py-2 font-medium text-slate-900">
                        {fac.facility_name}
                        <span className="ml-1.5 text-[10px] font-normal text-slate-400">
                          {formatCountryName(fac.source, sources)}
                        </span>
                      </td>
                      <td className="font-tabular px-2 py-2 text-right text-slate-800">
                        {formatCompactNumber(
                          convertRate(fac.latest_oil_bpd, "oil_prod", unitSystem),
                        )}
                      </td>
                      <td className="font-tabular px-2 py-2 text-right text-slate-500">
                        {formatCompactNumber(
                          convertRate(fac.oil_capacity_bpd, "oil_prod", unitSystem),
                        )}
                      </td>
                      <td className="font-tabular px-3.5 py-2 text-right font-medium text-cyan-800">
                        {formatPercent(fac.oil_utilization)}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        )}

        {tab === "basins" && (
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 bg-slate-50 text-[11px] text-slate-500">
              <tr>
                <th className="px-3.5 py-2 font-medium">Basin / Area</th>
                <th className="px-2 py-2 font-medium">Source</th>
                <th className="px-2 py-2 text-right font-medium">
                  Oil ({unitLabelFor("oil_prod", unitSystem)})
                </th>
                <th className="px-3.5 py-2 text-right font-medium">
                  Gas ({unitLabelFor("gas_prod", unitSystem)})
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {basinRows.length === 0 ? (
                <tr>
                  <td colSpan={4} className="px-3.5 py-6 text-center text-slate-400">
                    No basins available for this selection.
                  </td>
                </tr>
              ) : (
                basinRows.map((b) => {
                  const selectBasin = () =>
                    onSelectEntity({ kind: "basin", source: b.source, basin: b.basin });
                  return (
                    <tr
                      key={`${b.source}:${b.basin}`}
                      role="button"
                      tabIndex={0}
                      aria-label={`Inspect basin ${b.basin}`}
                      onClick={selectBasin}
                      onKeyDown={(e) => handleRowKeyDown(e, selectBasin)}
                      className="cursor-pointer hover:bg-slate-50 focus-visible:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-700"
                    >
                      <td className="px-3.5 py-2 font-medium text-slate-900">{b.basin}</td>
                      <td className="px-2 py-2 text-slate-500">
                        {formatCountryName(b.source, sources)}
                      </td>
                      <td className="font-tabular px-2 py-2 text-right text-slate-800">
                        {formatCompactNumber(convertRate(b.latestOil, "oil_prod", unitSystem))}
                      </td>
                      <td className="font-tabular px-3.5 py-2 text-right text-slate-600">
                        {formatCompactNumber(convertRate(b.latestGas, "gas_prod", unitSystem))}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
