# metaGut: include subexposures

Built from saved screening and manual-review evidence on 2026-09-05.

The public navigation defaults to **Yes**. Yes projects transitive descendants in `data/exposure_hierarchy.json` into the parent table and recomputes eligible pooled estimates, plots, and sample/power results. No uses direct exposure evidence. The selected mode persists in links, API requests, reanalysis, CSV export, Summary downloads, PDF footers, and workbook metadata.

| Mode | Exposure/scope groups | Cache files | Changed pooling groups | Summary PDFs | Workbooks |
|---|---:|---:|---:|---:|---:|
| Yes | 657 | 1314 | 24 | 224 | 32 |
| No | 652 | 1304 | 0 | 224 | 32 |

The Yes projection passes 349 parent-child evidence-superset checks. The pooling subset can be smaller than the displayed table: Fair records, manual holds, clinical exclusions, and correlated alternatives retain their restrictions. Same-study child projections and diamonds are deduplicated. Adjusted estimates are preferred within the same source/estimand. Explicit independent-population partitions are accepted only when all eligible alternatives identify their population; neither saved dataset currently uses this field.

Exports are in `yes/Plot/` and `no/Plot/`. Both mode manifests record source SHA256 and group-level pooling changes; `output_validation.json` records final PDF, workbook, and source-integrity checks. Original machine/combined/manual artifacts remain the source layer.

Canonical MetaVir categories and colors are shared, including separate B Vitamins, Fatty Acids & Lipids, and Diet categories. No dietary measurement classification was changed.

Validation: 112 regression tests passed, followed by 12 targeted subexposure tests after the last shared-policy and exposure-catalog updates. Python compilation, JavaScript syntax, and `git diff --check` passed. Tests cover transitive inheritance, source preference, Fair display-only behavior, same-study deduplication, absent saved evidence, mode persistence, and late-response guards.

The analyze endpoint now always returns saved evidence or an empty saved-evidence response. Unknown exposures and absent No-mode parents cannot enter live screening. During an early metaGut test, the previous slug mismatch reached the old live fallback and attempted network connections; those failed and no new screening result was obtained. The attempt was stopped, the fallback removed, and its sole added lowercase synonym alias reverted. The final outputs were generated from saved evidence.

No commit or deployment was performed.
