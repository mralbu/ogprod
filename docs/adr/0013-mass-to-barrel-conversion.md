# 0013. Mass-to-barrel conversion for mass-reported liquid streams (Italy UNMIG)

Status: accepted

## Context

`ogprod`'s canonical Layer-1 production schema stores liquid rates in volumetric barrels per day
(`bbl/d`, `float32`). Most regulators report liquids in volume (`m³`, `Sm³`, `bbl`), which convert
via exact ISO volume constants in `src/ogprod/units.py`.

Italy's MASE / UNMIG (`produzione-YYYY.csv`) reports natural gas volumetrically in `Sm³` (exact
conversion to `e3m3/d`), but reports all liquid streams by **mass (`kg`)**:

- `Olio` (crude oil)
- `Gasolina` (natural gasoline / condensate)
- `GPL` (LPG / NGL, primarily Gorgoglione / Tempa Rossa from 2020 onward)

UNMIG does not publish per-concession API gravity or density in the production dataset. Italy's
crude mix is split between heavy crudes (Gorgoglione / Tempa Rossa ~20° API, ~45% of 2025 crude;
Gela / Vega / Rospo Mare 10–16° API) and light sweet crudes (Val d'Agri ~39° API, ~40% of 2025
crude). Using a single global crude factor vs a curated per-field API lookup table differs by
−0.2% to +4.1% on national oil totals (2008–2025) and by roughly −3% to +16% on individual
light/heavy concessions.

## Decision

1. **Use standard Energy Institute / BP & IEA product-level mass-to-barrel factors** in
   `src/ogprod/sources/italy.py` rather than maintaining an external per-field API gravity table:
   - Crude oil (`Olio` → `oil_prod`): **`7.33 bbl/t`** (specific gravity `0.8581`, ~33.4° API —
     standard Energy Institute / BP Statistical Review & OPEC factor)
   - Condensate (`Gasolina` → `condensate_prod`): **`8.5 bbl/t`**
   - LPG / NGL (`GPL` → `ngl_prod`): **`11.6 bbl/t`**
2. **Surface the convention transparently without cluttering charts:**
   - Add an optional `methodology_note: str | None = None` attribute on `Source`, exported into
     `meta.json` and `llms.txt`.
   - In the Web Explorer (`DashboardFooter`), render `methodology_note` quietly only when a single
     source is selected (never on `"All Sources"` and never as a `known_gaps` warning banner).

## Consequences

- Every Italian liquid rate in Layer 1 is reproducible from UNMIG's published `kg` CSV using a
  single documented product constant, with no unverifiable secondary API-gravity lookups.
- Heavy-crude concessions (e.g. Gorgoglione / Tempa Rossa, Gela, Vega) are overstated by ~9–16%
  and light-crude concessions (Val d'Agri) understated by ~3% relative to true volumetric barrels;
  users inspecting Italy in the Web Explorer or `llms.txt` are explicitly informed of the density
  assumption.
- `units.py` remains strictly exact volumetric ISO conversions; density assumptions stay scoped to
  connectors that ingest mass-reported streams.
