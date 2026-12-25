"""Italy - MASE / UNMIG concession production and spatial layers.

The Italian Ministry of Environment and Energy Security (MASE — *Ufficio Nazionale
Minerario per gli Idrocarburi e le Georisorse*, UNMIG) publishes monthly hydrocarbon
production by production concession (*concessione di coltivazione*) back to 2004
alongside complete WGS84 spatial registries under CC BY 4.0:

- Production (2004-present): single semicolon-delimited CSV (``produzione-YYYY.csv``)
  reporting natural gas (``Sm³`` → ``e3m3/d`` exact), crude oil (``kg`` → ``bbl/d``),
  condensate / *gasolina* (``kg`` → ``bbl/d``), and LPG / *GPL* (``kg`` → ``bbl/d``).
  Liquids are converted from mass using standard Energy Institute / BP & IEA factors
  (see ``docs/adr/0013-mass-to-barrel-conversion.md``).
- Fields: active hydrocarbon concessions (``titoli-idrocarburi.kml`` filtered via
  ``titoli-idrocarburi.csv`` to exclude exploration permits) merged with gas storage
  concessions (``titoli-stoccaggio.kml``).
- Facilities: offshore platforms (``piattaforme.csv``) and onshore gathering/treatment
  plants (``centrali-idrocarburi.csv``).
- Wells: productive wells (``pozzi-idrocarburi.csv``, ~1.5k wells).
"""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin

import geopandas as gpd
import httpx2
import pandas as pd
import pyarrow as pa
from shapely import make_valid
from shapely.geometry import MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from ogprod import geo, schema, units
from ogprod.sources import base

_BASE_URL = "https://unmig.mase.gov.it"
_DOCS_URL = (
    f"{_BASE_URL}/ricerca-e-coltivazione-di-idrocarburi/produzione-nazionale-di-idrocarburi/"
)
_FALLBACK_PROD_CSV_URL = f"{_BASE_URL}/wp-content/uploads/dati/produzione/produzione-2026.csv"

_TITOLI_KML_URL = f"{_BASE_URL}/wp-content/uploads/dati/kml/titoli-idrocarburi.kml"
_STOCCAGGIO_KML_URL = f"{_BASE_URL}/wp-content/uploads/dati/kml/titoli-stoccaggio.kml"
_TITOLI_CSV_URL = f"{_BASE_URL}/wp-content/uploads/dati/titoli/titoli-idrocarburi.csv"
_PIATTAFORME_CSV_URL = f"{_BASE_URL}/wp-content/uploads/dati/piattaforme/piattaforme.csv"
_CENTRALI_CSV_URL = f"{_BASE_URL}/wp-content/uploads/dati/centrali/centrali-idrocarburi.csv"
_POZZI_CSV_URL = f"{_BASE_URL}/wp-content/uploads/dati/pozzi/pozzi-idrocarburi.csv"

#: Standard Energy Institute / BP & IEA mass-to-barrel factors (bbl per metric tonne).
#: See docs/adr/0013-mass-to-barrel-conversion.md.
CRUDE_BBL_PER_TONNE: float = 7.33
CONDENSATE_BBL_PER_TONNE: float = 8.5
LPG_BBL_PER_TONNE: float = 11.6

#: Mapping from UNMIG ``Minerale`` label to ``(canonical_column, bbl_per_tonne | None)``.
_MINERAL_MAP: dict[str, tuple[str, float | None]] = {
    "GAS": ("gas_prod", None),
    "OLIO": ("oil_prod", CRUDE_BBL_PER_TONNE),
    "GASOLINA": ("condensate_prod", CONDENSATE_BBL_PER_TONNE),
    "GPL": ("ngl_prod", LPG_BBL_PER_TONNE),
}

_ITALIAN_MONTHS: tuple[tuple[str, int], ...] = (
    ("Gennaio", 1),
    ("Febbraio", 2),
    ("Marzo", 3),
    ("Aprile", 4),
    ("Maggio", 5),
    ("Giugno", 6),
    ("Luglio", 7),
    ("Agosto", 8),
    ("Settembre", 9),
    ("Ottobre", 10),
    ("Novembre", 11),
    ("Dicembre", 12),
)

_PROD_LINK_RE = re.compile(
    r"""href=["']([^"']*produzione-(\d{4})\.csv)["']""",
    re.IGNORECASE,
)
_PLACEMARK_RE = re.compile(r"<Placemark\b[^>]*>(.*?)</Placemark>", re.DOTALL | re.IGNORECASE)
_NAME_RE = re.compile(r"<name>(.*?)</name>", re.DOTALL | re.IGNORECASE)
_POLYGON_RE = re.compile(r"<Polygon\b[^>]*>(.*?)</Polygon>", re.DOTALL | re.IGNORECASE)
_OUTER_RE = re.compile(
    r"<outerBoundaryIs\b[^>]*>.*?<coordinates>(.*?)</coordinates>.*?</outerBoundaryIs>",
    re.DOTALL | re.IGNORECASE,
)
_INNER_RE = re.compile(
    r"<innerBoundaryIs\b[^>]*>.*?<coordinates>(.*?)</coordinates>.*?</innerBoundaryIs>",
    re.DOTALL | re.IGNORECASE,
)
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)

_WELL_STATUS_MAP: dict[str, str] = {
    "PR": "Producing",
    "PP": "Productive (shut-in)",
    "RE": "Reinjection",
    "AL": "Connected",
    "MO": "Monitoring",
    "PS": "Suspended",
}


def _read_text(raw: base.RawFile, *, encoding: str = "utf-8-sig") -> str:
    if isinstance(raw, (str, Path)):
        return Path(raw).read_bytes().decode(encoding)
    data = raw.read()
    return data.decode(encoding) if isinstance(data, bytes) else str(data)


def _parse_float(
    value: str | None,
    *,
    locale: Literal["auto", "eu", "iso"] = "auto",
) -> float | None:
    if value is None:
        return None
    if locale in {"eu", "iso"}:
        return base.parse_locale_float(value, locale=locale)
    detected = base.detect_number_locale([value], default="eu")
    return base.parse_locale_float(value, locale=detected)


def _detect_csv_column_locale(
    rows: list[dict[str, Any]],
    col_names: list[str],
    *,
    default: Literal["eu", "iso"] = "eu",
) -> Literal["eu", "iso"]:
    vals = [row.get(col) for row in rows for col in col_names if col]
    return base.detect_number_locale(vals, default=default)


def _parse_ddmmyyyy(value: str | None) -> str | None:
    if not value:
        return None
    parts = value.strip().split("/")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    day, month, year = int(parts[0]), int(parts[1]), int(parts[2])
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _primary_operator(titolari: str | None) -> str | None:
    if not titolari:
        return None
    first = titolari.split(" - ")[0]
    name = first.split("(")[0].strip()
    return name or None


def _map_environment(value: str | None) -> str | None:
    if not value:
        return None
    token = value.strip().upper()
    if token in {"MARE", "M", "OFFSHORE"}:
        return "offshore"
    if token in {"TERRA", "T", "SICILIA", "ONSHORE"}:
        return "onshore"
    return None


def _discover_prod_csv_url(html: str, page_url: str = _DOCS_URL) -> str:
    """Extract the newest ``produzione-YYYY.csv`` URL from the UNMIG production page."""
    matches = _PROD_LINK_RE.findall(html)
    if not matches:
        return _FALLBACK_PROD_CSV_URL
    # Pick the highest captured 4-digit year if multiple links appear on the page.
    best_href, _ = max(matches, key=lambda item: (int(item[1]), item[0]))
    return urljoin(page_url, best_href)


def _monthly_mass_or_gas_rate(
    raw_value: float,
    days: int,
    bbl_per_tonne: float | None,
) -> float:
    """Convert a monthly UNMIG total (``Sm³`` gas or ``kg`` liquid) to a daily rate."""
    if bbl_per_tonne is None:
        return units.monthly_volume_to_rate(raw_value, days, "m3", units.GAS_RATE_UNIT)
    return (raw_value / 1000.0) * bbl_per_tonne / days


def _validate_prod_header(fieldnames: list[str] | None) -> dict[str, str]:
    if not fieldnames:
        raise ValueError("empty UNMIG production CSV")
    by_lower = {name.strip().lower(): name for name in fieldnames}
    required = ("minerale", "anno", "titolo", "gennaio")
    missing = [col for col in required if col not in by_lower]
    if missing:
        raise ValueError(f"not an UNMIG production CSV; missing columns: {missing}")
    return by_lower


def _iter_monthly_records(
    reader: csv.DictReader[str],
    cols: dict[str, str],
) -> dict[tuple[str, date], dict[str, Any]]:
    """Unpivot wide 12-month UNMIG rows and aggregate streams per ``(field_id, period)``."""
    month_cols = [
        (cols[label.lower()], month_num)
        for label, month_num in _ITALIAN_MONTHS
        if label.lower() in cols
    ]
    rows = list(reader)
    num_locale = _detect_csv_column_locale(rows, [col for col, _ in month_cols], default="eu")
    cells = pd.Series([row.get(col) for row in rows for col, _ in month_cols], dtype="object")
    unreadable = cells.map(lambda value: _parse_float(value, locale=num_locale) is None)
    base.warn_unparseable(cells.loc[unreadable.astype(bool)], "italy monthly volume")
    buckets: dict[tuple[str, date], dict[str, Any]] = {}
    for row in rows:
        mineral_spec = _MINERAL_MAP.get((row.get(cols["minerale"]) or "").strip().upper())
        year_raw = (row.get(cols["anno"]) or "").strip()
        titolo = (row.get(cols["titolo"]) or "").strip()
        if mineral_spec is None or not year_raw.isdigit() or not titolo:
            continue
        year = int(year_raw)
        field_id = schema.normalize_key(titolo)
        if not field_id:
            continue
        rate_col, bbl_per_tonne = mineral_spec
        _accumulate_row_months(
            buckets=buckets,
            row=row,
            cols=cols,
            month_cols=month_cols,
            year=year,
            field_id=field_id,
            titolo=titolo,
            rate_col=rate_col,
            bbl_per_tonne=bbl_per_tonne,
            num_locale=num_locale,
        )
    return buckets


def _backfill_entry_metadata(
    entry: dict[str, Any],
    *,
    region: str | None,
    env: str | None,
    operator: str | None,
) -> None:
    if entry["region"] is None and region:
        entry["region"] = region
    if entry["environment"] is None and env:
        entry["environment"] = env
    if entry["operator"] is None and operator:
        entry["operator"] = operator


def _accumulate_row_months(
    *,
    buckets: dict[tuple[str, date], dict[str, Any]],
    row: dict[str, str | None],
    cols: dict[str, str],
    month_cols: list[tuple[str, int]],
    year: int,
    field_id: str,
    titolo: str,
    rate_col: str,
    bbl_per_tonne: float | None,
    num_locale: Literal["eu", "iso"],
) -> None:
    operator = (row.get(cols["operatore"]) or "").strip() if "operatore" in cols else ""
    region = (row.get(cols["regione"]) or "").strip() if "regione" in cols else ""
    env = _map_environment(row.get(cols["ub"])) if "ub" in cols else None

    for col_name, month_num in month_cols:
        val = _parse_float(row.get(col_name), locale=num_locale)
        if val is None or val <= 0.0:
            continue
        days = units.days_in_month(year, month_num)
        rate = _monthly_mass_or_gas_rate(val, days, bbl_per_tonne)
        key = (field_id, date(year, month_num, 1))
        entry: dict[str, Any] | None = buckets.get(key)
        if entry is None:
            entry = {
                "field_id": field_id,
                "field_name": titolo,
                "period": key[1],
                "region": region or None,
                "environment": env,
                "operator": operator or None,
                "oil_prod": None,
                "condensate_prod": None,
                "ngl_prod": None,
                "gas_prod": None,
            }
            buckets[key] = entry
        else:
            _backfill_entry_metadata(
                entry,
                region=region or None,
                env=env,
                operator=operator or None,
            )
        prev = entry[rate_col]
        entry[rate_col] = rate if prev is None else float(prev) + rate


def parse_production(raw: base.RawFile) -> pa.Table:
    """Parse an UNMIG ``produzione-YYYY.csv`` file into the canonical production schema."""
    text = _read_text(raw, encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    cols = _validate_prod_header(list(reader.fieldnames) if reader.fieldnames else None)
    buckets = _iter_monthly_records(reader, cols)
    if not buckets:
        return schema.empty_production()

    df = pd.DataFrame(list(buckets.values()))
    return base.build_production_table(
        source="italy",
        entity_type=schema.EntityType.FIELD,
        entity_id=df["field_id"],
        entity_name=df["field_name"],
        period=df["period"],
        rates={
            "oil_prod": df["oil_prod"],
            "condensate_prod": df["condensate_prod"],
            "ngl_prod": df["ngl_prod"],
            "gas_prod": df["gas_prod"],
        },
        field_id=df["field_id"],
        field_name=df["field_name"],
        region=df["region"],
        environment=df["environment"],
        operator=df["operator"],
    )


def _parse_kml_ring(coord_text: str) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for token in coord_text.strip().split():
        parts = token.split(",")
        if len(parts) >= 2:
            pts.append((float(parts[0]), float(parts[1])))
    return pts


def _extract_polygon_from_markup(poly_markup: str) -> Polygon | None:
    outer_match = _OUTER_RE.search(poly_markup)
    if outer_match is None:
        return None
    outer = _parse_kml_ring(outer_match.group(1))
    if len(outer) < 4:
        return None
    holes = [
        ring
        for m in _INNER_RE.finditer(poly_markup)
        if len(ring := _parse_kml_ring(m.group(1))) >= 4
    ]
    return Polygon(outer, holes)


def _strip_cdata(raw_name: str) -> str:
    match = _CDATA_RE.search(raw_name)
    return (match.group(1) if match else raw_name).strip()


def _decode_kml_text(raw: bytes) -> str:
    """Decode UTF-8 KML markup while falling back to cp1252 only on stray non-UTF-8 bytes."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    out: list[str] = []
    pos = 0
    n = len(raw)
    while pos < n:
        try:
            out.append(raw[pos:].decode("utf-8"))
            break
        except UnicodeDecodeError as err:
            if err.start > 0:
                out.append(raw[pos : pos + err.start].decode("utf-8"))
            out.append(raw[pos + err.start : pos + err.end].decode("cp1252", errors="replace"))
            pos += err.end
    return "".join(out)


def _clean_polygonal(geom: BaseGeometry) -> Polygon | MultiPolygon | None:
    repaired = make_valid(geom) if not geom.is_valid else geom
    extracted = geo.extract_polygonal(repaired)
    if isinstance(extracted, (Polygon, MultiPolygon)):
        return extracted
    return None


def _merge_kml_geoms(geoms: list[Polygon | MultiPolygon]) -> Polygon | MultiPolygon | None:
    cleaned = [c for g in geoms if (c := _clean_polygonal(g)) is not None]
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    merged = unary_union(cleaned)
    return _clean_polygonal(merged)


def _parse_kml_polygons(path: Path) -> dict[str, tuple[str, Polygon | MultiPolygon]]:
    """Extract and dissolve concession polygons by normalized name from an UNMIG KML.

    UNMIG KML descriptions occasionally embed cp1252 smart quotes and unescaped ``&``
    inside UTF-8 markup; parsing ``<Placemark>`` / ``<Polygon>`` blocks directly avoids
    strict XML parser failures and XML entity expansion risks.
    """
    text = _decode_kml_text(path.read_bytes())
    grouped: dict[str, tuple[str, list[Polygon | MultiPolygon]]] = {}
    for pm_match in _PLACEMARK_RE.finditer(text):
        block = pm_match.group(1)
        name_match = _NAME_RE.search(block)
        if name_match is None:
            continue
        raw_name = _strip_cdata(name_match.group(1))
        key = schema.normalize_key(raw_name)
        if not key:
            continue
        polys = [
            poly
            for m in _POLYGON_RE.finditer(block)
            if (poly := _extract_polygon_from_markup(m.group(1))) is not None
        ]
        if not polys:
            continue
        geom: Polygon | MultiPolygon = polys[0] if len(polys) == 1 else MultiPolygon(polys)
        if key not in grouped:
            grouped[key] = (raw_name, [geom])
        else:
            grouped[key][1].append(geom)

    out: dict[str, tuple[str, Polygon | MultiPolygon]] = {}
    for key, (raw_name, geoms) in grouped.items():
        merged = _merge_kml_geoms(geoms)
        if merged is not None:
            out[key] = (raw_name, merged)
    return out


def _read_titoli_metadata(path: Path) -> dict[str, dict[str, str]]:
    """Read ``titoli-idrocarburi.csv`` keyed by normalized concession name."""
    text = path.read_bytes().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    meta: dict[str, dict[str, str]] = {}
    for row in reader:
        key = schema.normalize_key(row.get("titolo"))
        if key:
            meta[key] = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    return meta


def _build_field_row(
    key: str,
    raw_name: str,
    geom: Polygon | MultiPolygon,
    meta: dict[str, str] | None,
    *,
    is_storage: bool,
    area_locale: Literal["eu", "iso"] = "eu",
) -> dict[str, Any]:
    if meta is not None:
        status = "Suspended" if meta.get("sospensione") else (meta.get("vigenza") or "Active")
        return {
            "source": "italy",
            "field_id": key,
            "field_code": meta.get("id") or None,
            "field_name": meta.get("titolo") or raw_name,
            "basin": None,
            "region": meta.get("zona") or None,
            "environment": _map_environment(meta.get("ubic")),
            "operator": _primary_operator(meta.get("titolari")),
            "status": status,
            "primary_fluid": None,
            "discovery_date": _parse_ddmmyyyy(meta.get("conferimento")),
            "area_km2": _parse_float(meta.get("area"), locale=area_locale),
            "geometry": geom,
        }
    return {
        "source": "italy",
        "field_id": key,
        "field_code": None,
        "field_name": raw_name,
        "basin": None,
        "region": None,
        "environment": "onshore" if is_storage else None,
        "operator": None,
        "status": "Storage" if is_storage else "Active",
        "primary_fluid": "Gas" if is_storage else None,
        "discovery_date": None,
        "area_km2": None,
        "geometry": geom,
    }


def _parse_fields(paths: list[Path]) -> gpd.GeoDataFrame:
    kml_paths = [p for p in paths if p.suffix.lower() == ".kml"]
    csv_paths = [p for p in paths if p.suffix.lower() == ".csv"]
    if not kml_paths:
        raise ValueError("italy fields parser requires at least one UNMIG KML file")

    meta_by_key: dict[str, dict[str, str]] = {}
    for csv_path in csv_paths:
        meta_by_key.update(_read_titoli_metadata(csv_path))
    area_locale = base.detect_number_locale(
        (m.get("area") for m in meta_by_key.values()), default="eu"
    )

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for kml_path in sorted(kml_paths, key=lambda p: "stoccaggio" in p.name.lower()):
        is_storage = "stoccaggio" in kml_path.name.lower()
        for key, (raw_name, geom) in _parse_kml_polygons(kml_path).items():
            if key in seen:
                continue
            meta = meta_by_key.get(key)
            # Exclude exploration permits (Permesso di ricerca) when metadata CSV is supplied.
            if (
                not is_storage
                and meta is not None
                and "concessione" not in meta.get("tipo", "").lower()
            ):
                continue
            seen.add(key)
            rows.append(
                _build_field_row(
                    key, raw_name, geom, meta, is_storage=is_storage, area_locale=area_locale
                )
            )

    if not rows:
        return schema.empty_geo(schema.GeoKind.FIELDS)
    gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs=schema.GEO_CRS)
    return geo.prepare_geo(gdf, schema.GeoKind.FIELDS, crs=schema.GEO_CRS)


def _read_latin1_csv(path: Path) -> tuple[list[dict[str, str]], dict[str, str]]:
    text = path.read_bytes().decode("latin-1")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if not reader.fieldnames:
        return [], {}
    cols = {name.replace("\xa0", " ").strip().lower(): name for name in reader.fieldnames}
    return list(reader), cols


def _valid_point(lon: float | None, lat: float | None) -> Point | None:
    if lon is None or lat is None:
        return None
    if not (math.isfinite(lon) and math.isfinite(lat)):
        return None
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        return None
    if lon == 0.0 and lat == 0.0:
        return None
    return Point(lon, lat)


def _platform_status(row: dict[str, str], cols: dict[str, str]) -> str:
    dism = (row.get(cols.get("dismissione", ""), "") or "").strip().lower()
    if dism.startswith("s"):
        return "Decommissioning"
    inatt = (row.get(cols.get("inattiva", ""), "") or "").strip().lower()
    if inatt.startswith("s"):
        return "Inactive"
    return "Active"


def _parse_piattaforme_csv(path: Path) -> list[dict[str, Any]]:
    rows, cols = _read_latin1_csv(path)
    coord_locale = _detect_csv_column_locale(
        rows, [cols.get("longitudine", ""), cols.get("latitudine", "")], default="eu"
    )
    depth_locale = _detect_csv_column_locale(
        rows, [cols.get("profondità fondale (m)", "")], default="eu"
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        raw_id = (row.get(cols.get("id", ""), "") or "").strip()
        name = (row.get(cols.get("nome struttura", ""), "") or "").strip()
        if not raw_id and not name:
            continue
        lon = _parse_float(row.get(cols.get("longitudine", "")), locale=coord_locale)
        lat = _parse_float(row.get(cols.get("latitudine", "")), locale=coord_locale)
        year_val = _parse_float(row.get(cols.get("anno di installazione", "")), locale="iso")
        out.append(
            {
                "source": "italy",
                "facility_id": f"PLAT-{raw_id}" if raw_id else f"PLAT-{schema.normalize_key(name)}",
                "facility_code": raw_id or None,
                "facility_name": name or raw_id,
                "facility_type": (
                    (row.get(cols.get("tipo struttura", ""), "") or "").strip()
                    or "Offshore platform"
                ),
                "fields": (
                    (row.get(cols.get("concessione di coltivazione", ""), "") or "").strip() or None
                ),
                "basin": None,
                "operator": (row.get(cols.get("operatore", ""), "") or "").strip() or None,
                "status": _platform_status(row, cols),
                "start_year": int(year_val) if year_val is not None else None,
                "water_depth_m": _parse_float(
                    row.get(cols.get("profondità fondale (m)", "")), locale=depth_locale
                ),
                "geometry": _valid_point(lon, lat),
            }
        )
    return out


def _parse_centrali_csv(path: Path) -> list[dict[str, Any]]:
    rows, cols = _read_latin1_csv(path)
    coord_locale = _detect_csv_column_locale(
        rows, [cols.get("longitudine", ""), cols.get("latitudine", "")], default="eu"
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        raw_id = (row.get(cols.get("id", ""), "") or "").strip()
        name = (row.get(cols.get("nome centrale", ""), "") or "").strip()
        if not raw_id and not name:
            continue
        lon = _parse_float(row.get(cols.get("longitudine", "")), locale=coord_locale)
        lat = _parse_float(row.get(cols.get("latitudine", "")), locale=coord_locale)
        out.append(
            {
                "source": "italy",
                "facility_id": f"CENT-{raw_id}" if raw_id else f"CENT-{schema.normalize_key(name)}",
                "facility_code": raw_id or None,
                "facility_name": name or raw_id,
                "facility_type": "Onshore gathering plant",
                "fields": None,
                "basin": None,
                "operator": (row.get(cols.get("operatore", ""), "") or "").strip() or None,
                "status": "Active",
                "start_year": None,
                "water_depth_m": None,
                "geometry": _valid_point(lon, lat),
            }
        )
    return out


def _parse_facilities(paths: list[Path]) -> gpd.GeoDataFrame:
    records: list[dict[str, Any]] = []
    for path in paths:
        lower = path.name.lower()
        if "centrali" in lower:
            records.extend(_parse_centrali_csv(path))
        else:
            records.extend(_parse_piattaforme_csv(path))
    if not records:
        return schema.empty_geo(schema.GeoKind.FACILITIES)
    gdf = gpd.GeoDataFrame(records, geometry="geometry", crs=schema.GEO_CRS)
    gdf = gpd.GeoDataFrame(
        gdf.drop_duplicates(subset=["facility_id"], keep="first"),
        geometry="geometry",
        crs=schema.GEO_CRS,
    )
    return geo.prepare_geo(gdf, schema.GeoKind.FACILITIES, crs=schema.GEO_CRS)


def _parse_wells(paths: list[Path]) -> gpd.GeoDataFrame:
    records: list[dict[str, Any]] = []
    for path in paths:
        rows, cols = _read_latin1_csv(path)
        coord_locale = _detect_csv_column_locale(
            rows, [cols.get("longitudine", ""), cols.get("latitudine", "")], default="eu"
        )
        for row in rows:
            raw_id = (row.get(cols.get("id", ""), "") or "").strip()
            name = (row.get(cols.get("nome pozzo", ""), "") or "").strip()
            if not raw_id and not name:
                continue
            conc = (row.get(cols.get("concessione", ""), "") or "").strip()
            stato = (row.get(cols.get("stato", ""), "") or "").strip().upper()
            lon = _parse_float(row.get(cols.get("longitudine", "")), locale=coord_locale)
            lat = _parse_float(row.get(cols.get("latitudine", "")), locale=coord_locale)
            records.append(
                {
                    "source": "italy",
                    "well_id": raw_id or schema.normalize_key(name),
                    "well_name": name or raw_id,
                    "field_id": schema.normalize_key(conc) or None,
                    "field_name": conc or None,
                    "basin": None,
                    "region": None,
                    "environment": _map_environment(row.get(cols.get("ub", ""))),
                    "operator": (row.get(cols.get("operatore", ""), "") or "").strip() or None,
                    "status": _WELL_STATUS_MAP.get(stato, stato or None),
                    "geometry": _valid_point(lon, lat),
                }
            )
    if not records:
        return schema.empty_geo(schema.GeoKind.WELLS)
    gdf = gpd.GeoDataFrame(records, geometry="geometry", crs=schema.GEO_CRS)
    gdf = gpd.GeoDataFrame(
        gdf.drop_duplicates(subset=["well_id"], keep="first"),
        geometry="geometry",
        crs=schema.GEO_CRS,
    )
    return geo.prepare_geo(gdf, schema.GeoKind.WELLS, crs=schema.GEO_CRS)


@base.register
class Italy(base.Source):
    """MASE / UNMIG concession-level monthly production and geospatial connector."""

    name = "italy"
    country = "Italy"
    country_code = "IT"
    publisher = "MASE / UNMIG"
    entity_type = schema.EntityType.FIELD
    docs_url = _DOCS_URL
    licence = "CC BY 4.0"
    licence_url = "https://creativecommons.org/licenses/by/4.0/"
    methodology_note = (
        "Liquids converted from UNMIG mass (kg) using standard densities "
        "(7.33 bbl/t crude, 8.5 bbl/t condensate, 11.6 bbl/t LPG)."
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
        del year, recent
        base.normalize_environment_filter(environment, self.name)
        with base.open_client(client) as http:
            resp = base.get_with_retry(http, _DOCS_URL)
            csv_url = _discover_prod_csv_url(resp.text, _DOCS_URL)
        return [base.RemoteFile(url=csv_url, key="italy_production.csv", year_min=2004)]

    def parse_production(self, raw: base.RawFile) -> pa.Table:
        return parse_production(raw)

    def fetch_geo(
        self,
        kind: schema.GeoKind,
        dest_dir: Path,
        *,
        client: httpx2.Client | None = None,
    ) -> list[base.DownloadResult]:
        with base.open_client(client) as http:
            if kind is schema.GeoKind.FIELDS:
                return [
                    base.download_file(http, _TITOLI_KML_URL, dest_dir / "titoli-idrocarburi.kml"),
                    base.download_file(
                        http, _STOCCAGGIO_KML_URL, dest_dir / "titoli-stoccaggio.kml"
                    ),
                    base.download_file(http, _TITOLI_CSV_URL, dest_dir / "titoli-idrocarburi.csv"),
                ]
            if kind is schema.GeoKind.FACILITIES:
                return [
                    base.download_file(http, _PIATTAFORME_CSV_URL, dest_dir / "piattaforme.csv"),
                    base.download_file(
                        http, _CENTRALI_CSV_URL, dest_dir / "centrali-idrocarburi.csv"
                    ),
                ]
            if kind is schema.GeoKind.WELLS:
                return [
                    base.download_file(http, _POZZI_CSV_URL, dest_dir / "pozzi-idrocarburi.csv")
                ]
        raise ValueError(f"unsupported geo kind: {kind!r}")

    def parse_geo(self, kind: schema.GeoKind, paths: list[Path]) -> gpd.GeoDataFrame:
        if kind is schema.GeoKind.FIELDS:
            return _parse_fields(paths)
        if kind is schema.GeoKind.FACILITIES:
            return _parse_facilities(paths)
        if kind is schema.GeoKind.WELLS:
            return _parse_wells(paths)
        raise ValueError(f"unsupported geo kind: {kind!r}")
