# Public Oil & Gas Production Data Sources

Research survey and technical evaluation of public oil & gas production, injection, and geospatial data portals worldwide, evaluated against the `ogprod` v2 architecture:

- **Layer 1 production (`store/production/`):** monthly calendar-day average rates in `float32` (`oil_prod`, `condensate_prod`, `ngl_prod`, `gas_prod`, `water_prod`, `water_inj`, `gas_inj`, `co2_inj`), wide Parquet keyed on `(source, entity_type, entity_id, field_id, facility_id, period)`.
- **Layer 1 geospatial (`store/geo/`):** Hilbert-sorted GeoParquet 1.1 (`EPSG:4326`) across three tables: `fields` (polygons), `facilities` (points — platforms/FPSOs/installations), and `wells` (points).
- **Distribution:** anonymous Hugging Face mirror (`mralbu/ogprod`), twice-monthly GitHub Actions refresh (ADR 0002), local DuckDB-backed explorer (`ogprod serve`), and Layer 2 static web explorer (`ogprod export-web`).

Restored from v1 history (`395cf68:docs/data-sources.md`) and expanded with live portal verification, geospatial inventory, CRS/unit quirks, and licensing checks.

Last reviewed: December 2026.

---

## Summary Matrix

| Status | Country / Region | Suggested Slug | Publisher | Grain | Cadence / History | Streams¹ | Geo Layers² | Access & CI Fit |
|---|---|---|---|---|---|---|---|---|
| **Built (v2)** | Brazil | `brazil` | ANP | Well | Monthly, 1941–present | O, C, G, W, WI, GI, CO₂ | F, Fac (cap), W | Plain CSV + WFS; `gov.br` blocks Azure/GHA (ADR 0002) |
| **Built (v2)** | Norway | `norway` | Sodir | Field | Monthly, 1971–present | O, C, NGL, G, W | F, Fac, W | Single CSV + ArcGIS REST; CI-friendly |
| **Built (v2)** | Mexico | `mexico` | SENER / CNIH SIH | Field (+ well CSV) | Monthly, 1960–present (wells 1930+) | O, C, G, W | F, Fac, W | Bulk CSV/ZIP + Shapefile API; CI-friendly |
| **Built (v2)** | United Kingdom | `uk` | NSTA (*PPRS*) | Field (reporting unit) | Monthly, 1975–present | O, C, G, W, WI, GI | F (off+on), Fac, W (off+on) | Hosted ArcGIS FeatureServer (WGS84); CI-friendly |
| **Built (v2)** | Argentina | `argentina` | Secretaría de Energía (*Cap. IV*) | Field rollup (default) + well opt-in | Monthly, 2006–present (+ Vaca Muerta) | O, G, W, WI, GI, CO₂ | F (yacimientos), W (map tiles only, excluded from search per ADR 0011) | `datos.energia.gob.ar` CKAN + downloads (CC BY 4.0); excluded from default CI due to download timeouts |
| **Built (v2)** | USA — Federal Offshore | `us-gom` | BSEE / BOEM (*OGOR-A*) | Well | Monthly, 1996–present | O, G, W | F (block-dissolved), Fac, W | Direct HTTPS ZIPs + BOEM/BSEE SHP/ASCII (NAD 27); CI-friendly |
| **Built (v2)** | Netherlands | `netherlands` | NLOG (TNO) | Well | Monthly, 2003–present | O, C, G, W, WI, GI | F, Fac, W | Datacenter REST API + OGC WFS (ED50/UTM31N); CI-friendly |
| **Built (v2)** | USA — Alaska | `us-ak` | AOGCC (+ ADNR GIS) | Well (+ field NGL) | Monthly, 1919–present | O, NGL, G, W, WI, GI | F (ADNR Unit/PA), W | Open Azure Blob Storage (`aogcccdnstorage.blob.core.windows.net/dataminerzip/`) + ADNR ArcGIS REST; no VPN/DataDome, CI-friendly |
| **Built (v2)** | Colombia | `colombia` | ANH (`datos.gov.co`) + SGC BIP | Field | Monthly, 2014–present | O, G | F (RUTY WFS, reconciled) + basins, W (SGC BIP) | Socrata API (CC BY-SA 4.0) + ANH Geovisor WFS + SGC BIP ArcGIS REST; CI-friendly |
| **Built (v2)** | Guyana | `guyana` | Ministry of Natural Resources (PMP) | Per-FPSO oil + block gas/water | Monthly (from daily), Dec 2019–present | O, G, W, WI, GI | F (7 Stabroek PPL Annex A ringfences), Fac (5 FPSOs w/ cap) | `petroleum.gov.gy` WP REST + live Google Sheets CSVs; CI-friendly |
| **Built (v2)** | Denmark | `denmark` | Danish Energy Agency (ENS) | Field | Monthly, 2018–present (yearly 1972+ not ingested) | O (incl. C), G, W | F, Fac, W | Monthly HTML (2018–2023) / PDF (2024+) reports + SHP (ED50/UTM31N) + wells XLSX; CI-friendly |
| **Blocked (licence)** | Canada — Offshore NL | `canada-nl` | C-NLOER (ex-C-NLOPB) | Well & Field | Monthly, 1997–present | O, G, W | F (`Active_PLs_View`), Fac (`Installations_view`), W (`*_Wells_View`) | Per-field-year PDFs + open ArcGIS REST; **no-go for mirror** (website copyright prohibits reproduction; no OGL/CC licence) |
| **Built (v2)** | Italy | `italy` | MASE / UNMIG | Concession | Monthly, 2004–present | O (`kg`), C (`kg`), NGL (`kg`), G | Conc (+ storage), Fac, W | Single CSV (CC BY 4.0) + static KML/CSV; CI-friendly |
| **Tier 2** | Canada — AB / SK / BC | `canada-ab`, `canada-sk`, `canada-bc` | Petrinex / AER / BCER | Well & Facility | Monthly (5-yr rolling on APD; 1962+ AER) | O, C, NGL, G, W, Inj | Fac, W (daily infra CSV) | Bulk CSV/XML; huge scale + rolling amendments; check AER licence |
| **Tier 3** | USA — Other States | `us-tx`, `us-nd`, `us-ca`, `us-co`, `us-nm`, … | RRC, DMR, CalGEM, ECMC, OCD, … | Well or Lease | Monthly | O, G, W (+ Inj in CA/AK/NM) | Varies (often per-county) | High effort: lease grain (TX), PDF-only history (ND), fragmented portals |
| **Tier 3** | Australia | `australia-qld`, `australia-wa`, … | QLD Open Data, WA DMIRS, NOPIMS | Field / Tenure | 6-monthly (QLD) / varies | O, C, LPG, G, CSG | Varies by state | State-split; non-monthly cadence in QLD; NOPIMS lacks prod tables |
| **Tier 3** | New Zealand | `new-zealand` | NZP&M / MBIE | Field / National | Quarterly national / annual field | O, C, G | Geodata (RealMe login) | Non-monthly; Imperva bot protection on MBIE |
| **Tier 3** | Peru | `peru` | Perupetro | Lot (*Lote*) | Monthly | O, NGL, G | Lot maps | PDF-first / irregular Excel workbooks |
| **Tier 3** | Germany | `germany` | LBEG (Lower Saxony) | Field | Annual | O, G | Map server | Annual granularity only |
| **Closed / Macro** | OPEC, Russia, India, Malaysia, Indonesia, Angola | — | JODI / EIA / OPEC / IEA | Country (or gated) | Monthly / Annual | National totals | None / paywalled | Use EIA/JODI for `ogprod audit` macro validation, not Layer 1 |

¹ **Streams:** `O` crude oil, `C` condensate, `NGL` natural gas liquids, `G` natural gas, `W` produced water, `WI` water injection, `GI` gas injection, `CO₂` CO₂ injection, `Inj` multi-fluid injection.  
² **Geo Layers:** `F` field polygons, `Fac` facilities/platforms/installations (`cap` = capacities reported), `W` wells/boreholes, `Conc` concessions.

---

## Evaluation Criteria for v2 Connectors

Before adding a new connector to `ogprod`, evaluate it on five axes that matter specifically for v2:

1. **Schema fit (`src/ogprod/schema.py`):**
   - Monthly reporting fits `period` (`YYYY-MM-01`) directly; 6-monthly/quarterly/annual sources cannot be mixed into monthly charts without misrepresenting rates.
   - `EntityType` currently allows `well` and `field`. Concession-level (Italy) or lot-level (Peru) sources can map cleanly to `field` (with attribution in docs), whereas lease-level sources (Texas RRC oil) mix multiple wells per lease and would require either `EntityType.LEASE` or documented allocation.
   - Volumetric rates (`m³`, `Sm³`, `Nm³`, `bbl`, `Mcf`, `MMscf`) convert exactly via `units.py`; mass-reported crude (`kg` / `tonnes`, e.g., Italy UNMIG) requires either API/density metadata or a documented standard conversion assumption.
2. **Geospatial completeness (`geo/fields`, `geo/facilities`, `geo/wells`):**
   - The v2 map explorer shines when a source supplies polygons (`fields`) and/or `facilities` alongside production, and links production IDs cleanly to spatial IDs (like ANP's `field_id`/`facility_id` reconciliation in ADR 0005).
   - Non-WGS84 upstream CRSs (**NAD 27** for BSEE/BOEM and Alaska AOGCC; **ED50 / UTM** for NLOG and Denmark ENS) must be explicitly reprojected to `EPSG:4326` with datum shifts before `validate_geo`.
3. **Credential-free bulk access & CI reliability:**
   - Ideal sources expose stable HTTPS bulk files (CSV/ZIP) or open geospatial APIs (OGC WFS, ArcGIS FeatureServer, CKAN, Socrata) with no login, no CAPTCHA, and no cloud-IP blocks (unlike `gov.br`, see [ADR 0002](adr/0002-brazil-not-refreshed-in-ci.md)).
4. **Restatement & mirror footprint:**
   - Most regulators restate recent months (and some, like BSEE and Petrinex, restate years back). Small-to-medium archives (< 200 MB compressed Parquet) fit easily in the single public Hugging Face mirror (`mralbu/ogprod`) and twice-monthly GitHub Actions jobs; massive onshore shale archives (Alberta Petrinex, Texas RRC) need careful partitioning and selective refresh.
5. **Licensing & mirror redistribution:**
   - Because `ogprod` publishes normalized Parquet/GeoParquet to the public Hugging Face mirror, redistribution terms matter (US federal/state public domain, CC BY 4.0, CC BY-SA 4.0, UK NSTA User Agreement, vs restrictive terms such as Alberta AER reproduction rules).

---

## Built-in Sources (v2 Baseline)

Already implemented in `src/ogprod/sources/` and documented in [data-architecture.md](data-architecture.md):

- **`brazil` (ANP):** 1941–present well-level oil, condensate, gas, water production + water/gas/CO₂ injection; field polygons (WFS + relinquished CSVs), platforms/FPSOs with oil & gas capacities (`lpo`), well points (`situacao-pocos`). Refreshed locally (not in GitHub Actions) due to `gov.br` blocking Azure IP ranges.
- **`norway` (Sodir):** 1971–present field-level oil, condensate, NGL, gas, water production (single ~2 MB CSV); field polygons, facilities, and wellbores via FactMaps ArcGIS REST. Refreshed twice-monthly in CI.
- **`mexico` (SENER / ex-CNH SIH):** 1960–present field-level production (default, ~18 MB CSV) plus optional well-level parser (`PRODUCCION_POZOS.zip`, 1930–present); field polygons, installations, and regional well shapefiles via `mapa-hidrocarburos.energia.gob.mx`. Refreshed twice-monthly in CI.
- **`uk` (NSTA):** 1975–present field/reporting-unit monthly oil, condensate, associated + dry gas, produced water, and water/gas injection via NSTA's hosted PPRS ArcGIS FeatureServer (offshore + onshore); offshore & onshore field polygons, offshore surface facilities, and offshore & onshore wellbore top holes (WGS84). Refreshed twice-monthly in CI under the NSTA User Agreement (non-commercial reuse with attribution).
- **`argentina` (Secretaría de Energía — *Capítulo IV*):** 2006–present monthly oil, gas, water production + water/gas/CO₂ injection from yearly Res. 319/93 Capítulo IV CSVs (covering conventional + Vaca Muerta unconventional), aggregated to field (*yacimiento*) grain by default per [ADR 0011](adr/0011-multi-country-scaling-and-overview.md) (`web_wells = True`, `search_all_wells = False`) with local Python well-level opt-in (`granularity="well"` / `parse_well_production`); field polygons (*Yacimientos*) and well points (*Capítulo IV - Pozos*). Published under **CC BY 4.0** (`datos.energia.gob.ar` CKAN catalog; the `datos.gob.ar` mirror serves stale resource URLs).
- **`netherlands` (NLOG / TNO):** 2003–present well-level onshore + Dutch North Sea oil, condensate, gas, produced water, and water/gas injection via the NLOG Datacenter REST API (`nlog-mapviewer-api/rest/prodfigures/well`); field polygons, hydrocarbon mining facilities, and hydrocarbon/storage wells via GDN GeoServices OGC WFS (reprojected from ED50 / UTM 31N `EPSG:23031` to `EPSG:4326`). Refreshed twice-monthly in CI; free reuse and redistribution with attribution to NLOG.NL.
- **`colombia` (ANH / `datos.gov.co` + SGC BIP):** 2014–present field-level crude oil and natural gas via Socrata Open Data API (CC BY-SA 4.0); reconciled ANH RUTY field polygons enriched with ANH sedimentary basins plus SGC BIP hydrocarbon wellbores (`web_wells = True`, `search_all_wells = False`). Refreshed twice-monthly in CI.
- **`us-gom` (BSEE / BOEM *OGOR-A*):** 1996–present well-level oil, gas, and produced water from direct HTTPS ASCII ZIPs (US federal public domain); BOEM block-dissolved field ring-fences, BSEE platform structures, and Gulf boreholes (NAD 27 → `EPSG:4326`). Refreshed twice-monthly in CI.
- **`guyana` (Ministry of Natural Resources — *PMP*):** Dec 2019–present per-FPSO oil + Stabroek block gas, produced water, and water/gas injection aggregated from live Google Sheets CSVs (`petroleum.gov.gy`); 7 Stabroek PPL Annex A field ring-fences and 5 FPSOs with nameplate oil capacities. Refreshed twice-monthly in CI.
- **`italy` (MASE / UNMIG):** 2004–present concession-level crude oil, condensate, LPG, and natural gas (single CSV, CC BY 4.0; liquids converted from `kg` per ADR 0013); hydrocarbon & storage concession polygons, platforms & onshore plants, and productive wells. Refreshed twice-monthly in CI.
- **`us-ak` (AOGCC / ADNR):** 1919–present well-level oil, gross gas, water, and water/gas injection plus field-level NGL via open Azure Blob Storage bulk ZIPs (State of Alaska Public Records); ADNR Unit & Participating Area polygons and AOGCC wells. Refreshed twice-monthly in CI.
- **`denmark` (Danish Energy Agency / ENS):** 2018–present field-level Danish North Sea oil (incl. condensate), gas (`Nm³` at 0 °C → 15 °C `Sm³`), and produced water from monthly HTML (2018–2023) and PDF (2024+) reports; field delineations, offshore installations, and wells (`EPSG:23031` / `EPSG:4230` → `EPSG:4326`). Refreshed twice-monthly in CI.

---

## Tier 1 — Highest Value-for-Effort Candidates

### 1. Argentina — Secretaría de Energía (*Capítulo IV*) *(Built in v2)*

- **Slug:** `argentina` (`AR`) — **implemented in `src/ogprod/sources/argentina.py`** (see [data-architecture.md](data-architecture.md#35-priority-5--argentina-secretaría-de-energía--capítulo-iv)).
- **Production & injection:**
  - Monthly well-level declarations under *Resolución 319/93 Capítulo IV* (oil, water, water injection in `m³`; gas, gas injection, CO₂ injection in `10³ m³`), published as per-year CSVs on the Secretaría de Energía CKAN portal (`datos.energia.gob.ar`; mirrored on `datos.gob.ar` with stale resource URLs), covering both conventional basins and **Vaca Muerta** unconventional shale/tight back to 2006.
  - Per [ADR 0011](adr/0011-multi-country-scaling-and-overview.md), ~85k wells (~17.6M well-months) are aggregated to **field (*yacimiento*) grain** during default ingestion (`entity_type = "field"`, `web_wells = True`, `search_all_wells = False`), while local Python opt-in remains available via `parse_production(..., granularity="well")` or `parse_well_production(...)`.
  - **Known quirks handled in `argentina.py`:**
    - CKAN lists lookalike `(DDJJ abiertas y cerradas)` resources alongside standard year CSVs, and 2024/2025 each appear twice; `discover_production` matches the exact year pattern and picks the newest `(created, last_modified)` resource.
    - `idpozo` arrives float-typed when blank rows exist; normalized cleanly to integer strings.
    - Real yearly CSVs are 235–330 MB (UTF-8 BOM); column projection (`usecols`) loads only needed columns.
- **Geospatial layers:**
  - `geo/fields`: `Producción de hidrocarburos - Yacimientos` (SHP / GeoJSON CSV, `EPSG:4326`) dissolved by normalized `field_id`.
  - `geo/wells`: `Capítulo IV - Pozos` (CSV with `geojson`/`geom`, ~85k wells, 99.96% join coverage, plus fallback to `Listado de pozos cargados por empresas operadoras`). Exported to `ogprod.pmtiles` map tiles (`web_wells = True`) and excluded from `search/index.json` (`search_all_wells = False`).
  - `geo/facilities`: Not part of Capítulo IV.
- **Licence:** **Creative Commons Attribution 4.0 International (CC BY 4.0)** (confirmed in CKAN `license_id: "CC-BY-4.0"`).
- **Links:**
  - [Capítulo IV dataset (`datos.energia.gob.ar`)](https://datos.energia.gob.ar/dataset/produccion-de-petroleo-y-gas-por-pozo) (queried by `argentina.py`; [`datos.gob.ar` mirror](https://datos.gob.ar/dataset/energia-produccion-petroleo-gas-por-pozo-capitulo-iv))
  - [Yacimientos polygons (`datos.energia.gob.ar`)](https://datos.energia.gob.ar/dataset/produccion-hidrocarburos-yacimientos) (queried by `argentina.py`; [`datos.gob.ar` mirror](https://datos.gob.ar/dataset/energia-produccion-hidrocarburos---yacimientos))
  - [Concesiones de Explotación (`datos.gob.ar`)](https://datos.gob.ar/dataset/energia-produccion-hidrocarburos---concesiones-explotacion)

---

### 2. United Kingdom — NSTA (North Sea Transition Authority) *(Built in v2)*

- **Slug:** `uk` (`GB`) — **implemented in `src/ogprod/sources/uk.py`** (see [data-architecture.md](data-architecture.md#34-priority-4--united-kingdom-nsta)).
- **Why high priority:** Completes the UK North Sea + UK onshore alongside Norway (`norway`) with an equally rich offshore/onshore dataset and a clean ArcGIS Open Data Hub.
- **Production:**
  - Monthly field-level production & injection via **PPRS** (*Petroleum Production Reporting System*, PON 7), published on the NSTA Open Data Hub as `UKCS hydrocarbon field production reports PPRS points (WGS84)` — upgraded in late 2025/2026 to a hosted ArcGIS Feature Service with direct CSV download and REST query pagination.
  - Covers offshore oil, dry gas, condensate/NGL, produced water, and water/gas injection (unit types include *Oil Field Exporting to Pipeline*, *Oil Tanker to Loader*, *Dry Gas Fields*, and *Onshore Oil Field*), 1975–present (~3-month lag).
  - **Bonus emerging data:** NSTA Open Data Hub also hosts `UKCS offshore petroleum fields daily production (WGS84)` and `UKCS petroleum production data by wellbore (ED50)` (linked to daily production under the Energy Act 2016 / NDR). Start with monthly PPRS for v2 consistency.
- **Geospatial layers (all three available on ArcGIS Hub):**
  - `geo/fields`: `UKCS petroleum field determinations (WGS84)` (Polygon/MultiPolygon).
  - `geo/facilities`: `UKCS offshore infrastructure surface points` (active + removed surface installations & subsea structures, updated semi-annually in April/October; prefer GeoJSON/FeatureServer over Shapefile due to 254-char attribute truncation).
  - `geo/wells`: NSTA wellbore surface points (WGS84) via Open Data Hub.
- **Units & quirks:** Oil (`OILPRODM3`), condensate (`GCONDVOL`), produced water (`WATPRODVOL`), and injected water (`INJWATVOL`) are reported in `m³` (→ `bbl/d`); associated + dry gas (`AGASPROKSM` + `DGASPROKSM`) and injected gas (`GASINJVOL`) are reported in `kSm³` (→ `e3m3/d`). Some datasets are published in both WGS84 and ED50 — `uk.py` always queries the `(WGS84)` services.
- **Scale & CI:** Compact (a few hundred UKCS fields, ~150k monthly rows — similar in scale to Norway Sodir). Refreshed twice-monthly in GitHub Actions.
- **Licence:** **NSTA User Agreement** (replaced OGA User Licence in April 2026; non-commercial reuse with attribution).
- **Links:**
  - [NSTA Production Data](https://www.nstauthority.co.uk/data-and-insights/data/themes/production/)
  - [NSTA Open Data Hub (PPRS search)](https://open-data-ukcs-transition.hub.arcgis.com/search?categories=%252Fcategories%252Fproduction%2C%252Fcategories%252Fproduction%252Fpprs)
  - [NSTA Field Determinations (WGS84)](https://open-data-ukcs-transition.hub.arcgis.com/search?categories=%252Fcategories%252Ffields%2C%252Fcategories%252Ffields%252Fdetermination)
  - [NSTA Data FAQs & Change Log](https://www.nstauthority.co.uk/data-and-insights/about-nsta-data/improvements-and-change-log/)

---

### 3. USA — Federal Offshore (BSEE / BOEM *OGOR-A*) *(Built in v2)*

- **Slug:** `us-gom` (`US`) — **implemented in `src/ogprod/sources/us_gom.py`** (see [data-architecture.md](data-architecture.md#38-priority-8--usa-federal-offshore-gulf-of-mexico-bsee--boem-ogor-a)).
- **Production:**
  - Per-year bulk ASCII zips from **1996–present** (`https://www.data.bsee.gov/Production/Files/ogora{YYYY}delimit.zip`, plus rolling current-year `ogoradelimit.zip`, regenerated bi-monthly; ~100 MB total uncompressed). Historical pre-1996 archives back to 1947 also exist.
  - Fixed 19-column comma-delimited ASCII with **no header row**, quoted space/zero-padded fields: `MON_O_PROD_VOL` (`bbl`), `MON_G_PROD_VOL` (`Mcf`), `MON_WTR_PROD_VOL` (`bbl`), `API_WELL_NUMBER` (12-digit), `FIELD_NAME_CODE`, `AREA_BLOCK`, `SORT_NAME` (operator).
  - **Grain quirk:** OGOR-A reports per *completion/interval*; `us_gom.py` sums completions to `(API_WELL_NUMBER, field_id, period)` and drops net-zero status rows (while preserving negative completion offsets during summation). `INJECTION_VOLUME` is omitted because OGOR-A does not distinguish injected fluid type (water vs gas).
- **Geospatial layers (reprojected from NAD 27 `EPSG:4267` to `EPSG:4326`):**
  - `geo/fields`: BOEM clipped OCS block polygons (`blk_clip.zip`) joined to `mastdatadelimit.zip` and dissolved by `FIELD_NAME_CODE` (~1,485 block-dissolved field ring-fences with `area_km2` in `EPSG:5070`), enriched with official field nicknames from `appendcdelimit.zip` (and `geometry = NULL` metadata rows for unmatched fields).
  - `geo/facilities`: BSEE Platform Structures (`PlatStrucRawData.zip` → `mv_platstruc_structures.txt`, ~7,091 offshore structures with water depth, structure type, operator, install/removal dates).
  - `geo/wells`: BSEE Boreholes (`BoreholeRawData.zip` → `mv_boreholes_all.txt`, filtered to `REGION_CODE == "G"`, ~55.6k Gulf boreholes with 12-digit `API_WELL_NUMBER`, status, operator, and spud/TD dates; `web_wells = True`, `search_all_wells = False`).
- **Upstream naming watch-item:** In 2025/2026 BOEM/BSEE UI and metadata renamed "Gulf of Mexico (GOM/GOMR)" to **"Gulf of America (GOA/GOAR)"**; the `us-gom` slug and download paths remain stable.
- **Scale & CI:** ~100 MB raw archive, plain HTTPS GET, no auth or WAF. Historical zips are regenerated on restatements (absorbed cleanly by v2 upserts). Very CI-friendly.
- **Licence:** US federal government work (public domain) — ideal for the public Hugging Face mirror.
- **Links:**
  - [BSEE Data Center — OGOR-A](https://www.data.bsee.gov/Main/OGOR-A.aspx)
  - [BOEM Geographic Mapping Data (SHP / GDB)](https://www.data.boem.gov/Main/Mapping.aspx)

---

### 4. Netherlands — NLOG (TNO / Geological Survey of the Netherlands) *(Built in v2)*

- **Slug:** `netherlands` (`NL`) — **implemented in `src/ogprod/sources/netherlands.py`** (see [data-architecture.md](data-architecture.md#36-priority-6--netherlands-nlog--tno)).
- **Why high priority:** Adds both **onshore** (including historic Groningen) and **Dutch North Sea** production *and* injection, with **all three v2 geospatial layers** available via a standard OGC WFS and direct GeoJSON/Shapefile downloads.
- **Production & injection:**
  - Monthly figures reported under Mining Decree (*Mbb* art. 111.1/112.1) since **January 1, 2003** (pre-2003 not in public domain), published within ~8 weeks of month-end via the NLOG Datacenter REST API (`https://www.nlog.nl/nlog-mapviewer-api/rest/prodfigures/well`).
  - Covers gas produced & injected (`1000 Nm³` at 0 °C, 101.325 kPa — converted to 15 °C `Sm³` via `* 288.15 / 273.15` to match Sodir/NSTA/ANP and disclosed via `methodology_note`), crude oil (`Sm³`), condensate (`Sm³`), produced water (`m³`), and injected water (`m³`), at **well grain** (~1,550 producing wells across all history; well below ADR 0011's 30k threshold, so `web_wells = True` and `search_all_wells = False`).
- **Geospatial layers (all three via GDN GeoServices OGC WFS):**
  - OGC WFS endpoint: `https://www.gdngeoservices.nl/geoserver/nlog/ows` (`EPSG:23031` ED50 / UTM 31N, reprojected to `EPSG:4326` with geometry repair).
  - `geo/fields`: `nlog:gdw_ng_field_utm` (567 hydrocarbon fields; `area_km2` computed in `EPSG:23031` before reprojection).
  - `geo/facilities`: `nlog:GDW_NG_FACILITY_UTM` (hydrocarbon mining installations; geothermal `GTI` installations excluded).
  - `geo/wells`: `nlog:gdw_ng_wll_all_utm` (hydrocarbon/storage/observation boreholes deduplicated to canonical `WELL_NAME`).
- **Scale & CI:** Compact (567 fields, 614 facilities, ~4.9k hydrocarbon wells, ~1,550 producing wells). Refreshed twice-monthly in GitHub Actions.
- **Licence:** Dutch public subsurface register (TNO / Ministry of Climate Policy and Green Growth; [NLOG Disclaimer](https://www.nlog.nl/en/disclaimer) grants free reuse and redistribution with attribution to NLOG.NL).
- **Links:**
  - [NLOG Production and Injection Data](https://www.nlog.nl/en/production-and-injection-data)
  - [NLOG Interactive Map Files (WFS / SHP / GeoJSON)](https://www.nlog.nl/en/files-interactive-map)

---

### 5. USA — Alaska (AOGCC + ADNR GIS) *(Built in v2)*

- **Slug:** `us-ak` (`US`) — **implemented in `src/ogprod/sources/us_ak.py`** (see [data-architecture.md](data-architecture.md#39-priority-9--usa-alaska-aogcc-data-miner--adnr-gis)).
- **Why high priority:** By far the cleanest, richest, and easiest US state source — covers Prudhoe Bay, Kuparuk River, Milne Point, Colville River (Alpine), Greater Mooses Tooth, Nikaitchuq, Oooguruk, Endicott, Northstar, Point Thomson, Pikka, and Cook Inlet in a single **~32 MB daily bulk ZIP**.
- **Access & CI fit (verified live — no VPN required):**
  - The HTML landing page `commerce.alaska.gov/web/aogcc/data.aspx` sits behind **DataDome** anti-bot WAF, which blocks automated HTTP clients (`403`).
  - However, AOGCC hosts all daily bulk ZIPs openly on **Microsoft Azure Blob Storage** (`https://aogcccdnstorage.blob.core.windows.net/dataminerzip/`, linked from `aogweb.state.ak.us/DataMiner4/Forms/Home.aspx`) with `Access-Control-Allow-Origin: *`, no DataDome, no VPN, and no authentication — **100% CI-friendly**.
  - ADNR Division of Oil & Gas ArcGIS FeatureServers (`services1.arcgis.com/7HDiw78fcUiM2BWn/...`) are likewise open with no DataDome or VPN.
- **Production & injection (`.xlsx` workbooks inside the ZIPs, updated daily):**
  - `DataMinerAll.zip` (~32 MB bundle of all tables) and individual ZIPs (`wellproductionpost2000.zip`, `wellproductionpre2000.zip`, `wellinjection.zip`, `naturalgasliquid.zip`, `wells.zip`, `facilities.zip`, `wellhistory.zip`).
  - Monthly well-level production (**Dec 1919–present**, ~1.37M raw rows across ~6.3k producing wells, ~56 fields): oil (`bbl`), gross gas (`Mcf`, including reinjected North Slope gas), and produced water (`bbl`).
  - Monthly well-level injection (`wellinjection.xlsx`, ~556k rows across ~2.1k wells): liquid/water injection (`bbl`) and gas injection (`Mcf`, including WAG miscible floods and North Slope gas reinjection). Multi-pool well-months are summed to `(Api, field_id, period)` and outer-merged with production so WAG/dual-service wells produce one wide row; `1900-01-01` sentinel dates and all-zero shut-in rows are dropped.
  - Monthly facility-level NGL (`naturalgasliquid.xlsx`, **1968–present**, ~6.8k rows across 7 fields): aggregated by `(field_id, period)` and emitted as `entity_type = "field"` rows with only `ngl_prod` populated.
- **Geospatial layers:**
  - `geo/fields`: ADNR `Unit_Boundary_Current_` (46 polygons) + `Participating_Area_Boundary_Current` (99 polygons; dissolves McArthur River, Birch Hill, and Whiskey Gulch PAs) with `area_km2` in Alaska Albers (`EPSG:3338`), reconciled to AOGCC `FieldName` keys, plus `geometry = NULL` metadata rows from `wells.zip` for retired/non-unitized producing fields.
  - `geo/wells`: `wells.zip` (~12,080 wells, 99.95% join coverage against producing APIs). Includes **both** NAD 83 (`EPSG:4269`, ~98% coverage with zero outliers) and NAD 27 (`EPSG:4267`, used as Alaska-bounded fallback), plus `Offshore` flag (`1,576` offshore wells).
  - `geo/facilities`: omitted because `facilities.xlsx` (118 rows) carries no coordinates and well production rows do not link to `FacilityNumber`.
- **Scale & CI:** ~32 MB full / ~22.6 MB post-2000 bundle; ~12k wells (well below ADR 0011's 30k threshold → `web_wells = True`). Refreshed twice-monthly in GitHub Actions.
- **Licence:** State of Alaska public records (public domain with standard disclaimer).
- **Links:**
  - [AOGCC Public Data & Bulk Extracts](https://www.commerce.alaska.gov/web/aogcc/data.aspx)
  - [AOGCC Azure Blob Bulk Extracts (`DataMinerAll.zip`)](https://aogcccdnstorage.blob.core.windows.net/dataminerzip/DataMinerAll.zip)
  - [ADNR Division of Oil & Gas Maps & GIS](https://dog.dnr.alaska.gov/Information/MapsAndGis)

---

### 6. Colombia — ANH (`datos.gov.co`) + SGC BIP *(Built in v2)*

- **Slug:** `colombia` (`CO`) — **implemented in `src/ogprod/sources/colombia.py`** (see [data-architecture.md](data-architecture.md#37-priority-7--colombia-anh--datosgovco)).
- **Why high priority:** Clean, credential-free Socrata API on Colombia's national open-data portal with explicit **CC BY-SA 4.0** licensing, covering ~750k bbl/d of South American production (Llanos, Magdalena, Putumayo, offshore Caribbean gas).
- **Production:**
  - Two consolidated monthly field-level datasets covering **2014–present**, fetched in 5-year chunks plus individual recent years:
    - **Crude oil (`fdvb-hsrf`):** `vigencia`, `mes`, `departamento`, `operadora`, `campo`, `produccion_bls`.
    - **Gas (`5dux-bfvx`):** same schema with `produccionkpc` (thousand cubic feet = `Mcf`).
  - **Quirks handled in `colombia.py`:**
    - `produccion_bls` and `produccionkpc` are typed as **Text** (stripped/parsed numerically).
    - Missing coordinates `(0, 0)` (`0 = Referencia no Suministrada`) are replaced with `NULL` geometry.
    - Multi-municipality rows (including `MunicipiosNN`) for the same `(field_id, period)` are summed, taking metadata from the primary producing municipality; `DEPARTAMENTO NN` maps to `NULL`; water and injection are unreported.
- **Geospatial layers:**
  - `geo/fields`: Official ANH RUTY reservoir polygons (`Yacimientos:Yacimientos` OGC WFS, dissolved by `field_id` with `area_km2` in `EPSG:9377`), reconciled against Socrata field names (~99.2% of 2024 oil, ~97.8% of 2024 gas) with `geometry = NULL` metadata rows for unreconciled fields, and enriched with `basin` + `environment` from ANH Geovisor `Cuenca Sedimentaria` polygons.
  - `geo/wells`: Servicio Geológico Colombiano (SGC) BIP (`EPIS/EPIS_V2/MapServer/0`, ~27.5k wellbores in `EPSG:4326`; `web_wells = True`, `search_all_wells = False`).
- **Scale & CI:** Compact (~125k production rows combined), fast Socrata/ArcGIS/WFS downloads, refreshed twice-monthly in CI.
- **Licence:** **Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0)**.
- **Links:**
  - [Producción Fiscalizada Crudo Consolidada (`fdvb-hsrf`)](https://www.datos.gov.co/Minas-y-Energ-a/Produccion-Fiscalizada-Crudo-Consolidada/fdvb-hsrf)
  - [Producción Fiscalizada Gas Consolidada (`5dux-bfvx`)](https://www.datos.gov.co/Minas-y-Energ-a/Produccion-Fiscalizada-Gas-Consolidada/5dux-bfvx)
  - [ANH Geovisor de Tierras](https://geovisor.anh.gov.co/tierras/)

---

## Tier 2 — Regional Completers & Medium-Effort Sources

### 7. Denmark — Danish Energy Agency (ENS) *(Built in v2)*

- **Slug:** `denmark` (`DK`) — **implemented in `src/ogprod/sources/denmark.py`** (see [data-architecture.md](data-architecture.md#312-priority-12--denmark-danish-energy-agency--ens)).
- **Why useful:** Small, clean offshore dataset (~20 producing fields, including Dan, Halfdan, Tyra) that completes the **4-country North Sea picture** (`norway`, `uk`, `netherlands`, `denmark`).
- **Production:**
  - One national report per month (`SI Units` column of the production page) from **January 2018–present**: field-level oil (incl. condensate, `M m³`), gas (`MM Nm³` at 0 °C), and water (`M m³`), rounded to 0.1.
  - **Format quirks:** 2018–2023 reports are HTML tables (comma-decimal before late 2018, NUL thousands separators in some 2023 files, no title row in Aug–Oct 2022); 2024+ reports are PDFs (parsed with `pypdf`). Every section is checked against its `Total` row.
  - Monthly sums agree with the yearly workbook within ~0.1% (2018–2025; ~1–2% in 2023, which ENS flags as awaiting reallocation).
  - *Not ingested:* the **yearly** workbook (`1972–2025`: production, injection, flare, fuel, export) — annual totals cannot be expressed as monthly rates — and field-level injection, which the monthly reports do not break down.
- **Geospatial layers (`ens.dk`, links resolved by label at fetch time because media IDs change on each update):**
  - Field delineations and offshore installations: zipped Shapefiles in **ED50 / UTM 31N (`EPSG:23031`)**.
  - Wells: *All oil and gas wells* workbook (835 wells, ED50 geographic DMS coordinates); the older exploration/appraisal-well Shapefile (2019) is superseded by it.
- **Licence:** `ens.dk` posts no explicit licence for these files; they are redistributed as public data with attribution to the Danish Energy Agency.
- **Links:**
  - [ENS Monthly and Yearly Production](https://ens.dk/en/energy-sources/monthly-and-yearly-production)
  - [ENS Shape Files & WFS for Oil and Gas Maps](https://ens.dk/en/energy-sources/oil-and-gas-related-data/shape-files-oil-and-gas-maps)
  - [ENS Drilling Activities (All oil and gas wells)](https://ens.dk/en/energy-sources/oil-and-gas-related-data/drilling-activities)

---

### 8. Canada — Offshore Newfoundland & Labrador (C-NLOER, ex-C-NLOPB) *(Blocked on licence)*

- **Suggested slug:** `canada-nl` (`CA`)
- **Status:** **Not viable for public mirror redistribution without written permission.** Technically clean and compact (5 producing fields, 4 offshore hubs, ~550–600 wells), but blocked on Axis 5 (*Licensing & mirror redistribution*).
- **Licence blocker (verified live Dec 2026):**
  - `cnloer.ca/disclaimer/` (*General Copyright*) explicitly states: *"Unauthorized use or reproduction of these materials, either in whole or in part, is strictly prohibited. To seek permission to reproduce any Board materials for commercial purposes, please contact the Information and Privacy Coordinator at 709-778-1467."* No Open Government Licence (OGL-Canada / OGL-NL) or CC BY grant is posted.
  - Neither `open.canada.ca` nor `opendata.gov.nl.ca` republishes C-NLOER's monthly well/field production tables under an Open Government Licence.
  - Datasets on C-NLOER's ArcGIS Hub (`home-cnlopb.hub.arcgis.com`) carry only an *"as is" / illustrative and reference purposes only* disclaimer without redistribution rights.
  - Revisit only if C-NLOER grants written redistribution permission (via `information@cnloer.ca` / Information & Privacy Coordinator) or adopts an Open Government Licence.
- **Technical findings (preserved for reference if licensing changes):**
  - **Production (`cnloer.ca/information/statistics/`):** Monthly **well-level** (`*_oil_YYYY.pdf`, 104 files across 1997–2026; despite `_oil_` in the filenames, each file contains Oil `m³`, Gas `10³ m³`, and Water `m³` plus `Yearly Total:` rows; reconciles with field summaries within ~0.003%) and **field-level** (`YYYY{h|he|n|t|w}pro.pdf` + 5 embedded HTML modals for Hibernia 1997–2001) across **Hibernia** (1997+), **Terra Nova** (2002+), **White Rose** (2005+), **North Amethyst** (2010+), and **Hebron** (2017+). No monthly injection tables are published.
  - **Parsing quirks:** Most well PDFs parse cleanly with `pypdf` (`extraction_mode="layout"`), but some older PDFs (e.g., `na_2010.pdf`) are scanned/OCR'd images with merged/reordered columns. URLs also mix legacy `cnlopb.ca/wp-content/uploads/{field}stats/` (≤2025) and `cnloer.ca/wp-content/uploads/` (2026), requiring dynamic link scraping.
  - **Geospatial layers (open ArcGIS Online FeatureServer `services5.arcgis.com/JZPISF0sj1UatnZ8/arcgis/rest/services/`, supports `outSR=4326`):**
    - `geo/fields`: `Active_PLs_View` (14 Production Licences, Polygon; dissolve by `ComDisArea` normalizing `Hebron Asset` → `Hebron`; includes Dec 2025 West White Rose `PL 1013`/`PL 1014`).
    - `geo/facilities`: `Installations_view` (4 Points: `Hibernia Platform`, `Hebron Platform`, `Terra Nova FPSO`, `SeaRose FPSO`, with `Operator`, `FirstOil`, `Basin`, `CurrStatus`, `Licence1..5`).
    - `geo/wells`: `Development_Wells_View` (317) + `Dual_Classified_Wells_View` (3) + `Delineation_Wells_View` + `Exploration_Wells_View` (183). Live join of 2025 PDF well codes to ArcGIS `Wellname` matched 91 / 93 (97.8%) with a simple regex.
- **Links:**
  - [C-NLOER Statistical Information](https://www.cnloer.ca/information/statistics/)
  - [C-NLOER Disclaimer & Copyright](https://www.cnloer.ca/disclaimer/)
  - [C-NLOER Data and Information Hub (ArcGIS)](https://home-cnlopb.hub.arcgis.com/)

---

### 9. Italy — MASE / UNMIG *(Built in v2)*

- **Slug:** `italy` (`IT`) — **implemented in `src/ogprod/sources/italy.py`** (see [data-architecture.md](data-architecture.md#311-priority-11--italy-mase--unmig)).
- **Why useful:** Clean European onshore + Mediterranean/Adriatic offshore source with a single CSV and explicit **CC BY 4.0** licence.
- **Production:**
  - Single semicolon-delimited CSV (`produzione-YYYY.csv`, 2004–present, scraped dynamically from the UNMIG production page) covering natural gas (`Sm³` → `e3m3/d`), crude oil (`kg` → `bbl/d`), condensate/*gasolina* (`kg` → `bbl/d`), and LPG/*GPL* (`kg` → `bbl/d`) per production concession (*concessione di coltivazione*), onshore and offshore.
  - **Unit caveat:** Liquids are reported by **mass (`kg`)** and converted using Energy Institute / BP & IEA standard factors (`7.33 bbl/t` crude, `8.5 bbl/t` condensate, `11.6 bbl/t` LPG) per [ADR 0013](adr/0013-mass-to-barrel-conversion.md), exposed via `Italy.methodology_note`.
- **Geospatial layers (all three via static UNMIG KML/CSV downloads, `EPSG:4326`):**
  - `geo/fields`: `titoli-idrocarburi.kml` (filtered via `titoli-idrocarburi.csv` to exclude exploration permits) dissolved and merged with gas storage concessions (`titoli-stoccaggio.kml`).
  - `geo/facilities`: offshore platforms (`piattaforme.csv`) and onshore gathering/treatment plants (`centrali-idrocarburi.csv`).
  - `geo/wells`: productive wells (`pozzi-idrocarburi.csv`, ~1.5k wells; `web_wells = True`, `search_all_wells = False`).
- **Licence:** **Creative Commons Attribution 4.0 (CC BY 4.0)**.
- **Links:**
  - [UNMIG Produzione nazionale di idrocarburi (CSV)](https://unmig.mase.gov.it/ricerca-e-coltivazione-di-idrocarburi/produzione-nazionale-di-idrocarburi/)
  - [WebGIS UNMIG](https://unmig.mase.gov.it/webgis-unmig/)

---

### 10. Canada — Western Provinces (Petrinex: Alberta, Saskatchewan, BC)

- **Suggested slugs:** `canada-ab`, `canada-sk`, `canada-bc` (`CA`)
- **Why high value (but higher effort):** Petrinex is the joint volumetric-reporting backbone for Canada's three major onshore producing provinces (hundreds of thousands of wells + batteries/gas plants), covering **production AND injection** (oil, condensate, NGL, marketable gas, water, water/gas/CO₂ injection).
- **Production & infrastructure (verified on `petrinex.ca/public-data/apd/`):**
  - Portal moved from legacy `/PD/Pages/APD.aspx` to `https://www.petrinex.ca/public-data/apd/`.
  - **Infrastructure CSVs (updated daily):** `Well Infrastructure`, `Well Licence`, `Facility Infrastructure`, `Facility Operator History`, `Well to Facility Link`, `Business Associate`, `Field and Pool Codes`.
  - **Volumetric CSV/XML (monthly):**
    - `Conventional Volumetric Data` on the main APD page provides a rolling **5-year window** (2022–2026 as of Nov 2026); deeper history back to 1962 requires AER's separate historical archives / ST3.
    - `NGL and Marketable Gas Volumes` covers 2016–2026.
    - Oil sands / in-situ bitumen has separate AER statistical reports (ST53 / ST39) outside the conventional volumetric extract.
  - **Amendment behavior:** Live timestamps show Petrinex continuously regenerates files **4+ years back** (2022–2026 files were all updated in Oct/Nov 2026) — a major test for incremental refresh and mirror churn.
- **Geospatial layers:** Well & facility legal locations use Canada's **DLS/NTS** grid (`UWI`) in Petrinex; lat/lon shapefiles come from provincial regulator GIS portals (AER ST37 / ArcGIS for AB, BCER Open Data for BC, Saskatchewan Mining & Petroleum GeoAtlas for SK).
- **Scale & licensing watch-items:**
  - Massive row volume (multi-GB raw CSVs per year across facilities/wells); will dominate Hugging Face mirror size and DuckDB-WASM well drill-down unless scoped carefully.
  - **Licence:** APD explicitly links to the **AER Public Access Copyright and Permission to Reproduce** terms — must review redistribution rights before publishing to a public mirror.
- **Links:**
  - [Petrinex Public Data Hub](https://www.petrinex.ca/public-data/)
  - [Petrinex Alberta Public Data (APD)](https://www.petrinex.ca/public-data/apd/)
  - [AER ST3 Statistical Report](https://www.aer.ca/data-and-performance-reports/statistical-reports/st3)

---

## Tier 3 — High-Effort, Fragmented, or Lower-Cadence Sources

### 11. United States — Onshore State Regulators

The US has **no unified national well-level database** (only state aggregates via EIA). Each state has a different agency, identifier format, download mechanism, and reporting grain:

- **California — CalGEM (*WellSTAR*):** Well-level monthly **production & injection** (oil, gas, water, steam/water/gas injection) back to 1977 via WellSTAR Public Downloads, plus clean **CC BY** GIS layers on `data.conservation.ca.gov` (`All Wells`, `Oil and Gas Field Administrative Boundaries`, `WellSTAR Facilities`). Probably the second-cleanest US state after Alaska.
- **North Dakota — DMR Oil & Gas Division (Bakken):** Monthly per-well production (~45-day lag). **Important 2026 caveat:** the official `mprindex.asp` page notes that historical Excel links were removed because amendments diverge from the official searchable PDFs; bulk tabular access now requires either scraping/parsing PDFs, third-party mirrors, or paid/subscription DMR Basic Services.
- **Texas — Railroad Commission (RRC):** Highest onshore US volume (Permian + Eagle Ford + Haynesville), but **highest engineering effort**:
  - Oil is reported at the **lease** level (multiple wells per lease), while gas is reported per well — does not fit `EntityType ∈ {well, field}` without adding `EntityType.LEASE` or lease-to-well allocation.
  - Production Data Query (PDQ) CSV dump is refreshed on the last Saturday of each month, while district ledgers are still distributed in **EBCDIC** across 14 district files.
  - Well GIS shapefiles are distributed **one county at a time across 254 counties**.
- **Colorado — ECMC (ex-COGCC):** Monthly well-level production downloads and GIS shapefiles exist via COGIS/ECMC, though several agency datasets remain PDF-heavy or inconsistently structured.
- **New Mexico — EMNRD OCD (Permian / San Juan):** Well locations and permitting data live on OCD Hub (`ocd-hub-nm-emnrd.hub.arcgis.com`) and the Water Data Act API, though several legacy ArcGIS Hub production dataset cards currently return `404` and require using the OCD Permitting search portal.
- **Other states:** Oklahoma (OCC well data + Oklahoma Tax Commission production totals), Wyoming (WOGCC), Pennsylvania (DEP — Marcellus shale), Louisiana (SONRIS), Utah, Kansas, Montana. See the [USGS directory of state well-data links](https://www.usgs.gov/core-research-center/links-state-well-data).

### 12. Australia — State Portals + Geoscience Australia (NOPIMS)

- **National (NOPIMS):** Geoscience Australia's [NOPIMS](https://www.ga.gov.au/nopims) covers offshore wells, completion reports, logs, and seismic surveys — **not** monthly production time series.
- **Queensland (`data.qld.gov.au`):** Publishes clean **6-monthly** CSV/XLSX production & reserve statistics (coal seam gas, crude oil, condensate, LPG, natural gas) per tenure/field — good open data, but semi-annual cadence does not align with v2's monthly schema.
- **Western Australia (DEMIRS / WAPIMS):** Major offshore LNG/oil province (North West Shelf, Carnarvon, Browse), but `WAPIMS` is primarily a well/report archive; monthly field-level bulk CSV downloads are limited/fragmented compared to North Sea portals. South Australia (PEPS) and Victoria maintain separate state systems.

### 13. New Zealand — NZP&M / MBIE

- Quarterly national production and **annual** field-level production/reserves profiles on MBIE's petroleum statistics pages.
- Well catalogue (including water depth) requires a free **RealMe login**, and MBIE web pages sit behind Imperva bot protection (poor CI fit).

### 14. Peru — Perupetro

- Publishes monthly *Producción Fiscalizada* for crude oil, NGL, and natural gas by contract lot (*Lote*, e.g. Camisea Lote 88/56, Talara, offshore Z-2B) on `perupetro.com.pe`.
- **Friction:** Distributed primarily as monthly **PDF reports** (exported from internal Excel sheets) under opaque IBM WebSphere WCM URLs rather than stable CSV/API endpoints.

### 15. Germany — LBEG (Lower Saxony)

- Publishes field-level oil and gas production in the annual *Erdöl und Erdgas in der Bundesrepublik Deutschland* report (**annual granularity only**, small volumes).

---

## Watchlist, Closed Sources & Macro Benchmarks

### Investigated & Currently Not Recommended

| Country | Publisher | Status & Reason |
|---|---|---|
| **Angola** | ANPG | Block-level monthly HTML summaries exist (2020+), but field/well data is login-gated. |
| **Indonesia** | SKK Migas | Portal behind Cloudflare/WAF; public reporting is contractor-level PDFs and annual EITI dashboards. |
| **Malaysia** | PETRONAS MyData | Field/well production sits behind a commercial paywall. |
| **India** | DGH NDR / PPAC | NDR well/production data is registration-gated and paid; PPAC publishes national/state PDF aggregates. |
| **OPEC & Russia** | Saudi Aramco, ADNOC, NIOC, PDVSA, NNPC, Rosstat, … | No public well- or field-level monthly production datasets; only country-level aggregates exist. |

### Country-Level Aggregates (Validation Only — Not Layer 1)

Useful for `ogprod audit` national total cross-checks rather than well/field ingestion:

- **US EIA** — state and national monthly crude & gas production (Form EIA-914) via a free [REST API v2](https://www.eia.gov/opendata/) (requires free API key).
- **JODI** (Joint Organisations Data Initiative) — monthly country-level oil & gas balances for ~100 countries.
- **OPEC** (Monthly Oil Market Report / Annual Statistical Bulletin) and **IEA** — country-level summaries.

---

## Settled Conventions & Remaining Expansion Candidates

The cross-cutting architectural conventions established across the 12 built connectors are documented in `docs/adr/`:

1. **Sub-national slugs & country rollups ([ADR 0011](adr/0011-multi-country-scaling-and-overview.md)):** Multiple `source` slugs sharing a `country_code` (`us-gom`, `us-ak`) are rolled up per `source` in `country_monthly` and formatted with sub-national qualifiers (`US (GoM)`, `US (AK)`) in the Web Explorer dropdown switcher.
2. **Partial-geo sources:** Sources without all three spatial layers omit unrepresented layers or keep `geometry = NULL` metadata rows (`validate_geo` permits `geometry = NULL`), e.g. `us-ak` ships `geo/fields` (ADNR Units/PAs) and `geo/wells` (AOGCC) while omitting `geo/facilities`, `argentina` ships `geo/fields` + `geo/wells`, and `guyana` ships `geo/fields` + `geo/facilities`.
3. **Centralized CRS reprojection & repair (`geo.py`):** Non-WGS84 sources (**NAD 27** `EPSG:4267` for `us-gom`, **NAD 83** `EPSG:4269` / `EPSG:4267` for `us-ak`, **ED50 / UTM 31N** `EPSG:23031` for `netherlands` and `denmark` fields/facilities, **ED50** `EPSG:4230` for `denmark` wells) pass `crs=...` to `geo.prepare_geo()`, which repairs invalid geometries (`make_valid()`), strips non-polygonal artifacts, and reprojects to `EPSG:4326`.
4. **Mass-to-volume and reference-condition policies:**
   - **Gas reference conditions:** `netherlands` and `denmark` convert `Nm³` (0 °C) to 15 °C `Sm³` (`* 288.15 / 273.15`) and disclose it via `Source.methodology_note`.
   - **Mass-reported crude:** `italy` converts `kg` using standard Energy Institute / BP & IEA factors ([ADR 0013](adr/0013-mass-to-barrel-conversion.md)) disclosed via `Source.methodology_note`.
5. **Duplicate production keys & scaling:** Per-source key merge rules live in [ADR 0004](adr/0004-duplicate-production-keys.md), and tiered well granularity (`web_wells`, `search_all_wells`) plus split-line `"All Sources"` comparison follow [ADR 0011](adr/0011-multi-country-scaling-and-overview.md).

### Remaining Tier 2 Expansion Candidates

- **North Atlantic Offshore (`canada-nl`):** Technically compact and clean (5 fields, 4 hubs, open ArcGIS REST), but **blocked on licensing** for public mirror redistribution unless C-NLOER grants written permission or adopts an Open Government Licence.
- **Western Canada (`canada-ab`, `canada-sk`, `canada-bc`):** High-volume Petrinex / AER / BCER onshore datasets requiring AER reproduction-licence verification and careful ADR 0011 partitioning.
