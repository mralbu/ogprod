"""Guyana - Ministry of Natural Resources (PMP) Stabroek production & spatial layers.

Guyana's Ministry of Natural Resources Petroleum Management Programme publishes
live daily Stabroek Block production and injection data via embedded Google
Sheets CSVs referenced from its public WordPress REST API
(``https://petroleum.gov.gy/wp-json/wp/v2/data-chart/{id}``):

- **Per-FPSO oil** (chart ``882``, 2019-12-20 to present): daily crude oil rate
  (``kbbl/d``) per producing FPSO/crude grade (*Liza Destiny*, *Liza Unity*,
  *Prosperity*, *ONE GUYANA / Golden Arrowhead*, and future Stabroek FPSOs),
  aggregated to calendar-day monthly average rates (``bbl/d``).
- **Block-level gas & water** (charts ``2062``, ``2063``, ``2064``): Stabroek
  Block totals for gas produced & injected (``kscf/d`` -> ``e3m3/d``) and
  produced & injected water (``kbbl/d`` -> ``bbl/d``), emitted on a single
  block-level row (``entity_id="STABROEK"``, ``field_id=""``) so country and
  basin totals include all streams without fabricating per-FPSO splits.

Geospatial layers (``fields`` and ``facilities``) are curated from official
primary sources because neither MNR nor GGMC exposes a public WFS/ArcGIS API:

- **Fields (7 Stabroek Petroleum Production Licence ringfences):** exact WGS84
  Annex A polygon vertices transcribed from each MNR Petroleum Production
  Licence PDF (Liza, Payara, Uaru, Whiptail, Hammerhead, Longtail; Yellowtail
  uses the 7 exact shared vertices from Whiptail Annex A plus its 3 southwest
  corner vertices from GGMC Block Reference Map No. 022).
- **Facilities (5 Stabroek FPSOs):** exact WGS84 moored positions from NGA
  NAVAREA IV navigational warnings (1117/26 & 1151/26, Nov 2026) and official
  nameplate/debottlenecked capacities.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import geopandas as gpd
import httpx2
import pandas as pd
import pyarrow as pa
from shapely.geometry import Point, Polygon

from ogprod import geo, schema, units
from ogprod.sources import base

_DOCS_URL = "https://petroleum.gov.gy/data-centre/"
_LICENCE_URL = "https://petroleum.gov.gy/"
_WP_CHART_BASE = "https://petroleum.gov.gy/wp-json/wp/v2/data-chart"
_BUNDLE_URL = f"{_WP_CHART_BASE}?bundle=guyana"

#: WordPress ``data-chart`` post IDs on ``petroleum.gov.gy``.
_CHART_IDS: dict[str, int] = {
    "oil_fpso": 882,
    "gas_prod": 2062,
    "gas_inj": 2063,
    "water": 2064,
}

_GSHEET_CSV_RE = re.compile(
    r"https://docs\.google\.com/spreadsheets/[^\s'\"<>]+output=csv[^\s'\"<>]*"
)

_BASIN = "Guyana-Suriname"
_REGION = "Stabroek Block"
_OPERATOR = "ExxonMobil Guyana Limited"
_ENVIRONMENT = "offshore"
_UTM_21N = "EPSG:32621"
_FIRST_YEAR = 2019

_MCF_TO_E3M3 = units.volume_factor("mcf", "e3m3")
_KBBL_TO_BBL = 1_000.0

type DmsPoint = tuple[tuple[int, int, float], tuple[int, int, float]]


@dataclass(frozen=True)
class _FpsoMapping:
    """Mapping from an upstream oil CSV column keyword to canonical IDs."""

    keywords: tuple[str, ...]
    field_id: str
    field_name: str
    facility_id: str
    facility_name: str


@dataclass(frozen=True)
class _FieldSpec:
    """Official Stabroek Petroleum Production Licence ringfence specification."""

    field_id: str
    field_code: str
    field_name: str
    status: str
    primary_fluid: str
    discovery_date: str
    production_start_date: str | None
    water_depth_m: float
    dms_ring: tuple[DmsPoint, ...]


@dataclass(frozen=True)
class _FacilitySpec:
    """Curated Stabroek FPSO specification (NAVAREA IV + ExxonMobil/MNR)."""

    facility_id: str
    facility_code: str
    facility_name: str
    fields: str
    status: str
    start_year: int
    water_depth_m: float
    oil_capacity_bpd: float
    lat: float
    lon: float


_FPSO_MAPPINGS: tuple[_FpsoMapping, ...] = (
    _FpsoMapping(
        keywords=("destiny", "liza 1", "liza_1", "liza phase 1"),
        field_id="LIZA",
        field_name="Liza",
        facility_id="LIZA_DESTINY",
        facility_name="FPSO Liza Destiny",
    ),
    _FpsoMapping(
        keywords=("unity", "liza 2", "liza_2", "liza phase 2"),
        field_id="LIZA",
        field_name="Liza",
        facility_id="LIZA_UNITY",
        facility_name="FPSO Liza Unity",
    ),
    _FpsoMapping(
        keywords=("payara", "prosperity"),
        field_id="PAYARA",
        field_name="Payara",
        facility_id="PROSPERITY",
        facility_name="FPSO Prosperity",
    ),
    _FpsoMapping(
        keywords=("golden arrowhead", "yellowtail", "one guyana"),
        field_id="YELLOWTAIL",
        field_name="Yellowtail",
        facility_id="ONE_GUYANA",
        facility_name="FPSO ONE GUYANA",
    ),
    _FpsoMapping(
        keywords=("uaru", "errea wittu"),
        field_id="UARU",
        field_name="Uaru",
        facility_id="ERREA_WITTU",
        facility_name="FPSO Errea Wittu",
    ),
    _FpsoMapping(
        keywords=("whiptail", "jaguar"),
        field_id="WHIPTAIL",
        field_name="Whiptail",
        facility_id="JAGUAR",
        facility_name="FPSO Jaguar",
    ),
    _FpsoMapping(
        keywords=("hammerhead", "essequibo"),
        field_id="HAMMERHEAD",
        field_name="Hammerhead",
        facility_id="ESSEQUIBO_1899",
        facility_name="FPSO Essequibo 1899",
    ),
    _FpsoMapping(
        keywords=("longtail",),
        field_id="LONGTAIL",
        field_name="Longtail",
        facility_id="LONGTAIL",
        facility_name="Longtail",
    ),
)

_METADATA_COLS = frozenset({"date", "date_old", "date__1", "data"})


def dms_to_decimal(degrees: int, minutes: int, seconds: float, *, negative: bool = False) -> float:
    """Convert degrees-minutes-seconds to signed decimal degrees."""
    value = abs(degrees) + minutes / 60.0 + seconds / 3600.0
    return -value if negative else value


def _polygon_from_dms(points: tuple[DmsPoint, ...]) -> Polygon:
    """Build a closed WGS84 Polygon from ``((lat_dms), (lon_dms))`` N/W vertices."""
    ring = [
        (dms_to_decimal(*lon, negative=True), dms_to_decimal(*lat, negative=False))
        for lat, lon in points
    ]
    if ring[0] != ring[-1]:
        ring.append(ring[0])
    return Polygon(ring)


# Exact Annex A coordinates (North latitude, West longitude) from MNR PPL PDFs.
_STABROEK_FIELDS: tuple[_FieldSpec, ...] = (
    # Liza Petroleum Production Licence No. 971/2017 (15 June 2017), Annex A (~386 km²).
    _FieldSpec(
        field_id="LIZA",
        field_code="PPL-971/2017",
        field_name="Liza",
        status="Producing",
        primary_fluid="Oil",
        discovery_date="2015-05-01",
        production_start_date="2019-12-20",
        water_depth_m=1700.0,
        dms_ring=(
            ((8, 14, 0.62628), (56, 52, 3.35892)),
            ((8, 3, 0.91836), (56, 52, 3.57528)),
            ((7, 57, 35.02584), (57, 1, 49.42740)),
            ((8, 9, 58.52448), (57, 1, 49.48284)),
        ),
    ),
    # Payara Petroleum Production Licence (Sept 2020), Schedule / Annex A (~279.6 km²).
    _FieldSpec(
        field_id="PAYARA",
        field_code="PPL-PAYARA",
        field_name="Payara",
        status="Producing",
        primary_fluid="Oil",
        discovery_date="2017-01-01",
        production_start_date="2023-11-14",
        water_depth_m=2000.0,
        dms_ring=(
            ((8, 9, 58.52448), (57, 1, 49.48284)),
            ((8, 20, 27.49200), (57, 3, 39.04200)),
            ((8, 20, 27.47700), (56, 55, 1.67100)),
            ((8, 14, 0.62628), (56, 52, 3.35892)),
        ),
    ),
    # Yellowtail PPL (April 2022): 7 exact shared vertices from Whiptail PPL Annex A
    # (Points 1-7) + 3 SW corner vertices from GGMC Block Reference Map No. 022.
    _FieldSpec(
        field_id="YELLOWTAIL",
        field_code="PPL-YELLOWTAIL",
        field_name="Yellowtail",
        status="Producing",
        primary_fluid="Oil",
        discovery_date="2019-04-01",
        production_start_date="2025-08-08",
        water_depth_m=1800.0,
        dms_ring=(
            ((7, 51, 4.04585), (56, 43, 34.89075)),
            ((7, 52, 47.39883), (56, 41, 11.63524)),
            ((8, 0, 52.85986), (56, 37, 44.09947)),
            ((8, 4, 49.07693), (56, 40, 43.94785)),
            ((8, 4, 56.25090), (56, 43, 10.38824)),
            ((8, 2, 43.14693), (56, 44, 46.37168)),
            ((7, 54, 46.19572), (56, 46, 3.03305)),
            ((7, 52, 55.0), (56, 46, 15.0)),
            ((7, 51, 20.0), (56, 45, 55.0)),
            ((7, 50, 35.0), (56, 44, 30.0)),
        ),
    ),
    # Uaru Petroleum Production Licence (27 April 2023), Schedule p.47 (~468 km²).
    _FieldSpec(
        field_id="UARU",
        field_code="PPL-UARU",
        field_name="Uaru",
        status="Producing",
        primary_fluid="Oil",
        discovery_date="2020-01-01",
        production_start_date="2026-11-16",
        water_depth_m=1750.0,
        dms_ring=(
            ((8, 15, 43.22685), (56, 50, 41.78567)),
            ((8, 10, 16.48950), (56, 45, 46.03725)),
            ((8, 8, 9.04461), (56, 45, 38.89144)),
            ((8, 7, 40.10180), (56, 45, 49.42408)),
            ((8, 6, 45.45246), (56, 45, 36.19183)),
            ((8, 6, 20.63904), (56, 45, 36.20654)),
            ((8, 5, 13.57667), (56, 46, 8.44334)),
            ((8, 4, 50.24321), (56, 46, 34.79931)),
            ((7, 55, 33.19110), (56, 49, 4.83484)),
            ((7, 55, 33.30008), (56, 54, 40.32245)),
            ((7, 54, 4.43192), (56, 55, 16.35551)),
            ((7, 54, 4.45851), (56, 59, 39.65571)),
            ((7, 59, 19.85284), (56, 58, 40.99584)),
            ((8, 3, 0.91836), (56, 52, 3.57528)),
            ((8, 14, 0.62628), (56, 52, 3.35892)),
        ),
    ),
    # Whiptail Petroleum Production Licence (11 April 2024), Schedule pp.53-54 (~360.8 km²).
    _FieldSpec(
        field_id="WHIPTAIL",
        field_code="PPL-WHIPTAIL",
        field_name="Whiptail",
        status="Development",
        primary_fluid="Oil",
        discovery_date="2021-07-01",
        production_start_date=None,
        water_depth_m=1850.0,
        dms_ring=(
            ((7, 51, 4.04585), (56, 43, 34.89075)),
            ((7, 52, 47.39883), (56, 41, 11.63524)),
            ((8, 0, 52.85986), (56, 37, 44.09947)),
            ((8, 4, 49.07693), (56, 40, 43.94785)),
            ((8, 4, 56.25090), (56, 43, 10.38824)),
            ((8, 2, 43.14693), (56, 44, 46.37168)),
            ((7, 54, 46.19572), (56, 46, 3.03305)),
            ((7, 55, 56.72860), (56, 48, 58.49646)),
            ((8, 4, 50.24321), (56, 46, 34.79931)),
            ((8, 5, 13.57667), (56, 46, 8.44334)),
            ((8, 6, 20.63904), (56, 45, 36.20654)),
            ((8, 6, 45.45246), (56, 45, 36.19183)),
            ((8, 7, 26.04912), (56, 45, 46.02145)),
            ((8, 5, 18.59648), (56, 40, 21.68745)),
            ((8, 0, 12.05448), (56, 32, 46.77173)),
            ((7, 56, 59.69178), (56, 33, 52.00200)),
            ((7, 56, 58.20238), (56, 35, 25.18841)),
            ((7, 53, 46.18147), (56, 36, 59.15817)),
            ((7, 52, 9.68564), (56, 37, 21.66194)),
            ((7, 50, 17.38483), (56, 36, 47.54979)),
            ((7, 49, 9.48954), (56, 38, 9.19239)),
            ((7, 46, 55.84673), (56, 39, 55.06683)),
            ((7, 47, 55.84673), (56, 40, 40.09666)),
        ),
    ),
    # Hammerhead Petroleum Production Licence (22 Sept 2025), Schedule p.52 (~156.39 km²).
    _FieldSpec(
        field_id="HAMMERHEAD",
        field_code="PPL-HAMMERHEAD",
        field_name="Hammerhead",
        status="Development",
        primary_fluid="Oil",
        discovery_date="2018-08-01",
        production_start_date=None,
        water_depth_m=1150.0,
        dms_ring=(
            ((7, 59, 56.10), (57, 3, 32.26)),
            ((7, 58, 51.72), (57, 2, 45.29)),
            ((7, 56, 30.70), (57, 2, 56.38)),
            ((7, 52, 14.02), (57, 7, 18.83)),
            ((7, 52, 30.53), (57, 10, 0.00)),
            ((7, 58, 18.16), (57, 10, 0.00)),
            ((8, 0, 53.18), (57, 7, 33.64)),
            ((8, 0, 43.39), (57, 5, 56.12)),
        ),
    ),
    # Longtail Petroleum Production Licence (12 Nov 2026), Schedule pp.64-65 (~675.82 km²).
    _FieldSpec(
        field_id="LONGTAIL",
        field_code="PPL-LONGTAIL",
        field_name="Longtail",
        status="Development",
        primary_fluid="Gas / Condensate",
        discovery_date="2018-06-01",
        production_start_date=None,
        water_depth_m=1900.0,
        dms_ring=(
            ((8, 2, 36.77), (56, 33, 24.75)),
            ((8, 1, 9.92), (56, 30, 0.00)),
            ((8, 0, 0.00), (56, 30, 0.00)),
            ((8, 0, 0.00), (56, 29, 19.24)),
            ((7, 56, 28.93), (56, 30, 4.12)),
            ((7, 56, 27.24), (56, 28, 24.69)),
            ((7, 57, 51.15), (56, 27, 39.33)),
            ((7, 56, 54.08), (56, 25, 19.47)),
            ((7, 52, 49.61), (56, 27, 32.58)),
            ((7, 51, 20.82), (56, 26, 58.51)),
            ((7, 48, 27.84), (56, 27, 38.23)),
            ((7, 47, 27.17), (56, 27, 11.18)),
            ((7, 46, 50.94), (56, 27, 25.30)),
            ((7, 45, 50.29), (56, 28, 8.39)),
            ((7, 44, 29.54), (56, 27, 58.39)),
            ((7, 41, 36.85), (56, 30, 27.67)),
            ((7, 42, 46.60), (56, 31, 48.20)),
            ((7, 42, 51.20), (56, 31, 46.53)),
            ((7, 43, 26.37), (56, 32, 24.89)),
            ((7, 41, 29.74), (56, 33, 29.31)),
            ((7, 40, 29.53), (56, 34, 11.12)),
            ((7, 40, 17.25), (56, 34, 52.57)),
            ((7, 35, 42.75), (56, 39, 38.18)),
            ((7, 36, 18.24), (56, 40, 38.54)),
            ((7, 38, 50.59), (56, 39, 36.26)),
            ((7, 41, 2.47), (56, 38, 13.88)),
            ((7, 42, 2.29), (56, 39, 1.44)),
            ((7, 43, 22.50), (56, 40, 17.23)),
            ((7, 44, 40.19), (56, 41, 6.16)),
            ((7, 44, 41.61), (56, 41, 5.23)),
            ((7, 46, 55.85), (56, 39, 55.07)),
            ((7, 49, 9.49), (56, 38, 9.19)),
            ((7, 50, 17.38), (56, 36, 47.55)),
            ((7, 52, 9.69), (56, 37, 21.66)),
            ((7, 53, 46.18), (56, 36, 59.16)),
            ((7, 56, 58.20), (56, 35, 25.19)),
            ((7, 56, 59.69), (56, 33, 52.00)),
            ((8, 0, 12.05), (56, 32, 46.77)),
            ((8, 1, 21.19), (56, 34, 29.36)),
        ),
    ),
)

# Moored positions from NGA NAVAREA IV warnings 1117/26 & 1151/26 (Nov 2026).
_STABROEK_FACILITIES: tuple[_FacilitySpec, ...] = (
    _FacilitySpec(
        facility_id="LIZA_DESTINY",
        facility_code="FPSO-LIZA-1",
        facility_name="FPSO Liza Destiny",
        fields="Liza",
        status="Producing",
        start_year=2019,
        water_depth_m=1525.0,
        oil_capacity_bpd=150_000.0,
        lat=dms_to_decimal(8, 0, 42.0),
        lon=dms_to_decimal(56, 59, 30.0, negative=True),
    ),
    _FacilitySpec(
        facility_id="LIZA_UNITY",
        facility_code="FPSO-LIZA-2",
        facility_name="FPSO Liza Unity",
        fields="Liza",
        status="Producing",
        start_year=2022,
        water_depth_m=1650.0,
        oil_capacity_bpd=250_000.0,
        lat=dms_to_decimal(8, 0, 36.0),
        lon=dms_to_decimal(56, 54, 54.0, negative=True),
    ),
    _FacilitySpec(
        facility_id="PROSPERITY",
        facility_code="FPSO-PAYARA",
        facility_name="FPSO Prosperity",
        fields="Payara",
        status="Producing",
        start_year=2023,
        water_depth_m=1900.0,
        oil_capacity_bpd=250_000.0,
        lat=dms_to_decimal(8, 11, 42.0),
        lon=dms_to_decimal(57, 0, 12.0, negative=True),
    ),
    _FacilitySpec(
        facility_id="ONE_GUYANA",
        facility_code="FPSO-YELLOWTAIL",
        facility_name="FPSO ONE GUYANA",
        fields="Yellowtail",
        status="Producing",
        start_year=2025,
        water_depth_m=1800.0,
        oil_capacity_bpd=250_000.0,
        lat=dms_to_decimal(7, 57, 24.0),
        lon=dms_to_decimal(56, 43, 0.0, negative=True),
    ),
    _FacilitySpec(
        facility_id="ERREA_WITTU",
        facility_code="FPSO-UARU",
        facility_name="FPSO Errea Wittu",
        fields="Uaru",
        status="Producing",
        start_year=2026,
        water_depth_m=1750.0,
        oil_capacity_bpd=250_000.0,
        lat=dms_to_decimal(7, 59, 30.0),
        lon=dms_to_decimal(56, 49, 30.0, negative=True),
    ),
)


def _resolve_fpso_mapping(col_name: str) -> _FpsoMapping:
    """Map an upstream oil CSV column header to its canonical field & FPSO IDs."""
    lower = col_name.strip().lower()
    for mapping in _FPSO_MAPPINGS:
        if any(kw in lower for kw in mapping.keywords):
            return mapping
    clean = re.sub(r"[\s_()]+", " ", re.sub(r"\(?k?bbl(/d)?\)?", "", col_name, flags=re.I)).strip()
    norm = schema.normalize_key(clean).replace(" ", "_") or "UNKNOWN"
    return _FpsoMapping(
        keywords=(),
        field_id=norm,
        field_name=clean or norm,
        facility_id=norm,
        facility_name=clean or norm,
    )


def _extract_gsheet_csv_url(wp_post: dict[str, Any], chart_id: int) -> str:
    """Extract the published Google Sheets CSV URL from a ``data-chart`` WP JSON payload."""
    content = wp_post.get("content")
    html = content.get("rendered", "") if isinstance(content, dict) else ""
    match = _GSHEET_CSV_RE.search(str(html))
    if match is None:
        raise RuntimeError(
            f"petroleum.gov.gy data-chart/{chart_id} did not advertise a Google Sheets CSV URL"
        )
    return match.group(0).replace("&amp;", "&")


def _parse_daily_csv(csv_text: str) -> pd.DataFrame:
    """Parse one daily MNR CSV into a DataFrame with normalized ``_period`` month starts."""
    if not csv_text or not csv_text.strip():
        return pd.DataFrame()
    df = pd.read_csv(io.StringIO(csv_text))
    date_col = next((c for c in df.columns if c.strip().lower() == "date"), None)
    if date_col is None:
        raise schema.SchemaError(f"Guyana CSV missing 'Date' column; found {list(df.columns)}")
    parsed = pd.to_datetime(df[date_col], format="mixed", errors="coerce")
    valid = df.loc[parsed.notna()].copy()
    if valid.empty:
        return pd.DataFrame()
    dt = parsed.loc[parsed.notna()]
    # Deduplicate by calendar day (keep last) in case an upstream sheet repeats a date.
    valid["_date"] = dt.dt.normalize()
    valid = valid.drop_duplicates(subset=["_date"], keep="last")
    valid["_period"] = valid["_date"].dt.to_period("M").dt.to_timestamp()
    valid["_days"] = valid["_period"].map(
        lambda ts: units.days_in_month(int(ts.year), int(ts.month))
    )
    return valid


def _parse_numeric_series(series: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(series):
        return pd.to_numeric(series, errors="coerce")
    cleaned = (
        series.astype("string")
        .str.replace("\xa0", "", regex=False)
        .str.strip()
        .str.replace(",", "", regex=False)
    )
    return base.coerce_rates(cleaned, f"guyana {series.name}")


def _sheet_max_date(df: pd.DataFrame, value_cols: Sequence[str]) -> pd.Timestamp | None:
    if df.empty or not value_cols:
        return None
    has_val = pd.Series(False, index=df.index)
    for col in value_cols:
        has_val = has_val | _parse_numeric_series(df[col]).notna()
    if not has_val.any():
        return None
    raw_max = df.loc[has_val, "_date"].max()
    if pd.isna(raw_max):
        return None
    ts = pd.Timestamp(raw_max)
    assert isinstance(ts, pd.Timestamp)
    return ts


def _effective_month_days(
    periods: pd.Series,
    days: pd.Series,
    max_date: pd.Timestamp | None,
) -> pd.Series:
    if max_date is None:
        return days
    latest_period = max_date.to_period("M").to_timestamp()
    return days.where(periods != latest_period, int(max_date.day))


def _monthly_calendar_rate(
    df: pd.DataFrame,
    value_col: str,
    scale: float,
    *,
    max_date: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Aggregate daily volumes in ``value_col`` to calendar-day average monthly rates."""
    numeric = _parse_numeric_series(df[value_col])
    effective_max = max_date if max_date is not None else _sheet_max_date(df, [value_col])
    work = pd.DataFrame(
        {
            "period": df["_period"],
            "days": _effective_month_days(df["_period"], df["_days"], effective_max),
            "val": numeric,
        }
    )
    work = work.loc[work["val"].notna()]
    if work.empty:
        return pd.DataFrame(columns=["period", "rate"])
    grouped = work.groupby("period", as_index=False).agg(
        total=("val", "sum"),
        days=("days", "first"),
    )
    grouped["rate"] = (grouped["total"] * scale) / grouped["days"]
    return grouped[["period", "rate"]]


def _fpso_value_columns(df: pd.DataFrame) -> list[str]:
    return [
        c
        for c in df.columns
        if not c.startswith("_")
        and not c.startswith("Unnamed:")
        and c.strip().lower() not in _METADATA_COLS
    ]


def _parse_fpso_oil_rows(oil_csv: str) -> list[dict[str, Any]]:
    """Build per-FPSO monthly oil production records from chart 882 CSV."""
    df = _parse_daily_csv(oil_csv)
    if df.empty:
        return []
    value_cols = _fpso_value_columns(df)
    max_date = _sheet_max_date(df, value_cols)
    aggregated: dict[tuple[str, str, pd.Timestamp], dict[str, Any]] = {}
    for col in value_cols:
        mapping = _resolve_fpso_mapping(col)
        monthly = _monthly_calendar_rate(df, col, _KBBL_TO_BBL, max_date=max_date)
        for period_val, rate_val in zip(monthly["period"], monthly["rate"], strict=True):
            rate_f = float(rate_val)
            if rate_f <= 0.0:
                continue
            key = (mapping.facility_id, mapping.field_id, period_val)
            existing = aggregated.get(key)
            if existing is None:
                aggregated[key] = {
                    "entity_id": mapping.facility_id,
                    "entity_name": mapping.facility_name,
                    "field_id": mapping.field_id,
                    "field_name": mapping.field_name,
                    "facility_id": mapping.facility_id,
                    "facility_name": mapping.facility_name,
                    "period": period_val,
                    "oil_prod": rate_f,
                    "gas_prod": None,
                    "water_prod": None,
                    "water_inj": None,
                    "gas_inj": None,
                }
            else:
                existing["oil_prod"] = float(existing["oil_prod"]) + rate_f
    return list(aggregated.values())


def _find_column(columns: list[str], *substrings: str) -> str | None:
    for col in columns:
        lower = col.strip().lower()
        if all(sub in lower for sub in substrings):
            return col
    return None


def _extract_block_series(
    csv_text: str,
    col_match: tuple[str, ...],
    scale: float,
    target_name: str,
) -> pd.DataFrame:
    df = _parse_daily_csv(csv_text)
    if df.empty:
        return pd.DataFrame(columns=["period", target_name])
    col = _find_column(list(df.columns), *col_match)
    if col is None:
        return pd.DataFrame(columns=["period", target_name])
    monthly = _monthly_calendar_rate(df, col, scale)
    return monthly.rename(columns={"rate": target_name})


def _opt_float(val: Any) -> float | None:
    return None if pd.isna(val) else float(val)


def _parse_block_gas_water_rows(
    gas_prod_csv: str,
    gas_inj_csv: str,
    water_csv: str,
) -> list[dict[str, Any]]:
    """Build Stabroek block-level monthly gas & water rows (``field_id=''``)."""
    frames = [
        _extract_block_series(gas_prod_csv, ("produced", "gas"), _MCF_TO_E3M3, "gas_prod"),
        _extract_block_series(gas_inj_csv, ("injected", "gas"), _MCF_TO_E3M3, "gas_inj"),
        _extract_block_series(water_csv, ("produced", "water"), _KBBL_TO_BBL, "water_prod"),
        _extract_block_series(water_csv, ("injected", "water"), _KBBL_TO_BBL, "water_inj"),
    ]
    non_empty = [f for f in frames if not f.empty]
    if not non_empty:
        return []
    merged = non_empty[0]
    for frame in non_empty[1:]:
        merged = merged.merge(frame, on="period", how="outer")
    for col in ("gas_prod", "gas_inj", "water_prod", "water_inj"):
        if col not in merged.columns:
            merged[col] = None
    merged = merged.sort_values("period")
    rows: list[dict[str, Any]] = []
    for rec in merged.to_dict(orient="records"):
        gas_p = _opt_float(rec["gas_prod"])
        gas_i = _opt_float(rec["gas_inj"])
        wat_p = _opt_float(rec["water_prod"])
        wat_i = _opt_float(rec["water_inj"])
        if all(v is None or v <= 0.0 for v in (gas_p, gas_i, wat_p, wat_i)):
            continue
        rows.append(
            {
                "entity_id": "STABROEK",
                "entity_name": "Stabroek (Block Total — Gas & Water)",
                "field_id": "",
                "field_name": None,
                "facility_id": "",
                "facility_name": None,
                "period": rec["period"],
                "oil_prod": None,
                "gas_prod": gas_p,
                "water_prod": wat_p,
                "water_inj": wat_i,
                "gas_inj": gas_i,
            }
        )
    return rows


def _read_raw_text(raw: base.RawFile) -> str:
    if isinstance(raw, (str, Path)):
        return Path(raw).read_text(encoding="utf-8-sig")
    data = raw.read()
    return data.decode("utf-8-sig") if isinstance(data, bytes) else str(data)


def parse_production(raw: base.RawFile) -> pa.Table:
    """Parse a Guyana MNR JSON bundle (or standalone per-FPSO oil CSV)."""
    text = _read_raw_text(raw).strip()
    if not text:
        return schema.empty_production()
    if text.startswith("{"):
        payload = json.loads(text)
        oil_rows = _parse_fpso_oil_rows(str(payload.get("oil_fpso_csv", "")))
        block_rows = _parse_block_gas_water_rows(
            str(payload.get("gas_prod_csv", "")),
            str(payload.get("gas_inj_csv", "")),
            str(payload.get("water_csv", "")),
        )
        records = oil_rows + block_rows
    else:
        records = _parse_fpso_oil_rows(text)

    if not records:
        return schema.empty_production()

    df = pd.DataFrame(records).sort_values(["period", "entity_id"], kind="mergesort")
    n = len(df)
    return base.build_production_table(
        source="guyana",
        entity_type=schema.EntityType.FIELD,
        entity_id=df["entity_id"],
        entity_name=df["entity_name"],
        field_id=df["field_id"],
        field_name=df["field_name"],
        facility_id=df["facility_id"],
        facility_name=df["facility_name"],
        basin=pd.Series([_BASIN] * n, dtype="string"),
        region=pd.Series([_REGION] * n, dtype="string"),
        environment=pd.Series([_ENVIRONMENT] * n, dtype="string"),
        operator=pd.Series([_OPERATOR] * n, dtype="string"),
        period=df["period"],
        rates={
            "oil_prod": df["oil_prod"],
            "gas_prod": df["gas_prod"],
            "water_prod": df["water_prod"],
            "water_inj": df["water_inj"],
            "gas_inj": df["gas_inj"],
        },
    )


def build_fields_geo() -> gpd.GeoDataFrame:
    """Build the curated Stabroek Petroleum Production Licence ringfences GeoDataFrame."""
    rows: list[dict[str, Any]] = []
    geoms: list[Polygon] = []
    for spec in _STABROEK_FIELDS:
        poly = _polygon_from_dms(spec.dms_ring)
        geoms.append(poly)
        rows.append(
            {
                "source": "guyana",
                "field_id": spec.field_id,
                "field_code": spec.field_code,
                "field_name": spec.field_name,
                "basin": _BASIN,
                "region": _REGION,
                "environment": _ENVIRONMENT,
                "operator": _OPERATOR,
                "status": spec.status,
                "primary_fluid": spec.primary_fluid,
                "discovery_date": spec.discovery_date,
                "production_start_date": spec.production_start_date,
                "water_depth_m": spec.water_depth_m,
            }
        )
    gdf = gpd.GeoDataFrame(rows, geometry=geoms, crs=schema.GEO_CRS)
    gdf["area_km2"] = (gdf.to_crs(_UTM_21N).area / 1_000_000.0).astype("float32")
    return geo.prepare_geo(gdf, schema.GeoKind.FIELDS)


def build_facilities_geo() -> gpd.GeoDataFrame:
    """Build the curated Stabroek FPSO fleet GeoDataFrame."""
    rows: list[dict[str, Any]] = []
    geoms: list[Point] = []
    for spec in _STABROEK_FACILITIES:
        geoms.append(Point(spec.lon, spec.lat))
        rows.append(
            {
                "source": "guyana",
                "facility_id": spec.facility_id,
                "facility_code": spec.facility_code,
                "facility_name": spec.facility_name,
                "facility_type": "FPSO",
                "fields": spec.fields,
                "basin": _BASIN,
                "operator": _OPERATOR,
                "status": spec.status,
                "start_year": spec.start_year,
                "water_depth_m": spec.water_depth_m,
                "oil_capacity_bpd": spec.oil_capacity_bpd,
                "gas_capacity_e3m3d": None,
                "export_system": "Offloading tanker",
            }
        )
    gdf = gpd.GeoDataFrame(rows, geometry=geoms, crs=schema.GEO_CRS)
    return geo.prepare_geo(gdf, schema.GeoKind.FACILITIES)


def _write_curated_geojson(gdf: gpd.GeoDataFrame, dest: Path, url: str) -> base.DownloadResult:
    return base.write_bytes_download(gdf.to_json().encode("utf-8"), dest, url)


def _parse_geo_from_file(kind: schema.GeoKind, paths: list[Path]) -> gpd.GeoDataFrame:
    if not paths:
        return schema.empty_geo(kind)
    gdf = gpd.read_file(paths[0])
    if gdf.empty:
        return schema.empty_geo(kind)
    if gdf.crs is None:
        gdf = gdf.set_crs(schema.GEO_CRS)
    return geo.prepare_geo(gdf, kind)


@base.register
class Guyana(base.Source):
    """Guyana Ministry of Natural Resources (PMP) Stabroek offshore connector."""

    name = "guyana"
    country = "Guyana"
    country_code = "GY"
    publisher = "Ministry of Natural Resources (PMP)"
    entity_type = schema.EntityType.FIELD
    docs_url = _DOCS_URL
    licence = "Guyana Ministry of Natural Resources open data"
    licence_url = _LICENCE_URL
    web_wells = False
    search_all_wells = False

    def discover_production(
        self,
        *,
        client: httpx2.Client | None = None,
        year: int | None = None,
        environment: str | None = None,
        recent: bool = False,
    ) -> list[base.RemoteFile]:
        """Return the single Guyana MNR production bundle spec (2019-present)."""
        del client, recent
        env = base.normalize_environment_filter(environment, self.name)
        if env == "onshore":
            return []
        if year is not None and year < _FIRST_YEAR:
            return []
        return [
            base.RemoteFile(
                url=_BUNDLE_URL,
                key="guyana_production.json",
                year_min=_FIRST_YEAR,
                year_max=None,
            )
        ]

    def fetch_production(
        self,
        remote: base.RemoteFile,
        dest: Path,
        *,
        client: httpx2.Client,
    ) -> base.DownloadResult:
        """Resolve live Google Sheets CSV URLs from ``petroleum.gov.gy`` and bundle them."""
        bundle: dict[str, Any] = {"source": self.name, "csv_urls": {}}
        for key, chart_id in _CHART_IDS.items():
            post = base.get_with_retry(client, f"{_WP_CHART_BASE}/{chart_id}").json()
            csv_url = _extract_gsheet_csv_url(post, chart_id)
            csv_text = base.get_with_retry(client, csv_url).text
            bundle["csv_urls"][key] = csv_url
            bundle[f"{key}_csv"] = csv_text
        return base.write_json_download(bundle, dest, remote.url)

    def parse_production(self, raw: base.RawFile) -> pa.Table:
        """Parse a Guyana MNR JSON bundle or standalone per-FPSO oil CSV."""
        return parse_production(raw)

    def fetch_geo(
        self,
        kind: schema.GeoKind,
        dest_dir: Path,
        *,
        client: httpx2.Client | None = None,
    ) -> list[base.DownloadResult]:
        """Serialize curated Stabroek PPL ringfences or FPSO points to GeoJSON."""
        del client
        if kind is schema.GeoKind.FIELDS:
            return [
                _write_curated_geojson(
                    build_fields_geo(),
                    dest_dir / "guyana_fields.geojson",
                    f"{_LICENCE_URL}#stabroek-ppl-annex-a",
                )
            ]
        if kind is schema.GeoKind.FACILITIES:
            return [
                _write_curated_geojson(
                    build_facilities_geo(),
                    dest_dir / "guyana_facilities.geojson",
                    f"{_LICENCE_URL}#stabroek-fpso-fleet",
                )
            ]
        return super().fetch_geo(kind, dest_dir)

    def parse_geo(self, kind: schema.GeoKind, paths: list[Path]) -> gpd.GeoDataFrame:
        """Parse curated Guyana field ringfences or FPSO points."""
        if kind in {schema.GeoKind.FIELDS, schema.GeoKind.FACILITIES}:
            return _parse_geo_from_file(kind, paths)
        return super().parse_geo(kind, paths)
