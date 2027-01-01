# 0017. Skip and report publisher files with no machine-readable data

Status: accepted

## Context

Sources that publish one file per month fail as a whole when one file fails. The Danish
report for November 2026 was published as an image-only PDF, which blocked every other
Danish month and layer although only that month was unusable.

Skipping any file that fails to parse would hide layout changes and wrong totals, which need
a parser fix.

## Decision

1. A connector raises `UnreadableFileError` only when a file holds no machine-readable data.
   Any other parse error still fails the source.
2. A publisher ingest skips such a file, saves the rest, then raises `PartialIngestError`
   naming it. If no file could be read, the source fails.
3. Rows already stored for the years the file covers are kept, not replaced.
4. The CI refresh reports the file as `<source>/production/<file>`, publishes the source's
   other files, and still exits non-zero.

## Consequences

- The refresh keeps failing visibly until the publisher replaces the file; no month is
  listed as an exception in code, so a replacement is picked up by the next run.
- If an already published month becomes unreadable, the publish gate
  ([0015](0015-independent-layers-and-publish-gate.md)) still blocks the source, because the
  month would disappear from the mirror.
- Files passed with `--files` are not skipped: an unreadable one is an error.
