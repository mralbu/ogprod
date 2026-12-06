# ogprod v2 — Data & Storage Architecture

This document specifies how `ogprod` downloads, normalizes, stores, and exports public oil & gas production, injection, and geospatial data for local analytics (Python / DuckDB / QGIS), the standalone local explorer (`ogprod serve`), and the static web explorer (`ogprod export-web` + MapLibre GL JS + DuckDB-WASM + PMTiles).

Priority order of built-in sources:
1. **Brazil — ANP** (1941–present well-level production & injection, fields, wells, platforms/FPSOs)
2. **Norway — Sodir** (1971–present field-level production, field polygons, facilities, wellbores)
3. **Mexico — SENER / ex-CNH SIH** (1960–present field-level + well parser & spatial layers)
4. **United Kingdom — NSTA** (1975–present field-level offshore + onshore production & water/gas injection, fields, surface facilities, wellbores)
5. **Argentina — Secretaría de Energía (*Capítulo IV*)** (2006–present field-level rollup default + optional local well parser for oil, gas, water, and water/gas/CO₂ injection; field polygons and well points)
6. **Netherlands — NLOG (TNO)** (2003–present well-level onshore + Dutch North Sea oil, condensate, gas, water production and water/gas injection; field polygons, mining facilities, and hydrocarbon wells via OGC WFS)
7. **Colombia — ANH / `datos.gov.co` + SGC BIP** (2014–present field-level oil & gas; reconciled RUTY field polygons + sedimentary basins, SGC BIP wellbores)
8. **USA — Federal Offshore Gulf of Mexico (BSEE / BOEM *OGOR-A*)** (1996–present well-level oil, gas, water; BOEM block-dissolved field polygons, BSEE structures, Gulf boreholes)
9. **USA — Alaska (AOGCC / ADNR)** (1919–present well-level oil, gross gas, water + water/gas injection and field-level NGL; ADNR Unit/Participating Area polygons, AOGCC wells)
10. **Guyana — Ministry of Natural Resources (PMP)** (2019–present per-FPSO oil + Stabroek block gas/water/injection; 7 Stabroek PPL Annex A field ringfences and 5 active FPSOs with capacities)
11. **Italy — MASE / UNMIG** (2004–present concession-level oil, condensate, LPG, gas with mass-to-barrel conversion per ADR 0013; concession polygons, platforms & onshore plants, productive wells)
12. **Denmark — Danish Energy Agency (ENS)** (2018–present field-level oil, gas, water from monthly HTML/PDF reports; field delineations, offshore installations, wells)

For the broader global survey of candidate countries, regulators, spatial layers, and expansion trade-offs, see [data-sources.md](data-sources.md).

---

## 1. Space-Efficient Data Pipeline

```text
Regulator Portals (CSV / WFS / GeoJSON — requesting only needed columns where supported)
        │
        ▼  `ogprod ingest <source>` (stream to temp, parse & project immediately, discard raw by default)
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer 1 — Canonical Store  (data/store/  &  HF mirror mralbu/ogprod)    │
│   manifest.json                                    (URLs, SHA-256, cov) │
│   production/source=<src>/year=<yyyy>/data.parquet (wide, float32, ZSTD)│
│   geo/wells/<src>.parquet                          (GeoParquet 1.1)     │
│   geo/fields/<src>.parquet                         (GeoParquet 1.1)     │
│   geo/facilities/<src>.parquet                     (GeoParquet 1.1)     │
└─────────────────────────────────────────────────────────────────────────┘
        │
        ├──► `ogprod serve` (live local DuckDB-backed HTTP explorer over Layer 1; optional `--tiles`)
        │
        ▼  `ogprod export-web` (read-only derived extracts for static hosting)
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer 2 — Web Viz Artifacts  (site/public/data/)                        │
│   meta.json & llms.txt          (catalog, attribution, gaps, LLM guide) │
│   tiles/ogprod.pmtiles          (MapLibre vector tiles: fields/fac/well)│
│   rollups/{country,basin,field,facility}_monthly.parquet                │
│   rollups/{country,basin}_monthly.json & {fields,facilities}_summary    │
│   rollups/{field,facility}_monthly/<src>.json   (lazy per-source shards)│
│   search/index.json             (lazy global entity search index)       │
│   (Well drill-down queries Layer-1 HF Parquet via lazy DuckDB-WASM)     │
└─────────────────────────────────────────────────────────────────────────┘
```

### Space-saving choices

- **No permanent raw hoard by default:** `ingest` streams remote files to a temporary directory, projects strictly the canonical columns, writes compressed Parquet/GeoParquet, and deletes the temporary raw file (`--keep-raw` is available if you want raw files retained for inspection).
- **WFS / ArcGIS column projection:** GeoServer WFS queries request only the required attributes via `propertyName=...`, FactMaps ArcGIS queries use `outFields=...`, and parsers drop any unused upstream fields immediately.
- **`float32` rates & metrics + ZSTD:** All production/injection rates and physical dimensions (`water_depth_m`, `area_km2`, capacities) use `float32` (~7.2 significant digits — far finer than meter accuracy; DuckDB accumulates `SUM(FLOAT)` in `float64`), paired with ZSTD level-6 compression and dictionary-encoded strings.
- **Incremental refreshes via `manifest.json`:** Records `(url, sha256, bytes, ingested_at)` and publisher attribution (`country`, `country_code`, `publisher`, `docs_url`) per source so historical years aren't re-downloaded unless `--refresh` is requested.

Default local root: `$OGPROD_DATA` (fallback `$XDG_DATA_HOME/ogprod`, else `~/.local/share/ogprod`). Inside a repo checkout, `--data-dir ./data` overrides it (`/data/` is gitignored).

---

## 2. Canonical Schemas (Layer 1)

### 2.1 Production & Injection Table (`store/production/source=<src>/year=<yyyy>/data.parquet`)

**Wide format** — one row per `(source, entity_type, entity_id, field_id, facility_id, period)`. All rates are **calendar-day averages** over the production month (`monthly_volume / days_in_month`), stored in `float32` with unit metadata attached to every Arrow field:

| Column | Arrow Type | Unit | Nullable | Description |
|---|---|---|---|---|
| `source` | `string` | — | no | Country / jurisdiction slug (`"brazil"`, `"norway"`, `"mexico"`, `"us-gom"`, `"us-ak"`, …) |
| `entity_type` | `string` | — | no | Reporting grain: `"well"` or `"field"` |
| `entity_id` | `string` | — | no | Source-native identifier (`Poço` for ANP, `NPDID` for Sodir) |
| `entity_name` | `string` | — | no | Human-readable entity name |
| `field_id` | `string` | — | no | Normalized field key (joins `geo/fields`; `""` if unreported) |
| `field_name` | `string` | — | yes | Human-readable field name |
| `facility_id` | `string` | — | no | Normalized platform/FPSO/station key (joins `geo/facilities`; `""` if unreported) |
| `facility_name` | `string` | — | yes | Human-readable installation name (e.g. `FPSO ALMIRANTE BARROSO`) |
| `basin` | `string` | — | yes | Sedimentary basin |
| `region` | `string` | — | yes | State / province / sea area |
| `environment` | `string` | — | yes | `"onshore"` or `"offshore"` |
| `operator` | `string` | — | yes | Operator name (when reported on production rows) |
| `period` | `date32` | — | no | First day of the production month (`YYYY-MM-01`) |
| `oil_prod` | `float32` | `bbl/d` | yes | Daily average crude oil production |
| `condensate_prod` | `float32` | `bbl/d` | yes | Daily average condensate production |
| `ngl_prod` | `float32` | `bbl/d` | yes | Daily average NGL production (e.g. Sodir) |
| `gas_prod` | `float32` | `e3m3/d` (`10³ m³/d`) | yes | Daily average total gas production (associated + non-associated) |
| `water_prod` | `float32` | `bbl/d` | yes | Daily average produced water |
| `water_inj` | `float32` | `bbl/d` | yes | Daily average water injection (secondary recovery + disposal) |
| `gas_inj` | `float32` | `e3m3/d` (`10³ m³/d`) | yes | Daily average hydrocarbon gas injection |
| `co2_inj` | `float32` | `e3m3/d` (`10³ m³/d`) | yes | Daily average CO₂ injection |

Design rules:
- **Gas unit clarity:** `gas_prod`, `gas_inj`, and `co2_inj` use **`e3m3/d`** (`10³ m³/d`, thousand `m³/day`). We avoid bare `Mm³/d` (ambiguous internationally: `10³ m³` in Brazil vs `10⁶ m³` in SI/Europe) and `km³/d` (cubic kilometer = `10⁹ m³` in SI). ANP's `Mm³` CSV columns (*Mil m³*) are already in `10³ m³`, so parsing simply divides by calendar `days_in_month`.
- **`NULL` vs `0.0`:** `NULL` means unreported; `0.0` means reported zero.
- **No double-counted rollups in Layer 1:** Well-level sources (Brazil/ANP) store well rows carrying `field_id` and `facility_id`; field- and platform-level rates sum cleanly in SQL or Layer 2 `rollups/`. Field-level-only sources (Norway/Sodir) store `entity_type = "field"`.
- **Upsert semantics:** Regulators restate prior months. Writing a batch replaces stored rows matching `(source, entity_type, entity_id, field_id, facility_id, period)` within each affected `(source, year)` partition, sorted by `(entity_type, entity_id, period)` and written atomically via temp file + `Path.replace`.
- **Display-name normalization:** `schema.validate_production()` and `geo.prepare_geo()` normalize uniform-case display names (`field_name`, `facility_name`, `operator`, and field-grain `entity_name`) via `ogprod.naming` while leaving join keys, regulator codes, `well_name`, `basin`, and `region` untouched (see [ADR 0014](adr/0014-display-name-normalization.md)).

---

### 2.2 Spatial / Entity Tables (`store/geo/<kind>/<source>.parquet`)

All spatial tables are written as **GeoParquet 1.1** in **`EPSG:4326`**:
- Invalid polygons repaired with `make_valid()`.
- Coordinates validated within `|lon| <= 180`, `|lat| <= 90`.
- Missing geometries are allowed (`geometry = NULL`) so entities without coordinates still join for metadata.
- Only canonical columns are kept — unused GeoServer/CSV columns are dropped.
- Non-null geometries are sorted by **Hilbert curve distance** and written with a GeoParquet 1.1 **`bbox` covering struct** (`{xmin, ymin, xmax, ymax}`) and ZSTD level-6 compression.

#### `geo/fields/<source>.parquet` (`Polygon` / `MultiPolygon`)
`source`, `field_id`, `field_code`, `field_name`, `basin`, `region`, `environment`, `operator`, `status`, `primary_fluid`, `discovery_date`, `production_start_date`, `water_depth_m` (`float32`), `area_km2` (`float32`), `geometry`.

#### `geo/facilities/<source>.parquet` (`Point` — Platforms, FPSOs, UEPs)
`source`, `facility_id`, `facility_code`, `facility_name`, `facility_type`, `fields`, `basin`, `operator`, `status`, `start_year` (`int32`), `water_depth_m` (`float32`), `oil_capacity_bpd` (`float32`), `gas_capacity_e3m3d` (`float32`), `export_system`, `geometry`.

#### `geo/wells/<source>.parquet` (`Point`)
`source`, `well_id`, `well_name`, `field_id`, `field_name`, `basin`, `region`, `environment`, `operator`, `status`, `lift_method`, `spud_date`, `completion_date`, `production_start`, `production_end`, `geometry`.

---

## 3. Source-by-Source Download & Mapping Plan

### 3.1 Priority 1 — Brazil (ANP)

ANP's [**Fase de Desenvolvimento e Produção**](https://www.gov.br/anp/pt-br/centrais-de-conteudo/dados-abertos/fase-de-desenvolvimento-e-producao) portal publishes the entire **1941–2026** onshore + offshore archive directly as plain CSVs (requires a descriptive `User-Agent` header; default `python-httpx` gets 403 from `gov.br`).

| Dataset | Live Endpoint | Notes | Target Table |
|---|---|---|---|
| Well production & injection (`mar` 1941–2026, `terra` 1941–2026) | `.../arquivos-producao-de-petroleo-e-gas-natural-nacional/{pm,pt}/**/*.csv` (127 files, discovered from page HTML) | Unified 21-column CSV; newer files wrap headers in `[...]`. Drops unused exotic injection columns (`vapor`, `polímeros`, `nitrogênio`, `outros`). | `production` |
| Platforms / FPSOs (`lpo`) | `.../lpo/dados-abertos-plataformas-operacao.csv` (~20 KB) | Coordinates (`LATITUDE`/`LONGITUDE`), FPSO classification, water depth, oil (`bbl/d`) & gas (`Mil m³/d` = `e3m3/d`) capacities. | `geo/facilities` |
| Field polygons + metadata | WFS `BD_ANP:CAMPOS_PRODUCAO_SIRGAS` (`propertyName=...`) + `extracao-campo.csv` + `extracao-campo-devolvido.csv` | Polygons dissolved by field key; relinquished historical fields kept as metadata rows. | `geo/fields` |
| Well coordinates + lifecycle | `informacoes-sobre-pocos/situacao-pocos-1939-2026.csv` (~6.4 MB, single file with DMS coordinates, status, lift method, dates) — or WFS `BD_ANP:POCOS_SIRGAS` (`propertyName=...`) | Drops unused columns immediately; DMS coordinates parsed cleanly to `EPSG:4326` `Point`. | `geo/wells` |

**ANP data-quality rules:**
1. Merge pre-2005 / 2005-terra state cross-join duplicates preferring the row whose `Estado` matches the well name's state suffix; raise `SchemaError` if two non-zero values disagree by > 0.5% and > 0.5 bbl/d (see [ADR 0004](adr/0004-duplicate-production-keys.md)).
2. Coalesce `Instalação = Não Informado` splits with empty volumes into the real installation row.
3. Never impute well-level rows for the `2003-07 .. 2005-06` gas gap (~5% of wells reporting gas); emit a warning in Layer 1, backfill `country_monthly` from ANP's official `ppgn-el` aggregate series, and mask `basin_monthly` in Layer 2 (see [ADR 0009](adr/0009-anp-gas-gap-handling.md)).

### 3.2 Priority 2 — Norway (Sodir)

- **Production:** FactPages `field_production_monthly` CSV (1971–present, single ~2 MB file): oil, condensate, NGL, produced water (`Mill Sm³` → `bbl/d`), and gas (`Bill Sm³` → `e3m3/d`). Grain: `entity_type = "field"`, `entity_id = NPDID`.
- **Geo (FactMaps ArcGIS DataService, requesting only needed attributes via `outFields=` and paginating with `resultOffset`):**
  - `geo/fields`: layer `7100` (`field`, 142 fields, dissolved by `fldNpdidField`).
  - `geo/facilities`: layer `6000` (`facility`, ~1,229 platforms/FPSOs/subsea templates with water depth & startup year).
  - `geo/wells`: layer `5000` (`wellbore`, ~9,884 wellbores paginated in chunks of 2,000, linked to `field_id`).

### 3.3 Priority 3 — Mexico (SENER / ex-CNH SIH)

- **Production (`sih-hidrocarburos.energia.gob.mx/downloads/`):**
  - `PRODUCCION_CAMPOS.csv` (1960–present, ~18 MB, default on `ingest mexico`): field-level daily rates — oil, condensate, water (`Mbd` = thousand bbl/d → `bbl/d`), associated + non-associated gas (`MMpcd` = million scf/d → `e3m3/d`).
  - `PRODUCCION_POZOS.zip` / `POZOS_COMPILADO.csv` (1930–present, ~155 MB): well-level daily rates, auto-detected by `parse_production` when ingested via `--files`.
- **Geo (`mapa-hidrocarburos.energia.gob.mx` public shapefile export API):**
  - `geo/fields`: `cmp_cmp_rsv` (477 field polygons, `EPSG:4326`; drops 1P/2P/3P reserve columns), enriched with `basin` via area-weighted overlay against `geo_petro_prov` (Provincias Petroleras, `EPSG:6372`; see [ADR 0010](adr/0010-basin-and-region-enrichment.md)).
  - `geo/facilities`: `v_iftep_instalaciones` (1,363 platforms/installations, `EPSG:4326`).
  - `geo/wells`: 6 regional well layers (`v_zon_pozos_{burgos,tampico,ver,cuenca_sur,agu_som,agu_pro}`).

### 3.4 Priority 4 — United Kingdom (NSTA)

- **Production & injection (NSTA Open Data Hub hosted ArcGIS FeatureServer, paginated per `PERIODYR`):**
  - `UKCS_hydrocarbon_field_production_reports_PPRS_points_(WGS84)` (1975–present, offshore + onshore): oil (`OILPRODM3`), condensate (`GCONDVOL`), produced water (`WATPRODVOL`), injected water (`INJWATVOL`, `m³` → `bbl/d`), associated + dry gas (`AGASPROKSM` + `DGASPROKSM`), and injected gas (`GASINJVOL`, `kSm³` → `e3m3/d`). Grain: `entity_type = "field"`, `entity_id = normalize_key(UNITNAME)`, `field_id = resolve_field_key(FIELDNAME)` (reconciling `[Part of X]` / operator brackets to determined fields), `region` expanded from `FIELDAREA` (`Northern/Central/Southern North Sea`, `West of Shetland`, `Irish Sea`, `Onshore`).
- **Geo (NSTA Open Data Hub ArcGIS FeatureServers, WGS84):**
  - `geo/fields`: `Offshore_hydrocarbon_fields_(WGS84)` + `Onshore_hydrocarbon_fields_(WGS84)` dissolved by `resolve_field_key` (collapsing `(oil)`/`(gas)`/`(cond)` splits and merging cross-shoreline fields such as Wytch Farm).
  - `geo/facilities`: `UKCS offshore infrastructure surface points WGS84` (platforms, FPSOs, terminals, export pipeline system, start year; active layer ID discovered dynamically from service metadata).
  - `geo/wells`: `UKCS_offshore_wellbore_top_holes_(WGS84)` + `UKCS onshore petroleum wells top holes WGS84` (spud/completion dates, operator, status, `field_id`, onshore county).

### 3.5 Priority 5 — Argentina (Secretaría de Energía — Capítulo IV)

- **Production & injection (`datos.energia.gob.ar` CKAN catalog `produccion-de-petroleo-y-gas-por-pozo`, per-year CSVs 2006–present, CC BY 4.0):**
  - Oil (`prod_pet`), produced water (`prod_agua`), and water injection (`iny_agua`, `m³` → `bbl/d`); gas (`prod_gas`), gas injection (`iny_gas`), and CO₂ injection (`iny_co2`, `10³ m³` → `e3m3/d`), covering both conventional basins and Vaca Muerta unconventional wells.
  - Per [ADR 0011](adr/0011-multi-country-scaling-and-overview.md), default ingestion aggregates ~85k wells to **field (*yacimiento*) grain** (`entity_type = "field"`, `field_id = normalize_key(areayacimiento)` with concession fallback) so the mirror and Web Explorer stay compact, while local well-level parsing remains available in Python via `parse_production(..., granularity="well")` or `parse_well_production(...)`.
  - Basin (`cuenca`) and province (`provincia`) names are normalized and kept distinct ([ADR 0010](adr/0010-basin-and-region-enrichment.md)); `Estado Nacional` / marine basins classify as `"offshore"`.
- **Geo (`EPSG:4326`, `web_wells = True`, `search_all_wells = False` per ADR 0011):**
  - `geo/fields`: `produccion-hidrocarburos-yacimientos` (SHP / GeoJSON CSV) dissolved by normalized `field_id`.
  - `geo/wells`: `Capítulo IV - Pozos` (GeoJSON/WKB CSV or SHP, fallback to `Listado de pozos cargados por empresas operadoras`) exported to `ogprod.pmtiles` map tiles (`web_wells = True`) and excluded from `search/index.json` (`search_all_wells = False`).
  - `geo/facilities`: not published in Capítulo IV.

### 3.6 Priority 6 — Netherlands (NLOG / TNO)

- **Production & injection (`nlog.nl/nlog-mapviewer-api/rest/prodfigures/well`, 2003–present, onshore + Dutch North Sea):**
  - Well-level monthly volumes (`entity_type = "well"`, `web_wells = True` per [ADR 0011](adr/0011-multi-country-scaling-and-overview.md) — ~1,550 producing wells across all history, well below the 30k threshold): crude oil (`Sm³` → `bbl/d`), condensate (`Sm³` → `bbl/d`), produced water (`m³` → `bbl/d`), injected water (`m³` → `bbl/d`), and natural gas produced & injected (`1000 Nm³` at 0 °C → 15 °C `Sm³` via `* 288.15 / 273.15` → `e3m3/d`, matching the 15 °C standard conditions used by Sodir/NSTA/ANP and disclosed via `methodology_note`).
  - Historical years are fetched in 5-year chunks (`2003–2007`, …) per onshore (`location="L"`) / offshore (`location="S"`), with individual yearly bundles for the last two years so incremental `--recent` refreshes only re-fetch recent data.
- **Geo (`gdngeoservices.nl/geoserver/nlog/ows` OGC WFS, `EPSG:23031` ED50 / UTM 31N → `EPSG:4326`):**
  - `geo/fields`: `nlog:gdw_ng_field_utm` (567 hydrocarbon fields; `area_km2` computed in `EPSG:23031`, invalid polygons repaired with `make_valid()`, 100% join to `production.field_id`).
  - `geo/facilities`: `nlog:GDW_NG_FACILITY_UTM` (hydrocarbon platforms, satellites, subsea structures, production locations; geothermal `GTI` installations excluded).
  - `geo/wells`: `nlog:gdw_ng_wll_all_utm` (hydrocarbon/storage/observation boreholes deduplicated to canonical `WELL_NAME` preferring main boreholes `BRH` over sidetracks).

### 3.7 Priority 7 — Colombia (ANH / `datos.gov.co`)

- **Production (`datos.gov.co` Socrata Open Data API, 2014–present, CC BY-SA 4.0):**
  - Field-level monthly volumes (`entity_type = "field"`, `web_wells = True`, `search_all_wells = False` per [ADR 0011](adr/0011-multi-country-scaling-and-overview.md)): crude oil (`fdvb-hsrf`, `produccion_bls` in barrels → `bbl/d`) and natural gas (`5dux-bfvx`, `produccionkpc` in thousand cubic feet / Mcf → `e3m3/d`).
  - Rows spanning multiple municipalities for the same `(field_id, period)` (including `MunicipiosNN`) are summed; blank-`campo` placeholder rows are dropped; `departamento` is normalized into `region` (`DEPARTAMENTO NN` → `NULL`).
  - Historical years are fetched in 5-year chunks (`2014–2018`, …) with individual yearly bundles for the last two years so incremental `--recent` refreshes only re-fetch recent data.
- **Geo (`EPSG:4326`, `geo/fields` + `geo/wells`):**
  - `geo/fields`: official ANH RUTY reservoir ring-fence polygons (`Yacimientos:Yacimientos` OGC WFS, 892 reservoirs dissolved by `field_id`, with `area_km2` computed in `EPSG:9377`), reconciled against Socrata field names via exact, loose normalized key (`UNIFICADO`/articles/plurals/abbreviations), unambiguous point-in-polygon, and unique `UNIFICADO` token matching (~99.2% of 2024 oil and ~97.8% of 2024 gas). Unreconciled fields keep `geometry = NULL` metadata rows (retaining `basin`, `region`, `operator`, and searchability without rendering point circles on the map). All geolocated fields are enriched with `basin` and `environment` from ANH Geovisor's `Cuenca Sedimentaria` polygons (`GEOVISOR_v32/ANH_InsGDB/MapServer/4`, `maxAllowableOffset=0.001`).
  - `geo/wells`: Servicio Geológico Colombiano (SGC) Banco de Información Petrolera (`EPIS/EPIS_V2/MapServer/0`, ~27.5k Colombian hydrocarbon wellbores fetched via `OBJECTID`-range chunking, 4D PointZM stripped to 2D `EPSG:4326`, `1900-01-01` sentinel dates filtered). Exported to `ogprod.pmtiles` map tiles (`web_wells = True`) and excluded from `search/index.json` (`search_all_wells = False`).

### 3.8 Priority 8 — USA Federal Offshore Gulf of Mexico (BSEE / BOEM *OGOR-A*)

- **Production (`data.bsee.gov/Main/OGOR-A.aspx`, 1996–present, US federal public domain):**
  - Well-level monthly volumes (`entity_type = "well"`, `web_wells = True`, `search_all_wells = False` per [ADR 0011](adr/0011-multi-country-scaling-and-overview.md)) from fixed 19-column headerless comma-delimited ASCII ZIPs (`ogora{YYYY}delimit.zip` plus rolling `ogoradelimit.zip`): crude oil (`MON_O_PROD_VOL`, bbl → `bbl/d`), gas (`MON_G_PROD_VOL`, Mcf → `e3m3/d`), and produced water (`MON_WTR_PROD_VOL`, bbl → `bbl/d`).
  - Multiple completions/intervals per well are summed to `(API_WELL_NUMBER, field_id, period)` and ~40% all-zero status rows are dropped. `INJECTION_VOLUME` is ignored because OGOR-A does not distinguish injected fluid type.
  - `basin` is left `NULL` and `region` carries the expanded BOEM OCS protraction area name (e.g. `Mississippi Canyon`, `Green Canyon`, `Walker Ridge`, `Keathley Canyon`) per [ADR 0010](adr/0010-basin-and-region-enrichment.md).
- **Geo (`EPSG:4267` NAD 27 → `EPSG:4326`, all three layers):**
  - `geo/fields`: BOEM clipped OCS block polygons (`blk_clip.zip`) joined to BOEM's Field-to-Block master list (`mastdatadelimit.zip`) and dissolved by `FIELD_NAME_CODE` (~1,485 block-dissolved field ring-fence polygons, `area_km2` in `EPSG:5070`), enriched with official field nicknames (`appendcdelimit.zip`, e.g. `Mars-Ursa (MC807)`, `Thunder Horse (MC778)`, `Atlantis (GC743)`). Unmatched fields stay as `geometry = NULL` metadata rows.
  - `geo/facilities`: BSEE Platform Structures (`PlatStrucRawData.zip` → `mv_platstruc_structures.txt`, ~7,091 structures with water depth ft → m, structure type, operator, install/removal dates).
  - `geo/wells`: BSEE Boreholes (`BoreholeRawData.zip` → `mv_boreholes_all.txt`, filtered to `REGION_CODE == "G"`, ~55.6k Gulf boreholes with 12-digit `API_WELL_NUMBER`, status, operator, and spud/TD dates).

### 3.9 Priority 9 — USA Alaska (AOGCC Data Miner + ADNR GIS)

- **Production & injection (`aogcccdnstorage.blob.core.windows.net/dataminerzip/`, 1919–present, State of Alaska public records):**
  - Open Azure Blob Storage daily bulk ZIPs (`DataMinerAll.zip` ~32 MB for full history, or bundled `wellproductionpost2000.zip` + `wellinjection.zip` + `naturalgasliquid.zip` + `wells.zip` for `--recent` / post-2000 refreshes) — completely credential-free, no VPN, and bypasses DataDome on the HTML portal (`commerce.alaska.gov`).
  - Well-level monthly volumes (`entity_type = "well"`, `web_wells = True`, `search_all_wells = False` per [ADR 0011](adr/0011-multi-country-scaling-and-overview.md) — ~12k wells / ~6.3k producing wells): crude oil (`OilProduced`, bbl → `bbl/d`), gross gas (`GasProduced`, Mcf → `e3m3/d`, including reinjected North Slope gas), produced water (`WaterProduced`, bbl → `bbl/d`), liquid/water injection (`LiquidVolume`, bbl → `bbl/d`), and gas injection (`GasVolume`, Mcf → `e3m3/d`). Multi-pool well-months are summed to `(Api, field_id, period)`, all-zero shut-in rows and pre-1919 sentinel dates (`1900-01-01`) are dropped, and production + injection are outer-merged into canonical wide rows.
  - Facility-level NGL (`naturalgasliquid.xlsx`, 1968–present, bbl → `bbl/d`) is aggregated by `(field_id, period)` and emitted as `entity_type = "field"` rows with only `ngl_prod` populated so country/basin/field rollups include NGL with zero double counting.
- **Geo (`EPSG:4326`, `geo/fields` + `geo/wells`):**
  - `geo/fields`: ADNR Division of Oil & Gas `Unit_Boundary_Current_` (46 polygons) + `Participating_Area_Boundary_Current` (99 polygons; dissolves sub-unit PAs such as McArthur River, Birch Hill, and Whiskey Gulch), with `area_km2` computed in Alaska Albers (`EPSG:3338`), reconciled to AOGCC `FieldName` keys, plus `geometry = NULL` metadata rows from `wells.zip` for retired/non-unitized producing fields.
  - `geo/wells`: AOGCC `wells.zip` (~12,080 boreholes with 14-digit API, NAD 83 `EPSG:4269` coordinates with Alaska-bounded NAD 27 `EPSG:4267` fallback, `Offshore` flag, operator, status, and spud/completion dates).
  - `geo/facilities`: omitted because AOGCC `facilities.xlsx` lacks coordinates and well production rows do not link to `FacilityNumber`.

### 3.10 Priority 10 — Guyana (Ministry of Natural Resources — *PMP*)

- **Production & injection (`petroleum.gov.gy`, Dec 2019–present, public open data):**
  - Resolves live Google Sheets CSVs referenced by the Ministry of Natural Resources Petroleum Management Programme WordPress charts (`882`, `2062`, `2063`, `2064`), aggregating daily per-FPSO oil (`Liza Destiny`, `Liza Unity`, `Prosperity`, `ONE GUYANA`, `Errea Wittu`) plus Stabroek block gas, produced water, water injection, and gas injection into monthly calendar-day rates.
- **Geo (`EPSG:4326`, `web_wells = False`):**
  - `geo/fields`: 7 Stabroek Petroleum Production Licence (PPL) Annex A development ring-fence polygons (`Liza`, `Payara`, `Yellowtail`, `Uaru`, `Whiptail`, `Hammerhead`, `Longtail`).
  - `geo/facilities`: 5 active/development FPSO hubs with nameplate oil capacities.

### 3.11 Priority 11 — Italy (MASE / UNMIG)

- **Production (`unmig.mase.gov.it`, 2004–present, CC BY 4.0):**
  - Single semicolon-delimited CSV (`produzione-YYYY.csv`) at concession grain (`entity_type = "field"`): natural gas (`Sm³` → `e3m3/d`) plus mass-reported crude oil, condensate (*gasolina*), and LPG (*GPL*) converted from `kg` to `bbl/d` using Energy Institute / BP & IEA standard density factors (see [ADR 0013](adr/0013-mass-to-barrel-conversion.md)).
- **Geo (`EPSG:4326`, all three layers):**
  - `geo/fields`: hydrocarbon concession polygons (`titoli-idrocarburi.kml`, filtered via `titoli-idrocarburi.csv` to exclude exploration permits) merged with gas storage concessions (`titoli-stoccaggio.kml`).
  - `geo/facilities`: offshore platforms (`piattaforme.csv`) and onshore gathering/treatment plants (`centrali-idrocarburi.csv`).
  - `geo/wells`: productive wells (`pozzi-idrocarburi.csv`, ~1.5k wells).

### 3.12 Priority 12 — Denmark (Danish Energy Agency / ENS)

- **Production (`ens.dk` *Monthly and yearly production*, January 2018–present):**
  - One remote per monthly SI-unit report (`denmark_YYYY_MM.{htm,pdf}`, `year_min = year_max`), so ADR 0006 skips months older than last year on incremental refreshes.
  - Field grain (`entity_type = "field"`, offshore, `region = "Danish North Sea"`): oil incl. condensate (`M m³` → `bbl/d`), gas (`MM Nm³` at 0 °C → 15 °C `Sm³` → `e3m3/d`), water (`M m³` → `bbl/d`). HTML (2018–2023) and PDF (2024+, `pypdf`) reports reduce to the same text rows; the number locale is detected per report, the period comes from the report itself, and each section must sum to its `Total` row within rounding. Field-months with no volume in any stream are dropped.
- **Geo (`EPSG:4326`, all three layers; download links resolved by label on the ENS pages):**
  - `geo/fields`: field delineations (`EPSG:23031`), licence parts (`Hejre - 5/98 part`) and Halfdan sub-areas (Sif, Igor) dissolved onto production names (`Tyra Southeast` → `Tyra SE`, `South Arne` → `Syd Arne`); `area_km2` computed in `EPSG:23031`.
  - `geo/facilities`: offshore installations (66) with operator, status, start year, water depth, and `fields` linked by name prefix (`Tyra SEA` → `Tyra SE`, `Stine` → `Siri`).
  - `geo/wells`: *All oil and gas wells* workbook (835 wells; ED50 `EPSG:4230` DMS coordinates, spud classification as `status`). Wells carry no `field_id` because production is field-level.

---

## 4. Web Viz Data Contract (Layer 2)

Built by `ogprod export-web` from Layer 1 for static hosting (GitHub Pages / Cloudflare R2 / S3; see [ADR 0008](adr/0008-web-explorer-loading.md)):
1. `meta.json` & `llms.txt` — catalog of sources, attribution, licences, methodology notes, bounding boxes, years, products, mirror URLs, and known data gaps.
2. `tiles/ogprod.pmtiles` — MapLibre vector tiles (`fields`, `field_centroids`, `facilities`, `wells`) built with Felt's `tippecanoe`.
3. `rollups/{country,basin,field,facility}_monthly.parquet` — pre-aggregated monthly rates (including FPSO `oil_utilization = actual / oil_capacity_bpd`); `basin_monthly` falls back from `production.basin` to `fields.basin`, `production.region`, and `fields.region` (see [ADR 0010](adr/0010-basin-and-region-enrichment.md)).
4. `rollups/{country,basin}_monthly.json`, `rollups/{fields,facilities}_summary.json`, and lazy per-source shards `rollups/{field,facility}_monthly/<source>.json` — instant JSON boot bundle and on-demand entity charts.
5. `search/index.json` — lazy-loaded global search index for fields, facilities, and producing wells (with `fy`/`ly` year bounds so lazy DuckDB-WASM queries prune directly to Layer-1 Hugging Face `year=<yyyy>/data.parquet` partitions).

### Local Explorer (`ogprod serve`)

For local exploration without running `ogprod export-web` or hosting static files, `ogprod serve` (`src/ogprod/serve.py`) serves the compiled frontend (`src/ogprod/_web/` in built wheels or after `just build-web`, falling back to `site/dist/` or `--site-dir`) backed directly by DuckDB queries over the local Layer-1 store:

- Computes and caches `/data/meta.json`, `/data/llms.txt` (also `/llms.txt`), `/data/rollups/{country,basin}_monthly.json`, `/data/rollups/{fields,facilities}_summary.json`, per-source `/data/rollups/{field,facility}_monthly/<source>.json` shards, `/data/search/index.json`, and `/data/well.json?source=...&id=...` directly from `<data-dir>/store/`, invalidating automatically whenever files in `store/` change on disk.
- Serves `/data/geo/fields.geojson` and `/data/geo/wells.geojson` by default so `tippecanoe` is not required; pass `--tiles` to build and serve `/data/tiles/ogprod.pmtiles` (with HTTP byte-range support) into a temporary directory on startup.
