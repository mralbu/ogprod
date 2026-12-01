"""Tests for canonical production and geospatial schemas."""

from __future__ import annotations

from datetime import date

import geopandas as gpd
import pyarrow as pa
import pytest
import shapely
from hypothesis import given
from hypothesis import strategies as st

from ogprod import schema


@given(text=st.text(max_size=80))
def test_normalize_key_is_idempotent_and_ascii(text: str) -> None:
    norm = schema.normalize_key(text)
    assert norm == schema.normalize_key(norm)
    assert norm.isascii()
    assert norm == norm.upper()
    assert "  " not in norm


def test_normalize_key_accents_and_none() -> None:
    assert schema.normalize_key("Búzios  Sul") == "BUZIOS SUL"
    assert schema.normalize_key("  FPSO  Almirante Tamandaré ") == "FPSO ALMIRANTE TAMANDARE"
    assert schema.normalize_key("Snøhvit") == "SNOHVIT"
    assert schema.normalize_key("Ægir / Œst / Straße") == "AEGIR / OEST / STRASSE"
    assert schema.normalize_key("Łódź Đakovo Þór") == "LODZ DAKOVO THOR"
    assert schema.normalize_key(None) == ""


def _valid_production_table(**overrides: object) -> pa.Table:
    cols: dict[str, object] = {
        "source": ["brazil"],
        "entity_type": ["well"],
        "entity_id": ["7-TPI-1-RJS"],
        "entity_name": ["7-TPI-1-RJS"],
        "field_id": ["TUPI"],
        "field_name": ["TUPI"],
        "facility_id": ["FPSO CIDADE DE ANGRA DOS REIS"],
        "facility_name": ["FPSO CIDADE DE ANGRA DOS REIS"],
        "basin": ["Santos"],
        "region": ["Rio de Janeiro"],
        "environment": ["offshore"],
        "operator": ["Petrobras"],
        "period": pa.array([date(2026, 1, 1)], type=pa.date32()),
        "oil_prod": pa.array([25000.0], type=pa.float32()),
        "condensate_prod": pa.array([0.0], type=pa.float32()),
        "ngl_prod": pa.array([None], type=pa.float32()),
        "gas_prod": pa.array([1.25], type=pa.float32()),
        "water_prod": pa.array([1500.0], type=pa.float32()),
        "water_inj": pa.array([0.0], type=pa.float32()),
        "gas_inj": pa.array([0.5], type=pa.float32()),
        "co2_inj": pa.array([0.2], type=pa.float32()),
    }
    cols.update(overrides)
    return pa.table(cols)


def test_validate_production_preserves_float32_and_unit_metadata() -> None:
    table = schema.validate_production(_valid_production_table())
    for col, expected_unit in schema.RATE_UNITS.items():
        field = table.schema.field(col)
        assert field.type == pa.float32()
        assert field.metadata is not None
        assert field.metadata[b"unit"] == expected_unit.encode()


def test_validate_production_rejects_bad_day_duplicates_and_float64() -> None:
    with pytest.raises(schema.SchemaError, match="first day"):
        schema.validate_production(
            _valid_production_table(period=pa.array([date(2026, 1, 15)], type=pa.date32()))
        )

    with pytest.raises(schema.SchemaError, match="float"):
        schema.validate_production(
            _valid_production_table(oil_prod=pa.array([25000.0], type=pa.float64()))
        )

    one = _valid_production_table()
    dup = pa.concat_tables([one, one])
    with pytest.raises(schema.SchemaError, match="duplicate"):
        schema.validate_production(dup)


def test_validate_geo_rejects_wrong_geometry_crs_and_bounds() -> None:
    bad_geom = schema.empty_geo(schema.GeoKind.WELLS)
    bad_geom.loc[0, ["source", "well_id", "well_name"]] = ["brazil", "W1", "W1"]
    bad_geom.loc[0, "geometry"] = shapely.box(-42, -24, -41, -23)
    with pytest.raises(schema.SchemaError, match="geometry must be"):
        schema.validate_geo(bad_geom, schema.GeoKind.WELLS)

    out_of_bounds = schema.empty_geo(schema.GeoKind.FACILITIES)
    out_of_bounds.loc[0, ["source", "facility_id", "facility_name"]] = ["brazil", "F1", "F1"]
    out_of_bounds.loc[0, "geometry"] = shapely.Point(500000.0, 7500000.0)
    with pytest.raises(schema.SchemaError, match="outside lon/lat bounds"):
        schema.validate_geo(out_of_bounds, schema.GeoKind.FACILITIES)

    wrong_crs = gpd.GeoDataFrame(
        {"source": ["brazil"], "well_id": ["W1"], "well_name": ["W1"]},
        geometry=[shapely.Point(-42.0, -24.0)],
        crs="EPSG:3857",
    )
    for col in schema.GEO_SPECS[schema.GeoKind.WELLS].columns:
        if col not in wrong_crs.columns:
            wrong_crs[col] = None
    with pytest.raises(schema.SchemaError, match="EPSG:4326"):
        schema.validate_geo(
            wrong_crs[list(schema.GEO_SPECS[schema.GeoKind.WELLS].columns)], schema.GeoKind.WELLS
        )

    pt_field = schema.empty_geo(schema.GeoKind.FIELDS)
    pt_field.loc[0, ["source", "field_id", "field_name"]] = ["colombia", "RUBIALES", "RUBIALES"]
    pt_field.loc[0, "geometry"] = shapely.Point(-71.4656, 3.7952)
    with pytest.raises(schema.SchemaError, match="geometry must be"):
        schema.validate_geo(pt_field, schema.GeoKind.FIELDS)


def test_validate_production_rejects_infinite_rates() -> None:
    import math
    from datetime import date

    import pandas as pd

    from ogprod.sources import base

    with pytest.raises(schema.SchemaError, match="NaN or Inf"):
        base.build_production_table(
            source="brazil",
            entity_type=schema.EntityType.WELL,
            entity_id=pd.Series(["W1"]),
            entity_name=pd.Series(["W1"]),
            period=pd.Series([date(2026, 1, 1)]),
            rates={"oil_prod": pd.Series([math.inf])},
        )


def test_normalize_key_handles_missing_scalars_and_series_map() -> None:
    import numpy as np
    import pandas as pd

    for missing in (None, pd.NA, np.nan, pd.NaT, "   "):
        assert schema.normalize_key(missing) == ""

    series = pd.Series(["Búzios", pd.NA, "", "  Forties  "], dtype="string")
    assert series.map(schema.normalize_key).tolist() == ["BUZIOS", "", "", "FORTIES"]


@given(
    months=st.lists(
        st.tuples(
            st.integers(min_value=1990, max_value=2026), st.integers(min_value=1, max_value=12)
        ),
        min_size=1,
        max_size=12,
    ),
    bad_day=st.integers(min_value=2, max_value=28),
)
def test_validate_production_day_one_check_with_repeated_periods(
    months: list[tuple[int, int]], bad_day: int
) -> None:
    from datetime import date

    import pandas as pd

    from ogprod.sources import base

    valid_periods = [date(y, m, 1) for y, m in months]
    n = len(valid_periods)
    ids = [f"E{i}" for i in range(n)]
    table = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(ids),
        entity_name=pd.Series(ids),
        period=pd.Series(valid_periods),
        rates={"oil_prod": pd.Series([100.0] * n)},
    )
    assert table.num_rows == n

    bad_periods = [*valid_periods[:-1], date(months[-1][0], months[-1][1], bad_day)]
    with pytest.raises(schema.SchemaError, match="day == 1"):
        base.build_production_table(
            source="norway",
            entity_type=schema.EntityType.FIELD,
            entity_id=pd.Series(ids),
            entity_name=pd.Series(ids),
            period=pd.Series(bad_periods),
            rates={"oil_prod": pd.Series([100.0] * n)},
        )


def test_validate_geo_rejects_nan_and_empty_geometries() -> None:
    import geopandas as gpd
    import shapely

    for bad_geom in (shapely.Point(float("nan"), 10.0), shapely.Point()):
        cols = {
            c: [None] for c in schema.GEO_SPECS[schema.GeoKind.WELLS].columns if c != "geometry"
        }
        cols["source"] = ["norway"]
        cols["well_id"] = ["W1"]
        cols["well_name"] = ["Well 1"]
        gdf = gpd.GeoDataFrame(cols, geometry=[bad_geom], crs=schema.GEO_CRS)
        with pytest.raises(schema.SchemaError, match="empty or NaN"):
            schema.validate_geo(gdf, schema.GeoKind.WELLS)


def test_build_production_table_handles_misaligned_series_indices() -> None:
    from datetime import date

    import pandas as pd

    from ogprod.sources import base

    # Non-default index on sorted/filtered inputs alongside default-indexed Series.
    table = base.build_production_table(
        source="guyana",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["F1", ""], index=[10, 20]),
        entity_name=pd.Series(["FPSO 1", "Bad"], index=[10, 20]),
        period=pd.Series([date(2025, 1, 1), date(2025, 2, 1)], index=[10, 20]),
        rates={"oil_prod": pd.Series([1000.0, 2000.0], index=[0, 1])},
        field_id=pd.Series(["STABROEK", "STABROEK"], index=[0, 1]),
    )
    assert table.num_rows == 1
    assert table.column("entity_id").to_pylist() == ["F1"]
    assert table.column("oil_prod").to_pylist() == [1000.0]
    assert table.column("field_id").to_pylist() == ["STABROEK"]
