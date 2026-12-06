# 0002. Brazil and Argentina are not refreshed on GitHub Actions

Status: accepted

## Context

`www.gov.br` resets TCP connections from GitHub Actions' Azure IP ranges, so Brazil ANP
downloads fail on hosted runners regardless of retries. Argentina's `datos.energia.gob.ar`
file downloads similarly time out from cloud / non-Argentine runner IPs.

## Decision

`scripts/ci_refresh.py` refreshes only the 10 CI-reliable sources:
`DEFAULT_CI_SOURCES = ("norway", "mexico", "uk", "netherlands", "colombia", "us-gom", "us-ak", "guyana", "italy", "denmark")`.
Brazil and Argentina are seeded and updated from a machine that can reach `gov.br` and
`datos.energia.gob.ar` using `scripts/publish_mirror.py`, or by triggering the workflow
manually when a portal is reachable.

## Consequences

The Brazil and Argentina partitions on the mirror lag until someone refreshes them locally.
Revisit if `gov.br` stops blocking Azure, `datos.energia.gob.ar` stops timing out from CI,
or a self-hosted runner becomes available.
