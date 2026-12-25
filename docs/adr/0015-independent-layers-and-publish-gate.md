# 0015. Publish production and geo independently, and gate each published month

Status: accepted

## Context

A source's production and its geospatial layers come from different endpoints that fail
independently. A broken fields shapefile used to fail the whole source, so good production
was not published.

The sanity gate compared only partition totals, and only for drops. A unit error that
multiplied rates by 1000 passed, and newly added months could hide the collapse of an older
one. Audit errors were printed but blocked nothing, and values that parsers could not read
became missing without a trace.

## Decision

1. **Layers fail alone.** `Store.ingest` saves production and every healthy layer, then raises
   `GeoIngestError`. The CI refresh reports the layer as `<source>/geo/<kind>`, publishes the
   rest, leaves the mirror's last good layer in place, and still exits non-zero.
2. **Published months are compared with the mirror's own copy.** For each changed partition,
   the publisher downloads the current file, pinned to the parent commit, and blocks when a
   published month disappears, drops more than 15%, or rises above 2x. Months below 5% of the
   column's peak are ignored, and the newest published month may rise because regulators often
   publish it incomplete. The partition-level checks remain.
3. **Definite integrity errors block.** An invalid partition blocks its source; an invalid geo
   schema, blank string, or malformed date blocks that layer. Continuity findings (such as
   `missing_months`) stay report-only, because some regulators have real gaps.
4. **Unreadable values are reported, not rejected.** Rate parsers emit
   `UnparseableValueWarning` with a count and samples. Known missing-value markers are silent.

`--force-sources` and `--force` override all publish checks.

## Consequences

- A large genuine correction by a regulator is held back until a maintainer forces the source.
- A failed baseline download fails the publish instead of skipping the comparison.
- An error confined to months that were never published, or a rise in the newest published
  month, is not caught by the month comparison.
- The thresholds come from a partial sample of mirror history (November–December 2026); revisit
  them if ordinary restatements start to be blocked.
