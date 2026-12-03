# 0011. Multi-country scaling policy: tiered well granularity and split-line All Sources view

Status: accepted

## Context

Adding more jurisdictions to `ogprod` affects Layer 1 (the Python package and Hugging Face
mirror) and Layer 2 (the static Web Explorer hosted on GitHub Pages) very differently:

- **Layer 1 scales selectively per source:** users ingest only the jurisdictions they need
  (`ogprod ingest <source>`), and production is Hive-partitioned by `(source, year)` alongside
  per-source GeoParquet files.
- **Layer 2 is a single static bundle:** `export-web` currently builds one global
  `search/index.json` containing every field, facility, and well across all sources, eagerly
  loads cross-source summary JSONs on page boot, builds one global `ogprod.pmtiles` within
  GitHub Pages' 1 GB artifact limit and a 30-minute workflow timeout, and sums all countries
  together on the `"All Sources"` overview chart.
- **Not all jurisdictions have the same footprint:** offshore and compact regimes typically
  have hundreds to low tens of thousands of high-rate wells where individual well histories are
  analytically valuable. Mature onshore and shale basins (e.g. Mexico wells, Argentina, US
  onshore states, Western Canada/Petrinex) have 50k–1M+ low-rate wells that would dominate
  mirror size, `search/index.json` memory/typing latency, PMTiles size, and CI build time.
- **Summing heterogeneous countries creates chart artifacts:** because regulators start in
  different decades (1941, 1960, 1971, 1975, 2003, 2014...) and publish with different lags
  (1–6 months), summing all sources into a single `"All Sources"` line causes artificial
  left-edge step-ups and a right-edge lag cliff that also drops the `Latest Oil` / `Latest Gas`
  KPI cards whenever one source publishes ahead of the rest.

## Decision

1. **Tiered well granularity by well count and offshore character:**
   - **Offshore / low-well-count sources (< ~30k producing wells)** — e.g. `brazil`,
     `netherlands`, `us-gom`, `us-ak`, `canada-nl`, plus compact field/concession-level
     regimes (`norway`, `uk`, `colombia`, `guyana`, `italy`, `denmark`) — keep well-level
     production where published by the regulator and retain well layers in the mirror and
     Web Explorer.
   - **High-well-count onshore sources (> ~30k wells)** — e.g. `mexico`, `argentina`, US
     onshore states, Western Canada — default to **field-level** production in the public
     Hugging Face mirror and Web Explorer (ingesting a publisher field rollup where available,
     or aggregating well rows to fields during ingestion) and omit high-volume `geo/wells`
     from `search/index.json` (`search_all_wells = False`). Map-tile inclusion is controlled
     independently via `web_wells`: moderate well catalogs (e.g. `mexico` ~33k, `argentina`
     ~85k, which adds ~7.3 MiB and <1 s to `ogprod.pmtiles` at z8–z12) may set
     `web_wells = True` to display well footprints on the map while keeping
     `search_all_wells = False`; massive catalogs (hundreds of thousands to 1M+ wells, such as
     US onshore states or Western Canada) should set `web_wells = False`.
   - **Local Python opt-in remains allowed:** connectors for high-well-count sources may still
     support optional local well-level parsing (`origin="publisher"` / `--files` or an explicit
     opt-in flag, following `mexico.py`) without pushing millions of well rows to the public
     mirror or static site.

2. **Index and query only producing well series in the Web Explorer (with Brazil exception):**
   - By default, `export_web` includes a well in `search/index.json` only when it has
     well-level production history (avoiding dead-end search hits for field-level-only sources
     and non-producing wellbores).
   - **Exception (`Brazil.search_all_wells = True`):** because Brazil is the primary audience
     and exploratory/non-producing ANP wells are frequently looked up by name, all Brazilian
     wells remain indexed in `search/index.json` (producing wells still rank first by latest
     oil rate).
   - The frontend skips DuckDB-WASM Parquet queries when a clicked or searched wellbore
     belongs to a field-level source (`entity_type !== "well"`) or has no recorded production
     years (`fy`/`ly`), flying to its coordinates and displaying wellbore metadata without
     scanning remote Parquet files.

3. **Split-line `"All Sources"` overview instead of a summed total:**
   - On the `"All Sources"` overview (`activeSource === null`, `selection.kind === "overview"`),
     render **separate per-source comparison lines** for the active metric (each source
     starting at its own `first_period` and ending at its own `last_period`), rather than
     summing all countries into one total line. Once the catalog exceeds ~6–8 sources, display
     the top sources with an optional grouped `"Other"` series or source filter.
   - Never forward-fill or impute lagging months (consistent with
     [ADR 0009](0009-anp-gas-gap-handling.md)).
   - Single-source views (`brazil`, `norway`, `mexico`, `uk`, ...) and entity views (`basin`,
     `field`, `facility`, `well`) retain the existing multi-product chart.
   - Overview KPI cards must not read from a ragged summed final month.

4. **Scaling triggers (implemented vs. still deferred):**
   - **~6–10 sources (implemented):** `TopBar` switches from flat pill buttons to a
     dropdown switcher above `SOURCE_PILL_MAX = 6` (with sub-national formatting such as
     `US (GoM)` and `US (AK)`), the map overview computes initial bounds dynamically from
     `meta.sources` bounding boxes, `Source` carries per-source `licence`, `licence_url`,
     `methodology_note`, and `known_gaps`, and the `"All Sources"` comparison chart caps at
     8 lines with an `"Other"` rollup.
   - **Larger mirrors / >8 CI sources (still deferred):** parallelize `update-data.yml`
     per source, cache Hugging Face sync in `deploy-site.yml`, and shard `search/index.json`
     by source if search payload size demands it.

## Consequences

- The public Hugging Face mirror, `search/index.json`, `ogprod.pmtiles`, and GitHub Pages
  builds stay compact and fast as new countries are added.
- High-well-count onshore basins remain accessible in the Web Explorer at field/basin/country
  grain while still allowing optional local well-level analysis in Python.
- The `"All Sources"` landing view eliminates both right-edge lag cliffs and left-edge
  archive-start step-ups, and doubles as an immediate cross-country comparison chart.
- Cross-country combined-total charts are intentionally not the default on `"All Sources"`;
  users needing custom multi-country sums can query `country_monthly.parquet` or Layer 1
  directly with DuckDB.
