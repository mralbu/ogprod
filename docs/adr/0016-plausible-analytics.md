# 0016. Plausible page views alongside GoatCounter

Status: accepted

## Context

We also want visits to the public explorer in our self-hosted Plausible instance. Plausible
is cookieless, like GoatCounter (see [0012](0012-cookieless-analytics-goatcounter.md)).
`site/index.html` is also the source of the `ogprod serve` bundle shipped in wheels, so a
hardcoded snippet would load the tracker on users' own machines.

## Decision

- A Vite plugin injects the Plausible snippet into `<head>` only when
  `VITE_PLAUSIBLE_SCRIPT_URL` is set at build time. `deploy-site.yml` sets it only in
  `mralbu/ogprod`, so local dev, forks, and wheels never report.
- Plausible uses its default automatic page views. Per-selection virtual paths and custom
  events stay in GoatCounter only.

## Consequences

The explorer keeps its state in the query string with `replaceState`, so Plausible reports
visits, not which entities people open. The Plausible host must serve the script and
`/api/event` without authentication.
