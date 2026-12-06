"""Tests for the live DuckDB-backed local web explorer server (ogprod.serve and CLI)."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import geopandas as gpd
import pandas as pd
import pytest
import shapely
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from ogprod import schema, serve
from ogprod.cli import cli
from ogprod.sources import base
from ogprod.store import write_geo, write_production


def _seed_store(root: Path) -> None:
    br_table = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["7-BUZ-1-RJS", "7-BUZ-1-RJS", "35/11-12"]),
        entity_name=pd.Series(["7-BUZ-1-RJS", "7-BUZ-1-RJS", "35/11-12"]),
        period=pd.Series([date(2025, 12, 1), date(2026, 1, 1), date(2026, 1, 1)]),
        field_id=pd.Series(["BUZIOS", "BUZIOS", "BUZIOS"]),
        field_name=pd.Series(["BÚZIOS", "BÚZIOS", "BÚZIOS"]),
        facility_id=pd.Series(["FPSO-1", "FPSO-1", "FPSO-1"]),
        facility_name=pd.Series(["FPSO One", "FPSO One", "FPSO One"]),
        basin=pd.Series(["Santos", "Santos", "Santos"]),
        region=pd.Series(["Rio de Janeiro", "Rio de Janeiro", "Rio de Janeiro"]),
        environment=pd.Series(["offshore", "offshore", "offshore"]),
        rates={
            "oil_prod": pd.Series([90_000.0, 120_000.0, 15_000.0]),
            "gas_prod": pd.Series([3_000.0, 3_600.0, 500.0]),
        },
    )
    write_production(br_table, root=root)

    fields = gpd.GeoDataFrame(
        {
            "source": ["brazil"],
            "field_id": ["BUZIOS"],
            "field_name": ["BÚZIOS"],
            "basin": ["Santos"],
            "operator": ["PETROBRAS"],
            "environment": ["offshore"],
        },
        geometry=[shapely.box(-42.7, -24.7, -42.4, -24.5)],
        crs="EPSG:4326",
    )
    write_geo(fields, schema.GeoKind.FIELDS, root=root)

    facilities = gpd.GeoDataFrame(
        {
            "source": ["brazil"],
            "facility_id": ["FPSO-1"],
            "facility_name": ["FPSO One"],
            "facility_type": ["FPSO"],
            "fields": ["BÚZIOS"],
            "basin": ["Santos"],
            "operator": ["PETROBRAS"],
            "oil_capacity_bpd": [150_000.0],
        },
        geometry=[shapely.Point(-42.55, -24.6)],
        crs="EPSG:4326",
    )
    write_geo(facilities, schema.GeoKind.FACILITIES, root=root)

    wells = gpd.GeoDataFrame(
        {
            "source": ["brazil", "brazil"],
            "well_id": ["7-BUZ-1-RJS", "35/11-12"],
            "well_name": ["7-BUZ-1-RJS", "35/11-12"],
            "field_id": ["BUZIOS", "BUZIOS"],
            "field_name": ["BÚZIOS", "BÚZIOS"],
            "basin": ["Santos", "Santos"],
            "environment": ["offshore", "offshore"],
        },
        geometry=[shapely.Point(-42.52, -24.58), shapely.Point(-42.53, -24.59)],
        crs="EPSG:4326",
    )
    write_geo(wells, schema.GeoKind.WELLS, root=root)


def _seed_site_dir(site_dir: Path) -> None:
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text("<!doctype html><html><body>ogprod</body></html>", "utf-8")
    assets = site_dir / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "app.js").write_text("console.log('ogprod');", "utf-8")


@contextmanager
def _running_server(
    data_dir: Path,
    site_dir: Path,
    *,
    tiles_path: Path | None = None,
) -> Generator[tuple[str, int]]:
    server = serve.create_server(
        data_dir=data_dir,
        host="127.0.0.1",
        port=0,
        site_dir=site_dir,
        tiles_path=tiles_path,
        quiet=True,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    host_str = host.decode("ascii") if isinstance(host, bytes) else str(host)
    try:
        yield host_str, int(port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _http_get(
    host: str,
    port: int,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, body
    finally:
        conn.close()


@given(
    file_size=st.integers(min_value=1, max_value=10_000),
    start=st.integers(min_value=0, max_value=10_000),
    end=st.integers(min_value=0, max_value=12_000),
)
def test_parse_byte_range_invariants(file_size: int, start: int, end: int) -> None:
    res = serve.parse_byte_range(f"bytes={start}-{end}", file_size)
    if start < file_size and end >= start:
        assert res == (start, min(end, file_size - 1))
        assert 0 <= res[0] <= res[1] < file_size
    else:
        assert res is None


@given(
    file_size=st.integers(min_value=1, max_value=10_000),
    suffix=st.integers(min_value=1, max_value=12_000),
)
def test_parse_byte_range_suffix(file_size: int, suffix: int) -> None:
    res = serve.parse_byte_range(f"bytes=-{suffix}", file_size)
    assert res == (max(0, file_size - suffix), file_size - 1)


@given(url_path=st.text(max_size=80))
def test_resolve_static_file_never_escapes_root(url_path: str, tmp_path_factory: Any) -> None:
    root = tmp_path_factory.mktemp("static")
    (root / "index.html").write_text("ok", "utf-8")
    resolved = serve.resolve_static_file(root, url_path)
    if resolved is not None:
        assert resolved.is_relative_to(root.resolve())
        assert resolved.is_file()


def test_resolve_site_dir_validates_explicit_path(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match=r"index\.html"):
        serve.resolve_site_dir(empty_dir)

    _seed_site_dir(empty_dir)
    assert serve.resolve_site_dir(empty_dir) == empty_dir.resolve()


def test_local_server_serves_live_store_endpoints_and_static_assets(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    site_dir = tmp_path / "site"
    _seed_store(data_dir)
    _seed_site_dir(site_dir)

    with _running_server(data_dir, site_dir) as (host, port):
        status, headers, body = _http_get(host, port, "/data/meta.json")
        assert status == 200
        assert "application/json" in headers["content-type"]
        meta = json.loads(body)
        assert meta["local"] is True
        assert meta["has_tiles"] is False
        assert [s["id"] for s in meta["sources"]] == ["brazil"]

        status, _, body = _http_get(host, port, "/data/rollups/country_monthly.json")
        assert status == 200
        country = json.loads(body)
        assert len(country["brazil"]) == 2
        assert country["brazil"][-1]["oil_prod"] == pytest.approx(135_000.0)

        status, _, body = _http_get(host, port, "/data/rollups/basin_monthly.json")
        assert status == 200
        assert "Santos" in json.loads(body)["brazil"]

        status, _, body = _http_get(host, port, "/data/rollups/fields_summary.json")
        assert status == 200
        assert json.loads(body)[0]["field_id"] == "BUZIOS"

        status, _, body = _http_get(host, port, "/data/rollups/facilities_summary.json")
        assert status == 200
        assert json.loads(body)[0]["facility_id"] == "FPSO-1"

        status, _, body = _http_get(host, port, "/data/rollups/field_monthly/brazil.json")
        assert status == 200
        assert len(json.loads(body)["BUZIOS"]) == 2

        status, _, body = _http_get(host, port, "/data/rollups/facility_monthly/brazil.json")
        assert status == 200
        fac_pts = json.loads(body)["FPSO-1"]
        assert fac_pts[-1]["oil_util"] == pytest.approx(0.9)

        status, _, body = _http_get(host, port, "/data/search/index.json")
        assert status == 200
        types = {entry["t"] for entry in json.loads(body)}
        assert types == {"field", "facility", "well"}

        status, headers, body = _http_get(host, port, "/data/geo/fields.geojson")
        assert status == 200
        assert "application/geo+json" in headers["content-type"]
        fields_fc = json.loads(body)
        assert fields_fc["type"] == "FeatureCollection"
        assert len(fields_fc["features"]) == 1
        assert fields_fc["features"][0]["geometry"]["type"] == "Polygon"
        assert fields_fc["features"][0]["properties"]["field_id"] == "BUZIOS"

        status, headers, body = _http_get(host, port, "/data/geo/wells.geojson")
        assert status == 200
        assert "application/geo+json" in headers["content-type"]
        wells_fc = json.loads(body)
        assert wells_fc["type"] == "FeatureCollection"
        assert len(wells_fc["features"]) == 2
        assert wells_fc["features"][0]["geometry"]["type"] == "Point"

        qs = urlencode({"source": "brazil", "id": "35/11-12"})
        status, _, body = _http_get(host, port, f"/data/well.json?{qs}")
        assert status == 200
        well_pts = json.loads(body)
        assert len(well_pts) == 1
        assert well_pts[0]["oil_prod"] == pytest.approx(15_000.0)

        status, _, _ = _http_get(host, port, "/data/well.json?source=brazil")
        assert status == 400

        status, headers, body = _http_get(host, port, "/llms.txt")
        assert status == 200
        assert "text/markdown" in headers["content-type"]
        assert b"brazil" in body

        status, _, body = _http_get(host, port, "/")
        assert status == 200
        assert b"ogprod" in body

        status, _, body = _http_get(host, port, "/brazil/field/BUZIOS")
        assert status == 200
        assert b"ogprod" in body

        status, headers, body = _http_get(host, port, "/assets/app.js")
        assert status == 200
        assert "max-age=3600" in headers["cache-control"]
        assert b"console.log" in body

        status, _, _ = _http_get(host, port, "/assets/missing.js")
        assert status == 404

        status, _, _ = _http_get(host, port, "/data/tiles/ogprod.pmtiles")
        assert status == 404


def test_local_server_invalidates_cache_when_store_changes(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    site_dir = tmp_path / "site"
    _seed_store(data_dir)
    _seed_site_dir(site_dir)

    with _running_server(data_dir, site_dir) as (host, port):
        status, _, body = _http_get(host, port, "/data/meta.json")
        assert status == 200
        assert [s["id"] for s in json.loads(body)["sources"]] == ["brazil"]

        no_table = base.build_production_table(
            source="norway",
            entity_type=schema.EntityType.FIELD,
            entity_id=pd.Series(["26376286"]),
            entity_name=pd.Series(["JOHAN SVERDRUP"]),
            period=pd.Series([date(2026, 1, 1)]),
            field_id=pd.Series(["26376286"]),
            field_name=pd.Series(["JOHAN SVERDRUP"]),
            environment=pd.Series(["offshore"]),
            rates={"oil_prod": pd.Series([700_000.0])},
        )
        write_production(no_table, root=data_dir)

        status, _, body = _http_get(host, port, "/data/meta.json")
        assert status == 200
        assert [s["id"] for s in json.loads(body)["sources"]] == ["brazil", "norway"]


def test_local_server_serves_pmtiles_with_byte_ranges(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    site_dir = tmp_path / "site"
    tiles_file = tmp_path / "ogprod.pmtiles"
    tiles_file.write_bytes(b"0123456789abcdef")
    _seed_site_dir(site_dir)

    with _running_server(data_dir, site_dir, tiles_path=tiles_file) as (host, port):
        status, _, body = _http_get(host, port, "/data/meta.json")
        assert status == 200
        assert json.loads(body)["has_tiles"] is True

        status, headers, body = _http_get(
            host,
            port,
            "/data/tiles/ogprod.pmtiles",
            headers={"Range": "bytes=4-9"},
        )
        assert status == 206
        assert headers["content-range"] == "bytes 4-9/16"
        assert body == b"456789"

        status, headers, body = _http_get(
            host,
            port,
            "/data/tiles/ogprod.pmtiles",
            method="HEAD",
            headers={"Range": "bytes=0-3"},
        )
        assert status == 206
        assert headers["content-length"] == "4"
        assert body == b""

        status, _, _ = _http_get(
            host,
            port,
            "/data/tiles/ogprod.pmtiles",
            headers={"Range": "bytes=99-120"},
        )
        assert status == 416


def test_cli_serve_invokes_serve_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _fake_serve_local(**kwargs: Any) -> None:
        captured.update(kwargs)
        if kwargs.get("on_ready"):
            kwargs["on_ready"]("http://127.0.0.1:9123")

    monkeypatch.setattr(serve, "serve_local", _fake_serve_local)

    site_dir = tmp_path / "site"
    _seed_site_dir(site_dir)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "serve",
            "--data-dir",
            str(tmp_path / "data"),
            "--port",
            "9123",
            "--site-dir",
            str(site_dir),
            "--quiet",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:9123" in result.output
    assert captured["port"] == 9123
    assert captured["quiet"] is True
    assert captured["site_dir"] == site_dir
