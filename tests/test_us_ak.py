"""Tests for the USA — Alaska (AOGCC Data Miner + ADNR GIS) connector."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

import geopandas as gpd
import httpx2
import numpy as np
import pandas as pd
import pytest
import shapely
from hypothesis import given
from hypothesis import strategies as st

from ogprod import audit, export_web, schema, sources, store, units
from ogprod.sources import base, us_ak

_CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    "</Types>"
)

_ROOT_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/>'
    "</Relationships>"
)

_WORKBOOK_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
    "</workbook>"
)

_WORKBOOK_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
    'Target="worksheets/sheet1.xml"/>'
    "</Relationships>"
)


def _make_xlsx_bytes(headers: list[str], rows: list[list[object]]) -> bytes:
    """Build a minimal valid ``.xlsx`` workbook in memory using inline strings."""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
    ]
    for r_idx, row in enumerate([headers, *rows], start=1):
        cells: list[str] = []
        for value in row:
            if value is None:
                cells.append('<c t="inlineStr"><is><t></t></is></c>')
            else:
                cells.append(f'<c t="inlineStr"><is><t>{escape(str(value))}</t></is></c>')
        lines.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    lines.append("</sheetData></worksheet>")
    sheet_xml = "".join(lines).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _ROOT_RELS_XML)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _WORKBOOK_RELS_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def _make_zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in members.items():
            zf.writestr(name, payload)
    return buf.getvalue()


def _sample_prod_xlsx() -> bytes:
    headers = [
        "Api",
        "Permit",
        "WellName",
        "OperatorName",
        "WellStatus",
        "AreaName",
        "FieldName",
        "PadName",
        "PoolName",
        "ReportDate",
        "ProductionType",
        "ProductionMethod",
        "OilProduced",
        "GasProduced",
        "WaterProduced",
        "DaysProduced",
    ]
    rows: list[list[object]] = [
        # Two pools on the same well-month in Prudhoe Bay (must be summed)
        [
            "50029200010000",
            "100001",
            "PBU A-01",
            "Hilcorp North Slope, LLC",
            "Oil well, single completion",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "PAD A",
            "PRUDHOE OIL",
            "2/1/2024 12:00:00 AM",
            "Oil Production",
            "Flowing",
            "29000",
            "58000",
            "14500",
            "29",
        ],
        [
            "50029200010000",
            "100001",
            "PBU A-01",
            "Hilcorp North Slope, LLC",
            "Oil well, single completion",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "PAD A",
            "AURORA OIL",
            "2/1/2024 12:00:00 AM",
            "Oil Production",
            "Flowing",
            "14500",
            "29000",
            "0",
            "29",
        ],
        # All-zero shut-in row (must be dropped)
        [
            "50029200020000",
            "100002",
            "PBU A-02",
            "Hilcorp North Slope, LLC",
            "Shut-In",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "PAD A",
            "PRUDHOE OIL",
            "2/1/2024 12:00:00 AM",
            "Oil Production",
            "Shut-In",
            "0",
            "0",
            "0",
            "0",
        ],
        # Offshore Cook Inlet well in McArthur River
        [
            "50883200030000",
            "100003",
            "MCR G-01",
            "Hilcorp Alaska, LLC",
            "Oil well, single completion",
            "COOK INLET BASIN",
            "MCARTHUR RIVER",
            "GRAYLING",
            "HEMLOCK OIL",
            "3/1/2024 12:00:00 AM",
            "Oil Production",
            "Gas Lift",
            "3100",
            "6200",
            "9300",
            "31",
        ],
    ]
    return _make_xlsx_bytes(headers, rows)


def _sample_inj_xlsx() -> bytes:
    headers = [
        "Api",
        "Permit",
        "WellName",
        "OperatorName",
        "WellStatus",
        "AreaName",
        "FieldName",
        "PadName",
        "PoolName",
        "ReportDate",
        "InjectionType",
        "InjectionMethod",
        "LiquidVolume",
        "GasVolume",
        "DaysInjected",
    ]
    rows: list[list[object]] = [
        # Overlaps with PBU A-01 production in 2024-02 (WAG outer-merge test)
        [
            "50029200010000",
            "100001",
            "PBU A-01",
            "Hilcorp North Slope, LLC",
            "Water alt gas injection",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "PAD A",
            "PRUDHOE OIL",
            "2/1/2024 12:00:00 AM",
            "Injection (Enhanced Recovery)",
            "Miscible Inj (WAG)",
            "5800",
            "29000",
            "29",
        ],
        # Pure injector well
        [
            "50029200040000",
            "100004",
            "PBU INJ-04",
            "Hilcorp North Slope, LLC",
            "Water injection, single completion",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "PAD B",
            "PRUDHOE OIL",
            "2/1/2024 12:00:00 AM",
            "Injection (Enhanced Recovery)",
            "Water Injection",
            "29000",
            "0",
            "29",
        ],
        # Pre-1919 sentinel date row (must be dropped)
        [
            "50029200040000",
            "100004",
            "PBU INJ-04",
            "Hilcorp North Slope, LLC",
            "Water injection, single completion",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "PAD B",
            "PRUDHOE OIL",
            "1/1/1900 12:00:00 AM",
            "Injection (Enhanced Recovery)",
            "Water Injection",
            "1000",
            "0",
            "1",
        ],
    ]
    return _make_xlsx_bytes(headers, rows)


def _sample_ngl_xlsx() -> bytes:
    headers = [
        "FacilityNumber",
        "FacilityName",
        "OperatorName",
        "AreaName",
        "FieldName",
        "PoolName",
        "ReportDate",
        "NglProduced",
        "DaysProduced",
    ]
    rows: list[list[object]] = [
        [
            "290000001",
            "PBU CGF",
            "Hilcorp North Slope, LLC",
            "North Slope",
            "PRUDHOE BAY",
            "PRUDHOE OIL",
            "2/1/2024 12:00:00 AM",
            "29000",
            "29",
        ],
        [
            "290000001",
            "PBU CGF",
            "Hilcorp North Slope, LLC",
            "North Slope",
            "PRUDHOE BAY",
            "LISBURNE OIL",
            "2/1/2024 12:00:00 AM",
            "14500",
            "29",
        ],
        [
            "290000002",
            "DIU Endicott",
            "Hilcorp Alaska, LLC",
            "North Slope",
            "ENDICOTT",
            "ENDICOTT OIL",
            "2/1/2024 12:00:00 AM",
            "0",
            "0",
        ],
    ]
    return _make_xlsx_bytes(headers, rows)


def _sample_wells_xlsx() -> bytes:
    headers = [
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
    rows: list[list[object]] = [
        # NAD 83 reported coords, onshore North Slope
        [
            "50029200010000",
            "PBU A-01",
            "Hilcorp North Slope, LLC",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "Oil well, single completion",
            "1/15/1978 12:00:00 AM",
            "3/20/1978 12:00:00 AM",
            "No",
            "70.3100",
            "-148.6700",
            "70.3095",
            "-148.6720",
            "70.3096",
            "-148.6721",
        ],
        # NAD 83 calculated fallback, offshore Cook Inlet
        [
            "50883200030000",
            "MCR G-01",
            "Hilcorp Alaska, LLC",
            "COOK INLET BASIN",
            "MCARTHUR RIVER",
            "Oil well, single completion",
            "5/10/1968 12:00:00 AM",
            "8/12/1968 12:00:00 AM",
            "Yes",
            None,
            None,
            None,
            None,
            "60.8350",
            "-151.5800",
        ],
        # NAD 27 fallback only, onshore North Slope injector
        [
            "50029200040000",
            "PBU INJ-04",
            "Hilcorp North Slope, LLC",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "Water injection, single completion",
            "6/1/1980 12:00:00 AM",
            "9/1/1980 12:00:00 AM",
            "No",
            "70.3200",
            "-148.7000",
            None,
            None,
            None,
            None,
        ],
        # Swapped NAD 27 typo (-151.6 lat!) + exploratory placeholder field
        [
            "50009100090000",
            "WILDCAT 1",
            "Test Op",
            "COOK INLET BASIN",
            "*EXPLORATORY",
            "Plugged & Abandoned",
            None,
            None,
            "No",
            "-151.6091",
            "60.5000",
            None,
            None,
            None,
            None,
        ],
        # Historical non-unitized field well (Katalla) for metadata-only field row
        [
            "50069100010000",
            "KATALLA 1",
            "Chilkat Oil Co.",
            "GULF OF AK BASIN",
            "KATALLA",
            "Plugged & Abandoned",
            "5/1/1902 12:00:00 AM",
            "8/1/1902 12:00:00 AM",
            "No",
            None,
            None,
            None,
            None,
            "60.1950",
            "-144.5200",
        ],
    ]
    return _make_xlsx_bytes(headers, rows)


def _sample_units_geojson(*, operator_col: str = "UnitOperator") -> str:
    gdf = gpd.GeoDataFrame(
        {
            "UnitCode": ["PB", "PT", "DI"],
            "UnitName": ["Prudhoe Bay", "Point Thomson", "Duck Island"],
            "Status": ["Active", "Active", "Active"],
            "IsProducing": ["y", "y", "y"],
            operator_col: ["Hilcorp North Slope, LLC", "Hilcorp Alaska LLC", "Hilcorp Alaska LLC"],
            "Region": ["NS", "NS", "NS"],
        },
        geometry=[
            shapely.box(-148.9, 70.2, -148.4, 70.4),
            shapely.box(-146.5, 70.1, -146.0, 70.2),
            shapely.box(-148.1, 70.25, -147.8, 70.35),
        ],
        crs="EPSG:4326",
    )
    return gdf.to_json()


def _sample_pa_geojson() -> str:
    gdf = gpd.GeoDataFrame(
        {
            "PACode": ["MCR1", "MCR2", "BH1", "PBU1"],
            "PAName": [
                "McArthur River Hemlock Oil Pool PA",
                "McArthur River Middle Kenai G Oil Pool PA",
                "Gas Pool #1 PA",
                "Oil Rim PA",
            ],
            "UnitName": [
                "Trading Bay Unit",
                "Trading Bay Unit",
                "Birch Hill Unit",
                "Prudhoe Bay Unit",
            ],
            "Status": ["Active", "Active", "Active", "Active"],
            "Region": ["CI", "CI", "CI", "NS"],
        },
        geometry=[
            shapely.box(-151.65, 60.80, -151.55, 60.86),
            shapely.box(-151.58, 60.82, -151.50, 60.88),
            shapely.box(-150.90, 60.85, -150.80, 60.90),
            shapely.box(-148.8, 70.25, -148.5, 70.35),
        ],
        crs="EPSG:4326",
    )
    return gdf.to_json()


def test_connector_registered() -> None:
    assert "us-ak" in sources.available()
    conn = sources.get("us-ak")
    assert conn.name == "us-ak"
    assert conn.country == "US (AK)"
    assert conn.country_code == "US"
    assert conn.entity_type is schema.EntityType.WELL
    assert conn.web_wells is True
    assert conn.search_all_wells is False
    assert conn.methodology_note is not None


def test_discover_production_filters() -> None:
    conn = sources.get("us-ak")
    full = conn.discover_production()
    assert [f.key for f in full] == ["aogcc_dataminer_all"]
    assert full[0].year_min == 1919

    recent = conn.discover_production(recent=True)
    assert [f.key for f in recent] == ["aogcc_post2000"]
    assert recent[0].year_min == 2000

    post = conn.discover_production(year=2025)
    assert [f.key for f in post] == ["aogcc_post2000"]

    pre = conn.discover_production(year=1985)
    assert [f.key for f in pre] == ["aogcc_dataminer_all"]

    assert [f.key for f in conn.discover_production(environment="offshore")] == [
        "aogcc_dataminer_all"
    ]
    with pytest.raises(ValueError, match="us-ak environment"):
        conn.discover_production(environment="deepwater")


def test_parse_production_bundle_merges_pools_injection_and_ngl() -> None:
    bundle = _make_zip_bytes(
        {
            "wellproductionpost2000.xlsx": _sample_prod_xlsx(),
            "wellinjection.xlsx": _sample_inj_xlsx(),
            "naturalgasliquid.xlsx": _sample_ngl_xlsx(),
            "wells.xlsx": _sample_wells_xlsx(),
        }
    )
    table = us_ak.parse_production(io.BytesIO(bundle))
    df = table.to_pandas()

    # 3 well rows (PBU A-01 merged prod+inj, MCR G-01 prod, PBU INJ-04 inj-only)
    # + 1 field NGL row (PRUDHOE BAY 2024-02)
    assert len(df) == 4
    assert set(df["source"]) == {"us-ak"}
    assert set(df["region"]) == {"Alaska"}

    # Check WAG overlap row: PBU A-01 in leap-year Feb 2024 (29 days)
    pbu = df[(df["entity_type"] == "well") & (df["entity_id"] == "50029200010000")].iloc[0]
    assert pbu["field_id"] == "PRUDHOE BAY"
    assert pbu["field_name"] == "Prudhoe Bay"
    assert pbu["basin"] == "North Slope"
    assert pbu["environment"] == "onshore"
    assert pbu["period"] == date(2024, 2, 1)
    assert pbu["oil_prod"] == pytest.approx((29000 + 14500) / 29.0, rel=1e-5)
    assert pbu["gas_prod"] == pytest.approx(
        (58000 + 29000) * units.volume_factor("mcf", "e3m3") / 29.0, rel=1e-5
    )
    assert pbu["water_prod"] == pytest.approx(14500 / 29.0, rel=1e-5)
    assert pbu["water_inj"] == pytest.approx(5800 / 29.0, rel=1e-5)
    assert pbu["gas_inj"] == pytest.approx(
        29000 * units.volume_factor("mcf", "e3m3") / 29.0, rel=1e-5
    )
    assert np.isnan(pbu["ngl_prod"])

    # Check offshore Cook Inlet well
    mcr = df[df["entity_id"] == "50883200030000"].iloc[0]
    assert mcr["field_id"] == "MCARTHUR RIVER"
    assert mcr["field_name"] == "McArthur River"
    assert mcr["basin"] == "Cook Inlet"
    assert mcr["environment"] == "offshore"
    assert mcr["oil_prod"] == pytest.approx(3100 / 31.0, rel=1e-5)

    # Check injection-only well (1900-01-01 sentinel must be dropped)
    inj_rows = df[df["entity_id"] == "50029200040000"]
    assert len(inj_rows) == 1
    assert inj_rows.iloc[0]["water_inj"] == pytest.approx(29000 / 29.0, rel=1e-5)
    assert np.isnan(inj_rows.iloc[0]["oil_prod"])

    # Check field-level NGL row
    ngl_row = df[df["entity_type"] == "field"].iloc[0]
    assert ngl_row["entity_id"] == "PRUDHOE BAY"
    assert ngl_row["field_id"] == "PRUDHOE BAY"
    assert ngl_row["ngl_prod"] == pytest.approx((29000 + 14500) / 29.0, rel=1e-5)
    assert np.isnan(ngl_row["oil_prod"])


def test_parse_production_standalone_xlsx_and_errors() -> None:
    prod_table = us_ak.parse_production(io.BytesIO(_sample_prod_xlsx()))
    assert prod_table.num_rows == 2

    inj_table = us_ak.parse_production(io.BytesIO(_sample_inj_xlsx()))
    assert inj_table.num_rows == 2

    ngl_table = us_ak.parse_production(io.BytesIO(_sample_ngl_xlsx()))
    assert ngl_table.num_rows == 1

    with pytest.raises(ValueError, match="expected an AOGCC"):
        us_ak.parse_production(io.BytesIO(b"not a zip or xlsx"))


@given(
    year=st.integers(min_value=1960, max_value=2026),
    month=st.integers(min_value=1, max_value=12),
    oil_a=st.floats(min_value=1.0, max_value=1e6, allow_nan=False, allow_infinity=False),
    oil_b=st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False),
    gas_mcf=st.floats(min_value=0.0, max_value=1e7, allow_nan=False, allow_infinity=False),
)
def test_property_multipool_rate_additivity(
    year: int,
    month: int,
    oil_a: float,
    oil_b: float,
    gas_mcf: float,
) -> None:
    """Summing two pools on the same well-month equals calendar-day average of their sum."""
    headers = [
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
    dt_str = f"{month}/1/{year} 12:00:00 AM"
    rows: list[list[object]] = [
        ["50029200010000", "W1", "OP", "ARCTIC SLOPE", "PRUDHOE BAY", dt_str, oil_a, gas_mcf, 0.0],
        ["50029200010000", "W1", "OP", "ARCTIC SLOPE", "PRUDHOE BAY", dt_str, oil_b, 0.0, 0.0],
    ]
    tbl = us_ak.parse_production(io.BytesIO(_make_xlsx_bytes(headers, rows)))
    assert tbl.num_rows == 1
    days = units.days_in_month(year, month)
    row = tbl.to_pandas().iloc[0]
    assert row["period"] == date(year, month, 1)
    assert row["oil_prod"] == pytest.approx((oil_a + oil_b) / days, rel=1e-5)
    assert row["gas_prod"] == pytest.approx(
        gas_mcf * units.volume_factor("mcf", "e3m3") / days, rel=1e-5
    )


@given(
    lat=st.floats(min_value=52.0, max_value=71.0, allow_nan=False, allow_infinity=False),
    lon=st.floats(min_value=-176.0, max_value=-139.0, allow_nan=False, allow_infinity=False),
)
def test_property_valid_alaska_coords_reproject_within_bounds(lat: float, lon: float) -> None:
    """Valid Alaska NAD 83 well coordinates reproject into valid WGS84 Alaska bounds."""
    headers = [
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
    rows: list[list[object]] = [
        [
            "50029200010000",
            "W1",
            "OP",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "Active",
            None,
            None,
            "No",
            None,
            None,
            lat,
            lon,
            None,
            None,
        ]
    ]
    df = us_ak._read_xlsx_bytes(_make_xlsx_bytes(headers, rows))
    pts = us_ak._extract_well_points_wgs84(df)
    pt = pts.iloc[0]
    assert pt is not None
    assert 48.0 <= pt.y <= 74.0
    assert -180.0 <= pt.x <= -129.0


def test_parse_wells_coords_dates_and_placeholders(tmp_path: Path) -> None:
    wells_zip = tmp_path / "wells.zip"
    wells_zip.write_bytes(_make_zip_bytes({"wells.xlsx": _sample_wells_xlsx()}))
    gdf = us_ak.parse_wells([wells_zip])

    assert len(gdf) == 5
    assert gdf.crs is not None
    assert gdf.crs.to_epsg() == 4326
    by_id = gdf.set_index("well_id")

    # NAD 83 reported well
    pbu = by_id.loc["50029200010000"]
    assert pbu["field_id"] == "PRUDHOE BAY"
    assert pbu["basin"] == "North Slope"
    assert pbu["region"] == "Alaska"
    assert pbu["environment"] == "onshore"
    assert pbu["spud_date"] == "1978-01-15"
    assert pbu["completion_date"] == "1978-03-20"
    assert pbu.geometry is not None

    # Offshore Cook Inlet well using NAD 83 calculated fallback
    mcr = by_id.loc["50883200030000"]
    assert mcr["environment"] == "offshore"
    assert mcr["basin"] == "Cook Inlet"
    assert mcr.geometry is not None

    # NAD 27 fallback well
    inj = by_id.loc["50029200040000"]
    assert inj.geometry is not None

    # Swapped NAD 27 typo -> NULL geometry; *EXPLORATORY -> NULL field_id
    wildcat = by_id.loc["50009100090000"]
    assert wildcat.geometry is None
    assert wildcat["field_id"] is None or str(wildcat["field_id"]) == "<NA>"


def test_parse_fields_reconciles_units_pas_and_well_metadata(tmp_path: Path) -> None:
    units_path = tmp_path / "adnr_units.geojson"
    pa_path = tmp_path / "adnr_participating_areas.geojson"
    wells_zip = tmp_path / "wells.zip"
    units_path.write_text(_sample_units_geojson(), encoding="utf-8")
    pa_path.write_text(_sample_pa_geojson(), encoding="utf-8")
    wells_zip.write_bytes(_make_zip_bytes({"wells.xlsx": _sample_wells_xlsx()}))

    gdf = us_ak.parse_fields([units_path, pa_path, wells_zip])
    by_id = gdf.set_index("field_id")

    # Units reconciled: PRUDHOE BAY, PT THOMSON, ENDICOTT (from Duck Island)
    assert {"PRUDHOE BAY", "PT THOMSON", "ENDICOTT"}.issubset(set(by_id.index))
    assert by_id.loc["PT THOMSON", "field_name"] == "Point Thomson"
    assert by_id.loc["PT THOMSON", "operator"] == "Hilcorp Alaska LLC"
    assert by_id.loc["ENDICOTT", "field_name"] == "Endicott"
    assert float(by_id.loc["PRUDHOE BAY", "area_km2"]) > 0.0
    assert by_id.loc["PRUDHOE BAY", "environment"] == "onshore"
    assert by_id.loc["PRUDHOE BAY", "operator"] == "Hilcorp North Slope, LLC"

    # PAs dissolved: MCARTHUR RIVER (2 PAs merged) and BIRCH HILL; Prudhoe Bay PA not duplicated
    assert "MCARTHUR RIVER" in by_id.index
    assert "BIRCH HILL" in by_id.index
    assert by_id.loc["MCARTHUR RIVER", "environment"] == "offshore"
    assert float(by_id.loc["MCARTHUR RIVER", "area_km2"]) > 0.0

    # Metadata-only non-unitized field from wells.zip
    assert "KATALLA" in by_id.index
    assert by_id.loc["KATALLA", "basin"] == "Gulf of Alaska"
    assert by_id.loc["KATALLA"].geometry is None


def test_parse_fields_accepts_legacy_operator_column(tmp_path: Path) -> None:
    units_path = tmp_path / "adnr_units.geojson"
    units_path.write_text(_sample_units_geojson(operator_col="Operator"), encoding="utf-8")

    gdf = us_ak.parse_fields([units_path])
    by_id = gdf.set_index("field_id")
    assert by_id.loc["PRUDHOE BAY", "operator"] == "Hilcorp North Slope, LLC"
    assert "UnitOperator" in us_ak._UNITS_GEOJSON_URL
    assert "IsProducing" in us_ak._UNITS_GEOJSON_URL


def test_facilities_not_implemented(tmp_path: Path) -> None:
    conn = sources.get("us-ak")
    with pytest.raises(NotImplementedError):
        conn.fetch_geo(schema.GeoKind.FACILITIES, tmp_path)
    with pytest.raises(NotImplementedError):
        conn.parse_geo(schema.GeoKind.FACILITIES, [])


def test_end_to_end_ingest_audit_and_export_web(tmp_path: Path) -> None:
    prod_zip = _make_zip_bytes({"wellproductionpost2000.xlsx": _sample_prod_xlsx()})
    inj_zip = _make_zip_bytes({"wellinjection.xlsx": _sample_inj_xlsx()})
    ngl_zip = _make_zip_bytes({"naturalgasliquid.xlsx": _sample_ngl_xlsx()})
    wells_zip = _make_zip_bytes({"wells.xlsx": _sample_wells_xlsx()})
    units_json = _sample_units_geojson()
    pa_json = _sample_pa_geojson()

    def handler(req: httpx2.Request) -> httpx2.Response:
        url = str(req.url)
        if url.endswith("wellproductionpost2000.zip"):
            return httpx2.Response(200, content=prod_zip, request=req)
        if url.endswith("wellinjection.zip"):
            return httpx2.Response(200, content=inj_zip, request=req)
        if url.endswith("naturalgasliquid.zip"):
            return httpx2.Response(200, content=ngl_zip, request=req)
        if url.endswith("wells.zip"):
            return httpx2.Response(200, content=wells_zip, request=req)
        if "Unit_Boundary_Current_" in url:
            if "resultOffset=0" in url:
                return httpx2.Response(200, text=units_json, request=req)
            return httpx2.Response(
                200, json={"type": "FeatureCollection", "features": []}, request=req
            )
        if "Participating_Area_Boundary_Current" in url:
            if "resultOffset=0" in url:
                return httpx2.Response(200, text=pa_json, request=req)
            return httpx2.Response(
                200, json={"type": "FeatureCollection", "features": []}, request=req
            )
        raise AssertionError(f"unexpected URL: {url}")

    data_root = tmp_path / "data"
    out_dir = tmp_path / "web"
    db = store.Store(data_root)
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        summary = db.ingest(
            "us-ak",
            origin="publisher",
            recent=True,
            geo_layers=True,
            client=client,
        )

    assert summary.production_rows == 4
    assert summary.geo_counts["fields"] == 6
    assert summary.geo_counts["wells"] == 5

    report = audit.audit_store(root=data_root, source="us-ak", reference_date=date(2024, 4, 1))
    assert report.errors == ()
    assert report.warnings == ()

    exported = export_web.export_web(data_dir=data_root, out_dir=out_dir, skip_tiles=True)
    assert exported.sources == ("us-ak",)

    meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
    ak_meta = next(s for s in meta["sources"] if s["id"] == "us-ak")
    assert ak_meta["country"] == "US (AK)"
    assert ak_meta["country_code"] == "US"
    assert {"oil_prod", "ngl_prod", "gas_prod", "water_prod", "water_inj", "gas_inj"}.issubset(
        set(ak_meta["available_products"])
    )
    assert ak_meta["methodology_note"] is not None

    llms_text = (out_dir / "llms.txt").read_text(encoding="utf-8")
    assert "`us-ak`" in llms_text


def test_us_ak_ngl_environment_exact_wells_member_and_arcgis_pagination(tmp_path: Path) -> None:
    # 1. NGL rows must carry derived onshore/offshore environment (never NULL).
    ngl_zip = _make_zip_bytes({"naturalgasliquid.xlsx": _sample_ngl_xlsx()})
    ngl_path = tmp_path / "naturalgasliquid.zip"
    ngl_path.write_bytes(ngl_zip)
    ngl_df = us_ak.parse_production(ngl_path).to_pandas()
    assert not ngl_df.empty
    assert ngl_df["environment"].notna().all()
    assert set(ngl_df["environment"]) == {"onshore"}

    # 2. Multi-table archive (wellinjection.xlsx before wells.xlsx) must pick exact wells.xlsx.
    multi_zip = tmp_path / "wells_bundle.zip"
    multi_zip.write_bytes(
        _make_zip_bytes(
            {
                "wellinjection.xlsx": _sample_inj_xlsx(),
                "wells.xlsx": _sample_wells_xlsx(),
            }
        )
    )
    wells_gdf = sources.get("us-ak").parse_geo(schema.GeoKind.WELLS, [multi_zip])
    assert len(wells_gdf) == 5

    # 3. ADNR fields fetch must paginate when exceededTransferLimit is true.
    unit_pages = json.loads(_sample_units_geojson())["features"]
    pa_payload = json.loads(_sample_pa_geojson())
    wells_bytes = _make_zip_bytes({"wells.xlsx": _sample_wells_xlsx()})
    seen_offsets: list[str] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        url = str(req.url)
        if "Unit_Boundary_Current_" in url:
            if "resultOffset=0" in url:
                seen_offsets.append("0")
                return httpx2.Response(
                    200,
                    json={
                        "type": "FeatureCollection",
                        "exceededTransferLimit": True,
                        "features": unit_pages[:1],
                    },
                    request=req,
                )
            seen_offsets.append("1")
            return httpx2.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "exceededTransferLimit": False,
                    "features": unit_pages[1:],
                },
                request=req,
            )
        if "Participating_Area_Boundary_Current" in url:
            return httpx2.Response(
                200, json={**pa_payload, "exceededTransferLimit": False}, request=req
            )
        if url.endswith("wells.zip"):
            return httpx2.Response(200, content=wells_bytes, request=req)
        raise AssertionError(f"unexpected URL: {url}")

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        downloads = sources.get("us-ak").fetch_geo(schema.GeoKind.FIELDS, tmp_path, client=client)
    assert seen_offsets == ["0", "1"]
    units_merged = json.loads(downloads[0].path.read_text(encoding="utf-8"))
    assert len(units_merged["features"]) == len(unit_pages)


def test_us_ak_post2000_bundle_cleanup_and_env_filter(tmp_path: Path) -> None:
    conn = sources.get("us-ak")
    assert len(conn.discover_production(environment="  OFFSHORE  ")) == 1
    with pytest.raises(ValueError, match="environment"):
        conn.discover_production(environment="deepwater")

    def fail_handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, request=req)

    dest = tmp_path / "post2000.zip"
    with (
        httpx2.Client(transport=httpx2.MockTransport(fail_handler)) as client,
        pytest.raises(httpx2.HTTPStatusError),
    ):
        us_ak._bundle_post2000_zips(client, dest)
    assert list(tmp_path.iterdir()) == []


def test_us_ak_recent_bundle_drops_pre2000_and_preserves_store_history(tmp_path: Path) -> None:
    """Post-2000 --recent bundle must not overwrite pre-2000 well production with injection-only."""
    seed = base.build_production_table(
        source="us-ak",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["50029199500000"]),
        entity_name=pd.Series(["OLD WELL 95"]),
        period=pd.Series([date(1995, 6, 1)]),
        field_id=pd.Series(["PRUDHOE BAY"]),
        field_name=pd.Series(["Prudhoe Bay"]),
        basin=pd.Series(["North Slope"]),
        region=pd.Series(["Alaska"]),
        environment=pd.Series(["onshore"]),
        rates={
            "oil_prod": pd.Series([500.0]),
            "gas_prod": pd.Series([20.0]),
            "water_prod": pd.Series([50.0]),
            "water_inj": pd.Series([100.0]),
            "gas_inj": pd.Series([5.0]),
        },
    )
    data_root = tmp_path / "data"
    store.write_production(seed, root=data_root)

    inj_headers = [
        "Api",
        "WellName",
        "OperatorName",
        "AreaName",
        "FieldName",
        "ReportDate",
        "LiquidVolume",
        "GasVolume",
    ]
    inj_rows: list[list[object]] = [
        [
            "50029199500000",
            "OLD WELL 95",
            "OP",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "6/1/1995 12:00:00 AM",
            "3000",
            "150",
        ],
        [
            "50029200040000",
            "PBU INJ-04",
            "OP",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "2/1/2024 12:00:00 AM",
            "29000",
            "0",
        ],
    ]
    ngl_headers = ["OperatorName", "AreaName", "FieldName", "ReportDate", "NglProduced"]
    ngl_rows: list[list[object]] = [
        ["OP", "North Slope", "PRUDHOE BAY", "6/1/1995 12:00:00 AM", "900"],
        ["OP", "North Slope", "PRUDHOE BAY", "2/1/2024 12:00:00 AM", "29000"],
    ]

    prod_zip = _make_zip_bytes({"wellproductionpost2000.xlsx": _sample_prod_xlsx()})
    inj_zip = _make_zip_bytes({"wellinjection.xlsx": _make_xlsx_bytes(inj_headers, inj_rows)})
    ngl_zip = _make_zip_bytes({"naturalgasliquid.xlsx": _make_xlsx_bytes(ngl_headers, ngl_rows)})
    wells_zip = _make_zip_bytes({"wells.xlsx": _sample_wells_xlsx()})

    def handler(req: httpx2.Request) -> httpx2.Response:
        url = str(req.url)
        if url.endswith("wellproductionpost2000.zip"):
            return httpx2.Response(200, content=prod_zip, request=req)
        if url.endswith("wellinjection.zip"):
            return httpx2.Response(200, content=inj_zip, request=req)
        if url.endswith("naturalgasliquid.zip"):
            return httpx2.Response(200, content=ngl_zip, request=req)
        if url.endswith("wells.zip"):
            return httpx2.Response(200, content=wells_zip, request=req)
        raise AssertionError(f"unexpected URL: {url}")

    db = store.Store(data_root)
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        summary = db.ingest(
            "us-ak",
            origin="publisher",
            recent=True,
            refresh=True,
            geo_layers=False,
            client=client,
        )

    assert all("year=1995" not in str(p) for p in summary.partitions)
    hist = db.production(source="us-ak", start="1995-01", end="1995-12")
    assert len(hist) == 1
    assert hist.iloc[0]["oil_prod"] == pytest.approx(500.0)
    assert hist.iloc[0]["gas_prod"] == pytest.approx(20.0)
    assert hist.iloc[0]["water_prod"] == pytest.approx(50.0)
    assert hist.iloc[0]["water_inj"] == pytest.approx(100.0)
    assert hist.iloc[0]["gas_inj"] == pytest.approx(5.0)

    # Full-history DataMinerAll (with wellproductionpre2000) and standalone injection keep 1995.
    all_bundle = _make_zip_bytes(
        {
            "wellproductionpre2000.xlsx": _make_xlsx_bytes(
                [
                    "Api",
                    "WellName",
                    "OperatorName",
                    "AreaName",
                    "FieldName",
                    "ReportDate",
                    "OilProduced",
                    "GasProduced",
                    "WaterProduced",
                ],
                [
                    [
                        "50029199500000",
                        "OLD WELL 95",
                        "OP",
                        "ARCTIC SLOPE",
                        "PRUDHOE BAY",
                        "6/1/1995 12:00:00 AM",
                        "15000",
                        "0",
                        "0",
                    ]
                ],
            ),
            "wellproductionpost2000.xlsx": _sample_prod_xlsx(),
            "wellinjection.xlsx": _make_xlsx_bytes(inj_headers, inj_rows),
        }
    )
    all_df = us_ak.parse_production(io.BytesIO(all_bundle)).to_pandas()
    assert date(1995, 6, 1) in set(all_df["period"])

    standalone_inj = us_ak.parse_production(io.BytesIO(_make_xlsx_bytes(inj_headers, inj_rows)))
    assert date(1995, 6, 1) in set(standalone_inj.to_pandas()["period"])


def test_us_ak_preserves_missing_water_as_null_not_zero() -> None:
    headers = [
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
    rows: list[list[object]] = [
        # Missing water cell must stay NULL (NaN), whereas explicit "0" stays 0.0.
        [
            "50029200010000",
            "WELL MISSING WATER",
            "OP",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "1/1/2025 12:00:00 AM",
            "3100",
            None,
            None,
        ],
        [
            "50029200020000",
            "WELL ZERO WATER",
            "OP",
            "ARCTIC SLOPE",
            "PRUDHOE BAY",
            "1/1/2025 12:00:00 AM",
            "3100",
            "0",
            "0",
        ],
    ]
    df = us_ak.parse_production(io.BytesIO(_make_xlsx_bytes(headers, rows))).to_pandas()
    by_id = df.set_index("entity_id")
    assert pd.isna(by_id.loc["50029200010000", "water_prod"])
    assert pd.isna(by_id.loc["50029200010000", "gas_prod"])
    assert float(by_id.loc["50029200020000", "water_prod"]) == 0.0
    assert float(by_id.loc["50029200020000", "gas_prod"]) == 0.0
