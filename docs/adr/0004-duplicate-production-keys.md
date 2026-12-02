# 0004. Duplicate production keys

Status: accepted

## Context

A production table is keyed by `schema.PRODUCTION_KEY`. Some sources publish more than
one row for a key, for different reasons.

## Decision

- `schema.validate_production` rejects duplicate keys: a source must resolve them first.
- **Mexico** sums duplicate `(field_id, period)` field rows and `(entity_id, period)` well
  rows (`_aggregate_duplicate_keys`), e.g. a field reported separately onshore and offshore.
- **Brazil** merges ANP's known pre-2005 state cross-join duplicates **before** field
  split-merging, preferring the row whose state matches the well name's suffix. Two
  non-zero values conflict, raising `SchemaError`, only when they differ by more than
  `_MERGE_RTOL = 0.5%` **and** more than `_MERGE_ATOL = 0.5` (in each rate column's
  canonical unit, e.g. `0.5 bbl/d` ≈ 2.4 m³/month for liquids, covering the 1–2 m³
  rounding differences between the spurious cross-join row and the authoritative row on
  small wells such as FAZENDA BELÉM, 2003-12: Bahia 228.6 m³ vs Ceará 230 m³).
- **Brazil proportional AIP splits**: after duplicate checks complete, `_sum_merged_field_rows`
  canonicalizes Transfer-of-Rights Surplus (`*_ECO`), open-acreage (`AnC_*`), and
  retired unitized offshore slices (`SERRA`/`ARATUM` → `MACAU`) to their parent field
  and **sums** colliding `(entity_id, field_id, facility_id, period)` rate rows across
  all production and injection columns (preserving `NULL` when all inputs are `NULL`).
  ANP allocates each well's monthly production and injection proportionally across these
  contract slices, so summing conserves 100% of physical volume.
- **Argentina** (`_aggregate_rows`): default field grain sums all well rows sharing
  `(field_id, period)` (unassigned fields map to `UNASSIGNED`); opt-in well grain
  (`granularity="well"`) sums duplicate `(entity_id, field_id, period)` rows across all
  rate columns and retains the first non-null metadata (`field_name`, `basin`, `region`,
  `environment`, `operator`).
- **Colombia** (`_aggregate_stream` + `_merge_oil_and_gas`): Socrata oil and gas tables
  publish one row per municipality, so a field spanning multiple municipalities (or
  `MunicipiosNN`) produces duplicate `(field_id, period)` keys. Each stream sorts
  descending by volume so `field_name`, `operator`, and `region` come from the primary
  producing municipality, sums rates per `(field_id, period)`, and then outer-merges oil
  and gas on `(field_id, period)`.
- **USA — Gulf of Mexico (`us-gom`)** (`_parse_ogora_production`): BSEE OGOR-A reports
  per completion/interval; rows are summed to `(API_WELL_NUMBER, field_id, period)`
  (preserving negative prior-period completion adjustments during summation) before
  dropping net-zero rows.
- **USA — Alaska (`us-ak`)** (`_coalesce_merged_frames` + `_parse_ngl_frame`): AOGCC
  well production and injection tables report per pool/completion and are summed
  separately to `(Api, field_id, period)`, then outer-merged into one wide row per well,
  field, and month. Facility NGL rows are summed by `(field_id, period)` and emitted as
  `entity_type = "field"` rows with only `ngl_prod` populated.
- **Guyana** (`_parse_daily_csv` + `_parse_fpso_oil_rows`): daily chart CSVs keep the
  last row when duplicate dates appear, and monthly oil aggregation sums rates across
  `(entity_id, field_id, facility_id, period)` whenever multiple CSV columns map to the
  same `facility_id`.
- **United Kingdom (`uk`)** (`_aggregate_pprs_duplicates`): when field-key aliasing maps
  two PPRS reporting sub-entries sharing the same `UNITNAME` (e.g. `SATURN (ATLAS,
  HYPERION, RHEA)` and `SATURN (ANNABEL)`) onto the same `(entity_id, field_id, period)`,
  rates are summed (preserving `NULL` when all inputs are `NULL`) and metadata comes from
  the dominant producing row.

## Consequences

A new source with duplicates fails validation until its merge rule is decided and
recorded here. Non-overlapping renames (and ANP's pre-2005 duplicate `NORTE DE PESCADA`
→ `DENTAO`) run before duplicate detection so spurious duplicates are never accidentally
summed; basin homonyms (`FAZENDA BELEM`, `BREJINHO`, etc.) run after duplicate detection
so cross-join rows sharing the raw name are deduplicated first.
