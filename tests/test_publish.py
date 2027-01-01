"""Tests for scripts/publish_mirror.py and scripts/ci_refresh.py (fully offline)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
import pytest
import shapely

from ogprod import (
    GeoIngestError,
    IngestSummary,
    MirrorError,
    PartialIngestError,
    Store,
    mirror,
    schema,
    sources,
)
from ogprod.sources import base
from ogprod.store import write_geo, write_production
from scripts import ci_refresh, publish_mirror


@dataclass(frozen=True)
class FakeAdd:
    path_in_repo: str
    path_or_fileobj: Any


@dataclass(frozen=True)
class FakeDelete:
    path_in_repo: str


class FakeHfApi:
    """In-memory mock of ``huggingface_hub.HfApi`` for offline publish testing."""

    def __init__(
        self,
        *,
        sha: str = "abc123",
        manifest: dict[str, Any] | None = None,
        remote_files: list[str] | None = None,
        file_contents: dict[str, bytes] | None = None,
        tmp_dir: Path,
    ) -> None:
        self.sha = sha
        self.manifest = manifest
        self.file_contents = dict(file_contents or {})
        self.remote_files = list(remote_files or [])
        if manifest is not None and "manifest.json" not in self.remote_files:
            self.remote_files.append("manifest.json")
        for name in self.file_contents:
            if name not in self.remote_files:
                self.remote_files.append(name)
        self.tmp_dir = tmp_dir
        self.commits: list[dict[str, Any]] = []
        self.tags: list[str] = []
        self.tag_calls: list[dict[str, Any]] = []

    def repo_info(self, *, repo_id: str, repo_type: str) -> Any:
        del repo_id, repo_type
        return type("Info", (), {"sha": self.sha})()

    def list_repo_files(
        self, *, repo_id: str, repo_type: str, revision: str | None = None
    ) -> list[str]:
        del repo_id, repo_type, revision
        return list(self.remote_files)

    def hf_hub_download(
        self, *, repo_id: str, filename: str, repo_type: str, revision: str | None = None
    ) -> str:
        del repo_id, repo_type, revision
        if filename == "manifest.json":
            assert self.manifest is not None
            path = self.tmp_dir / "remote_manifest.json"
            path.write_text(json.dumps(self.manifest), encoding="utf-8")
            return str(path)
        assert filename in self.file_contents
        path = self.tmp_dir / f"remote_{Path(filename).name}"
        path.write_bytes(self.file_contents[filename])
        return str(path)

    def create_commit(self, **kwargs: Any) -> Any:
        self.commits.append(kwargs)
        return type(
            "CommitInfo",
            (),
            {
                "commit_url": "https://huggingface.co/datasets/x/commit/1",
                "oid": "0123456789abcdef0123456789abcdef01234567",
            },
        )()

    def create_tag(self, *, tag: str, **kwargs: Any) -> None:
        self.tag_calls.append({"tag": tag, **kwargs})
        if tag in self.tags and not kwargs.get("exist_ok", False):
            raise RuntimeError(f"tag {tag!r} already exists")
        self.tags.append(tag)


def _populate_store(
    root: Path,
    *,
    source: str = "norway",
    rows: list[tuple[str, date, float]],
    geo_count: int = 2,
) -> None:
    table = base.build_production_table(
        source=source,
        entity_type=schema.EntityType.FIELD,
        entity_id=pd.Series([r[0] for r in rows]),
        entity_name=pd.Series([r[0] for r in rows]),
        period=pd.Series([r[1] for r in rows]),
        field_id=pd.Series([r[0] for r in rows]),
        field_name=pd.Series([r[0] for r in rows]),
        rates={"oil_prod": pd.Series([r[2] for r in rows])},
    )
    write_production(table, root=root)
    gdf = gpd.GeoDataFrame(
        {
            "source": [source] * geo_count,
            "facility_id": [f"FAC-{i}" for i in range(geo_count)],
            "facility_name": [f"FAC-{i}" for i in range(geo_count)],
        },
        geometry=[shapely.Point(2.0 + i * 0.1, 60.0) for i in range(geo_count)],
        crs="EPSG:4326",
    )
    write_geo(gdf, schema.GeoKind.FACILITIES, root=root)


def test_publish_merges_without_dropping_untouched_and_skips_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_out = tmp_path / "gh_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))

    data_dir = tmp_path / "data"
    _populate_store(
        data_dir,
        source="norway",
        rows=[("F1", date(2026, 1, 1), 1000.0), ("F2", date(2026, 1, 1), 2000.0)],
    )
    local_scanned = publish_mirror.scan_local_store(data_dir / "store")
    existing_remote = mirror.merge_mirror_manifest(
        None,
        {
            "brazil": {
                "country": "Brazil",
                "production": {
                    "2025": {
                        "path": "production/source=brazil/year=2025/data.parquet",
                        "sha256": "deadbeef",
                        "bytes": 100,
                        "rows": 10,
                        "sum_rates": {"oil_prod": 500.0},
                    }
                },
                "geo": {},
            }
        },
    )

    api = FakeHfApi(sha="head-sha-1", manifest=existing_remote, tmp_dir=tmp_path)
    res = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        tag="v2-2026-01",
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res.changed is True
    assert res.uploaded == 2
    assert res.skipped == 0
    assert len(api.commits) == 1
    assert api.commits[0]["parent_commit"] == "head-sha-1"
    assert api.tags == ["v2-2026-01"]
    assert "changed=true" in gh_out.read_text(encoding="utf-8")

    manifest_op = next(
        op for op in api.commits[0]["operations"] if op.path_in_repo == "manifest.json"
    )
    pushed_manifest = json.loads(manifest_op.path_or_fileobj.decode("utf-8"))
    assert "brazil" in pushed_manifest["sources"]
    assert "2025" in pushed_manifest["sources"]["brazil"]["production"]
    assert "norway" in pushed_manifest["sources"]
    assert pushed_manifest["sources"]["norway"]["production"]["2026"]["rows"] == 2
    assert local_scanned["norway"]["production"]["2026"]["rows"] == 2

    api2 = FakeHfApi(sha="head-sha-2", manifest=pushed_manifest, tmp_dir=tmp_path)
    res2 = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        api=api2,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res2.changed is False
    assert res2.skipped == 2
    assert len(api2.commits) == 0


def test_publish_sanity_gate_blocks_drops_and_force_overrides(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _populate_store(
        data_dir,
        source="norway",
        rows=[("F1", date(2026, 1, 1), 100.0)],
        geo_count=1,
    )
    remote = mirror.merge_mirror_manifest(
        None,
        {
            "norway": {
                "production": {
                    "2026": {
                        "path": "production/source=norway/year=2026/data.parquet",
                        "sha256": "old",
                        "bytes": 500,
                        "rows": 100,
                        "sum_rates": {"oil_prod": 5000.0},
                    }
                },
                "geo": {
                    "facilities": {
                        "path": "geo/facilities/norway.parquet",
                        "sha256": "oldgeo",
                        "bytes": 500,
                        "rows": 10,
                    }
                },
            }
        },
    )
    api = FakeHfApi(manifest=remote, tmp_dir=tmp_path)
    with pytest.raises(publish_mirror.SanityGateError, match="row count dropped"):
        publish_mirror.publish_store(
            data_dir=data_dir,
            repo_id="mralbu/ogprod",
            api=api,
            operation_classes=(FakeAdd, FakeDelete),
        )
    assert len(api.commits) == 0

    dry = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        force=True,
        dry_run=True,
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert dry.changed is True
    assert dry.dry_run is True
    assert len(api.commits) == 0


def test_publish_prune_legacy_cuts_over_v1_to_v2(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    for src in sources.available():
        _populate_store(
            data_dir,
            source=src,
            rows=[("F1", date(2026, 1, 1), 1000.0)],
            geo_count=1,
        )
    v1_manifest = {"schema_version": 1, "sources": {"anp": {}, "sodir": {}}}
    legacy_files = [
        ".gitattributes",
        "LICENSE",
        "README.md",
        "manifest.json",
        "entities/anp.parquet",
        "production/source=anp/year=2025/data.parquet",
        "production/source=sodir/year=2025/data.parquet",
    ]
    api = FakeHfApi(manifest=v1_manifest, remote_files=legacy_files, tmp_dir=tmp_path)

    with pytest.raises(MirrorError, match="--prune-legacy"):
        publish_mirror.publish_store(
            data_dir=data_dir,
            repo_id="mralbu/ogprod",
            api=api,
            operation_classes=(FakeAdd, FakeDelete),
        )

    res = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        prune_legacy=True,
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res.changed is True
    assert res.deleted == 3
    ops = api.commits[0]["operations"]
    deleted_paths = sorted(op.path_in_repo for op in ops if isinstance(op, FakeDelete))
    assert deleted_paths == [
        "entities/anp.parquet",
        "production/source=anp/year=2025/data.parquet",
        "production/source=sodir/year=2025/data.parquet",
    ]
    added_paths = {op.path_in_repo for op in ops if isinstance(op, FakeAdd)}
    assert "README.md" in added_paths
    assert "LICENSE" in added_paths
    assert "manifest.json" in added_paths


def test_prune_legacy_rejects_partial_store_and_preserves_v2_baseline(tmp_path: Path) -> None:
    # 1. Partial local store (missing registered sources) is rejected before any commit.
    partial_dir = tmp_path / "partial"
    _populate_store(partial_dir, source="norway", rows=[("F1", date(2026, 1, 1), 1000.0)])
    remote_v2 = mirror.merge_mirror_manifest(
        None,
        {
            "brazil": {
                "production": {
                    "2025": {
                        "path": "production/source=brazil/year=2025/data.parquet",
                        "sha256": "deadbeef",
                        "bytes": 100,
                        "rows": 10,
                        "sum_rates": {"oil_prod": 500.0},
                    }
                },
                "geo": {},
            }
        },
    )
    partial_api = FakeHfApi(manifest=remote_v2, tmp_dir=tmp_path)
    with pytest.raises(ValueError, match="all registered sources"):
        publish_mirror.publish_store(
            data_dir=partial_dir,
            repo_id="mralbu/ogprod",
            prune_legacy=True,
            api=partial_api,
            operation_classes=(FakeAdd, FakeDelete),
        )
    assert partial_api.commits == []

    # 2. --prune-legacy combined with selected_years is rejected.
    with pytest.raises(ValueError, match="selected_years"):
        publish_mirror.publish_store(
            data_dir=partial_dir,
            repo_id="mralbu/ogprod",
            selected_years=[2026],
            prune_legacy=True,
            api=partial_api,
            operation_classes=(FakeAdd, FakeDelete),
        )

    # 3. Full registered sources locally, but missing a remote v2 historical year -> rejected.
    full_dir = tmp_path / "full"
    for src in sources.available():
        _populate_store(
            full_dir,
            source=src,
            rows=[("F1", date(2026, 1, 1), 1000.0)],
            geo_count=2,
        )
    local_scanned = publish_mirror.scan_local_store(full_dir / "store")
    remote_with_hist = mirror.merge_mirror_manifest(None, local_scanned)
    remote_with_hist["sources"]["norway"]["production"]["2025"] = {
        "path": "production/source=norway/year=2025/data.parquet",
        "sha256": "hist2025",
        "bytes": 200,
        "rows": 5,
        "sum_rates": {"oil_prod": 500.0},
    }
    hist_api = FakeHfApi(manifest=remote_with_hist, tmp_dir=tmp_path)
    with pytest.raises(ValueError, match="norway/2025"):
        publish_mirror.publish_store(
            data_dir=full_dir,
            repo_id="mralbu/ogprod",
            prune_legacy=True,
            api=hist_api,
            operation_classes=(FakeAdd, FakeDelete),
        )
    assert hist_api.commits == []

    # 4. Full store against a v2 remote enforces the sanity gate baseline even with prune_legacy.
    remote_drop = mirror.merge_mirror_manifest(None, local_scanned)
    remote_drop["sources"]["norway"]["production"]["2026"]["sha256"] = "old-sha"
    remote_drop["sources"]["norway"]["production"]["2026"]["rows"] = 100
    drop_api = FakeHfApi(manifest=remote_drop, tmp_dir=tmp_path)
    with pytest.raises(publish_mirror.SanityGateError, match="row count dropped"):
        publish_mirror.publish_store(
            data_dir=full_dir,
            repo_id="mralbu/ogprod",
            prune_legacy=True,
            api=drop_api,
            operation_classes=(FakeAdd, FakeDelete),
        )
    assert drop_api.commits == []


def test_dataset_card_uses_multi_source_license_and_attributions() -> None:
    from ogprod import sources

    readme = publish_mirror._DATASET_README
    license_text = publish_mirror._DATASET_LICENSE
    repo_readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")

    assert "license: other\n" in readme
    assert "license_name: multi-source-open-government-data\n" in readme
    assert "license_link: LICENSE\n" in readme
    assert "license: mit" not in readme.lower()

    for doc in (readme, license_text):
        assert "https://data.norge.no/nlod/en/2.0" in doc
        assert "Norwegian Offshore Directorate" in doc
        assert "8.777/2016" in doc
        assert "ANP" in doc
        assert "SENER / CNIH" in doc
        assert "Petróleos Mexicanos" in doc

    # Guardrail: every registered connector must be listed in HF README/LICENSE and README.md.
    for slug in sources.available():
        assert f"**`{slug}`" in readme, f"{slug!r} missing from HF _DATASET_README"
        assert f"* source={slug} " in license_text, f"{slug!r} missing from HF _DATASET_LICENSE"
        assert f"| `{slug}` |" in repo_readme, f"{slug!r} missing from README.md Built-in Sources"
        assert f"(`{slug}`)" in repo_readme, f"{slug!r} missing from README.md License section"

    assert publish_mirror._parse_source_filter(None) is None
    assert publish_mirror._parse_source_filter(" Norway, UK , norway ") == ["norway", "uk"]
    with pytest.raises(ValueError, match="at least one valid source"):
        publish_mirror._parse_source_filter(" , ")
    with pytest.raises(ValueError, match="unknown source"):
        publish_mirror._parse_source_filter("norway,nonexistent")


def test_publish_card_updates_only_changed_card_files(tmp_path: Path) -> None:
    stale_api = FakeHfApi(
        sha="head-card-1",
        file_contents={"README.md": b"---\nlicense: mit\n---\n"},
        tmp_dir=tmp_path,
    )
    dry = publish_mirror.publish_card(
        repo_id="mralbu/ogprod",
        dry_run=True,
        api=stale_api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert dry.changed is True
    assert dry.dry_run is True
    assert dry.uploaded == 2
    assert dry.skipped == 0
    assert len(stale_api.commits) == 0

    res = publish_mirror.publish_card(
        repo_id="mralbu/ogprod",
        api=stale_api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res.changed is True
    assert res.uploaded == 2
    assert res.skipped == 0
    assert len(stale_api.commits) == 1
    assert stale_api.commits[0]["parent_commit"] == "head-card-1"
    pushed = {op.path_in_repo: op.path_or_fileobj for op in stale_api.commits[0]["operations"]}
    assert set(pushed) == {"README.md", "LICENSE"}
    assert pushed["README.md"] == publish_mirror._DATASET_README.encode("utf-8")
    assert pushed["LICENSE"] == publish_mirror._DATASET_LICENSE.encode("utf-8")

    synced_api = FakeHfApi(
        sha="head-card-2",
        file_contents=pushed,
        tmp_dir=tmp_path,
    )
    noop = publish_mirror.publish_card(
        repo_id="mralbu/ogprod",
        api=synced_api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert noop.changed is False
    assert noop.uploaded == 0
    assert noop.skipped == 2
    assert len(synced_api.commits) == 0


def test_publish_store_update_card_commits_when_data_unchanged(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _populate_store(
        data_dir,
        source="norway",
        rows=[("F1", date(2026, 1, 1), 1000.0)],
    )
    local_scanned = publish_mirror.scan_local_store(data_dir / "store")
    remote_manifest = mirror.merge_mirror_manifest(None, local_scanned)
    api = FakeHfApi(sha="head-same", manifest=remote_manifest, tmp_dir=tmp_path)

    res = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        update_card=True,
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res.changed is True
    assert res.uploaded == 0
    assert res.skipped == 2
    assert len(api.commits) == 1
    added_paths = {op.path_in_repo for op in api.commits[0]["operations"]}
    assert added_paths == {"manifest.json", "README.md", "LICENSE"}


def test_ci_refresh_isolates_failing_source_and_publishes_healthy(tmp_path: Path) -> None:
    published_calls: list[dict[str, Any]] = []

    class StubStore(Store):
        def ingest(self, source: str, **kwargs: Any) -> Any:
            del kwargs
            if source == "mexico":
                raise ConnectionResetError("simulated portal reset")
            return type(
                "Summary",
                (),
                {"production_rows": 5, "partitions": (tmp_path / "p.parquet",), "geo_counts": {}},
            )()

        def audit(self, **kwargs: Any) -> Any:
            del kwargs
            return type("Report", (), {"findings": ()})()

    def fake_publish(**kwargs: Any) -> publish_mirror.PublishResult:
        published_calls.append(kwargs)
        return publish_mirror.PublishResult(
            repo_id="mralbu/ogprod", changed=True, uploaded=1, skipped=0, deleted=0
        )

    outcome = ci_refresh.run_refresh(
        ["norway", "mexico"],
        data_dir=tmp_path,
        db=StubStore(tmp_path),
        update_card=True,
        publish_fn=fake_publish,
    )
    assert outcome.succeeded == ("norway",)
    assert "mexico" in outcome.failed
    assert len(published_calls) == 1
    assert published_calls[0]["selected_sources"] == ["norway"]
    assert published_calls[0]["update_card"] is True
    assert outcome.publish is not None
    assert outcome.publish.changed is True


def test_ci_refresh_isolates_sanity_gate_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_out = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    publish_attempts: list[list[str]] = []

    class StubStore(Store):
        def ingest(self, source: str, **kwargs: Any) -> Any:
            del source, kwargs
            return type(
                "Summary",
                (),
                {"production_rows": 5, "partitions": (tmp_path / "p.parquet",), "geo_counts": {}},
            )()

        def audit(self, **kwargs: Any) -> Any:
            del kwargs
            return type("Report", (), {"findings": ()})()

    def fake_publish(**kwargs: Any) -> publish_mirror.PublishResult:
        selected = list(kwargs["selected_sources"])
        publish_attempts.append(selected)
        if "mexico" in selected:
            raise publish_mirror.SanityGateError(
                "mexico/2026: row count dropped 50.0%",
                failed_sources=("mexico",),
            )
        return publish_mirror.PublishResult(
            repo_id="mralbu/ogprod", changed=True, uploaded=1, skipped=0, deleted=0
        )

    outcome = ci_refresh.run_refresh(
        ["norway", "mexico"],
        data_dir=tmp_path,
        db=StubStore(tmp_path),
        publish_fn=fake_publish,
    )
    assert publish_attempts == [["norway", "mexico"], ["norway"]]
    assert outcome.succeeded == ("norway",)
    assert "mexico" in outcome.failed
    assert outcome.publish is not None
    assert outcome.publish.changed is True
    out_text = gh_out.read_text(encoding="utf-8")
    assert "succeeded=norway\n" in out_text
    assert "failed=mexico\n" in out_text


def test_ci_refresh_resolve_source_list() -> None:
    from ogprod import sources as src_registry

    assert ci_refresh.resolve_source_list(None) == list(ci_refresh.DEFAULT_CI_SOURCES)
    assert ci_refresh.resolve_source_list("   ") == list(ci_refresh.DEFAULT_CI_SOURCES)
    assert ci_refresh.resolve_source_list("all") == src_registry.available()
    assert ci_refresh.resolve_source_list("ALL") == src_registry.available()
    assert ci_refresh.resolve_source_list(" norway, mexico , norway ") == ["norway", "mexico"]
    with pytest.raises(ValueError, match="unknown source"):
        ci_refresh.resolve_source_list("norway,atlantis")


def test_ci_refresh_main_exit_codes_and_all_fail_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_out = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))

    ok_outcome = ci_refresh.RefreshOutcome(
        succeeded=("norway",),
        failed={},
        publish=publish_mirror.PublishResult(
            repo_id="mralbu/ogprod", changed=True, uploaded=1, skipped=0, deleted=0
        ),
    )
    monkeypatch.setattr(ci_refresh, "run_refresh", lambda *args, **kwargs: ok_outcome)
    assert ci_refresh.main(["--sources", "norway", "--data-dir", str(tmp_path)]) == 0

    fail_outcome = ci_refresh.RefreshOutcome(
        succeeded=("norway",),
        failed={"mexico": "TimeoutError: slow"},
        publish=publish_mirror.PublishResult(
            repo_id="mralbu/ogprod", changed=True, uploaded=1, skipped=0, deleted=0
        ),
    )
    monkeypatch.setattr(ci_refresh, "run_refresh", lambda *args, **kwargs: fail_outcome)
    assert ci_refresh.main(["--sources", "norway,mexico", "--data-dir", str(tmp_path)]) == 1

    # When every source fails before publish, changed=false is emitted to GITHUB_OUTPUT.
    class FailingStore(Store):
        def ingest(self, source: str, **kwargs: Any) -> Any:
            del source, kwargs
            raise RuntimeError("boom")

    monkeypatch.undo()
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    outcome = ci_refresh.run_refresh(
        ["norway"],
        data_dir=tmp_path,
        db=FailingStore(tmp_path),
        publish_fn=lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not publish")),
    )
    assert outcome.succeeded == ()
    assert "norway" in outcome.failed
    assert outcome.publish is None
    out_text = gh_out.read_text(encoding="utf-8")
    assert "changed=false\n" in out_text
    assert "succeeded=\n" in out_text
    assert "failed=norway\n" in out_text


def test_publish_mirror_parse_source_filter_empty_store_and_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert publish_mirror._parse_source_filter(None) is None
    assert publish_mirror._parse_source_filter("norway, uk , norway") == ["norway", "uk"]
    with pytest.raises(ValueError, match="at least one valid source"):
        publish_mirror._parse_source_filter(" , ")
    with pytest.raises(ValueError, match="unknown source"):
        publish_mirror._parse_source_filter("norway,mars")

    empty_api = FakeHfApi(tmp_dir=tmp_path)
    with pytest.raises(ValueError, match="no Layer-1 Parquet files found"):
        publish_mirror.publish_store(
            data_dir=tmp_path / "empty_data",
            repo_id="mralbu/ogprod",
            api=empty_api,
            operation_classes=(FakeAdd, FakeDelete),
        )

    captured_store: list[dict[str, Any]] = []
    captured_card: list[dict[str, Any]] = []

    def fake_publish_store(**kwargs: Any) -> publish_mirror.PublishResult:
        captured_store.append(kwargs)
        return publish_mirror.PublishResult(
            repo_id="mralbu/ogprod",
            changed=True,
            uploaded=2,
            skipped=1,
            deleted=0,
            commit_url="https://huggingface.co/datasets/mralbu/ogprod/commit/abc",
            dry_run=bool(kwargs.get("dry_run")),
        )

    def fake_publish_card(**kwargs: Any) -> publish_mirror.PublishResult:
        captured_card.append(kwargs)
        return publish_mirror.PublishResult(
            repo_id="mralbu/ogprod", changed=False, uploaded=0, skipped=2, deleted=0
        )

    monkeypatch.setattr(publish_mirror, "publish_store", fake_publish_store)
    monkeypatch.setattr(publish_mirror, "publish_card", fake_publish_card)

    assert (
        publish_mirror.main(["--data-dir", str(tmp_path), "--sources", "norway,uk", "--dry-run"])
        == 0
    )
    assert captured_store[0]["selected_sources"] == ["norway", "uk"]
    assert captured_store[0]["dry_run"] is True

    assert publish_mirror.main(["--card-only", "--repo", "mralbu/ogprod"]) == 0
    assert captured_card[0]["repo_id"] == "mralbu/ogprod"


def test_prune_legacy_guards_in_publish_and_ci_refresh(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot be combined with selected_sources"):
        publish_mirror.publish_store(
            data_dir=tmp_path,
            repo_id="mralbu/ogprod",
            selected_sources=["norway"],
            prune_legacy=True,
            api=FakeHfApi(tmp_dir=tmp_path),
            operation_classes=(FakeAdd, FakeDelete),
        )

    with pytest.raises(ValueError, match="requires --full-history"):
        ci_refresh.run_refresh(
            list(ci_refresh.sources.available()),
            data_dir=tmp_path,
            recent=True,
            prune_legacy=True,
        )

    with pytest.raises(ValueError, match="requires all registered sources"):
        ci_refresh.run_refresh(
            ["norway"],
            data_dir=tmp_path,
            recent=False,
            prune_legacy=True,
        )

    class FailingOneStore(Store):
        def ingest(self, source: str, **kwargs: Any) -> Any:
            del kwargs
            if source == "brazil":
                raise RuntimeError("brazil portal blocked")
            return type(
                "Summary",
                (),
                {"production_rows": 5, "partitions": (tmp_path / "p.parquet",), "geo_counts": {}},
            )()

        def audit(self, **kwargs: Any) -> Any:
            del kwargs
            return type("Report", (), {"findings": ()})()

    with pytest.raises(ValueError, match="refusing to publish with --prune-legacy"):
        ci_refresh.run_refresh(
            list(ci_refresh.sources.available()),
            data_dir=tmp_path,
            recent=False,
            prune_legacy=True,
            db=FailingOneStore(tmp_path),
            publish_fn=lambda **_: pytest.fail("publish_fn must not be called when a source fails"),
        )


def test_publish_store_card_diff_412_retry_and_changed_before_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    _populate_store(
        data_dir,
        source="norway",
        rows=[("F1", date(2026, 1, 1), 1000.0)],
    )
    local_scanned = publish_mirror.scan_local_store(data_dir / "store")
    remote_manifest = mirror.merge_mirror_manifest(None, local_scanned)

    # 1. update_card=True must be a no-op when remote README.md and LICENSE already match.
    card_bytes = publish_mirror._DATASET_README.encode("utf-8")
    license_bytes = publish_mirror._DATASET_LICENSE.encode("utf-8")
    api_same = FakeHfApi(
        sha="head-same",
        manifest=remote_manifest,
        remote_files=["manifest.json", "README.md", "LICENSE"],
        file_contents={"README.md": card_bytes, "LICENSE": license_bytes},
        tmp_dir=tmp_path,
    )
    res_noop = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        update_card=True,
        api=api_same,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res_noop.changed is False
    assert api_same.commits == []

    # 2. HTTP 412 Precondition Failed retries and succeeds, and changed=true is emitted even if
    #    create_tag subsequently fails.
    class ConflictError(RuntimeError):
        status_code = 412

    class FlakyHfApi(FakeHfApi):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.commit_attempts = 0

        def create_commit(self, **kwargs: Any) -> Any:
            self.commit_attempts += 1
            if self.commit_attempts == 1:
                self.sha = "head-rebased"
                raise ConflictError("412 Precondition Failed")
            return super().create_commit(**kwargs)

        def create_tag(self, **kwargs: Any) -> None:
            raise RuntimeError("transient tag error")

    gh_out = tmp_path / "gh_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    flaky_api = FlakyHfApi(sha="head-initial", manifest=None, tmp_dir=tmp_path)
    with pytest.raises(RuntimeError, match="transient tag error"):
        publish_mirror.publish_store(
            data_dir=data_dir,
            repo_id="mralbu/ogprod",
            tag="v2026.12",
            api=flaky_api,
            operation_classes=(FakeAdd, FakeDelete),
        )
    assert flaky_api.commit_attempts == 2
    assert len(flaky_api.commits) == 1
    assert flaky_api.commits[0]["parent_commit"] == "head-rebased"
    assert "changed=true" in gh_out.read_text(encoding="utf-8")


def test_publish_selected_years_and_ci_refresh_recent_years(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _populate_store(
        data_dir,
        source="norway",
        rows=[("F1", date(1995, 1, 1), 10.0), ("F1", date(2026, 1, 1), 1000.0)],
    )
    remote = mirror.merge_mirror_manifest(
        None,
        {
            "norway": {
                "production": {
                    "1995": {
                        "path": "production/source=norway/year=1995/data.parquet",
                        "sha256": "remote-1995",
                        "bytes": 999,
                        "rows": 500,
                        "sum_rates": {"oil_prod": 50_000.0},
                    }
                },
                "geo": {},
            }
        },
    )
    api = FakeHfApi(sha="head-yr", manifest=remote, tmp_dir=tmp_path)
    res = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        selected_years=[2025, 2026],
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res.changed is True
    added_paths = {
        op.path_in_repo for op in api.commits[0]["operations"] if isinstance(op, FakeAdd)
    }
    assert "production/source=norway/year=2026/data.parquet" in added_paths
    assert "production/source=norway/year=1995/data.parquet" not in added_paths

    manifest_op = next(
        op for op in api.commits[0]["operations"] if op.path_in_repo == "manifest.json"
    )
    pushed_manifest = json.loads(manifest_op.path_or_fileobj.decode("utf-8"))
    assert pushed_manifest["sources"]["norway"]["production"]["1995"]["rows"] == 500
    assert pushed_manifest["sources"]["norway"]["production"]["2026"]["rows"] == 1

    assert publish_mirror._parse_year_filter(None) is None
    assert publish_mirror._parse_year_filter(" 2025 , 2026,2025 ") == [2025, 2026]
    with pytest.raises(ValueError, match="at least one integer year"):
        publish_mirror._parse_year_filter(" , ")
    with pytest.raises(ValueError, match="invalid year"):
        publish_mirror._parse_year_filter("2025,abc")

    # ci_refresh limits publish to [current_year - 1, current_year] only when recent=True.
    class StubStore(Store):
        def ingest(self, source: str, **kwargs: Any) -> Any:
            del source, kwargs
            return type(
                "Summary",
                (),
                {"production_rows": 1, "partitions": (tmp_path / "p.parquet",), "geo_counts": {}},
            )()

        def audit(self, **kwargs: Any) -> Any:
            del kwargs
            return type("Report", (), {"findings": ()})()

    calls: list[list[int] | None] = []

    def fake_publish(**kwargs: Any) -> publish_mirror.PublishResult:
        calls.append(kwargs.get("selected_years"))
        return publish_mirror.PublishResult(
            repo_id="mralbu/ogprod", changed=True, uploaded=1, skipped=0, deleted=0
        )

    ci_refresh.run_refresh(
        ["norway"], data_dir=tmp_path, recent=True, db=StubStore(tmp_path), publish_fn=fake_publish
    )
    ci_refresh.run_refresh(
        ["norway"], data_dir=tmp_path, recent=False, db=StubStore(tmp_path), publish_fn=fake_publish
    )
    current_year = datetime.now(tz=UTC).year
    assert calls == [[current_year - 1, current_year], None]


def test_publish_force_sources_overrides_only_named_source(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _populate_store(data_dir, source="norway", rows=[("F1", date(2026, 1, 1), 100.0)], geo_count=1)
    _populate_store(data_dir, source="mexico", rows=[("F1", date(2026, 1, 1), 100.0)], geo_count=1)
    remote = mirror.merge_mirror_manifest(
        None,
        {
            "norway": {
                "production": {
                    "2026": {
                        "path": "production/source=norway/year=2026/data.parquet",
                        "sha256": "old-no",
                        "bytes": 500,
                        "rows": 100,
                        "sum_rates": {"oil_prod": 5000.0},
                    }
                },
                "geo": {},
            },
            "mexico": {
                "production": {
                    "2026": {
                        "path": "production/source=mexico/year=2026/data.parquet",
                        "sha256": "old-mx",
                        "bytes": 500,
                        "rows": 100,
                        "sum_rates": {"oil_prod": 5000.0},
                    }
                },
                "geo": {},
            },
        },
    )
    api = FakeHfApi(manifest=remote, tmp_dir=tmp_path)

    # Forcing only norway still blocks mexico's sanity-gate drop.
    with pytest.raises(publish_mirror.SanityGateError) as exc_info:
        publish_mirror.publish_store(
            data_dir=data_dir,
            repo_id="mralbu/ogprod",
            force_sources=["norway"],
            api=api,
            operation_classes=(FakeAdd, FakeDelete),
        )
    assert exc_info.value.failed_sources == ("mexico",)

    # Forcing both allows the dry run; unknown force_sources fails loud before HF calls.
    dry = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        force_sources=["norway", "mexico"],
        dry_run=True,
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert dry.changed is True
    with pytest.raises(ValueError, match="force_sources"):
        publish_mirror.publish_store(
            data_dir=data_dir,
            repo_id="mralbu/ogprod",
            force_sources=["bogus-source"],
            api=api,
            operation_classes=(FakeAdd, FakeDelete),
        )


def test_publish_emits_commit_oid_and_forbids_silent_tag_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_out = tmp_path / "gh_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    data_dir = tmp_path / "data"
    _populate_store(data_dir, source="norway", rows=[("F1", date(2026, 1, 1), 1000.0)])

    api = FakeHfApi(sha="head-1", manifest=None, tmp_dir=tmp_path)
    res = publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        tag="v2-2026-02",
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
    )
    assert res.commit_oid == "0123456789abcdef0123456789abcdef01234567"
    assert api.tag_calls[-1]["exist_ok"] is False
    out_text = gh_out.read_text(encoding="utf-8")
    assert "changed=true\n" in out_text
    assert "commit_oid=0123456789abcdef0123456789abcdef01234567\n" in out_text

    # Reusing the same tag on a second commit must fail loudly instead of leaving it on old SHA.
    _populate_store(
        data_dir,
        source="norway",
        rows=[("F1", date(2026, 1, 1), 1000.0), ("F2", date(2026, 1, 1), 500.0)],
    )
    with pytest.raises(RuntimeError, match="already exists"):
        publish_mirror.publish_store(
            data_dir=data_dir,
            repo_id="mralbu/ogprod",
            tag="v2-2026-02",
            api=api,
            operation_classes=(FakeAdd, FakeDelete),
        )


def test_ci_refresh_two_phase_state_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_out = tmp_path / "gh_phase_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    state_file = tmp_path / "state.json"

    monkeypatch.setattr(
        ci_refresh,
        "ingest_sources",
        lambda *args, **kwargs: (["norway"], {"mexico": "RuntimeError: down"}, [2025, 2026]),
    )
    assert (
        ci_refresh.main(
            [
                "--phase",
                "ingest",
                "--sources",
                "norway,mexico",
                "--data-dir",
                str(tmp_path),
                "--state-file",
                str(state_file),
            ]
        )
        == 0
    )
    assert state_file.exists()

    published: list[dict[str, Any]] = []

    def fake_publish(**kwargs: Any) -> publish_mirror.PublishResult:
        published.append(kwargs)
        return publish_mirror.PublishResult(
            repo_id="mralbu/ogprod",
            changed=True,
            uploaded=1,
            skipped=0,
            deleted=0,
            commit_oid="fedcba9876543210fedcba9876543210fedcba98",
        )

    monkeypatch.setattr(publish_mirror, "publish_store", fake_publish)
    rc = ci_refresh.main(
        [
            "--phase",
            "publish",
            "--data-dir",
            str(tmp_path),
            "--state-file",
            str(state_file),
        ]
    )
    assert rc == 1
    assert len(published) == 1
    assert published[0]["selected_sources"] == ["norway"]
    assert published[0]["selected_years"] == [2025, 2026]
    out_text = gh_out.read_text(encoding="utf-8")
    assert "succeeded=norway\n" in out_text
    assert "failed=mexico\n" in out_text


def _published_baseline(data_dir: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Manifest and file contents a mirror would hold after publishing ``data_dir``."""
    store_root = data_dir / "store"
    local = publish_mirror.scan_local_store(store_root)
    manifest = mirror.merge_mirror_manifest(None, local)
    files = {
        rel: (store_root / rel).read_bytes() for rel in publish_mirror._manifest_paths(manifest)
    }
    files.pop("manifest.json", None)
    return manifest, files


def _publish(data_dir: Path, api: FakeHfApi, **kwargs: Any) -> publish_mirror.PublishResult:
    return publish_mirror.publish_store(
        data_dir=data_dir,
        repo_id="mralbu/ogprod",
        api=api,
        operation_classes=(FakeAdd, FakeDelete),
        **kwargs,
    )


def _month_rows(oil: list[float]) -> list[tuple[str, date, float]]:
    return [("F1", date(2026, i, 1), v) for i, v in enumerate(oil, start=1)]


def test_publish_blocks_unit_spike_against_published_months(tmp_path: Path) -> None:
    _populate_store(tmp_path / "old", rows=_month_rows([100.0, 100.0, 100.0]))
    manifest, files = _published_baseline(tmp_path / "old")
    api = FakeHfApi(manifest=manifest, file_contents=files, tmp_dir=tmp_path)

    _populate_store(tmp_path / "bad", rows=_month_rows([1e5, 1e5, 1e5, 1e5]))
    with pytest.raises(publish_mirror.SanityGateError, match="rose above 2x") as exc_info:
        _publish(tmp_path / "bad", api)
    assert exc_info.value.failed_sources == ("norway",)
    assert api.commits == []
    assert _publish(tmp_path / "bad", api, force_sources=["norway"]).changed is True

    _populate_store(tmp_path / "good", rows=_month_rows([100.0, 101.0, 100.0, 100.0]))
    assert _publish(tmp_path / "good", api).changed is True


def test_ci_refresh_holds_back_only_the_geo_layer_that_fails_the_gate(tmp_path: Path) -> None:
    _populate_store(tmp_path / "old", rows=_month_rows([100.0, 100.0]), geo_count=10)
    manifest, files = _published_baseline(tmp_path / "old")
    api = FakeHfApi(manifest=manifest, file_contents=files, tmp_dir=tmp_path)
    _populate_store(tmp_path / "new", rows=_month_rows([100.0, 100.0, 100.0]), geo_count=2)

    outcome = ci_refresh.publish_ingested(
        ["norway"],
        {},
        data_dir=tmp_path / "new",
        repo_id="mralbu/ogprod",
        publish_fn=lambda **kw: publish_mirror.publish_store(
            **kw, api=api, operation_classes=(FakeAdd, FakeDelete)
        ),
    )
    assert outcome.succeeded == ("norway",)
    assert list(outcome.failed) == ["norway/geo/facilities"]
    ops = {op.path_in_repo: op for op in api.commits[0]["operations"]}
    assert set(ops) == {"production/source=norway/year=2026/data.parquet", "manifest.json"}
    pushed = json.loads(ops["manifest.json"].path_or_fileobj.decode("utf-8"))
    assert pushed["sources"]["norway"]["geo"] == manifest["sources"]["norway"]["geo"]


def test_publish_refuses_files_that_fail_integrity_checks(tmp_path: Path) -> None:
    api = FakeHfApi(manifest=mirror.merge_mirror_manifest(None, {}), tmp_dir=tmp_path)
    _populate_store(tmp_path, source="norway", rows=_month_rows([100.0]))
    _populate_store(tmp_path, source="uk", rows=_month_rows([100.0]))
    store_root = tmp_path / "store"

    # A partition holding another source's rows, and a geo layer with a blank name.
    norway = store_root / "production/source=norway/year=2026/data.parquet"
    norway.write_bytes((store_root / "production/source=uk/year=2026/data.parquet").read_bytes())
    uk_facilities = store_root / "geo/facilities/uk.parquet"
    gdf = gpd.read_parquet(uk_facilities)
    gdf["facility_name"] = "  "
    gdf.to_parquet(uk_facilities)

    with pytest.raises(publish_mirror.SanityGateError) as exc_info:
        _publish(tmp_path, api)
    assert exc_info.value.failed_sources == ("norway",)
    assert exc_info.value.failed_geo == ("uk/geo/facilities",)
    assert "unexpected source values ['uk']" in str(exc_info.value)
    assert "whitespace-only" in str(exc_info.value)
    assert api.commits == []


def test_publish_does_not_block_on_historical_month_gaps(tmp_path: Path) -> None:
    # Real gaps exist upstream (e.g. Alaska), so continuity findings stay audit-only.
    api = FakeHfApi(manifest=mirror.merge_mirror_manifest(None, {}), tmp_dir=tmp_path)
    rows = [("F1", date(2026, m, 1), 100.0) for m in (1, 6)]
    _populate_store(tmp_path, rows=rows)
    assert not Store(tmp_path).audit(source="norway").ok
    assert _publish(tmp_path, api).changed is True


def test_ci_refresh_publishes_production_when_geo_ingest_fails(tmp_path: Path) -> None:
    class StubStore(Store):
        def ingest(self, source: str, **_kwargs: Any) -> IngestSummary:
            # A stale layer from an earlier local run must not be republished.
            _populate_store(self.root, source=source, rows=_month_rows([100.0]))
            summary = IngestSummary(source, 1, 0, 1, (), {})
            raise GeoIngestError(summary, {"facilities": "ValueError: bad shapefile"})

    api = FakeHfApi(manifest=mirror.merge_mirror_manifest(None, {}), tmp_dir=tmp_path)
    outcome = ci_refresh.run_refresh(
        ["norway"],
        db=StubStore(tmp_path / "data"),
        recent=False,
        publish_fn=lambda **kw: publish_mirror.publish_store(
            **kw, api=api, operation_classes=(FakeAdd, FakeDelete)
        ),
    )
    assert outcome.succeeded == ("norway",)
    assert outcome.failed == {"norway/geo/facilities": "ValueError: bad shapefile"}
    paths = {op.path_in_repo for op in api.commits[0]["operations"]}
    assert paths == {"production/source=norway/year=2026/data.parquet", "manifest.json"}


def test_ci_refresh_publishes_other_files_when_one_is_unreadable(tmp_path: Path) -> None:
    error = "UnreadableFileError: no extractable text"

    class StubStore(Store):
        def ingest(self, source: str, **_kwargs: Any) -> IngestSummary:
            _populate_store(self.root, source=source, rows=_month_rows([100.0]))
            raise PartialIngestError(IngestSummary(source, 1, 0, 1, (), {}, {"nov.pdf": error}))

    api = FakeHfApi(manifest=mirror.merge_mirror_manifest(None, {}), tmp_dir=tmp_path)
    outcome = ci_refresh.run_refresh(
        ["norway"],
        db=StubStore(tmp_path / "data"),
        recent=False,
        publish_fn=lambda **kw: publish_mirror.publish_store(
            **kw, api=api, operation_classes=(FakeAdd, FakeDelete)
        ),
    )
    assert outcome.succeeded == ("norway",)
    assert outcome.failed == {"norway/production/nov.pdf": error}
    paths = {op.path_in_repo for op in api.commits[0]["operations"]}
    assert "production/source=norway/year=2026/data.parquet" in paths
