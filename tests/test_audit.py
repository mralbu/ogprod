"""Tests for ogprod.audit, HTTP retry/truncation hardening, and `ogprod audit` CLI."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path

import geopandas as gpd
import httpx2
import pandas as pd
import pyarrow.parquet as pq
import pytest
import shapely
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from ogprod import Store, audit, schema
from ogprod.cli import APP_NAME, cli
from ogprod.sources import base, brazil, mexico
from ogprod.store import write_geo, write_production


@given(
    start_year=st.integers(min_value=1970, max_value=2030),
    span_months=st.integers(min_value=3, max_value=36),
    drop_indices=st.sets(st.integers(min_value=1, max_value=34), max_size=6),
)
def test_missing_months_in_span_exact_complement(
    start_year: int, span_months: int, drop_indices: set[int]
) -> None:
    all_months: list[date] = []
    for offset in range(span_months):
        yr, mo = divmod((start_year * 12) + offset, 12)
        all_months.append(date(yr, mo + 1, 1))
    valid_drops = {i for i in drop_indices if 0 < i < span_months - 1}
    kept = [m for i, m in enumerate(all_months) if i not in valid_drops]
    expected = [f"{all_months[i]:%Y-%m}" for i in sorted(valid_drops)]
    assert audit._missing_months_in_span(kept) == expected


def test_audit_store_clean_and_cli_exit_zero(tmp_path: Path) -> None:
    table = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["1", "1"]),
        entity_name=pd.Series(["TROLL", "TROLL"]),
        period=pd.Series([date(2026, 8, 1), date(2026, 9, 1)]),
        field_id=pd.Series(["1", "1"]),
        field_name=pd.Series(["TROLL", "TROLL"]),
        environment=pd.Series(["offshore", "offshore"]),
        rates={"oil_prod": pd.Series([1000.0, 1100.0]), "gas_prod": pd.Series([500.0, 520.0])},
    )
    write_production(table, root=tmp_path)
    fields = gpd.GeoDataFrame(
        {
            "source": ["norway"],
            "field_id": ["1"],
            "field_name": ["TROLL"],
            "discovery_date": ["1979-01-01"],
        },
        geometry=[shapely.box(3.0, 60.0, 4.0, 61.0)],
        crs="EPSG:4326",
    )
    write_geo(fields, schema.GeoKind.FIELDS, root=tmp_path)

    report = Store(tmp_path).audit(reference_date=date(2026, 10, 1))
    assert report.ok
    assert report.findings == ()

    res = CliRunner().invoke(
        cli,
        ["audit", "--data-dir", str(tmp_path), "--stale-months", "24", "--json"],
        prog_name=APP_NAME,
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["error_count"] == 0


def test_audit_store_detects_corruption_staleness_joins_and_geo_hygiene(tmp_path: Path) -> None:
    table = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W1", "W1", "W2", "W2", "W3"]),
        entity_name=pd.Series(["W1", "W1", "W2", "W2", "W3"]),
        period=pd.Series(
            [
                date(2018, 1, 1),
                date(2018, 2, 1),
                date(2025, 1, 1),
                date(2025, 9, 1),
                date(2025, 12, 1),
            ]
        ),
        field_id=pd.Series(["UNMATCHED", "UNMATCHED", "UNMATCHED", "UNMATCHED", "UNMATCHED"]),
        field_name=pd.Series(["UNMATCHED"] * 5),
        environment=pd.Series(["onshore", "onshore", "onshore", "onshore", "offshore"]),
        rates={
            "oil_prod": pd.Series([0.0, 100.0, 80.0, 80.0, 5000.0]),
            "gas_prod": pd.Series([0.0, 10.0, 5.0, 5.0, 200.0]),
        },
    )
    write_production(table, root=tmp_path)

    bad_fields = schema.empty_geo(schema.GeoKind.FIELDS)
    bad_fields.loc[0, ["source", "field_id", "field_name", "discovery_date", "status"]] = [
        "brazil",
        "OTHER",
        "OTHER",
        "12/05/2016",
        "   ",
    ]
    bad_fields.loc[0, "geometry"] = shapely.box(-42.0, -24.0, -41.0, -23.0)
    fields_path = tmp_path / "store" / "geo" / "fields" / "brazil.parquet"
    fields_path.parent.mkdir(parents=True, exist_ok=True)
    bad_fields.to_parquet(fields_path, index=False)

    bad_wells = schema.empty_geo(schema.GeoKind.WELLS)
    bad_wells.loc[0, ["source", "well_id", "well_name", "field_id"]] = [
        "brazil",
        "W-OTHER",
        "W-OTHER",
        "NO DISPONIBLE",
    ]
    bad_wells.loc[0, "geometry"] = shapely.Point(-42.0, -24.0)
    wells_path = tmp_path / "store" / "geo" / "wells" / "brazil.parquet"
    wells_path.parent.mkdir(parents=True, exist_ok=True)
    bad_wells.to_parquet(wells_path, index=False)

    report = audit.audit_store(tmp_path, reference_date=date(2026, 11, 1), stale_months=6)
    checks = {(f.severity, f.check) for f in report.findings}
    assert ("error", "zero_hydrocarbon_month") in checks
    assert ("error", "missing_months") in checks
    assert ("error", "env_tail_lag") in checks
    assert ("error", "geo_dates") in checks
    assert ("error", "geo_whitespace") in checks
    assert ("warning", "stale_feed") in checks
    assert ("warning", "join_coverage") in checks
    assert ("warning", "geo_sentinels") in checks
    assert not report.ok

    res = CliRunner().invoke(cli, ["audit", "--data-dir", str(tmp_path)], prog_name=APP_NAME)
    assert res.exit_code == 1
    assert "[error]" in res.stdout


def test_audit_detects_out_of_year_partition_and_strict_warning_exit(tmp_path: Path) -> None:
    table = base.build_production_table(
        source="mexico",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["F1"]),
        entity_name=pd.Series(["F1"]),
        period=pd.Series([date(2024, 1, 1)]),
        field_id=pd.Series(["F1"]),
        field_name=pd.Series(["F1"]),
        environment=pd.Series(["onshore"]),
        rates={"oil_prod": pd.Series([500.0])},
    )
    write_production(table, root=tmp_path)
    res_warn = CliRunner().invoke(
        cli,
        ["audit", "--data-dir", str(tmp_path), "--stale-months", "1"],
        prog_name=APP_NAME,
    )
    assert res_warn.exit_code == 0
    res_strict = CliRunner().invoke(
        cli,
        ["audit", "--data-dir", str(tmp_path), "--stale-months", "1", "--strict"],
        prog_name=APP_NAME,
    )
    assert res_strict.exit_code == 1

    wrong_path = tmp_path / "store" / "production" / "source=mexico" / "year=2025" / "data.parquet"
    wrong_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, wrong_path)
    report = audit.audit_store(tmp_path, reference_date=date(2025, 2, 1))
    assert any(
        f.check == "partition" and "out-of-partition years" in f.message for f in report.errors
    )


def test_http_retry_and_truncated_content_length_recovery(tmp_path: Path) -> None:
    calls = {"get": 0, "dl": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url.endswith("/flaky"):
            calls["get"] += 1
            if calls["get"] == 1:
                return httpx2.Response(503, text="busy")
            return httpx2.Response(200, text="ok")
        if url.endswith("/not-found"):
            return httpx2.Response(404, text="missing")
        if url.endswith("/truncated"):
            calls["dl"] += 1
            if calls["dl"] == 1:
                return httpx2.Response(200, content=b"short", headers={"Content-Length": "100"})
            return httpx2.Response(200, content=b"complete", headers={"Content-Length": "8"})
        return httpx2.Response(404)

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    resp = base.get_with_retry(client, "https://example.test/flaky", retries=3, backoff_s=0.0)
    assert resp.text == "ok"
    assert calls["get"] == 2

    with pytest.raises(httpx2.HTTPStatusError):
        base.get_with_retry(client, "https://example.test/not-found", retries=3, backoff_s=0.0)

    dest = tmp_path / "file.bin"
    dl = base.download_file(
        client, "https://example.test/truncated", dest, retries=3, backoff_s=0.0
    )
    assert dl.size_bytes == 8
    assert dest.read_bytes() == b"complete"
    assert calls["dl"] == 2
    assert not dest.with_name(f"{dest.name}.part").exists()


def test_parsers_reject_non_empty_csv_collapsing_to_zero_rows() -> None:
    br_null_wells = (
        "Ano,Mês/Ano,Estado,Bacia,Campo,Poço,Ambiente,Instalação,Produção de Óleo (m³)\n"
        "2026,01/2026,Bahia,Recôncavo,CAMPO A,,Terra,Não Informado,10\n"
    )
    with pytest.raises(ValueError, match="0 valid well/period rows"):
        brazil.Brazil().parse_production(io.BytesIO(br_null_wells.encode("utf-8")))

    mx_null_fields = (
        "FECHA,CAMPO_OFICIAL,CAMPO_SIH,UBICACION,PETROLEO_MBD\n01/2025,,,Terrestre,10.0\n"
    )
    with pytest.raises(ValueError, match="0 valid field/period rows"):
        mexico.Mexico().parse_production(io.BytesIO(mx_null_fields.encode("utf-8")))


def test_audit_store_reports_corrupt_parquet_without_crashing(tmp_path: Path) -> None:
    bad_prod = tmp_path / "store" / "production" / "source=norway" / "year=2025" / "data.parquet"
    bad_prod.parent.mkdir(parents=True, exist_ok=True)
    bad_prod.write_bytes(b"not a valid parquet file")

    bad_geo = tmp_path / "store" / "geo" / "fields" / "norway.parquet"
    bad_geo.parent.mkdir(parents=True, exist_ok=True)
    bad_geo.write_bytes(b"corrupt geoparquet bytes")

    report = audit.audit_store(tmp_path, reference_date=date(2025, 2, 1))
    assert not report.ok
    checks = {f.check for f in report.errors}
    assert {"partition", "geo_schema"} <= checks


def test_shared_base_post_retry_and_arcgis_pagination(tmp_path: Path) -> None:
    calls = {"post": 0, "pages": 0, "inf": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url.endswith("/post-flaky"):
            calls["post"] += 1
            if calls["post"] == 1:
                return httpx2.Response(503, text="busy")
            return httpx2.Response(200, json={"ok": True})
        if "/infinite" in url:
            calls["inf"] += 1
            return httpx2.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "exceededTransferLimit": True,
                    "features": [{"type": "Feature", "properties": {"id": calls["inf"]}}],
                },
            )
        if "/paginated" in url:
            calls["pages"] += 1
            if calls["pages"] == 1:
                return httpx2.Response(
                    200,
                    json={
                        "type": "FeatureCollection",
                        "exceededTransferLimit": True,
                        "features": [{"type": "Feature", "properties": {"id": 1}}],
                    },
                )
            return httpx2.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "exceededTransferLimit": False,
                    "features": [{"type": "Feature", "properties": {"id": 2}}],
                },
            )
        return httpx2.Response(404)

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    resp = base.post_with_retry(
        client, "https://example.test/post-flaky", json_body={"a": 1}, retries=3, backoff_s=0.0
    )
    assert resp.json() == {"ok": True}
    assert calls["post"] == 2

    dl = base.fetch_arcgis_paginated(
        client,
        "https://example.test/paginated?f=geojson",
        tmp_path / "paginated.geojson",
        page_size=1,
        label="Test",
    )
    data = json.loads(dl.path.read_text(encoding="utf-8"))
    assert [f["properties"]["id"] for f in data["features"]] == [1, 2]

    with pytest.raises(ValueError, match="exceeded 2 pages"):
        base.fetch_arcgis_paginated(
            client,
            "https://example.test/infinite?f=geojson",
            tmp_path / "inf.geojson",
            page_size=1,
            max_pages=2,
            label="Test",
        )


def test_arcgis_pagination_missing_exceeded_flag_and_stall_detection(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if "/stalled" in url:
            return httpx2.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "features": [{"type": "Feature", "properties": {"id": 99}}],
                },
            )
        if "/no-flag" in url:
            if "resultOffset=0" in url:
                # Server maxRecordCount=1 < page_size=2000 and omits exceededTransferLimit.
                return httpx2.Response(
                    200,
                    json={
                        "type": "FeatureCollection",
                        "features": [{"type": "Feature", "properties": {"id": 10}}],
                    },
                )
            if "resultOffset=1" in url:
                return httpx2.Response(
                    200,
                    json={
                        "type": "FeatureCollection",
                        "features": [{"type": "Feature", "properties": {"id": 20}}],
                    },
                )
            return httpx2.Response(200, json={"type": "FeatureCollection", "features": []})
        return httpx2.Response(404)

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    dl_no_flag = base.fetch_arcgis_paginated(
        client,
        "https://example.test/no-flag?f=geojson",
        tmp_path / "no_flag.geojson",
        page_size=2_000,
        label="NoFlag",
    )
    no_flag_data = json.loads(dl_no_flag.path.read_text(encoding="utf-8"))
    assert [f["properties"]["id"] for f in no_flag_data["features"]] == [10, 20]

    with pytest.raises(ValueError, match="pagination stalled"):
        base.fetch_arcgis_paginated(
            client,
            "https://example.test/stalled?f=geojson",
            tmp_path / "stalled.geojson",
            page_size=2_000,
            label="Stalled",
        )


def test_fetch_wfs_geojson_pagination_and_truncation_checks(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if "/paged" in url:
            if "startIndex=2" in url:
                return httpx2.Response(
                    200,
                    json={
                        "type": "FeatureCollection",
                        "numberMatched": 3,
                        "features": [{"type": "Feature", "properties": {"id": 3}}],
                    },
                )
            return httpx2.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "crs": {"type": "name", "properties": {"name": "EPSG:23031"}},
                    "numberMatched": 3,
                    "features": [
                        {"type": "Feature", "properties": {"id": 1}},
                        {"type": "Feature", "properties": {"id": 2}},
                    ],
                },
            )
        if "/truncated" in url:
            if "startIndex=" in url:
                return httpx2.Response(
                    200,
                    json={"type": "FeatureCollection", "numberMatched": 10, "features": []},
                )
            return httpx2.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "numberMatched": 10,
                    "features": [{"type": "Feature", "properties": {"id": 1}}],
                },
            )
        return httpx2.Response(404)

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    dl = base.fetch_wfs_geojson(
        client,
        "https://example.test/paged?service=WFS",
        tmp_path / "wfs.geojson",
        page_size=2,
        label="Demo",
    )
    payload = json.loads(dl.path.read_text(encoding="utf-8"))
    assert [f["properties"]["id"] for f in payload["features"]] == [1, 2, 3]
    assert payload["crs"]["properties"]["name"] == "EPSG:23031"

    with pytest.raises(ValueError, match="WFS truncated: expected 10 features, got 1"):
        base.fetch_wfs_geojson(
            client,
            "https://example.test/truncated?service=WFS",
            tmp_path / "trunc.geojson",
            page_size=2,
            label="Demo",
        )


def test_audit_store_rejects_unknown_or_missing_source(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown source 'brzil'"):
        audit.audit_store(tmp_path, source="brzil")
    with pytest.raises(ValueError, match="has no data in store"):
        audit.audit_store(tmp_path, source="brazil")

    res = CliRunner().invoke(
        cli, ["audit", "--source", "brzil", "--data-dir", str(tmp_path)], prog_name=APP_NAME
    )
    assert res.exit_code == 1
    assert "unknown source 'brzil'" in res.output


def test_audit_store_source_filter_skips_unrelated_corrupt_partitions(tmp_path: Path) -> None:
    table = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["1", "1"]),
        entity_name=pd.Series(["TROLL", "TROLL"]),
        period=pd.Series([date(2026, 8, 1), date(2026, 9, 1)]),
        field_id=pd.Series(["1", "1"]),
        field_name=pd.Series(["TROLL", "TROLL"]),
        environment=pd.Series(["offshore", "offshore"]),
        rates={"oil_prod": pd.Series([1000.0, 1100.0]), "gas_prod": pd.Series([500.0, 520.0])},
    )
    write_production(table, root=tmp_path)

    # Plant corrupt production and geo files for an unrelated source.
    bad_prod = tmp_path / "store" / "production" / "source=brazil" / "year=2026" / "data.parquet"
    bad_prod.parent.mkdir(parents=True, exist_ok=True)
    bad_prod.write_bytes(b"corrupt unrelated parquet")
    bad_geo = tmp_path / "store" / "geo" / "fields" / "brazil.parquet"
    bad_geo.parent.mkdir(parents=True, exist_ok=True)
    bad_geo.write_bytes(b"corrupt unrelated geo")

    report = audit.audit_store(tmp_path, source="norway", reference_date=date(2026, 10, 1))
    assert report.ok
    assert report.sources == ("norway",)
    assert report.findings == ()

    with pytest.raises(ValueError, match="invalid source name"):
        audit.audit_store(tmp_path, source="../outside", reference_date=date(2026, 10, 1))


@given(
    bad_env=st.text(min_size=1, max_size=24).filter(
        lambda s: s.strip().lower() not in {"onshore", "offshore"}
    )
)
def test_normalize_environment_filter_rejects_invalid_values(bad_env: str) -> None:
    assert base.normalize_environment_filter(None, "demo") is None
    assert base.normalize_environment_filter("  ONSHORE ", "demo") == "onshore"
    assert base.normalize_environment_filter("OffShore", "demo") == "offshore"
    with pytest.raises(ValueError, match="demo environment"):
        base.normalize_environment_filter(bad_env, "demo")


def test_audit_store_handles_missing_geo_with_typed_empty_views(tmp_path: Path) -> None:
    table = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["1"]),
        entity_name=pd.Series(["TROLL"]),
        period=pd.Series([date(2026, 9, 1)]),
        field_id=pd.Series(["1"]),
        field_name=pd.Series(["TROLL"]),
        environment=pd.Series(["offshore"]),
        rates={"oil_prod": pd.Series([1000.0])},
    )
    write_production(table, root=tmp_path)
    report = audit.audit_store(tmp_path, source="norway", reference_date=date(2026, 10, 1))
    assert report.ok
    assert report.findings == ()
