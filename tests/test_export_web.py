"""Tests for Layer-2 web visualization exporter (ogprod.export_web and CLI)."""

from __future__ import annotations

import json
import math
import stat
from datetime import date
from pathlib import Path

import duckdb
import geopandas as gpd
import pandas as pd
import pyarrow.parquet as pq
import pytest
import shapely
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from ogprod import export_web, schema, store
from ogprod.cli import APP_NAME, cli
from ogprod.sources import base
from ogprod.store import write_geo, write_production


def _seed_multi_source_store(root: Path) -> None:
    br_table = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["7-BUZ-1-RJS", "7-BUZ-1-RJS"]),
        entity_name=pd.Series(["7-BUZ-1-RJS", "7-BUZ-1-RJS"]),
        period=pd.Series([date(2025, 12, 1), date(2026, 1, 1)]),
        field_id=pd.Series(["BUZIOS", "BUZIOS"]),
        field_name=pd.Series(["BÚZIOS", "BÚZIOS"]),
        facility_id=pd.Series(["FPSO ALMIRANTE BARROSO", "FPSO ALMIRANTE BARROSO"]),
        facility_name=pd.Series(["FPSO Almirante Barroso", "FPSO Almirante Barroso"]),
        basin=pd.Series(["Santos", "Santos"]),
        region=pd.Series(["Rio de Janeiro", "Rio de Janeiro"]),
        environment=pd.Series(["offshore", "offshore"]),
        rates={
            "oil_prod": pd.Series([90_000.0, 120_000.0]),
            "gas_prod": pd.Series([3_000.0, 3_600.0]),
            "water_inj": pd.Series([50_000.0, 55_000.0]),
        },
    )
    write_production(br_table, root=root)

    no_table = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["26376286"]),
        entity_name=pd.Series(["JOHAN SVERDRUP"]),
        period=pd.Series([date(2026, 1, 1)]),
        field_id=pd.Series(["26376286"]),
        field_name=pd.Series(["JOHAN SVERDRUP"]),
        environment=pd.Series(["offshore"]),
        rates={"oil_prod": pd.Series([700_000.0]), "gas_prod": pd.Series([10_000.0])},
    )
    write_production(no_table, root=root)

    fields = gpd.GeoDataFrame(
        {
            "source": ["brazil", "norway", "norway"],
            "field_id": ["BUZIOS", "26376286", "NULL_GEOM_FIELD"],
            "field_name": ["BÚZIOS", "JOHAN SVERDRUP", "RELINQUISHED FIELD"],
            "basin": ["Santos", "North Sea", "North Sea"],
            "operator": ["PETROBRAS", "Equinor", "Equinor"],
            "environment": ["offshore", "offshore", "offshore"],
        },
        geometry=[
            shapely.box(-42.7, -24.7, -42.4, -24.5),
            shapely.box(2.4, 58.7, 2.7, 58.9),
            None,
        ],
        crs="EPSG:4326",
    )
    write_geo(fields, schema.GeoKind.FIELDS, root=root)

    facilities = gpd.GeoDataFrame(
        {
            "source": ["brazil"],
            "facility_id": ["FPSO ALMIRANTE BARROSO"],
            "facility_name": ["FPSO Almirante Barroso"],
            "facility_type": ["FPSO"],
            "fields": ["BÚZIOS"],
            "basin": ["Santos"],
            "operator": ["PETROBRAS"],
            "oil_capacity_bpd": [150_000.0],
            "gas_capacity_e3m3d": [6_000.0],
        },
        geometry=[shapely.Point(-42.55, -24.6)],
        crs="EPSG:4326",
    )
    write_geo(facilities, schema.GeoKind.FACILITIES, root=root)

    wells = gpd.GeoDataFrame(
        {
            "source": ["brazil"],
            "well_id": ["7-BUZ-1-RJS"],
            "well_name": ["7-BUZ-1-RJS"],
            "field_id": ["BUZIOS"],
            "field_name": ["BÚZIOS"],
            "basin": ["Santos"],
            "environment": ["offshore"],
            "status": ["Produzindo"],
        },
        geometry=[shapely.Point(-42.52, -24.58)],
        crs="EPSG:4326",
    )
    write_geo(wells, schema.GeoKind.WELLS, root=root)


def test_export_web_generates_meta_rollups_fpso_utilization_and_search(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"
    _seed_multi_source_store(data_dir)

    summary = export_web.export_web(
        data_dir=data_dir,
        out_dir=out_dir,
        mirror_repo="mralbu/ogprod",
        revision="v2",
        skip_tiles=True,
    )
    assert summary.sources == ("brazil", "norway")
    assert summary.has_tiles is False
    assert summary.search_entries == 5

    meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["schema_version"] == 2
    assert meta["mirror"]["base_url"] == "https://huggingface.co/datasets/mralbu/ogprod/resolve/v2"
    by_src = {s["id"]: s for s in meta["sources"]}
    assert by_src["brazil"]["years"] == [2025, 2026]
    assert len(by_src["brazil"]["known_gaps"]) == 1
    assert by_src["brazil"]["known_gaps"][0]["start"] == "2003-07-01"
    assert by_src["brazil"]["known_gaps"][0]["resolved_in_country_rollup"] is True
    assert by_src["norway"]["latest_oil_bpd"] == 700_000.0
    assert by_src["norway"]["licence_url"] == "https://data.norge.no/nlod/en/2.0"
    assert "NLOD 2.0" in by_src["norway"]["licence"]
    assert "8.777/2016" in by_src["brazil"]["licence"]
    assert by_src["brazil"]["licence_url"].startswith("https://")
    assert by_src["brazil"]["bbox"] is not None

    for name in ("country_monthly", "basin_monthly", "field_monthly", "facility_monthly"):
        pf = out_dir / "rollups" / f"{name}.parquet"
        assert pf.exists()
        assert pq.read_metadata(pf).num_rows > 0

    fac_summary = json.loads((out_dir / "rollups" / "facilities_summary.json").read_text("utf-8"))
    assert len(fac_summary) == 1
    assert math.isclose(fac_summary[0]["oil_utilization"], 0.8, rel_tol=1e-4)
    assert math.isclose(fac_summary[0]["gas_utilization"], 0.6, rel_tol=1e-4)

    fac_monthly = json.loads(
        (out_dir / "rollups" / "facility_monthly" / "brazil.json").read_text("utf-8")
    )
    series = fac_monthly["FPSO ALMIRANTE BARROSO"]
    assert len(series) == 2
    assert math.isclose(series[0]["oil_util"], 0.6, rel_tol=1e-4)
    assert math.isclose(series[1]["oil_util"], 0.8, rel_tol=1e-4)

    search = json.loads((out_dir / "search" / "index.json").read_text("utf-8"))
    well_entry = next(item for item in search if item["t"] == "well")
    assert well_entry["id"] == "7-BUZ-1-RJS"
    assert well_entry["fy"] == 2025
    assert well_entry["ly"] == 2026


def test_export_web_invokes_tippecanoe_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"
    _seed_multi_source_store(data_dir)

    capture_path = tmp_path / "tippecanoe_capture.json"
    fake_bin_dir = tmp_path / "bin"
    fake_bin_dir.mkdir()
    fake_tippecanoe = fake_bin_dir / "tippecanoe"
    fake_tippecanoe.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "layers = {}\n"
        "for idx, arg in enumerate(args):\n"
        "    if arg == '-L':\n"
        "        name, file_path = args[idx + 1].split(':', 1)\n"
        "        lines = Path(file_path).read_text(encoding='utf-8').splitlines()\n"
        "        layers[name] = [json.loads(line) for line in lines]\n"
        f"Path({str(capture_path)!r}).write_text(\n"
        "    json.dumps({'args': args, 'layers': layers}), encoding='utf-8'\n"
        ")\n"
        "out = Path(args[args.index('-o') + 1])\n"
        "out.write_bytes(b'PMTiles\\x03fake')\n",
        encoding="utf-8",
    )
    fake_tippecanoe.chmod(fake_tippecanoe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake_bin_dir}:{Path('/usr/bin')}")

    res = CliRunner().invoke(
        cli,
        ["export-web", "--data-dir", str(data_dir), "--out-dir", str(out_dir)],
        prog_name=APP_NAME,
    )
    assert res.exit_code == 0, res.output
    assert "tiles=yes" in res.output
    pmtiles = out_dir / "tiles" / "ogprod.pmtiles"
    assert pmtiles.exists()
    assert pmtiles.read_bytes().startswith(b"PMTiles")

    captured = json.loads(capture_path.read_text(encoding="utf-8"))
    assert "--drop-rate=1" in captured["args"]
    assert "--drop-densest-as-needed" in captured["args"]
    assert "--minimum-zoom=0" in captured["args"]
    assert "--maximum-zoom=12" in captured["args"]

    layers = captured["layers"]
    assert "tippecanoe" not in layers["fields"][0]
    assert layers["field_centroids"][0]["tippecanoe"] == {"minzoom": 6}
    assert layers["facilities"][0]["tippecanoe"] == {"minzoom": 7}
    assert layers["wells"][0]["tippecanoe"] == {"minzoom": 8}


def test_source_bbox_prefers_fields_over_overseas_facilities() -> None:
    fields = gpd.GeoDataFrame(
        {"source": ["norway"], "field_id": ["1"], "field_name": ["TROLL"]},
        geometry=[shapely.box(2.0, 58.0, 4.0, 62.0)],
        crs="EPSG:4326",
    )
    facilities = gpd.GeoDataFrame(
        {"source": ["norway"], "facility_id": ["416247"], "facility_name": ["COL DE LARRAU"]},
        geometry=[shapely.Point(0.93, 43.02)],
        crs="EPSG:4326",
    )
    wells = schema.empty_geo(schema.GeoKind.WELLS)
    bbox = export_web._source_bbox("norway", (fields, facilities, wells))
    assert bbox == [2.0, 58.0, 4.0, 62.0]

    empty_fields = schema.empty_geo(schema.GeoKind.FIELDS)
    fallback = export_web._source_bbox("norway", (empty_fields, facilities, wells))
    assert fallback == [0.93, 43.02, 0.93, 43.02]


@given(
    lon=st.floats(min_value=-179.0, max_value=179.0, allow_nan=False, allow_infinity=False),
    lat=st.floats(min_value=-89.0, max_value=89.0, allow_nan=False, allow_infinity=False),
    span=st.floats(min_value=0.01, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_tile_features_build_geojson_dicts_matching_to_geojson(
    lon: float, lat: float, span: float
) -> None:
    poly = shapely.box(lon, lat, lon + span, lat + span)
    pt = shapely.Point(lon, lat)

    fields = gpd.GeoDataFrame(
        {"source": ["brazil"], "field_id": ["F1"], "field_name": ["Field 1"]},
        geometry=[poly],
        crs="EPSG:4326",
    )
    facs = gpd.GeoDataFrame(
        {"source": ["brazil"], "facility_id": ["P1"], "facility_name": ["FPSO 1"]},
        geometry=[pt],
        crs="EPSG:4326",
    )
    wells = gpd.GeoDataFrame(
        {"source": ["brazil"], "well_id": ["W1"], "well_name": ["Well 1"]},
        geometry=[pt],
        crs="EPSG:4326",
    )

    poly_feats, centroid_feats = export_web._field_tile_features(fields, {})
    fac_feats = export_web._facility_tile_features(facs, {})
    well_feats = export_web._well_tile_features(wells, {})

    for feat, expected in (
        (poly_feats[0], poly),
        (centroid_feats[0], poly.representative_point()),
        (fac_feats[0], pt),
        (well_feats[0], pt),
    ):
        assert isinstance(feat["geometry"], dict)
        serialized = json.loads(json.dumps(feat["geometry"]))
        assert serialized == json.loads(shapely.to_geojson(expected))


def test_export_web_backfills_brazil_country_gas_and_masks_basin_gap(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"

    br_periods = [date(2003, 6, 1), date(2004, 2, 1), date(2005, 6, 1), date(2005, 7, 1)]
    br_table = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["7-MRL-1-RJS"] * 4),
        entity_name=pd.Series(["7-MRL-1-RJS"] * 4),
        period=pd.Series(br_periods),
        field_id=pd.Series(["MARLIM"] * 4),
        field_name=pd.Series(["MARLIM"] * 4),
        facility_id=pd.Series(["P-35"] * 4),
        facility_name=pd.Series(["P-35"] * 4),
        basin=pd.Series(["Campos"] * 4),
        region=pd.Series(["Rio de Janeiro"] * 4),
        environment=pd.Series(["offshore"] * 4),
        rates={
            "oil_prod": pd.Series([100_000.0, 105_000.0, 110_000.0, 115_000.0]),
            "gas_prod": pd.Series([40_000.0, 1_500.0, 2_000.0, 48_000.0]),
        },
    )
    write_production(br_table, root=data_dir)

    no_table = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["43778"]),
        entity_name=pd.Series(["TROLL"]),
        period=pd.Series([date(2004, 2, 1)]),
        field_id=pd.Series(["43778"]),
        field_name=pd.Series(["TROLL"]),
        basin=pd.Series(["North Sea"]),
        environment=pd.Series(["offshore"]),
        rates={"oil_prod": pd.Series([200_000.0]), "gas_prod": pd.Series([80_000.0])},
    )
    write_production(no_table, root=data_dir)

    export_web.export_web(data_dir=data_dir, out_dir=out_dir, skip_tiles=True)

    # Country rollup: Brazil gap months use official ANP ppgn-el rates; no phantom months added.
    country_json = json.loads((out_dir / "rollups" / "country_monthly.json").read_text("utf-8"))
    br_country = {pt["p"]: pt for pt in country_json["brazil"]}
    assert sorted(br_country) == ["2003-06-01", "2004-02-01", "2005-06-01", "2005-07-01"]
    assert br_country["2003-06-01"]["gas_prod"] == 40_000.0
    assert math.isclose(br_country["2004-02-01"]["gas_prod"], 1_319_177.220 / 29, abs_tol=0.02)
    assert math.isclose(br_country["2005-06-01"]["gas_prod"], 1_501_361.000 / 30, abs_tol=0.02)
    assert br_country["2005-07-01"]["gas_prod"] == 48_000.0
    assert br_country["2004-02-01"]["oil_prod"] == 105_000.0
    assert country_json["norway"][0]["gas_prod"] == 80_000.0

    country_pq = pq.read_table(out_dir / "rollups" / "country_monthly.parquet").to_pandas()
    br_2004_pq = country_pq.loc[
        (country_pq["source"] == "brazil")
        & (pd.to_datetime(country_pq["period"]).dt.date == date(2004, 2, 1)),
        "gas_prod",
    ].iloc[0]
    assert math.isclose(float(br_2004_pq), 1_319_177.220 / 29, rel_tol=1e-6)

    # Basin rollup: Brazil gap months have gas_prod masked to NULL; oil & Norway untouched.
    basin_json = json.loads((out_dir / "rollups" / "basin_monthly.json").read_text("utf-8"))
    campos = {pt["p"]: pt for pt in basin_json["brazil"]["Campos"]}
    assert campos["2003-06-01"]["gas_prod"] == 40_000.0
    assert "gas_prod" not in campos["2004-02-01"]
    assert campos["2004-02-01"]["oil_prod"] == 105_000.0
    assert "gas_prod" not in campos["2005-06-01"]
    assert campos["2005-07-01"]["gas_prod"] == 48_000.0
    assert basin_json["norway"]["North Sea"][0]["gas_prod"] == 80_000.0

    basin_pq = pq.read_table(out_dir / "rollups" / "basin_monthly.parquet").to_pandas()
    campos_2004 = basin_pq.loc[
        (basin_pq["source"] == "brazil")
        & (pd.to_datetime(basin_pq["period"]).dt.date == date(2004, 2, 1)),
        "gas_prod",
    ].iloc[0]
    assert pd.isna(campos_2004)

    # Field, facility, and Layer-1 well rows preserve reported gas values untouched.
    field_json = json.loads(
        (out_dir / "rollups" / "field_monthly" / "brazil.json").read_text("utf-8")
    )
    marlim = {pt["p"]: pt for pt in field_json["MARLIM"]}
    assert marlim["2004-02-01"]["gas_prod"] == 1_500.0

    layer1_2004 = pq.read_table(
        data_dir / "store" / "production" / "source=brazil" / "year=2004" / "data.parquet"
    ).to_pandas()
    assert float(layer1_2004["gas_prod"].iloc[0]) == 1_500.0


@given(
    minzoom=st.integers(min_value=0, max_value=14),
    count=st.integers(min_value=1, max_value=5),
)
def test_write_geojsonl_layer_attaches_tippecanoe_minzoom(
    tmp_path_factory: pytest.TempPathFactory, minzoom: int, count: int
) -> None:
    dest = tmp_path_factory.mktemp("geojsonl") / "layer.geojsonl"
    feats = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [float(i), 0.0]},
            "properties": {"id": i},
        }
        for i in range(count)
    ]
    written = export_web._write_geojsonl_layer(feats, dest, minzoom=minzoom)
    assert written == count

    rows = [json.loads(line) for line in dest.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == count
    for feat, row in zip(feats, rows, strict=True):
        assert "tippecanoe" not in feat
        assert row["geometry"] == feat["geometry"]
        assert row["properties"] == feat["properties"]
        if minzoom > 0:
            assert row["tippecanoe"] == {"minzoom": minzoom}
        else:
            assert "tippecanoe" not in row


def test_export_web_basin_rollup_falls_back_to_field_basin_and_region(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"

    # Mexico production carries no basin/region; geo/fields supplies basin.
    mx_prod = base.build_production_table(
        source="mexico",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["MALOOB", "DEPLETED"]),
        entity_name=pd.Series(["Maloob", "Depleted"]),
        period=pd.Series([date(2026, 1, 1), date(2026, 1, 1)]),
        field_id=pd.Series(["MALOOB", "DEPLETED"]),
        field_name=pd.Series(["Maloob", "Depleted"]),
        rates={"oil_prod": pd.Series([250_000.0, 500.0])},
    )
    write_production(mx_prod, root=data_dir)

    # Norway production carries no basin/region; geo/fields supplies region only (basin is NA).
    no_prod = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["26376286"]),
        entity_name=pd.Series(["JOHAN SVERDRUP"]),
        period=pd.Series([date(2026, 1, 1)]),
        field_id=pd.Series(["26376286"]),
        field_name=pd.Series(["JOHAN SVERDRUP"]),
        rates={"oil_prod": pd.Series([700_000.0])},
    )
    write_production(no_prod, root=data_dir)

    fields = gpd.GeoDataFrame(
        {
            "source": ["mexico", "norway"],
            "field_id": ["MALOOB", "26376286"],
            "field_name": ["Maloob", "JOHAN SVERDRUP"],
            "basin": ["CUENCAS DEL SURESTE", pd.NA],
            "region": [pd.NA, "North Sea"],
        },
        geometry=[
            shapely.box(-92.3, 19.5, -92.1, 19.7),
            shapely.box(2.4, 58.7, 2.7, 58.9),
        ],
        crs="EPSG:4326",
    )
    write_geo(fields, schema.GeoKind.FIELDS, root=data_dir)

    export_web.export_web(data_dir=data_dir, out_dir=out_dir, skip_tiles=True)

    basin_json = json.loads((out_dir / "rollups" / "basin_monthly.json").read_text("utf-8"))
    assert basin_json["mexico"]["CUENCAS DEL SURESTE"][0]["oil_prod"] == 250_000.0
    assert basin_json["mexico"]["Unassigned"][0]["oil_prod"] == 500.0
    assert basin_json["norway"]["North Sea"][0]["oil_prod"] == 700_000.0

    search = json.loads((out_dir / "search" / "index.json").read_text("utf-8"))
    by_id = {(e["s"], e["id"]): e for e in search if e["t"] == "field"}
    assert by_id[("mexico", "MALOOB")]["b"] == "CUENCAS DEL SURESTE"
    assert by_id[("norway", "26376286")]["b"] == "North Sea"

    poly_feats, _ = export_web._field_tile_features(fields, {})
    by_tile_id = {(f["properties"]["source"], f["properties"]["field_id"]): f for f in poly_feats}
    assert by_tile_id[("mexico", "MALOOB")]["properties"]["basin"] == "CUENCAS DEL SURESTE"
    assert by_tile_id[("norway", "26376286")]["properties"]["region"] == "North Sea"
    assert "basin" not in by_tile_id[("norway", "26376286")]["properties"]


def test_export_web_fields_summary_and_tiles_fallback_to_production_region(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"

    # UK offshore production carries region (FIELDAREA) & operator; geo/fields has region=NA.
    uk_prod = base.build_production_table(
        source="uk",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["CLAIR-PHASE 1", "ARGYLL"]),
        entity_name=pd.Series(["CLAIR-PHASE 1", "ARGYLL"]),
        period=pd.Series([date(2026, 8, 1), date(2026, 8, 1)]),
        field_id=pd.Series(["CLAIR", "ARGYLL"]),
        field_name=pd.Series(["CLAIR", "ARGYLL"]),
        region=pd.Series(["West of Shetland", "Central North Sea"]),
        environment=pd.Series(["offshore", "offshore"]),
        operator=pd.Series(["BP EXPLORATION", "HAMILTON BROTHERS"]),
        rates={"oil_prod": pd.Series([55_000.0, 1_200.0])},
    )
    write_production(uk_prod, root=data_dir)

    uk_fields = gpd.GeoDataFrame(
        {
            "source": ["uk"],
            "field_id": ["CLAIR"],
            "field_name": ["CLAIR"],
            "basin": [pd.NA],
            "region": [pd.NA],
            "environment": ["offshore"],
            "operator": ["BP EXPLORATION"],
        },
        geometry=[shapely.box(-2.6, 60.6, -2.4, 60.8)],
        crs="EPSG:4326",
    )
    write_geo(uk_fields, schema.GeoKind.FIELDS, root=data_dir)

    export_web.export_web(data_dir=data_dir, out_dir=out_dir, skip_tiles=True)

    summary_rows = json.loads((out_dir / "rollups" / "fields_summary.json").read_text("utf-8"))
    by_fid = {r["field_id"]: r for r in summary_rows}
    assert by_fid["CLAIR"]["region"] == "West of Shetland"
    assert by_fid["CLAIR"]["basin"] is None
    assert by_fid["ARGYLL"]["region"] == "Central North Sea"
    assert by_fid["ARGYLL"]["environment"] == "offshore"
    assert by_fid["ARGYLL"]["operator"] == "Hamilton Brothers"

    search = json.loads((out_dir / "search" / "index.json").read_text("utf-8"))
    by_search = {e["id"]: e for e in search if e["t"] == "field"}
    assert by_search["CLAIR"]["b"] == "West of Shetland"
    assert by_search["ARGYLL"]["b"] == "Central North Sea"

    with duckdb.connect() as con:
        store._register_store_views(con, data_dir)
        stats = export_web._load_entity_stats(con)
    poly_feats, _ = export_web._field_tile_features(uk_fields, stats["fields"])
    assert poly_feats[0]["properties"]["region"] == "West of Shetland"


def test_export_web_writes_llms_txt_with_sizes_gaps_and_site_url(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"
    _seed_multi_source_store(data_dir)

    export_web.export_web(
        data_dir=data_dir,
        out_dir=out_dir,
        mirror_repo="mralbu/ogprod",
        revision="v2",
        skip_tiles=True,
        site_url="https://mralbu.github.io/ogprod",
    )

    llms_path = out_dir / "llms.txt"
    assert llms_path.exists()
    content = llms_path.read_text(encoding="utf-8")

    assert content.startswith("# ogprod")
    assert "https://mralbu.github.io/ogprod/data/meta.json" in content
    assert "https://mralbu.github.io/ogprod/data/rollups/country_monthly.json" in content
    assert "https://mralbu.github.io/ogprod/data/rollups/field_monthly/brazil.json" in content
    assert "https://mralbu.github.io/ogprod/data/rollups/field_monthly/norway.json" in content
    assert "https://mralbu.github.io/ogprod/data/rollups/facility_monthly/brazil.json" in content
    # Norway has no facility rows in the seeded store, so no dead link should be emitted.
    assert "facility_monthly/norway.json" not in content
    assert "https://huggingface.co/datasets/mralbu/ogprod/resolve/v2/manifest.json" in content
    assert "2003-07-01 to 2005-06-01" in content
    # Top oil field in the seeded store is Norway's Johan Sverdrup (26376286).
    assert "https://mralbu.github.io/ogprod/?source=norway&entity=field:norway/26376286" in content
    # File sizes should be embedded next to endpoint links.
    assert " B):" in content or " KB):" in content


def test_export_web_cli_site_url_and_empty_store_llms_txt(tmp_path: Path) -> None:
    data_dir = tmp_path / "empty_data"
    out_dir = tmp_path / "empty_web"

    res = CliRunner().invoke(
        cli,
        [
            "export-web",
            "--data-dir",
            str(data_dir),
            "--out-dir",
            str(out_dir),
            "--skip-tiles",
            "--site-url",
            "https://example.org/ogprod/",
        ],
        prog_name=APP_NAME,
    )
    assert res.exit_code == 0, res.output
    content = (out_dir / "llms.txt").read_text(encoding="utf-8")
    assert "No sources are currently present in this export." in content
    assert "https://example.org/ogprod/data/meta.json" in content


def test_search_index_excludes_non_producing_wells_and_tiles_respect_web_wells(
    tmp_path: Path,
) -> None:
    from ogprod import sources

    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"
    _seed_multi_source_store(data_dir)

    # Add a dry Brazil wellbore (no production), field-level wellbores with web_wells=True
    # (Norway, Colombia, Mexico, Argentina), and a Guyana wellbore (web_wells=False).
    wells = gpd.GeoDataFrame(
        {
            "source": [
                "brazil",
                "brazil",
                "norway",
                "colombia",
                "mexico",
                "argentina",
                "guyana",
            ],
            "well_id": [
                "7-BUZ-1-RJS",
                "1-DRY-EXPL-RJS",
                "NO-WB-1",
                "RUBI0087H",
                "MX-WELL-1",
                "AR-WELL-1",
                "GY-WELL-1",
            ],
            "well_name": [
                "7-BUZ-1-RJS",
                "1-DRY-EXPL-RJS",
                "16/2-6",
                "RUBIALES-87H",
                "CANTARELL-1",
                "LC-1001",
                "LIZA-1",
            ],
            "field_id": [
                "BUZIOS",
                "BUZIOS",
                "26376286",
                "RUBIALES",
                "MALOOB",
                "LOMA_CAMPANA",
                "LIZA",
            ],
            "field_name": [
                "BÚZIOS",
                "BÚZIOS",
                "JOHAN SVERDRUP",
                "RUBIALES",
                "Maloob",
                "Loma Campana",
                "Liza",
            ],
            "basin": [
                "Santos",
                "Santos",
                pd.NA,
                "Llanos Orientales",
                "CUENCAS DEL SURESTE",
                "Neuquina",
                "Guyana-Suriname",
            ],
            "environment": [
                "offshore",
                "offshore",
                "offshore",
                "onshore",
                "onshore",
                "onshore",
                "offshore",
            ],
            "status": [
                "Produzindo",
                "Abandonado",
                "CLOSED",
                "Productor Activo",
                "ACTIVO",
                "Productor",
                "ACTIVE",
            ],
        },
        geometry=[
            shapely.Point(-42.52, -24.58),
            shapely.Point(-42.50, -24.55),
            shapely.Point(2.55, 58.80),
            shapely.Point(-71.48, 3.87),
            shapely.Point(-92.20, 19.60),
            shapely.Point(-68.65, -38.30),
            shapely.Point(-56.90, 8.00),
        ],
        crs="EPSG:4326",
    )
    write_geo(wells, schema.GeoKind.WELLS, root=data_dir)

    export_web.export_web(data_dir=data_dir, out_dir=out_dir, skip_tiles=True)

    search = json.loads((out_dir / "search" / "index.json").read_text("utf-8"))
    well_entries = [e for e in search if e["t"] == "well"]
    indexed_wells = [(e["s"], e["id"]) for e in well_entries]
    # Brazil indexes all wells (producing ranked ahead of non-producing); other sources exclude
    # non-producing wellbores from search/index.json.
    assert indexed_wells == [("brazil", "7-BUZ-1-RJS"), ("brazil", "1-DRY-EXPL-RJS")]
    by_well = {e["id"]: e for e in well_entries}
    assert by_well["7-BUZ-1-RJS"]["fy"] == 2025
    assert "fy" not in by_well["1-DRY-EXPL-RJS"]
    assert "ly" not in by_well["1-DRY-EXPL-RJS"]

    tile_feats = export_web._well_tile_features(wells, {})
    tile_sources = {f["properties"]["source"] for f in tile_feats}
    assert tile_sources == {"brazil", "norway", "colombia", "mexico", "argentina"}
    assert "guyana" not in tile_sources

    # Verify every registered connector carries its own licence and well-policy metadata.
    for name in sources.available():
        conn = sources.get(name)
        assert conn.licence.strip()
        assert conn.licence_url.startswith("https://")
    assert sources.get("argentina").web_wells is True
    assert sources.get("guyana").web_wells is False
    assert sources.get("mexico").web_wells is True
    assert sources.get("brazil").web_wells is True
    assert sources.get("colombia").web_wells is True
    assert sources.get("brazil").search_all_wells is True
    assert sources.get("colombia").search_all_wells is False
    assert sources.get("norway").search_all_wells is False
    assert sources.get("mexico").search_all_wells is False
    assert sources.get("uk").search_all_wells is False


def test_export_web_guards_float32_inf_and_nat(tmp_path: Path) -> None:
    import numpy as np

    assert export_web._round_opt(np.float32("inf")) is None
    assert export_web._round_opt(np.float32("-inf")) is None
    assert export_web._round_opt(np.float32("nan")) is None
    assert export_web._round_opt(np.float32(12.345), 2) == 12.35

    with pytest.raises(ValueError, match="Out of range float"):
        export_web._atomic_write_json(tmp_path / "bad.json", {"x": float("inf")})

    pt = export_web._row_to_monthly_point({"period": pd.NaT, "oil_prod": np.float32("inf")})
    assert pt == {"p": ""}

    summary = export_web._build_fields_summary(
        schema.empty_geo(schema.GeoKind.FIELDS),
        {("brazil", "F1"): {"latest_period": pd.NaT, "latest_oil_bpd": np.float32("inf")}},
    )
    assert summary[0]["latest_period"] is None
    assert summary[0]["latest_oil_bpd"] is None


def test_sync_all_from_mirror_fetches_manifest_once(tmp_path: Path) -> None:
    import httpx2

    from ogprod import mirror

    seed_dir = tmp_path / "seed"
    _seed_multi_source_store(seed_dir)
    store_root = seed_dir / "store"

    br_rel = "production/source=brazil/year=2025/data.parquet"
    no_rel = "production/source=norway/year=2026/data.parquet"
    manifest_payload = {
        "schema_version": 2,
        "generated_at": "2026-02-01T00:00:00Z",
        "sources": {
            "brazil": {
                "production": {
                    "2025": mirror.compute_partition_stats(store_root / br_rel, br_rel),
                },
                "geo": {},
            },
            "norway": {
                "production": {
                    "2026": mirror.compute_partition_stats(store_root / no_rel, no_rel),
                },
                "geo": {},
            },
        },
    }

    manifest_fetches = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal manifest_fetches
        path = str(request.url)
        if path.endswith("/manifest.json"):
            manifest_fetches += 1
            return httpx2.Response(200, json=manifest_payload)
        for rel in (br_rel, no_rel):
            if path.endswith(f"/{rel}"):
                return httpx2.Response(200, content=(store_root / rel).read_bytes())
        return httpx2.Response(404)

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    dest_db = store.Store(tmp_path / "synced")
    synced = export_web.sync_all_from_mirror(dest_db, mirror_repo="mralbu/ogprod", client=client)
    assert synced == ["brazil", "norway"]
    assert manifest_fetches == 1


def test_facilities_summary_preserves_production_only_and_sorts_shut_in_after_active() -> None:
    fac_gdf = gpd.GeoDataFrame(
        {
            "source": ["brazil", "brazil", "brazil"],
            "facility_id": ["ACTIVE_LOW", "SHUT_IN_BIG", "PLANNED_HUGE"],
            "facility_name": ["Active Low", "Shut-In Big", "Planned Huge"],
            "oil_capacity_bpd": [50_000.0, 200_000.0, 300_000.0],
        },
        geometry=[
            shapely.Point(-42.5, -24.5),
            shapely.Point(-42.6, -24.6),
            shapely.Point(-42.7, -24.7),
        ],
        crs="EPSG:4326",
    )
    fac_stats = {
        ("brazil", "ACTIVE_LOW"): {
            "first_year": 2020,
            "last_year": 2026,
            "latest_period": date(2026, 1, 1),
            "latest_oil_bpd": 10_000.0,
            "latest_gas_e3m3d": 100.0,
        },
        ("brazil", "SHUT_IN_BIG"): {
            "first_year": 2018,
            "last_year": 2026,
            "latest_period": date(2026, 1, 1),
            "latest_oil_bpd": 0.0,
            "latest_gas_e3m3d": 0.0,
        },
        ("brazil", "PROD_ONLY_FPSO"): {
            "first_year": 2022,
            "last_year": 2026,
            "latest_period": date(2026, 1, 1),
            "latest_oil_bpd": 80_000.0,
            "latest_gas_e3m3d": 500.0,
            "prod_facility_name": "FPSO Production Only",
            "prod_basin": "Santos",
            "prod_operator": "PETROBRAS",
        },
    }

    summary = export_web._build_facilities_summary(fac_gdf, fac_stats)
    ids = [row["facility_id"] for row in summary]
    assert ids == ["PROD_ONLY_FPSO", "ACTIVE_LOW", "SHUT_IN_BIG", "PLANNED_HUGE"]
    prod_only = summary[0]
    assert prod_only["facility_name"] == "FPSO Production Only"
    assert prod_only["basin"] == "Santos"
    assert prod_only["lon"] is None


@given(
    active_oil=st.floats(min_value=0.1, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    shut_in_cap=st.floats(
        min_value=0.0, max_value=500_000.0, allow_nan=False, allow_infinity=False
    ),
    planned_cap=st.floats(
        min_value=0.0, max_value=500_000.0, allow_nan=False, allow_infinity=False
    ),
)
def test_facility_sort_key_orders_active_before_shut_in_before_planned(
    active_oil: float, shut_in_cap: float, planned_cap: float
) -> None:
    active = {"latest_oil_bpd": active_oil, "oil_capacity_bpd": 0.0}
    shut_in = {"latest_oil_bpd": 0.0, "oil_capacity_bpd": shut_in_cap}
    planned = {"latest_oil_bpd": None, "oil_capacity_bpd": planned_cap}
    assert export_web._facility_sort_key(active) < export_web._facility_sort_key(shut_in)
    assert export_web._facility_sort_key(shut_in) < export_web._facility_sort_key(planned)


def test_export_web_cleans_up_stale_shards_and_pmtiles_on_skip_tiles(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "web"
    _seed_multi_source_store(data_dir)

    stale_field_shard = out_dir / "rollups" / "field_monthly" / "obsolete_source.json"
    stale_fac_shard = out_dir / "rollups" / "facility_monthly" / "obsolete_source.json"
    stale_tiles = out_dir / "tiles" / "ogprod.pmtiles"
    stale_field_shard.parent.mkdir(parents=True, exist_ok=True)
    stale_fac_shard.parent.mkdir(parents=True, exist_ok=True)
    stale_tiles.parent.mkdir(parents=True, exist_ok=True)
    stale_field_shard.write_text("{}", encoding="utf-8")
    stale_fac_shard.write_text("{}", encoding="utf-8")
    stale_tiles.write_bytes(b"stale pmtiles")

    export_web.export_web(data_dir=data_dir, out_dir=out_dir, skip_tiles=True)

    assert not stale_field_shard.exists()
    assert not stale_fac_shard.exists()
    assert not stale_tiles.exists()
    assert (out_dir / "rollups" / "field_monthly" / "brazil.json").exists()


@given(
    rows=st.lists(
        st.tuples(
            st.sampled_from(["brazil", "norway", "uk"]),
            st.integers(min_value=2000, max_value=2026),
            st.integers(min_value=1, max_value=12),
            st.one_of(
                st.none(),
                st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False),
            ),
            st.one_of(
                st.none(),
                st.floats(min_value=0.0, max_value=1e5, allow_nan=False, allow_infinity=False),
            ),
        ),
        min_size=1,
        max_size=30,
    )
)
def test_country_rollup_summary_matches_reference(
    rows: list[tuple[str, int, int, float | None, float | None]],
) -> None:
    # Deduplicate (source, period) and sort by (source, period), matching _COUNTRY_MONTHLY_SQL.
    dedup: dict[tuple[str, date], tuple[float | None, float | None]] = {}
    for src, yr, mo, oil, gas in rows:
        dedup[(src, date(yr, mo, 1))] = (oil, gas)
    ordered = sorted(dedup.items())
    df = pd.DataFrame(
        {
            "source": [k[0] for k, _ in ordered],
            "period": [k[1] for k, _ in ordered],
            "oil_prod": [v[0] for _, v in ordered],
            "gas_prod": [v[1] for _, v in ordered],
        }
    )

    years_by_source, latest_by_source = export_web._country_rollup_summary(df)
    for src, grp in df.groupby("source", sort=True):
        src_str = str(src)
        expected_years = sorted({d.year for d in grp["period"]})
        assert years_by_source[src_str] == expected_years
        expected_latest = (
            export_web._round_opt(grp["oil_prod"].iloc[-1], 1),
            export_web._round_opt(grp["gas_prod"].iloc[-1], 1),
        )
        assert latest_by_source[src_str] == expected_latest


def test_export_web_preserves_field_name_without_geo_and_explicit_zero_rates(
    tmp_path: Path,
) -> None:
    prod = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["99999", "99999"]),
        entity_name=pd.Series(["NO GEO FIELD", "NO GEO FIELD"]),
        period=pd.Series([date(2025, 1, 1), date(2025, 2, 1)]),
        field_id=pd.Series(["99999", "99999"]),
        field_name=pd.Series(["No Geo Field", "No Geo Field"]),
        environment=pd.Series(["offshore", "offshore"]),
        rates={
            "oil_prod": pd.Series([1200.0, 0.0]),
            "gas_prod": pd.Series([0.0, 50.0]),
        },
    )
    write_production(prod, root=tmp_path)
    out_dir = tmp_path / "web"
    export_web.export_web(data_dir=tmp_path, out_dir=out_dir, skip_tiles=True)

    fields_summary = json.loads(
        (out_dir / "rollups" / "fields_summary.json").read_text(encoding="utf-8")
    )
    assert len(fields_summary) == 1
    assert fields_summary[0]["field_id"] == "99999"
    assert fields_summary[0]["field_name"] == "No Geo Field"

    country = json.loads(
        (out_dir / "rollups" / "country_monthly.json").read_text(encoding="utf-8")
    )["norway"]
    assert country[0]["oil_prod"] == 1200.0
    assert country[0]["gas_prod"] == 0.0
    assert country[1]["oil_prod"] == 0.0
    assert country[1]["gas_prod"] == 50.0
    assert "co2_inj" not in country[0]


def test_export_web_nulls_stale_latest_rates_for_retired_entities(tmp_path: Path) -> None:
    prod = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W-RETIRED", "W-ACTIVE"]),
        entity_name=pd.Series(["W-RETIRED", "W-ACTIVE"]),
        period=pd.Series([date(2005, 6, 1), date(2026, 1, 1)]),
        field_id=pd.Series(["GIANT_RETIRED", "CURRENT_FIELD"]),
        field_name=pd.Series(["Giant Retired", "Current Field"]),
        facility_id=pd.Series(["OLD_FPSO", "NEW_FPSO"]),
        facility_name=pd.Series(["Old FPSO", "New FPSO"]),
        basin=pd.Series(["Campos", "Santos"]),
        environment=pd.Series(["offshore", "offshore"]),
        rates={
            "oil_prod": pd.Series([500_000.0, 50_000.0]),
            "gas_prod": pd.Series([10_000.0, 2_000.0]),
        },
    )
    write_production(prod, root=tmp_path)
    out_dir = tmp_path / "web"
    export_web.export_web(data_dir=tmp_path, out_dir=out_dir, skip_tiles=True)

    fields = json.loads((out_dir / "rollups" / "fields_summary.json").read_text(encoding="utf-8"))
    # Active field must rank ahead of a retired giant that stopped producing in 2005.
    assert [f["field_id"] for f in fields] == ["CURRENT_FIELD", "GIANT_RETIRED"]
    assert fields[0]["latest_oil_bpd"] == 50_000.0
    assert fields[1]["latest_oil_bpd"] is None
    assert fields[1]["latest_gas_e3m3d"] is None
    assert fields[1]["last_year"] == 2005
    assert fields[1]["latest_period"] == "2005-06-01"
    assert fields[1]["cum_oil_mmbbl"] > 0.0

    facs = json.loads((out_dir / "rollups" / "facilities_summary.json").read_text(encoding="utf-8"))
    assert [f["facility_id"] for f in facs] == ["NEW_FPSO", "OLD_FPSO"]
    assert facs[0]["latest_oil_bpd"] == 50_000.0
    assert facs[1]["latest_oil_bpd"] is None
    assert facs[1]["oil_utilization"] is None


def test_export_web_monthly_rollups_prefer_geo_display_names(tmp_path: Path) -> None:
    prod = base.build_production_table(
        source="us-gom",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["608054000100"]),
        entity_name=pd.Series(["608054000100"]),
        period=pd.Series([date(2025, 1, 1)]),
        field_id=pd.Series(["AC065"]),
        field_name=pd.Series(["AC065"]),
        facility_id=pd.Series(["1589-1"]),
        facility_name=pd.Series(["RAW FAC"]),
        environment=pd.Series(["offshore"]),
        rates={"oil_prod": pd.Series([12_000.0])},
    )
    write_production(prod, root=tmp_path)
    write_geo(
        gpd.GeoDataFrame(
            {
                "source": ["us-gom"],
                "field_id": ["AC065"],
                "field_name": ["Diana South (AC065)"],
            },
            geometry=[shapely.box(-95.0, 27.0, -94.9, 27.1)],
            crs="EPSG:4326",
        ),
        schema.GeoKind.FIELDS,
        root=tmp_path,
    )
    write_geo(
        gpd.GeoDataFrame(
            {
                "source": ["us-gom"],
                "facility_id": ["1589-1"],
                "facility_name": ["Diana Spar"],
            },
            geometry=[shapely.Point(-94.95, 27.05)],
            crs="EPSG:4326",
        ),
        schema.GeoKind.FACILITIES,
        root=tmp_path,
    )

    out_dir = tmp_path / "web"
    export_web.export_web(data_dir=tmp_path, out_dir=out_dir, skip_tiles=True)

    field_monthly = pq.read_table(out_dir / "rollups" / "field_monthly.parquet").to_pandas()
    assert field_monthly.loc[0, "field_name"] == "Diana South (AC065)"
    fac_monthly = pq.read_table(out_dir / "rollups" / "facility_monthly.parquet").to_pandas()
    assert fac_monthly.loc[0, "facility_name"] == "Diana Spar"
