"""Compact Parquet + GeoParquet 1.1 store with DuckDB queries and manifest tracking.

The store keeps only canonical, ZSTD-compressed Parquet files on disk (raw
downloads live in a temporary directory and are discarded after ingestion
unless ``keep_raw=True`` is requested). Production partitions upsert atomically
on :data:`ogprod.schema.PRODUCTION_KEY` so publisher restatements overwrite
prior months without duplicating volume.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ogprod.audit import AuditReport

import duckdb
import geopandas as gpd
import httpx2
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from duckdb import ColumnExpression, ConstantExpression

from ogprod import geo, schema, sources
from ogprod import mirror as mirror_mod
from ogprod.sources import base

_ENV_VAR = "OGPROD_DATA"
_MANIFEST_VERSION = 2
_BATCH_ROWS = 1_500_000
_PARQUET_ROW_GROUP_SIZE = 128_000
_ENTITY_PERIOD_KEY: tuple[str, ...] = ("source", "entity_type", "entity_id", "period")
_ENV_ALIASES: dict[str, str] = {
    "mar": "offshore",
    "m": "offshore",
    "terra": "onshore",
    "t": "onshore",
}


@dataclass(frozen=True)
class _ReplacementPolicy:
    """Per-year partition replacement rules for one publisher ingest run."""

    replace_all: bool = False
    replace_years: frozenset[int] | None = None
    blocked_years: frozenset[int] = frozenset()
    replace_env: str | None = None

    def mode_for_year(self, year: int) -> Literal["full", "env", "merge"]:
        if year in self.blocked_years:
            return "merge"
        if self.replace_years is not None and year not in self.replace_years:
            return "merge"
        if not self.replace_all and self.replace_years is None:
            return "merge"
        return "env" if self.replace_env is not None else "full"


def resolve_root(root: str | Path | None = None) -> Path:
    """Resolve the ogprod data root: explicit arg, ``$OGPROD_DATA``, XDG data dir."""
    if root is not None:
        return Path(root).expanduser()
    if env := os.environ.get(_ENV_VAR):
        return Path(env).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
    return Path(data_home) / "ogprod"


def store_dir(root: str | Path | None = None) -> Path:
    """Path to the canonical Layer-1 Parquet/GeoParquet store directory."""
    return resolve_root(root) / "store"


def _manifest_path(root: Path) -> Path:
    return store_dir(root) / "manifest.json"


def _validate_source_segment(source: str) -> str:
    if not source or source in {".", ".."} or any(ch in source for ch in ("/", "\\", "\x00")):
        raise ValueError(f"invalid source name for store path: {source!r}")
    return source


def _unique_temp_path(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    return Path(tmp_name)


def _partition_path(root: Path, source: str, year: int) -> Path:
    safe_source = _validate_source_segment(source)
    return (
        store_dir(root) / "production" / f"source={safe_source}" / f"year={year}" / "data.parquet"
    )


def _geo_path(root: Path, kind: schema.GeoKind, source: str) -> Path:
    safe_source = _validate_source_segment(source)
    return store_dir(root) / "geo" / kind.value / f"{safe_source}.parquet"


def load_manifest(root: str | Path | None = None) -> dict[str, Any]:
    """Load ``store/manifest.json`` (or an empty template if absent)."""
    path = _manifest_path(resolve_root(root))
    if not path.exists():
        return {
            "schema_version": _MANIFEST_VERSION,
            "units": dict(schema.RATE_UNITS),
            "sources": {},
        }
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(manifest: dict[str, Any], root: str | Path | None = None) -> Path:
    """Atomically write ``store/manifest.json``."""
    path = _manifest_path(resolve_root(root))
    tmp = _unique_temp_path(path)
    try:
        tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _atomic_write_parquet(table: pa.Table, path: Path) -> None:
    tmp = _unique_temp_path(path)
    try:
        pq.write_table(
            table,
            tmp,
            row_group_size=_PARQUET_ROW_GROUP_SIZE,
            compression="zstd",
            compression_level=6,
            use_dictionary=True,
            write_statistics=True,
        )
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _merge_partition(existing: pa.Table, incoming: pa.Table) -> pa.Table:
    """Upsert ``incoming`` into ``existing`` by entity-period (evicts changed field/facility)."""
    key_cols = list(_ENTITY_PERIOD_KEY)
    incoming_keys = incoming.select(key_cols).to_pandas()
    existing_keys = existing.select(key_cols).to_pandas()

    inc_idx = pd.MultiIndex.from_frame(incoming_keys)
    ext_idx = pd.MultiIndex.from_frame(existing_keys)
    keep_mask = ~ext_idx.isin(inc_idx)

    if keep_mask.all():
        merged = pa.concat_tables([existing, incoming])
    elif not keep_mask.any():
        merged = incoming
    else:
        kept = existing.filter(pa.array(keep_mask))
        merged = pa.concat_tables([kept, incoming])
    schema.check_entity_type_rate_overlap(merged)
    return _sort_production(merged)


def _replace_env_partition(existing: pa.Table, incoming: pa.Table, env: str) -> pa.Table:
    """Replace rows for ``env`` in ``existing`` with ``incoming``, preserving other environments."""
    env_series = existing.column("environment").to_pandas()
    keep_other_env = env_series.isna() | (env_series != env)
    if not keep_other_env.any():
        return _sort_production(incoming)
    kept = existing.filter(pa.array(keep_other_env.to_numpy()))
    return _merge_partition(kept, incoming)


def _sort_production(table: pa.Table) -> pa.Table:
    order = [
        ("entity_type", "ascending"),
        ("entity_id", "ascending"),
        ("field_id", "ascending"),
        ("facility_id", "ascending"),
        ("period", "ascending"),
    ]
    return table.sort_by(order)


def _staged_partition_path(staging_dir: Path, source: str, year: int) -> Path:
    safe_source = _validate_source_segment(source)
    return staging_dir / f"source={safe_source}" / f"year={year}" / "data.parquet"


def _merge_target_partition(
    part: pa.Table,
    *,
    live_path: Path,
    dest_path: Path,
    year: int,
    replace: bool,
    policy: _ReplacementPolicy | None,
) -> pa.Table:
    if dest_path != live_path and dest_path.exists():
        return _merge_partition(pq.read_table(dest_path), part)
    mode: Literal["full", "env", "merge"] = (
        "full" if replace else (policy.mode_for_year(year) if policy is not None else "merge")
    )
    if mode == "full" or not live_path.exists():
        return _sort_production(part)
    if mode == "env":
        assert policy is not None
        assert policy.replace_env is not None
        return _replace_env_partition(pq.read_table(live_path), part, policy.replace_env)
    return _merge_partition(pq.read_table(live_path), part)


def _write_production_parts(
    table: pa.Table,
    root: str | Path | None = None,
    *,
    replace: bool = False,
    policy: _ReplacementPolicy | None = None,
    staging_dir: Path | None = None,
    staged_map: dict[Path, Path] | None = None,
) -> list[Path]:
    validated = schema.validate_production(table)
    if validated.num_rows == 0:
        return []
    base_root = resolve_root(root)
    row_keys = [
        (src, period.year)
        for src, period in zip(
            validated.column("source").to_pylist(),
            validated.column("period").to_pylist(),
            strict=True,
        )
    ]
    indices_by_part: dict[tuple[str, int], list[int]] = {}
    for idx, pair in enumerate(row_keys):
        indices_by_part.setdefault(pair, []).append(idx)

    written: list[Path] = []
    for (src, year), indices in sorted(indices_by_part.items()):
        part = validated.take(indices)
        live_path = _partition_path(base_root, src, year)
        dest_path = (
            _staged_partition_path(staging_dir, src, year) if staging_dir is not None else live_path
        )
        merged = _merge_target_partition(
            part,
            live_path=live_path,
            dest_path=dest_path,
            year=year,
            replace=replace,
            policy=policy,
        )
        _atomic_write_parquet(merged, dest_path)
        if staged_map is not None:
            staged_map[live_path] = dest_path
        written.append(live_path)
    return written


def write_production(
    table: pa.Table,
    root: str | Path | None = None,
    *,
    replace: bool = False,
) -> list[Path]:
    """Atomically upsert (or replace) a validated production Arrow table by ``(source, year)``."""
    return _write_production_parts(table, root=root, replace=replace)


def combine_tables(tables: Sequence[pa.Table]) -> pa.Table:
    """Concatenate validated tables, keeping the latest table's rows per entity-period key."""
    non_empty = [schema.validate_production(t) for t in tables if t.num_rows > 0]
    if not non_empty:
        return schema.empty_production()
    if len(non_empty) == 1:
        return non_empty[0]
    combined = pa.concat_tables(non_empty)
    key_frame = combined.select(list(_ENTITY_PERIOD_KEY)).to_pandas()
    batch_ids = [idx for idx, tbl in enumerate(non_empty) for _ in range(tbl.num_rows)]
    key_frame["_batch"] = batch_ids
    max_batch = key_frame.groupby(list(_ENTITY_PERIOD_KEY), sort=False)["_batch"].transform("max")
    keep_mask = key_frame["_batch"] == max_batch
    result = combined if keep_mask.all() else combined.filter(pa.array(keep_mask.to_numpy()))
    schema.check_entity_type_rate_overlap(result)
    return result


def write_geo(
    gdf: gpd.GeoDataFrame,
    kind: schema.GeoKind,
    root: str | Path | None = None,
    *,
    crs: str | None = None,
) -> list[Path]:
    """Replace each source's GeoParquet 1.1 file for ``kind``."""
    base_root = resolve_root(root)
    written: list[Path] = []
    if len(gdf) == 0:
        return written
    if "source" not in gdf.columns:
        raise schema.SchemaError(f"missing {kind.value} column: 'source'")
    cleaned_source = gdf["source"].astype("string").str.strip()
    if gdf["source"].isna().any() or (cleaned_source == "").any():
        raise schema.SchemaError(f"{kind.value}: 'source' must not be null or empty")
    for src, group in gdf.groupby(cleaned_source, sort=True, dropna=False):
        path = _geo_path(base_root, kind, str(src))
        sub = gpd.GeoDataFrame(group, geometry="geometry", crs=gdf.crs)
        geo.write_geoparquet(sub, path, kind, crs=crs)
        written.append(path)
    return written


def load_geo(
    kind: schema.GeoKind,
    *,
    source: str | None = None,
    root: str | Path | None = None,
) -> gpd.GeoDataFrame:
    """Load one geospatial table (``fields``, ``facilities``, or ``wells``)."""
    folder = store_dir(root) / "geo" / kind.value
    if source is not None:
        safe_source = _validate_source_segment(source)
        files = [folder / f"{safe_source}.parquet"]
    elif folder.exists():
        files = sorted(folder.glob("*.parquet"))
    else:
        files = []
    existing = [f for f in files if f.exists()]
    if not existing:
        return schema.empty_geo(kind)
    frames = [geo.read_geoparquet(f) for f in existing]
    if len(frames) == 1:
        return frames[0]
    combined = pd.concat(frames, ignore_index=True)
    return gpd.GeoDataFrame(combined, geometry="geometry", crs=schema.GEO_CRS)


def _source_dirs(prod_dir: Path, source: str | Iterable[str] | None) -> list[Path]:
    names = _normalize_filter_values(source)
    if names is None:
        return sorted(prod_dir.glob("source=*"))
    return [
        prod_dir / f"source={_validate_source_segment(s)}" for s in sorted(dict.fromkeys(names))
    ]


def _production_files(
    root: Path,
    source: str | Iterable[str] | None,
    start: date | None,
    end: date | None,
) -> list[Path]:
    prod_dir = store_dir(root) / "production"
    if not prod_dir.exists():
        return []
    files: list[Path] = []
    for src_dir in _source_dirs(prod_dir, source):
        if not src_dir.exists():
            continue
        for yr_dir in sorted(src_dir.glob("year=*")):
            year = int(yr_dir.name.split("=", 1)[1])
            if start is not None and year < start.year:
                continue
            if end is not None and year > end.year:
                continue
            data_file = yr_dir / "data.parquet"
            if data_file.exists():
                files.append(data_file)
    return files


def _parse_date(value: str | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = value.strip()
    if len(text) == 7 and text[4] == "-":
        text = f"{text}-01"
    return date.fromisoformat(text)


def _normalize_filter_values(value: str | Iterable[str] | None) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def _empty_production_df() -> pd.DataFrame:
    df = schema.empty_production().to_pandas()
    df["period"] = df["period"].astype("datetime64[us]")
    return df


def load_production(
    *,
    source: str | Iterable[str] | None = None,
    entity_type: str | Iterable[str] | None = None,
    entity_id: str | Iterable[str] | None = None,
    field_id: str | Iterable[str] | None = None,
    facility_id: str | Iterable[str] | None = None,
    basin: str | Iterable[str] | None = None,
    region: str | Iterable[str] | None = None,
    environment: str | Iterable[str] | None = None,
    start: str | date | None = None,
    end: str | date | None = None,
    root: str | Path | None = None,
) -> pd.DataFrame:
    """Query production/injection rates from the Parquet store using DuckDB pushdown."""
    start_d = _parse_date(start)
    end_d = _parse_date(end)
    source_vals = _normalize_filter_values(source)
    files = _production_files(resolve_root(root), source_vals, start_d, end_d)
    if not files:
        return _empty_production_df()

    filters: dict[str, list[str] | None] = {
        "source": source_vals,
        "entity_type": _normalize_filter_values(entity_type),
        "entity_id": _normalize_filter_values(entity_id),
        "field_id": _normalize_filter_values(field_id),
        "facility_id": _normalize_filter_values(facility_id),
        "basin": _normalize_filter_values(basin),
        "region": _normalize_filter_values(region),
        "environment": _normalize_filter_values(environment),
    }
    if any(vals is not None and len(vals) == 0 for vals in filters.values()):
        return _empty_production_df()

    with duckdb.connect() as con:
        rel = con.read_parquet([str(f) for f in files])
        return _execute_filtered_production(rel, filters, start_d, end_d)


def _execute_filtered_production(
    rel: duckdb.DuckDBPyRelation,
    filters: dict[str, list[str] | None],
    start_d: date | None,
    end_d: date | None,
) -> pd.DataFrame:
    expr: duckdb.Expression | None = None
    for col, vals in filters.items():
        if vals is None:
            continue
        cond = ColumnExpression(col).isin(*[ConstantExpression(v) for v in vals])
        expr = cond if expr is None else (expr & cond)
    if start_d is not None:
        cond = ColumnExpression("period") >= ConstantExpression(start_d)
        expr = cond if expr is None else (expr & cond)
    if end_d is not None:
        cond = ColumnExpression("period") <= ConstantExpression(end_d)
        expr = cond if expr is None else (expr & cond)
    if expr is not None:
        rel = rel.filter(expr)
    df = rel.order("source, entity_type, entity_id, field_id, facility_id, period").df()
    if df.empty:
        df["period"] = df["period"].astype("datetime64[us]")
    return df


def _register_store_views(con: duckdb.DuckDBPyConnection, root: Path) -> None:
    prod_files = _production_files(root, None, None, None)
    if prod_files:
        con.register("production", con.read_parquet([str(f) for f in prod_files]))
    else:
        con.register("production", schema.empty_production())

    for kind in schema.GeoKind:
        folder = store_dir(root) / "geo" / kind.value
        geo_files = sorted(folder.glob("*.parquet")) if folder.exists() else []
        if geo_files:
            con.register(kind.value, con.read_parquet([str(f) for f in geo_files]))
        else:
            con.register(kind.value, schema.empty_geo(kind).drop(columns=["geometry"]))


def sql(query: str, root: str | Path | None = None) -> pd.DataFrame:
    """Run a DuckDB SQL query over ``production``, ``fields``, ``facilities``, and ``wells``."""
    base_root = resolve_root(root)
    with duckdb.connect() as con:
        _register_store_views(con, base_root)
        return con.execute(query).df()


@dataclass(frozen=True)
class IngestSummary:
    """Summary of one :meth:`Store.ingest` run."""

    source: str
    files_ingested: int
    files_skipped: int
    production_rows: int
    partitions: tuple[Path, ...]
    geo_counts: dict[str, int]
    unreadable_files: dict[str, str] = field(default_factory=dict)


def _describe_errors(errors: dict[str, str]) -> str:
    return "; ".join(f"{name} ({msg})" for name, msg in sorted(errors.items()))


class PartialIngestError(RuntimeError):
    """Production was saved, but some of what the publisher offers could not be.

    ``summary`` describes what was saved, and its ``unreadable_files`` maps each skipped
    production file to its error. ``errors`` maps each failed geospatial layer to its error.
    Rows and layers already stored for the failed parts are kept.
    """

    def __init__(self, summary: IngestSummary, errors: dict[str, str] | None = None) -> None:
        self.summary = summary
        self.errors = errors or {}
        problems = [
            f"{label} failed: {_describe_errors(failed)}"
            for label, failed in (
                ("production file(s)", summary.unreadable_files),
                ("geo layer(s)", self.errors),
            )
            if failed
        ]
        super().__init__(
            f"{summary.source}: {summary.production_rows:,} production rows saved, "
            f"but {' and '.join(problems)}"
        )


class GeoIngestError(PartialIngestError):
    """Production was saved, but one or more geospatial layers could not be refreshed."""


def _safe_remote_dest(work_dir: Path, remote_key: str) -> Path:
    if not remote_key or "\\" in remote_key or "\x00" in remote_key:
        raise ValueError(f"unsafe remote file key: {remote_key!r}")
    key_path = Path(remote_key)
    if key_path.is_absolute() or any(part in {"", ".", ".."} for part in key_path.parts):
        raise ValueError(f"unsafe remote file key: {remote_key!r}")
    root_resolved = work_dir.resolve()
    dest = (root_resolved / key_path).resolve()
    if not dest.is_relative_to(root_resolved):
        raise ValueError(f"remote file key escapes work directory: {remote_key!r}")
    return work_dir / key_path


def _should_skip_remote(
    remote: base.RemoteFile,
    recorded_files: dict[str, Any],
    *,
    refresh: bool,
    current_year: int,
) -> bool:
    if refresh or remote.key not in recorded_files:
        return False
    return remote.year_max is not None and remote.year_max < current_year - 1


def _normalize_env_option(options: dict[str, Any]) -> str | None:
    env_raw = options.get("environment")
    if env_raw is None:
        return None
    return base.normalize_environment_filter(str(env_raw), "store", aliases=_ENV_ALIASES)


def _filter_table_environment(table: pa.Table, env_filter: str) -> pa.Table:
    if table.num_rows == 0:
        return table
    env_col = table.column("environment")
    if env_col.null_count == table.num_rows:
        raise ValueError(
            "source production rows have no environment attribute; cannot filter by environment"
        )
    mask = pa.array([val == env_filter for val in env_col.to_pylist()], type=pa.bool_())
    return table.filter(mask)


def _resolve_replacement_policy(
    *,
    remotes: Sequence[base.RemoteFile],
    recorded: dict[str, Any],
    refresh: bool,
    years: list[int] | None,
    options: dict[str, Any],
    current_year: int,
) -> _ReplacementPolicy:
    """Decide which years (or environment slices) can be cleanly replaced without data loss."""
    replace_env = _normalize_env_option(options)
    skipped = [
        r
        for r in remotes
        if _should_skip_remote(r, recorded, refresh=refresh, current_year=current_year)
    ]
    if any(r.year_min is None or r.year_max is None for r in skipped):
        return _ReplacementPolicy()

    blocked = frozenset(
        y
        for r in skipped
        if r.year_min is not None and r.year_max is not None
        for y in range(r.year_min, r.year_max + 1)
    )
    if years is not None:
        return _ReplacementPolicy(
            replace_years=frozenset(years) - blocked,
            blocked_years=blocked,
            replace_env=replace_env,
        )
    if options.get("recent"):
        return _ReplacementPolicy(
            replace_years=frozenset({current_year - 1, current_year}) - blocked,
            blocked_years=blocked,
            replace_env=replace_env,
        )
    return _ReplacementPolicy(
        replace_all=True,
        blocked_years=blocked,
        replace_env=replace_env,
    )


def _promote_staged_partitions(staged_map: dict[Path, Path]) -> None:
    for live_path, staged_path in sorted(staged_map.items()):
        live_path.parent.mkdir(parents=True, exist_ok=True)
        staged_path.replace(live_path)


def _restore_stored_rows(
    unreadable: Sequence[base.RemoteFile], staged_map: dict[Path, Path]
) -> None:
    """Merge stored rows back into staged partitions that an unreadable file may cover."""
    for live_path, staged_path in staged_map.items():
        year = int(live_path.parent.name.removeprefix("year="))
        covered = any(
            (r.year_min is None or r.year_min <= year)
            and (r.year_max is None or year <= r.year_max)
            for r in unreadable
        )
        if covered and live_path.exists():
            merged = _merge_partition(pq.read_table(live_path), pq.read_table(staged_path))
            _atomic_write_parquet(merged, staged_path)


def _discover_for_years(
    connector: base.Source,
    http: httpx2.Client,
    years: list[int] | None,
    options: dict[str, Any],
) -> list[base.RemoteFile]:
    if years is None:
        return connector.discover_production(client=http, year=None, **options)
    seen: set[str] = set()
    remotes: list[base.RemoteFile] = []
    for y in years:
        for remote in connector.discover_production(client=http, year=y, **options):
            if remote.key not in seen:
                seen.add(remote.key)
                remotes.append(remote)
    return remotes


def _validate_ingest_args(
    *,
    origin: str,
    files: Sequence[str | Path] | None,
    year: int | Iterable[int] | None,
    mirror: str | None,
    revision: str | None,
    options: dict[str, Any],
) -> None:
    if files is not None and (year is not None or options):
        raise TypeError("omit fetch filters when ingesting local files=")
    if origin not in {"mirror", "publisher"}:
        raise ValueError(f"origin must be 'mirror' or 'publisher', got {origin!r}")
    if origin == "mirror" and files is None:
        return
    bad = [name for name, val in (("mirror", mirror), ("revision", revision)) if val is not None]
    if bad:
        mode = "local files=" if files is not None else "origin='publisher'"
        raise ValueError(f"options {bad} are only supported with origin='mirror', not {mode}")


class Store:
    """Primary interface to ogprod's local Parquet/GeoParquet store."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = resolve_root(root)

    def __repr__(self) -> str:
        return f"Store({str(self.root)!r})"

    def manifest(self) -> dict[str, Any]:
        """Return the current store manifest."""
        return load_manifest(self.root)

    def ingest(
        self,
        source: str,
        *,
        year: int | Iterable[int] | None = None,
        origin: Literal["mirror", "publisher"] = "mirror",
        mirror: str | None = None,
        revision: str | None = None,
        refresh: bool = False,
        geo_layers: bool = True,
        keep_raw: bool = False,
        files: Sequence[str | Path] | None = None,
        client: httpx2.Client | None = None,
        mirror_manifest: dict[str, Any] | None = None,
        **options: Any,
    ) -> IngestSummary:
        """Download, normalize, or mirror-sync a source's production and spatial tables.

        After saving everything else, raises :class:`GeoIngestError` when a publisher's
        geospatial layer fails, or :class:`PartialIngestError` when only production files
        were unreadable.
        """
        connector = sources.get(source)
        _validate_ingest_args(
            origin=origin,
            files=files,
            year=year,
            mirror=mirror,
            revision=revision,
            options=options,
        )

        manifest = load_manifest(self.root)
        src_entry = manifest.setdefault("sources", {}).setdefault(source, {"files": {}})
        src_entry["country"] = connector.country
        src_entry["country_code"] = connector.country_code
        src_entry["publisher"] = connector.publisher
        src_entry["docs_url"] = connector.docs_url

        if files is None and origin == "mirror":
            return self._ingest_from_mirror(
                source=source,
                manifest=manifest,
                src_entry=src_entry,
                year=year,
                mirror_spec=mirror,
                revision=revision if revision is not None else "main",
                geo_layers=geo_layers,
                refresh=refresh,
                keep_raw=keep_raw,
                client=client,
                mirror_manifest=mirror_manifest,
                options=options,
            )

        unreadable: dict[str, str] = {}
        with tempfile.TemporaryDirectory(prefix="ogprod-") as tmp:
            work_dir = (self.root / "raw" / source) if keep_raw else Path(tmp)
            ingested, skipped, rows, partitions = self._ingest_production_layer(
                connector,
                work_dir=work_dir,
                src_entry=src_entry,
                year=year,
                refresh=refresh,
                files=files,
                client=client,
                options=options,
                unreadable=unreadable,
            )
            geo_counts, geo_errors = (
                self._ingest_geo_layers(connector, work_dir, refresh=refresh, client=client)
                if geo_layers
                else ({}, {})
            )

        src_entry["updated_at"] = datetime.now(tz=UTC).isoformat()
        save_manifest(manifest, self.root)
        summary = IngestSummary(
            source=source,
            files_ingested=ingested,
            files_skipped=skipped,
            production_rows=rows,
            partitions=tuple(dict.fromkeys(partitions)),
            geo_counts=geo_counts,
            unreadable_files=unreadable,
        )
        if geo_errors:
            raise GeoIngestError(summary, geo_errors)
        if unreadable:
            raise PartialIngestError(summary)
        return summary

    def _ingest_from_mirror(
        self,
        *,
        source: str,
        manifest: dict[str, Any],
        src_entry: dict[str, Any],
        year: int | Iterable[int] | None,
        mirror_spec: str | None,
        revision: str,
        geo_layers: bool,
        refresh: bool,
        keep_raw: bool,
        client: httpx2.Client | None,
        mirror_manifest: dict[str, Any] | None,
        options: dict[str, Any],
    ) -> IngestSummary:
        if keep_raw or options:
            unsupported = sorted((*options, *(["keep_raw"] if keep_raw else [])))
            raise ValueError(
                f"options {unsupported} are only supported with origin='publisher', "
                "not origin='mirror'"
            )
        result = mirror_mod.sync_source(
            source,
            store_dir(self.root),
            year=year,
            mirror=mirror_spec,
            revision=revision,
            geo_layers=geo_layers,
            refresh=refresh,
            client=client,
            manifest=mirror_manifest,
        )
        src_entry["mirror"] = result.mirror
        src_entry["revision"] = result.revision
        src_entry["updated_at"] = datetime.now(tz=UTC).isoformat()
        save_manifest(manifest, self.root)
        return IngestSummary(
            source=source,
            files_ingested=result.files_downloaded,
            files_skipped=result.files_skipped,
            production_rows=result.production_rows,
            partitions=result.partitions,
            geo_counts=result.geo_counts,
        )

    def _ingest_production_layer(
        self,
        connector: base.Source,
        *,
        work_dir: Path,
        src_entry: dict[str, Any],
        year: int | Iterable[int] | None,
        refresh: bool,
        files: Sequence[str | Path] | None,
        client: httpx2.Client | None,
        options: dict[str, Any],
        unreadable: dict[str, str],
    ) -> tuple[int, int, int, list[Path]]:
        prod_root = store_dir(self.root) / "production"
        prod_root.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(dir=prod_root, prefix=".staging-"))
        staged_map: dict[Path, Path] = {}
        try:
            if files is not None:
                result = self._ingest_local_files(
                    connector,
                    [Path(f) for f in files],
                    staging_dir=staging_dir,
                    staged_map=staged_map,
                )
            else:
                years = mirror_mod.normalize_years(year)
                current_year = datetime.now(tz=UTC).year
                recorded = src_entry.setdefault("files", {})
                with base.open_client(client) as http:
                    remotes = _discover_for_years(connector, http, years, options)
                    policy = _resolve_replacement_policy(
                        remotes=remotes,
                        recorded=recorded,
                        refresh=refresh,
                        years=years,
                        options=options,
                        current_year=current_year,
                    )
                    env_filter = _normalize_env_option(options)
                    result = self._ingest_remote_files(
                        connector,
                        remotes,
                        http=http,
                        work_dir=work_dir / "production",
                        recorded=recorded,
                        refresh=refresh,
                        current_year=current_year,
                        policy=policy,
                        env_filter=env_filter,
                        staging_dir=staging_dir,
                        staged_map=staged_map,
                        unreadable=unreadable,
                    )
            _promote_staged_partitions(staged_map)
            return result
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    def _ingest_local_files(
        self,
        connector: base.Source,
        paths: list[Path],
        *,
        staging_dir: Path | None = None,
        staged_map: dict[Path, Path] | None = None,
    ) -> tuple[int, int, int, list[Path]]:
        batch: list[pa.Table] = []
        rows = 0
        partitions: list[Path] = []
        for path in paths:
            table = connector.parse_production(path)
            batch.append(table)
            if sum(t.num_rows for t in batch) >= _BATCH_ROWS:
                rows, partitions = self._flush_batch(
                    batch, rows, partitions, staging_dir=staging_dir, staged_map=staged_map
                )
                batch = []
        if batch:
            rows, partitions = self._flush_batch(
                batch, rows, partitions, staging_dir=staging_dir, staged_map=staged_map
            )
        return len(paths), 0, rows, partitions

    def _ingest_remote_files(
        self,
        connector: base.Source,
        remotes: list[base.RemoteFile],
        *,
        http: httpx2.Client,
        work_dir: Path,
        recorded: dict[str, Any],
        refresh: bool,
        current_year: int,
        policy: _ReplacementPolicy,
        env_filter: str | None = None,
        staging_dir: Path,
        staged_map: dict[Path, Path],
        unreadable: dict[str, str],
    ) -> tuple[int, int, int, list[Path]]:
        ingested = 0
        skipped = 0
        rows = 0
        partitions: list[Path] = []
        batch: list[pa.Table] = []
        pending_records: dict[str, dict[str, Any]] = {}
        failures: list[tuple[base.RemoteFile, base.UnreadableFileError]] = []

        for remote in remotes:
            if _should_skip_remote(remote, recorded, refresh=refresh, current_year=current_year):
                skipped += 1
                continue
            dest = _safe_remote_dest(work_dir, remote.key)
            dl = connector.fetch_production(remote, dest, client=http)
            try:
                table = connector.parse_production(dl.path)
            except base.UnreadableFileError as err:
                failures.append((remote, err))
                continue
            if env_filter is not None:
                table = _filter_table_environment(table, env_filter)
            batch.append(table)
            pending_records[remote.key] = {
                "url": dl.url,
                "sha256": dl.sha256,
                "bytes": dl.size_bytes,
                "ingested_at": datetime.now(tz=UTC).isoformat(),
            }
            ingested += 1
            if sum(t.num_rows for t in batch) >= _BATCH_ROWS:
                rows, partitions = self._flush_batch(
                    batch,
                    rows,
                    partitions,
                    policy=policy,
                    staging_dir=staging_dir,
                    staged_map=staged_map,
                )
                batch = []
        if batch:
            rows, partitions = self._flush_batch(
                batch,
                rows,
                partitions,
                policy=policy,
                staging_dir=staging_dir,
                staged_map=staged_map,
            )
        if failures and not ingested:
            raise failures[0][1]
        _restore_stored_rows([remote for remote, _ in failures], staged_map)
        unreadable.update({r.key: f"{type(err).__name__}: {err}" for r, err in failures})
        recorded.update(pending_records)
        return ingested, skipped, rows, partitions

    def _flush_batch(
        self,
        batch: list[pa.Table],
        rows: int,
        partitions: list[Path],
        *,
        policy: _ReplacementPolicy | None = None,
        staging_dir: Path | None = None,
        staged_map: dict[Path, Path] | None = None,
    ) -> tuple[int, list[Path]]:
        combined = combine_tables(batch)
        partitions.extend(
            _write_production_parts(
                combined,
                root=self.root,
                policy=policy,
                staging_dir=staging_dir,
                staged_map=staged_map,
            )
        )
        return rows + combined.num_rows, partitions

    def _ingest_geo_layers(
        self,
        connector: base.Source,
        work_dir: Path,
        *,
        refresh: bool,
        client: httpx2.Client | None,
    ) -> tuple[dict[str, int], dict[str, str]]:
        counts: dict[str, int] = {}
        errors: dict[str, str] = {}
        with base.open_client(client) as http:
            for kind in schema.GeoKind:
                target = _geo_path(self.root, kind, connector.name)
                if target.exists() and not refresh:
                    continue
                try:
                    count = self._ingest_geo_layer(connector, kind, work_dir, client=http)
                except Exception as err:
                    errors[kind.value] = f"{type(err).__name__}: {err}"
                    continue
                if count is not None:
                    counts[kind.value] = count
        return counts, errors

    def _ingest_geo_layer(
        self,
        connector: base.Source,
        kind: schema.GeoKind,
        work_dir: Path,
        *,
        client: httpx2.Client,
    ) -> int | None:
        try:
            downloads = connector.fetch_geo(kind, work_dir / "geo" / kind.value, client=client)
        except NotImplementedError:
            return None
        if not downloads:
            return None
        gdf = connector.parse_geo(kind, [d.path for d in downloads])
        write_geo(gdf, kind, root=self.root)
        return len(gdf)

    def production(
        self,
        *,
        source: str | Iterable[str] | None = None,
        entity_type: str | Iterable[str] | None = None,
        entity_id: str | Iterable[str] | None = None,
        field_id: str | Iterable[str] | None = None,
        facility_id: str | Iterable[str] | None = None,
        basin: str | Iterable[str] | None = None,
        region: str | Iterable[str] | None = None,
        environment: str | Iterable[str] | None = None,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> pd.DataFrame:
        """Query canonical production/injection rates."""
        return load_production(
            source=source,
            entity_type=entity_type,
            entity_id=entity_id,
            field_id=field_id,
            facility_id=facility_id,
            basin=basin,
            region=region,
            environment=environment,
            start=start,
            end=end,
            root=self.root,
        )

    def fields(self, *, source: str | None = None) -> gpd.GeoDataFrame:
        """Load field polygon GeoParquet table."""
        return load_geo(schema.GeoKind.FIELDS, source=source, root=self.root)

    def facilities(self, *, source: str | None = None) -> gpd.GeoDataFrame:
        """Load facility (platform/FPSO) point GeoParquet table."""
        return load_geo(schema.GeoKind.FACILITIES, source=source, root=self.root)

    def wells(self, *, source: str | None = None) -> gpd.GeoDataFrame:
        """Load well point GeoParquet table."""
        return load_geo(schema.GeoKind.WELLS, source=source, root=self.root)

    def sql(self, query: str) -> pd.DataFrame:
        """Run a DuckDB SQL query over ``production``, ``fields``, ``facilities``, and ``wells``."""
        return sql(query, root=self.root)

    def coverage(self) -> pd.DataFrame:
        """Summarize production rows, periods, and spatial entity counts per source."""
        return self.sql(
            """
            WITH p AS (
                SELECT source,
                       count(*) AS rows,
                       count(DISTINCT entity_id) AS entities,
                       min(period) AS first_period,
                       max(period) AS last_period
                FROM production
                GROUP BY source
            ),
            f AS (SELECT source, count(*) AS fields FROM fields GROUP BY source),
            fac AS (SELECT source, count(*) AS facilities FROM facilities GROUP BY source),
            w AS (SELECT source, count(*) AS wells FROM wells GROUP BY source)
            SELECT coalesce(p.source, f.source, fac.source, w.source) AS source,
                   coalesce(p.rows, 0) AS rows,
                   coalesce(p.entities, 0) AS producing_entities,
                   p.first_period,
                   p.last_period,
                   coalesce(f.fields, 0) AS fields,
                   coalesce(fac.facilities, 0) AS facilities,
                   coalesce(w.wells, 0) AS wells
            FROM p
            FULL OUTER JOIN f ON p.source = f.source
            FULL OUTER JOIN fac ON coalesce(p.source, f.source) = fac.source
            FULL OUTER JOIN w ON coalesce(p.source, f.source, fac.source) = w.source
            ORDER BY 1
            """
        )

    def audit(
        self,
        *,
        source: str | None = None,
        reference_date: date | None = None,
        stale_months: int = 6,
    ) -> AuditReport:
        """Audit stored Parquet and GeoParquet tables for data-quality issues."""
        from ogprod.audit import audit_store

        return audit_store(
            self.root,
            source=source,
            reference_date=reference_date,
            stale_months=stale_months,
        )
