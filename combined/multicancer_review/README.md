# Reviewed multisite gastrointestinal evidence release

The checkpoint contains 37 reviewed contexts and 67 directly reported effect rows. Of those rows, 31 meet the current pooling gates: 28 new rows, two replacement EPIC categorical estimates, and the retained NIH-AARP female dairy/CRC estimate. Thirty-six remain display-only because of quality, cohort overlap, or correlated calcium alternatives. Four prior provisional pooled rows are removed or held: the EPIC colon-substitution/CRC mislabel, the EPIC HCC-substitution/broad-liver mislabel, the unresolved NutriNet CRC estimate, and the older NIH-AARP calcium/CRC report now overlap-held.

EPIC uses Supplement Table 5 Model 2 Q4/Q1; main-table continuous units are not assumed. NIH-AARP and Uruguay sex strata retain separate denominators. Fair-quality 19640186 remains ineligible and its CRC sample is corrected to 361 cases plus 2032 controls. Incomplete original CIs for 10760833 and 31029049 remain on hold. Exact GI histology restrictions are enforced. Hodge SSB and ASB are separate canonical exposures.

Primary tables, criterion-level JBI appraisals, nine-paper dispositions, and superseded context snapshots are retained under `data/manual_evidence/multicancer_2026-09-29/`. Historical model ledgers are unchanged. The historical source-digest mismatch predates this task; the exact existing file was hashed and preserved before/after generation.

Reproduce from the committed source checkpoint:

```sh
python scripts/install_multicancer_revision.py --skip-summaries
python scripts/refresh_multicancer_summaries.py --workers 2
python scripts/validate_multicancer_release.py
```

The application report binds summary sources, workbooks and manifests by SHA-256. Release validation checks 216 exposure/workbook combinations across 72 workbooks against current saved rows. Built from an isolated checkout of the recorded base commit, including its committed trend-CI corrections. A narrow missing-receipt type check prevents those corrections from crashing on pandas NaN values. Focused source, selection-flow, ASB separation and missing-receipt tests: 27 passed. Representative forest PDF rendered and visually checked.
