"""Tests for ogprod.store (upserts, partition isolation, DuckDB queries, manifest)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyarrow as pa
import pytest
import shapely

from ogprod import GeoIngestError, Store, schema, sources
from ogprod.sources import base
from ogprod.store import load_geo, load_production, write_geo, write_production


def _make_table(rows: list[tuple[str, date, float, float]]) -> pa.Table:
    return base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series([r[0] for r in rows]),
        entity_name=pd.Series([r[0] for r in rows]),
        period=pd.Series([r[1] for r in rows]),
        field_id=pd.Series(["TUPI"] * len(rows)),
        field_name=pd.Series(["TUPI"] * len(rows)),
        facility_id=pd.Series(["FPSO A"] * len(rows)),
        facility_name=pd.Series(["FPSO A"] * len(rows)),
        basin=pd.Series(["Santos"] * len(rows)),
        region=pd.Series(["Rio de Janeiro"] * len(rows)),
        environment=pd.Series(["offshore"] * len(rows)),
        rates={
            "oil_prod": pd.Series([r[2] for r in rows]),
            "gas_prod": pd.Series([r[3] for r in rows]),
        },
    )


def test_upsert_replaces_restated_month_and_isolates_other_years(tmp_path: Path) -> None:
    initial = _make_table(
        [
            ("W1", date(2025, 1, 1), 1000.0, 0.2),
            ("W1", date(2026, 1, 1), 1100.0, 0.25),
        ]
    )
    parts = write_production(initial, root=tmp_path)
    assert len(parts) == 2

    part_2025 = tmp_path / "store" / "production" / "source=brazil" / "year=2025" / "data.parquet"
    bytes_2025_before = part_2025.read_bytes()

    revised = _make_table(
        [
            ("W1", date(2026, 1, 1), 1250.0, 0.30),
            ("W1", date(2026, 2, 1), 1200.0, 0.28),
        ]
    )
    rewritten = write_production(revised, root=tmp_path)
    assert len(rewritten) == 1
    assert part_2025.read_bytes() == bytes_2025_before

    df = load_production(source="brazil", root=tmp_path)
    assert len(df) == 3
    jan_2026 = df.loc[df["period"] == pd.Timestamp("2026-01-01"), "oil_prod"].iloc[0]
    assert jan_2026 == 1250.0


def test_store_filters_sql_and_geo_coverage(tmp_path: Path) -> None:
    db = Store(tmp_path)
    write_production(
        _make_table([("W1", date(2026, 1, 1), 5000.0, 1.5)]),
        root=tmp_path,
    )
    fac = gpd.GeoDataFrame(
        {
            "source": ["brazil"],
            "facility_id": ["FPSO A"],
            "facility_name": ["FPSO A"],
            "oil_capacity_bpd": [180000.0],
        },
        geometry=[shapely.Point(-42.5, -24.5)],
        crs="EPSG:4326",
    )
    write_geo(fac, schema.GeoKind.FACILITIES, root=tmp_path)

    filtered = db.production(source="brazil", field_id="TUPI", start="2026-01", end="2026-01")
    assert len(filtered) == 1
    assert filtered["oil_prod"].dtype == "float32"

    assert len(db.production(field_id=[])) == 0
    assert len(load_geo(schema.GeoKind.FACILITIES, source="brazil", root=tmp_path)) == 1
    assert len(db.wells()) == 0

    joined = db.sql(
        """
        SELECT p.entity_id, p.oil_prod, f.oil_capacity_bpd
        FROM production p
        JOIN facilities f ON p.source = f.source AND p.facility_id = f.facility_id
        """
    )
    assert len(joined) == 1
    assert joined["oil_capacity_bpd"].iloc[0] == 180000.0

    cov = db.coverage()
    assert cov.loc[0, "source"] == "brazil"
    assert cov.loc[0, "rows"] == 1
    assert cov.loc[0, "facilities"] == 1
    assert cov.loc[0, "fields"] == 0


def test_refresh_replaces_requested_year_without_wiping_spillover_or_other_env(
    tmp_path: Path,
) -> None:
    import httpx2

    seed = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W-ON-17", "W-STALE-18"]),
        entity_name=pd.Series(["W-ON-17", "W-STALE-18"]),
        period=pd.Series([date(2017, 1, 1), date(2018, 1, 1)]),
        field_id=pd.Series(["F1", "F1"]),
        field_name=pd.Series(["F1", "F1"]),
        facility_id=pd.Series(["", "OLD STALE FAC"]),
        facility_name=pd.Series([pd.NA, "OLD STALE FAC"]),
        environment=pd.Series(["onshore", "offshore"]),
        rates={"oil_prod": pd.Series([100.0, 999.0])},
    )
    write_production(seed, root=tmp_path)

    portal_html = (
        '<a href="https://www.gov.br/anp/pt-br/centrais-de-conteudo/dados-abertos/arquivos/'
        "arquivos-fase-de-desenvolvimento-e-producao/"
        'arquivos-producao-de-petroleo-e-gas-natural-nacional/pm/producao-mar-2017-2018.csv">m</a>'
    )
    csv_body = (
        (
            "Ano,Mês/Ano,Estado,Bacia,Campo,Poço,Ambiente,Instalação,Produção de Óleo (m³)\n"
            "2017,01/2017,Rio de Janeiro,Santos,F1,W-OFF-17,Mar,FPSO A,158,99\n"
            "2018,01/2018,Rio de Janeiro,Santos,F1,W-FRESH-18,Mar,FPSO A,317,97\n"
        )
        .replace("158,99", '"158,99"')
        .replace("317,97", '"317,97"')
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url.endswith("fase-de-desenvolvimento-e-producao"):
            return httpx2.Response(200, text=portal_html)
        if url.endswith("producao-mar-2017-2018.csv"):
            return httpx2.Response(200, text=csv_body)
        return httpx2.Response(404)

    db = Store(tmp_path)
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    db.ingest(
        "brazil", year=2018, origin="publisher", refresh=True, geo_layers=False, client=client
    )

    df_2018 = db.production(source="brazil", start="2018-01", end="2018-12")
    assert list(df_2018["entity_id"]) == ["W-FRESH-18"]

    df_2017 = db.production(source="brazil", start="2017-01", end="2017-12")
    assert set(df_2017["entity_id"]) == {"W-ON-17", "W-OFF-17"}


def test_multi_source_pruning_matches_filtered_full_scan(tmp_path: Path) -> None:
    from hypothesis import given, settings
    from hypothesis import strategies as st

    from ogprod.store import _production_files

    all_sources = ("brazil", "norway", "mexico", "uk")
    for idx, src in enumerate(all_sources):
        tbl = base.build_production_table(
            source=src,
            entity_type=schema.EntityType.FIELD,
            entity_id=pd.Series([f"F-{idx}"]),
            entity_name=pd.Series([f"Field {idx}"]),
            period=pd.Series([date(2026, 1, 1)]),
            field_id=pd.Series([f"F-{idx}"]),
            field_name=pd.Series([f"Field {idx}"]),
            rates={"oil_prod": pd.Series([float((idx + 1) * 1_000)])},
        )
        write_production(tbl, root=tmp_path)

    full_df = load_production(root=tmp_path)

    @settings(max_examples=30, deadline=None)
    @given(chosen=st.lists(st.sampled_from(all_sources), min_size=0, max_size=6))
    def check(chosen: list[str]) -> None:
        chosen_set = set(chosen)
        pruned_files = _production_files(tmp_path, chosen, None, None)
        pruned_sources = {p.parent.parent.name.split("=", 1)[1] for p in pruned_files}
        assert pruned_sources == chosen_set

        # Also verify single-use iterators work cleanly without exhaustion bugs.
        actual = load_production(source=iter(chosen), root=tmp_path)
        expected = full_df.loc[full_df["source"].isin(chosen_set)].reset_index(drop=True)
        if not chosen_set:
            assert len(actual) == 0
            assert list(actual.columns) == list(expected.columns)
        else:
            pd.testing.assert_frame_equal(actual.reset_index(drop=True), expected)

    check()


def test_write_geo_rejects_null_source_and_path_traversal(tmp_path: Path) -> None:
    null_src = gpd.GeoDataFrame(
        {"source": [pd.NA], "facility_id": ["F1"], "facility_name": ["F1"]},
        geometry=[shapely.Point(-42.5, -24.5)],
        crs="EPSG:4326",
    )
    with pytest.raises(schema.SchemaError, match="source"):
        write_geo(null_src, schema.GeoKind.FACILITIES, root=tmp_path)

    with pytest.raises(ValueError, match="invalid source name"):
        load_geo(schema.GeoKind.FACILITIES, source="../escape", root=tmp_path)

    from ogprod.store import _safe_remote_dest

    for bad_key in ("../escape.csv", "/etc/passwd", "a/../../b.csv", "a\\b.csv"):
        with pytest.raises(ValueError, match="remote file key"):
            _safe_remote_dest(tmp_path, bad_key)


def test_load_production_accepts_datetime_bounds(tmp_path: Path) -> None:
    from datetime import datetime

    tbl = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["F1"]),
        entity_name=pd.Series(["Field 1"]),
        period=pd.Series([date(2026, 1, 1)]),
        field_id=pd.Series(["F1"]),
        field_name=pd.Series(["Field 1"]),
        rates={"oil_prod": pd.Series([1000.0])},
    )
    write_production(tbl, root=tmp_path)
    df = load_production(
        source="norway",
        start=datetime(2026, 1, 1, 12, 30),
        end=datetime(2026, 1, 1, 23, 59),
        root=tmp_path,
    )
    assert len(df) == 1


def test_should_skip_remote_adr0006_property() -> None:
    from hypothesis import given
    from hypothesis import strategies as st

    from ogprod.store import _should_skip_remote

    @given(
        current_year=st.integers(min_value=2000, max_value=2050),
        year_max=st.one_of(st.none(), st.integers(min_value=1950, max_value=2060)),
        recorded=st.booleans(),
        refresh=st.booleans(),
    )
    def check(current_year: int, year_max: int | None, recorded: bool, refresh: bool) -> None:
        remote = base.RemoteFile(url="https://example.test/f.csv", key="f.csv", year_max=year_max)
        rec = {"f.csv": {"sha256": "abc"}} if recorded else {}
        expected = (
            (not refresh) and recorded and (year_max is not None) and (year_max < current_year - 1)
        )
        assert (
            _should_skip_remote(remote, rec, refresh=refresh, current_year=current_year) is expected
        )

    check()


def test_resolve_root_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from ogprod.store import resolve_root

    monkeypatch.setenv("OGPROD_DATA", str(tmp_path / "env_ogprod"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_home"))
    assert resolve_root(tmp_path / "explicit") == tmp_path / "explicit"
    assert resolve_root() == tmp_path / "env_ogprod"

    monkeypatch.delenv("OGPROD_DATA", raising=False)
    assert resolve_root() == tmp_path / "xdg_home" / "ogprod"

    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert resolve_root() == Path.home() / ".local" / "share" / "ogprod"


def test_keep_raw_persists_publisher_downloads(tmp_path: Path) -> None:
    import httpx2

    csv_body = (
        b"prfInformationCarrier,prfYear,prfMonth,prfPrdOilNetMillSm3,prfNpdidInformationCarrier\n"
        b"TROLL,2026,1,1.0,46437\n"
    )

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=csv_body, request=req)

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    Store(tmp_path).ingest(
        "norway", origin="publisher", geo_layers=False, keep_raw=True, client=client
    )
    raw_file = tmp_path / "raw" / "norway" / "production" / "field_production_monthly.csv"
    assert raw_file.exists()
    assert raw_file.read_bytes() == csv_body


def test_empty_load_production_period_dtype_write_geo_strip_and_typed_views(tmp_path: Path) -> None:
    empty_missing = load_production(root=tmp_path)
    assert empty_missing["period"].dtype == "datetime64[us]"

    write_production(
        _make_table([("W1", date(2026, 1, 1), 100.0, 1.0)]),
        root=tmp_path,
    )
    empty_filter_list = load_production(field_id=[], root=tmp_path)
    assert empty_filter_list["period"].dtype == "datetime64[us]"
    empty_date_miss = load_production(start="2099-01", end="2099-12", root=tmp_path)
    assert empty_date_miss["period"].dtype == "datetime64[us]"

    fac = gpd.GeoDataFrame(
        {
            "source": [" brazil ", "brazil"],
            "facility_id": ["F1", "F2"],
            "facility_name": ["Fac 1", "Fac 2"],
        },
        geometry=[shapely.Point(-42.5, -24.5), shapely.Point(-42.6, -24.6)],
        crs="EPSG:4326",
    )
    written = write_geo(fac, schema.GeoKind.FACILITIES, root=tmp_path)
    assert len(written) == 1
    assert written[0].name == "brazil.parquet"
    assert set(
        load_geo(schema.GeoKind.FACILITIES, source="brazil", root=tmp_path)["facility_id"]
    ) == {
        "F1",
        "F2",
    }

    # Typed empty geo views allow DuckDB string/numeric predicates on missing geo layers.
    res = Store(tmp_path).sql("SELECT field_id, area_km2 FROM fields WHERE area_km2 > 0")
    assert res.empty


def test_upsert_and_combine_evict_stale_field_or_facility_id_property(tmp_path: Path) -> None:
    from hypothesis import given, settings
    from hypothesis import strategies as st

    from ogprod.store import combine_tables

    fields = st.sampled_from(["FIELD_A", "FIELD_B", "FIELD_C"])
    facs = st.sampled_from(["", "FPSO_1", "FPSO_2"])

    @settings(max_examples=25, deadline=None)
    @given(
        old_field=fields,
        new_field=fields,
        old_fac=facs,
        new_fac=facs,
        old_oil=st.floats(min_value=1.0, max_value=50_000.0, allow_nan=False, allow_infinity=False),
        new_oil=st.floats(min_value=1.0, max_value=50_000.0, allow_nan=False, allow_infinity=False),
    )
    def check(
        old_field: str,
        new_field: str,
        old_fac: str,
        new_fac: str,
        old_oil: float,
        new_oil: float,
    ) -> None:
        t1 = base.build_production_table(
            source="brazil",
            entity_type=schema.EntityType.WELL,
            entity_id=pd.Series(["W1"]),
            entity_name=pd.Series(["W1"]),
            period=pd.Series([date(2026, 1, 1)]),
            field_id=pd.Series([old_field]),
            field_name=pd.Series([old_field]),
            facility_id=pd.Series([old_fac]),
            facility_name=pd.Series([old_fac or pd.NA]),
            rates={"oil_prod": pd.Series([old_oil])},
        )
        t2 = base.build_production_table(
            source="brazil",
            entity_type=schema.EntityType.WELL,
            entity_id=pd.Series(["W1"]),
            entity_name=pd.Series(["W1"]),
            period=pd.Series([date(2026, 1, 1)]),
            field_id=pd.Series([new_field]),
            field_name=pd.Series([new_field]),
            facility_id=pd.Series([new_fac]),
            facility_name=pd.Series([new_fac or pd.NA]),
            rates={"oil_prod": pd.Series([new_oil])},
        )
        combined = combine_tables([t1, t2]).to_pandas()
        assert len(combined) == 1
        assert combined.iloc[0]["field_id"] == new_field
        assert combined.iloc[0]["facility_id"] == new_fac
        assert float(combined.iloc[0]["oil_prod"]) == pytest.approx(new_oil, rel=1e-5)

        root = tmp_path / f"{old_field}_{new_field}_{old_fac}_{new_fac}"
        write_production(t1, root=root, replace=True)
        write_production(t2, root=root)
        stored = load_production(source="brazil", root=root)
        assert len(stored) == 1
        assert stored.iloc[0]["field_id"] == new_field
        assert stored.iloc[0]["facility_id"] == new_fac
        assert float(stored.iloc[0]["oil_prod"]) == pytest.approx(new_oil, rel=1e-5)

    check()

    # Multi-facility rows within the same incoming table are both preserved on upsert.
    multi = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W1", "W1"]),
        entity_name=pd.Series(["W1", "W1"]),
        period=pd.Series([date(2026, 1, 1), date(2026, 1, 1)]),
        field_id=pd.Series(["FIELD_A", "FIELD_A"]),
        field_name=pd.Series(["FIELD_A", "FIELD_A"]),
        facility_id=pd.Series(["FPSO_1", "FPSO_2"]),
        facility_name=pd.Series(["FPSO_1", "FPSO_2"]),
        rates={"oil_prod": pd.Series([400.0, 600.0])},
    )
    multi_root = tmp_path / "multi_fac"
    write_production(_make_table([("W1", date(2026, 1, 1), 999.0, 1.0)]), root=multi_root)
    write_production(multi, root=multi_root)
    stored_multi = load_production(source="brazil", root=multi_root)
    assert set(stored_multi["facility_id"]) == {"FPSO_1", "FPSO_2"}
    assert float(stored_multi["oil_prod"].sum()) == pytest.approx(1000.0)


def test_incremental_and_env_ingest_clear_zero_revised_rows(tmp_path: Path) -> None:
    import json
    from datetime import UTC, datetime

    import httpx2

    cur_yr = datetime.now(tz=UTC).year
    seed = base.build_production_table(
        source="netherlands",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W-OFF-REVISED", "W-OFF-KEEP", "W-ON-KEEP"]),
        entity_name=pd.Series(["W-OFF-REVISED", "W-OFF-KEEP", "W-ON-KEEP"]),
        period=pd.Series([date(cur_yr, 1, 1)] * 3),
        field_id=pd.Series(["F1", "F1", "F2"]),
        field_name=pd.Series(["F1", "F1", "F2"]),
        environment=pd.Series(["offshore", "offshore", "onshore"]),
        rates={"gas_prod": pd.Series([500.0, 100.0, 200.0])},
    )
    write_production(seed, root=tmp_path)

    # Offshore API returns W-OFF-REVISED revised to 0.0 (dropped) and W-OFF-KEEP active.
    def handler(req: httpx2.Request) -> httpx2.Response:
        body = json.loads(req.content.decode("utf-8"))
        if body.get("product") != "Gas" or body.get("production") != "Produced":
            return httpx2.Response(200, json=[], request=req)
        if body.get("location") == "S":
            return httpx2.Response(
                200,
                json=[
                    {"wellNm": "W-OFF-REVISED", "fieldNm": "F1", "year": str(cur_yr), "jan": 0.0},
                    {"wellNm": "W-OFF-KEEP", "fieldNm": "F1", "year": str(cur_yr), "jan": 3100.0},
                ],
                request=req,
            )
        return httpx2.Response(200, json=[], request=req)

    db = Store(tmp_path)
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        # Environment-scoped incremental ingest (refresh=False) replaces only offshore rows.
        db.ingest(
            "netherlands",
            year=cur_yr,
            origin="publisher",
            environment="offshore",
            refresh=False,
            geo_layers=False,
            client=client,
        )
    df = db.production(source="netherlands")
    assert set(df["entity_id"]) == {"W-OFF-KEEP", "W-ON-KEEP"}


def test_failed_refresh_keeps_live_partition_intact_and_cleans_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx2

    from ogprod import store as store_mod

    seed = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W-OFF-18", "W-ON-18"]),
        entity_name=pd.Series(["W-OFF-18", "W-ON-18"]),
        period=pd.Series([date(2018, 1, 1), date(2018, 1, 1)]),
        field_id=pd.Series(["F1", "F2"]),
        field_name=pd.Series(["F1", "F2"]),
        environment=pd.Series(["offshore", "onshore"]),
        rates={"oil_prod": pd.Series([100.0, 200.0])},
    )
    write_production(seed, root=tmp_path)

    portal_html = (
        '<a href="https://www.gov.br/anp/pt-br/centrais-de-conteudo/dados-abertos/arquivos/'
        "arquivos-fase-de-desenvolvimento-e-producao/"
        'arquivos-producao-de-petroleo-e-gas-natural-nacional/pm/producao-mar-2018.csv">m</a>'
        '<a href="https://www.gov.br/anp/pt-br/centrais-de-conteudo/dados-abertos/arquivos/'
        "arquivos-fase-de-desenvolvimento-e-producao/"
        'arquivos-producao-de-petroleo-e-gas-natural-nacional/pt/producao-terra-2018.csv">t</a>'
    )
    mar_csv = (
        "Ano,Mês/Ano,Estado,Bacia,Campo,Poço,Ambiente,Instalação,Produção de Óleo (m³)\n"
        '2018,01/2018,Rio de Janeiro,Santos,F1,W-NEW-OFF,Mar,FPSO A,"158,99"\n'
    )

    def handler(req: httpx2.Request) -> httpx2.Response:
        url = str(req.url)
        if url.endswith("fase-de-desenvolvimento-e-producao"):
            return httpx2.Response(200, text=portal_html, request=req)
        if url.endswith("producao-mar-2018.csv"):
            return httpx2.Response(200, text=mar_csv, request=req)
        return httpx2.Response(503, request=req)

    # Force a mid-run flush after file 1 before file 2 fails.
    monkeypatch.setattr(store_mod, "_BATCH_ROWS", 1)
    monkeypatch.setattr(base.time, "sleep", lambda _: None)

    db = Store(tmp_path)
    with (
        httpx2.Client(transport=httpx2.MockTransport(handler)) as client,
        pytest.raises(httpx2.HTTPStatusError),
    ):
        db.ingest(
            "brazil", year=2018, origin="publisher", refresh=True, geo_layers=False, client=client
        )

    # Live 2018 partition must still contain BOTH original rows, and staging dir must be gone.
    df = db.production(source="brazil")
    assert set(df["entity_id"]) == {"W-OFF-18", "W-ON-18"}
    prod_dir = tmp_path / "store" / "production"
    assert not list(prod_dir.glob(".staging-*"))


def test_store_rejects_mexico_well_and_field_overlap_but_allows_disjoint_us_ak_ngl(
    tmp_path: Path,
) -> None:
    data_dir = Path(__file__).parent / "data"
    db = Store(tmp_path / "mx")
    db.ingest("mexico", files=[data_dir / "mexico_campos_sample.csv"], geo_layers=False)
    assert len(db.production(source="mexico")) == 2

    with pytest.raises(schema.SchemaError, match="cannot mix 'well' and 'field'"):
        db.ingest("mexico", files=[data_dir / "mexico_pozos_sample.csv"], geo_layers=False)

    # Failed ingest must leave existing field rows intact.
    assert set(db.production(source="mexico")["entity_type"]) == {"field"}

    # Disjoint rate columns across well (oil) and field (ngl_prod) remain valid (us-ak pattern).
    ak_well = base.build_production_table(
        source="us-ak",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["50029200010000"]),
        entity_name=pd.Series(["PRUDHOE 1"]),
        period=pd.Series([date(2025, 1, 1)]),
        field_id=pd.Series(["PRUDHOE BAY"]),
        field_name=pd.Series(["Prudhoe Bay"]),
        rates={"oil_prod": pd.Series([1000.0])},
    )
    ak_ngl = base.build_production_table(
        source="us-ak",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["PRUDHOE BAY"]),
        entity_name=pd.Series(["Prudhoe Bay"]),
        period=pd.Series([date(2025, 1, 1)]),
        field_id=pd.Series(["PRUDHOE BAY"]),
        field_name=pd.Series(["Prudhoe Bay"]),
        rates={"ngl_prod": pd.Series([500.0])},
    )
    ak_root = tmp_path / "ak"
    write_production(ak_well, root=ak_root)
    write_production(ak_ngl, root=ak_root)
    assert set(load_production(source="us-ak", root=ak_root)["entity_type"]) == {"well", "field"}


def test_store_filters_environment_on_single_file_sources_and_rejects_mirror_opts_on_publisher(
    tmp_path: Path,
) -> None:
    import httpx2

    db = Store(tmp_path / "opts")
    with pytest.raises(ValueError, match="only supported with origin='mirror'"):
        db.ingest("brazil", origin="publisher", mirror="mralbu/ogprod")
    with pytest.raises(ValueError, match="only supported with origin='mirror'"):
        db.ingest("brazil", origin="publisher", revision="v2")
    with pytest.raises(ValueError, match="only supported with origin='mirror'"):
        db.ingest(
            "brazil",
            files=[Path(__file__).parent / "data" / "anp_mar_2026_sample.csv"],
            mirror="mralbu/ogprod",
        )

    # Italy publishes onshore + offshore in a single CSV; --environment must filter rows.
    italy_csv = (
        "Anno;Minerale;Titolo;Regione;Ub;Operatore;Gennaio\n"
        "2025;Gas;VAL D'AGRI;Basilicata;T;ENI;31000\n"
        "2025;Gas;BARBARA;Marche;M;ENI;62000\n"
    )
    html = '<a href="/wp-content/uploads/dati/produzione/produzione-2025.csv">csv</a>'

    def handler(req: httpx2.Request) -> httpx2.Response:
        url = str(req.url)
        if url.endswith(".csv"):
            return httpx2.Response(200, text=italy_csv, request=req)
        return httpx2.Response(200, text=html, request=req)

    it_db = Store(tmp_path / "italy")
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        it_db.ingest(
            "italy",
            origin="publisher",
            environment="offshore",
            geo_layers=False,
            client=client,
        )
    df = it_db.production(source="italy")
    assert set(df["field_id"]) == {"BARBARA"}
    assert set(df["environment"]) == {"offshore"}


def test_geo_failure_keeps_production_manifest_and_healthy_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx2

    connector = sources.get("norway")
    old_fields = gpd.GeoDataFrame(
        {"source": ["norway"], "field_id": ["OLD"], "field_name": ["OLD"]},
        geometry=[shapely.box(2, 60, 3, 61)],
        crs="EPSG:4326",
    )
    write_geo(old_fields, schema.GeoKind.FIELDS, root=tmp_path)
    facilities = gpd.GeoDataFrame(
        {"source": ["norway"], "facility_id": ["A"], "facility_name": ["A"]},
        geometry=[shapely.Point(2, 60)],
        crs="EPSG:4326",
    )

    def fetch_geo(
        _self: base.Source, kind: schema.GeoKind, dest_dir: Path, *, client: httpx2.Client
    ) -> list[base.DownloadResult]:
        del client
        if kind is schema.GeoKind.FIELDS:
            raise ValueError("not a fields shapefile")
        if kind is schema.GeoKind.WELLS:
            raise NotImplementedError
        return [base.DownloadResult(url="https://x.test", path=dest_dir, sha256="0", size_bytes=1)]

    monkeypatch.setattr(type(connector), "fetch_geo", fetch_geo)
    monkeypatch.setattr(type(connector), "parse_geo", lambda *_args: facilities)
    csv_body = (
        b"prfInformationCarrier,prfYear,prfMonth,prfPrdOilNetMillSm3,prfNpdidInformationCarrier\n"
        b"TROLL,2026,1,1.0,46437\n"
    )
    transport = httpx2.MockTransport(
        lambda req: httpx2.Response(200, content=csv_body, request=req)
    )
    db = Store(tmp_path)
    with (
        httpx2.Client(transport=transport) as client,
        pytest.raises(GeoIngestError, match="not a fields shapefile") as exc_info,
    ):
        db.ingest("norway", origin="publisher", refresh=True, client=client)

    assert exc_info.value.errors == {"fields": "ValueError: not a fields shapefile"}
    assert exc_info.value.summary.production_rows == 1
    assert exc_info.value.summary.geo_counts == {"facilities": 1}
    assert len(db.production(source="norway")) == 1
    assert db.fields(source="norway")["field_id"].tolist() == ["OLD"]
    entry = db.manifest()["sources"]["norway"]
    assert "updated_at" in entry
    assert "field_production_monthly.csv" in entry["files"]
