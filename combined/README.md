# MetaGut combined evidence — 2026-09-07

## Current UI release

The UI now uses `provisional_ui/` and its saved caches and summary figures.
For pending human reviews, complete ChatGPT estimates take precedence when both
pipelines are complete; otherwise the eligible complete pipeline is used, with
the higher saved JBI rating. Canonical adjudications below remain preserved.
The current article review list is
`human_review/metaGut_human_manual_review_2026-09-07.csv` (856 articles, 1,408 rows).
Earlier phase descriptions and counts below are retained as historical audit.

`effective_results.json` and `provisional_ui/effective_results.json` use Git LFS;
run `git lfs pull` after cloning to retrieve their exact saved contents.

`effective_results.json` is the current combined result. Both original screening tracks and all model-response receipts remain unchanged. This folder does not change the public UI's selected evidence source.

The comparison in `current_discrepancies.csv` / `metaGut_ChatGPT_ClaudeGemini_discrepancies_2026-09-07.csv` is the pre-adjudication comparison: 2,345 estimate pairs across 1,395 PMIDs. Its key variables are total sample size, effect size, and CI bounds, with rounding-tolerant comparisons. The associated p-value audit records 340 two-sided Wald resolutions and 23 unavailable resolutions.

Historical frozen title/abstract phase (before the authorized PMC full-text pass below): Astra adjudication used only titles and abstracts. `astra_adjudication/current_decisions.json` contains the validated decisions, and `review_dispositions.json` records every row's final disposition. Of 2,345 decisions, 1,095 were applied and 1,250 held. Among applied decisions, 630 still lack sufficient quantitative information; these remain eligible but unpoolable and need follow-up. At that historical checkpoint, the manual/full-text follow-up queue was 1,880 rows. Existing human decisions for all 15 manually reviewed contexts were preserved.

`subexposure_views/yes` and `subexposure_views/no` contain separate `Cached_results` and `Plot` sets. Pending disagreements and JBI FAIR evidence remain visible but do not enter pooling. Existing source imputation and adjusted-effect receipts are retained in UI rows. Neither CI-level assumption labels nor source-model selections are changed by these combined outputs.

Audit and reproducibility:

- `../outputs/astra_adjudication_2026-09-07_apply/application_report.json`: application counts, immutable-source hashes and staged-cache checks.
- `../outputs/astra_adjudication_2026-09-07_apply/final_verification.json`: human authority, overlay persistence and pooling checks.
- `../outputs/astra_summary_2026-09-07/plot_report.json`: both summary-plot builds.
- `../data/r3_recovery/2026-09-07/remaining_reviews.csv`: separate screening-recovery queue, containing 4 ChatGPT and 24 Claude+Gemini contexts.

Future `scripts/reconcile_screening_tracks.py` runs retain existing Astra overlays only when both original saved source records remain identical. A changed source requires renewed comparison and adjudication. The original discrepancy CSV remains an audit of the two screening tracks, even when their disagreement has a subsequent combined decision.

## Authorized PMC full-text phase — 2026-09-07

GPT-6 Astra reviewed available PMC article text with the user's authorization. PDF-only articles were skipped. This bounded pass contains 922 estimate-review rows: 710 supported corrections were applied, including 238 partial quantitative bundles that remain visible and unpoolable; 212 rows were retained. Of those retained rows, 0 already have human authority. 450 rows from this pass still need follow-up. These are estimate-row counts, not unique article counts or the full outstanding queue, which also contains articles without usable PMC text.

`astra_fulltext/current_decisions.json` stores source-linked decisions and durable record snapshots. `astra_fulltext/review_dispositions.json` covers every original review ID in this pass. Existing human decisions and unrelated resolved estimates are preserved. Numeric sample-size/effect/CI bundles are replaced atomically using verified article evidence; compatible missing non-key metadata may be retained, with a fill receipt. Existing JBI and scientific restrictions remain in force: FAIR evidence and incomplete quantitative bundles are displayed without contributing to pooling.

The full-text overlay is replayed by future combined rebuilds only while both original saved screening records have the same fingerprints. A changed source requires fresh adjudication. Both original screening tracks and historical abstract-phase audit artifacts remain unchanged. This saved combined release does not change the public UI's selected evidence source.

Both `subexposure_views/yes` and `subexposure_views/no` contain regenerated combined caches and summary forest/heterogeneity figures. Application backups, source hashes, live-data checks, and plot-build reports are in [`../../screening_status_reports/astra_fulltext_adjudication_2026-09-07/applications/metaGut/`](../../screening_status_reports/astra_fulltext_adjudication_2026-09-07/applications/metaGut/). `final_verification.json` verifies 15 human-reviewed contexts, 20,835 unrelated contexts, and 710 durable snapshots. The shared report directory contains the current article-level and remaining-review exports.
