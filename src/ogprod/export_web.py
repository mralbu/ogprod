"""Layer-2 web visualization exporter (rollups, search index, meta.json, llms.txt, PMTiles).

Reads canonical Layer-1 Parquet & GeoParquet 1.1 files from :class:`ogprod.Store`
(optionally syncing from the Hugging Face mirror first) and produces static web
assets ready for the MapLibre GL JS + ECharts + lazy DuckDB-WASM explorer:

- ``meta.json``: source attribution, bounding boxes, years, freshness, mirror URL, gaps.
- ``llms.txt``: LLM-oriented guide to endpoints, units, schemas, DuckDB queries, and deep links.
- ``rollups/``: Parquet and compact JSON monthly aggregations (country, basin, field,
  facility with FPSO utilization ``actual_oil_bpd / oil_capacity_bpd``).
- ``search/index.json``: compact lazy-loaded index for fields, facilities, and wells.
- ``tiles/ogprod.pmtiles``: multi-layer vector tiles built via Felt's ``tippecanoe``.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeIs

import duckdb
import geopandas as gpd
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import shapely

from ogprod import llms_txt, mirror, schema, sources, store
from ogprod.sources import base as sources_base

# Synced with site/src/lib/mapStyle.ts (MAP_LAYER_MIN_ZOOM).
_TILE_MIN_ZOOM = 0
_TILE_MAX_ZOOM = 12
_TILE_LAYER_MIN_ZOOM: dict[str, int] = {
    "fields": 0,
    "field_centroids": 6,
    "facilities": 7,
    "wells": 8,
}

_COUNTRY_MONTHLY_SQL = """
SELECT source,
       period,
       SUM(CAST(oil_prod AS DOUBLE)) AS oil_prod,
       SUM(CAST(condensate_prod AS DOUBLE)) AS condensate_prod,
       SUM(CAST(ngl_prod AS DOUBLE)) AS ngl_prod,
       SUM(CAST(gas_prod AS DOUBLE)) AS gas_prod,
       SUM(CAST(water_prod AS DOUBLE)) AS water_prod,
       SUM(CAST(water_inj AS DOUBLE)) AS water_inj,
       SUM(CAST(gas_inj AS DOUBLE)) AS gas_inj,
       SUM(CAST(co2_inj AS DOUBLE)) AS co2_inj
FROM production
GROUP BY source, period
ORDER BY source, period
"""

_BASIN_MONTHLY_SQL = """
SELECT p.source,
       coalesce(
           nullif(trim(CAST(p.basin AS VARCHAR)), ''),
           nullif(trim(CAST(f.basin AS VARCHAR)), ''),
           nullif(trim(CAST(p.region AS VARCHAR)), ''),
           nullif(trim(CAST(f.region AS VARCHAR)), ''),
           'Unassigned'
       ) AS basin,
       p.period,
       SUM(CAST(p.oil_prod AS DOUBLE)) AS oil_prod,
       SUM(CAST(p.condensate_prod AS DOUBLE)) AS condensate_prod,
       SUM(CAST(p.ngl_prod AS DOUBLE)) AS ngl_prod,
       SUM(CAST(p.gas_prod AS DOUBLE)) AS gas_prod,
       SUM(CAST(p.water_prod AS DOUBLE)) AS water_prod,
       SUM(CAST(p.water_inj AS DOUBLE)) AS water_inj,
       SUM(CAST(p.gas_inj AS DOUBLE)) AS gas_inj,
       SUM(CAST(p.co2_inj AS DOUBLE)) AS co2_inj
FROM production p
LEFT JOIN fields f
       ON p.source = f.source AND p.field_id = f.field_id AND p.field_id <> ''
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3
"""

_FIELD_MONTHLY_SQL = """
SELECT p.source,
       p.field_id,
       coalesce(
           max(nullif(trim(CAST(f.field_name AS VARCHAR)), '')),
           max(nullif(trim(CAST(p.field_name AS VARCHAR)), ''))
       ) AS field_name,
       p.period,
       SUM(CAST(p.oil_prod AS DOUBLE)) AS oil_prod,
       SUM(CAST(p.condensate_prod AS DOUBLE)) AS condensate_prod,
       SUM(CAST(p.ngl_prod AS DOUBLE)) AS ngl_prod,
       SUM(CAST(p.gas_prod AS DOUBLE)) AS gas_prod,
       SUM(CAST(p.water_prod AS DOUBLE)) AS water_prod,
       SUM(CAST(p.water_inj AS DOUBLE)) AS water_inj,
       SUM(CAST(p.gas_inj AS DOUBLE)) AS gas_inj,
       SUM(CAST(p.co2_inj AS DOUBLE)) AS co2_inj
FROM production p
LEFT JOIN fields f
       ON p.source = f.source AND p.field_id = f.field_id
WHERE p.field_id <> ''
GROUP BY p.source, p.field_id, p.period
ORDER BY p.source, p.field_id, p.period
"""

_FACILITY_MONTHLY_SQL = """
SELECT p.source,
       p.facility_id,
       coalesce(
           max(nullif(trim(CAST(f.facility_name AS VARCHAR)), '')),
           max(nullif(trim(CAST(p.facility_name AS VARCHAR)), ''))
       ) AS facility_name,
       p.period,
       SUM(CAST(p.oil_prod AS DOUBLE)) AS oil_prod,
       SUM(CAST(p.condensate_prod AS DOUBLE)) AS condensate_prod,
       SUM(CAST(p.ngl_prod AS DOUBLE)) AS ngl_prod,
       SUM(CAST(p.gas_prod AS DOUBLE)) AS gas_prod,
       SUM(CAST(p.water_prod AS DOUBLE)) AS water_prod,
       SUM(CAST(p.water_inj AS DOUBLE)) AS water_inj,
       SUM(CAST(p.gas_inj AS DOUBLE)) AS gas_inj,
       SUM(CAST(p.co2_inj AS DOUBLE)) AS co2_inj,
       max(CAST(f.oil_capacity_bpd AS DOUBLE)) AS oil_capacity_bpd,
       max(CAST(f.gas_capacity_e3m3d AS DOUBLE)) AS gas_capacity_e3m3d,
       CASE WHEN max(CAST(f.oil_capacity_bpd AS DOUBLE)) > 0
            THEN SUM(CAST(p.oil_prod AS DOUBLE)) / max(CAST(f.oil_capacity_bpd AS DOUBLE))
            ELSE NULL END AS oil_utilization
FROM production p
LEFT JOIN facilities f
       ON p.source = f.source AND p.facility_id = f.facility_id
WHERE p.facility_id <> ''
GROUP BY p.source, p.facility_id, p.period
ORDER BY p.source, p.facility_id, p.period
"""

_FIELD_STATS_SQL = """
WITH src_latest AS (
    SELECT source, max(period) AS max_period
    FROM production
    GROUP BY source
),
monthly AS (
    SELECT source, field_id AS eid, period,
           SUM(CAST(oil_prod AS DOUBLE)) AS oil_bpd,
           SUM(CAST(gas_prod AS DOUBLE)) AS gas_e3m3d,
           max(nullif(trim(CAST(field_name AS VARCHAR)), '')) AS field_name,
           max(nullif(trim(CAST(basin AS VARCHAR)), '')) AS basin,
           max(nullif(trim(CAST(region AS VARCHAR)), '')) AS region,
           max(nullif(trim(CAST(environment AS VARCHAR)), '')) AS environment,
           max(nullif(trim(CAST(operator AS VARCHAR)), '')) AS operator
    FROM production WHERE field_id <> ''
    GROUP BY source, field_id, period
),
tagged AS (
    SELECT m.*, (m.period = s.max_period) AS is_current
    FROM monthly m
    JOIN src_latest s USING (source)
)
SELECT source, eid,
       min(year(period)) AS first_year,
       max(year(period)) AS last_year,
       max(period) AS latest_period,
       SUM(coalesce(oil_bpd, 0.0) * day(last_day(period))) / 1e6 AS cum_oil_mmbbl,
       max(CASE WHEN is_current THEN oil_bpd END) AS latest_oil_bpd,
       max(CASE WHEN is_current THEN gas_e3m3d END) AS latest_gas_e3m3d,
       arg_max(field_name, period) FILTER (WHERE field_name IS NOT NULL) AS prod_field_name,
       arg_max(basin, period) FILTER (WHERE basin IS NOT NULL) AS prod_basin,
       arg_max(region, period) FILTER (WHERE region IS NOT NULL) AS prod_region,
       arg_max(environment, period) FILTER (WHERE environment IS NOT NULL) AS prod_environment,
       arg_max(operator, period) FILTER (WHERE operator IS NOT NULL) AS prod_operator
FROM tagged GROUP BY source, eid
"""

_FACILITY_STATS_SQL = """
WITH src_latest AS (
    SELECT source, max(period) AS max_period
    FROM production
    GROUP BY source
),
monthly AS (
    SELECT source, facility_id AS eid, period,
           SUM(CAST(oil_prod AS DOUBLE)) AS oil_bpd,
           SUM(CAST(gas_prod AS DOUBLE)) AS gas_e3m3d,
           max(nullif(trim(CAST(facility_name AS VARCHAR)), '')) AS facility_name,
           max(nullif(trim(CAST(basin AS VARCHAR)), '')) AS basin,
           max(nullif(trim(CAST(operator AS VARCHAR)), '')) AS operator
    FROM production WHERE facility_id <> ''
    GROUP BY source, facility_id, period
),
tagged AS (
    SELECT m.*, (m.period = s.max_period) AS is_current
    FROM monthly m
    JOIN src_latest s USING (source)
)
SELECT source, eid,
       min(year(period)) AS first_year,
       max(year(period)) AS last_year,
       max(period) AS latest_period,
       SUM(coalesce(oil_bpd, 0.0) * day(last_day(period))) / 1e6 AS cum_oil_mmbbl,
       max(CASE WHEN is_current THEN oil_bpd END) AS latest_oil_bpd,
       max(CASE WHEN is_current THEN gas_e3m3d END) AS latest_gas_e3m3d,
       arg_max(facility_name, period)
           FILTER (WHERE facility_name IS NOT NULL) AS prod_facility_name,
       arg_max(basin, period) FILTER (WHERE basin IS NOT NULL) AS prod_basin,
       arg_max(operator, period) FILTER (WHERE operator IS NOT NULL) AS prod_operator
FROM tagged GROUP BY source, eid
"""

_WELL_STATS_SQL = """
WITH src_latest AS (
    SELECT source, max(period) AS max_period
    FROM production
    GROUP BY source
),
monthly AS (
    SELECT source, entity_id AS eid, period,
           SUM(CAST(oil_prod AS DOUBLE)) AS oil_bpd,
           SUM(CAST(gas_prod AS DOUBLE)) AS gas_e3m3d
    FROM production WHERE entity_type = 'well' AND entity_id <> ''
    GROUP BY source, entity_id, period
),
tagged AS (
    SELECT m.*, (m.period = s.max_period) AS is_current
    FROM monthly m
    JOIN src_latest s USING (source)
)
SELECT source, eid,
       min(year(period)) AS first_year,
       max(year(period)) AS last_year,
       max(period) AS latest_period,
       SUM(coalesce(oil_bpd, 0.0) * day(last_day(period))) / 1e6 AS cum_oil_mmbbl,
       max(CASE WHEN is_current THEN oil_bpd END) AS latest_oil_bpd,
       max(CASE WHEN is_current THEN gas_e3m3d END) AS latest_gas_e3m3d
FROM tagged GROUP BY source, eid
"""

_META_COVERAGE_SQL = """
WITH p AS (
    SELECT source,
           count(*) AS rows,
           count(DISTINCT entity_id) AS entities,
           min(period) AS first_period,
           max(period) AS last_period,
           count(oil_prod) AS n_oil_prod,
           count(condensate_prod) AS n_condensate_prod,
           count(ngl_prod) AS n_ngl_prod,
           count(gas_prod) AS n_gas_prod,
           count(water_prod) AS n_water_prod,
           count(water_inj) AS n_water_inj,
           count(gas_inj) AS n_gas_inj,
           count(co2_inj) AS n_co2_inj
    FROM production
    GROUP BY source
),
f AS (SELECT source, count(*) AS fields FROM fields GROUP BY source),
fac AS (SELECT source, count(*) AS facilities FROM facilities GROUP BY source),
w AS (SELECT source, count(*) AS wells FROM wells GROUP BY source)
SELECT coalesce(p.source, f.source, fac.source, w.source) AS source,
       coalesce(p.rows, 0) AS rows,
       coalesce(p.entities, 0) AS producing_entities,
       p.first_period,
       p.last_period,
       coalesce(f.fields, 0) AS fields,
       coalesce(fac.facilities, 0) AS facilities,
       coalesce(w.wells, 0) AS wells,
       coalesce(p.n_oil_prod, 0) AS n_oil_prod,
       coalesce(p.n_condensate_prod, 0) AS n_condensate_prod,
       coalesce(p.n_ngl_prod, 0) AS n_ngl_prod,
       coalesce(p.n_gas_prod, 0) AS n_gas_prod,
       coalesce(p.n_water_prod, 0) AS n_water_prod,
       coalesce(p.n_water_inj, 0) AS n_water_inj,
       coalesce(p.n_gas_inj, 0) AS n_gas_inj,
       coalesce(p.n_co2_inj, 0) AS n_co2_inj
FROM p
FULL OUTER JOIN f USING (source)
FULL OUTER JOIN fac USING (source)
FULL OUTER JOIN w USING (source)
ORDER BY source
"""


@dataclass(frozen=True)
class ExportSummary:
    """Summary of one Layer-2 web export run."""

    out_dir: Path
    sources: tuple[str, ...]
    search_entries: int
    has_tiles: bool


def _unique_temp_path(path: Path, *, suffix: str = ".tmp") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=suffix)
    os.close(fd)
    return Path(tmp_name)


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = _unique_temp_path(path)
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    _atomic_write_text(path, text + "\n")


def _atomic_write_df_parquet(df: pd.DataFrame, path: Path) -> None:
    tmp = _unique_temp_path(path)
    try:
        table = pa.Table.from_pandas(df, preserve_index=False)
        pq.write_table(table, tmp, compression="zstd", compression_level=6)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _round_opt(value: Any, digits: int = 2) -> float | None:
    if value is None or pd.isna(value):
        return None
    num = float(value)
    if not math.isfinite(num):
        return None
    return round(num, digits)


def _str_opt(value: Any) -> str | None:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    return text or None


def _int_opt(value: Any) -> int | None:
    if value is None or pd.isna(value):
        return None
    return int(value)


def _date_opt(value: Any) -> str | None:
    if value is None or pd.isna(value):
        return None
    return value.strftime("%Y-%m-%d") if hasattr(value, "strftime") else str(value)[:10]


def _connector_for_source(source_name: str) -> sources_base.Source | None:
    return sources.get(source_name) if source_name in sources.available() else None


def _known_gaps_for_source(source_name: str) -> list[dict[str, Any]]:
    conn = _connector_for_source(source_name)
    if conn is None:
        return []
    return [
        {
            "column": g.column,
            "start": g.start.isoformat(),
            "end": g.end.isoformat(),
            "description": g.description,
            "resolved_in_country_rollup": g.resolved_in_country_rollup,
            **(
                {"country_rollup_source": g.country_rollup_source}
                if g.country_rollup_source
                else {}
            ),
        }
        for g in conn.known_gaps
    ]


def _apply_source_country_backfills(
    out: pd.DataFrame,
    original: pd.DataFrame,
    periods: pd.Series,
    source_name: str,
    backfills: Any,
) -> pd.DataFrame:
    is_src = out["source"] == source_name
    for col, rates in backfills.items():
        if col not in out.columns or not rates:
            continue
        replacements = periods.map(rates)
        mask = is_src & replacements.notna()
        if mask.any():
            if out is original:
                out = original.copy()
            out.loc[mask, col] = replacements.loc[mask].astype("float64")
    return out


def _apply_country_gap_backfills(country_df: pd.DataFrame) -> pd.DataFrame:
    """Apply optional connector-provided country-level rate backfills."""
    if country_df.empty:
        return country_df
    out = country_df
    periods = pd.to_datetime(country_df["period"]).dt.date
    for src_name in sorted(set(country_df["source"].astype(str))):
        conn = _connector_for_source(src_name)
        if conn is None:
            continue
        backfills = conn.country_rollup_backfills()
        if backfills:
            out = _apply_source_country_backfills(out, country_df, periods, src_name, backfills)
    return out


def _mask_source_basin_gaps(
    out: pd.DataFrame,
    original: pd.DataFrame,
    periods: pd.Series,
    source_name: str,
    gaps: tuple[sources_base.KnownGap, ...],
) -> pd.DataFrame:
    is_src = out["source"] == source_name
    for gap in gaps:
        if gap.column not in out.columns:
            continue
        mask = is_src & (periods >= gap.start) & (periods <= gap.end)
        if mask.any():
            if out is original:
                out = original.copy()
            out.loc[mask, gap.column] = float("nan")
    return out


def _mask_basin_known_gaps(basin_df: pd.DataFrame) -> pd.DataFrame:
    """Mask incomplete months in basin rollups so charts show a break instead of partial sums."""
    if basin_df.empty:
        return basin_df
    out = basin_df
    periods = pd.to_datetime(basin_df["period"]).dt.date
    for src_name in sorted(set(basin_df["source"].astype(str))):
        conn = _connector_for_source(src_name)
        if conn is not None and conn.known_gaps:
            out = _mask_source_basin_gaps(out, basin_df, periods, src_name, conn.known_gaps)
    return out


def _row_to_monthly_point(row: dict[str, Any]) -> dict[str, Any]:
    p_str = _date_opt(row["period"]) or ""
    point: dict[str, Any] = {"p": p_str}
    for col in schema.RATE_COLUMNS:
        val = _round_opt(row.get(col), 2)
        if val is not None:
            point[col] = val
    return point


def _export_country_and_basin_rollups(
    con: duckdb.DuckDBPyConnection,
    rollups_dir: Path,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    country_df = _apply_country_gap_backfills(con.execute(_COUNTRY_MONTHLY_SQL).df())
    _atomic_write_df_parquet(country_df, rollups_dir / "country_monthly.parquet")

    country_json: dict[str, list[dict[str, Any]]] = {}
    for rec in country_df.to_dict("records"):
        src = str(rec["source"])
        country_json.setdefault(src, []).append(_row_to_monthly_point(rec))
    _atomic_write_json(rollups_dir / "country_monthly.json", country_json)

    basin_df = _mask_basin_known_gaps(con.execute(_BASIN_MONTHLY_SQL).df())
    _atomic_write_df_parquet(basin_df, rollups_dir / "basin_monthly.parquet")

    basin_json: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for rec in basin_df.to_dict("records"):
        src = str(rec["source"])
        basin = str(rec["basin"])
        basin_json.setdefault(src, {}).setdefault(basin, []).append(_row_to_monthly_point(rec))
    _atomic_write_json(rollups_dir / "basin_monthly.json", basin_json)
    return country_df, basin_df


def _export_entity_monthly_rollups(
    con: duckdb.DuckDBPyConnection,
    rollups_dir: Path,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    field_df = con.execute(_FIELD_MONTHLY_SQL).df()
    _atomic_write_df_parquet(field_df, rollups_dir / "field_monthly.parquet")
    _write_sharded_monthly(field_df, rollups_dir / "field_monthly", id_col="field_id")

    fac_df = con.execute(_FACILITY_MONTHLY_SQL).df()
    _atomic_write_df_parquet(fac_df, rollups_dir / "facility_monthly.parquet")
    _write_sharded_monthly(fac_df, rollups_dir / "facility_monthly", id_col="facility_id")
    return field_df, fac_df


def _write_sharded_monthly(df: pd.DataFrame, target_dir: Path, *, id_col: str) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    by_source: dict[str, dict[str, list[dict[str, Any]]]] = {}
    if not df.empty:
        for rec in df.to_dict("records"):
            src = str(rec["source"])
            entity_id = str(rec[id_col])
            point = _row_to_monthly_point(rec)
            if "oil_utilization" in rec:
                util = _round_opt(rec.get("oil_utilization"), 4)
                if util is not None:
                    point["oil_util"] = util
            by_source.setdefault(src, {}).setdefault(entity_id, []).append(point)
    written: set[str] = set()
    for src, payload in sorted(by_source.items()):
        filename = f"{src}.json"
        _atomic_write_json(target_dir / filename, payload)
        written.add(filename)
    for stale in target_dir.glob("*.json"):
        if stale.name not in written:
            stale.unlink(missing_ok=True)


def _load_entity_stats(
    con: duckdb.DuckDBPyConnection,
) -> dict[str, dict[tuple[str, str], dict[str, Any]]]:
    queries = {
        "fields": _FIELD_STATS_SQL,
        "facilities": _FACILITY_STATS_SQL,
        "wells": _WELL_STATS_SQL,
    }
    stats: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for kind, query in queries.items():
        df = con.execute(query).df()
        stats[kind] = {(str(rec["source"]), str(rec["eid"])): rec for rec in df.to_dict("records")}
    return stats


def _has_valid_geom(geom: Any) -> TypeIs[shapely.Geometry]:
    return isinstance(geom, shapely.Geometry) and not geom.is_empty


def _geom_lon_lat(geom: Any) -> tuple[float | None, float | None]:
    if not _has_valid_geom(geom):
        return None, None
    pt = geom if geom.geom_type == "Point" else geom.representative_point()
    return _round_opt(pt.x, 5), _round_opt(pt.y, 5)


def _field_sort_key(row: dict[str, Any]) -> tuple[int, float, float, float]:
    latest_oil = row["latest_oil_bpd"]
    latest_gas = row["latest_gas_e3m3d"]
    cum_oil = row["cum_oil_mmbbl"] if row["cum_oil_mmbbl"] is not None else 0.0
    if latest_oil is not None and latest_oil > 0.0:
        return (0, -latest_oil, -(latest_gas or 0.0), -cum_oil)
    if latest_oil is not None or latest_gas is not None:
        return (1, -(latest_gas or 0.0), -(latest_oil or 0.0), -cum_oil)
    return (2, -cum_oil, 0.0, 0.0)


def _build_fields_summary(
    fields_gdf: gpd.GeoDataFrame,
    field_stats: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in fields_gdf.itertuples(index=False):
        key = (str(getattr(row, "source", "")), str(getattr(row, "field_id", "")))
        seen.add(key)
        st = field_stats.get(key, {})
        lon, lat = _geom_lon_lat(getattr(row, "geometry", None))
        latest_p = st.get("latest_period")
        rows.append(
            {
                "source": key[0],
                "field_id": key[1],
                "field_name": _str_opt(getattr(row, "field_name", None)) or key[1],
                "basin": _str_opt(getattr(row, "basin", None)) or _str_opt(st.get("prod_basin")),
                "region": _str_opt(getattr(row, "region", None)) or _str_opt(st.get("prod_region")),
                "environment": _str_opt(getattr(row, "environment", None))
                or _str_opt(st.get("prod_environment")),
                "operator": _str_opt(getattr(row, "operator", None))
                or _str_opt(st.get("prod_operator")),
                "status": _str_opt(getattr(row, "status", None)),
                "water_depth_m": _round_opt(getattr(row, "water_depth_m", None), 1),
                "area_km2": _round_opt(getattr(row, "area_km2", None), 2),
                "first_year": _int_opt(st.get("first_year")),
                "last_year": _int_opt(st.get("last_year")),
                "latest_period": _date_opt(latest_p),
                "cum_oil_mmbbl": _round_opt(st.get("cum_oil_mmbbl"), 3),
                "latest_oil_bpd": _round_opt(st.get("latest_oil_bpd"), 1),
                "latest_gas_e3m3d": _round_opt(st.get("latest_gas_e3m3d"), 1),
                "lon": lon,
                "lat": lat,
            }
        )
    for (src, fid), st in sorted(field_stats.items()):
        if (src, fid) in seen:
            continue
        latest_p = st.get("latest_period")
        rows.append(
            {
                "source": src,
                "field_id": fid,
                "field_name": _str_opt(st.get("prod_field_name")) or fid,
                "basin": _str_opt(st.get("prod_basin")),
                "region": _str_opt(st.get("prod_region")),
                "environment": _str_opt(st.get("prod_environment")),
                "operator": _str_opt(st.get("prod_operator")),
                "status": None,
                "water_depth_m": None,
                "area_km2": None,
                "first_year": _int_opt(st.get("first_year")),
                "last_year": _int_opt(st.get("last_year")),
                "latest_period": _date_opt(latest_p),
                "cum_oil_mmbbl": _round_opt(st.get("cum_oil_mmbbl"), 3),
                "latest_oil_bpd": _round_opt(st.get("latest_oil_bpd"), 1),
                "latest_gas_e3m3d": _round_opt(st.get("latest_gas_e3m3d"), 1),
                "lon": None,
                "lat": None,
            }
        )
    rows.sort(key=_field_sort_key)
    return rows


def _facility_sort_key(row: dict[str, Any]) -> tuple[int, float, float]:
    latest = row["latest_oil_bpd"]
    cap = row["oil_capacity_bpd"]
    cap_val = cap if cap is not None else 0.0
    if latest is not None:
        return (0 if latest > 0.0 else 1, -latest, -cap_val)
    return (2, -cap_val, 0.0)


def _build_facilities_summary(
    fac_gdf: gpd.GeoDataFrame,
    fac_stats: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in fac_gdf.itertuples(index=False):
        key = (str(getattr(row, "source", "")), str(getattr(row, "facility_id", "")))
        seen.add(key)
        st = fac_stats.get(key, {})
        lon, lat = _geom_lon_lat(getattr(row, "geometry", None))
        oil_cap = _round_opt(getattr(row, "oil_capacity_bpd", None), 1)
        gas_cap = _round_opt(getattr(row, "gas_capacity_e3m3d", None), 1)
        latest_oil = _round_opt(st.get("latest_oil_bpd"), 1)
        latest_gas = _round_opt(st.get("latest_gas_e3m3d"), 1)
        oil_util = (
            round(latest_oil / oil_cap, 4)
            if oil_cap and oil_cap > 0 and latest_oil is not None
            else None
        )
        gas_util = (
            round(latest_gas / gas_cap, 4)
            if gas_cap and gas_cap > 0 and latest_gas is not None
            else None
        )
        latest_p = st.get("latest_period")
        rows.append(
            {
                "source": key[0],
                "facility_id": key[1],
                "facility_name": _str_opt(getattr(row, "facility_name", None))
                or _str_opt(st.get("prod_facility_name"))
                or key[1],
                "facility_type": _str_opt(getattr(row, "facility_type", None)),
                "fields": _str_opt(getattr(row, "fields", None)),
                "basin": _str_opt(getattr(row, "basin", None)) or _str_opt(st.get("prod_basin")),
                "operator": _str_opt(getattr(row, "operator", None))
                or _str_opt(st.get("prod_operator")),
                "status": _str_opt(getattr(row, "status", None)),
                "start_year": _int_opt(getattr(row, "start_year", None)),
                "water_depth_m": _round_opt(getattr(row, "water_depth_m", None), 1),
                "oil_capacity_bpd": oil_cap,
                "gas_capacity_e3m3d": gas_cap,
                "first_year": _int_opt(st.get("first_year")),
                "last_year": _int_opt(st.get("last_year")),
                "latest_period": _date_opt(latest_p),
                "latest_oil_bpd": latest_oil,
                "latest_gas_e3m3d": latest_gas,
                "oil_utilization": oil_util,
                "gas_utilization": gas_util,
                "lon": lon,
                "lat": lat,
            }
        )
    for (src, fid), st in sorted(fac_stats.items()):
        if (src, fid) in seen:
            continue
        latest_p = st.get("latest_period")
        rows.append(
            {
                "source": src,
                "facility_id": fid,
                "facility_name": _str_opt(st.get("prod_facility_name")) or fid,
                "facility_type": None,
                "fields": None,
                "basin": _str_opt(st.get("prod_basin")),
                "operator": _str_opt(st.get("prod_operator")),
                "status": None,
                "start_year": None,
                "water_depth_m": None,
                "oil_capacity_bpd": None,
                "gas_capacity_e3m3d": None,
                "first_year": _int_opt(st.get("first_year")),
                "last_year": _int_opt(st.get("last_year")),
                "latest_period": _date_opt(latest_p),
                "latest_oil_bpd": _round_opt(st.get("latest_oil_bpd"), 1),
                "latest_gas_e3m3d": _round_opt(st.get("latest_gas_e3m3d"), 1),
                "oil_utilization": None,
                "gas_utilization": None,
                "lon": None,
                "lat": None,
            }
        )
    rows.sort(key=_facility_sort_key)
    return rows


def _compact_entry(base_entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in base_entry.items() if v is not None}


def _build_search_index(
    fields_summary: list[dict[str, Any]],
    facilities_summary: list[dict[str, Any]],
    wells_gdf: gpd.GeoDataFrame,
    well_stats: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for f in fields_summary:
        entries.append(
            _compact_entry(
                {
                    "t": "field",
                    "s": f["source"],
                    "id": f["field_id"],
                    "n": f["field_name"],
                    "b": f["basin"] or f["region"],
                    "lon": f["lon"],
                    "lat": f["lat"],
                    "fy": f["first_year"],
                    "ly": f["last_year"],
                    "lo": f["latest_oil_bpd"],
                }
            )
        )
    for fac in facilities_summary:
        entries.append(
            _compact_entry(
                {
                    "t": "facility",
                    "s": fac["source"],
                    "id": fac["facility_id"],
                    "n": fac["facility_name"],
                    "f": fac["fields"],
                    "b": fac["basin"],
                    "lon": fac["lon"],
                    "lat": fac["lat"],
                    "fy": fac["first_year"],
                    "ly": fac["last_year"],
                    "lo": fac["latest_oil_bpd"],
                    "cap": fac["oil_capacity_bpd"],
                }
            )
        )
    search_all_by_source = {src: sources.get(src).search_all_wells for src in sources.available()}
    for row in wells_gdf.itertuples(index=False):
        src = str(getattr(row, "source", ""))
        key = (src, str(getattr(row, "well_id", "")))
        st = well_stats.get(key)
        if st is None and not search_all_by_source.get(src, False):
            continue
        st_rec = st or {}
        lon, lat = _geom_lon_lat(getattr(row, "geometry", None))
        entries.append(
            _compact_entry(
                {
                    "t": "well",
                    "s": src,
                    "id": key[1],
                    "n": _str_opt(getattr(row, "well_name", None)) or key[1],
                    "f": _str_opt(getattr(row, "field_name", None)),
                    "b": _str_opt(getattr(row, "basin", None))
                    or _str_opt(getattr(row, "region", None)),
                    "lon": lon,
                    "lat": lat,
                    "fy": _int_opt(st_rec.get("first_year")),
                    "ly": _int_opt(st_rec.get("last_year")),
                    "lo": _round_opt(st_rec.get("latest_oil_bpd"), 1),
                }
            )
        )
    entries.sort(key=lambda item: -float(item["lo"]) if item.get("lo") is not None else 0.0)
    return entries


def _write_geojsonl_layer(
    features: Iterable[dict[str, Any]],
    dest: Path,
    *,
    minzoom: int = 0,
) -> int:
    written = 0
    with dest.open("w", encoding="utf-8") as handle:
        for feat in features:
            row = {**feat, "tippecanoe": {"minzoom": minzoom}} if minzoom > 0 else feat
            handle.write(
                json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
            )
            written += 1
    if written == 0:
        dest.unlink(missing_ok=True)
    return written


def _iter_field_tile_pairs(
    fields_gdf: gpd.GeoDataFrame,
    field_stats: dict[tuple[str, str], dict[str, Any]],
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    for row in fields_gdf.itertuples(index=False):
        geom = getattr(row, "geometry", None)
        if not _has_valid_geom(geom):
            continue
        key = (str(getattr(row, "source", "")), str(getattr(row, "field_id", "")))
        st = field_stats.get(key, {})
        props = _compact_entry(
            {
                "source": key[0],
                "field_id": key[1],
                "field_name": _str_opt(getattr(row, "field_name", None)) or key[1],
                "basin": _str_opt(getattr(row, "basin", None)) or _str_opt(st.get("prod_basin")),
                "region": _str_opt(getattr(row, "region", None)) or _str_opt(st.get("prod_region")),
                "operator": _str_opt(getattr(row, "operator", None))
                or _str_opt(st.get("prod_operator")),
                "environment": _str_opt(getattr(row, "environment", None))
                or _str_opt(st.get("prod_environment")),
                "status": _str_opt(getattr(row, "status", None)),
                "first_year": _int_opt(st.get("first_year")),
                "last_year": _int_opt(st.get("last_year")),
                "cum_oil": _round_opt(st.get("cum_oil_mmbbl"), 3),
                "latest_oil_bpd": _round_opt(st.get("latest_oil_bpd"), 1),
                "latest_gas_e3m3d": _round_opt(st.get("latest_gas_e3m3d"), 1),
            }
        )
        poly_feat = {
            "type": "Feature",
            "geometry": shapely.geometry.mapping(geom),
            "properties": props,
        }
        pt = geom.representative_point()
        centroid_feat = {
            "type": "Feature",
            "geometry": shapely.geometry.mapping(pt),
            "properties": props,
        }
        yield poly_feat, centroid_feat


def _field_tile_features(
    fields_gdf: gpd.GeoDataFrame,
    field_stats: dict[tuple[str, str], dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    poly_feats: list[dict[str, Any]] = []
    centroid_feats: list[dict[str, Any]] = []
    for poly_feat, centroid_feat in _iter_field_tile_pairs(fields_gdf, field_stats):
        poly_feats.append(poly_feat)
        centroid_feats.append(centroid_feat)
    return poly_feats, centroid_feats


def _write_field_tile_layers(
    fields_gdf: gpd.GeoDataFrame,
    field_stats: dict[tuple[str, str], dict[str, Any]],
    poly_dest: Path,
    centroid_dest: Path,
) -> tuple[int, int]:
    poly_minzoom = _TILE_LAYER_MIN_ZOOM["fields"]
    centroid_minzoom = _TILE_LAYER_MIN_ZOOM["field_centroids"]
    written = 0
    with (
        poly_dest.open("w", encoding="utf-8") as poly_handle,
        centroid_dest.open("w", encoding="utf-8") as centroid_handle,
    ):
        for poly_feat, centroid_feat in _iter_field_tile_pairs(fields_gdf, field_stats):
            poly_row = (
                {**poly_feat, "tippecanoe": {"minzoom": poly_minzoom}}
                if poly_minzoom > 0
                else poly_feat
            )
            centroid_row = (
                {**centroid_feat, "tippecanoe": {"minzoom": centroid_minzoom}}
                if centroid_minzoom > 0
                else centroid_feat
            )
            poly_handle.write(
                json.dumps(poly_row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                + "\n"
            )
            centroid_handle.write(
                json.dumps(centroid_row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                + "\n"
            )
            written += 1
    if written == 0:
        poly_dest.unlink(missing_ok=True)
        centroid_dest.unlink(missing_ok=True)
    return written, written


def _iter_facility_tile_features(
    fac_gdf: gpd.GeoDataFrame,
    fac_stats: dict[tuple[str, str], dict[str, Any]],
) -> Iterator[dict[str, Any]]:
    for row in fac_gdf.itertuples(index=False):
        geom = getattr(row, "geometry", None)
        if not _has_valid_geom(geom):
            continue
        key = (str(getattr(row, "source", "")), str(getattr(row, "facility_id", "")))
        st = fac_stats.get(key, {})
        oil_cap = _round_opt(getattr(row, "oil_capacity_bpd", None), 1)
        latest_oil = _round_opt(st.get("latest_oil_bpd"), 1)
        util = (
            round(latest_oil / oil_cap, 4)
            if oil_cap and oil_cap > 0 and latest_oil is not None
            else None
        )
        props = _compact_entry(
            {
                "source": key[0],
                "facility_id": key[1],
                "facility_name": _str_opt(getattr(row, "facility_name", None)) or key[1],
                "facility_type": _str_opt(getattr(row, "facility_type", None)),
                "operator": _str_opt(getattr(row, "operator", None)),
                "fields": _str_opt(getattr(row, "fields", None)),
                "water_depth_m": _round_opt(getattr(row, "water_depth_m", None), 1),
                "oil_capacity_bpd": oil_cap,
                "gas_capacity_e3m3d": _round_opt(getattr(row, "gas_capacity_e3m3d", None), 1),
                "first_year": _int_opt(st.get("first_year")),
                "last_year": _int_opt(st.get("last_year")),
                "latest_oil_bpd": latest_oil,
                "latest_gas_e3m3d": _round_opt(st.get("latest_gas_e3m3d"), 1),
                "oil_utilization": util,
            }
        )
        yield {
            "type": "Feature",
            "geometry": shapely.geometry.mapping(geom),
            "properties": props,
        }


def _facility_tile_features(
    fac_gdf: gpd.GeoDataFrame,
    fac_stats: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    return list(_iter_facility_tile_features(fac_gdf, fac_stats))


def _iter_well_tile_features(
    wells_gdf: gpd.GeoDataFrame,
    well_stats: dict[tuple[str, str], dict[str, Any]],
) -> Iterator[dict[str, Any]]:
    web_wells_by_source = {src: sources.get(src).web_wells for src in sources.available()}
    for row in wells_gdf.itertuples(index=False):
        geom = getattr(row, "geometry", None)
        if not _has_valid_geom(geom):
            continue
        src = str(getattr(row, "source", ""))
        if not web_wells_by_source.get(src, True):
            continue
        key = (src, str(getattr(row, "well_id", "")))
        st = well_stats.get(key, {})
        props = _compact_entry(
            {
                "source": key[0],
                "well_id": key[1],
                "well_name": _str_opt(getattr(row, "well_name", None)) or key[1],
                "field_id": _str_opt(getattr(row, "field_id", None)),
                "field_name": _str_opt(getattr(row, "field_name", None)),
                "basin": _str_opt(getattr(row, "basin", None)),
                "environment": _str_opt(getattr(row, "environment", None)),
                "status": _str_opt(getattr(row, "status", None)),
                "lift_method": _str_opt(getattr(row, "lift_method", None)),
                "first_year": _int_opt(st.get("first_year")),
                "last_year": _int_opt(st.get("last_year")),
                "cum_oil": _round_opt(st.get("cum_oil_mmbbl"), 3),
                "latest_oil_bpd": _round_opt(st.get("latest_oil_bpd"), 1),
            }
        )
        yield {
            "type": "Feature",
            "geometry": shapely.geometry.mapping(geom),
            "properties": props,
        }


def _well_tile_features(
    wells_gdf: gpd.GeoDataFrame,
    well_stats: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    return list(_iter_well_tile_features(wells_gdf, well_stats))


def _build_pmtiles(
    out_path: Path,
    *,
    fields_gdf: gpd.GeoDataFrame,
    fac_gdf: gpd.GeoDataFrame,
    wells_gdf: gpd.GeoDataFrame,
    stats: dict[str, dict[tuple[str, str], dict[str, Any]]],
    tippecanoe_bin: str,
) -> bool:
    with tempfile.TemporaryDirectory(prefix="ogprod-tiles-") as tmp:
        tmp_dir = Path(tmp)
        layer_args: list[str] = []

        fields_path = tmp_dir / "fields.geojsonl"
        centroids_path = tmp_dir / "field_centroids.geojsonl"
        poly_count, centroid_count = _write_field_tile_layers(
            fields_gdf, stats["fields"], fields_path, centroids_path
        )
        if poly_count > 0:
            layer_args.extend(["-L", f"fields:{fields_path}"])
        if centroid_count > 0:
            layer_args.extend(["-L", f"field_centroids:{centroids_path}"])

        fac_path = tmp_dir / "facilities.geojsonl"
        if (
            _write_geojsonl_layer(
                _iter_facility_tile_features(fac_gdf, stats["facilities"]),
                fac_path,
                minzoom=_TILE_LAYER_MIN_ZOOM["facilities"],
            )
            > 0
        ):
            layer_args.extend(["-L", f"facilities:{fac_path}"])

        wells_path = tmp_dir / "wells.geojsonl"
        if (
            _write_geojsonl_layer(
                _iter_well_tile_features(wells_gdf, stats["wells"]),
                wells_path,
                minzoom=_TILE_LAYER_MIN_ZOOM["wells"],
            )
            > 0
        ):
            layer_args.extend(["-L", f"wells:{wells_path}"])

        if not layer_args:
            return False

        tmp_pmtiles = _unique_temp_path(out_path, suffix=".tmp.pmtiles")
        # --drop-rate=1 disables tippecanoe's default 2.5x/zoom point thinning below
        # maxzoom (which otherwise drops >99% of field labels and facilities at z6-z7);
        # --drop-densest-as-needed still enforces per-tile size limits where dense.
        cmd = [
            tippecanoe_bin,
            "-o",
            str(tmp_pmtiles),
            "--force",
            f"--minimum-zoom={_TILE_MIN_ZOOM}",
            f"--maximum-zoom={_TILE_MAX_ZOOM}",
            "--drop-rate=1",
            "--drop-densest-as-needed",
            "--extend-zooms-if-still-dropping",
            *layer_args,
        ]
        try:
            subprocess.run(cmd, check=True)  # noqa: S603
            tmp_pmtiles.replace(out_path)
        except Exception:
            tmp_pmtiles.unlink(missing_ok=True)
            raise
    return True


def _layer_bounds(
    gdf: gpd.GeoDataFrame, source_name: str
) -> tuple[float, float, float, float] | None:
    if len(gdf) == 0:
        return None
    sub = gdf.loc[gdf["source"] == source_name]
    non_null = sub.geometry.dropna()
    non_null = non_null.loc[~non_null.is_empty]
    if len(non_null) == 0:
        return None
    b = non_null.total_bounds
    return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))


def _source_bbox(
    source_name: str,
    geo_frames: tuple[gpd.GeoDataFrame, ...],
) -> list[float] | None:
    if geo_frames:
        field_bounds = _layer_bounds(geo_frames[0], source_name)
        if field_bounds is not None:
            return [round(v, 4) for v in field_bounds]
    bounds = [b for gdf in geo_frames if (b := _layer_bounds(gdf, source_name)) is not None]
    if not bounds:
        return None
    return [
        round(min(b[0] for b in bounds), 4),
        round(min(b[1] for b in bounds), 4),
        round(max(b[2] for b in bounds), 4),
        round(max(b[3] for b in bounds), 4),
    ]


def _country_rollup_summary(
    country_df: pd.DataFrame,
) -> tuple[dict[str, list[int]], dict[str, tuple[float | None, float | None]]]:
    years_by_source: dict[str, set[int]] = {}
    latest_by_source: dict[str, tuple[float | None, float | None]] = {}
    if country_df.empty:
        return {}, latest_by_source
    periods = pd.to_datetime(country_df["period"]).dt.year
    for src_val, yr, oil_val, gas_val in zip(
        country_df["source"],
        periods,
        country_df["oil_prod"],
        country_df["gas_prod"],
        strict=True,
    ):
        src = str(src_val)
        years_by_source.setdefault(src, set()).add(int(yr))
        latest_by_source[src] = (_round_opt(oil_val, 1), _round_opt(gas_val, 1))
    return {src: sorted(yrs) for src, yrs in years_by_source.items()}, latest_by_source


def _build_meta(
    db: store.Store,
    con: duckdb.DuckDBPyConnection,
    *,
    country_df: pd.DataFrame,
    geo_frames: tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, gpd.GeoDataFrame],
    mirror_repo: str,
    revision: str,
    has_tiles: bool,
) -> dict[str, Any]:
    cov = con.execute(_META_COVERAGE_SQL).df()
    years_by_source, latest_by_source = _country_rollup_summary(country_df)
    local_manifest = db.manifest().get("sources", {})
    sources_list: list[dict[str, Any]] = []

    for rec in cov.to_dict("records"):
        src = str(rec["source"])
        conn = _connector_for_source(src)
        years = years_by_source.get(src, [])
        products = [col for col in schema.RATE_COLUMNS if int(rec.get(f"n_{col}", 0)) > 0]
        latest_oil, latest_gas = latest_by_source.get(src, (None, None))
        first_p = rec.get("first_period")
        last_p = rec.get("last_period")
        licence_label = conn.licence if conn else "Public open data"
        licence_url = conn.licence_url if conn else ""
        methodology_note = conn.methodology_note if conn else None
        source_entry: dict[str, Any] = {
            "id": src,
            "country": conn.country if conn else src.title(),
            "country_code": conn.country_code if conn else src[:2].upper(),
            "publisher": conn.publisher if conn else src,
            "docs_url": conn.docs_url if conn else "",
            "licence": licence_label,
            "licence_url": licence_url,
            "entity_type": conn.entity_type.value if conn else "field",
            "bbox": _source_bbox(src, geo_frames),
            "years": years,
            "first_period": _date_opt(first_p),
            "last_period": _date_opt(last_p),
            "updated_at": local_manifest.get(src, {}).get("updated_at"),
            "counts": {
                "production_rows": int(rec["rows"]),
                "producing_entities": int(rec["producing_entities"]),
                "fields": int(rec["fields"]),
                "facilities": int(rec["facilities"]),
                "wells": int(rec["wells"]),
            },
            "latest_oil_bpd": latest_oil,
            "latest_gas_e3m3d": latest_gas,
            "available_products": products,
            "known_gaps": _known_gaps_for_source(src),
        }
        if methodology_note:
            source_entry["methodology_note"] = methodology_note
        sources_list.append(source_entry)

    return {
        "schema_version": 2,
        "generated_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mirror": {
            "repo": mirror_repo,
            "revision": revision,
            "base_url": mirror.mirror_base_url(mirror_repo, revision=revision),
        },
        "units": dict(schema.RATE_UNITS),
        "has_tiles": has_tiles,
        "sources": sources_list,
    }


def sync_all_from_mirror(
    db: store.Store,
    *,
    mirror_repo: str | None = None,
    revision: str = "main",
    client: Any | None = None,
) -> list[str]:
    """Fetch every source listed in the mirror manifest into ``db``."""
    resolved = mirror.resolve_mirror(mirror_repo)
    from ogprod.sources import base as src_base

    with src_base.open_client(client) as http:
        remote_manifest = mirror.fetch_manifest(http, mirror=resolved, revision=revision)
        available = set(sources.available())
        synced: list[str] = []
        for src_name in sorted(remote_manifest.get("sources", {})):
            if src_name not in available:
                continue
            db.ingest(
                src_name,
                origin="mirror",
                mirror=resolved,
                revision=revision,
                client=http,
                mirror_manifest=remote_manifest,
            )
            synced.append(src_name)
    return synced


def export_web(
    *,
    data_dir: str | Path | None = None,
    out_dir: str | Path = Path("data/web"),
    sync_mirror: bool = False,
    mirror_repo: str | None = None,
    revision: str = "main",
    skip_tiles: bool = False,
    site_url: str | None = None,
    client: Any | None = None,
) -> ExportSummary:
    """Export Layer-2 web visualization artifacts (meta, llms.txt, rollups, search, PMTiles)."""
    normalized_site_url = llms_txt.normalize_site_url(site_url)
    db = store.Store(data_dir)
    resolved_mirror = mirror.resolve_mirror(mirror_repo)
    if sync_mirror:
        sync_all_from_mirror(db, mirror_repo=resolved_mirror, revision=revision, client=client)

    target_dir = Path(out_dir)
    rollups_dir = target_dir / "rollups"
    search_dir = target_dir / "search"
    rollups_dir.mkdir(parents=True, exist_ok=True)
    search_dir.mkdir(parents=True, exist_ok=True)

    fields_gdf = db.fields()
    fac_gdf = db.facilities()
    wells_gdf = db.wells()

    with duckdb.connect() as con:
        store._register_store_views(con, db.root)
        country_df, _ = _export_country_and_basin_rollups(con, rollups_dir)
        _export_entity_monthly_rollups(con, rollups_dir)
        stats = _load_entity_stats(con)

        fields_summary = _build_fields_summary(fields_gdf, stats["fields"])
        fac_summary = _build_facilities_summary(fac_gdf, stats["facilities"])
        _atomic_write_json(rollups_dir / "fields_summary.json", fields_summary)
        _atomic_write_json(rollups_dir / "facilities_summary.json", fac_summary)

        search_entries = _build_search_index(fields_summary, fac_summary, wells_gdf, stats["wells"])
        _atomic_write_json(search_dir / "index.json", search_entries)

        pmtiles_path = target_dir / "tiles" / "ogprod.pmtiles"
        has_tiles = False
        if not skip_tiles:
            tippecanoe_bin = shutil.which("tippecanoe")
            if tippecanoe_bin is None:
                raise RuntimeError(
                    "tippecanoe not found on PATH; install Felt's tippecanoe or pass --skip-tiles"
                )
            has_tiles = _build_pmtiles(
                pmtiles_path,
                fields_gdf=fields_gdf,
                fac_gdf=fac_gdf,
                wells_gdf=wells_gdf,
                stats=stats,
                tippecanoe_bin=tippecanoe_bin,
            )
        if not has_tiles:
            pmtiles_path.unlink(missing_ok=True)

        meta = _build_meta(
            db,
            con,
            country_df=country_df,
            geo_frames=(fields_gdf, fac_gdf, wells_gdf),
            mirror_repo=resolved_mirror,
            revision=revision,
            has_tiles=has_tiles,
        )
        _atomic_write_json(target_dir / "meta.json", meta)

    sample_field = (
        (str(fields_summary[0]["source"]), str(fields_summary[0]["field_id"]))
        if fields_summary
        else None
    )
    llms_content = llms_txt.render_llms_txt(
        meta,
        asset_sizes=llms_txt.collect_asset_sizes(target_dir),
        site_url=normalized_site_url or None,
        sample_field=sample_field,
    )
    _atomic_write_text(target_dir / "llms.txt", llms_content)

    exported_sources = tuple(s["id"] for s in meta["sources"])
    return ExportSummary(
        out_dir=target_dir,
        sources=exported_sources,
        search_entries=len(search_entries),
        has_tiles=has_tiles,
    )
