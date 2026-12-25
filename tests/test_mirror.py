"""Tests for ogprod.mirror (anonymous HTTPS sync, checksums, safety, manifest merge)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import geopandas as gpd
import httpx2
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import shapely
from hypothesis import assume, given
from hypothesis import strategies as st

from ogprod import DEFAULT_MIRROR, MirrorError, Store, mirror, schema
from ogprod.sources import base
from ogprod.store import write_geo, write_production


def _seed_source_store(
    root: Path, source: str = "brazil"
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Build a tiny valid v2 Layer-1 store and return ``(mirror_manifest, url_path -> bytes)``."""
    table = base.build_production_table(
        source=source,
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W1", "W1"]),
        entity_name=pd.Series(["W1", "W1"]),
        period=pd.Series([date(2025, 1, 1), date(2026, 1, 1)]),
        field_id=pd.Series(["TUPI", "TUPI"]),
        field_name=pd.Series(["TUPI", "TUPI"]),
        facility_id=pd.Series(["FPSO A", "FPSO A"]),
        facility_name=pd.Series(["FPSO A", "FPSO A"]),
        basin=pd.Series(["Santos", "Santos"]),
        region=pd.Series(["Rio de Janeiro", "Rio de Janeiro"]),
        environment=pd.Series(["offshore", "offshore"]),
        rates={
            "oil_prod": pd.Series([1000.0, 1200.0]),
            "gas_prod": pd.Series([50.0, 60.0]),
        },
    )
    write_production(table, root=root)
    fac = gpd.GeoDataFrame(
        {
            "source": [source],
            "facility_id": ["FPSO A"],
            "facility_name": ["FPSO A"],
            "oil_capacity_bpd": [180000.0],
        },
        geometry=[shapely.Point(-42.5, -24.5)],
        crs="EPSG:4326",
    )
    write_geo(fac, schema.GeoKind.FACILITIES, root=root)

    store_root = root / "store"
    files: dict[str, bytes] = {}
    prod_entries: dict[str, Any] = {}
    for year in (2025, 2026):
        rel = f"production/source={source}/year={year}/data.parquet"
        path = store_root / rel
        files[rel] = path.read_bytes()
        prod_entries[str(year)] = mirror.compute_partition_stats(path, rel)

    fac_rel = f"geo/facilities/{source}.parquet"
    fac_path = store_root / fac_rel
    files[fac_rel] = fac_path.read_bytes()
    geo_entries = {"facilities": mirror.compute_geo_stats(fac_path, fac_rel)}

    manifest = mirror.merge_mirror_manifest(
        None,
        {
            source: {
                "country": "Brazil",
                "country_code": "BR",
                "publisher": "ANP",
                "docs_url": "https://example.com",
                "entity_type": "well",
                "production": prod_entries,
                "geo": geo_entries,
            }
        },
    )
    return manifest, files


def _mock_mirror_client(
    manifest: dict[str, Any],
    files: dict[str, bytes],
    *,
    counter: list[str] | None = None,
    override_bytes: dict[str, bytes] | None = None,
) -> httpx2.Client:
    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if counter is not None:
            counter.append(url)
        if url.endswith("/manifest.json"):
            return httpx2.Response(200, json=manifest)
        for rel, payload in files.items():
            if url.endswith(f"/{rel}"):
                data = (override_bytes or {}).get(rel, payload)
                return httpx2.Response(200, content=data)
        return httpx2.Response(404)

    return httpx2.Client(transport=httpx2.MockTransport(handler))


@given(
    years=st.lists(st.integers(min_value=1900, max_value=2100), min_size=1, max_size=20),
)
def test_normalize_years_sorted_unique_and_idempotent(years: list[int]) -> None:
    norm = mirror.normalize_years(years)
    assert norm is not None
    assert norm == sorted(set(years))
    assert mirror.normalize_years(norm) == norm


@given(
    bad_path=st.one_of(
        st.just(""),
        st.just("/etc/passwd"),
        st.just("production/../secret.parquet"),
        st.just("geo/fields/../../escape.parquet"),
        st.just("geo\\fields\\brazil.parquet"),
        st.just("other/source=brazil/data.parquet"),
        st.text(min_size=1, max_size=20).map(lambda s: f"../{s}"),
    )
)
def test_validate_rel_path_rejects_unsafe_paths(bad_path: str) -> None:
    with pytest.raises(MirrorError):
        mirror.validate_rel_path(bad_path)


def test_mirror_resolution_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OGPROD_MIRROR", raising=False)
    assert mirror.resolve_mirror() == DEFAULT_MIRROR
    monkeypatch.setenv("OGPROD_MIRROR", "custom/repo")
    assert mirror.resolve_mirror() == "custom/repo"
    assert mirror.resolve_mirror("explicit/repo") == "explicit/repo"
    assert mirror.mirror_base_url("explicit/repo", revision="v2.0") == (
        "https://huggingface.co/datasets/explicit/repo/resolve/v2.0"
    )
    assert mirror.mirror_base_url("https://cdn.example.com/ogprod/") == (
        "https://cdn.example.com/ogprod"
    )


def test_store_ingest_defaults_to_mirror_and_skips_unchanged(tmp_path: Path) -> None:
    seed_root = tmp_path / "seed"
    manifest, files = _seed_source_store(seed_root, "brazil")

    requests: list[str] = []
    client = _mock_mirror_client(manifest, files, counter=requests)
    db = Store(tmp_path / "dest")

    summary = db.ingest("brazil", client=client)
    assert summary.files_ingested == 3
    assert summary.files_skipped == 0
    assert summary.production_rows == 2
    assert summary.geo_counts == {"facilities": 1}
    assert len(db.production(source="brazil")) == 2
    assert len(db.facilities(source="brazil")) == 1

    local_manifest = json.loads((db.root / "store" / "manifest.json").read_text(encoding="utf-8"))
    assert local_manifest["sources"]["brazil"]["mirror"] == DEFAULT_MIRROR
    assert local_manifest["sources"]["brazil"]["revision"] == "main"

    requests.clear()
    summary2 = db.ingest("brazil", client=client)
    assert summary2.files_ingested == 0
    assert summary2.files_skipped == 3
    assert len(requests) == 1
    assert requests[0].endswith("/manifest.json")

    summary3 = db.ingest("brazil", refresh=True, client=client)
    assert summary3.files_ingested == 3
    assert summary3.files_skipped == 0


def test_mirror_sync_year_filtering_and_no_geo(tmp_path: Path) -> None:
    manifest, files = _seed_source_store(tmp_path / "seed", "brazil")
    client = _mock_mirror_client(manifest, files)
    db = Store(tmp_path / "dest")

    summary = db.ingest("brazil", year=[2026], geo_layers=False, client=client)
    assert summary.files_ingested == 1
    assert summary.production_rows == 1
    assert summary.geo_counts == {}
    assert len(db.production(source="brazil")) == 1
    assert len(db.facilities(source="brazil")) == 0

    with pytest.raises(MirrorError, match="1999"):
        db.ingest("brazil", year=1999, client=client)


def test_mirror_rejects_checksum_mismatch_and_cleans_tmp(tmp_path: Path) -> None:
    manifest, files = _seed_source_store(tmp_path / "seed", "brazil")
    bad_rel = "production/source=brazil/year=2026/data.parquet"
    corrupted = b"X" * len(files[bad_rel])
    client = _mock_mirror_client(manifest, files, override_bytes={bad_rel: corrupted})

    db = Store(tmp_path / "dest")
    with pytest.raises(MirrorError, match="sha256 mismatch"):
        db.ingest("brazil", year=2026, geo_layers=False, client=client)

    dest = db.root / "store" / bad_rel
    assert not dest.exists()
    assert not dest.with_name(f"{dest.name}.tmp").exists()


def test_mirror_rejects_unsupported_schema_version_and_publisher_options(tmp_path: Path) -> None:
    v1_manifest = {"schema_version": 1, "sources": {}}
    client = _mock_mirror_client(v1_manifest, {})
    db = Store(tmp_path / "dest")

    with pytest.raises(MirrorError, match="schema_version=1"):
        db.ingest("brazil", client=client)

    with pytest.raises(ValueError, match="origin='publisher'"):
        db.ingest("brazil", keep_raw=True, client=client)

    with pytest.raises(ValueError, match="origin='publisher'"):
        db.ingest("brazil", recent=True, client=client)


def test_parquet_writer_uses_128k_row_group_size(tmp_path: Path) -> None:
    n = 130_000
    table = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series([f"W{i}" for i in range(n)]),
        entity_name=pd.Series([f"W{i}" for i in range(n)]),
        period=pd.Series([date(2026, 1, 1)] * n),
        rates={"oil_prod": pd.Series([10.0] * n)},
    )
    parts = write_production(table, root=tmp_path)
    meta = pq.read_metadata(parts[0])
    assert meta.num_row_groups == 2
    assert meta.row_group(0).num_rows == 128_000
    assert meta.row_group(1).num_rows == 2_000


def test_sanity_gate_catches_zero_hydrocarbon_months_and_env_lag_without_baseline(
    tmp_path: Path,
) -> None:
    table = base.build_production_table(
        source="brazil",
        entity_type=schema.EntityType.WELL,
        entity_id=pd.Series(["W1", "W1", "W2", "W2", "W3", "W4", "W4", "W5"]),
        entity_name=pd.Series(["W1", "W1", "W2", "W2", "W3", "W4", "W4", "W5"]),
        period=pd.Series(
            [
                date(2018, 1, 1),
                date(2018, 7, 1),
                date(2025, 1, 1),
                date(2025, 9, 1),
                date(2025, 12, 1),
                date(1954, 1, 1),
                date(1954, 12, 1),
                date(1954, 12, 1),
            ]
        ),
        environment=pd.Series(
            [
                "onshore",
                "onshore",
                "onshore",
                "onshore",
                "offshore",
                "onshore",
                "onshore",
                "offshore",
            ]
        ),
        rates={
            "oil_prod": pd.Series([0.0, 100.0, 80.0, 80.0, 3000.0, 50.0, 55.0, 10.0]),
            "gas_prod": pd.Series([0.0, 10.0, 5.0, 5.0, 100.0, 1.0, 1.2, 0.5]),
        },
    )
    write_production(table, root=tmp_path)
    prod = {}
    for yr in (1954, 2018, 2025):
        rel = f"production/source=brazil/year={yr}/data.parquet"
        prod[str(yr)] = mirror.compute_partition_stats(tmp_path / "store" / rel, rel)

    issues = mirror.check_sanity_gate({"brazil": {"production": prod, "geo": {}}}, None)
    assert any("brazil/2018 (onshore)" in msg and "zero oil and gas" in msg for msg in issues)
    assert any("brazil/2025 (onshore)" in msg and "ends 3 month(s) before" in msg for msg in issues)
    assert not any("brazil/1954" in msg for msg in issues)


def test_sanity_gate_catches_per_environment_drop_masked_by_large_offshore() -> None:
    old = {
        "schema_version": 2,
        "sources": {
            "brazil": {
                "production": {
                    "2025": {
                        "path": "production/source=brazil/year=2025/data.parquet",
                        "sha256": "old",
                        "bytes": 1000,
                        "rows": 100_000,
                        "months": 12,
                        "sum_rates": {"oil_prod": 40_000_000.0, "gas_prod": 2_000_000.0},
                        "by_environment": {
                            "offshore": {
                                "rows": 15_000,
                                "months": 12,
                                "oil_prod": 39_000_000.0,
                                "gas_prod": 1_800_000.0,
                            },
                            "onshore": {
                                "rows": 85_000,
                                "months": 12,
                                "oil_prod": 1_000_000.0,
                                "gas_prod": 200_000.0,
                            },
                        },
                    }
                },
                "geo": {},
            }
        },
    }
    new_local = {
        "brazil": {
            "production": {
                "2025": {
                    "path": "production/source=brazil/year=2025/data.parquet",
                    "sha256": "new",
                    "bytes": 950,
                    "rows": 90_000,
                    "months": 12,
                    "sum_rates": {"oil_prod": 39_700_000.0, "gas_prod": 1_940_000.0},
                    "by_environment": {
                        "offshore": {
                            "rows": 15_000,
                            "months": 12,
                            "oil_prod": 39_000_000.0,
                            "gas_prod": 1_800_000.0,
                        },
                        "onshore": {
                            "rows": 75_000,
                            "months": 10,
                            "oil_prod": 700_000.0,
                            "gas_prod": 140_000.0,
                        },
                    },
                }
            },
            "geo": {},
        }
    }
    issues = mirror.check_sanity_gate(new_local, old)
    assert any("brazil/2025 (onshore) oil_prod" in msg for msg in issues)


def test_merge_mirror_manifest_preserves_updated_at_for_unchanged_entries() -> None:
    remote = {
        "schema_version": 2,
        "updated_at": "2026-01-01T00:00:00Z",
        "sources": {
            "brazil": {
                "updated_at": "2026-01-01T00:00:00Z",
                "production": {
                    "2018": {
                        "path": "production/source=brazil/year=2018/data.parquet",
                        "sha256": "same-hash",
                        "bytes": 500,
                        "rows": 10,
                        "updated_at": "2026-01-01T00:00:00Z",
                    }
                },
                "geo": {},
            }
        },
    }
    local_unchanged = {
        "brazil": {
            "updated_at": "2026-11-23T12:00:00Z",
            "production": {
                "2018": {
                    "path": "production/source=brazil/year=2018/data.parquet",
                    "sha256": "same-hash",
                    "bytes": 500,
                    "rows": 10,
                    "updated_at": "2026-11-23T12:00:00Z",
                }
            },
            "geo": {},
        }
    }
    merged = mirror.merge_mirror_manifest(
        remote, local_unchanged, updated_at="2026-11-23T12:00:00Z"
    )
    assert merged["sources"]["brazil"]["production"]["2018"]["updated_at"] == "2026-01-01T00:00:00Z"
    assert merged["sources"]["brazil"]["updated_at"] == "2026-01-01T00:00:00Z"

    local_unchanged["brazil"]["production"]["2018"]["sha256"] = "new-hash"
    merged2 = mirror.merge_mirror_manifest(
        remote, local_unchanged, updated_at="2026-11-23T12:00:00Z"
    )
    assert (
        merged2["sources"]["brazil"]["production"]["2018"]["updated_at"] == "2026-11-23T12:00:00Z"
    )
    assert merged2["sources"]["brazil"]["updated_at"] == "2026-11-23T12:00:00Z"


def test_mirror_rejects_cross_source_overwrite_and_oversized_stream(tmp_path: Path) -> None:
    for bad in ("production", "geo", "production/./source=brazil/year=2025/data.parquet"):
        with pytest.raises(mirror.MirrorError):
            mirror.validate_rel_path(bad)
    with pytest.raises(mirror.MirrorError):
        mirror.validate_rel_path("manifest.json", allow_manifest=False)

    malicious_manifest = {
        "schema_version": 2,
        "sources": {
            "brazil": {
                "production": {
                    "2025": {
                        "path": "production/source=norway/year=2025/data.parquet",
                        "bytes": 4,
                        "sha256": "0" * 64,
                    }
                },
                "geo": {},
            }
        },
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url).endswith("/manifest.json"):
            return httpx2.Response(200, json=malicious_manifest)
        return httpx2.Response(200, content=b"1234567890")

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    with pytest.raises(mirror.MirrorError, match="does not match source"):
        mirror.sync_source("brazil", tmp_path / "store", mirror="https://m.test", client=client)

    with pytest.raises(mirror.MirrorError, match="byte size exceeded"):
        mirror.download_verified(
            client,
            "https://m.test/production/source=brazil/year=2025/data.parquet",
            tmp_path / "out.parquet",
            expected_bytes=4,
            expected_sha256="0" * 64,
        )


def test_mirror_hardening_url_year_scope_malformed_and_null_env(tmp_path: Path) -> None:
    for bad_repo in ("owner/repo?x=1", "owner/repo#frag", "owner /repo"):
        with pytest.raises(mirror.MirrorError, match="invalid mirror repository"):
            mirror.mirror_base_url(bad_repo)
    for bad_rev in ("main?x=1", "main#frag", "v1/../main"):
        with pytest.raises(mirror.MirrorError, match="invalid mirror revision"):
            mirror.mirror_base_url("mralbu/ogprod", revision=bad_rev)

    # Mismatched year inside same source must be rejected.
    wrong_year_manifest = {
        "schema_version": 2,
        "sources": {
            "brazil": {
                "production": {
                    "2025": {
                        "path": "production/source=brazil/year=2024/data.parquet",
                        "bytes": 4,
                        "sha256": "0" * 64,
                    }
                },
                "geo": {},
            }
        },
    }
    client = httpx2.Client(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=wrong_year_manifest))
    )
    with pytest.raises(mirror.MirrorError, match="year 2025"):
        mirror.sync_source("brazil", tmp_path / "store", mirror="https://m.test", client=client)

    # Malformed year key or missing fields must raise MirrorError (not raw ValueError/KeyError).
    bad_year_manifest = {
        "schema_version": 2,
        "sources": {"brazil": {"production": {"not-a-year": {}}, "geo": {}}},
    }
    bad_client = httpx2.Client(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=bad_year_manifest))
    )
    with pytest.raises(mirror.MirrorError, match="invalid production year"):
        mirror.sync_source("brazil", tmp_path / "store", mirror="https://m.test", client=bad_client)

    missing_fields_manifest = {
        "schema_version": 2,
        "sources": {"brazil": {"production": {"2025": {"path": "x"}}, "geo": {}}},
    }
    missing_client = httpx2.Client(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=missing_fields_manifest))
    )
    with pytest.raises(mirror.MirrorError, match="malformed manifest entry"):
        mirror.sync_source(
            "brazil", tmp_path / "store", mirror="https://m.test", client=missing_client
        )

    # Null-environment partitions must still populate by_environment['unspecified'] so
    # zero_hydrocarbon_months cannot bypass the publish sanity gate.
    table = base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["F1", "F1"]),
        entity_name=pd.Series(["Field 1", "Field 1"]),
        period=pd.Series([date(2025, 1, 1), date(2025, 2, 1)]),
        rates={"oil_prod": pd.Series([1000.0, 0.0]), "gas_prod": pd.Series([0.0, 0.0])},
    )
    part_path = tmp_path / "data.parquet"
    pq.write_table(table, part_path)
    stats = mirror.compute_partition_stats(
        part_path, "production/source=norway/year=2025/data.parquet"
    )
    assert stats["by_environment"]["unspecified"]["zero_hydrocarbon_months"] == 1
    issues = mirror.check_sanity_gate(
        {"norway": {"production": {"2025": stats}, "geo": {}}},
        remote_manifest=None,
    )
    assert any("zero oil and gas" in msg for msg in issues)


def test_sanity_gate_skips_unchanged_and_preexisting_historical_anomalies() -> None:
    historical_entry = {
        "path": "production/source=brazil/year=1998/data.parquet",
        "sha256": "same-sha",
        "bytes": 1234,
        "rows": 500,
        "months": 12,
        "last_period": "1998-12-01",
        "sum_rates": {"oil_prod": 1000.0, "gas_prod": 200.0},
        "by_environment": {
            "offshore": {
                "rows": 300,
                "months": 12,
                "last_period": "1998-12-01",
                "oil_prod": 800.0,
                "gas_prod": 150.0,
                "zero_hydrocarbon_months": 0,
            },
            "onshore": {
                "rows": 200,
                "months": 6,
                "last_period": "1998-06-01",
                "oil_prod": 200.0,
                "gas_prod": 50.0,
                "zero_hydrocarbon_months": 1,
            },
        },
    }
    remote = {
        "schema_version": 2,
        "sources": {"brazil": {"production": {"1998": historical_entry}, "geo": {}}},
    }
    # Identical historical partition must not block future publishes.
    assert (
        mirror.check_sanity_gate(
            {"brazil": {"production": {"1998": dict(historical_entry)}, "geo": {}}},
            remote,
        )
        == []
    )

    # Rewritten partition with the same pre-existing anomaly (not worsened) also passes.
    recompressed = {**historical_entry, "sha256": "new-sha", "bytes": 1240}
    assert (
        mirror.check_sanity_gate(
            {"brazil": {"production": {"1998": recompressed}, "geo": {}}},
            remote,
        )
        == []
    )

    # Worsened zero_hydrocarbon_months on a changed partition is still caught.
    worsened = {
        **recompressed,
        "by_environment": {
            **historical_entry["by_environment"],
            "onshore": {
                **historical_entry["by_environment"]["onshore"],
                "zero_hydrocarbon_months": 2,
            },
        },
    }
    issues = mirror.check_sanity_gate(
        {"brazil": {"production": {"1998": worsened}, "geo": {}}},
        remote,
    )
    assert any("brazil/1998 (onshore)" in msg and "zero oil and gas" in msg for msg in issues)


def _monthly_table(oil_by_month: dict[int, float], *, environment: str | None = None) -> pa.Table:
    months = sorted(oil_by_month)
    n = len(months)
    return base.build_production_table(
        source="norway",
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series(["F1"] * n),
        entity_name=pd.Series(["F1"] * n),
        period=pd.Series([date(2026, m, 1) for m in months]),
        environment=pd.Series([environment] * n, dtype="string"),
        rates={"oil_prod": pd.Series([oil_by_month[m] for m in months])},
    )


@given(factor=st.floats(0.01, 1000.0), months=st.integers(2, 12))
def test_monthly_restatement_check_is_two_sided(factor: float, months: int) -> None:
    # Stay clear of the exact thresholds, where float32 storage decides the outcome.
    assume(abs(factor - 0.85) > 1e-3 and abs(factor - 2.0) > 1e-3)
    old = _monthly_table(dict.fromkeys(range(1, months + 1), 1000.0))
    new = _monthly_table(dict.fromkeys(range(1, months + 1), 1000.0 * factor))
    issues = mirror.check_monthly_restatements("norway/2026", old, new)
    assert bool(issues) == (factor < 0.85 or factor > 2.0)


def test_monthly_restatement_check_compares_only_matching_months() -> None:
    old = _monthly_table({1: 1000.0, 2: 1000.0, 3: 100.0})
    # Three new months and a late-filled newest month are ordinary growth.
    grown = _monthly_table({1: 1000.0, 2: 1010.0, 3: 1000.0, 4: 1000.0, 5: 1000.0, 6: 1000.0})
    assert mirror.check_monthly_restatements("norway/2026", old, grown) == []

    # New months must not mask an old month collapsing or vanishing.
    masked = _monthly_table({1: 1000.0, 2: 10.0, 3: 1000.0, 4: 1000.0, 5: 1000.0})
    (issue,) = mirror.check_monthly_restatements("norway/2026", old, masked)
    assert "norway/2026 oil_prod" in issue
    assert "2026-02" in issue
    vanished = _monthly_table({1: 1000.0, 3: 1000.0, 4: 1000.0})
    assert mirror.check_monthly_restatements("norway/2026", old, vanished)


def test_monthly_restatement_check_ignores_immaterial_months() -> None:
    old = _monthly_table({1: 1000.0, 2: 1.0, 3: 1000.0})
    new = _monthly_table({1: 1000.0, 2: 5.0, 3: 1000.0})
    assert mirror.check_monthly_restatements("norway/2026", old, new) == []
