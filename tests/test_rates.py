"""Tests for reporting published rate values that cannot be read as numbers."""

from __future__ import annotations

import io
import warnings
from collections.abc import Callable
from typing import Any

import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st

from ogprod.sources import (
    argentina,
    base,
    brazil,
    colombia,
    guyana,
    italy,
    mexico,
    netherlands,
    uk,
    us_ak,
    us_gom,
)


@given(
    st.lists(
        st.one_of(
            st.none(),
            st.floats(-1e9, 1e9).map(str),
            st.sampled_from(["", "  ", "-", "N/A", "n/d", "NO DISPONIBLE", "nan"]),
        )
    )
)
def test_coerce_rates_is_silent_for_numbers_and_missing_markers(values: list[str | None]) -> None:
    series = pd.Series(values, dtype="object")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = base.coerce_rates(series, "x oil")
    pd.testing.assert_series_equal(result, pd.to_numeric(series, errors="coerce"))


def test_coerce_rates_reports_count_and_samples() -> None:
    series = pd.Series(["1.5", "12,5", "12,5", "abc", None])
    with pytest.warns(base.UnparseableValueWarning, match=r"x oil: 3 .*'12,5', 'abc'"):
        result = base.coerce_rates(series, "x oil")
    assert result.isna().tolist() == [False, True, True, True, True]


@pytest.mark.parametrize(
    "parse",
    [
        lambda bad: brazil.parse_br_number(bad, locale="iso"),
        colombia._parse_numeric_series,
        guyana._parse_numeric_series,
        lambda bad: mexico._sum_gas_mmpcd(
            pd.DataFrame({"g": bad}), {"gas_asoc_mmpcd": "g"}, ("gas_asoc_mmpcd",)
        ),
        lambda bad: uk._combine_gas_rates(
            pd.DataFrame({"g": bad}), {"agasproksm": "g"}, pd.Series([31.0] * len(bad))
        ),
        lambda bad: argentina._extract_rates(
            pd.DataFrame({"g": bad}),
            {argentina._RATE_SPECS[0][0]: "g"},
            pd.Series([31.0] * len(bad)),
        ),
        lambda bad: us_ak._parse_ngl_table(
            pd.DataFrame(
                {
                    "ReportDate": ["2026-01-01"] * 2,
                    "NglProduced": bad,
                    "FieldName": "F",
                    "OperatorName": "O",
                    "AreaName": "A",
                }
            )
        ),
        lambda bad: netherlands._unpivot_stream(
            [{"wellNm": "W", "year": 2026, "jan": bad[0], "feb": bad[1]}], "oil_prod", "liquid"
        ),
        lambda bad: us_gom.parse_production(
            io.BytesIO(
                "\n".join(
                    f'"G07963"," A001","202601","28","O","{oil}","1","0","60817401{i}000","09",'
                    '"MC  807","00689","SHELL","MC807","0","S01","19960701","",""'
                    for i, oil in enumerate(bad, start=10)
                ).encode()
            )
        ),
        lambda bad: italy.parse_production(
            io.BytesIO(
                "Anno;Minerale;Titolo;Regione;Ub;Operatore;Gennaio;Febbraio\n"
                f"2025;Gas;BARBARA;Marche;M;ENI;{bad[0]};{bad[1]}\n".encode()
            )
        ),
    ],
)
def test_connectors_report_unparseable_rates(parse: Callable[[pd.Series], Any]) -> None:
    with pytest.warns(base.UnparseableValueWarning, match="'corrupt'"):
        parse(pd.Series(["1.0", "corrupt"]))
