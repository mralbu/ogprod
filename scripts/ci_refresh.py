"""Scheduled & manual CI refresh orchestrator with per-source fault isolation.

Fetches each requested source live from its regulator portal (``origin="publisher"``).
If one regulator portal fails, healthy sources are still published to the Hugging Face
v2 mirror before the script exits non-zero so GitHub Actions alerts the maintainer.
A failed geospatial layer (reported as ``<source>/geo/<kind>``) is held back on its own:
the source's production is still published and the mirror keeps its last good layer.
A production file with no machine-readable data (``<source>/production/<file>``) is skipped
the same way: the source's other files are still published.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ogprod import sources, store
from scripts import publish_mirror

_DEFAULT_STATE_FILENAME = ".ci_refresh_state.json"

#: Default sources refreshed on GitHub Actions; Brazil (ADR 0002) and Argentina
#: (datos.energia.gob.ar timeouts from cloud/non-AR IPs) are excluded.
DEFAULT_CI_SOURCES: tuple[str, ...] = (
    "norway",
    "mexico",
    "uk",
    "netherlands",
    "colombia",
    "us-gom",
    "us-ak",
    "guyana",
    "italy",
    "denmark",
)


@dataclass(frozen=True)
class RefreshOutcome:
    """Result of refreshing a set of sources and publishing healthy ones."""

    succeeded: tuple[str, ...]
    failed: dict[str, str]
    publish: publish_mirror.PublishResult | None


def resolve_source_list(spec: str | None) -> list[str]:
    """Parse a comma-separated source list (or ``'all'``) and validate against registry."""
    if not spec or not spec.strip():
        return list(DEFAULT_CI_SOURCES)
    raw = spec.strip().lower()
    if raw == "all":
        return sources.available()
    chosen = [part.strip() for part in raw.split(",") if part.strip()]
    known = set(sources.available())
    unknown = [s for s in chosen if s not in known]
    if unknown:
        raise ValueError(f"unknown source(s): {unknown}; available: {sorted(known)}")
    return list(dict.fromkeys(chosen))


def _emit_output(key: str, value: str) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with Path(out_path).open("a", encoding="utf-8") as handle:
        handle.write(f"{key}={value}\n")


def _log_source_audit(db: store.Store, source: str) -> None:
    report = db.audit(source=source)
    for finding in report.findings:
        print(
            f"[audit:{finding.severity}] {finding.source} ({finding.check}): {finding.message}",
            file=sys.stderr,
        )


def _validate_prune_legacy(selected_sources: list[str], *, recent: bool) -> None:
    if recent:
        raise ValueError("--prune-legacy requires --full-history (cannot prune on a --recent run)")
    missing = sorted(set(sources.available()) - set(selected_sources))
    if missing:
        raise ValueError(
            "--prune-legacy requires all registered sources so untouched sources are not "
            f"deleted from the mirror (missing: {', '.join(missing)})"
        )


def _record_gate_failures(
    err: publish_mirror.SanityGateError, succeeded: list[str], failed: dict[str, str]
) -> None:
    """Hold back what failed; always removes something so the publish loop terminates."""
    bad = [s for s in err.failed_sources if s in succeeded]
    bad_geo = [
        key for key in err.failed_geo if key not in failed and key.split("/", 1)[0] in succeeded
    ]
    if not bad and not bad_geo:
        bad = list(succeeded)
    for src in bad:
        succeeded.remove(src)
    for key in (*bad, *bad_geo):
        failed[key] = f"{type(err).__name__}: {err}"
        print(f"[error] {key} failed sanity gate: {err}", file=sys.stderr)


def _publish_with_sanity_isolation(
    publisher: Any,
    *,
    data_dir: Path,
    repo_id: str | None,
    succeeded: list[str],
    failed: dict[str, str],
    selected_years: list[int] | None,
    dry_run: bool,
    force: bool,
    force_sources: list[str] | None,
    prune_legacy: bool,
    update_card: bool,
    tag: str | None,
) -> publish_mirror.PublishResult | None:
    while succeeded:
        if prune_legacy and failed:
            raise ValueError(
                "refusing to publish with --prune-legacy because source(s) failed: "
                + ", ".join(sorted(failed))
            )
        try:
            kwargs: dict[str, Any] = {
                "data_dir": data_dir,
                "repo_id": repo_id,
                "selected_sources": None if prune_legacy else list(succeeded),
                "selected_years": selected_years,
                "dry_run": dry_run,
                "force": force,
                "prune_legacy": prune_legacy,
                "update_card": update_card,
                "tag": tag,
            }
            if force_sources:
                kwargs["force_sources"] = list(force_sources)
            if skip_geo := sorted(key for key in failed if "/geo/" in key):
                kwargs["skip_geo"] = skip_geo
            return publisher(**kwargs)
        except publish_mirror.SanityGateError as err:
            _record_gate_failures(err, succeeded, failed)
    _emit_output("changed", "false")
    return None


def _state_path(data_dir: str | Path, state_file: Path | None) -> Path:
    return state_file if state_file is not None else Path(data_dir) / _DEFAULT_STATE_FILENAME


def _ingest_one(
    db: store.Store, source: str, *, recent: bool, geo_layers: bool
) -> tuple[store.IngestSummary, dict[str, str]]:
    try:
        summary = db.ingest(
            source, origin="publisher", refresh=True, geo_layers=geo_layers, recent=recent
        )
    except store.PartialIngestError as err:
        failed = {f"production/{key}": msg for key, msg in err.summary.unreadable_files.items()}
        failed |= {f"geo/{kind}": msg for kind, msg in err.errors.items()}
        return err.summary, failed
    return summary, {}


def ingest_sources(
    selected_sources: list[str],
    *,
    data_dir: str | Path = "./data",
    recent: bool = True,
    geo_layers: bool = True,
    prune_legacy: bool = False,
    db: store.Store | None = None,
) -> tuple[list[str], dict[str, str], list[int] | None]:
    """Ingest each source with per-source fault isolation (no HF_TOKEN needed)."""
    if prune_legacy:
        _validate_prune_legacy(selected_sources, recent=recent)
    target_db = db if db is not None else store.Store(data_dir)

    succeeded: list[str] = []
    failed: dict[str, str] = {}

    for src in selected_sources:
        try:
            summary, errors = _ingest_one(target_db, src, recent=recent, geo_layers=geo_layers)
            for part, message in errors.items():
                failed[f"{src}/{part}"] = message
                print(f"[error] {src}/{part} failed: {message}", file=sys.stderr)
            print(
                f"[ok] {src}: {summary.production_rows:,} rows, "
                f"{len(summary.partitions)} partition(s), geo={summary.geo_counts}"
            )
            _log_source_audit(target_db, src)
            succeeded.append(src)
        except Exception as err:
            failed[src] = f"{type(err).__name__}: {err}"
            print(f"[error] {src} failed: {failed[src]}", file=sys.stderr)

    current_year = datetime.now(tz=UTC).year
    selected_years = [current_year - 1, current_year] if recent else None
    return succeeded, failed, selected_years


def publish_ingested(
    succeeded: list[str],
    failed: dict[str, str],
    *,
    data_dir: str | Path = "./data",
    repo_id: str | None = None,
    selected_years: list[int] | None = None,
    dry_run: bool = False,
    force: bool = False,
    force_sources: list[str] | None = None,
    prune_legacy: bool = False,
    update_card: bool = False,
    tag: str | None = None,
    publish_fn: Any = None,
) -> RefreshOutcome:
    """Publish previously ingested healthy sources with per-source sanity isolation."""
    publisher = publish_fn if publish_fn is not None else publish_mirror.publish_store
    ok_list = list(succeeded)
    err_map = dict(failed)
    pub_result = _publish_with_sanity_isolation(
        publisher,
        data_dir=Path(data_dir),
        repo_id=repo_id,
        succeeded=ok_list,
        failed=err_map,
        selected_years=selected_years,
        dry_run=dry_run,
        force=force,
        force_sources=force_sources,
        prune_legacy=prune_legacy,
        update_card=update_card,
        tag=tag,
    )
    _emit_output("succeeded", ",".join(ok_list))
    _emit_output("failed", ",".join(sorted(err_map)))
    return RefreshOutcome(succeeded=tuple(ok_list), failed=err_map, publish=pub_result)


def _save_ingest_state(
    path: Path,
    *,
    succeeded: list[str],
    failed: dict[str, str],
    selected_years: list[int] | None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "succeeded": succeeded,
        "failed": failed,
        "selected_years": selected_years,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _load_ingest_state(path: Path) -> tuple[list[str], dict[str, str], list[int] | None]:
    if not path.exists():
        raise ValueError(f"ingest state file not found: {path} (run --phase ingest first)")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"invalid ingest state file: {path}")
    succeeded = [str(s) for s in payload.get("succeeded") or []]
    failed = {str(k): str(v) for k, v in (payload.get("failed") or {}).items()}
    raw_years = payload.get("selected_years")
    selected_years = [int(y) for y in raw_years] if raw_years is not None else None
    return succeeded, failed, selected_years


def run_refresh(
    selected_sources: list[str],
    *,
    data_dir: str | Path = "./data",
    repo_id: str | None = None,
    recent: bool = True,
    geo_layers: bool = True,
    dry_run: bool = False,
    force: bool = False,
    force_sources: list[str] | None = None,
    prune_legacy: bool = False,
    update_card: bool = False,
    tag: str | None = None,
    db: store.Store | None = None,
    publish_fn: Any = None,
) -> RefreshOutcome:
    """Ingest each source with fault isolation, then publish healthy sources."""
    target_root = db.root if db is not None else Path(data_dir)
    succeeded, failed, selected_years = ingest_sources(
        selected_sources,
        data_dir=target_root,
        recent=recent,
        geo_layers=geo_layers,
        prune_legacy=prune_legacy,
        db=db,
    )
    return publish_ingested(
        succeeded,
        failed,
        data_dir=target_root,
        repo_id=repo_id,
        selected_years=selected_years,
        dry_run=dry_run,
        force=force,
        force_sources=force_sources,
        prune_legacy=prune_legacy,
        update_card=update_card,
        tag=tag,
        publish_fn=publish_fn,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fault-isolated CI refresh and mirror publish.")
    parser.add_argument(
        "--phase",
        choices=("all", "ingest", "publish"),
        default="all",
        help="Run both phases ('all'), only regulator ingest ('ingest'), or only HF publish.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="JSON handoff file between --phase ingest and --phase publish.",
    )
    parser.add_argument(
        "--sources",
        default=",".join(DEFAULT_CI_SOURCES),
        help=(f"Comma-separated source list or 'all' (default: {','.join(DEFAULT_CI_SOURCES)})."),
    )
    parser.add_argument("--data-dir", type=Path, default=Path("./data"))
    parser.add_argument("--repo", default=None, help="HF dataset repo override.")
    parser.add_argument(
        "--full-history",
        action="store_true",
        help="Disable --recent filter and fetch full history for multi-file sources.",
    )
    parser.add_argument("--no-geo", action="store_true", help="Skip geospatial layer refresh.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--force-sources",
        default=None,
        help="Comma-separated source list (or 'all') to override sanity gates for.",
    )
    parser.add_argument("--prune-legacy", action="store_true")
    parser.add_argument(
        "--update-card",
        action="store_true",
        help="Also update HF README.md and LICENSE on publish.",
    )
    parser.add_argument("--tag", default=None)
    return parser.parse_args(argv)


def _finish_outcome(outcome: RefreshOutcome) -> int:
    if outcome.publish is not None:
        print(
            f"publish {outcome.publish.repo_id}: changed={outcome.publish.changed} "
            f"uploaded={outcome.publish.uploaded} skipped={outcome.publish.skipped} "
            f"deleted={outcome.publish.deleted}"
        )
    if outcome.failed:
        print(f"refresh completed with failures: {outcome.failed}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    state_file = _state_path(args.data_dir, args.state_file)
    if args.phase == "ingest":
        selected = resolve_source_list(args.sources)
        succeeded, failed, selected_years = ingest_sources(
            selected,
            data_dir=args.data_dir,
            recent=not args.full_history,
            geo_layers=not args.no_geo,
            prune_legacy=args.prune_legacy,
        )
        _save_ingest_state(
            state_file,
            succeeded=succeeded,
            failed=failed,
            selected_years=selected_years,
        )
        return 0

    forced = resolve_source_list(args.force_sources) if args.force_sources else None
    if args.phase == "publish":
        succeeded, failed, selected_years = _load_ingest_state(state_file)
        outcome = publish_ingested(
            succeeded,
            failed,
            data_dir=args.data_dir,
            repo_id=args.repo,
            selected_years=selected_years,
            dry_run=args.dry_run,
            force=args.force,
            force_sources=forced,
            prune_legacy=args.prune_legacy,
            update_card=args.update_card,
            tag=args.tag,
        )
        return _finish_outcome(outcome)

    selected = resolve_source_list(args.sources)
    outcome = run_refresh(
        selected,
        data_dir=args.data_dir,
        repo_id=args.repo,
        recent=not args.full_history,
        geo_layers=not args.no_geo,
        dry_run=args.dry_run,
        force=args.force,
        force_sources=forced,
        prune_legacy=args.prune_legacy,
        update_card=args.update_card,
        tag=args.tag,
    )
    return _finish_outcome(outcome)


if __name__ == "__main__":
    sys.exit(main())
