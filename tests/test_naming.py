"""Unit and Hypothesis property tests for Layer-1 display-name normalization."""

from __future__ import annotations

import re
from datetime import date

import geopandas as gpd
import pyarrow as pa
import pytest
from hypothesis import given
from hypothesis import strategies as st
from shapely.geometry import Point, Polygon

from ogprod import geo, naming, schema

_SPACE_RE = re.compile(r"\s+")

_SAFE_TEXT = st.text(
    alphabet=st.characters(
        exclude_categories=("Cs", "Cc"),
        include_characters=" -/()&.'ÀÁÂÃÄÅÆÈÉÊËÌÍÎÏÒÓÔÕÖØÙÚÛÜÝàáâãäåæèéêëìíîïòóôõöøùúûüý",
    ),
    max_size=80,
)


@given(text=_SAFE_TEXT, is_operator=st.booleans())
def test_normalize_display_name_is_idempotent(text: str, is_operator: bool) -> None:
    once = naming.normalize_display_name(text, is_operator=is_operator)
    twice = naming.normalize_display_name(once, is_operator=is_operator)
    assert twice == once


@given(text=_SAFE_TEXT, is_operator=st.booleans())
def test_normalize_display_name_preserves_join_key(text: str, is_operator: bool) -> None:
    normalized = naming.normalize_display_name(text, is_operator=is_operator)
    assert schema.normalize_key(normalized) == schema.normalize_key(text)


@given(text=_SAFE_TEXT, is_operator=st.booleans())
def test_normalize_display_name_whitespace_invariants(text: str, is_operator: bool) -> None:
    result = naming.normalize_display_name(text, is_operator=is_operator)
    if not text.strip():
        assert result is None
    else:
        assert result is not None
        assert result == result.strip()
        assert "  " not in result


@given(text=_SAFE_TEXT, is_operator=st.booleans())
def test_mixed_case_strings_are_preserved_verbatim(text: str, is_operator: bool) -> None:
    collapsed = _SPACE_RE.sub(" ", text).strip()
    if collapsed and collapsed != collapsed.upper() and collapsed != collapsed.lower():
        assert naming.normalize_display_name(text, is_operator=is_operator) == collapsed


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Brazil fields & facilities
        ("CIDADE DE ARACAJU", "Cidade de Aracaju"),
        ("BEM-TE-VI", "Bem-Te-Vi"),
        ("BREJINHO RN", "Brejinho RN"),
        ("FPSO ALEXANDRE DE GUSMÃO", "FPSO Alexandre de Gusmão"),
        (
            "FPSO CIDADE DE CARAGUATATUBA - CCG (MV-27)",
            "FPSO Cidade de Caraguatatuba - CCG (MV-27)",
        ),
        ("PLATAFORMA DE VERMELHO 1", "Plataforma de Vermelho 1"),
        # Guyana
        ("FPSO ONE GUYANA", "FPSO One Guyana"),
        ("FPSO Liza Unity", "FPSO Liza Unity"),
        # Italy
        ("COLLE DI LAURO", "Colle di Lauro"),
        ("CENTRO OLIO VAL D'AGRI", "Centro Olio Val d'Agri"),
        ("CA' BELLAVISTA", "Ca' Bellavista"),
        ("BRONTE-S.NICOLA", "Bronte-S.Nicola"),
        ("A.C 11.AG", "A.C 11.AG"),
        # Mexico & Colombia
        ("SUR DE AMATLAN", "Sur de Amatlan"),
        ("BATERIA DE SEPARACION POZA RICA XIX", "Bateria de Separacion Poza Rica XIX"),
        ("PEGUITA III", "Peguita III"),
        ("CIBIX 401EXP", "Cibix 401EXP"),
        ("ZAAP-B PERFORACION ZPBP", "Zaap-B Perforacion ZPBP"),
        # Norway & Netherlands
        ("AASTA HANSTEEN", "Aasta Hansteen"),
        ("ØST FRIGG CMS", "Øst Frigg CMS"),
        ("16/1-CA TROLDHAUGEN", "16/1-CA Troldhaugen"),
        ("16/1-CB TROLDHAUGEN", "16/1-CB Troldhaugen"),
        ("LDS-A", "LDS-A"),
        ("NAM RBI", "NAM RBI"),
        ("P10a De Ruyter Western Extension", "P10a De Ruyter Western Extension"),
        # UK & US GoM
        ("NEWTON-ON-TRENT", "Newton-on-Trent"),
        ("BARROW-IN-FURNESS GAS TERMINAL", "Barrow-in-Furness Gas Terminal"),
        ("AUDREY A (WD)", "Audrey A (WD)"),
        ("BERYL SPM-2", "Beryl SPM-2"),
        (
            "44/17A WELLHEAD MARKER BUOY KFB20/2012 AREA3",
            "44/17A Wellhead Marker Buoy KFB20/2012 AREA3",
        ),
        ("BA A   1 A", "BA A 1 A"),
        ("EC 349 B", "EC 349 B"),
        ("Cottonwood (GB244)", "Cottonwood (GB244)"),
        # Null / blank
        (None, None),
        ("   ", None),
    ],
)
def test_normalize_display_name_entities(raw: str | None, expected: str | None) -> None:
    assert naming.normalize_display_name(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PETROBRAS", "Petrobras"),
        ("BP EXPLORATION", "BP Exploration"),
        ("KERR-MCGEE CORPORATION", "Kerr-McGee Corporation"),
        ("ANADARKO E&P COMPANY LP", "Anadarko E&P Company LP"),
        (
            "GRUPO C&C ENERGIA (BARBADOS) SUCURSAL COLOMBIA",
            "Grupo C&C Energia (Barbados) Sucursal Colombia",
        ),
        ("CONSORCIO CAMPOS DE PRODUCCIÓN - CCP", "Consorcio Campos de Producción - CCP"),
        (
            "SOCIETÀ DI SALSOMAGGIORE S.R.L. IN LIQUIDAZIONE",
            "Società di Salsomaggiore S.R.L. in Liquidazione",
        ),
        ("WOODSIDE ENERGY (GOM) INC", "Woodside Energy (GOM) Inc"),
        ("OKEA ASA", "OKEA ASA"),
        ("ONE-DYAS", "One-DYAS"),
        ("GRAN TIERRA ENERGY COLOMBIA GMBH", "Gran Tierra Energy Colombia GmbH"),
        ("TOTALENERGIES EP ITALIA", "TotalEnergies EP Italia"),
        ("CONOCOPHILLIPS", "ConocoPhillips"),
        ("Equinor Energy do Brasil  Ltda.", "Equinor Energy do Brasil Ltda."),
    ],
)
def test_normalize_display_name_operators(raw: str, expected: str) -> None:
    assert naming.normalize_display_name(raw, is_operator=True) == expected


def test_validate_production_normalizes_display_names_but_keeps_ids_and_well_names() -> None:
    table = pa.table(
        {
            "source": pa.array(["brazil", "norway"], type=pa.string()),
            "entity_type": pa.array(["well", "field"], type=pa.string()),
            "entity_id": pa.array(["1-RJS-628A", "43785"], type=pa.string()),
            "entity_name": pa.array(["1-RJS-628A", "JOHAN SVERDRUP"], type=pa.string()),
            "field_id": pa.array(["TUPI", "43785"], type=pa.string()),
            "field_name": pa.array(["TUPI", "JOHAN SVERDRUP"], type=pa.string()),
            "facility_id": pa.array(["FPSO CIDADE DE ANGRA DOS REIS", ""], type=pa.string()),
            "facility_name": pa.array(["FPSO CIDADE DE ANGRA DOS REIS", None], type=pa.string()),
            "basin": pa.array(["Santos", None], type=pa.string()),
            "region": pa.array(["Rio de Janeiro", "North Sea"], type=pa.string()),
            "environment": pa.array(["offshore", "offshore"], type=pa.string()),
            "operator": pa.array(["PETROBRAS", "EQUINOR ASA"], type=pa.string()),
            "period": pa.array([date(2025, 1, 1), date(2025, 1, 1)], type=pa.date32()),
            **{col: pa.array([None, None], type=pa.float32()) for col in schema.RATE_COLUMNS},
        },
        schema=schema.PRODUCTION_SCHEMA,
    )
    out = schema.validate_production(table)
    assert out.column("entity_id").to_pylist() == ["1-RJS-628A", "43785"]
    assert out.column("entity_name").to_pylist() == ["1-RJS-628A", "Johan Sverdrup"]
    assert out.column("field_id").to_pylist() == ["TUPI", "43785"]
    assert out.column("field_name").to_pylist() == ["Tupi", "Johan Sverdrup"]
    assert out.column("facility_id").to_pylist() == ["FPSO CIDADE DE ANGRA DOS REIS", ""]
    assert out.column("facility_name").to_pylist() == ["FPSO Cidade de Angra dos Reis", None]
    assert out.column("operator").to_pylist() == ["Petrobras", "Equinor ASA"]


def test_prepare_geo_normalizes_display_names_across_all_kinds() -> None:
    fields = gpd.GeoDataFrame(
        {
            "source": ["brazil"],
            "field_id": ["TUPI"],
            "field_code": ["TUPI"],
            "field_name": ["CIDADE DE ARACAJU"],
            "operator": ["PETROBRAS"],
            "geometry": [Polygon([(0, 0), (1, 0), (1, 1), (0, 0)])],
        },
        crs="EPSG:4326",
    )
    pf = geo.prepare_geo(fields, schema.GeoKind.FIELDS)
    assert pf.loc[0, "field_id"] == "TUPI"
    assert pf.loc[0, "field_name"] == "Cidade de Aracaju"
    assert pf.loc[0, "operator"] == "Petrobras"

    facilities = gpd.GeoDataFrame(
        {
            "source": ["brazil"],
            "facility_id": ["FPSO CIDADE DE MANGARATIBA"],
            "facility_name": ["FPSO CIDADE DE MANGARATIBA"],
            "fields": ["BONITO / ENCHOVA"],
            "operator": ["PETROBRAS"],
            "geometry": [Point(-42.0, -24.0)],
        },
        crs="EPSG:4326",
    )
    pfac = geo.prepare_geo(facilities, schema.GeoKind.FACILITIES)
    assert pfac.loc[0, "facility_id"] == "FPSO CIDADE DE MANGARATIBA"
    assert pfac.loc[0, "facility_name"] == "FPSO Cidade de Mangaratiba"
    assert pfac.loc[0, "fields"] == "Bonito / Enchova"
    assert pfac.loc[0, "operator"] == "Petrobras"

    wells = gpd.GeoDataFrame(
        {
            "source": ["uk"],
            "well_id": ["C48/30-21"],
            "well_name": ["C48/30-21"],
            "field_id": ["MARNOCK-SKUA"],
            "field_name": ["MARNOCK-SKUA"],
            "operator": ["BP EXPLORATION"],
            "geometry": [Point(1.0, 57.0)],
        },
        crs="EPSG:4326",
    )
    pw = geo.prepare_geo(wells, schema.GeoKind.WELLS)
    assert pw.loc[0, "well_name"] == "C48/30-21"
    assert pw.loc[0, "field_name"] == "Marnock-Skua"
    assert pw.loc[0, "operator"] == "BP Exploration"


@pytest.mark.parametrize("text", ["ß'", "STRAßE", "\u0131", "\u0130ZM\u0130R", "straße"])
def test_case_mapping_skips_length_or_key_changing_characters(text: str) -> None:
    once = naming.normalize_display_name(text)
    assert naming.normalize_display_name(once) == once
    assert schema.normalize_key(once) == schema.normalize_key(text)
