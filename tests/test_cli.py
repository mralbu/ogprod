"""Tests for the ogprod Click CLI."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from ogprod import GeoIngestError, IngestSummary, Store
from ogprod.cli import APP_NAME, SHELLS, cli, skill_text

DATA_DIR = Path(__file__).parent / "data"


def invoke(*args: str) -> str:
    result = CliRunner().invoke(cli, args, prog_name=APP_NAME)
    assert result.exit_code == 0, result.output
    return result.stdout


def test_help() -> None:
    assert "Usage:" in invoke("--help")


def test_version() -> None:
    assert re.search(r"\d+\.\d+", invoke("--version"))


def test_sources_lists_all_connectors() -> None:
    from ogprod import sources

    out = invoke("sources")
    listed = {line.split("\t", 1)[0] for line in out.strip().splitlines() if line.strip()}
    assert listed == set(sources.available())
    for name in sources.available():
        conn = sources.get(name)
        assert f"{name}\t{conn.country}\t{conn.publisher}\t{conn.entity_type.value}\t" in out


def test_ingest_local_file_coverage_and_sql(tmp_path: Path) -> None:
    csv_path = DATA_DIR / "anp_mar_2026_sample.csv"
    data_dir = tmp_path / "data"

    out = invoke(
        "ingest",
        "brazil",
        "--files",
        str(csv_path),
        "--no-geo",
        "--data-dir",
        str(data_dir),
    )
    assert "brazil: 2 rows" in out

    cov = invoke("coverage", "--data-dir", str(data_dir))
    assert "brazil" in cov
    assert "2026-01-01" in cov

    res = invoke(
        "sql",
        "SELECT count(*) AS n FROM production",
        "--data-dir",
        str(data_dir),
    )
    assert "2" in res


@pytest.mark.parametrize("shell", SHELLS)
def test_completion(shell: str) -> None:
    assert APP_NAME in invoke("completion", shell)


def test_skill_prints_skill_md() -> None:
    assert invoke("skill") == skill_text()


def test_skill_frontmatter() -> None:
    match = re.match(r"---\nname: (?P<name>.+)\ndescription: .+?\n---\n", skill_text(), re.DOTALL)
    assert match, "SKILL.md must start with YAML frontmatter (name, description)"
    assert match["name"] == APP_NAME


def test_skill_install(tmp_path: Path) -> None:
    invoke("skill", "--install", "--skills-dir", str(tmp_path))
    assert (tmp_path / APP_NAME / "SKILL.md").read_text(encoding="utf-8") == skill_text()


def test_ingest_and_export_web_help_options() -> None:
    ingest_help = invoke("ingest", "--help")
    for flag in ("--origin", "--mirror", "--revision", "--year"):
        assert flag in ingest_help

    export_help = invoke("export-web", "--help")
    for flag in (
        "--data-dir",
        "--out-dir",
        "--sync-mirror",
        "--mirror",
        "--revision",
        "--skip-tiles",
        "--site-url",
    ):
        assert flag in export_help


def test_cli_validation_and_domain_errors_emit_clean_click_errors(tmp_path: Path) -> None:
    runner = CliRunner()

    neg_stale = runner.invoke(
        cli, ["audit", "--stale-months", "-1", "--data-dir", str(tmp_path)], prog_name=APP_NAME
    )
    assert neg_stale.exit_code == 2

    unknown_src = runner.invoke(
        cli, ["ingest", "unknown_source", "--data-dir", str(tmp_path)], prog_name=APP_NAME
    )
    assert unknown_src.exit_code == 1
    assert unknown_src.exception is not None
    assert "Error:" in unknown_src.output

    bad_sql = runner.invoke(
        cli,
        ["sql", "SELECT * FROM nonexistent_table", "--data-dir", str(tmp_path)],
        prog_name=APP_NAME,
    )
    assert bad_sql.exit_code == 1
    assert "Error:" in bad_sql.output

    bad_audit = runner.invoke(
        cli, ["audit", "--source", "../bad", "--data-dir", str(tmp_path)], prog_name=APP_NAME
    )
    assert bad_audit.exit_code == 1
    assert "Error:" in bad_audit.output

    typo_audit = runner.invoke(
        cli, ["audit", "--source", "norwy", "--data-dir", str(tmp_path)], prog_name=APP_NAME
    )
    assert typo_audit.exit_code == 1
    assert "unknown source" in typo_audit.output

    pub_mirror = runner.invoke(
        cli,
        [
            "ingest",
            "brazil",
            "--origin",
            "publisher",
            "--mirror",
            "mralbu/ogprod",
            "--data-dir",
            str(tmp_path),
        ],
        prog_name=APP_NAME,
    )
    assert pub_mirror.exit_code == 1
    assert "origin='mirror'" in pub_mirror.output

    pub_rev = runner.invoke(
        cli,
        [
            "ingest",
            "brazil",
            "--origin",
            "publisher",
            "--revision",
            "v2",
            "--data-dir",
            str(tmp_path),
        ],
        prog_name=APP_NAME,
    )
    assert pub_rev.exit_code == 1
    assert "origin='mirror'" in pub_rev.output

    assert "git+https://github.com/mralbu/ogprod" in skill_text()
    assert "uv tool install ogprod" not in skill_text()


def test_ingest_reports_geo_failure_as_clean_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_self: Store, source: str, **_kwargs: object) -> IngestSummary:
        summary = IngestSummary(source, 1, 0, 1234, (), {})
        raise GeoIngestError(summary, {"fields": "ValueError: bad shapefile"})

    monkeypatch.setattr(Store, "ingest", fail)
    result = CliRunner().invoke(
        cli, ["ingest", "norway", "--origin", "publisher", "--data-dir", str(tmp_path)]
    )
    assert result.exit_code == 1
    assert "Error: norway: 1,234 production rows saved" in result.output
    assert "fields (ValueError: bad shapefile)" in result.output
