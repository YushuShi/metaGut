# IBD screening campaign

`scripts/run_ibd_extension.py` adds **Inflammatory bowel disease (IBD)** with
**Crohn's disease (CD)** and **Ulcerative colitis (UC)** as child scopes through
the existing disease selector. It reuses the current UI components and runs a
separate all-history evidence campaign through **October 24, 2026**, inclusive.
Each scope receives its own exposure queries and screening contexts. An overall
IBD estimate must be reported as such; CD and UC estimates are not automatically
combined into IBD or pooled with an overlapping overall estimate.

The profile is fixed in code rather than selected through model override
environment variables:

| Stage | Model | Requested reasoning effort |
|---|---|---|
| R1, sensitive relevance | `gpt-6-luna` | `high` |
| Primary R2, eligibility/extraction/JBI | `gpt-6.1-sol` | `high` |
| Primary R3, conditional verified PMC full text | `gpt-6-luna` | `high` |
| Comparison R2 | `claude-opus-5-5` | `high` |
| Comparison R3, conditional verified PMC full text | `gemini-3.8-flash` | `high` |
| Final adjudication | `gpt-6-astra` | `xhigh` |

The comparison pipeline inherits the same R1 decisions. Both R3 stages retain
their existing full-text gates. Astra uses the existing discrepancy matrix,
starts from the abstract and source records, and requests verified full text
when needed. Remaining scientific uncertainty is exported for human review;
source, schema and transport failures remain operational work. Provider effort
controls must be supported by the configured gateway before paid screening is
started; an unsupported control must not silently become a default effort.

All new evidence lives under
`data/monthly_updates/ibd_extension_2026-10-24/`, caches under
`combined/ibd_extension_2026-10-24/`, and plots under
`static/ibd_extension_2026-10-24/`. The old nonmalignant campaign's default
models, cutoff, manifest schema and namespaces remain unchanged.

The schema-2 campaign manifest binds exact queries, cutoff, original/adapted
prompts, models and reasoning efforts. Its `screening_contract_digest` binds
the model/effort mapping. Every stage receipt hashes the manifest; changing
effort therefore invalidates resume rather than reusing differently configured
paid results. The adjudication criteria include this same contract, binding it
to the saved Astra request digests and response receipts.

From the repository's configured Python environment, prepare without inference:

```sh
python scripts/run_ibd_extension.py --stage snapshot
python scripts/run_ibd_extension.py --stage prepare
```

`snapshot` creates an immutable checksum baseline of pre-existing published
results and durable release evidence at
`outputs/ibd_extension_2026-10-24/preservation_baseline.json`. Repeating it
verifies the baseline rather than replacing it. It excludes the new campaign's
namespace and scratch artifacts. `prepare` writes/checks the isolated manifest,
preservation check and report, without loading credentials or making API calls.

After the configured gateway's model and effort controls are verified, the
existing stage runner can be used:

```sh
python scripts/run_ibd_extension.py --stage preflight
python scripts/run_ibd_extension.py --stage all
python scripts/run_ibd_extension.py --stage report
```

`preflight` lists model availability and does not classify articles. The named
stages are `discover`, `r1`, `r2`, `validation-r2`, `r3`, `validation-r3`,
`reconcile` and `publish`. Completed stages are reused only after their saved
hashes and native lineage validate. `--through` accepts only the fixed cutoff;
a different cutoff or reviewer profile requires a new campaign generation.
Do not delete receipts to bypass a failed or interrupted paid call.

The unresolved scientific queue is
`reconciliation/human_review.csv`, with both pipelines' decisions and reasons,
Astra's decision/confidence/reason, full-text availability and blank human
decision/notes fields. `quantitative_report.json` distinguishes contexts from
deduplicated PMIDs and preserves unavailable counts until stages complete.

Run offline regression checks with:

```sh
python -m unittest tests.test_ibd_campaign tests.test_nonmalignant_campaign tests.test_nonmalignant_resume
```

## Overlapping retrieval and R1

`scripts/run_ibd_streaming.py` can classify completed exposure groups while a
separate `--stage discover` process continues searching and fetching PubMed
records. Do not run the original `--stage all` concurrently: it would also
start R1. The coordinator advances the remaining stages after adoption.

An exposure becomes ready only after all three disease queries and every
descendant exposure's queries finish. This preserves the existing exposure
deduplication rules. The coordinator verifies the query receipts, retrieves
exact-PMID metadata into a separate cache, applies the native publication-date
rules, then runs the unchanged high-effort Luna R1 on an immutable exposure
shard. Both retrieval processes use at least one second between request starts,
including public fallback, keeping their combined rate at no more than two
requests per second.

Each shard keeps its candidate packet, original R1 packet and usage ledger,
query snapshot and metadata source hashes. At the end, adoption checks every
article and context against the final canonical candidates. Changed evidence
blocks adoption as an operational issue. Original decisions and charges are
retained once; native R1 handles only any remaining unscreened contexts.
The canonical R1 stage receipt also binds the immutable streaming evidence.

```sh
python scripts/run_ibd_streaming.py
```

Live parallel progress is in `streaming_r1/status.json`; the active shard's
`first_screen_progress.json` records its current decisions and paid calls.
Discovery's native request total excludes the separately receipted early
metadata requests under `streaming_r1/metadata/`. Count those source chunk
requests once when reporting total retrieval usage. No retrieval charge is
added to model costs.

## Live cost tracking

The read-only cost observer consolidates all five exact model IDs for every
exposure, including zero-use rows. It reads native call ledgers, original R1
shards, comparison gateway/unknown-billing receipts and Astra attempts. Adopted
R1 copies, receipt-cache copies and cached adjudication rereads are counted
once. Distinct paid attempts remain separate even when their outputs match.

```sh
python scripts/ibd_cost_report.py --watch --interval 30
```

Artifacts under the campaign's `cost_tracking/` directory are:

- `calls.jsonl`: cumulative, hash-linked financial events with stable call IDs.
- `by_model_exposure.json`: current model totals and exposure-by-model rows,
  including calls, token counts, stages, gateway USD, estimated USD and unknown
  billing counts.
- `cost_summary.txt`: the same breakdown in a readable tabular report.

Gateway charges are authoritative. Published-rate estimates are marked and
kept separate; unknown billing is never represented as zero. Mixed-exposure
comparison calls are attributed by their saved context-count weights and are
explicitly marked as allocations. Model totals count each such call once.
Reasoning tokens are part of output tokens and are not charged twice. The
observer covers checkpointed receipts; response-less native failures may still
require reconciliation against gateway billing. Running the observer never
dispatches a model call or alters screening results.

Native timeout and connection failures observed in the retained runtime log
are recorded separately with unknown token usage and billing. Replaying a
previously paid response does not create another financial call. Mixed-exposure
cost allocations remain labeled as allocations rather than exact invoice splits.

## Audited recovery and source-format skips

The October 25 user instruction to skip the two scanned articles is preserved in
`scanned_article_skip_authorization_2026-10-25.json`. Exact-identity official
source proofs support these terminal source-format decisions; they create no
full-text model call, extraction or JBI appraisal. No publication-age cutoff is
inferred. Readable official sources already verified by either pipeline can be
revalidated and reused by the other pipeline or Astra.

Paid parsed Luna responses and their validation diagnostics are retained under
`full_text_response_audit/`. A complete independently valid R3 estimate can be
retained as a standalone bundle when its model-reported exact-reaffirmation
claim conflicts with its returned identity fields. The original claim remains
in the audit; no R2 fields are mixed into the replacement estimate.

Offline replay decisions live under `full_text_response_replay/` and
`validation/gemini_response_replay/`. They bind the original paid response,
requested model/effort, source text, R2 context, normalization implementation
and existing result digests. Selection uses the earliest whole valid response,
without choosing a favorable quality grade. Original rejected Gemini caches and
financial receipt statuses remain intact; derived acceptance has its own proof
and is reproduced during native resume. A bounded p-value remains identified as
a bound; any derived p-value follows the existing CI-based policy.

`r3_review_variation.json` preserves the repeated Tea/UC appraisals. Its flagged
context requires full-text Astra adjudication even if the two final pipelines
agree. Abstract-stage requests receive numeric/JBI summaries; the full-text
request and human-review audit retain the complete reviewer records.

The original preservation baseline is never replaced. Its check distinguishes
an explicit list of hand-maintained frontend sources from generated assets and
saved scientific evidence, and records source edits separately. Cached recovery
does not bypass scientific packet, source, model or effort validation.

## Full-text availability policy and human-review CSVs

The subsequent user instruction to skip articles without available full text is
applied article-wide only to exact PMIDs with verified unavailable-source
receipts. A blank PMCID alone is insufficient. The recorded availability scope
is the official PubMed-to-PMC lookup; this does not claim an exhaustive search of
publisher or subscription access. The separate scanned-page exclusions remain
in effect, without inferring a publication-age cutoff.

`scripts/ibd_policy_release.py` streams the original sealed reconciliation,
checks its SHA256 against the reconcile stage receipt, and writes an immutable
derivation under `policy_generations/source_skips_2026-10-25/`. Its compact
publication projection is explicitly distinct from a native full reconciliation.
It retains surviving display records and every skipped context, preserves the
original model/Astra records, and counts all original contexts. No model call is
made by this derivation.

The two CSV tables are saved in
`manualReview/combined/ibd_extension_2026-10-24/policy_views/source_skips_2026-10-25/review/`.
The former review directory is a compatibility link, preserving sealed logical
paths and original file hashes. These files remain local and have no UI link.
`discrepancies.csv` records saved classification, numeric, appraisal and metadata
differences, including resolved and source-skipped cases. Nonblocking detail
differences remain distinguishable from pending eligibility decisions. Blank
`human_review_decision` and `human_review_notes` columns are editable in the
local CSV file. `skipped_articles.csv` gives one row per skipped PMID with
context counts and source proofs. Both carry source/policy provenance, use UTF-8
and LF line endings, and are verified field by field against the source-bound
intermediates before publication.

`scripts/publish_ibd_source_skip_release.py --stage publish` regenerates caches
and summary assets in that isolated namespace using the existing scientific
publisher. After pooled-input and numerical-equivalence verification,
`--stage activate` seals every generated file in a policy manifest and replaces
`active_policy_view.json` atomically. The app verifies the selected scientific
policy files. Review CSVs are saved in the metaGut folder only; they have no UI
link or download endpoint. Missing
scopes stay absent in the selected generation. Original screening, costs,
reconciliation, human-review CSV, stage receipts and published caches remain
unchanged.
