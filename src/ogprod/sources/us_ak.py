"""USA — Alaska (AOGCC Data Miner + ADNR Division of Oil & Gas) connector.

The Alaska Oil and Gas Conservation Commission (AOGCC) publishes daily bulk
extracts of well-level production, well-level injection, facility-level NGL,
and well metadata on public Microsoft Azure Blob Storage (no login, API key,
or VPN required):

- Production & injection (`aogcccdnstorage.blob.core.windows.net/dataminerzip/`):
  - ``DataMinerAll.zip`` (~32 MB, updated daily) bundles all tables, and each
    table is also available individually (``wellproductionpost2000.zip``,
    ``wellproductionpre2000.zip``, ``wellinjection.zip``,
    ``naturalgasliquid.zip``, ``wells.zip``).
  - Well-level monthly volumes (1919-present): crude oil (``OilProduced``,
    bbl -> ``bbl/d``), gross gas (``GasProduced``, Mcf -> ``e3m3/d``), produced
    water (``WaterProduced``, bbl -> ``bbl/d``), liquid/water injection
    (``LiquidVolume``, bbl -> ``bbl/d``), and gas injection (``GasVolume``,
    Mcf -> ``e3m3/d``).
  - Multi-pool well-months are summed to ``(Api, field_id, period)``, all-zero
    shut-in rows and pre-1919 sentinel dates (e.g. ``1900-01-01``) are dropped,
    and production + injection are outer-merged so WAG / dual-service wells
    emit a single canonical wide row.
  - Facility-level NGL (``naturalgasliquid.xlsx``, 1968-present, bbl ->
    ``bbl/d``) is emitted as ``entity_type = "field"`` rows with only
    ``ngl_prod`` populated so country, basin, and field rollups include NGL
    without double-counting well streams.
- Geospatial layers:
  - ``geo/fields``: ADNR Division of Oil & Gas ``Unit_Boundary_Current_`` and
    ``Participating_Area_Boundary_Current`` ArcGIS FeatureServers (area
    computed in Alaska Albers ``EPSG:3338`` before reprojection to
    ``EPSG:4326``), reconciled to AOGCC ``FieldName`` keys, plus
    ``geometry = NULL`` metadata rows from ``wells.zip`` for retired or
    non-unitized producing fields.
  - ``geo/wells``: AOGCC ``wells.zip`` (~12k boreholes with 14-digit API,
    NAD 83 ``EPSG:4269`` coordinates with NAD 27 ``EPSG:4267`` fallback,
    offshore flag, operator, status, and spud/completion dates).
  - ``geo/facilities``: not implemented because AOGCC ``facilities.xlsx``
    carries no coordinates and well production rows do not link to
    ``FacilityNumber``.
"""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fastexcel
import geopandas as gpd
import httpx2
import numpy as np
import pandas as pd
import pyarrow as pa
import shapely

from ogprod import geo, schema, units
from ogprod.sources import base

_DOCS_URL = "https://www.commerce.alaska.gov/web/aogcc/data.aspx"
_LICENCE_URL = _DOCS_URL

_BLOB_BASE = "https://aogcccdnstorage.blob.core.windows.net/dataminerzip"
_DATA_MINER_ALL_URL = f"{_BLOB_BASE}/DataMinerAll.zip"
_POST2000_BUNDLE_URL = f"{_BLOB_BASE}?bundle=post2000"
_WELLS_ZIP_URL = f"{_BLOB_BASE}/wells.zip"

_POST2000_MEMBER_ZIPS: tuple[str, ...] = (
    "wellproductionpost2000.zip",
    "wellinjection.zip",
    "naturalgasliquid.zip",
    "wells.zip",
)

_ADNR_ARCGIS_BASE = "https://services1.arcgis.com/7HDiw78fcUiM2BWn/arcgis/rest/services"
_UNITS_GEOJSON_URL = (
    f"{_ADNR_ARCGIS_BASE}/Unit_Boundary_Current_/FeatureServer/0/query"
    "?where=1%3D1&outFields=UnitCode,UnitName,Status,IsProducing,UnitOperator,Region"
    "&orderByFields=OBJECTID+ASC&outSR=4326&f=geojson"
)
_PA_GEOJSON_URL = (
    f"{_ADNR_ARCGIS_BASE}/Participating_Area_Boundary_Current/FeatureServer/0/query"
    "?where=1%3D1&outFields=PACode,PAName,UnitName,Status,Region"
    "&orderByFields=OBJECTID+ASC&outSR=4326&f=geojson"
)

_NAD83_CRS = "EPSG:4269"
_NAD27_CRS = "EPSG:4267"
_AK_ALBERS_CRS = "EPSG:3338"

_MCF_TO_E3M3 = units.volume_factor("mcf", "e3m3")
_MIN_VALID_YEAR = 1919
_POST2000_START_YEAR = 2000

# Bounding box for Alaska (including Aleutians up to 180W) to filter NAD 27 typos.
_AK_MIN_LAT = 48.0
_AK_MAX_LAT = 74.0
_AK_MIN_LON = -180.0
_AK_MAX_LON = -129.0

_PROD_COLUMNS: list[str] = [
    "Api",
    "WellName",
    "OperatorName",
    "AreaName",
    "FieldName",
    "ReportDate",
    "OilProduced",
    "GasProduced",
    "WaterProduced",
]

_INJ_COLUMNS: list[str] = [
    "Api",
    "WellName",
    "OperatorName",
    "AreaName",
    "FieldName",
    "ReportDate",
    "LiquidVolume",
    "GasVolume",
]

_NGL_COLUMNS: list[str] = [
    "OperatorName",
    "AreaName",
    "FieldName",
    "ReportDate",
    "NglProduced",
]

_WELL_ENV_COLUMNS: list[str] = ["Api", "Offshore"]

_WELL_GEO_COLUMNS: list[str] = [
    "Api",
    "WellName",
    "OperatorName",
    "AreaName",
    "FieldName",
    "CurrentStatus",
    "SpudDate",
    "CompletionDate",
    "Offshore",
    "Wh_ReportedLatitude",
    "Wh_ReportedLongitude",
    "Wh_ReportedLatitude83",
    "Wh_ReportedLongitude83",
    "Wh_CalculatedLatitude83",
    "Wh_CalculatedLongitude83",
]

_BASIN_MAP: dict[str, str] = {
    "ARCTIC SLOPE": "North Slope",
    "NORTH SLOPE": "North Slope",
    "NS": "North Slope",
    "ARCTIC OCEAN, ST.": "North Slope",
    "ARCTIC OCEAN, FED.": "North Slope",
    "COOK INLET BASIN": "Cook Inlet",
    "COOK INLET": "Cook Inlet",
    "CI": "Cook Inlet",
    "ARCTIC FOOTHILLS": "Arctic Foothills",
    "GULF OF AK BASIN": "Gulf of Alaska",
    "YUKON FLATS BASIN": "Yukon Flats",
    "ALASKA PENIN SE": "Alaska Peninsula",
    "COPPER RIVER BASIN": "Copper River",
    "BERING SEA, FED.": "Bering Sea",
}

_FIELD_DISPLAY_NAMES: dict[str, str] = {
    "PT THOMSON": "Point Thomson",
    "GRANITE PT": "Granite Point",
    "W MCARTHUR RIV": "West McArthur River",
    "KENAI C.L.U.": "Kenai Cannery Loop",
    "W FORELAND": "West Foreland",
    "W FORK": "West Fork",
    "MCARTHUR RIVER": "McArthur River",
}

# Reconcile ADNR UnitName (normalized) -> AOGCC FieldName key (normalized).
_UNIT_TO_FIELD_ID: dict[str, str] = {
    "GRANITE POINT": "GRANITE PT",
    "POINT THOMSON": "PT THOMSON",
    "WEST MCARTHUR RIVER": "W MCARTHUR RIV",
    "REDOUBT": "REDOUBT SHOAL",
    "CANNERY LOOP": "KENAI C.L.U.",
    "COSMOPOLITAN": "HANSEN",
    "DUCK ISLAND": "ENDICOTT",
}

_OFFSHORE_AREAS = frozenset({"ARCTIC OCEAN, ST.", "ARCTIC OCEAN, FED.", "BERING SEA, FED."})


def _normalize_basin(value: object) -> str | None:
    if value is None or pd.isna(value):  # type: ignore[arg-type]
        return None
    key = schema.normalize_key(str(value))
    if not key or key == "UNKNOWN":
        return None
    return _BASIN_MAP.get(key, str(value).strip().title())


def _normalize_field_id(value: object) -> str:
    if value is None or pd.isna(value):  # type: ignore[arg-type]
        return ""
    raw = str(value).strip()
    if not raw or raw.startswith("*"):
        return ""
    key = schema.normalize_key(raw)
    return "" if key == "UNKNOWN" else key


def _format_field_name(field_id: str) -> str:
    if not field_id:
        return ""
    if field_id in _FIELD_DISPLAY_NAMES:
        return _FIELD_DISPLAY_NAMES[field_id]
    return field_id.title()


def _parse_report_dates(series: pd.Series, *, min_year: int = _MIN_VALID_YEAR) -> pd.Series:
    text = series.astype("string").str.strip()
    parsed = pd.to_datetime(text, format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    missing = parsed.isna() & text.notna() & (text != "")
    if missing.any():
        parsed.loc[missing] = pd.to_datetime(text.loc[missing], errors="coerce")
    parsed = parsed.mask(parsed.dt.year < min_year)
    return parsed.dt.to_period("M").dt.to_timestamp()


def _parse_iso_dates(series: pd.Series) -> pd.Series:
    text = series.astype("string").str.strip()
    parsed = pd.to_datetime(text, format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    missing = parsed.isna() & text.notna() & (text != "")
    if missing.any():
        parsed.loc[missing] = pd.to_datetime(text.loc[missing], errors="coerce")
    parsed = parsed.mask(parsed.dt.year < 1900)
    return parsed.dt.strftime("%Y-%m-%d").astype("string")


def _read_xlsx_bytes(data: bytes, usecols: list[str] | None = None) -> pd.DataFrame:
    reader = fastexcel.read_excel(data)
    if not reader.sheet_names:
        return pd.DataFrame()
    if usecols is not None:
        header_sheet = reader.load_sheet(0, n_rows=0)
        avail = {c.name for c in header_sheet.available_columns()}
        present = [c for c in usecols if c in avail]
        if not present:
            return pd.DataFrame()
        sheet = reader.load_sheet(0, use_columns=present, dtypes="string")
    else:
        sheet = reader.load_sheet(0, dtypes="string")
    return sheet.to_pandas()


def _is_xlsx_bytes(data: bytes) -> bool:
    if not data.startswith(b"PK"):
        return False
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return "xl/workbook.xml" in zf.namelist()


def _detect_standalone_xlsx_kind(data: bytes) -> str:
    reader = fastexcel.read_excel(data)
    cols = (
        {c.name for c in reader.load_sheet(0, n_rows=0).available_columns()}
        if reader.sheet_names
        else set()
    )
    if "OilProduced" in cols:
        return "wellproduction.xlsx"
    if "LiquidVolume" in cols:
        return "wellinjection.xlsx"
    if "NglProduced" in cols:
        return "naturalgasliquid.xlsx"
    if "Wh_CalculatedLatitude83" in cols or "Wh_ReportedLatitude" in cols:
        return "wells.xlsx"
    raise ValueError(f"us-ak: unrecognized AOGCC workbook columns: {sorted(cols)[:10]}")


def _read_raw_bytes(raw: base.RawFile) -> bytes:
    if isinstance(raw, (str, Path)):
        return Path(raw).read_bytes()
    return raw.read()


def _extract_xlsx_members(raw: base.RawFile) -> dict[str, bytes]:
    data = _read_raw_bytes(raw)
    if not data.startswith(b"PK"):
        raise ValueError("us-ak: expected an AOGCC .zip archive or .xlsx workbook")
    if _is_xlsx_bytes(data):
        return {_detect_standalone_xlsx_kind(data): data}
    members: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if name.lower().endswith(".xlsx"):
                members[Path(name).name.lower()] = zf.read(name)
    if not members:
        raise ValueError("us-ak: no .xlsx members found in zip archive")
    return members


def _days_in_period_array(periods: pd.Series) -> np.ndarray:
    return periods.dt.days_in_month.to_numpy(dtype=np.float64)


def _clean_text_col(series: pd.Series) -> pd.Series:
    cleaned = series.astype("string").str.strip()
    return cleaned.mask(cleaned == "", pd.NA)


def _sum_preserving_nulls(series: pd.Series) -> float:
    if series.isna().all():
        return float("nan")
    return float(series.sum(min_count=1))


def _parse_well_prod_frame(df: pd.DataFrame, *, min_year: int = _MIN_VALID_YEAR) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()
    periods = _parse_report_dates(df["ReportDate"], min_year=min_year)
    api = _clean_text_col(df["Api"])
    oil = base.coerce_rates(df["OilProduced"], "us-ak OilProduced")
    gas = base.coerce_rates(df["GasProduced"], "us-ak GasProduced")
    water = base.coerce_rates(df["WaterProduced"], "us-ak WaterProduced")
    keep = (
        api.notna()
        & periods.notna()
        & (oil.fillna(0.0).ne(0.0) | gas.fillna(0.0).ne(0.0) | water.fillna(0.0).ne(0.0))
    )
    if not keep.any():
        return pd.DataFrame()

    field_ids = df.loc[keep, "FieldName"].map(_normalize_field_id)
    work = pd.DataFrame(
        {
            "entity_id": api.loc[keep].to_numpy(),
            "field_id": field_ids.to_numpy(),
            "period": periods.loc[keep].to_numpy(),
            "entity_name": _clean_text_col(df.loc[keep, "WellName"]).to_numpy(),
            "operator": _clean_text_col(df.loc[keep, "OperatorName"]).to_numpy(),
            "area_raw": _clean_text_col(df.loc[keep, "AreaName"]).to_numpy(),
            "oil_vol": oil.loc[keep].to_numpy(dtype=np.float64),
            "gas_vol": gas.loc[keep].to_numpy(dtype=np.float64),
            "water_vol": water.loc[keep].to_numpy(dtype=np.float64),
        }
    )
    return work.groupby(["entity_id", "field_id", "period"], as_index=False, sort=False).agg(
        entity_name=("entity_name", "first"),
        operator=("operator", "first"),
        area_raw=("area_raw", "first"),
        oil_vol=("oil_vol", _sum_preserving_nulls),
        gas_vol=("gas_vol", _sum_preserving_nulls),
        water_vol=("water_vol", _sum_preserving_nulls),
    )


def _parse_well_inj_frame(df: pd.DataFrame, *, min_year: int = _MIN_VALID_YEAR) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()
    periods = _parse_report_dates(df["ReportDate"], min_year=min_year)
    api = _clean_text_col(df["Api"])
    liq = base.coerce_rates(df["LiquidVolume"], "us-ak LiquidVolume")
    gas = base.coerce_rates(df["GasVolume"], "us-ak GasVolume")
    keep = api.notna() & periods.notna() & (liq.fillna(0.0).ne(0.0) | gas.fillna(0.0).ne(0.0))
    if not keep.any():
        return pd.DataFrame()

    field_ids = df.loc[keep, "FieldName"].map(_normalize_field_id)
    work = pd.DataFrame(
        {
            "entity_id": api.loc[keep].to_numpy(),
            "field_id": field_ids.to_numpy(),
            "period": periods.loc[keep].to_numpy(),
            "entity_name": _clean_text_col(df.loc[keep, "WellName"]).to_numpy(),
            "operator": _clean_text_col(df.loc[keep, "OperatorName"]).to_numpy(),
            "area_raw": _clean_text_col(df.loc[keep, "AreaName"]).to_numpy(),
            "water_inj_vol": liq.loc[keep].to_numpy(dtype=np.float64),
            "gas_inj_vol": gas.loc[keep].to_numpy(dtype=np.float64),
        }
    )
    return work.groupby(["entity_id", "field_id", "period"], as_index=False, sort=False).agg(
        entity_name=("entity_name", "first"),
        operator=("operator", "first"),
        area_raw=("area_raw", "first"),
        water_inj_vol=("water_inj_vol", _sum_preserving_nulls),
        gas_inj_vol=("gas_inj_vol", _sum_preserving_nulls),
    )


def _extract_env_lookup(wells_bytes: bytes | None) -> dict[str, str]:
    if wells_bytes is None:
        return {}
    wdf = _read_xlsx_bytes(wells_bytes, usecols=_WELL_ENV_COLUMNS)
    if wdf.empty or "Api" not in wdf.columns or "Offshore" not in wdf.columns:
        return {}
    apis = _clean_text_col(wdf["Api"])
    off = _clean_text_col(wdf["Offshore"]).str.lower()
    lookup: dict[str, str] = {}
    for api_val, off_val in zip(apis, off, strict=True):
        if pd.isna(api_val):
            continue
        lookup[str(api_val)] = "offshore" if str(off_val) == "yes" else "onshore"
    return lookup


def _resolve_environment(
    entity_ids: pd.Series,
    area_raw: pd.Series,
    env_lookup: dict[str, str],
) -> pd.Series:
    result: list[str] = []
    for eid, area in zip(entity_ids, area_raw, strict=True):
        key = str(eid)
        if key in env_lookup:
            result.append(env_lookup[key])
        else:
            area_key = schema.normalize_key(None if pd.isna(area) else str(area))
            result.append("offshore" if area_key in _OFFSHORE_AREAS else "onshore")
    return pd.Series(result, dtype="string")


def _coalesce_merged_frames(prod_df: pd.DataFrame, inj_df: pd.DataFrame) -> pd.DataFrame:
    if prod_df.empty:
        merged = inj_df.copy()
        for col in ("oil_vol", "gas_vol", "water_vol"):
            merged[col] = np.nan
        return merged
    if inj_df.empty:
        merged = prod_df.copy()
        for col in ("water_inj_vol", "gas_inj_vol"):
            merged[col] = np.nan
        return merged

    merged = prod_df.merge(
        inj_df,
        on=["entity_id", "field_id", "period"],
        how="outer",
        suffixes=("_p", "_i"),
    )
    for col in ("entity_name", "operator", "area_raw"):
        merged[col] = merged[f"{col}_p"].combine_first(merged[f"{col}_i"])
        merged = merged.drop(columns=[f"{col}_p", f"{col}_i"])
    return merged


def _build_well_table(
    prod_df: pd.DataFrame,
    inj_df: pd.DataFrame,
    env_lookup: dict[str, str],
) -> pa.Table:
    if prod_df.empty and inj_df.empty:
        return schema.empty_production()
    merged = _coalesce_merged_frames(prod_df, inj_df)
    days = _days_in_period_array(merged["period"])
    rates: dict[str, pd.Series] = {
        "oil_prod": pd.Series(merged["oil_vol"].to_numpy(dtype=np.float64) / days),
        "gas_prod": pd.Series(merged["gas_vol"].to_numpy(dtype=np.float64) * _MCF_TO_E3M3 / days),
        "water_prod": pd.Series(merged["water_vol"].to_numpy(dtype=np.float64) / days),
        "water_inj": pd.Series(merged["water_inj_vol"].to_numpy(dtype=np.float64) / days),
        "gas_inj": pd.Series(
            merged["gas_inj_vol"].to_numpy(dtype=np.float64) * _MCF_TO_E3M3 / days
        ),
    }
    entity_name = merged["entity_name"].fillna(merged["entity_id"])
    field_name = merged["field_id"].map(lambda fid: _format_field_name(str(fid)) or None)
    basin = merged["area_raw"].map(_normalize_basin)
    environment = _resolve_environment(merged["entity_id"], merged["area_raw"], env_lookup)
    return base.build_production_table(
        source="us-ak",
        entity_type=schema.EntityType.WELL,
        entity_id=merged["entity_id"],
        entity_name=entity_name,
        period=merged["period"],
        rates=rates,
        field_id=merged["field_id"],
        field_name=field_name,
        basin=basin,
        region=pd.Series(["Alaska"] * len(merged), dtype="string"),
        environment=environment,
        operator=merged["operator"],
    )


def _parse_ngl_table(df: pd.DataFrame, *, min_year: int = _MIN_VALID_YEAR) -> pa.Table:
    if df.empty:
        return schema.empty_production()
    periods = _parse_report_dates(df["ReportDate"], min_year=min_year)
    ngl = base.coerce_rates(df["NglProduced"], "us-ak NglProduced").fillna(0.0)
    field_ids = df["FieldName"].map(_normalize_field_id)
    keep = periods.notna() & (field_ids != "") & (ngl > 0.0)
    if not keep.any():
        return schema.empty_production()

    work = pd.DataFrame(
        {
            "field_id": field_ids.loc[keep].to_numpy(),
            "period": periods.loc[keep].to_numpy(),
            "operator": _clean_text_col(df.loc[keep, "OperatorName"]).to_numpy(),
            "area_raw": _clean_text_col(df.loc[keep, "AreaName"]).to_numpy(),
            "ngl_vol": ngl.loc[keep].to_numpy(dtype=np.float64),
        }
    )
    agg = work.groupby(["field_id", "period"], as_index=False, sort=False).agg(
        operator=("operator", "first"),
        area_raw=("area_raw", "first"),
        ngl_vol=("ngl_vol", "sum"),
    )
    days = _days_in_period_array(agg["period"])
    field_names = agg["field_id"].map(_format_field_name)
    basin = agg["area_raw"].map(_normalize_basin)
    environment = pd.Series(
        [
            "offshore"
            if schema.normalize_key(None if pd.isna(area) else str(area)) in _OFFSHORE_AREAS
            else "onshore"
            for area in agg["area_raw"]
        ],
        dtype="string",
    )
    return base.build_production_table(
        source="us-ak",
        entity_type=schema.EntityType.FIELD,
        entity_id=agg["field_id"],
        entity_name=field_names,
        period=agg["period"],
        rates={"ngl_prod": pd.Series(agg["ngl_vol"].to_numpy(dtype=np.float64) / days)},
        field_id=agg["field_id"],
        field_name=field_names,
        basin=basin,
        region=pd.Series(["Alaska"] * len(agg), dtype="string"),
        environment=environment,
        operator=agg["operator"],
    )


def _combine_prod_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    non_empty = [f for f in frames if not f.empty]
    if not non_empty:
        return pd.DataFrame()
    if len(non_empty) == 1:
        return non_empty[0]
    combined = pd.concat(non_empty, ignore_index=True)
    return combined.groupby(["entity_id", "field_id", "period"], as_index=False, sort=False).agg(
        entity_name=("entity_name", "first"),
        operator=("operator", "first"),
        area_raw=("area_raw", "first"),
        oil_vol=("oil_vol", "sum"),
        gas_vol=("gas_vol", "sum"),
        water_vol=("water_vol", "sum"),
    )


def _concat_non_empty_tables(tables: list[pa.Table]) -> pa.Table:
    non_empty = [t for t in tables if t.num_rows > 0]
    if not non_empty:
        return schema.empty_production()
    if len(non_empty) == 1:
        return non_empty[0]
    return schema.validate_production(pa.concat_tables(non_empty))


def _bundle_min_year(members: dict[str, bytes]) -> int:
    has_post2000 = any("wellproductionpost2000" in name for name in members)
    has_pre2000 = any("wellproductionpre2000" in name for name in members)
    # The post-2000 bundle carries wellinjection/naturalgasliquid across all years;
    # clamp to 2000+ unless pre-2000 production is also present so injection-only rows
    # never overwrite pre-2000 oil/gas/water columns during a --recent refresh.
    return _POST2000_START_YEAR if (has_post2000 and not has_pre2000) else _MIN_VALID_YEAR


def _parse_aogcc_production(raw: base.RawFile) -> pa.Table:
    members = _extract_xlsx_members(raw)
    min_year = _bundle_min_year(members)
    prod_frames: list[pd.DataFrame] = []
    inj_frames: list[pd.DataFrame] = []
    ngl_tables: list[pa.Table] = []
    wells_bytes: bytes | None = None

    for name, payload in sorted(members.items()):
        if "wellproduction" in name:
            prod_frames.append(
                _parse_well_prod_frame(
                    _read_xlsx_bytes(payload, usecols=_PROD_COLUMNS), min_year=min_year
                )
            )
        elif "wellinjection" in name:
            inj_frames.append(
                _parse_well_inj_frame(
                    _read_xlsx_bytes(payload, usecols=_INJ_COLUMNS), min_year=min_year
                )
            )
        elif "naturalgasliquid" in name:
            ngl_tables.append(
                _parse_ngl_table(_read_xlsx_bytes(payload, usecols=_NGL_COLUMNS), min_year=min_year)
            )
        elif name == "wells.xlsx":
            wells_bytes = payload

    prod_df = _combine_prod_frames(prod_frames)
    non_empty_inj = [f for f in inj_frames if not f.empty]
    inj_df = pd.concat(non_empty_inj, ignore_index=True) if non_empty_inj else pd.DataFrame()
    well_table = _build_well_table(prod_df, inj_df, _extract_env_lookup(wells_bytes))
    return _concat_non_empty_tables([well_table, *ngl_tables])


def _valid_ak_mask(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    return (
        np.isfinite(lon)
        & np.isfinite(lat)
        & (lon != 0.0)
        & (lat != 0.0)
        & (lat >= _AK_MIN_LAT)
        & (lat <= _AK_MAX_LAT)
        & (lon >= _AK_MIN_LON)
        & (lon <= _AK_MAX_LON)
    )


def _extract_well_points_wgs84(df: pd.DataFrame) -> gpd.GeoSeries:
    n = len(df)
    lon83_rep = pd.to_numeric(df.get("Wh_ReportedLongitude83"), errors="coerce").to_numpy(
        dtype=np.float64
    )
    lat83_rep = pd.to_numeric(df.get("Wh_ReportedLatitude83"), errors="coerce").to_numpy(
        dtype=np.float64
    )
    lon83_calc = pd.to_numeric(df.get("Wh_CalculatedLongitude83"), errors="coerce").to_numpy(
        dtype=np.float64
    )
    lat83_calc = pd.to_numeric(df.get("Wh_CalculatedLatitude83"), errors="coerce").to_numpy(
        dtype=np.float64
    )
    lon27 = pd.to_numeric(df.get("Wh_ReportedLongitude"), errors="coerce").to_numpy(
        dtype=np.float64
    )
    lat27 = pd.to_numeric(df.get("Wh_ReportedLatitude"), errors="coerce").to_numpy(dtype=np.float64)

    m83_rep = _valid_ak_mask(lon83_rep, lat83_rep)
    m83_calc = ~m83_rep & _valid_ak_mask(lon83_calc, lat83_calc)
    m83 = m83_rep | m83_calc
    m27 = ~m83 & _valid_ak_mask(lon27, lat27)

    geoms: list[Any] = [None] * n
    if m83.any():
        lon83 = np.where(m83_rep, lon83_rep, lon83_calc)[m83]
        lat83 = np.where(m83_rep, lat83_rep, lat83_calc)[m83]
        pts83 = gpd.GeoSeries(shapely.points(lon83, lat83), crs=_NAD83_CRS).to_crs(schema.GEO_CRS)
        for idx, pt in zip(np.flatnonzero(m83), pts83, strict=True):
            geoms[int(idx)] = pt
    if m27.any():
        pts27 = gpd.GeoSeries(shapely.points(lon27[m27], lat27[m27]), crs=_NAD27_CRS).to_crs(
            schema.GEO_CRS
        )
        for idx, pt in zip(np.flatnonzero(m27), pts27, strict=True):
            geoms[int(idx)] = pt
    return gpd.GeoSeries(geoms, crs=schema.GEO_CRS)


def _read_wells_dataframe(paths: list[Path]) -> pd.DataFrame:
    for path in paths:
        lower = path.name.lower()
        if "well" not in lower:
            continue
        members = _extract_xlsx_members(path)
        if "wells.xlsx" in members:
            return _read_xlsx_bytes(members["wells.xlsx"], usecols=_WELL_GEO_COLUMNS)
    raise ValueError("us-ak: no wells.zip or wells.xlsx file provided")


def _parse_wells(paths: list[Path]) -> gpd.GeoDataFrame:
    df = _read_wells_dataframe(paths)
    if df.empty:
        return schema.empty_geo(schema.GeoKind.WELLS)
    api = _clean_text_col(df["Api"])
    df = df.loc[api.notna()].copy()
    df["Api"] = api.loc[api.notna()]
    df = df.drop_duplicates(subset=["Api"], keep="first").reset_index(drop=True)

    field_ids = df["FieldName"].map(_normalize_field_id)
    field_ids_nullable = field_ids.mask(field_ids == "", pd.NA)
    field_names = field_ids.map(lambda fid: _format_field_name(str(fid)) if fid else pd.NA)
    off = _clean_text_col(df["Offshore"]).str.lower()
    env = off.map(lambda v: "offshore" if str(v) == "yes" else "onshore")

    out = pd.DataFrame(
        {
            "source": "us-ak",
            "well_id": df["Api"],
            "well_name": _clean_text_col(df["WellName"]).fillna(df["Api"]),
            "field_id": field_ids_nullable,
            "field_name": field_names,
            "basin": df["AreaName"].map(_normalize_basin),
            "region": "Alaska",
            "environment": env,
            "operator": _clean_text_col(df["OperatorName"]),
            "status": _clean_text_col(df["CurrentStatus"]),
            "spud_date": _parse_iso_dates(df["SpudDate"]),
            "completion_date": _parse_iso_dates(df["CompletionDate"]),
        }
    )
    geoms = _extract_well_points_wgs84(df)
    gdf = gpd.GeoDataFrame(out, geometry=geoms, crs=schema.GEO_CRS)
    return geo.prepare_geo(gdf, schema.GeoKind.WELLS, crs=schema.GEO_CRS)


def _map_unit_to_field_id(unit_name: object) -> str:
    key = schema.normalize_key(None if pd.isna(unit_name) else str(unit_name))  # type: ignore[arg-type]
    if not key:
        return ""
    if key.endswith(" UNIT"):
        key = key.removesuffix(" UNIT").strip()
    return _UNIT_TO_FIELD_ID.get(key, key)


def _map_pa_to_field_id(unit_name: object, pa_name: object) -> str:
    pa_key = schema.normalize_key(None if pd.isna(pa_name) else str(pa_name))  # type: ignore[arg-type]
    unit_key = schema.normalize_key(None if pd.isna(unit_name) else str(unit_name))  # type: ignore[arg-type]
    if pa_key.startswith("MCARTHUR RIVER"):
        return "MCARTHUR RIVER"
    if pa_key.startswith("WHISKEY GULCH"):
        return "WHISKEY GULCH"
    if unit_key.startswith("BIRCH HILL"):
        return "BIRCH HILL"
    return ""


def _dissolve_polygon_rows(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    if gdf.empty:
        return gdf
    work = gdf.copy()
    if work.crs is None:
        work = work.set_crs(schema.GEO_CRS)
    elif work.crs.to_epsg() != 4326:
        work = work.to_crs(schema.GEO_CRS)
    invalid = work.geometry.notna() & ~work.geometry.is_valid
    if invalid.any():
        work.loc[invalid, "geometry"] = work.loc[invalid, "geometry"].make_valid()
    dissolved = work.dissolve(by="field_id", as_index=False, aggfunc="first")
    projected = dissolved.to_crs(_AK_ALBERS_CRS)
    dissolved["area_km2"] = (projected.geometry.area / 1e6).astype("float32")
    return dissolved


def _build_units_fields(units_path: Path) -> gpd.GeoDataFrame:
    gdf = gpd.read_file(units_path)
    if gdf.empty:
        return gpd.GeoDataFrame(columns=["field_id", "geometry"], crs=schema.GEO_CRS)
    field_ids = gdf["UnitName"].map(_map_unit_to_field_id)
    keep = (field_ids != "") & gdf.geometry.notna()
    sub = gdf.loc[keep].copy()
    sub["field_id"] = field_ids.loc[keep].to_numpy()
    sub["field_code"] = _clean_text_col(sub["UnitCode"]) if "UnitCode" in sub.columns else pd.NA
    sub["field_name"] = sub["field_id"].map(_format_field_name)
    sub["basin"] = sub["Region"].map(_normalize_basin) if "Region" in sub.columns else pd.NA
    op_col = (
        "UnitOperator"
        if "UnitOperator" in sub.columns
        else ("Operator" if "Operator" in sub.columns else None)
    )
    sub["operator"] = _clean_text_col(sub[op_col]) if op_col is not None else pd.NA
    sub["status"] = _clean_text_col(sub["Status"]) if "Status" in sub.columns else pd.NA
    cols = ["field_id", "field_code", "field_name", "basin", "operator", "status", "geometry"]
    return _dissolve_polygon_rows(gpd.GeoDataFrame(sub[cols], geometry="geometry", crs=sub.crs))


def _build_pa_fields(pa_path: Path, existing_ids: set[str]) -> gpd.GeoDataFrame:
    gdf = gpd.read_file(pa_path)
    if gdf.empty:
        return gpd.GeoDataFrame(columns=["field_id", "geometry"], crs=schema.GEO_CRS)
    field_ids = [
        _map_pa_to_field_id(u, p) for u, p in zip(gdf["UnitName"], gdf["PAName"], strict=True)
    ]
    sub = gdf.copy()
    sub["field_id"] = field_ids
    keep = (sub["field_id"] != "") & ~sub["field_id"].isin(existing_ids) & sub.geometry.notna()
    sub = sub.loc[keep].copy()
    if sub.empty:
        return gpd.GeoDataFrame(columns=["field_id", "geometry"], crs=schema.GEO_CRS)
    sub["field_code"] = _clean_text_col(sub["PACode"]) if "PACode" in sub.columns else pd.NA
    sub["field_name"] = sub["field_id"].map(_format_field_name)
    sub["basin"] = sub["Region"].map(_normalize_basin) if "Region" in sub.columns else pd.NA
    sub["operator"] = pd.NA
    sub["status"] = _clean_text_col(sub["Status"]) if "Status" in sub.columns else pd.NA
    cols = ["field_id", "field_code", "field_name", "basin", "operator", "status", "geometry"]
    return _dissolve_polygon_rows(gpd.GeoDataFrame(sub[cols], geometry="geometry", crs=sub.crs))


def _well_field_metadata(wells_path: Path | None) -> pd.DataFrame:
    if wells_path is None:
        return pd.DataFrame()
    members = _extract_xlsx_members(wells_path)
    payload = members.get("wells.xlsx")
    if payload is None:
        return pd.DataFrame()
    wdf = _read_xlsx_bytes(payload, usecols=["FieldName", "AreaName", "OperatorName", "Offshore"])
    if wdf.empty:
        return pd.DataFrame()
    fids = wdf["FieldName"].map(_normalize_field_id)
    keep = fids != ""
    if not keep.any():
        return pd.DataFrame()
    work = pd.DataFrame(
        {
            "field_id": fids.loc[keep].to_numpy(),
            "basin": wdf.loc[keep, "AreaName"].map(_normalize_basin).to_numpy(),
            "operator": _clean_text_col(wdf.loc[keep, "OperatorName"]).to_numpy(),
            "is_offshore": (
                _clean_text_col(wdf.loc[keep, "Offshore"]).str.lower() == "yes"
            ).to_numpy(),
        }
    )
    grouped = work.groupby("field_id", as_index=False, sort=False).agg(
        basin=("basin", "first"),
        operator=("operator", "first"),
        offshore_share=("is_offshore", "mean"),
    )
    grouped["environment"] = grouped["offshore_share"].map(
        lambda share: "offshore" if float(share) >= 0.5 else "onshore"
    )
    return grouped.drop(columns=["offshore_share"])


def _locate_field_inputs(paths: list[Path]) -> tuple[Path | None, Path | None, Path | None]:
    units_path: Path | None = None
    pa_path: Path | None = None
    wells_path: Path | None = None
    for path in paths:
        lower = path.name.lower()
        if "unit" in lower and lower.endswith(".geojson"):
            units_path = path
        elif ("participating" in lower or "pa_" in lower or lower.startswith("pa.")) and (
            lower.endswith(".geojson")
        ):
            pa_path = path
        elif "well" in lower:
            wells_path = path
    return units_path, pa_path, wells_path


def _merge_well_field_metadata(
    combined: gpd.GeoDataFrame,
    well_meta: pd.DataFrame,
    existing_ids: set[str],
) -> gpd.GeoDataFrame:
    if well_meta.empty:
        combined["environment"] = pd.NA
        return combined

    meta_by_id = well_meta.set_index("field_id")
    combined["environment"] = combined["field_id"].map(meta_by_id["environment"])
    missing_op = combined["operator"].isna()
    if missing_op.any():
        combined.loc[missing_op, "operator"] = combined.loc[missing_op, "field_id"].map(
            meta_by_id["operator"]
        )
    extra_meta = well_meta.loc[~well_meta["field_id"].isin(existing_ids)].copy()
    if extra_meta.empty:
        return combined

    extra_gdf = gpd.GeoDataFrame(
        {
            "field_id": extra_meta["field_id"].to_numpy(),
            "field_code": pd.NA,
            "field_name": extra_meta["field_id"].map(_format_field_name).to_numpy(),
            "basin": extra_meta["basin"].to_numpy(),
            "operator": extra_meta["operator"].to_numpy(),
            "status": pd.NA,
            "environment": extra_meta["environment"].to_numpy(),
            "area_km2": np.nan,
        },
        geometry=gpd.GeoSeries([None] * len(extra_meta), crs=schema.GEO_CRS),
        crs=schema.GEO_CRS,
    )
    return gpd.GeoDataFrame(
        pd.concat([combined, extra_gdf], ignore_index=True),
        geometry="geometry",
        crs=schema.GEO_CRS,
    )


def _parse_fields(paths: list[Path]) -> gpd.GeoDataFrame:
    units_path, pa_path, wells_path = _locate_field_inputs(paths)
    if units_path is None:
        raise ValueError("us-ak: parse_geo(FIELDS) requires ADNR units GeoJSON")

    frames: list[gpd.GeoDataFrame] = []
    units_gdf = _build_units_fields(units_path)
    if not units_gdf.empty:
        frames.append(units_gdf)
    existing_ids = set(units_gdf["field_id"]) if not units_gdf.empty else set()

    if pa_path is not None:
        pa_gdf = _build_pa_fields(pa_path, existing_ids)
        if not pa_gdf.empty:
            frames.append(pa_gdf)
            existing_ids |= set(pa_gdf["field_id"])

    combined = (
        gpd.GeoDataFrame(
            pd.concat(frames, ignore_index=True), geometry="geometry", crs=schema.GEO_CRS
        )
        if frames
        else gpd.GeoDataFrame(
            columns=[
                "field_id",
                "field_code",
                "field_name",
                "basin",
                "operator",
                "status",
                "area_km2",
                "geometry",
            ],
            geometry="geometry",
            crs=schema.GEO_CRS,
        )
    )
    combined = _merge_well_field_metadata(combined, _well_field_metadata(wells_path), existing_ids)
    if combined.empty:
        return schema.empty_geo(schema.GeoKind.FIELDS)
    combined["source"] = "us-ak"
    combined["region"] = "Alaska"
    return geo.prepare_geo(combined, schema.GeoKind.FIELDS, crs=schema.GEO_CRS)


def _bundle_post2000_zips(client: httpx2.Client, dest: Path) -> base.DownloadResult:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
    os.close(fd)
    part = Path(tmp_name)
    try:
        with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED) as out_zf:
            for member_zip in _POST2000_MEMBER_ZIPS:
                resp = base.get_with_retry(client, f"{_BLOB_BASE}/{member_zip}")
                with zipfile.ZipFile(io.BytesIO(resp.content)) as in_zf:
                    for inner in in_zf.namelist():
                        if inner.lower().endswith(".xlsx"):
                            out_zf.writestr(Path(inner).name, in_zf.read(inner))
        part.replace(dest)
    except Exception:
        part.unlink(missing_ok=True)
        raise

    raw_bytes = dest.read_bytes()
    return base.DownloadResult(
        path=dest,
        url=_POST2000_BUNDLE_URL,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
        size_bytes=len(raw_bytes),
    )


@base.register
class UsAk(base.Source):
    """USA — Alaska connector (AOGCC Data Miner + ADNR Division of Oil & Gas)."""

    name = "us-ak"
    country = "US (AK)"
    country_code = "US"
    publisher = "AOGCC / ADNR"
    entity_type = schema.EntityType.WELL
    docs_url = _DOCS_URL
    licence = "State of Alaska Public Records"
    licence_url = _LICENCE_URL
    methodology_note = (
        "Well-level oil, gross gas, water, and water/gas injection from AOGCC Data Miner; "
        "facility-level NGL emitted as field rows. Gross North Slope gas includes reinjected gas."
    )
    web_wells = True
    search_all_wells = False

    def discover_production(
        self,
        *,
        client: httpx2.Client | None = None,
        year: int | None = None,
        environment: str | None = None,
        recent: bool = False,
    ) -> list[base.RemoteFile]:
        del client
        base.normalize_environment_filter(environment, self.name)
        current_year = datetime.now(tz=UTC).year
        if recent or (year is not None and year >= _POST2000_START_YEAR):
            return [
                base.RemoteFile(
                    url=_POST2000_BUNDLE_URL,
                    key="aogcc_post2000",
                    year_min=_POST2000_START_YEAR,
                    year_max=current_year,
                )
            ]
        return [
            base.RemoteFile(
                url=_DATA_MINER_ALL_URL,
                key="aogcc_dataminer_all",
                year_min=_MIN_VALID_YEAR,
                year_max=current_year,
            )
        ]

    def fetch_production(
        self,
        remote: base.RemoteFile,
        dest: Path,
        *,
        client: httpx2.Client,
    ) -> base.DownloadResult:
        if remote.key == "aogcc_post2000":
            return _bundle_post2000_zips(client, dest)
        return base.download_file(client, remote.url, dest)

    def parse_production(self, raw: base.RawFile) -> pa.Table:
        return _parse_aogcc_production(raw)

    def fetch_geo(
        self,
        kind: schema.GeoKind,
        dest_dir: Path,
        *,
        client: httpx2.Client | None = None,
    ) -> list[base.DownloadResult]:
        dest_dir.mkdir(parents=True, exist_ok=True)
        with base.open_client(client) as http:
            if kind is schema.GeoKind.FIELDS:
                return [
                    base.fetch_arcgis_paginated(
                        http,
                        _UNITS_GEOJSON_URL,
                        dest_dir / "adnr_units.geojson",
                        label="Alaska ADNR units",
                    ),
                    base.fetch_arcgis_paginated(
                        http,
                        _PA_GEOJSON_URL,
                        dest_dir / "adnr_participating_areas.geojson",
                        label="Alaska ADNR participating areas",
                    ),
                    base.download_file(http, _WELLS_ZIP_URL, dest_dir / "wells.zip"),
                ]
            if kind is schema.GeoKind.WELLS:
                return [base.download_file(http, _WELLS_ZIP_URL, dest_dir / "wells.zip")]
        raise NotImplementedError(
            f"us-ak does not publish geolocated {kind.value}; see {_DOCS_URL}"
        )

    def parse_geo(self, kind: schema.GeoKind, paths: list[Path]) -> gpd.GeoDataFrame:
        if kind is schema.GeoKind.FIELDS:
            return _parse_fields(paths)
        if kind is schema.GeoKind.WELLS:
            return _parse_wells(paths)
        raise NotImplementedError(
            f"us-ak does not publish geolocated {kind.value}; see {_DOCS_URL}"
        )


def parse_production(raw: base.RawFile) -> pa.Table:
    """Parse an AOGCC Data Miner ZIP archive or ``.xlsx`` workbook into canonical production."""
    return _parse_aogcc_production(raw)


def parse_fields(paths: list[Path]) -> gpd.GeoDataFrame:
    """Parse ADNR Unit & Participating Area GeoJSONs (plus optional ``wells.zip``) into fields."""
    return _parse_fields(paths)


def parse_wells(paths: list[Path]) -> gpd.GeoDataFrame:
    """Parse AOGCC ``wells.zip`` or ``wells.xlsx`` into canonical WGS84 well points."""
    return _parse_wells(paths)
