# ogprod

[![CI](https://github.com/mralbu/ogprod/actions/workflows/ci.yml/badge.svg)](https://github.com/mralbu/ogprod/actions/workflows/ci.yml)
[![Data Mirror](https://img.shields.io/badge/Data%20Mirror-Hugging%20Face-FFD21E?logo=huggingface&logoColor=000)](https://huggingface.co/datasets/mralbu/ogprod)

Public oil & gas production data pipeline, geospatial store, and web visualization data engine.

[![Launch Web Explorer](https://img.shields.io/badge/Launch_Web_Explorer_%E2%86%92-0969da?style=for-the-badge)](https://mralbu.github.io/ogprod/)

`ogprod` downloads public monthly oil, gas, condensate, NGL, water production and injection data alongside well, field, and platform/FPSO geometries, normalizes them into compact `float32` ZSTD Parquet and GeoParquet 1.1 tables, and queries them via DuckDB.

## Canonical Units

All production and injection columns are stored as **calendar-day average rates** in `float32`:

- **Liquids** (`oil_prod`, `condensate_prod`, `ngl_prod`, `water_prod`, `water_inj`): **`bbl/d`**
- **Gases** (`gas_prod`, `gas_inj`, `co2_inj`): **`e3m3/d`** (`10³ m³/d`, thousand m³/day)

Geospatial tables are stored as Hilbert-sorted **GeoParquet 1.1** (`EPSG:4326`, with `bbox` covering column):

- `store/geo/fields/<source>.parquet` (`Polygon` / `MultiPolygon`, e.g. `brazil.parquet`)
- `store/geo/facilities/<source>.parquet` (`Point` — platforms / FPSOs)
- `store/geo/wells/<source>.parquet` (`Point`)

## Built-in Sources

| Source | Country | Publisher | Production Grain | GeoParquet 1.1 Layers |
|---|---|---|---|---|
| `brazil` | Brazil (`BR`) | ANP (1941–present) | Well (oil, cond, gas, water + water/gas/CO₂ inj) | Fields, FPSOs/platforms (with capacities), wells |
| `norway` | Norway (`NO`) | Sodir (1971–present) | Field (oil, cond, NGL, gas, water) | Fields, facilities/platforms, wellbores |
| `mexico` | Mexico (`MX`) | SENER / CNIH SIH (1960–present) | Field (default) + well CSV/ZIP parser | Fields, installations/platforms, wells |
| `uk` | United Kingdom (`GB`) | NSTA (1975–present) | Field (oil, cond, gas, water + water/gas inj) | Fields (offshore + onshore), surface facilities, wellbores |
| `argentina` | Argentina (`AR`) | Secretaría de Energía (2006–present) | Field rollup (default; oil, gas, water + water/gas/CO₂ inj) + local well parser | Fields (Yacimientos), wells (Capítulo IV) |
| `netherlands` | Netherlands (`NL`) | NLOG / TNO (2003–present) | Well (oil, cond, gas, water + water/gas inj) | Fields, facilities/platforms, wells |
| `colombia` | Colombia (`CO`) | ANH / `datos.gov.co` + SGC BIP (2014–present) | Field (oil, gas) | Fields (RUTY polygons + ANH sedimentary basins), wells (SGC BIP) |
| `us-gom` | US (GoM) (`US`) | BSEE / BOEM OGOR-A (1996–present) | Well (oil, gas, water) | Fields (BOEM block-dissolved polygons), platforms/structures, boreholes |
| `guyana` | Guyana (`GY`) | Ministry of Natural Resources PMP (2019–present) | Per-FPSO oil + Stabroek block gas/water & injection | Fields (7 Stabroek PPL Annex A ringfences), FPSOs (5 active hubs with capacities) |
| `italy` | Italy (`IT`) | MASE / UNMIG (2004–present) | Concession (oil, cond, LPG, gas; liquids converted from `kg` per ADR 0013) | Concessions (hydrocarbon + storage), platforms & onshore plants, productive wells |
| `us-ak` | US (AK) (`US`) | AOGCC / ADNR (1919–present) | Well (oil, gross gas, water + water/gas inj) + field NGL | Fields (ADNR Unit & Participating Area polygons), wells (AOGCC Data Miner) |
| `denmark` | Denmark (`DK`) | Danish Energy Agency / ENS (2018–present) | Field (oil incl. condensate, gas, water) | Fields, offshore installations, wells |

## Quickstart

By default, `ogprod ingest` downloads pre-normalized v2 Parquet and GeoParquet 1.1 files anonymously from the public Hugging Face mirror ([`mralbu/ogprod`](https://huggingface.co/datasets/mralbu/ogprod)) with no token required. Pass `--origin publisher` to fetch live from regulator portals.

```sh
uv run ogprod sources
uv run ogprod ingest brazil --year 2025 --year 2026 --data-dir ./data
uv run ogprod ingest norway --data-dir ./data
uv run ogprod ingest mexico --data-dir ./data
uv run ogprod ingest uk --data-dir ./data
uv run ogprod ingest argentina --year 2025 --year 2026 --data-dir ./data
uv run ogprod ingest netherlands --data-dir ./data
uv run ogprod ingest colombia --data-dir ./data
uv run ogprod ingest us-gom --year 2025 --year 2026 --data-dir ./data
uv run ogprod ingest guyana --data-dir ./data
uv run ogprod ingest italy --data-dir ./data
uv run ogprod ingest us-ak --data-dir ./data
uv run ogprod ingest denmark --data-dir ./data
uv run ogprod coverage --data-dir ./data
uv run ogprod sql "SELECT source, field_name, round(sum(oil_prod), 0) AS oil_bpd FROM production WHERE period = '2025-01-01' GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 10" --data-dir ./data
```

Python API:

```python
import ogprod

db = ogprod.Store("./data")
db.ingest("brazil", year=[2025, 2026])  # default: origin="mirror"
db.ingest("norway", origin="publisher")  # live fetch from Sodir
db.ingest("mexico")
db.ingest("uk")
db.ingest("argentina", year=[2025, 2026])
db.ingest("netherlands")
db.ingest("colombia")
db.ingest("us-gom", year=[2025, 2026])
db.ingest("guyana")
db.ingest("italy")
db.ingest("us-ak")
db.ingest("denmark")

df = db.production(source="brazil", start="2026-01")
fields = db.fields()  # GeoParquet 1.1 polygons / points
facilities = db.facilities()  # GeoParquet 1.1 FPSOs/platforms
wells = db.wells()  # GeoParquet 1.1 well points
```

### Web Visualization (`site/`)

Launch the standalone local explorer backed directly by DuckDB on your local store (after `just build-web` in a repo checkout, or out of the box from a built wheel):

```sh
uv run ogprod serve --data-dir ./data --open
```

Or export Layer-2 static assets (rollups, search index, `meta.json`, `llms.txt`, and `ogprod.pmtiles` via Felt's `tippecanoe`) and run the MapLibre + ECharts + lazy DuckDB-WASM explorer with Vite:

```sh
uv run ogprod export-web --sync-mirror --out-dir site/public/data --data-dir ./data
npm --prefix site ci
just dev
```

See [docs/data-architecture.md](docs/data-architecture.md) for the full storage layout, all 12 built-in source connectors, and the static web export contract, and [docs/data-sources.md](docs/data-sources.md) for the researched global survey of candidate countries and regulators.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md).

```sh
just check       # ruff format/lint + ty + pytest
just dead-code   # vulture
just complexity  # radon
```

## License

- **Code & documentation:** [MIT](LICENSE) — applies to the `ogprod` Python package, scripts, and web explorer source code.
- **Data:** `ogprod` does not relicense third-party public datasets. Production and geospatial data fetched from regulator portals or mirrored on [Hugging Face (`mralbu/ogprod`)](https://huggingface.co/datasets/mralbu/ogprod) remains governed by each publisher's open-government-data terms:
  - **Brazil (`brazil`) — ANP:** Brazilian Federal Open Data Policy ([Decreto nº 8.777/2016](https://www.planalto.gov.br/ccivil_03/_ato2015-2018/2016/decreto/d8777.htm)). Source: [ANP Dados Abertos](https://www.gov.br/anp/pt-br/centrais-de-conteudo/dados-abertos/fase-de-desenvolvimento-e-producao) and `gishub.anp.gov.br`.
  - **Norway (`norway`) — Sodir:** [Norwegian Licence for Open Government Data (NLOD) 2.0](https://data.norge.no/nlod/en/2.0). Contains data under NLOD 2.0 distributed by the Norwegian Offshore Directorate ([FactPages](https://factpages.sodir.no/) / [Open Data](https://www.sodir.no/en/facts/data-and-analyses/open-data/)), normalized and converted to canonical units/schemas by `ogprod`.
  - **Mexico (`mexico`) — SENER / CNIH (ex-CNH):** Mexican Federal Open Data Policy (*Datos Abiertos* / *Términos de Libre Uso MX*). Source: [SENER / CNIH SIH](https://sih-hidrocarburos.energia.gob.mx/) and [Mapa de Hidrocarburos](https://mapa-hidrocarburos.energia.gob.mx/) (incorporating data from CNIH/SENER and Petróleos Mexicanos).
  - **United Kingdom (`uk`) — NSTA:** [NSTA User Agreement](https://www.nstauthority.co.uk/site-tools/access-to-information/) (non-commercial reuse). Contains information provided by the North Sea Transition Authority and/or other third parties ([NSTA Production Data](https://www.nstauthority.co.uk/data-and-insights/data/themes/production/) & [NSTA Open Data Hub](https://open-data-ukcs-transition.hub.arcgis.com/)).
  - **Argentina (`argentina`) — Secretaría de Energía:** [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/). Source: [Producción de petróleo y gas por pozo — Capítulo IV](https://datos.energia.gob.ar/dataset/produccion-de-petroleo-y-gas-por-pozo) and [Yacimientos](https://datos.energia.gob.ar/dataset/produccion-hidrocarburos-yacimientos) (`datos.energia.gob.ar` / Secretaría de Energía de la Nación, mirrored on `datos.gob.ar`), normalized and aggregated to field level by `ogprod`.
  - **Netherlands (`netherlands`) — NLOG (TNO):** [NLOG Disclaimer](https://www.nlog.nl/en/disclaimer) (free reuse and redistribution with attribution). Source: [NLOG Production & Injection Data](https://www.nlog.nl/en/production-and-injection-data) and [GDN GeoServices OGC WFS](https://www.nlog.nl/en/files-interactive-map) (TNO – Geological Survey of the Netherlands / Ministry of Climate Policy and Green Growth).
  - **Colombia (`colombia`) — ANH & SGC (BIP):** [Creative Commons Attribution-ShareAlike 4.0 International (CC BY-SA 4.0)](https://creativecommons.org/licenses/by-sa/4.0/). Source: [ANH / `datos.gov.co`](https://www.datos.gov.co/Minas-y-Energ-a/Produccion-Fiscalizada-Crudo-Consolidada/fdvb-hsrf), [ANH Geovisor](https://geovisor.anh.gov.co/tierras/), and Servicio Geológico Colombiano (SGC — Banco de Información Petrolera).
  - **USA — Federal Offshore Gulf of Mexico (`us-gom`) — BSEE / BOEM:** US Federal Government Public Domain ([17 U.S.C. § 105](https://www.data.bsee.gov/Main/OGOR-A.aspx)). Source: [BSEE OGOR-A Production Data](https://www.data.bsee.gov/Main/OGOR-A.aspx) and [BOEM Mapping & Data](https://www.boem.gov/oil-gas-energy/mapping-and-data).
  - **Guyana (`guyana`) — Ministry of Natural Resources (PMP):** Public government open data published via the [Petroleum Management Programme](https://petroleum.gov.gy/production-data) (`petroleum.gov.gy`), paired with Stabroek Petroleum Production Licence (PPL) Annex A coordinates.
  - **Italy (`italy`) — MASE / UNMIG:** [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/). Source: [UNMIG Produzione nazionale di idrocarburi](https://unmig.mase.gov.it/ricerca-e-coltivazione-di-idrocarburi/produzione-nazionale-di-idrocarburi/) and UNMIG spatial registries (`unmig.mase.gov.it`), normalized to canonical units/schemas by `ogprod` (liquids converted from `kg` using standard Energy Institute / BP & IEA factors per ADR 0013).
  - **USA — Alaska (`us-ak`) — AOGCC / ADNR:** State of Alaska Public Records. Source: [Alaska Oil and Gas Conservation Commission (AOGCC) Data Miner](https://www.commerce.alaska.gov/web/aogcc/data.aspx) (`aogcccdnstorage.blob.core.windows.net/dataminerzip/`) and [Alaska DNR Division of Oil & Gas GIS](https://dog.dnr.alaska.gov/Information/MapsAndGis).
  - **Denmark (`denmark`) — Danish Energy Agency (ENS):** Public data published by the Danish Energy Agency; `ens.dk` posts no explicit licence for these files, so they are redistributed with attribution to the Danish Energy Agency. Source: [Monthly and yearly production](https://ens.dk/en/energy-sources/monthly-and-yearly-production), [Shape files for maps](https://ens.dk/en/energy-sources/oil-and-gas-related-data/shape-files-oil-and-gas-maps), and [Drilling activities](https://ens.dk/en/energy-sources/oil-and-gas-related-data/drilling-activities) (`ens.dk`), normalized to calendar-day rates by `ogprod` (gas converted from 0 °C `Nm³` to 15 °C `Sm³`).

