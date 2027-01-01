"""Base connector protocol, source registry, HTTP helpers, and table builders."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
import warnings
from abc import ABC, abstractmethod
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, BinaryIO, Literal

import geopandas as gpd
import httpx2
import numpy as np
import pandas as pd
import pyarrow as pa

from ogprod import schema

type RawFile = str | Path | BinaryIO

#: Descriptive User-Agent required by portals such as gov.br (blocks default python-httpx).
USER_AGENT = "ogprod/0.1 (+https://github.com/mralbu/ogprod)"

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_DEFAULT_ARCGIS_MAX_PAGES = 500
VALID_ENVIRONMENTS: frozenset[str] = frozenset({"onshore", "offshore"})

_MULTI_DOT_THOUSANDS_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:\.\d{3}){2,}$")
_SINGLE_DOT_THOUSANDS_RE = re.compile(r"^[+-]?[1-9]\d{0,2}\.\d{3}$")
_MULTI_COMMA_THOUSANDS_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:,\d{3}){2,}$")


#: Placeholders publishers use for "no value"; anything else unparseable is reported.
_MISSING_VALUE_MARKERS = frozenset(
    {"", "-", "--", "N/A", "NA", "NAN", "N/D", "ND", "NULL", "NONE", "NO DISPONIBLE"}
)


class UnreadableFileError(ValueError):
    """A published file holds no machine-readable data at all, such as an image-only PDF.

    Publisher ingests skip such a file and report it. Raise a plain :class:`ValueError` for
    a file that has content but does not parse: that fails the whole source.
    """


class UnparseableValueWarning(UserWarning):
    """Published values were stored as missing because they are not readable as numbers."""


def _classify_number_token(token: str) -> Literal["eu", "iso", "ambiguous", "neutral"]:
    s = token.strip().replace("\xa0", "")
    if not s:
        return "neutral"
    has_dot = "." in s
    has_comma = "," in s
    if has_dot and has_comma:
        return "eu" if s.rfind(",") > s.rfind(".") else "iso"
    if has_comma:
        return "iso" if _MULTI_COMMA_THOUSANDS_RE.match(s) else "eu"
    if has_dot:
        if _MULTI_DOT_THOUSANDS_RE.match(s):
            return "eu"
        if _SINGLE_DOT_THOUSANDS_RE.match(s):
            return "ambiguous"
        return "iso"
    return "neutral"


def _coerce_numeric_text(val: object) -> str | None:
    if val is None:
        return None
    if isinstance(val, str):
        text = val
    else:
        try:
            if bool(pd.isna(val)):
                return None
        except TypeError, ValueError:
            pass
        text = str(val)
    cleaned = text.strip().replace("\xa0", "")
    return cleaned or None


def detect_number_locale(
    values: Iterable[object],
    *,
    default: Literal["eu", "iso"] = "iso",
) -> Literal["eu", "iso"]:
    """Infer column-wide number format (``eu`` comma-decimal vs ``iso`` dot-decimal).

    Raises :class:`ValueError` if a column mixes unambiguous European and ISO formats.
    """
    has_eu = False
    has_iso = False
    for val in values:
        text = _coerce_numeric_text(val)
        if text is None:
            continue
        kind = _classify_number_token(text)
        has_eu = has_eu or kind == "eu"
        has_iso = has_iso or kind == "iso"
        if has_eu and has_iso:
            raise ValueError(
                "mixed European (comma-decimal) and ISO (dot-decimal) number formats in column"
            )
    if has_eu:
        return "eu"
    if has_iso:
        return "iso"
    return default


def parse_locale_float(value: object, *, locale: Literal["eu", "iso"]) -> float | None:
    """Parse one numeric string using an explicit ``eu`` or ``iso`` locale."""
    cleaned = _coerce_numeric_text(value)
    if cleaned is None:
        return None
    normalized = (
        cleaned.replace(".", "").replace(",", ".") if locale == "eu" else cleaned.replace(",", "")
    )
    try:
        num = float(normalized)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def normalize_environment_filter(
    environment: str | None,
    source_name: str,
    *,
    aliases: Mapping[str, str] | None = None,
) -> str | None:
    """Normalize and validate a ``discover_production(environment=...)`` filter."""
    if environment is None:
        return None
    norm = environment.strip().lower()
    if aliases is not None:
        norm = aliases.get(norm, norm)
    if norm not in VALID_ENVIRONMENTS:
        raise ValueError(
            f"{source_name} environment must be 'onshore' or 'offshore', got {environment!r}"
        )
    return norm


@dataclass(frozen=True)
class RemoteFile:
    """One upstream file advertised by a regulator portal."""

    url: str
    key: str
    year_min: int | None = None
    year_max: int | None = None


@dataclass(frozen=True)
class KnownGap:
    """A known stretch of months where a source's reporting is incomplete."""

    column: str
    start: date
    end: date
    description: str
    resolved_in_country_rollup: bool = False
    country_rollup_source: str | None = None


@dataclass(frozen=True)
class DownloadResult:
    """Metadata captured while streaming a remote file to disk."""

    path: Path
    url: str
    sha256: str
    size_bytes: int
    etag: str | None = None
    last_modified: str | None = None


@contextmanager
def open_client(client: httpx2.Client | None = None) -> Generator[httpx2.Client]:
    """Yield an injected httpx2.Client, or open a managed one with our User-Agent."""
    if client is not None:
        yield client
        return
    with httpx2.Client(
        timeout=httpx2.Timeout(60.0, connect=20.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as managed:
        yield managed


def _is_retryable_http_error(err: httpx2.HTTPError) -> bool:
    if isinstance(err, httpx2.TransportError):
        return True
    if isinstance(err, httpx2.HTTPStatusError):
        return err.response.status_code in _RETRYABLE_STATUS
    return False


def get_with_retry(
    client: httpx2.Client,
    url: str,
    *,
    retries: int = 3,
    backoff_s: float = 1.0,
) -> httpx2.Response:
    """Perform an HTTP GET with bounded exponential backoff on transient errors / 5xx / 429."""
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            resp = client.get(url)
            resp.raise_for_status()
            return resp
        except httpx2.HTTPError as err:
            if attempt + 1 >= attempts or not _is_retryable_http_error(err):
                raise
            if backoff_s > 0:
                time.sleep(backoff_s * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def post_with_retry(
    client: httpx2.Client,
    url: str,
    *,
    json_body: Any | None = None,
    data: Any | None = None,
    retries: int = 3,
    backoff_s: float = 1.0,
) -> httpx2.Response:
    """Perform an HTTP POST with bounded exponential backoff on transient errors / 5xx / 429."""
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            if json_body is not None:
                resp = client.post(url, json=json_body)
            else:
                resp = client.post(url, data=data)
            resp.raise_for_status()
            return resp
        except httpx2.HTTPError as err:
            if attempt + 1 >= attempts or not _is_retryable_http_error(err):
                raise
            if backoff_s > 0:
                time.sleep(backoff_s * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def write_bytes_download(raw_bytes: bytes, dest: Path, url: str) -> DownloadResult:
    """Atomically write ``raw_bytes`` to ``dest`` via a unique temp file and compute SHA-256."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_bytes(raw_bytes)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return DownloadResult(
        path=dest,
        url=url,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
        size_bytes=len(raw_bytes),
    )


def write_json_download(payload: Any, dest: Path, url: str) -> DownloadResult:
    """Serialize ``payload`` as compact UTF-8 JSON and write atomically to ``dest``."""
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return write_bytes_download(raw_bytes, dest, url)


def raise_on_arcgis_error(
    payload: Any,
    label: str,
    *,
    error_cls: type[Exception] = ValueError,
) -> dict[str, Any]:
    """Validate that an ArcGIS REST response is a JSON object without an ``error`` field."""
    if not isinstance(payload, dict):
        raise error_cls(f"{label} returned non-object JSON payload")
    if "error" in payload:
        raise error_cls(f"{label} ArcGIS error: {payload['error']}")
    return payload


def arcgis_exceeded_limit(payload: dict[str, Any]) -> bool | None:
    """Return the ArcGIS ``exceededTransferLimit`` flag if explicitly present, else ``None``."""
    exceeded = payload.get("exceededTransferLimit")
    if exceeded is None and isinstance(payload.get("properties"), dict):
        exceeded = payload["properties"].get("exceededTransferLimit")
    return exceeded if isinstance(exceeded, bool) else None


def arcgis_has_more_pages(payload: dict[str, Any], page_count: int, page_size: int) -> bool:
    """Determine whether an ArcGIS ``resultOffset`` query may have additional pages."""
    del page_size
    if page_count == 0:
        return False
    exceeded = arcgis_exceeded_limit(payload)
    if exceeded is not None:
        return exceeded
    # When exceededTransferLimit is omitted, server maxRecordCount may be < page_size;
    # probe the next offset until an empty page confirms completion.
    return True


def fetch_arcgis_paginated(
    client: httpx2.Client,
    base_url: str,
    dest: Path,
    *,
    page_size: int = 2_000,
    max_pages: int = _DEFAULT_ARCGIS_MAX_PAGES,
    feature_collection: bool = True,
    label: str = "ArcGIS",
    error_cls: type[Exception] = ValueError,
) -> DownloadResult:
    """Paginate an ArcGIS REST query with ``resultOffset`` into a single JSON file."""
    features: list[dict[str, Any]] = []
    prev_page: list[dict[str, Any]] | None = None
    offset = 0
    sep = "&" if "?" in base_url else "?"
    for _ in range(max_pages):
        page_url = f"{base_url}{sep}resultOffset={offset}&resultRecordCount={page_size}"
        payload = raise_on_arcgis_error(
            get_with_retry(client, page_url).json(), label, error_cls=error_cls
        )
        raw_feats = payload.get("features") or []
        page_feats = raw_feats if isinstance(raw_feats, list) else []
        if page_feats and prev_page is not None and page_feats == prev_page:
            raise error_cls(
                f"{label} pagination stalled (repeated page at offset {offset}) for {base_url}"
            )
        features.extend(page_feats)
        if not arcgis_has_more_pages(payload, len(page_feats), page_size):
            break
        prev_page = page_feats
        offset += len(page_feats)
    else:
        raise error_cls(f"{label} pagination exceeded {max_pages} pages for {base_url}")

    merged: dict[str, Any] = (
        {"type": "FeatureCollection", "features": features}
        if feature_collection
        else {"features": features}
    )
    return write_json_download(merged, dest, base_url)


def _wfs_total_matched(payload: dict[str, Any]) -> int | None:
    for key in ("numberMatched", "totalFeatures"):
        val = payload.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _fetch_wfs_page(
    client: httpx2.Client,
    url: str,
    *,
    label: str,
    error_cls: type[Exception],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    payload = get_with_retry(client, url).json()
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise error_cls(f"{label} WFS returned invalid GeoJSON payload")
    return payload, payload["features"]


def _wfs_page_done(
    *,
    total: int | None,
    collected: int,
    page_count: int,
    page_size: int,
) -> bool:
    if total is not None:
        return collected >= total
    return page_count < page_size


def fetch_wfs_geojson(
    client: httpx2.Client,
    base_url: str,
    dest: Path,
    *,
    page_size: int = 10_000,
    max_pages: int = 100,
    label: str = "WFS",
    error_cls: type[Exception] = ValueError,
) -> DownloadResult:
    """Fetch a WFS 2.0.0 GeoJSON layer with ``numberMatched`` verification and pagination."""
    payload, page_feats = _fetch_wfs_page(client, base_url, label=label, error_cls=error_cls)
    crs = payload.get("crs")
    total = _wfs_total_matched(payload)
    features = list(page_feats)
    prev_page: list[dict[str, Any]] = page_feats

    if not _wfs_page_done(
        total=total, collected=len(features), page_count=len(page_feats), page_size=page_size
    ):
        sep = "&" if "?" in base_url else "?"
        for _ in range(1, max_pages):
            next_url = f"{base_url}{sep}startIndex={len(features)}&count={page_size}"
            _, page_feats = _fetch_wfs_page(client, next_url, label=label, error_cls=error_cls)
            if not page_feats:
                break
            if page_feats == prev_page:
                raise error_cls(
                    f"{label} WFS pagination stalled (repeated page at startIndex={len(features)})"
                )
            features.extend(page_feats)
            prev_page = page_feats
            if _wfs_page_done(
                total=total,
                collected=len(features),
                page_count=len(page_feats),
                page_size=page_size,
            ):
                break
        else:
            raise error_cls(f"{label} WFS pagination exceeded {max_pages} pages for {base_url}")

    if total is not None and len(features) < total:
        raise error_cls(f"{label} WFS truncated: expected {total} features, got {len(features)}")

    merged: dict[str, Any] = {"type": "FeatureCollection", "features": features}
    if crs is not None:
        merged["crs"] = crs
    return write_json_download(merged, dest, base_url)


def _verify_content_length(headers: httpx2.Headers, actual_bytes: int, url: str) -> None:
    if headers.get("content-encoding"):
        return
    raw_len = headers.get("content-length")
    if raw_len is None or not raw_len.strip().isdigit():
        return
    expected = int(raw_len.strip())
    if actual_bytes != expected:
        raise httpx2.RemoteProtocolError(
            f"truncated download for {url}: expected {expected} bytes, got {actual_bytes}"
        )


def _stream_once(client: httpx2.Client, url: str, dest: Path) -> DownloadResult:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
    os.close(fd)
    part = Path(tmp_name)
    digest = hashlib.sha256()
    size = 0
    try:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            headers = resp.headers
            with part.open("wb") as sink:
                for chunk in resp.iter_bytes():
                    sink.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            _verify_content_length(headers, size, url)
        part.replace(dest)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    return DownloadResult(
        path=dest,
        url=url,
        sha256=digest.hexdigest(),
        size_bytes=size,
        etag=headers.get("etag"),
        last_modified=headers.get("last-modified"),
    )


def download_file(
    client: httpx2.Client,
    url: str,
    dest: Path,
    *,
    retries: int = 3,
    backoff_s: float = 1.0,
) -> DownloadResult:
    """Stream ``url`` atomically into ``dest`` with retries and ``Content-Length`` verification."""
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            return _stream_once(client, url, dest)
        except httpx2.HTTPError as err:
            if attempt + 1 >= attempts or not _is_retryable_http_error(err):
                raise
            if backoff_s > 0:
                time.sleep(backoff_s * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _clean_string_series(series: pd.Series | None, length: int, *, fill: str | None) -> pa.Array:
    if series is None:
        return pa.array([fill] * length, type=pa.string())
    text = series.astype("string").str.strip()
    text = text.mask(text == "", pd.NA)
    if fill is not None:
        text = text.fillna(fill)
    return pa.array(text, type=pa.string(), from_pandas=True)


def warn_unparseable(values: pd.Series, label: str) -> None:
    """Warn with a count and samples when ``values`` holds more than missing-value markers."""
    text = values.dropna().astype("string").str.strip()
    bad = text.loc[~text.str.upper().isin(_MISSING_VALUE_MARKERS)]
    if bad.empty:
        return
    samples = ", ".join(repr(v) for v in bad.drop_duplicates().head(5))
    warnings.warn(
        f"{label}: {len(bad)} unparseable value(s) stored as missing: {samples}",
        UnparseableValueWarning,
        stacklevel=3,
    )


def coerce_rates(series: pd.Series, label: str) -> pd.Series:
    """Convert to numbers like ``pd.to_numeric(errors="coerce")``, reporting what is lost."""
    numeric = pd.to_numeric(series, errors="coerce")
    warn_unparseable(series.loc[(numeric.isna() & series.notna()).to_numpy()], label)
    return numeric


def _clean_rate_series(series: pd.Series | None, length: int, label: str) -> pa.Array:
    if series is None:
        return pa.array([None] * length, type=pa.float32())
    numeric = coerce_rates(series, label).to_numpy(dtype=np.float32, na_value=np.nan)
    mask = np.isnan(numeric)
    return pa.array(numeric, mask=mask, type=pa.float32())


def build_production_table(
    *,
    source: str,
    entity_type: schema.EntityType,
    entity_id: pd.Series,
    entity_name: pd.Series,
    period: pd.Series,
    rates: Mapping[str, pd.Series],
    field_id: pd.Series | None = None,
    field_name: pd.Series | None = None,
    facility_id: pd.Series | None = None,
    facility_name: pd.Series | None = None,
    basin: pd.Series | None = None,
    region: pd.Series | None = None,
    environment: pd.Series | None = None,
    operator: pd.Series | None = None,
) -> pa.Table:
    """Assemble and validate a canonical wide ``float32`` production Arrow table."""
    n = len(entity_id)
    if n == 0:
        return schema.empty_production()

    valid_id = entity_id.astype("string").str.strip()
    valid_id = valid_id.mask(valid_id == "", pd.NA)
    periods = pd.to_datetime(period, errors="coerce")
    keep = valid_id.notna() & periods.notna()
    if not keep.all():
        return _build_filtered_table(
            keep=keep,
            source=source,
            entity_type=entity_type,
            entity_id=valid_id,
            entity_name=entity_name,
            periods=periods,
            rates=rates,
            field_id=field_id,
            field_name=field_name,
            facility_id=facility_id,
            facility_name=facility_name,
            basin=basin,
            region=region,
            environment=environment,
            operator=operator,
        )
    return _assemble_arrow_table(
        source=source,
        entity_type=entity_type,
        entity_id=valid_id,
        entity_name=entity_name,
        periods=periods,
        rates=rates,
        field_id=field_id,
        field_name=field_name,
        facility_id=facility_id,
        facility_name=facility_name,
        basin=basin,
        region=region,
        environment=environment,
        operator=operator,
    )


def _slice_opt(series: pd.Series | None, mask: Any) -> pd.Series | None:
    return None if series is None else series.iloc[mask].reset_index(drop=True)


def _build_filtered_table(
    *,
    keep: pd.Series,
    source: str,
    entity_type: schema.EntityType,
    entity_id: pd.Series,
    entity_name: pd.Series,
    periods: pd.Series,
    rates: Mapping[str, pd.Series],
    field_id: pd.Series | None,
    field_name: pd.Series | None,
    facility_id: pd.Series | None,
    facility_name: pd.Series | None,
    basin: pd.Series | None,
    region: pd.Series | None,
    environment: pd.Series | None,
    operator: pd.Series | None,
) -> pa.Table:
    mask = keep.to_numpy(dtype=bool)
    if not mask.any():
        return schema.empty_production()
    return _assemble_arrow_table(
        source=source,
        entity_type=entity_type,
        entity_id=entity_id.iloc[mask].reset_index(drop=True),
        entity_name=entity_name.iloc[mask].reset_index(drop=True),
        periods=periods.iloc[mask].reset_index(drop=True),
        rates={k: v.iloc[mask].reset_index(drop=True) for k, v in rates.items()},
        field_id=_slice_opt(field_id, mask),
        field_name=_slice_opt(field_name, mask),
        facility_id=_slice_opt(facility_id, mask),
        facility_name=_slice_opt(facility_name, mask),
        basin=_slice_opt(basin, mask),
        region=_slice_opt(region, mask),
        environment=_slice_opt(environment, mask),
        operator=_slice_opt(operator, mask),
    )


def _assemble_arrow_table(
    *,
    source: str,
    entity_type: schema.EntityType,
    entity_id: pd.Series,
    entity_name: pd.Series,
    periods: pd.Series,
    rates: Mapping[str, pd.Series],
    field_id: pd.Series | None,
    field_name: pd.Series | None,
    facility_id: pd.Series | None,
    facility_name: pd.Series | None,
    basin: pd.Series | None,
    region: pd.Series | None,
    environment: pd.Series | None,
    operator: pd.Series | None,
) -> pa.Table:
    n = len(entity_id)
    period_dates = pa.array(periods.dt.date.tolist(), type=pa.date32())
    columns: dict[str, pa.Array] = {
        "source": pa.array([source] * n, type=pa.string()),
        "entity_type": pa.array([entity_type.value] * n, type=pa.string()),
        "entity_id": _clean_string_series(entity_id, n, fill=""),
        "entity_name": _clean_string_series(entity_name, n, fill=""),
        "field_id": _clean_string_series(field_id, n, fill=""),
        "field_name": _clean_string_series(field_name, n, fill=None),
        "facility_id": _clean_string_series(facility_id, n, fill=""),
        "facility_name": _clean_string_series(facility_name, n, fill=None),
        "basin": _clean_string_series(basin, n, fill=None),
        "region": _clean_string_series(region, n, fill=None),
        "environment": _clean_string_series(environment, n, fill=None),
        "operator": _clean_string_series(operator, n, fill=None),
        "period": period_dates,
    }
    for rate_col in schema.RATE_COLUMNS:
        columns[rate_col] = _clean_rate_series(rates.get(rate_col), n, f"{source} {rate_col}")
    table = pa.table(columns, schema=schema.PRODUCTION_SCHEMA)
    return schema.validate_production(table)


class Source(ABC):
    """Abstract base class for a public oil & gas data connector."""

    name: str
    country: str
    country_code: str
    publisher: str
    entity_type: schema.EntityType
    docs_url: str
    licence: str = "Public open data"
    licence_url: str = ""
    methodology_note: str | None = None
    known_gaps: tuple[KnownGap, ...] = ()
    #: Include geo/wells in Layer-2 tiles (False for high-well-count onshore sources).
    web_wells: bool = True
    #: Include non-producing wellbores in Layer-2 search/index.json (default: producing only).
    search_all_wells: bool = False

    @abstractmethod
    def discover_production(
        self,
        *,
        client: httpx2.Client | None = None,
        year: int | None = None,
        environment: str | None = None,
        recent: bool = False,
    ) -> list[RemoteFile]:
        """List upstream production files matching the requested filters."""

    def fetch_production(
        self,
        remote: RemoteFile,
        dest: Path,
        *,
        client: httpx2.Client,
    ) -> DownloadResult:
        """Download one upstream production file into ``dest``."""
        return download_file(client, remote.url, dest)

    @abstractmethod
    def parse_production(self, raw: RawFile) -> pa.Table:
        """Pure, offline parser returning a validated canonical production Arrow table."""

    def fetch_geo(
        self,
        kind: schema.GeoKind,
        dest_dir: Path,
        *,
        client: httpx2.Client | None = None,
    ) -> list[DownloadResult]:
        """Download upstream spatial files for ``kind`` into ``dest_dir``."""
        raise NotImplementedError(
            f"{self.name!r} does not implement spatial download for {kind.value}; "
            f"see {self.docs_url}"
        )

    def parse_geo(self, kind: schema.GeoKind, paths: list[Path]) -> gpd.GeoDataFrame:
        """Pure, offline parser returning a GeoDataFrame for ``kind``."""
        raise NotImplementedError(
            f"{self.name!r} does not implement spatial parsing for {kind.value}; "
            f"see {self.docs_url}"
        )

    def country_rollup_backfills(self) -> Mapping[str, Mapping[date, float]]:
        """Optional ``{column: {period: rate}}`` overrides for the country monthly rollup."""
        return {}


_REGISTRY: dict[str, Source] = {}


def register[T: type[Source]](cls: T) -> T:
    """Register a :class:`Source` subclass under its ``name``."""
    instance = cls()
    _REGISTRY[instance.name] = instance
    return cls


def get(name: str) -> Source:
    """Look up a registered connector by name."""
    try:
        return _REGISTRY[name]
    except KeyError as err:
        choices = ", ".join(sorted(_REGISTRY))
        raise KeyError(f"unknown source {name!r}; available: {choices}") from err


def available() -> list[str]:
    """Sorted names of all registered connectors."""
    return sorted(_REGISTRY)
