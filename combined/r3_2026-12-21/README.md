# December 2026 R3 release

The release covers 2,722 paired PMID, exposure and disease contexts from 1,271 articles. The two reviews came from ChatGPT and Claude. Direct Astra 6.3 review resolved disagreements, including source checks and the final visual corrections. The release uses the ChatGPT field provisionally for each of the 69 unresolved questions. No new model requests are made during publication.

* `records.json.gz` contains the effective study records, alternative estimates, source attempt identifiers and IDs of provisional fields. Where an adjudication names several estimates together, the structured result follows the designated pooling contrast or the first named stratum. The decision text retains the full correction.
* `decisions.json.gz` maps each question ID to context ID, field, estimate label, verdict, correction, source location and rationale. A means ChatGPT and B means Claude. Unresolved remains recorded even where the site uses ChatGPT.
* `application.json` reports the verified direct website selections, before optional latest-cohort, case, or subgroup filters. The same PMID may occur in several comparisons.

A usable reported ratio interval can support inverse-variance pooling without a known study N. The website leaves unknown counts empty. An interval derived from a coefficient p-value alone still requires analytic N. Fair JBI remains outside the default pool. Good and Moderate have equal eligibility. The site's conversion rules for nonmalignant diseases still require baseline risk for OR or HR conversion. One estimate represents each reviewed direct context on the site, with a usable adjudicated primary preferred. Additional estimates remain in the checkpoint.

Four existing manual decisions retain precedence. PMID 32814947 retains its journal result by default and the preprint under the site's preprint option. Unpaired contexts are outside this update.

## Reproduction

Start from the parent release with the producing code and this checkpoint. The optional offline import requires the private dated review archives, matching code, and R2 metadata. The replay and verification steps use no gateway.

1. To refreeze the checkpoint from the private sources, run `scripts/r3_december/import_reviews.py --outputs <archive-root>`. For a fresh installation, prepare the two new extension directories with `scripts/r3_december/extensions.py --prepare` and the paired context index.
2. Run `scripts/r3_december/materialize.py` once for each of `web`, `canonical`, `ibd` and `nonmalignant`, then for `seal`. Run `scripts/r3_december/extensions.py --seal` to verify and activate both extensions.
3. Use `scripts/r3_rebuild_summaries.py --refresh-preprint-bindings`, then rebuild both subexposure modes for the canonical and provisional summaries. In the provisional view build both latest-cohort settings and repeat each with `--preprints`, in order from all records to latest.
4. Run `scripts/verify_december_r3.py --write` to record the verified counts. Run without arguments to check them. Stage the complete release, verify the LFS deployment bundles and rebuild the sample-size snapshot against the final staged tree before committing.
