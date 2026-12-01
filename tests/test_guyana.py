"""Tests for the Guyana Ministry of Natural Resources (PMP) connector."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path

import httpx2
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ogprod import audit, export_web, schema, sources, store, units
from ogprod.sources import guyana

DATA_DIR = Path(__file__).parent / "data"
PROD_SAMPLE = DATA_DIR / "guyana_prod_sample.json"


def test_guyana_registered() -> None:
    assert "guyana" in sources.available()
    conn = sources.get("guyana")
    assert conn.name == "guyana"
    assert conn.country == "Guyana"
    assert conn.country_code == "GY"
    assert conn.entity_type is schema.EntityType.FIELD
    assert conn.web_wells is False


def test_discover_production_filters() -> None:
    conn = sources.get("guyana")
    assert len(conn.discover_production()) == 1
    assert len(conn.discover_production(year=2025)) == 1
    assert conn.discover_production(year=2018) == []
    assert len(conn.discover_production(environment="offshore")) == 1
    assert conn.discover_production(environment="onshore") == []
    with pytest.raises(ValueError, match="environment"):
        conn.discover_production(environment="deepwater")


def test_parse_production_bundle_rates_and_dedup() -> None:
    table = guyana.parse_production(PROD_SAMPLE)
    df = table.to_pandas()

    # Dec 2019: 31 + 62 = 93 kbbl over 31 calendar days => 3000.0 bbl/d for Liza Destiny.
    dec_destiny = df[(df["period"] == date(2019, 12, 1)) & (df["facility_id"] == "LIZA_DESTINY")]
    assert len(dec_destiny) == 1
    assert dec_destiny.iloc[0]["field_id"] == "LIZA"
    assert dec_destiny.iloc[0]["oil_prod"] == pytest.approx(3000.0, rel=1e-4)

    # Dec 2019 block gas: 3100 kscf / 31 days = 100 Mcf/d -> e3m3/d.
    dec_block = df[(df["period"] == date(2019, 12, 1)) & (df["entity_id"] == "STABROEK")]
    assert len(dec_block) == 1
    assert dec_block.iloc[0]["field_id"] == ""
    assert dec_block.iloc[0]["facility_id"] == ""
    expected_dec_gas = 100.0 * units.volume_factor("mcf", "e3m3")
    assert dec_block.iloc[0]["gas_prod"] == pytest.approx(expected_dec_gas, rel=1e-4)

    # Oct 2026 is the latest partial month (2 of 31 days reported -> divide by 2 elapsed days).
    # Duplicate 02-Oct-2026 keeps last row (120.0), so Destiny = (115 + 120) * 1000 / 2.
    oct_destiny = df[(df["period"] == date(2026, 10, 1)) & (df["facility_id"] == "LIZA_DESTINY")]
    assert oct_destiny.iloc[0]["oil_prod"] == pytest.approx(
        (115.0 + 120.0) * 1000.0 / 2.0, rel=1e-4
    )

    # Oct 2026 block water: 300k/2 bbl/d produced, 1.4M/2 bbl/d injected.
    oct_block = df[(df["period"] == date(2026, 10, 1)) & (df["entity_id"] == "STABROEK")]
    assert oct_block.iloc[0]["water_prod"] == pytest.approx(300_000.0 / 2.0, rel=1e-4)
    assert oct_block.iloc[0]["water_inj"] == pytest.approx(1_400_000.0 / 2.0, rel=1e-4)
    assert oct_block.iloc[0]["gas_inj"] == pytest.approx(
        (2_200_000.0 / 2.0) * units.volume_factor("mcf", "e3m3"), rel=1e-4
    )


def test_parse_standalone_csv_and_future_fpsos() -> None:
    csv_text = "Date,Errea Wittu (kbbl),Future_Vessel_(kbbl)\n16-Nov-2026,150.0,30.0\n"
    table = guyana.parse_production(io.BytesIO(csv_text.encode("utf-8")))
    df = table.to_pandas()
    uaru = df[df["facility_id"] == "ERREA_WITTU"]
    assert len(uaru) == 1
    assert uaru.iloc[0]["field_id"] == "UARU"
    assert uaru.iloc[0]["oil_prod"] == pytest.approx(150_000.0 / 16.0, rel=1e-4)

    future = df[df["facility_id"] == "FUTURE_VESSEL"]
    assert len(future) == 1
    assert future.iloc[0]["oil_prod"] == pytest.approx(30_000.0 / 16.0, rel=1e-4)


@given(
    degrees=st.integers(min_value=0, max_value=89),
    minutes=st.integers(min_value=0, max_value=59),
    seconds=st.floats(min_value=0.0, max_value=59.999, allow_nan=False, allow_infinity=False),
)
def test_dms_to_decimal_invariants(degrees: int, minutes: int, seconds: float) -> None:
    pos = guyana.dms_to_decimal(degrees, minutes, seconds, negative=False)
    neg = guyana.dms_to_decimal(degrees, minutes, seconds, negative=True)
    assert degrees <= pos < degrees + 1.0
    assert neg == pytest.approx(-pos)


@given(
    year=st.integers(min_value=2020, max_value=2025),
    month=st.integers(min_value=1, max_value=12),
    hist_rate=st.floats(min_value=1.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    elapsed_days=st.integers(min_value=1, max_value=28),
    latest_daily=st.floats(min_value=1.0, max_value=500.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=40)
def test_daily_to_monthly_calendar_rate_property(
    year: int,
    month: int,
    hist_rate: float,
    elapsed_days: int,
    latest_daily: float,
) -> None:
    """Historical months divide by days_in_month; the latest partial month uses elapsed days."""
    hist_days = units.days_in_month(year, month)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    lines = ["Date,Destiny_(kbbl)"]
    for day in range(1, hist_days + 1):
        lines.append(f"{year:04d}-{month:02d}-{day:02d},{hist_rate:.4f}")
    for day in range(1, elapsed_days + 1):
        lines.append(f"{next_year:04d}-{next_month:02d}-{day:02d},{latest_daily:.4f}")
    # Pre-filled trailing blank rows must not inflate the elapsed-day denominator.
    lines.append(f"{next_year:04d}-{next_month:02d}-28,")

    table = guyana.parse_production(io.BytesIO("\n".join(lines).encode("utf-8")))
    df = table.to_pandas().sort_values("period").reset_index(drop=True)
    assert len(df) == 2
    assert df.loc[0, "oil_prod"] == pytest.approx(round(hist_rate, 4) * 1000.0, rel=1e-4)
    assert df.loc[1, "oil_prod"] == pytest.approx(round(latest_daily, 4) * 1000.0, rel=1e-4)


@given(
    whole=st.integers(min_value=1_000, max_value=9_999_999),
    frac=st.integers(min_value=0, max_value=99),
)
@settings(max_examples=40)
def test_guyana_thousands_separator_property(whole: int, frac: int) -> None:
    """Comma-grouped numbers in Guyana CSVs parse identically to ungrouped numbers."""
    plain = f"{whole}.{frac:02d}"
    grouped = f"{whole:,}.{frac:02d}"
    bundle_plain = {
        "oil_fpso_csv": f"Date,Destiny_(kbbl)\n2026-10-01,{plain}\n",
        "gas_prod_csv": f"Date,Daily Reported Produced Gas (kscf)\n2026-10-01,{plain}\n",
    }
    bundle_grouped = {
        "oil_fpso_csv": f'Date,Destiny_(kbbl)\n2026-10-01,"{grouped}"\n',
        "gas_prod_csv": f'Date,Daily Reported Produced Gas (kscf)\n2026-10-01,"{grouped}"\n',
    }
    df_plain = guyana.parse_production(io.BytesIO(json.dumps(bundle_plain).encode())).to_pandas()
    df_grouped = guyana.parse_production(
        io.BytesIO(json.dumps(bundle_grouped).encode())
    ).to_pandas()
    assert df_grouped["oil_prod"].dropna().iloc[0] == pytest.approx(
        df_plain["oil_prod"].dropna().iloc[0], rel=1e-6
    )
    assert df_grouped["gas_prod"].dropna().iloc[0] == pytest.approx(
        df_plain["gas_prod"].dropna().iloc[0], rel=1e-6
    )


def test_curated_geo_fields_and_facilities(tmp_path: Path) -> None:
    fields = guyana.build_fields_geo()
    assert len(fields) == 7
    assert set(fields["field_id"]) == {
        "LIZA",
        "PAYARA",
        "YELLOWTAIL",
        "UARU",
        "WHIPTAIL",
        "HAMMERHEAD",
        "LONGTAIL",
    }
    assert fields.is_valid.all()
    area_by_id = dict(zip(fields["field_id"], fields["area_km2"], strict=True))
    assert area_by_id["LIZA"] == pytest.approx(386.0, rel=0.02)
    assert area_by_id["PAYARA"] == pytest.approx(279.6, rel=0.02)
    assert area_by_id["UARU"] == pytest.approx(468.0, rel=0.02)
    assert area_by_id["WHIPTAIL"] == pytest.approx(360.8, rel=0.02)
    assert area_by_id["HAMMERHEAD"] == pytest.approx(156.39, rel=0.02)
    assert area_by_id["LONGTAIL"] == pytest.approx(675.82, rel=0.02)

    facilities = guyana.build_facilities_geo()
    assert len(facilities) == 5
    assert set(facilities["facility_id"]) == {
        "LIZA_DESTINY",
        "LIZA_UNITY",
        "PROSPERITY",
        "ONE_GUYANA",
        "ERREA_WITTU",
    }
    assert (facilities["oil_capacity_bpd"] > 0).all()

    conn = sources.get("guyana")
    with pytest.raises(NotImplementedError):
        conn.fetch_geo(schema.GeoKind.WELLS, tmp_path)


def test_end_to_end_ingest_audit_and_export_web(tmp_path: Path) -> None:
    sheet_urls = {
        882: "https://docs.google.com/spreadsheets/d/e/test-oil/pub?output=csv",
        2062: "https://docs.google.com/spreadsheets/d/e/test-gas/pub?output=csv",
        2063: "https://docs.google.com/spreadsheets/d/e/test-gas-inj/pub?output=csv",
        2064: "https://docs.google.com/spreadsheets/d/e/test-water/pub?output=csv",
    }
    csv_payloads = {
        sheet_urls[882]: (
            "Date,Destiny_(kbbl),Unity Gold_(kbbl),Payara Gold_(kbbl),Golden Arrowhead_kbbl\n"
            "01-Sep-2026,115.0,245.0,250.0,275.0\n"
            "01-Oct-2026,118.0,248.0,252.0,276.0\n"
        ),
        sheet_urls[2062]: (
            "Date,Daily Reported Produced Gas (kscf)\n01-Sep-2026,1200000\n01-Oct-2026,1250000\n"
        ),
        sheet_urls[2063]: (
            "Date,Daily Reported Injected Gas (kscf)\n01-Sep-2026,1100000\n01-Oct-2026,1150000\n"
        ),
        sheet_urls[2064]: (
            "Date,Daily Reported Produced Water (kbpd),Daily Reported Injected Water (kbpd)\n"
            "01-Sep-2026,145.0,690.0\n"
            "01-Oct-2026,150.0,700.0\n"
        ),
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        for chart_id, sheet_url in sheet_urls.items():
            if url.endswith(f"/data-chart/{chart_id}"):
                return httpx2.Response(
                    200,
                    json={"id": chart_id, "content": {"rendered": f'am5.net.load("{sheet_url}")'}},
                )
        if url in csv_payloads:
            return httpx2.Response(200, text=csv_payloads[url])
        return httpx2.Response(404)

    data_root = tmp_path / "data"
    db = store.Store(data_root)
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        summary = db.ingest("guyana", origin="publisher", geo_layers=True, client=client)

    assert summary.production_rows == 10
    assert summary.geo_counts == {"fields": 7, "facilities": 5}

    report = audit.audit_store(root=data_root, source="guyana", reference_date=date(2026, 11, 1))
    assert report.findings == ()

    web_out = tmp_path / "web"
    exported = export_web.export_web(data_dir=data_root, out_dir=web_out, skip_tiles=True)
    assert exported.sources == ("guyana",)
    search = json.loads((web_out / "search" / "index.json").read_text(encoding="utf-8"))
    field_ids = {item["id"] for item in search if item["t"] == "field"}
    fac_ids = {item["id"] for item in search if item["t"] == "facility"}
    assert "LIZA" in field_ids
    assert "LIZA_DESTINY" in fac_ids


def test_guyana_utf8_bom_and_duplicate_fpso_columns(tmp_path: Path) -> None:
    csv_text = "Date,Liza Destiny (kbbl),Liza Phase 1 (kbbl)\n2025-01-01,62.0,31.0\n"
    bom_path = tmp_path / "bom_guyana.csv"
    bom_path.write_bytes(b"\xef\xbb\xbf" + csv_text.encode("utf-8"))
    table = guyana.parse_production(bom_path)
    df = table.to_pandas()
    assert len(df) == 1
    assert df.loc[0, "facility_id"] == "LIZA_DESTINY"
    assert df.loc[0, "oil_prod"] == pytest.approx(93000.0, rel=1e-4)

    bundle_bytes = b"\xef\xbb\xbf" + json.dumps({"oil_fpso_csv": csv_text}).encode("utf-8")
    bundle_table = guyana.parse_production(io.BytesIO(bundle_bytes))
    assert bundle_table.num_rows == 1
