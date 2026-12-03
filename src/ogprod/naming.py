"""Display-name normalization for canonical Layer-1 tables.

Normalizes ALL-CAPS (and all-lowercase) field, facility, and operator display
names into readable Title Case while preserving:
- already mixed-case publisher strings (only collapsing repeated whitespace),
- technical block/platform/concession codes (e.g. ``EC 349 B``, ``A.C 11.AG``),
- oilfield/corporate acronyms, pure-consonant abbreviations, and Roman numerals,
- multilingual particles (PT/ES/IT/EN/NL/DE/FR) in non-initial positions.

Join keys (``*_id``, ``*_code``) and well names are never modified.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import TYPE_CHECKING

import pandas as pd
import pyarrow as pa

if TYPE_CHECKING:
    import geopandas as gpd

    from ogprod.schema import GeoKind

_LOWERCASE_PARTICLES: frozenset[str] = frozenset(
    {
        "de",
        "da",
        "do",
        "das",
        "dos",
        "del",
        "la",
        "las",
        "los",
        "el",
        "en",
        "y",
        "e",
        "di",
        "della",
        "dello",
        "dei",
        "degli",
        "delle",
        "al",
        "alla",
        "of",
        "on",
        "in",
        "at",
        "by",
        "to",
        "and",
        "the",
        "for",
        "van",
        "der",
        "den",
        "ten",
        "ter",
        "von",
        "du",
        "des",
    }
)

# Vowel-containing acronyms kept uppercase when transforming ALL-CAPS strings;
# consonant-only abbreviations (LLC, SRL, BV, SPM, BVS, PDQ, CMS, etc.) are
# preserved automatically by ``_has_vowel``.
_UPPER_ACRONYMS: frozenset[str] = frozenset(
    {
        "FPSO",
        "FSO",
        "FSRU",
        "FSU",
        "MOPU",
        "MODU",
        "UEP",
        "SSIV",
        "ULQ",
        "FASP",
        "EPMG",
        "HIOS",
        "AUX",
        "CAIS",
        "PLET",
        "PLEM",
        "FPU",
        "PUQ",
        "EOR",
        "ESD",
        "MEG",
        "TEG",
        "HPU",
        "UTC",
        "UTA",
        "UTB",
        "SUTU",
        "PUE",
        "UTE",
        "GASDUC",
        "NAM",
        "RBI",
        "NE",
        "SE",
        "NNE",
        "SSE",
        "ENE",
        "ESE",
        "UK",
        "UKCS",
        "USA",
        "US",
        "GOM",
        "OCS",
        "BA",
        "CE",
        "ES",
        "AL",
        "AM",
        "MA",
        "PE",
        "PA",
        "PI",
        "TO",
        "SA",
        "SAS",
        "AS",
        "ASA",
        "AG",
        "SPE",
        "EP",
        "ENI",
        "OMV",
        "DNO",
        "YPF",
        "CNOOC",
        "TAQA",
        "PRIO",
        "LLOG",
        "ATP",
        "NEO",
        "MOL",
        "OXY",
        "ANP",
        "PEMEX",
        "ANH",
        "OKEA",
        "AIMAG",
        "DYAS",
        "AGIP",
    }
)

_OPERATOR_BRAND_CASING: dict[str, str] = {
    "GMBH": "GmbH",
    "TOTALENERGIES": "TotalEnergies",
    "CONOCOPHILLIPS": "ConocoPhillips",
    "EXXONMOBIL": "ExxonMobil",
}

_VOWEL_RE = re.compile(r"[AEIOUYÀÁÂÃÄÅÆÈÉÊËÌÍÎÏÒÓÔÕÖØÙÚÛÜÝaeiouyàáâãäåæèéêëìíîïòóôõöøùúûüý]")
_ROMAN_RE = re.compile(r"^(?:X{1,3}(?:IX|IV|V?I{0,3})|IX|IV|V?I{1,3}|V)$")
_DOTTED_ABBR_RE = re.compile(r"^[A-Z](?:\.[A-Z])+\.?$")
_SPACE_RE = re.compile(r"\s+")
_PART_SPLIT_RE = re.compile(r"([/\-(),&])")
_APOS_PREFIX_RE = re.compile(r"^([DL])'(.+)$", re.IGNORECASE)
_ALPHA_WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")


@lru_cache(maxsize=4096)
def _map_char(ch: str, *, upper: bool) -> str:
    # Skip mappings that change length (ß→SS, İ→i̇) or the join key (dotless i→I):
    # they would break idempotence and ``normalize_key`` agreement.
    from ogprod.schema import normalize_key

    mapped = ch.upper() if upper else ch.lower()
    if len(mapped) != 1 or normalize_key(mapped) != normalize_key(ch):
        return ch
    return mapped


def _upper(text: str) -> str:
    return "".join(_map_char(ch, upper=True) for ch in text)


def _lower(text: str) -> str:
    return "".join(_map_char(ch, upper=False) for ch in text)


def _is_uniform_case(text: str) -> bool:
    return (text == text.upper() or text == text.lower()) and text.upper() != text.lower()


def _has_vowel(text: str) -> bool:
    return bool(_VOWEL_RE.search(text))


def _is_technical_code(text: str) -> bool:
    """Return True for technical block/platform/concession codes like ``EC 349 B``."""
    if not any(ch.isdigit() for ch in text):
        return False
    words = _ALPHA_WORD_RE.findall(text)
    if not words:
        return True
    return all(len(w) <= 3 or not _has_vowel(w) or w.upper() in _UPPER_ACRONYMS for w in words)


def _title_word(tok: str) -> str:
    if "." in tok and not tok.endswith("."):
        return ".".join(_title_word(part) if part else "" for part in tok.split("."))
    titled = _upper(tok[0]) + _lower(tok[1:])
    if len(titled) >= 4 and titled.startswith("Mc") and titled[2].isalpha():
        return "Mc" + _upper(titled[2]) + titled[3:]
    return titled


def _keep_uppercase(
    tok: str,
    *,
    is_first: bool,
    is_hyphen_part: bool,
    adjacent_to_digit_code: bool,
    next_sep: str,
) -> bool:
    upper = tok.upper()
    if any(ch.isdigit() for ch in tok) or _DOTTED_ABBR_RE.match(upper):
        return True
    bare = upper.rstrip(".")
    if adjacent_to_digit_code and len(bare) <= 2 and bare.isalpha():
        return True
    if next_sep == "&" and len(bare) == 1 and bare.isalpha():
        return True
    if len(bare) >= 2 and bare.isalpha() and not _has_vowel(bare):
        return True
    if bare in _UPPER_ACRONYMS:
        return True
    return not is_hyphen_part and bool(_ROMAN_RE.match(bare)) and (len(bare) >= 2 or not is_first)


def _format_subtoken(
    tok: str,
    *,
    is_first: bool,
    is_hyphen_part: bool,
    adjacent_to_digit_code: bool,
    next_sep: str,
    is_operator: bool,
) -> str:
    upper = tok.upper()
    bare = upper.rstrip(".")
    if is_operator and (brand := _OPERATOR_BRAND_CASING.get(bare)):
        return brand + ("." if tok.endswith(".") else "")
    if _keep_uppercase(
        tok,
        is_first=is_first,
        is_hyphen_part=is_hyphen_part,
        adjacent_to_digit_code=adjacent_to_digit_code,
        next_sep=next_sep,
    ):
        return _upper(tok)
    if match := _APOS_PREFIX_RE.match(tok):
        prefix, rest = match.group(1), match.group(2)
        p_out = _upper(prefix) if is_first else _lower(prefix)
        return f"{p_out}'{_title_word(rest)}"
    if not is_first and tok.lower() in _LOWERCASE_PARTICLES:
        return _lower(tok)
    return _title_word(tok)


def _format_word(word: str, *, is_first_word: bool, is_operator: bool) -> str:
    parts = _PART_SPLIT_RE.split(word)
    has_hyphen = "-" in parts
    has_digit_part = any(any(ch.isdigit() for ch in p) for p in parts)
    out_parts: list[str] = []
    prev_sep = ""
    for p_idx, part in enumerate(parts):
        if _PART_SPLIT_RE.fullmatch(part):
            out_parts.append(part)
            prev_sep = part
            continue
        if not part:
            continue
        next_sep = parts[p_idx + 1] if p_idx + 1 < len(parts) else ""
        is_first = (is_first_word and p_idx == 0) or prev_sep in {"(", "/", "&"}
        out_parts.append(
            _format_subtoken(
                part,
                is_first=is_first,
                is_hyphen_part=has_hyphen,
                adjacent_to_digit_code=has_digit_part and prev_sep in {"-", "/"},
                next_sep=next_sep,
                is_operator=is_operator,
            )
        )
        prev_sep = ""
    return "".join(out_parts)


@lru_cache(maxsize=65_536)
def _normalize_cached(text: str, is_operator: bool) -> str | None:
    cleaned = _SPACE_RE.sub(" ", text).strip()
    if not cleaned:
        return None
    if not _is_uniform_case(cleaned):
        return cleaned
    if not is_operator and _is_technical_code(cleaned):
        return _upper(cleaned)
    words = cleaned.split(" ")
    return " ".join(
        _format_word(word, is_first_word=(idx == 0), is_operator=is_operator)
        for idx, word in enumerate(words)
    )


def normalize_display_name(value: object, *, is_operator: bool = False) -> str | None:
    """Normalize a display name into readable Title Case when ALL-CAPS or all-lowercase.

    Preserves already mixed-case strings (collapsing repeated whitespace only),
    technical codes, acronyms, Roman numerals, and multilingual particles.
    Returns ``None`` for null or blank inputs.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        try:
            if bool(pd.isna(value)):
                return None
        except TypeError, ValueError:
            pass
        value = str(value)
    return _normalize_cached(value, is_operator)


def _normalize_arrow_string_col(col: pa.ChunkedArray, *, is_operator: bool) -> pa.Array:
    """Normalize a string Arrow column, caching unique values for fast bulk conversion."""
    if col.null_count == len(col):
        return col.combine_chunks()
    cache: dict[str | None, str | None] = {None: None}
    out: list[str | None] = []
    for raw in col.to_pylist():
        if raw in cache:
            out.append(cache[raw])
        else:
            norm = normalize_display_name(raw, is_operator=is_operator)
            cache[raw] = norm
            out.append(norm)
    return pa.array(out, type=pa.string())


def _normalize_entity_name_col(
    entity_type: pa.ChunkedArray,
    entity_name: pa.ChunkedArray,
) -> pa.Array:
    """Normalize ``entity_name`` only on ``entity_type == 'field'`` rows (preserve well names)."""
    types_set = set(entity_type.unique().to_pylist())
    if "field" not in types_set:
        return entity_name.combine_chunks()
    cache: dict[str, str] = {}
    out: list[str] = []
    for etype, raw in zip(entity_type.to_pylist(), entity_name.to_pylist(), strict=True):
        if etype != "field":
            out.append(raw)
        elif raw in cache:
            out.append(cache[raw])
        else:
            norm = normalize_display_name(raw, is_operator=False) or ""
            cache[raw] = norm
            out.append(norm)
    return pa.array(out, type=pa.string())


def normalize_production_names(table: pa.Table) -> pa.Table:
    """Return ``table`` with display-name columns normalized (join keys untouched)."""
    if table.num_rows == 0:
        return table
    updates: dict[str, pa.Array] = {
        "entity_name": _normalize_entity_name_col(
            table.column("entity_type"), table.column("entity_name")
        ),
        "field_name": _normalize_arrow_string_col(table.column("field_name"), is_operator=False),
        "facility_name": _normalize_arrow_string_col(
            table.column("facility_name"), is_operator=False
        ),
        "operator": _normalize_arrow_string_col(table.column("operator"), is_operator=True),
    }
    out = table
    for name, arr in updates.items():
        idx = out.schema.get_field_index(name)
        out = out.set_column(idx, out.schema.field(idx), arr)
    return out


def _normalize_series(series: pd.Series, *, is_operator: bool) -> pd.Series:
    if series.isna().all():
        return series
    uniques = series.dropna().unique().tolist()
    mapping = {u: normalize_display_name(u, is_operator=is_operator) for u in uniques}
    return series.map(mapping).astype("string")


def normalize_geo_names(gdf: gpd.GeoDataFrame, kind: GeoKind) -> gpd.GeoDataFrame:
    """Return a copy of ``gdf`` with display-name columns normalized for ``kind``."""
    from ogprod.schema import GeoKind as SchemaGeoKind

    if len(gdf) == 0:
        return gdf
    out = gdf.copy()
    col_specs: dict[SchemaGeoKind, tuple[tuple[str, bool], ...]] = {
        SchemaGeoKind.FIELDS: (("field_name", False), ("operator", True)),
        SchemaGeoKind.FACILITIES: (
            ("facility_name", False),
            ("fields", False),
            ("operator", True),
        ),
        SchemaGeoKind.WELLS: (("field_name", False), ("operator", True)),
    }
    for col, is_op in col_specs[kind]:
        if col in out.columns:
            out[col] = _normalize_series(out[col], is_operator=is_op)
    return out
