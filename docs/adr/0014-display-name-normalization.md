# 0014. Normalize Layer-1 display names centrally while keeping join keys untouched

Status: accepted

## Context

Regulators publish field, facility, and operator names in incompatible casing conventions:
Brazil (ANP), Norway (Sodir), UK (NSTA), Italy (MASE), Colombia (ANH), and Mexico geo layers
use `ALL CAPS`, whereas Guyana, US Alaska, Netherlands (NLOG), US GoM field nicknames, and
Mexico production use mixed/Title Case. Even within a single regulator, historical CSVs drift
in casing (e.g. Brazil's `Iraúna` vs `IRAÚNA` and `Plataforma de Mexilhão` vs `PLATAFORMA DE
MEXILHÃO`), causing inconsistent labels across the Hugging Face Parquet store, DuckDB/SQL
queries, and the Web Explorer.

At the same time, oil & gas names contain domain-specific tokens that naive `.title()`
corrupts: technical block/platform codes (`EC 349 B`, `A.C 11.AG`, `P14-A`, `MC807`),
oilfield and corporate acronyms (`FPSO`, `SSIV`, `SPM`, `LLC`, `S.A.`, `BP`, `ENI`, `OKEA`,
`TotalEnergies`, `ConocoPhillips`), standalone Roman numerals (`Poza Rica XIX`, `Peguita III`),
and multilingual particles (`de`, `da`, `do`, `del`, `di`, `d'`, `y`, `e`, `of`, `on`).

## Decision

1. **Normalize display columns centrally in Layer 1 (`ogprod.naming`):**
   - `schema.validate_production()` normalizes `field_name`, `facility_name`, `operator`, and
     `entity_name` (only when `entity_type == "field"`).
   - `geo.prepare_geo()` normalizes `field_name`, `facility_name`, `facilities.fields`, and
     `operator` across `fields`, `facilities`, and `wells`.
   - Join keys (`entity_id`, `field_id`, `facility_id`, `well_id`), regulator codes
     (`field_code`, `facility_code`), `well_name`, `basin`, and `region` are never modified.

2. **Conservative transformation rules (`naming.normalize_display_name`):**
   - Collapse repeated internal whitespace and strip leading/trailing whitespace on all strings.
   - Only case-transform uniform-case (`ALL CAPS` or `all lowercase`) strings; already
     mixed-case strings are preserved verbatim (modulo whitespace).
   - Preserve technical codes (strings containing digits whose alphabetic tokens are all short
     codes or acronyms) and digit-bearing tokens in uppercase.
   - Preserve pure-consonant abbreviations, dotted abbreviations (`S.A.`, `S.R.L.`), known
     vowel-containing oilfield/corporate acronyms, standalone Roman numerals (excluding
     hyphenated words such as `Bem-Te-Vi`), and CamelCase operator brand names (`GmbH`,
     `TotalEnergies`, `ConocoPhillips`, `ExxonMobil`).
   - Lowercase non-initial multilingual particles (`de`, `da`, `do`, `del`, `di`, `y`, `e`,
     `of`, `on`, `in`, `and`, etc.) and handle apostrophe prefixes (`Val d'Agri`) and `Mc-`
     surnames (`Kerr-McGee`).
   - Leave a character's case unchanged when its upper/lowercase mapping would change the
     string length (`ß` → `SS`, `İ` → `i̇`) or its `schema.normalize_key()` value (dotless `ı` →
     `I`), so idempotence and join-key invariance hold for all Unicode input.

3. **Prefer canonical `geo` display names in Layer-2 rollups:**
   - `export_web._FIELD_MONTHLY_SQL` and `_FACILITY_MONTHLY_SQL` prefer `fields.field_name`
     and `facilities.facility_name` over `production` names so enriched geo labels (such as
     US GoM nicknames `Diana South (AC065)`) appear consistently across rollups and summaries.

## Consequences

- Every Layer-1 consumer (Python/DuckDB, Hugging Face Parquet mirror, QGIS, LLMs, and Web
  Explorer) sees consistent, readable display names without per-connector boilerplate.
- `normalize_display_name` is idempotent and preserves `schema.normalize_key()` invariance,
  so joins, upserts, audit checks, and web URL deep links are unaffected.
- Adopting this change on an existing store / Hugging Face mirror requires a one-time full
  `--refresh` re-ingest (locally for Brazil and Argentina per ADR 0002) and mirror republish.
- Adding a new vowel-containing acronym later affects newly ingested data automatically,
  while already-stored mixed-case partitions require a source refresh to retroactively re-case.
