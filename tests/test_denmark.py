"""Tests for the Denmark Danish Energy Agency (ENS) connector."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import geopandas as gpd
import httpx2
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from shapely.geometry import Point, box

from ogprod import schema, sources, store, units
from ogprod.sources import base, denmark
from ogprod.store import PartialIngestError, Store

_OIL_FACTOR = 1_000.0 * units.BBL_PER_M3
_GAS_FACTOR = 1_000.0 * denmark.NM3_TO_SM3  # MM Nm³ -> e3m3 at 15 °C

_PAGE = """
<h4>Monthly Production*</h4>
<table class="table"><thead><tr>
<th scope="col"><h4>SI Units</h4></th><th scope="col"><h4>Oil Field Units</h4></th>
</tr></thead>
<tbody><tr>
<td style="vertical-align:top;">
<p><a class="link-download" href="/media/8903/download">Oktober 2026</a></p>
<p><a class="link-download" href="/media/7245/download " title="x">​February 2025</a></p>
<p><a class="link-download" href="/sites/default/files/OlieGas/mp202312si.htm">December 2023</a></p>
<p><a class="link-download" href="/media/1/download">Not a month</a></p>
</td>
<td style="vertical-align:top;">
<p><a class="link-download" href="/media/8904/download">Oktober 2026</a></p>
<p><a class="link-download" href="/media/9999/download">November 2026</a></p>
</td>
</tr></tbody></table>
"""

type _Rows = list[tuple[str, str]]


def _html_report(
    title: str | None,
    month: str,
    sections: dict[str, _Rows],
    *,
    thousands: str = "",
) -> bytes:
    units_label = {"Oil": "M m\xb3", "Gas": "MM Nm\xb3", "Water": "M m\xb3"}
    rows = ["<html><head><title>mp</title></head><body><table border>"]
    if title is not None:
        rows.append(f"<tr><td colspan=7><b>{title}</b></td></tr>")
    for name, fields in sections.items():
        rows.append(
            f"<tr><td><b>{name}, {units_label[name]}</b></td><td colspan=2>{month}</td>"
            "<td>Oct17-Dec17</td><td>Oct16-Dec16</td><td rowspan=2>This year</td>"
            f"<td rowspan=23><img src=x.gif alt={name} Production</td></tr>"
        )
        rows.append("<tr><td>Field</td><td>Monthly</td><td>Daily Avg.</td><td>Daily Avg.</td></tr>")
        for field, token in fields:
            cells = "".join(f"<td>{v}</td>" for v in (field, token, "0,1", "-", "0,2", token))
            rows.append(f"<tr>{cells.replace('|', thousands)}</tr>")
    rows.append("<tr><td>Use of produced gas, MM Nm\xb3</td></tr>")
    rows.append(
        "<tr><td>Fuel</td><td>1,0</td><td>1,0</td><td>1,0</td><td>1,0</td><td>1,0</td></tr>"
    )
    rows.append("</table></body></html>")
    return "\n".join(rows).encode("cp1252")


def _tiny_pdf(lines: list[str]) -> bytes:
    """Build a one-page Helvetica PDF with one text row per line (pypdf-extractable)."""
    ops = ["BT", "/F1 9 Tf", "12 TL", "40 800 Td"]
    for line in lines:
        esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({esc}) Tj T*")
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + obj + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    )
    return out.getvalue()


_PDF_LINES = [
    "Danish Production of Oil, Gas and Water for October 2026",
    "Oil, M m3 October 2026 Jul26- Sep26 Jul25- Sep25 This",
    "year",
    "Field Monthly Daily Avg. Daily Avg. Daily Avg.",
    "Dan 69.5 2.2 2.0 2.0 622.0",
    "Syd Arne 1,019.2 0.6 0.4 0.5 1,157.2",
    "Ravn - - - - -",
    "Total 1,088.7 12.0 10.9 11.7 3,396.6",
    "Gas, MM",
    "Nm3 October 2026 Jul26- Sep26 Jul25- Sep25 This",
    "Dan 16.5 0.5 0.5 0.7 174.2",
    "Syd Arne 4.7 0.2 0.1 0.2 44.1",
    "Ravn - - - - -",
    "Total 21.2 9.8 9.3 7.9 2,608.3",
    "Water, M m3 October 2026 Jul26- Sep26 Jul25- Sep25 This",
    "Dan 809.4 26.1 24.7 25.2 7,715.5",
    "Syd Arne 84.5 2.7 2.1 2.9 742.9",
    "Ravn - - - - -",
    "Total 893.9 95.6 85.1 73.6 26,342.7",
    "Use of produced gas, MM Nm3",
    "Fuel 38.5 1.2 1.2 1.2 362.1",
    "Total 302.3 9.8 9.3 4.1 2,089.3",
]


def test_denmark_registered() -> None:
    conn = sources.get("denmark")
    assert conn.country == "Denmark"
    assert conn.country_code == "DK"
    assert conn.entity_type is schema.EntityType.FIELD
    assert conn.methodology_note is not None


def test_monthly_report_links_reads_only_si_column() -> None:
    links = denmark.monthly_report_links(_PAGE)
    assert links == [
        (2023, 12, "https://ens.dk/sites/default/files/OlieGas/mp202312si.htm"),
        (2025, 2, "https://ens.dk/media/7245/download"),
        (2026, 10, "https://ens.dk/media/8903/download"),
    ]


def test_monthly_report_links_requires_si_table() -> None:
    with pytest.raises(ValueError, match="SI Units"):
        denmark.monthly_report_links("<p>moved</p>")


def _page_client() -> httpx2.Client:
    return httpx2.Client(
        transport=httpx2.MockTransport(lambda req: httpx2.Response(200, text=_PAGE, request=req))
    )


def test_discover_production_filters() -> None:
    conn = sources.get("denmark")
    with _page_client() as client:
        remotes = conn.discover_production(client=client)
        assert [r.key for r in remotes] == [
            "denmark_2023_12.htm",
            "denmark_2025_02.pdf",
            "denmark_2026_10.pdf",
        ]
        assert all(r.year_min == r.year_max for r in remotes)
        assert [r.key for r in conn.discover_production(client=client, year=2025)] == [
            "denmark_2025_02.pdf"
        ]
        assert conn.discover_production(client=client, environment="offshore") == remotes
    # Filters that exclude everything answer without an HTTP request.
    assert conn.discover_production(environment="onshore") == []
    assert conn.discover_production(year=2017) == []
    with pytest.raises(ValueError, match="environment"):
        conn.discover_production(environment="deepwater")


_JAN_2018 = {
    "Oil": [("Dan", "95,0"), ("Dagmar", "-"), ("Tyra SE", "1|234,5"), ("Total", "1|329,5")],
    "Gas": [("Dan", "26,4"), ("Dagmar", "-"), ("Tyra SE", "76,9"), ("Total", "103,3")],
    "Water": [("Dan", "809,6"), ("Dagmar", "-"), ("Tyra SE", "82,3"), ("Total", "891,9")],
}


@pytest.mark.parametrize("thousands", [".", "\x00"])
def test_parse_html_report_eu_locale(thousands: str) -> None:
    raw = _html_report(
        "Danish Production of Oil, Gas and Water for January 2018",
        "January 2018",
        _JAN_2018,
        thousands=thousands,
    )
    df = denmark.parse_production(io.BytesIO(raw)).to_pandas().set_index("entity_id")
    # Dagmar reports "-" in every section and is dropped as an inactive field-month.
    assert sorted(df.index) == ["DAN", "TYRA SE"]
    dan = df.loc["DAN"]
    assert dan["period"] == date(2018, 1, 1)
    assert dan["oil_prod"] == pytest.approx(95.0 * _OIL_FACTOR / 31, rel=1e-6)
    assert dan["gas_prod"] == pytest.approx(26.4 * _GAS_FACTOR / 31, rel=1e-6)
    assert dan["water_prod"] == pytest.approx(809.6 * _OIL_FACTOR / 31, rel=1e-6)
    assert df.loc["TYRA SE", "oil_prod"] == pytest.approx(1234.5 * _OIL_FACTOR / 31, rel=1e-6)
    assert set(df["environment"]) == {"offshore"}
    assert set(df["region"]) == {"Danish North Sea"}
    assert set(df["entity_type"]) == {"field"}


def test_parse_html_report_without_title_uses_section_month() -> None:
    raw = _html_report(None, "October 2022", _JAN_2018, thousands=".")
    df = denmark.parse_production(io.BytesIO(raw)).to_pandas()
    assert set(df["period"]) == {date(2022, 10, 1)}


def test_parse_pdf_report_iso_locale(tmp_path: Path) -> None:
    path = tmp_path / "denmark_2026_10.pdf"
    path.write_bytes(_tiny_pdf(_PDF_LINES))
    df = denmark.parse_production(path).to_pandas().set_index("entity_id")
    assert sorted(df.index) == ["DAN", "SYD ARNE"]
    assert set(df["period"]) == {date(2026, 10, 1)}
    syd = df.loc["SYD ARNE"]
    assert syd["entity_name"] == "Syd Arne"
    assert syd["oil_prod"] == pytest.approx(1019.2 * _OIL_FACTOR / 31, rel=1e-6)
    assert syd["gas_prod"] == pytest.approx(4.7 * _GAS_FACTOR / 31, rel=1e-6)


def test_parse_report_flags_only_textless_pdfs_as_unreadable() -> None:
    with pytest.raises(base.UnreadableFileError, match="no extractable text"):
        denmark.parse_production(io.BytesIO(_tiny_pdf([])))
    with pytest.raises(ValueError, match="report month") as exc_info:
        denmark.parse_production(io.BytesIO(_tiny_pdf(["Maintenance"])))
    assert not isinstance(exc_info.value, base.UnreadableFileError)


def test_parse_report_rejects_total_mismatch_and_missing_total() -> None:
    bad_total = {**_JAN_2018, "Oil": [("Dan", "95,0"), ("Total", "99,0")]}
    raw = _html_report("Production of Oil, Gas and Water for May 2019", "May 2019", bad_total)
    with pytest.raises(ValueError, match="report total"):
        denmark.parse_production(io.BytesIO(raw))
    no_total = {**_JAN_2018, "Gas": [("Dan", "26,4")]}
    raw = _html_report("Production of Oil, Gas and Water for May 2019", "May 2019", no_total)
    with pytest.raises(ValueError, match="no parseable Total"):
        denmark.parse_production(io.BytesIO(raw))


def test_parse_report_rejects_unrelated_files() -> None:
    with pytest.raises(ValueError, match="report month"):
        denmark.parse_production(io.BytesIO(b"<html><body>Maintenance</body></html>"))
    missing = {"Oil": _JAN_2018["Oil"]}
    raw = _html_report("Production of Oil, Gas and Water for May 2019", "May 2019", missing)
    with pytest.raises(ValueError, match="missing sections"):
        denmark.parse_production(io.BytesIO(raw))


_tenths = st.integers(min_value=0, max_value=99_999)


def _fmt(tenths: int, locale: str) -> str:
    if tenths == 0:
        return "-"
    text = f"{tenths / 10:,.1f}"
    return text.translate(str.maketrans(",.", ".,")) if locale == "eu" else text


@settings(max_examples=40, deadline=None)
@given(
    volumes=st.dictionaries(
        st.sampled_from(["Dan", "Gorm", "Halfdan", "Syd Arne", "Tyra SE"]),
        st.tuples(_tenths, _tenths, _tenths),
        min_size=1,
    ),
    month=st.integers(min_value=1, max_value=12),
    locale=st.sampled_from(["eu", "iso"]),
)
def test_parse_round_trips_monthly_volumes(
    volumes: dict[str, tuple[int, int, int]], month: int, locale: str
) -> None:
    label = f"{date(2021, month, 1):%B} 2021"
    sections: dict[str, _Rows] = {}
    for idx, name in enumerate(("Oil", "Gas", "Water")):
        rows = [(field, _fmt(v[idx], locale)) for field, v in volumes.items()]
        total = sum(v[idx] for v in volumes.values())
        sections[name] = [*rows, ("Total", _fmt(total, locale))]
    raw = _html_report(f"Production of Oil, Gas and Water for {label}", label, sections)
    df = denmark.parse_production(io.BytesIO(raw)).to_pandas().set_index("entity_name")
    days = units.days_in_month(2021, month)
    active = {f: v for f, v in volumes.items() if any(v)}
    assert set(df.index) == set(active)
    for field, (oil, gas, water) in active.items():
        row = df.loc[field]
        assert row["oil_prod"] * days / _OIL_FACTOR == pytest.approx(oil / 10, abs=1e-3)
        assert row["gas_prod"] * days / _GAS_FACTOR == pytest.approx(gas / 10, abs=1e-3)
        assert row["water_prod"] * days / _OIL_FACTOR == pytest.approx(water / 10, abs=1e-3)


@given(
    deg=st.integers(min_value=0, max_value=89),
    minutes=st.integers(min_value=0, max_value=59),
    centi=st.integers(min_value=0, max_value=5_999),
)
def test_dms_to_degrees_round_trip(deg: int, minutes: int, centi: int) -> None:
    seconds = centi / 100
    text = f"{deg:02d}°{minutes:02d}'{seconds:05.2f}\"".replace(".", ",")
    expected = deg + minutes / 60 + seconds / 3600
    assert denmark.dms_to_degrees(text) == pytest.approx(expected, abs=1e-9)


def test_dms_to_degrees_blank_seconds_and_garbage() -> None:
    assert denmark.dms_to_degrees("56°17'26,  \"") == pytest.approx(56 + 17 / 60 + 26 / 3600)
    assert denmark.dms_to_degrees("10°00'  \"") == pytest.approx(10.0)
    assert denmark.dms_to_degrees("55°75'00\"") is None
    assert denmark.dms_to_degrees("n/a") is None
    assert denmark.dms_to_degrees(None) is None


@pytest.mark.parametrize(
    ("delineation", "production"),
    [
        ("Tyra Southeast", "Tyra SE"),
        ("South Arne - western part", "Syd Arne"),
        ("Halfdan (Sif area)", "Halfdan"),
        ("Hejre - 5/98 part", "Hejre"),
        ("Dan", "Dan"),
    ],
)
def test_production_field_name(delineation: str, production: str) -> None:
    assert denmark.production_field_name(delineation) == production


@pytest.mark.parametrize(
    ("installation", "field"),
    [("Tyra SEA", "Tyra SE"), ("Tyra EA", "Tyra"), ("Stine SCB-1", "Siri"), ("Jolly", None)],
)
def test_facility_field(installation: str, field: str | None) -> None:
    assert denmark.facility_field(installation, ("Tyra", "Tyra SE", "Siri")) == field


def _zipped_shapefile(gdf: gpd.GeoDataFrame, path: Path) -> Path:
    shp_dir = path.parent / f"{path.stem}_shp"
    shp_dir.mkdir()
    gdf.to_file(shp_dir / "layer.shp")
    with zipfile.ZipFile(path, "w") as zf:
        for member in shp_dir.iterdir():
            zf.write(member, f"Nested_folder/{member.name}")
    return path


def test_parse_fields_geo_dissolves_parts_onto_production_names(tmp_path: Path) -> None:
    gdf = gpd.GeoDataFrame(
        {"Field": ["South Arne - western part", "South Arne - eastern part", "Tyra Southeast"]},
        geometry=[
            box(560_000, 6_220_000, 562_000, 6_222_000),
            box(562_000, 6_220_000, 563_000, 6_222_000),
            box(570_000, 6_150_000, 571_000, 6_151_000),
        ],
        crs=denmark._ENS_UTM_CRS,
    )
    path = _zipped_shapefile(gdf, tmp_path / "denmark_fields.zip")
    out = sources.get("denmark").parse_geo(schema.GeoKind.FIELDS, [path]).set_index("field_id")
    assert sorted(out.index) == ["SYD ARNE", "TYRA SE"]
    assert out.loc["SYD ARNE", "area_km2"] == pytest.approx(6.0, rel=1e-4)
    assert out.loc["TYRA SE", "field_name"] == "Tyra SE"
    assert out.crs.to_epsg() == 4326


def test_parse_facilities_geo(tmp_path: Path) -> None:
    gdf = gpd.GeoDataFrame(
        {
            "ID": ["DK48", "DK45"],
            "Name": ["Tyra SEA", "Stine SCB-1"],
            "Operator": ["TotalEnergies EP Danmark A/S", "INEOS E&P A/S"],
            "Production": [2002.0, 2004.0],
            "Current_St": ["Operational", "Operational"],
            "Category": ["Fixed steel", "Subsea steel"],
            "Water_dept": [38.0, 60.0],
        },
        geometry=[Point(560_000, 6_150_000), Point(500_000, 6_250_000)],
        crs=denmark._ENS_UTM_CRS,
    )
    path = _zipped_shapefile(gdf, tmp_path / "denmark_facilities.zip")
    out = sources.get("denmark").parse_geo(schema.GeoKind.FACILITIES, [path])
    out = out.set_index("facility_id")
    assert out.loc["DK48", "fields"] == "Tyra SE"
    assert out.loc["DK45", "fields"] == "Siri"
    assert out.loc["DK48", "start_year"] == 2002
    assert out.loc["DK45", "water_depth_m"] == pytest.approx(60.0)


def test_parse_wells_geo() -> None:
    frame = pd.DataFrame(
        {
            "Well name": ["ADDA-1", "HARTE-1", "ADDA-1", "NOWHERE-1"],
            "Classification": ["EXPLORATION", "APPRAISAL AND PRODUCTION", "X", "EXPLORATION"],
            "Operator": ["Chevron", "DAPCO", "dup", "x"],
            "N. Latitude": ["55°48'36,5 \"", "55°30'36,98\"", "0°0'0\"", "bad"],
            "E. Longitude": ["04°52'09,4 \"", "09°25'04,00\"", "0°0'0\"", "bad"],
            "Spud date": ["23_03_1977", "27_07_1935", "", ""],
            "Comp. date": ["16_07_1977", "", "", ""],
            "Location": ["OFFSHORE", "ONSHORE", "OFFSHORE", "OFFSHORE"],
        }
    )
    out = denmark._parse_wells_geo(frame).set_index("well_id")
    assert sorted(out.index) == ["ADDA-1", "HARTE-1", "NOWHERE-1"]
    adda = out.loc["ADDA-1"]
    assert adda["spud_date"] == "1977-03-23"
    assert adda["region"] == "Danish North Sea"
    assert adda["environment"] == "offshore"
    # ED50 -> WGS84 shifts the point by tens of metres, well under 0.01°.
    assert adda.geometry.y == pytest.approx(55.81014, abs=0.01)
    assert adda.geometry.x == pytest.approx(4.86928, abs=0.01)
    assert out.loc["HARTE-1", "status"] == "Appraisal and production"
    assert pd.isna(out.loc["HARTE-1", "region"])
    assert out.loc["NOWHERE-1"].geometry is None


def test_fetch_geo_follows_labelled_link(tmp_path: Path) -> None:
    shapes_page = (
        '<p><a href="/media/7661/download">Shape file with field delineations</a></p>'
        '<p><a href="/media/4907/download">Shape file with Offshore Installations</a></p>'
    )

    def handler(req: httpx2.Request) -> httpx2.Response:
        if req.url.path.endswith("shape-files-oil-and-gas-maps"):
            return httpx2.Response(200, text=shapes_page, request=req)
        assert req.url.path == "/media/4907/download"
        return httpx2.Response(200, content=b"zip-bytes", request=req)

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        results = sources.get("denmark").fetch_geo(
            schema.GeoKind.FACILITIES, tmp_path, client=client
        )
    assert [r.path.name for r in results] == ["denmark_facilities.zip"]
    assert results[0].path.read_bytes() == b"zip-bytes"

    with (
        httpx2.Client(
            transport=httpx2.MockTransport(lambda r: httpx2.Response(200, text="<p/>", request=r))
        ) as client,
        pytest.raises(ValueError, match="all oil and gas wells"),
    ):
        sources.get("denmark").fetch_geo(schema.GeoKind.WELLS, tmp_path, client=client)


def test_store_ingests_denmark_reports(tmp_path: Path) -> None:
    html = _html_report(
        "Danish Production of Oil, Gas and Water for December 2023", "December 2023", _JAN_2018
    )
    pdfs = {
        "/media/8903/download": _tiny_pdf(_PDF_LINES),
        "/media/7245/download": _tiny_pdf(
            [line.replace("October 2026", "February 2025") for line in _PDF_LINES]
        ),
    }

    def handler(req: httpx2.Request) -> httpx2.Response:
        if req.url.path.endswith(".htm"):
            return httpx2.Response(200, content=html, request=req)
        if req.url.path in pdfs:
            return httpx2.Response(200, content=pdfs[req.url.path], request=req)
        return httpx2.Response(200, text=_PAGE, request=req)

    db = Store(tmp_path / "dk")
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        db.ingest("denmark", origin="publisher", geo_layers=False, client=client)
    df = db.production(source="denmark")
    assert set(df["field_id"]) == {"DAN", "SYD ARNE", "TYRA SE"}
    periods = set(pd.to_datetime(df["period"]).dt.strftime("%Y-%m"))
    assert periods == {"2023-12", "2025-02", "2026-10"}


def _monthly_pdf(month: str) -> bytes:
    return _tiny_pdf([line.replace("October 2026", month) for line in _PDF_LINES])


def _ingest_reports(db: Store, reports: dict[str, bytes], **options: Any) -> None:
    links = "".join(f'<a href="/{i}">{month}</a>' for i, month in enumerate(reports))
    page = f"<h4>SI Units</h4><table><tbody><tr><td>{links}</td></tr></tbody></table>"
    bodies = list(reports.values())

    def handler(req: httpx2.Request) -> httpx2.Response:
        name = req.url.path.strip("/")
        content = bodies[int(name)] if name.isdigit() else page.encode()
        return httpx2.Response(200, content=content, request=req)

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        db.ingest("denmark", origin="publisher", geo_layers=False, client=client, **options)


def _stored_months(db: Store) -> set[str]:
    return set(pd.to_datetime(db.production(source="denmark")["period"]).dt.strftime("%Y-%m"))


def test_store_skips_and_reports_unreadable_month(tmp_path: Path) -> None:
    db = Store(tmp_path)
    reports = {"October 2026": _monthly_pdf("October 2026"), "November 2026": _tiny_pdf([])}
    with pytest.raises(PartialIngestError, match=r"denmark_2026_11\.pdf") as exc_info:
        _ingest_reports(db, reports)
    assert set(exc_info.value.summary.unreadable_files) == {"denmark_2026_11.pdf"}
    assert exc_info.value.summary.files_ingested == 1
    assert _stored_months(db) == {"2026-10"}
    assert set(db.manifest()["sources"]["denmark"]["files"]) == {"denmark_2026_10.pdf"}

    _ingest_reports(db, {**reports, "November 2026": _monthly_pdf("November 2026")})
    assert _stored_months(db) == {"2026-10", "2026-11"}


@pytest.mark.parametrize("batch_rows", [1, 1_000_000])
@pytest.mark.parametrize("bad_month", ["September 2026", "October 2026", "November 2026"])
def test_store_keeps_stored_month_that_becomes_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_month: str, batch_rows: int
) -> None:
    monkeypatch.setattr(store, "_BATCH_ROWS", batch_rows)
    db = Store(tmp_path)
    months = ["September 2026", "October 2026", "November 2026"]
    reports = {month: _monthly_pdf(month) for month in months}
    _ingest_reports(db, reports)
    before = db.production(source="denmark")
    with pytest.raises(PartialIngestError):
        _ingest_reports(db, {**reports, bad_month: _tiny_pdf([])}, refresh=True)
    pd.testing.assert_frame_equal(db.production(source="denmark"), before)


def test_store_fails_when_no_report_is_readable(tmp_path: Path) -> None:
    db = Store(tmp_path)
    with pytest.raises(base.UnreadableFileError):
        _ingest_reports(db, {"November 2026": _tiny_pdf([])})
    assert db.production(source="denmark").empty
