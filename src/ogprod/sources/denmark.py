"""Denmark — Danish Energy Agency (Energistyrelsen, ENS) connector.

ENS publishes one national report per month of field-level production for the
Danish North Sea, built from the operators' monthly reports, on its *Monthly and
yearly production* page (January 2018-present):

- Production (field grain, offshore only):
  - Oil: reported in ``M m³`` (10³ m³; crude and condensate combined) -> ``bbl/d``.
  - Gas: reported in ``MM Nm³`` (10⁶ m³ at 0 °C, 101.325 kPa) -> converted to 15 °C
    ``Sm³`` (``* 288.15 / 273.15``) and stored as ``e3m3/d``, matching the Netherlands
    connector so North Sea rollups share one reference condition.
  - Water: reported in ``M m³`` -> ``bbl/d``.
  - Reports for 2018-2023 are HTML tables (``mpYYYYMMsi.htm``, comma-decimal before
    late 2018); reports from 2024 are PDFs (dot-decimal). Both reduce to the same text
    rows, parsed by one line parser. Sif and Igor are reported inside Halfdan.
- Fields: ENS field delineation shapefile (ED50 / UTM 31N, ``EPSG:23031``); licence
  parts and Halfdan sub-areas are dissolved onto the production field names.
- Facilities: ENS offshore installations shapefile (platforms, subsea structures,
  offloading buoys).
- Wells: ENS *All oil and gas wells* workbook (exploration, appraisal, production,
  injection and gas-storage wells; ED50 geographic DMS coordinates, ``EPSG:4230``).

The yearly 1972-2025 workbook is not ingested: annual totals cannot be expressed as
monthly calendar-day rates without inventing a monthly profile.

Data source: Danish Energy Agency (https://ens.dk). ENS posts no explicit licence
for these files; they are public-sector data reused with attribution.
"""

from __future__ import annotations

import html
import io
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin

import fastexcel
import geopandas as gpd
import httpx2
import numpy as np
import pandas as pd
import pyarrow as pa
import pypdf
from shapely.geometry import Point

from ogprod import geo, schema, units
from ogprod.sources import base

_SITE_URL = "https://ens.dk"
_DOCS_URL = "https://ens.dk/en/energy-sources/monthly-and-yearly-production"
_SHAPES_URL = (
    "https://ens.dk/en/energy-sources/oil-and-gas-related-data/shape-files-oil-and-gas-maps"
)
_DRILLING_URL = "https://ens.dk/en/energy-sources/oil-and-gas-related-data/drilling-activities"
_ENS_UTM_CRS = "EPSG:23031"
_ED50_CRS = "EPSG:4230"

FIRST_YEAR = 2018
#: Ideal-gas reference-temperature factor converting 0 °C Nm³ to 15 °C Sm³ (at 101.325 kPa).
NM3_TO_SM3: float = 288.15 / 273.15

_REGION = "Danish North Sea"
_ENVIRONMENT = "offshore"

#: Link labels on the ENS shapefile / drilling pages that name each geo download.
_GEO_LINK_LABELS: dict[schema.GeoKind, tuple[str, str, str]] = {
    schema.GeoKind.FIELDS: (_SHAPES_URL, "field delineations", "denmark_fields.zip"),
    schema.GeoKind.FACILITIES: (_SHAPES_URL, "offshore installations", "denmark_facilities.zip"),
    schema.GeoKind.WELLS: (_DRILLING_URL, "all oil and gas wells", "denmark_wells.xlsx"),
}

# ENS labels months in English, with the occasional Danish spelling ("Oktober 2026").
_MONTHS: dict[str, int] = {
    "january": 1,
    "januar": 1,
    "february": 2,
    "februar": 2,
    "march": 3,
    "marts": 3,
    "april": 4,
    "may": 5,
    "maj": 5,
    "june": 6,
    "juni": 6,
    "july": 7,
    "juli": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "oktober": 10,
    "november": 11,
    "december": 12,
}

# Zero-width marks in link labels; some 2023 reports use NUL as the thousands separator.
_INVISIBLE_RE = re.compile("[\x00\u200b-\u200f\u2060\ufeff]")
_LINK_RE = re.compile(r"<a\b[^>]*\bhref=\"([^\"]+)\"[^>]*>(.*?)</a>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_TBODY_RE = re.compile(r"<tbody\b.*?</tbody>", re.S | re.I)
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S | re.I)
_TR_SPLIT_RE = re.compile(r"<tr\b", re.I)
_MONTH_LABEL_RE = re.compile(r"^([A-Za-zæøå]+)\s+(\d{4})$", re.I)
_TITLE_RE = re.compile(r"Production of Oil, Gas and Water for ([A-Za-zæøå]+)\s+(\d{4})", re.I)
_MONTH_YEAR_RE = re.compile(r"\b([A-Za-zæøå]+)\s+(\d{4})\b")
# PDFs may break the unit across lines ("Gas, MM" / "Nm³ October 2026"), so match only the scale.
_SECTION_RE = re.compile(r"^(Oil|Gas|Water)\s*,\s*(MM|M)(?=\s|$)", re.I)
_END_SECTION_RE = re.compile(r"^(Use of produced gas|Notes)\b", re.I)
_NIL = "-"  # ENS prints "-" for no volume
_VALUE = r"(?:-|\d[\d.,]*)"
_ROW_RE = re.compile(rf"^(?P<name>[^\d\s-].*?)\s+(?P<monthly>{_VALUE})(?:\s+{_VALUE}){{4}}$")
_DMS_RE = re.compile(r"^\s*(\d+)\s*°\s*(\d+)\s*'\s*([\d.,]*)\s*\"?\s*$")
_PART_SUFFIX_RE = re.compile(r"\s+-\s+.*\bpart$", re.I)
_AREA_SUFFIX_RE = re.compile(r"\s*\([^)]*\barea\)$", re.I)

#: Section -> (canonical rate column, unit kind).
_SECTIONS: dict[str, tuple[str, Literal["liquid", "gas"]]] = {
    "oil": ("oil_prod", "liquid"),
    "gas": ("gas_prod", "gas"),
    "water": ("water_prod", "liquid"),
}
_RATE_COLUMNS: tuple[str, ...] = tuple(col for col, _ in _SECTIONS.values())
_UNIT_SCALE: dict[str, float] = {"M": 1_000.0, "MM": 1_000_000.0}
_NON_FIELD_ROWS = frozenset({"TOTAL", "FIELD"})

#: Field-delineation names whose production is reported under another name.
_FIELD_ALIASES: dict[str, str] = {
    "TYRA SOUTHEAST": "Tyra SE",
    "SOUTH ARNE": "Syd Arne",
}


def _clean_text(value: str) -> str:
    text = _INVISIBLE_RE.sub("", html.unescape(value)).replace("\xa0", " ")
    return " ".join(text.split())


def _parse_month_label(label: str) -> tuple[int, int] | None:
    match = _MONTH_LABEL_RE.match(_clean_text(label))
    if match is None:
        return None
    month = _MONTHS.get(match.group(1).lower())
    return None if month is None else (int(match.group(2)), month)


def _si_links_cell(page_html: str) -> str:
    """Return the first column (SI units) of the monthly-production table."""
    head = page_html.find("SI Units")
    if head < 0:
        raise ValueError("ENS monthly production page has no 'SI Units' table")
    tbody = _TBODY_RE.search(page_html, head)
    cell = _TD_RE.search(tbody.group(0)) if tbody else None
    if cell is None:
        raise ValueError("ENS monthly production table has no SI-units column")
    return cell.group(1)


def monthly_report_links(page_html: str) -> list[tuple[int, int, str]]:
    """Extract ``(year, month, absolute_url)`` for every SI-unit monthly report link."""
    links: dict[tuple[int, int], str] = {}
    for href, label in _LINK_RE.findall(_si_links_cell(page_html)):
        ym = _parse_month_label(_TAG_RE.sub("", label))
        if ym is None or ym in links:
            continue
        links[ym] = urljoin(_SITE_URL, href.strip())
    if not links:
        raise ValueError("no monthly report links found in the ENS SI-units column")
    return sorted((y, m, url) for (y, m), url in links.items())


def _find_download_link(page_html: str, label: str, page_url: str) -> str:
    want = label.lower()
    for href, text in _LINK_RE.findall(page_html):
        if want in _clean_text(_TAG_RE.sub("", text)).lower():
            return urljoin(page_url, href.strip())
    raise ValueError(f"no {label!r} download link on {page_url}")


def _report_key(year: int, month: int, url: str) -> str:
    ext = ".htm" if url.lower().endswith((".htm", ".html")) else ".pdf"
    return f"denmark_{year:04d}_{month:02d}{ext}"


def _year_wanted(y: int, *, year: int | None, recent: bool, current_year: int) -> bool:
    if year is not None:
        return y == year
    return not recent or y >= current_year - 1


def _read_bytes(raw: base.RawFile) -> bytes:
    if isinstance(raw, (str, Path)):
        return Path(raw).read_bytes()
    data = raw.read()
    return data if isinstance(data, bytes) else str(data).encode("utf-8")


def _html_lines(text: str) -> list[str]:
    # One line per table row, cells joined by spaces, matching pypdf's row layout.
    lines: list[str] = []
    for row in _TR_SPLIT_RE.split(text):
        cells = _TD_RE.findall(row) or [row]
        line = _clean_text(" ".join(_TAG_RE.sub(" ", c) for c in cells))
        if line:
            lines.append(line)
    return lines


def _decode_html(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def report_lines(raw: base.RawFile) -> list[str]:
    """Reduce an ENS monthly report (PDF or HTML) to whitespace-normalized text rows."""
    data = _read_bytes(raw)
    if data.startswith(b"%PDF"):
        reader = pypdf.PdfReader(io.BytesIO(data))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        lines = [line for line in (_clean_text(x) for x in text.splitlines()) if line]
        if not lines:
            raise base.UnreadableFileError("ENS report PDF has no extractable text (image-only)")
        return lines
    return _html_lines(_decode_html(data))


def _month_in(line: str, pattern: re.Pattern[str]) -> tuple[int, int] | None:
    for match in pattern.finditer(line):
        month = _MONTHS.get(match.group(1).lower())
        if month is not None:
            return int(match.group(2)), month
    return None


def _report_period(lines: list[str]) -> tuple[int, int]:
    """Report month from the title, else from the first section header (Aug-Oct 2022 lack one)."""
    for line in lines:
        found = _month_in(line, _TITLE_RE)
        if found is not None:
            return found
    for line in lines:
        if _SECTION_RE.match(line):
            found = _month_in(line, _MONTH_YEAR_RE)
            if found is not None:
                return found
    raise ValueError("not an ENS monthly production report: no report month found")


type _Sections = dict[str, tuple[float, list[tuple[str, str]]]]


def _section_rows(lines: list[str]) -> _Sections:
    """Group ``(field, monthly token)`` rows by section, with each section's unit scale."""
    sections: _Sections = {}
    current: str | None = None
    for line in lines:
        header = _SECTION_RE.match(line)
        if header is not None:
            current = header.group(1).lower()
            sections[current] = (_UNIT_SCALE[header.group(2).upper()], [])
            continue
        if _END_SECTION_RE.match(line):
            current = None
            continue
        row = _ROW_RE.match(line) if current is not None else None
        if row is not None and current is not None:
            sections[current][1].append((row.group("name"), row.group("monthly")))
    missing = sorted(set(_SECTIONS) - set(sections))
    if missing:
        raise ValueError(f"ENS monthly report is missing sections: {missing}")
    return sections


def _detect_locale(sections: _Sections) -> Literal["eu", "iso"]:
    tokens = [tok for _, rows in sections.values() for _, tok in rows if tok != _NIL]
    return base.detect_number_locale(tokens, default="iso")


def _token_value(token: str, locale: Literal["eu", "iso"]) -> float:
    if token == _NIL:
        return 0.0
    value = base.parse_locale_float(token, locale=locale)
    if value is None:
        raise ValueError(f"unparseable ENS volume {token!r}")
    return value


def _check_total(section: str, values: dict[str, float], total: float | None) -> None:
    # A missing Total row means rows failed to parse; rounding to 0.1 allows 0.05 per row.
    if total is None:
        raise ValueError(f"ENS {section} section has no parseable Total row")
    tolerance = 0.05 * (len(values) + 1) + 1e-6
    if abs(sum(values.values()) - total) > tolerance:
        raise ValueError(
            f"ENS {section} fields sum to {sum(values.values()):.1f}, report total is {total:.1f}"
        )


def _section_volumes(
    section: str,
    rows: list[tuple[str, str]],
    locale: Literal["eu", "iso"],
) -> dict[str, float]:
    """Monthly volume per field name (report units), checked against the Total row."""
    values: dict[str, float] = {}
    total: float | None = None
    for name, token in rows:
        value = _token_value(token, locale)
        key = name.upper()
        if key == "TOTAL":
            total = value
        elif key not in _NON_FIELD_ROWS:
            values[name] = values.get(name, 0.0) + value
    _check_total(section, values, total)
    return values


def parse_report(raw: base.RawFile) -> pd.DataFrame:
    """Parse one ENS monthly report into field rows of calendar-day rates."""
    lines = report_lines(raw)
    year, month = _report_period(lines)
    sections = _section_rows(lines)
    locale = _detect_locale(sections)
    days = units.days_in_month(year, month)

    records: dict[str, dict[str, Any]] = {}
    for section, (rate_col, kind) in _SECTIONS.items():
        scale, rows = sections[section]
        factor = scale * (units.BBL_PER_M3 if kind == "liquid" else NM3_TO_SM3 / 1_000.0)
        for name, volume in _section_volumes(section, rows, locale).items():
            field_id = schema.normalize_key(name)
            rec = records.setdefault(field_id, {"field_id": field_id, "field_name": name})
            rec[rate_col] = rec.get(rate_col, 0.0) + volume * factor / days

    frame = pd.DataFrame(list(records.values()), columns=["field_id", "field_name", *_RATE_COLUMNS])
    frame[list(_RATE_COLUMNS)] = frame[list(_RATE_COLUMNS)].astype("float64").fillna(0.0)
    active = frame[list(_RATE_COLUMNS)].gt(0.0).any(axis=1)
    frame = frame.loc[active].reset_index(drop=True)
    frame["period"] = f"{year:04d}-{month:02d}-01"
    return frame


def parse_production(raw: base.RawFile) -> pa.Table:
    """Parse an ENS monthly report into a canonical field-level production table."""
    frame = parse_report(raw)
    if frame.empty:
        return schema.empty_production()
    n = len(frame)
    return base.build_production_table(
        source="denmark",
        entity_type=schema.EntityType.FIELD,
        entity_id=frame["field_id"],
        entity_name=frame["field_name"],
        period=frame["period"],
        rates={col: frame[col] for col in _RATE_COLUMNS},
        field_id=frame["field_id"],
        field_name=frame["field_name"],
        region=pd.Series([_REGION] * n, dtype="string"),
        environment=pd.Series([_ENVIRONMENT] * n, dtype="string"),
    )


def production_field_name(delineation_name: str) -> str:
    """Map an ENS field-delineation name to the name used in production reports."""
    name = _AREA_SUFFIX_RE.sub("", _PART_SUFFIX_RE.sub("", _clean_text(delineation_name)))
    return _FIELD_ALIASES.get(name.upper(), name)


def _text_series(series: pd.Series) -> pd.Series:
    text = series.astype("string").map(lambda v: _clean_text(v) if pd.notna(v) else pd.NA)
    return text.astype("string").mask(text == "", pd.NA)


def _read_zipped_shapefile(path: Path) -> gpd.GeoDataFrame:
    with zipfile.ZipFile(path) as zf:
        shp = next((n for n in zf.namelist() if n.lower().endswith(".shp")), None)
    if shp is None:
        raise ValueError(f"no .shp member in {path}")
    gdf = gpd.read_file(f"zip://{path}!{shp}")
    return gdf if gdf.crs is not None else gdf.set_crs(_ENS_UTM_CRS)


def _read_geo_inputs(paths: list[Path]) -> gpd.GeoDataFrame:
    frames = [_read_zipped_shapefile(p) for p in paths]
    non_empty = [f.to_crs(_ENS_UTM_CRS) for f in frames if len(f) > 0]
    if not non_empty:
        return gpd.GeoDataFrame(geometry=gpd.GeoSeries([], crs=_ENS_UTM_CRS), crs=_ENS_UTM_CRS)
    return gpd.GeoDataFrame(pd.concat(non_empty, ignore_index=True), crs=_ENS_UTM_CRS)


def _parse_fields_geo(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    if len(gdf) == 0:
        return schema.empty_geo(schema.GeoKind.FIELDS)
    names = _text_series(gdf["Field"]).map(
        lambda v: production_field_name(v) if pd.notna(v) else pd.NA
    )
    work = gpd.GeoDataFrame(
        {
            "source": "denmark",
            "field_id": names.map(lambda v: schema.normalize_key(v) if pd.notna(v) else ""),
            "field_name": names,
            "region": _REGION,
            "environment": _ENVIRONMENT,
        },
        geometry=gdf.geometry.make_valid(),
        crs=gdf.crs,
    )
    work = work.loc[work["field_id"] != ""]
    if len(work) == 0:
        return schema.empty_geo(schema.GeoKind.FIELDS)
    dissolved = work.dissolve(by="field_id", as_index=False, aggfunc="first")
    dissolved["area_km2"] = (dissolved.to_crs(_ENS_UTM_CRS).area / 1_000_000.0).astype("float32")
    return geo.prepare_geo(dissolved, schema.GeoKind.FIELDS, crs=str(gdf.crs))


def facility_field(name: str, field_names: tuple[str, ...]) -> str | None:
    """Longest production field name that prefixes an installation name (``Tyra SEA``)."""
    upper = name.upper()
    for prefix, field in _INSTALLATION_ALIASES.items():
        if upper.startswith(prefix):
            return field
    return max((f for f in field_names if upper.startswith(f.upper())), key=len, default=None)


#: Installations named after a reservoir segment rather than the field that reports it.
_INSTALLATION_ALIASES: dict[str, str] = {"STINE": "Siri"}

#: Production field names (monthly reports), used to link installations to fields.
_PRODUCTION_FIELDS: tuple[str, ...] = (
    "Cecilie",
    "Dagmar",
    "Dan",
    "Gorm",
    "Halfdan",
    "Harald",
    "Hejre",
    "Kraka",
    "Lulita",
    "Nini",
    "Ravn",
    "Regnar",
    "Roar",
    "Rolf",
    "Siri",
    "Skjold",
    "Solsort",
    "Svend",
    "Syd Arne",
    "Tyra",
    "Tyra SE",
    "Valdemar",
)


def _start_year(series: pd.Series) -> pd.Series:
    years = pd.to_numeric(series, errors="coerce")
    return years.where(years.between(1900, 2100)).round().astype("Int32")


def _parse_facilities_geo(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    if len(gdf) == 0:
        return schema.empty_geo(schema.GeoKind.FACILITIES)
    code = _text_series(gdf["ID"])
    name = _text_series(gdf["Name"])
    facility_id = code.fillna(name).map(lambda v: schema.normalize_key(v) if pd.notna(v) else "")
    out = gpd.GeoDataFrame(
        {
            "source": "denmark",
            "facility_id": facility_id,
            "facility_code": code,
            "facility_name": name,
            "facility_type": _text_series(gdf["Category"]),
            "fields": name.map(
                lambda v: facility_field(v, _PRODUCTION_FIELDS) if pd.notna(v) else None
            ).astype("string"),
            "operator": _text_series(gdf["Operator"]),
            "status": _text_series(gdf["Current_St"]),
            "start_year": _start_year(gdf["Production"]),
            "water_depth_m": pd.to_numeric(gdf["Water_dept"], errors="coerce").astype("float32"),
        },
        geometry=gdf.geometry,
        crs=gdf.crs,
    )
    out = out.loc[out["facility_id"] != ""].drop_duplicates(subset=["facility_id"], keep="first")
    return geo.prepare_geo(out, schema.GeoKind.FACILITIES, crs=str(gdf.crs))


def dms_to_degrees(value: object) -> float | None:
    """Parse ENS ``DD°MM'SS,s"`` coordinates (seconds may be blank) to decimal degrees."""
    if not isinstance(value, str):
        return None
    match = _DMS_RE.match(value)
    if match is None:
        return None
    seconds_text = match.group(3).replace(",", ".").strip(".")
    seconds = float(seconds_text) if seconds_text else 0.0
    minutes = int(match.group(2))
    if minutes >= 60 or seconds >= 60:
        return None
    return int(match.group(1)) + minutes / 60.0 + seconds / 3600.0


def _ens_date(series: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(series.astype("string").str.strip(), format="%d_%m_%Y", errors="coerce")
    return parsed.dt.strftime("%Y-%m-%d").astype("string")


def _well_points(lat: pd.Series, lon: pd.Series) -> list[Point | None]:
    points: list[Point | None] = []
    for y, x in zip(lat.map(dms_to_degrees), lon.map(dms_to_degrees), strict=True):
        ok = y is not None and x is not None and np.isfinite(y) and np.isfinite(x)
        points.append(Point(x, y) if ok else None)
    return points


def _read_wells_frame(paths: list[Path]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for path in paths:
        reader = fastexcel.read_excel(path.read_bytes())
        sheet = "WellsDK" if "WellsDK" in reader.sheet_names else reader.sheet_names[0]
        frames.append(reader.load_sheet(sheet, dtypes="string").to_pandas())
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _parse_wells_geo(frame: pd.DataFrame) -> gpd.GeoDataFrame:
    if frame.empty:
        return schema.empty_geo(schema.GeoKind.WELLS)
    required = {"Well name", "N. Latitude", "E. Longitude"}
    if not required.issubset(frame.columns):
        raise ValueError(f"not an ENS wells workbook; columns: {sorted(frame.columns)}")
    name = _text_series(frame["Well name"])
    location = _text_series(frame["Location"]).str.lower()
    out = gpd.GeoDataFrame(
        {
            "source": "denmark",
            "well_id": name.map(lambda v: schema.normalize_key(v) if pd.notna(v) else ""),
            "well_name": name,
            "region": location.map({"offshore": _REGION}).astype("string"),
            "environment": location.where(location.isin(["onshore", "offshore"])),
            "operator": _text_series(frame["Operator"]),
            "status": _text_series(frame["Classification"]).str.capitalize(),
            "spud_date": _ens_date(frame["Spud date"]),
            "completion_date": _ens_date(frame["Comp. date"]),
        },
        geometry=_well_points(frame["N. Latitude"], frame["E. Longitude"]),
        crs=_ED50_CRS,
    )
    out = out.loc[out["well_id"] != ""].drop_duplicates(subset=["well_id"], keep="first")
    return geo.prepare_geo(out, schema.GeoKind.WELLS, crs=_ED50_CRS)


@base.register
class Denmark(base.Source):
    """Denmark Danish Energy Agency (ENS) connector."""

    name = "denmark"
    country = "Denmark"
    country_code = "DK"
    publisher = "Danish Energy Agency (ENS)"
    entity_type = schema.EntityType.FIELD
    docs_url = _DOCS_URL
    licence = (
        "Danish Energy Agency public data — no explicit licence posted on ens.dk;"
        " reused with attribution to the Danish Energy Agency."
    )
    licence_url = _DOCS_URL
    methodology_note = (
        "Oil includes condensate. Gas rates are converted from ENS's 0 °C normal cubic metre "
        "(Nm³) reference condition to 15 °C Sm³ (* 288.15 / 273.15). Monthly volumes are "
        "published rounded to 0.1 thousand m³ (oil, water) or 0.1 million Nm³ (gas)."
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
        """List one remote per monthly SI-unit report (2018-present) on the ENS page."""
        if base.normalize_environment_filter(environment, self.name) == "onshore":
            return []
        if year is not None and year < FIRST_YEAR:
            return []
        with base.open_client(client) as http:
            page = base.get_with_retry(http, _DOCS_URL).text
        current_year = datetime.now(tz=UTC).year
        return [
            base.RemoteFile(url=url, key=_report_key(y, m, url), year_min=y, year_max=y)
            for y, m, url in monthly_report_links(page)
            if _year_wanted(y, year=year, recent=recent, current_year=current_year)
        ]

    def parse_production(self, raw: base.RawFile) -> pa.Table:
        """Parse one ENS monthly report (HTML or PDF) into canonical field rates."""
        return parse_production(raw)

    def fetch_geo(
        self,
        kind: schema.GeoKind,
        dest_dir: Path,
        *,
        client: httpx2.Client | None = None,
    ) -> list[base.DownloadResult]:
        """Resolve the current ENS shapefile / workbook link for ``kind`` and download it."""
        page_url, label, filename = _GEO_LINK_LABELS[kind]
        with base.open_client(client) as http:
            page = base.get_with_retry(http, page_url).text
            url = _find_download_link(page, label, page_url)
            return [base.download_file(http, url, dest_dir / filename)]

    def parse_geo(self, kind: schema.GeoKind, paths: list[Path]) -> gpd.GeoDataFrame:
        """Parse ENS shapefiles / wells workbook into canonical EPSG:4326 GeoDataFrames."""
        if kind is schema.GeoKind.WELLS:
            return _parse_wells_geo(_read_wells_frame(paths))
        gdf = _read_geo_inputs(paths)
        if kind is schema.GeoKind.FIELDS:
            return _parse_fields_geo(gdf)
        if kind is schema.GeoKind.FACILITIES:
            return _parse_facilities_geo(gdf)
        raise ValueError(f"unsupported geo kind: {kind!r}")  # pragma: no cover
