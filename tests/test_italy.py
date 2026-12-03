"""Unit and property tests for the Italy (MASE / UNMIG) connector."""

from __future__ import annotations

import io
from datetime import date
from pathlib import Path

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from ogprod import export_web, schema, sources, store, units
from ogprod.sources import italy

FIXTURE_CSV = Path(__file__).parent / "data" / "italy_prod_sample.csv"


def test_italy_registered_and_metadata() -> None:
    assert "italy" in sources.available()
    conn = sources.get("italy")
    assert conn.country_code == "IT"
    assert conn.entity_type is schema.EntityType.FIELD
    assert conn.licence == "CC BY 4.0"
    assert conn.methodology_note is not None
    assert "7.33 bbl/t" in conn.methodology_note
    assert conn.web_wells is True
    assert conn.search_all_wells is False


def test_parse_production_fixture() -> None:
    table = italy.parse_production(FIXTURE_CSV)
    schema.validate_production(table)
    df = table.to_pandas().sort_values(["field_id", "period"]).reset_index(drop=True)

    # 3 concessions x 2 populated months (Jan & Feb 2025) = 6 rows
    assert len(df) == 6
    assert set(df["source"]) == {"italy"}
    assert set(df["entity_type"]) == {"field"}

    # Gorgoglione Jan 2025 (31 days): oil, gas, and LPG merged into one row
    gorg_jan = df[(df["field_id"] == "GORGOGLIONE") & (df["period"] == date(2025, 1, 1))].iloc[0]
    assert gorg_jan["environment"] == "onshore"
    assert gorg_jan["region"] == "Basilicata"
    assert gorg_jan["operator"] == "TotalEnergies EP Italia"
    assert gorg_jan["oil_prod"] == pytest.approx(
        (150_000_000 / 1000.0) * italy.CRUDE_BBL_PER_TONNE / 31, rel=1e-5
    )
    assert gorg_jan["gas_prod"] == pytest.approx(10_000_000 / 1000.0 / 31, rel=1e-5)
    assert gorg_jan["ngl_prod"] == pytest.approx(
        (6_000_000 / 1000.0) * italy.LPG_BBL_PER_TONNE / 31, rel=1e-5
    )

    # Offshore A.C 1.AG Feb 2025 (28 days): condensate + gas
    ac1_feb = df[(df["field_id"] == "A.C 1.AG") & (df["period"] == date(2025, 2, 1))].iloc[0]
    assert ac1_feb["environment"] == "offshore"
    assert ac1_feb["region"] == "Zona A"
    assert ac1_feb["condensate_prod"] == pytest.approx(
        (280_000 / 1000.0) * italy.CONDENSATE_BBL_PER_TONNE / 28, rel=1e-5
    )
    assert ac1_feb["gas_prod"] == pytest.approx(28_000_000 / 1000.0 / 28, rel=1e-5)


def test_parse_production_rejects_bad_header() -> None:
    bad = io.BytesIO(b"foo;bar;baz\n1;2;3\n")
    with pytest.raises(ValueError, match="missing columns"):
        italy.parse_production(bad)


@given(
    kg=st.floats(min_value=1.0, max_value=1e10, allow_nan=False, allow_infinity=False),
    year=st.integers(min_value=2004, max_value=2030),
    month=st.integers(min_value=1, max_value=12),
    factor=st.sampled_from(
        [italy.CRUDE_BBL_PER_TONNE, italy.CONDENSATE_BBL_PER_TONNE, italy.LPG_BBL_PER_TONNE]
    ),
)
def test_mass_to_rate_invariants(kg: float, year: int, month: int, factor: float) -> None:
    days = units.days_in_month(year, month)
    rate = italy._monthly_mass_or_gas_rate(kg, days, factor)
    assert rate > 0.0
    # Multiplying back by days recovers total barrels (tonnes * bbl_per_tonne)
    assert rate * days == pytest.approx((kg / 1000.0) * factor, rel=1e-9)


def test_discover_production_scrapes_newest_csv_link() -> None:
    html = """
    <html><body>
      <a href="/wp-content/uploads/dati/produzione/produzione-2025.csv">old</a>
      <a href="/wp-content/uploads/dati/produzione/produzione-2027.csv">new</a>
    </body></html>
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=html, request=request)

    conn = sources.get("italy")
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        remotes = conn.discover_production(client=client)
    assert len(remotes) == 1
    assert (
        remotes[0].url
        == "https://unmig.mase.gov.it/wp-content/uploads/dati/produzione/produzione-2027.csv"
    )


def test_discover_production_rejects_invalid_environment() -> None:
    conn = sources.get("italy")
    with pytest.raises(ValueError, match="onshore"):
        conn.discover_production(environment="deepwater")


def test_parse_fields_kml_filters_permits_dissolves_and_merges_storage(tmp_path: Path) -> None:
    # Include cp1252 smart quote (\x93/\x94) and bare '&' in description to verify resilience
    hydro_kml = tmp_path / "titoli-idrocarburi.kml"
    hydro_kml.write_bytes(
        b"""<?xml version="1.0" encoding="UTF-8"?>
<kml><Document>
  <Placemark>
    <name>GORGOGLIONE</name>
    <description>Concessione \x93Tempa & Rossa\x94</description>
    <Polygon><outerBoundaryIs><LinearRing><coordinates>
      16.0,40.3,0 16.1,40.3,0 16.1,40.4,0 16.0,40.4,0 16.0,40.3,0
    </coordinates></LinearRing></outerBoundaryIs></Polygon>
  </Placemark>
  <Placemark>
    <name>GORGOGLIONE</name>
    <Polygon><outerBoundaryIs><LinearRing><coordinates>
      16.1,40.3,0 16.2,40.3,0 16.2,40.4,0 16.1,40.4,0 16.1,40.3,0
    </coordinates></LinearRing></outerBoundaryIs></Polygon>
  </Placemark>
  <Placemark>
    <name>EXPLORATION PERMIT</name>
    <Polygon><outerBoundaryIs><LinearRing><coordinates>
      15.0,41.0,0 15.1,41.0,0 15.1,41.1,0 15.0,41.1,0 15.0,41.0,0
    </coordinates></LinearRing></outerBoundaryIs></Polygon>
  </Placemark>
</Document></kml>"""
    )

    stocc_kml = tmp_path / "titoli-stoccaggio.kml"
    stocc_kml.write_text(
        """<kml><Document>
  <Placemark>
    <name>CELLINO STOCCAGGIO</name>
    <Polygon><outerBoundaryIs><LinearRing><coordinates>
      13.8,42.5,0 13.9,42.5,0 13.9,42.6,0 13.8,42.6,0 13.8,42.5,0
    </coordinates></LinearRing></outerBoundaryIs></Polygon>
  </Placemark>
</Document></kml>""",
        encoding="utf-8",
    )

    titoli_csv = tmp_path / "titoli-idrocarburi.csv"
    titoli_csv.write_text(
        "id;tipo;titolo;titolari;conferimento;sospensione;vigenza;ubic;zona;area;provvedimenti;note\n"
        "101;Concessione di coltivazione;GORGOGLIONE;TOTALENERGIES EP ITALIA (50%) - SHELL (25%);"
        "15/06/2001;;primo periodo;Terra;Basilicata;154,56;;\n"
        "202;Permesso di ricerca;EXPLORATION PERMIT;ENI (100%);"
        "01/01/2010;;primo periodo;Terra;Lombardia;50,0;;\n",
        encoding="utf-8-sig",
    )

    conn = sources.get("italy")
    gdf = conn.parse_geo(schema.GeoKind.FIELDS, [hydro_kml, stocc_kml, titoli_csv])
    schema.validate_geo(gdf, schema.GeoKind.FIELDS)

    assert set(gdf["field_id"]) == {"GORGOGLIONE", "CELLINO STOCCAGGIO"}
    gorg = gdf.loc[gdf["field_id"] == "GORGOGLIONE"].iloc[0]
    assert gorg["field_code"] == "101"
    assert gorg["operator"] == "TotalEnergies EP Italia"
    assert gorg["environment"] == "onshore"
    assert gorg["region"] == "Basilicata"
    assert gorg["discovery_date"] == "2001-06-15"
    assert gorg["area_km2"] == pytest.approx(154.56, rel=1e-4)

    stocc = gdf.loc[gdf["field_id"] == "CELLINO STOCCAGGIO"].iloc[0]
    assert stocc["status"] == "Storage"


def test_parse_facilities_and_wells(tmp_path: Path) -> None:
    plat_csv = tmp_path / "piattaforme.csv"
    plat_csv.write_bytes(
        (
            "N.;Id;Nome struttura;Zona;Concessione di coltivazione;Operatore;Minerale;"
            "Latitudine;Longitudine;Anno di installazione;Profondità fondale (m);"
            '"Capitaneria\ndi porto";Tipo struttura;Inattiva;Dismissione\n'
            "1;290;ADA 2;ZA;A.C 9.AG;ENI;GAS;45,183634;12,591285;1982;25;"
            "Chioggia;monotubolare;Sì;Sì\n"
            "2;291;BARBARA A;ZA;A.C 7.AS;ENI;GAS;44,050000;13,800000;1975;70;"
            "Ancona;reticolare;No;No\n"
        ).encode("latin-1")
    )

    cent_csv = tmp_path / "centrali-idrocarburi.csv"
    cent_csv.write_bytes(
        (
            "Id;Nome centrale;N. pozzi;Minerale;Comune;Provincia;Regione;Operatore;"
            "Longitudine;\xa0\xa0Latitudine;Area (m2\n"
            "28;PINETO;46;Gas;PINETO;Teramo;ABRUZZO;ENI;14,014838;42,641237;55.000\n"
        ).encode("latin-1")
    )

    wells_csv = tmp_path / "pozzi-idrocarburi.csv"
    wells_csv.write_bytes(
        (
            "Id;Nome pozzo;Min;Ub;Stato;Campo;Centrale;Concessione;Piattaforma;Operatore;"
            "Longitudine;\xa0\xa0Latitudine;Sez;Pr\n"
            "5;ACCETTURA 001;G;T;PR;ACCETTURA;GARAGUSO;GARAGUSO;;ENERGEAN ITALY;"
            "16,259515;40,547309;NA;MT\n"
            "6;BARBARA 001;G;M;PP;BARBARA;FALCONARA;A.C 7.AS;BARBARA A;ENI;"
            "13,800000;44,050000;BO;AN\n"
        ).encode("latin-1")
    )

    conn = sources.get("italy")
    facs = conn.parse_geo(schema.GeoKind.FACILITIES, [plat_csv, cent_csv])
    schema.validate_geo(facs, schema.GeoKind.FACILITIES)
    assert set(facs["facility_id"]) == {"PLAT-290", "PLAT-291", "CENT-28"}
    ada = facs.loc[facs["facility_id"] == "PLAT-290"].iloc[0]
    assert ada["status"] == "Decommissioning"
    assert ada["start_year"] == 1982
    assert ada["water_depth_m"] == pytest.approx(25.0)
    pineto = facs.loc[facs["facility_id"] == "CENT-28"].iloc[0]
    assert pineto["facility_type"] == "Onshore gathering plant"

    wells = conn.parse_geo(schema.GeoKind.WELLS, [wells_csv])
    schema.validate_geo(wells, schema.GeoKind.WELLS)
    assert set(wells["well_id"]) == {"5", "6"}
    w5 = wells.loc[wells["well_id"] == "5"].iloc[0]
    assert w5["environment"] == "onshore"
    assert w5["status"] == "Producing"
    w6 = wells.loc[wells["well_id"] == "6"].iloc[0]
    assert w6["environment"] == "offshore"
    assert w6["status"] == "Productive (shut-in)"


def test_store_roundtrip_and_web_export_methodology_note(tmp_path: Path) -> None:
    import json

    data_dir = tmp_path / "data"
    db = store.Store(data_dir)
    db.ingest("italy", files=[FIXTURE_CSV], geo_layers=False)

    cov = db.coverage()
    assert list(cov["source"]) == ["italy"]
    assert int(cov.iloc[0]["rows"]) == 6

    out_dir = tmp_path / "web"
    export_web.export_web(data_dir=data_dir, out_dir=out_dir, skip_tiles=True)
    meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
    meta_sources = {s["id"]: s for s in meta["sources"]}
    assert "italy" in meta_sources
    assert "7.33 bbl/t" in meta_sources["italy"]["methodology_note"]

    llms_text = (out_dir / "llms.txt").read_text(encoding="utf-8")
    assert "### Methodology Notes" in llms_text
    assert "`italy`: Liquids converted from UNMIG mass (kg)" in llms_text


def test_italy_kml_utf8_accents_float_parsing_and_geo_dedup(tmp_path: Path) -> None:
    # UTF-8 accented concession name alongside stray cp1252 smart quotes (\x93/\x94).
    kml = tmp_path / "titoli-idrocarburi.kml"
    kml.write_bytes(
        (
            '<?xml version="1.0" encoding="UTF-8"?><kml><Document><Placemark>'
            "<name>SAN NICOLÒ</name>"
            "<description>Note "
        ).encode()
        + b"\x93quoted\x94"
        + (
            b"</description><Polygon><outerBoundaryIs><LinearRing><coordinates>"
            b"16.0,40.3,0 16.1,40.3,0 16.1,40.4,0 16.0,40.4,0 16.0,40.3,0"
            b"</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark></Document></kml>"
        )
    )
    titoli_csv = tmp_path / "titoli-idrocarburi.csv"
    titoli_csv.write_text(
        "id;tipo;titolo;titolari;conferimento;sospensione;vigenza;ubic;zona;area;provvedimenti;note\n"
        "500;Concessione di coltivazione;SAN NICOLÒ;ENI (100%);"
        "01/01/2000;;primo periodo;Terra;Calabria;12,5;;\n",
        encoding="utf-8-sig",
    )
    gdf = sources.get("italy").parse_geo(schema.GeoKind.FIELDS, [kml, titoli_csv])
    assert list(gdf["field_id"]) == ["SAN NICOLO"]
    assert gdf.iloc[0]["field_code"] == "500"

    assert italy._parse_float("1.234.567") == 1_234_567.0
    assert italy._parse_float("123.456") == 123_456.0
    assert italy._parse_float("123.456", locale="iso") == pytest.approx(123.456)
    assert italy._parse_float("1.234,56") == pytest.approx(1234.56)
    assert italy._parse_float("1,234.56") == pytest.approx(1234.56)
    assert italy._parse_float("nan") is None
    assert italy._parse_float("inf") is None
    assert italy._parse_float("-Infinity") is None

    # Column-wide format detection in Italian production CSVs treats "123.456" as 123,456.
    it_csv = (
        "Anno;Minerale;Titolo;Regione;Ub;Operatore;Gennaio;Febbraio\n"
        "2025;Gas;CAMPO X;Basilicata;T;ENI;123.456;1.234.567\n"
    )
    it_df = italy.parse_production(io.BytesIO(it_csv.encode("utf-8-sig"))).to_pandas()
    jan_gas = it_df.loc[it_df["period"] == date(2025, 1, 1), "gas_prod"].iloc[0]
    assert float(jan_gas) == pytest.approx(123_456.0 / 1000.0 / 31.0, rel=1e-5)

    mixed_csv = (
        "Anno;Minerale;Titolo;Regione;Ub;Operatore;Gennaio;Febbraio\n"
        "2025;Gas;CAMPO X;Basilicata;T;ENI;1.234,56;12.5\n"
    )
    with pytest.raises(ValueError, match="mixed"):
        italy.parse_production(io.BytesIO(mixed_csv.encode("utf-8-sig")))

    dup_wells = tmp_path / "pozzi-idrocarburi.csv"
    dup_wells.write_bytes(
        (
            "Id;Nome pozzo;Min;Ub;Stato;Campo;Centrale;Concessione;Piattaforma;Operatore;"
            "Longitudine;Latitudine;Sez;Pr\n"
            "5;WELL A;G;T;PR;F1;C1;SAN NICOLÒ;;ENI;16,2;40,5;NA;MT\n"
            "5;WELL A DUP;G;T;PR;F1;C1;SAN NICOLÒ;;ENI;16,2;40,5;NA;MT\n"
        ).encode("latin-1")
    )
    wells = sources.get("italy").parse_geo(schema.GeoKind.WELLS, [dup_wells])
    assert list(wells["well_id"]) == ["5"]


def test_italy_year_sort_kml_bowtie_repair_and_mineral_backfill(tmp_path: Path) -> None:
    html = """
    <a href="https://unmig.mase.gov.it/z-archive/produzione-2024.csv">2024</a>
    <a href="https://unmig.mase.gov.it/a-current/produzione-2026.csv">2026</a>
    """
    assert italy._discover_prod_csv_url(html).endswith("produzione-2026.csv")

    # Mineral row backfill: first row missing Operatore/Regione/Ub, second fills them.
    csv_text = (
        "Anno;Minerale;Titolo;Regione;Ub;Operatore;Gennaio\n"
        "2025;Olio;CAMPO X;;;;1000\n"
        "2025;Gas;CAMPO X;Basilicata;T;ENI;5000\n"
    )
    df = italy.parse_production(io.BytesIO(csv_text.encode("utf-8-sig"))).to_pandas()
    assert len(df) == 1
    assert df.loc[0, "region"] == "Basilicata"
    assert df.loc[0, "environment"] == "onshore"
    assert df.loc[0, "operator"] == "ENI"

    # Self-intersecting bowtie KML polygon is repaired before unary_union.
    kml = tmp_path / "bowtie.kml"
    kml.write_text(
        """<kml><Document>
  <Placemark><name>BOWTIE</name><Polygon><outerBoundaryIs><LinearRing><coordinates>
    16.0,40.0,0 16.1,40.1,0 16.1,40.0,0 16.0,40.1,0 16.0,40.0,0
  </coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
  <Placemark><name>BOWTIE</name><Polygon><outerBoundaryIs><LinearRing><coordinates>
    16.1,40.0,0 16.2,40.0,0 16.2,40.1,0 16.1,40.1,0 16.1,40.0,0
  </coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
</Document></kml>""",
        encoding="utf-8",
    )
    polys = italy._parse_kml_polygons(kml)
    assert "BOWTIE" in polys
    assert polys["BOWTIE"][1].is_valid


_COORD_SAMPLE = st.one_of(
    st.floats(min_value=-360.0, max_value=360.0, allow_nan=False, allow_infinity=False),
    st.just(float("nan")),
    st.just(float("inf")),
    st.just(float("-inf")),
)


@given(lon=_COORD_SAMPLE, lat=_COORD_SAMPLE)
@example(lon=0.0, lat=0.0)
def test_italy_valid_point_rejects_null_island_and_oob(lon: float, lat: float) -> None:
    import math

    pt = italy._valid_point(lon, lat)
    should_be_valid = (
        math.isfinite(lon)
        and math.isfinite(lat)
        and (-180.0 <= lon <= 180.0)
        and (-90.0 <= lat <= 90.0)
        and not (lon == 0.0 and lat == 0.0)
    )
    if should_be_valid:
        assert pt is not None
        assert pt.x == lon
        assert pt.y == lat
    else:
        assert pt is None
