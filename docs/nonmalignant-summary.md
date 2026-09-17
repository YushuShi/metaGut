# Nonmalignant digestive disease summaries

The main evidence page and **Summary** selector include MASLD / NAFLD,
gallstone disease / cholelithiasis, diverticulitis / diverticular disease, and
acute pancreatitis. Summary downloads follow the selected **Include
subexposures** setting. PDF figures are available in English, Chinese,
Spanish, and French; combined and dietary tables are downloadable as Excel.

This publication uses the sealed, reviewed September 14 campaign subset:
53,361 of 53,415 article-exposure-disease contexts. The 54 deferred contexts
remain excluded. This is an interim analysis, not complete screening. The
notice remains in figures and workbooks. The app omits screening-status
banners on the evidence and summary pages; coverage metadata is preserved.
The September 16 standalone ASTRA review CSVs are not a replacement for the
sealed campaign packet and are not automatically promoted into this view.

The saved summary rules remain Good/Moderate JBI quality, at least 50
reported or estimated cases, and eligible ratio effects. With no validated
nonmalignant reference risk, the saved analysis pools native RR/IRR only;
OR/HR records retain their existing display-only status. Counts and totals
come from the rows actually retained by the analysis engine. The generator
uses unrounded effect estimates and confidence/prediction intervals.

Forest panels require at least two studies per exposure. This snapshot has
eight available panels per subexposure setting: two for acute pancreatitis,
four for diverticular disease, and two for gallstones. MASLD has one
eligible study, available in its table, and no pooled forest panel.
Heterogeneity panels are unavailable where their existing data thresholds
are not met. Both settings currently yield the same summary values.

The active snapshot is selected by
`combined/nonmalignant_extension_2026-09-10/active_interim_view.json`.
Its manifest binds the result caches, analysis images, summary figures, and
workbooks by SHA-256. A damaged pointer fails closed for these diseases;
historical cancer summaries use their existing source tree.

Verify an installed snapshot without network access:

```sh
python scripts/rebuild_nonmalignant_summary.py --verify-only
```

Rebuild after a summary-generator change, using the active verified caches:

```sh
python scripts/rebuild_nonmalignant_summary.py
```

The command validates all source asset hashes before building a new versioned
directory, then activates the completed snapshot atomically. It preserves
scientific source records and the original screening denominator. It does
not retrieve articles, process article PDFs, or call a model. Rerunning an
unchanged build verifies and reuses the existing snapshot.

Validation includes the full asset inventory, all four summary scopes, both
subexposure settings, every declared localized PDF and workbook download,
missing-plot responses, source-image links, pooling counts, and corruption
handling. All 32 distinct PDF figures were rendered and visually reviewed
(64 files across the two settings). Browser visual inspection was unavailable
in this session; the routes and JavaScript controls were checked offline.
