"""Local DuckDB-backed HTTP server for the ogprod web explorer.

Serves the compiled static frontend (bundled in ``ogprod/_web`` or built in
``site/dist``) alongside live JSON endpoints computed directly from a local
:class:`ogprod.Store`. Cached responses invalidate automatically whenever files
under ``<data-dir>/store/`` change on disk.
"""

from __future__ import annotations

import json
import mimetypes
import shutil
import tempfile
import threading
import webbrowser
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import duckdb
import geopandas as gpd

from ogprod import export_web, llms_txt, mirror, store

_FIELD_SOURCE_MONTHLY_SQL = """
SELECT p.field_id,
       p.period,
       SUM(CAST(p.oil_prod AS DOUBLE)) AS oil_prod,
       SUM(CAST(p.condensate_prod AS DOUBLE)) AS condensate_prod,
       SUM(CAST(p.ngl_prod AS DOUBLE)) AS ngl_prod,
       SUM(CAST(p.gas_prod AS DOUBLE)) AS gas_prod,
       SUM(CAST(p.water_prod AS DOUBLE)) AS water_prod,
       SUM(CAST(p.water_inj AS DOUBLE)) AS water_inj,
       SUM(CAST(p.gas_inj AS DOUBLE)) AS gas_inj,
       SUM(CAST(p.co2_inj AS DOUBLE)) AS co2_inj
FROM production p
WHERE p.source = ? AND p.field_id <> ''
GROUP BY p.field_id, p.period
ORDER BY p.field_id, p.period
"""

_FACILITY_SOURCE_MONTHLY_SQL = """
SELECT p.facility_id,
       p.period,
       SUM(CAST(p.oil_prod AS DOUBLE)) AS oil_prod,
       SUM(CAST(p.condensate_prod AS DOUBLE)) AS condensate_prod,
       SUM(CAST(p.ngl_prod AS DOUBLE)) AS ngl_prod,
       SUM(CAST(p.gas_prod AS DOUBLE)) AS gas_prod,
       SUM(CAST(p.water_prod AS DOUBLE)) AS water_prod,
       SUM(CAST(p.water_inj AS DOUBLE)) AS water_inj,
       SUM(CAST(p.gas_inj AS DOUBLE)) AS gas_inj,
       SUM(CAST(p.co2_inj AS DOUBLE)) AS co2_inj,
       CASE WHEN max(CAST(f.oil_capacity_bpd AS DOUBLE)) > 0
            THEN SUM(CAST(p.oil_prod AS DOUBLE)) / max(CAST(f.oil_capacity_bpd AS DOUBLE))
            ELSE NULL END AS oil_utilization
FROM production p
LEFT JOIN facilities f
       ON p.source = f.source AND p.facility_id = f.facility_id
WHERE p.source = ? AND p.facility_id <> ''
GROUP BY p.facility_id, p.period
ORDER BY p.facility_id, p.period
"""

_WELL_MONTHLY_SQL = """
SELECT period,
       SUM(CAST(oil_prod AS DOUBLE)) AS oil_prod,
       SUM(CAST(condensate_prod AS DOUBLE)) AS condensate_prod,
       SUM(CAST(ngl_prod AS DOUBLE)) AS ngl_prod,
       SUM(CAST(gas_prod AS DOUBLE)) AS gas_prod,
       SUM(CAST(water_prod AS DOUBLE)) AS water_prod,
       SUM(CAST(water_inj AS DOUBLE)) AS water_inj,
       SUM(CAST(gas_inj AS DOUBLE)) AS gas_inj,
       SUM(CAST(co2_inj AS DOUBLE)) AS co2_inj
FROM production
WHERE source = ? AND entity_type = 'well' AND entity_id = ?
GROUP BY period
ORDER BY period
"""

_RANGE_CHUNK_BYTES = 64 * 1024

type StoreFingerprint = tuple[tuple[str, int, int], ...]


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


def resolve_site_dir(site_dir: str | Path | None = None) -> Path:
    """Locate compiled static web explorer assets (explicit, bundled, or repo checkout)."""
    if site_dir is not None:
        candidate = Path(site_dir).expanduser().resolve()
        if (candidate / "index.html").is_file():
            return candidate
        raise ValueError(f"site directory does not contain index.html: {candidate}")

    bundled = Path(str(files("ogprod").joinpath("_web")))
    if (bundled / "index.html").is_file():
        return bundled.resolve()

    repo_dist = Path(__file__).resolve().parents[2] / "site" / "dist"
    if (repo_dist / "index.html").is_file():
        return repo_dist.resolve()

    raise ValueError(
        "Built web explorer assets not found. Run 'just build-web' "
        "(or 'npm --prefix site run build') or pass --site-dir."
    )


def store_fingerprint(root: Path) -> StoreFingerprint:
    """Return a lightweight fingerprint of all manifest and Parquet files in the store."""
    base = store.store_dir(root)
    if not base.exists():
        return ()
    entries: list[tuple[str, int, int]] = []
    manifest = base / "manifest.json"
    if manifest.is_file():
        st = manifest.stat()
        entries.append(("manifest.json", st.st_mtime_ns, st.st_size))
    for path in sorted(base.rglob("*.parquet")):
        if not path.is_file():
            continue
        st = path.stat()
        entries.append((path.relative_to(base).as_posix(), st.st_mtime_ns, st.st_size))
    return tuple(entries)


def parse_byte_range(header: str, file_size: int) -> tuple[int, int] | None:
    """Parse an HTTP ``Range: bytes=...`` header into an inclusive ``(start, end)`` pair."""
    if file_size <= 0 or not header.startswith("bytes="):
        return None
    spec = header[len("bytes=") :].strip()
    if "," in spec or "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:
            suffix = int(end_s)
            if suffix <= 0:
                return None
            return max(0, file_size - suffix), file_size - 1
        start = int(start_s)
        end = file_size - 1 if not end_s else int(end_s)
    except ValueError:
        return None
    if start < 0 or start >= file_size or end < start:
        return None
    return start, min(end, file_size - 1)


def resolve_static_file(static_root: Path, url_path: str) -> Path | None:
    """Safely map a URL path to a file under ``static_root`` with SPA ``index.html`` fallback."""
    root = static_root.resolve()
    rel = unquote(url_path).lstrip("/")
    if "\x00" in rel:
        return None
    if not rel:
        index = root / "index.html"
        return index if index.is_file() else None

    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root):
        return None
    if candidate.is_file():
        return candidate
    if candidate.is_dir():
        index = candidate / "index.html"
        return index if index.is_file() else None
    if "." not in Path(rel).name:
        index = root / "index.html"
        return index if index.is_file() else None
    return None


@dataclass(frozen=True)
class _BaseBundle:
    meta: bytes
    country_monthly: bytes
    basin_monthly: bytes
    fields_summary: bytes
    facilities_summary: bytes
    llms_txt: bytes
    fields_summary_obj: list[dict[str, Any]]
    facilities_summary_obj: list[dict[str, Any]]
    fields_gdf: gpd.GeoDataFrame
    field_stats: dict[tuple[str, str], dict[str, Any]]
    wells_gdf: gpd.GeoDataFrame
    well_stats: dict[tuple[str, str], dict[str, Any]]


class LocalStoreData:
    """Live DuckDB-backed data provider with automatic cache invalidation on store changes."""

    def __init__(
        self,
        db: store.Store,
        *,
        site_url: str | None = None,
        tiles_path: Path | None = None,
    ) -> None:
        self._db = db
        self._site_url = site_url
        self._tiles_path = tiles_path
        self._lock = threading.Lock()
        self._fingerprint: StoreFingerprint | None = None
        self._base: _BaseBundle | None = None
        self._search_index: bytes | None = None
        self._fields_geojson: bytes | None = None
        self._wells_geojson: bytes | None = None
        self._field_shards: dict[str, bytes] = {}
        self._facility_shards: dict[str, bytes] = {}
        self._well_series: dict[tuple[str, str], bytes] = {}

    @property
    def tiles_path(self) -> Path | None:
        if self._tiles_path is not None and self._tiles_path.is_file():
            return self._tiles_path
        return None

    def _sync_fingerprint_locked(self) -> None:
        current = store_fingerprint(self._db.root)
        if current != self._fingerprint:
            self._fingerprint = current
            self._base = None
            self._search_index = None
            self._fields_geojson = None
            self._wells_geojson = None
            self._field_shards.clear()
            self._facility_shards.clear()
            self._well_series.clear()

    def _compute_base_bundle(self) -> _BaseBundle:
        fields_gdf = self._db.fields()
        fac_gdf = self._db.facilities()
        wells_gdf = self._db.wells()

        with duckdb.connect() as con:
            store._register_store_views(con, self._db.root)
            country_df = export_web._apply_country_gap_backfills(
                con.execute(export_web._COUNTRY_MONTHLY_SQL).df()
            )
            basin_df = export_web._mask_basin_known_gaps(
                con.execute(export_web._BASIN_MONTHLY_SQL).df()
            )
            stats = export_web._load_entity_stats(con)
            fields_summary = export_web._build_fields_summary(fields_gdf, stats["fields"])
            fac_summary = export_web._build_facilities_summary(fac_gdf, stats["facilities"])
            meta = export_web._build_meta(
                self._db,
                con,
                country_df=country_df,
                geo_frames=(fields_gdf, fac_gdf, wells_gdf),
                mirror_repo=mirror.resolve_mirror(None),
                revision="main",
                has_tiles=self.tiles_path is not None,
            )

        meta["local"] = True
        country_json: dict[str, list[dict[str, Any]]] = {}
        for rec in country_df.to_dict("records"):
            country_json.setdefault(str(rec["source"]), []).append(
                export_web._row_to_monthly_point(rec)
            )
        basin_json: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for rec in basin_df.to_dict("records"):
            basin_json.setdefault(str(rec["source"]), {}).setdefault(str(rec["basin"]), []).append(
                export_web._row_to_monthly_point(rec)
            )

        sample_field = (
            (str(fields_summary[0]["source"]), str(fields_summary[0]["field_id"]))
            if fields_summary
            else None
        )
        llms_content = llms_txt.render_llms_txt(
            meta,
            site_url=self._site_url,
            sample_field=sample_field,
        )
        return _BaseBundle(
            meta=_json_bytes(meta),
            country_monthly=_json_bytes(country_json),
            basin_monthly=_json_bytes(basin_json),
            fields_summary=_json_bytes(fields_summary),
            facilities_summary=_json_bytes(fac_summary),
            llms_txt=llms_content.encode("utf-8"),
            fields_summary_obj=fields_summary,
            facilities_summary_obj=fac_summary,
            fields_gdf=fields_gdf,
            field_stats=stats["fields"],
            wells_gdf=wells_gdf,
            well_stats=stats["wells"],
        )

    def _get_base_locked(self) -> _BaseBundle:
        self._sync_fingerprint_locked()
        if self._base is None:
            self._base = self._compute_base_bundle()
        return self._base

    def get_meta(self) -> bytes:
        with self._lock:
            return self._get_base_locked().meta

    def get_country_monthly(self) -> bytes:
        with self._lock:
            return self._get_base_locked().country_monthly

    def get_basin_monthly(self) -> bytes:
        with self._lock:
            return self._get_base_locked().basin_monthly

    def get_fields_summary(self) -> bytes:
        with self._lock:
            return self._get_base_locked().fields_summary

    def get_facilities_summary(self) -> bytes:
        with self._lock:
            return self._get_base_locked().facilities_summary

    def get_llms_txt(self) -> bytes:
        with self._lock:
            return self._get_base_locked().llms_txt

    def get_search_index(self) -> bytes:
        with self._lock:
            base = self._get_base_locked()
            if self._search_index is None:
                entries = export_web._build_search_index(
                    base.fields_summary_obj,
                    base.facilities_summary_obj,
                    base.wells_gdf,
                    base.well_stats,
                )
                self._search_index = _json_bytes(entries)
            return self._search_index

    def get_fields_geojson(self) -> bytes:
        with self._lock:
            base = self._get_base_locked()
            if self._fields_geojson is None:
                features = [
                    poly_feat
                    for poly_feat, _ in export_web._iter_field_tile_pairs(
                        base.fields_gdf, base.field_stats
                    )
                ]
                self._fields_geojson = _json_bytes(
                    {"type": "FeatureCollection", "features": features}
                )
            return self._fields_geojson

    def get_wells_geojson(self) -> bytes:
        with self._lock:
            base = self._get_base_locked()
            if self._wells_geojson is None:
                features = list(
                    export_web._iter_well_tile_features(base.wells_gdf, base.well_stats)
                )
                self._wells_geojson = _json_bytes(
                    {"type": "FeatureCollection", "features": features}
                )
            return self._wells_geojson

    def get_field_shard(self, source: str) -> bytes:
        with self._lock:
            self._sync_fingerprint_locked()
            cached = self._field_shards.get(source)
            if cached is not None:
                return cached
            with duckdb.connect() as con:
                store._register_store_views(con, self._db.root)
                df = con.execute(_FIELD_SOURCE_MONTHLY_SQL, [source]).df()
            payload: dict[str, list[dict[str, Any]]] = {}
            for rec in df.to_dict("records"):
                payload.setdefault(str(rec["field_id"]), []).append(
                    export_web._row_to_monthly_point(rec)
                )
            encoded = _json_bytes(payload)
            self._field_shards[source] = encoded
            return encoded

    def get_facility_shard(self, source: str) -> bytes:
        with self._lock:
            self._sync_fingerprint_locked()
            cached = self._facility_shards.get(source)
            if cached is not None:
                return cached
            with duckdb.connect() as con:
                store._register_store_views(con, self._db.root)
                df = con.execute(_FACILITY_SOURCE_MONTHLY_SQL, [source]).df()
            payload: dict[str, list[dict[str, Any]]] = {}
            for rec in df.to_dict("records"):
                point = export_web._row_to_monthly_point(rec)
                util = export_web._round_opt(rec.get("oil_utilization"), 4)
                if util is not None:
                    point["oil_util"] = util
                payload.setdefault(str(rec["facility_id"]), []).append(point)
            encoded = _json_bytes(payload)
            self._facility_shards[source] = encoded
            return encoded

    def get_well_series(self, source: str, well_id: str) -> bytes:
        with self._lock:
            self._sync_fingerprint_locked()
            key = (source, well_id)
            cached = self._well_series.get(key)
            if cached is not None:
                return cached
            with duckdb.connect() as con:
                store._register_store_views(con, self._db.root)
                df = con.execute(_WELL_MONTHLY_SQL, [source, well_id]).df()
            rows = [export_web._row_to_monthly_point(rec) for rec in df.to_dict("records")]
            encoded = _json_bytes(rows)
            self._well_series[key] = encoded
            return encoded


def _build_local_tiles(db: store.Store, pmtiles_path: Path) -> Path | None:
    tippecanoe_bin = shutil.which("tippecanoe")
    if tippecanoe_bin is None:
        raise ValueError(
            "tippecanoe not found on PATH; install Felt's tippecanoe or run without --tiles"
        )
    fields_gdf = db.fields()
    fac_gdf = db.facilities()
    wells_gdf = db.wells()
    with duckdb.connect() as con:
        store._register_store_views(con, db.root)
        stats = export_web._load_entity_stats(con)
    built = export_web._build_pmtiles(
        pmtiles_path,
        fields_gdf=fields_gdf,
        fac_gdf=fac_gdf,
        wells_gdf=wells_gdf,
        stats=stats,
        tippecanoe_bin=tippecanoe_bin,
    )
    return pmtiles_path if built else None


class LocalExplorerServer(ThreadingHTTPServer):
    """Threaded local HTTP server exposing live store endpoints and static explorer assets."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        provider: LocalStoreData,
        static_root: Path,
        quiet: bool = False,
    ) -> None:
        self.provider = provider
        self.static_root = static_root
        self.quiet = quiet
        super().__init__(server_address, _ExplorerRequestHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        host_str = host.decode("ascii") if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{port}"


def _parse_shard_source(path: str, prefix: str) -> str | None:
    if not path.startswith(prefix) or not path.endswith(".json"):
        return None
    raw = path[len(prefix) : -len(".json")]
    if not raw or "/" in raw:
        return None
    return unquote(raw)


class _ExplorerRequestHandler(BaseHTTPRequestHandler):
    @property
    def _explorer(self) -> LocalExplorerServer:
        assert isinstance(self.server, LocalExplorerServer)
        return self.server

    def log_message(self, format: str, *args: Any) -> None:
        if not self._explorer.quiet:
            super().log_message(format, *args)

    def do_GET(self) -> None:
        self._dispatch(send_body=True)

    def do_HEAD(self) -> None:
        self._dispatch(send_body=False)

    def _send_bytes(
        self,
        body: bytes,
        *,
        content_type: str,
        send_body: bool,
        cache_control: str = "no-cache",
        status: HTTPStatus = HTTPStatus.OK,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def _send_file(self, path: Path, *, send_body: bool, cache_control: str) -> None:
        mime, _ = mimetypes.guess_type(path.name)
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {
            "application/javascript",
            "application/json",
            "image/svg+xml",
        }:
            content_type = f"{content_type}; charset=utf-8"

        file_size = path.stat().st_size
        range_header = self.headers.get("Range")
        if range_header:
            self._send_file_range(path, file_size, range_header, content_type, send_body)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(file_size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        if send_body:
            with path.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile, length=_RANGE_CHUNK_BYTES)

    def _send_file_range(
        self,
        path: Path,
        file_size: int,
        range_header: str,
        content_type: str,
        send_body: bool,
    ) -> None:
        parsed = parse_byte_range(range_header, file_size)
        if parsed is None:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{file_size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = parsed
        length = end - start + 1
        self.send_response(HTTPStatus.PARTIAL_CONTENT)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if send_body:
            remaining = length
            with path.open("rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(_RANGE_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    def _dispatch_data_route(self, path: str, query: str, *, send_body: bool) -> bool:
        provider = self._explorer.provider
        static_json_routes = {
            "/data/meta.json": provider.get_meta,
            "/data/rollups/country_monthly.json": provider.get_country_monthly,
            "/data/rollups/basin_monthly.json": provider.get_basin_monthly,
            "/data/rollups/fields_summary.json": provider.get_fields_summary,
            "/data/rollups/facilities_summary.json": provider.get_facilities_summary,
            "/data/search/index.json": provider.get_search_index,
        }
        getter = static_json_routes.get(path)
        if getter is not None:
            self._send_bytes(
                getter(), content_type="application/json; charset=utf-8", send_body=send_body
            )
            return True

        if path in {"/llms.txt", "/data/llms.txt"}:
            self._send_bytes(
                provider.get_llms_txt(),
                content_type="text/markdown; charset=utf-8",
                send_body=send_body,
            )
            return True

        if path == "/data/well.json":
            params = parse_qs(query, keep_blank_values=False)
            src = params.get("source", [""])[0]
            well_id = params.get("id", [""])[0]
            if not src or not well_id:
                self._send_bytes(
                    _json_bytes({"error": "missing source or id query parameter"}),
                    content_type="application/json; charset=utf-8",
                    send_body=send_body,
                    status=HTTPStatus.BAD_REQUEST,
                )
                return True
            self._send_bytes(
                provider.get_well_series(src, well_id),
                content_type="application/json; charset=utf-8",
                send_body=send_body,
            )
            return True

        return self._dispatch_dynamic_data_route(path, send_body=send_body)

    def _dispatch_dynamic_data_route(self, path: str, *, send_body: bool) -> bool:
        provider = self._explorer.provider
        field_src = _parse_shard_source(path, "/data/rollups/field_monthly/")
        if field_src is not None:
            self._send_bytes(
                provider.get_field_shard(field_src),
                content_type="application/json; charset=utf-8",
                send_body=send_body,
            )
            return True

        fac_src = _parse_shard_source(path, "/data/rollups/facility_monthly/")
        if fac_src is not None:
            self._send_bytes(
                provider.get_facility_shard(fac_src),
                content_type="application/json; charset=utf-8",
                send_body=send_body,
            )
            return True

        if path == "/data/geo/fields.geojson":
            self._send_bytes(
                provider.get_fields_geojson(),
                content_type="application/geo+json; charset=utf-8",
                send_body=send_body,
            )
            return True

        if path == "/data/geo/wells.geojson":
            self._send_bytes(
                provider.get_wells_geojson(),
                content_type="application/geo+json; charset=utf-8",
                send_body=send_body,
            )
            return True

        if path == "/data/tiles/ogprod.pmtiles":
            tiles = provider.tiles_path
            if tiles is None:
                self.send_error(HTTPStatus.NOT_FOUND, "Vector tiles not enabled")
                return True
            self._send_file(tiles, send_body=send_body, cache_control="no-cache")
            return True

        return False

    def _dispatch(self, *, send_body: bool) -> None:
        parsed = urlsplit(self.path)
        if self._dispatch_data_route(parsed.path, parsed.query, send_body=send_body):
            return
        static_file = resolve_static_file(self._explorer.static_root, parsed.path)
        if static_file is None:
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        cache_control = "public, max-age=3600" if "/assets/" in parsed.path else "no-cache"
        self._send_file(static_file, send_body=send_body, cache_control=cache_control)


def create_server(
    *,
    data_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8080,
    site_dir: str | Path | None = None,
    tiles_path: Path | None = None,
    quiet: bool = False,
) -> LocalExplorerServer:
    """Create a configured :class:`LocalExplorerServer` without starting its loop."""
    static_root = resolve_site_dir(site_dir)
    db = store.Store(data_dir)
    site_url = f"http://{host}:{port}" if port else None
    provider = LocalStoreData(db, site_url=site_url, tiles_path=tiles_path)
    return LocalExplorerServer(
        (host, port), provider=provider, static_root=static_root, quiet=quiet
    )


def serve_local(
    *,
    data_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8080,
    site_dir: str | Path | None = None,
    with_tiles: bool = False,
    open_browser: bool = False,
    quiet: bool = False,
    on_ready: Any | None = None,
) -> None:
    """Run the local DuckDB-backed web explorer until interrupted."""
    db = store.Store(data_dir)
    with tempfile.TemporaryDirectory(prefix="ogprod-serve-") as tmp_dir:
        tiles_path = (
            _build_local_tiles(db, Path(tmp_dir) / "ogprod.pmtiles") if with_tiles else None
        )
        server = create_server(
            data_dir=db.root,
            host=host,
            port=port,
            site_dir=site_dir,
            tiles_path=tiles_path,
            quiet=quiet,
        )
        try:
            if on_ready is not None:
                on_ready(server.url)
            if open_browser:
                webbrowser.open(server.url)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
