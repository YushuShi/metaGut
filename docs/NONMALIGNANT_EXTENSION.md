# Additive nonmalignant disease campaign

The `nonmalignant_extension_2026-09-10` campaign runs only the newly requested
diseases. It uses the existing retrieval, screening, extraction and analysis
engines with isolated output directories. Previously saved scientific results
are immutable. The pre-extension repository versions were pushed first:
**metaGut `5757f4c6`** and **metaBreath `ba28d7a`**.

The search covers full publication history through **2026-08-29**, inclusive,
using the repositories' existing date handling. It is not a monthly-only search.
The run manifest records the exact diseases, disease queries, cutoff, prompt
digests and existing model contracts. Do not change this cutoff or the manifest
to reuse an existing campaign directory for a different generation.

## Architecture and preservation boundaries

1. **Disease scopes and aliases.** `nonmalignant_disease_config.py` adds MASLD /
   NAFLD, gallstone disease / cholelithiasis, diverticulitis / diverticular
   disease and acute pancreatitis in metaGut; COPD and IPF in metaBreath. Exact
   aliases and the requested MeSH headings are separate from the unchanged
   historical cancer ontology. Scope notes reject the prohibited broad aliases
   and automatic subtype equivalences. No nonmalignant baseline disease risk
   is invented or borrowed from a cancer scope.

2. **NCBI/PubMed retrieval.** `scripts/monthly_evidence_update.py` remains the
   query and discovery engine. metaGut's new disease components reuse
   `digestive_cancer_config._fielded_phrases`; metaBreath supplies its exact
   fielded disease components to the existing exposure × disease query builder.
   The campaign uses metaGut's `combined` exposure catalog and metaBreath's
   `all` exposure scope, retaining the existing exposure aliases, restrictions,
   date windows, deduplication, caching, rate handling and retries.

3. **Three screening rounds.** `scripts/run_nonmalignant_extension.py` delegates
   to the existing `first_screen`, `second_screen` and conditional
   `full_text_review` functions. metaGut implements these in its monthly module;
   metaBreath delegates to `scripts/dual_screening.py`. R3 retains the existing
   full-text gate; an abstract-sufficient study does not require a fabricated R3
   review. Prompt adaptation is limited to requested disease identity in this
   campaign process. It removes cancer-only contradictions for the requested
   nonmalignant outcomes while retaining the existing exposure, human-study,
   study-design, incidence, JBI and quantitative requirements. Original and
   adapted prompt hashes are retained in the manifest; no global historical
   prompt or decision file is rewritten.

4. **Two final screening tracks.** The primary track uses the existing ChatGPT
   screening stages. `scripts/run_claude_gemini_parallel_review.py` supplies the
   existing comparison R2 and R3 stages, using the original R1 PASS lineage.
   The comparison track inherits R1 exclusions without making another R1 call.
   Exact model names are those enforced by the existing engines and recorded
   in `campaign_manifest.json`; the campaign does not select substitute models.
   `normalized_packets` verifies native primary final reconstruction and
   comparison coverage, source lineage, model/protocol, R3 gates and full-text
   receipts before producing comparable final packets. The three scientific
   statuses are `include`, `exclude`, and `eligible but not poolable`, with
   existing native names `INCLUDE_META`, `EXCLUDE`, `ELIGIBLE_NOT_POOLABLE`.

5. **Scientific outputs and audit records.** New working artifacts live under
   `data/monthly_updates/nonmalignant_extension_2026-09-10/`. Original search,
   screening, extraction, meta-analysis, adjudication and website evidence files
   remain where they were. The preservation baseline is
   `outputs/nonmalignant_extension_2026-09-10/preservation_baseline.json`.
   Checks compare original scientific-file SHA-256 values before and after
   stages and stop on a difference. The campaign never invokes historical
   apply/rebuild commands. New display caches use
   `combined/nonmalignant_extension_2026-09-10/`; newly generated native plots use
   `static/nonmalignant_extension_2026-09-10/{yes,no}/`. Old cache and plot trees
   are not regenerated. Campaign cost reports also stay under the new run;
   metaBreath's primary cost report covers all selected exposures.

6. **Astra adjudication.** The new campaign calls
   `scripts/nonmalignant_reconciliation.py` rather than changing legacy
   reconciliation policy. Its explicit matrix covers all nine ordered status
   pairs. Agreements require no Astra; numerical differences alone do not
   change that rule. Both nonpoolable results retain the ChatGPT record. A
   nonpoolable result takes precedence over an exclusion and retains that
   pipeline's complete record. Only include/exclude and include/nonpoolable
   disagreements call Astra. The injected transport uses the existing gateway
   client and returns a structured decision, confidence, reason,
   `full_text_needed`, source evidence quote and selected saved record.

7. **Full text and human review.** Every Astra case starts with title, abstract,
   metadata, existing criteria, classifications and reviewer reasoning.
   Full-text fields embedded in previous extraction or round records are kept
   out of the abstract request. A confident, source-supported abstract decision
   stops immediately. Low confidence or an explicit need for full text invokes
   the repository's existing verified PMC loader; raw article identity and
   source receipts remain enforced. Missing PMCID metadata is checked with the
   official PubMed-to-PMC route before being treated as unavailable. The
   existing Astra confidence rule is retained: `high`, or a numeric confidence
   from 0.9 through 1.0. Unresolved scientific uncertainty after available
   sources, or verified full-text unavailability, enters the human CSV. API,
   source integrity, malformed response and transport failures are operational
   work, never human scientific-review cases.

8. **Extraction and pooling.** A reconciled result selects one intact saved
   pipeline record; Astra cannot invent or merge quantitative fields. Both
   original records and all round reasons remain in the audit. `include` allows
   display and is tested against the existing quantitative and JBI rules for
   each estimate. An included result whose extraction is not usable remains
   visible without pooling. `eligible but not poolable` is always displayed and
   is explicitly barred from the numerical dataset. `exclude` is neither
   displayed as eligible evidence nor pooled. Without a validated disease
   baseline, metaGut retains native RR and its existing IRR-as-RR treatment;
   OR/HR remain display only. metaBreath retains native RR; its IRR/OR/HR
   conversions require a baseline and remain display only when one is absent.
   Actual pooled-study counts therefore come from `publication_report.json`,
   after all existing harmonization and hierarchy gates, not merely from the
   earlier classification-level counts.

9. **Website hierarchy and studies.** `app.py` and the disease configuration
   expose the new scopes through the existing selector/hierarchy and cache
   conventions. New evidence is routed to the campaign cache namespace;
   historical disease routes retain their old sources. Existing parent/child
   exposure projection produces both subexposure views. The native analysis
   engine generates the normal plots in the new static namespace, and cache
   metadata preserves its effect-harmonization and locale information. Eligible
   nonpoolable studies remain identifiable in the evidence table while the
   analysis dataset separately enforces their exclusion from pooling.

## Operating and resuming

Use the repository's configured Python environment and existing authorized
credential source. From the respective repository root:

```sh
python scripts/run_nonmalignant_extension.py --stage verify
python scripts/run_nonmalignant_extension.py --stage preflight
python scripts/run_nonmalignant_extension.py --stage all --through 2026-08-29
```

`preflight` checks gateway model availability; it does not classify articles.
Only the new diseases are available to this runner. The driver holds one
campaign lock per repository, so a second process must not write the same run.

To inspect progress or resume a specific stage:

```sh
python scripts/run_nonmalignant_extension.py --stage report
python scripts/run_nonmalignant_extension.py --stage r2
python scripts/run_nonmalignant_extension.py --stage reconcile
```

The stage names are `discover`, `r1`, `r2`, `validation-r2`, `r3`,
`validation-r3`, `reconcile`, and `publish`. Successful stages receive receipts
under `stage_receipts/`, binding exact manifest/input/output hashes. Resuming
`all` verifies those bytes and reuses completed stages. Existing completed
native stages from the initial runner are adopted only after native validation;
completed candidate files and finalized results are not rewritten to resume.
Changed inputs or a broken seal require investigation rather than another paid
run over the same work. Discovery counts are retained separately after the
native metaGut discovery engine removes its temporary progress file.

Every Astra/source operation writes a pending receipt before dispatch and a
digest-bound response afterward. Valid successful receipts are reused. A failed
or interrupted paid Astra request is not automatically repeated. After the
cause has been resolved and retry is authorized, the explicit retry command is:

```sh
python scripts/run_nonmalignant_extension.py --stage reconcile --retry-failed-astra
```

Do not delete receipts to bypass retry or lineage checks. No process interruption
should occur during an active paid request merely to load a newer script.

Useful artifacts, relative to the new run directory:

| Artifact | Purpose |
|---|---|
| `campaign_manifest.json` | Exact disease/query/date/prompt/model contract |
| `discovery_counts.json`, `esearch_audit.json`, `candidates.json` | Native query counts and deduplicated candidate metadata |
| `first_screen.json`, `second_screen.json`, `full_text_review.json` | Original primary round decisions |
| `final_screening.json` | Native primary final packet |
| `validation/claude_r2_results.json`, `validation/gemini_r3_results.json` | Original comparison round decisions |
| `chatgpt_final_packet.json`, `validation_final_packet.json` | Validated comparable packets with all original rounds |
| `reconciliation/combined_final_screening.json` | Final classifications and complete reconciliation audit |
| `reconciliation/astra/` | Immutable-attempt request/response and source receipts |
| `reconciliation/human_review.csv` | Only unresolved scientific cases; manual decision/notes initially blank |
| `reconciliation/operational_errors.json` | Resumable operational failures, separate from human review |
| `publication_report.json` | Actual displayed and pooled estimate/article counts |
| `quantitative_report.json`, `run_status.json` | Per-disease counts and current stage/blocker |
| `preservation_check.json` | Latest original-output checksum comparison |

An article can have several exposure × disease contexts. Reports distinguish
PMIDs, contexts and estimate rows. Summed PubMed query matches can count a PMID
more than once across exposure queries; they are labelled separately from
deduplicated date-eligible candidates. Missing or unfinished-stage counts remain
unavailable rather than being fabricated as zero.

## Verification

`tests/test_nonmalignant_reconciliation.py` contains **35 tests in each
repository**, covering the full ordered matrix, Astra escalation and confidence,
source/audit preservation, operational failures, human queues, quantitative
gates, paid retry receipts and bounded progress checkpoint writes.
`tests/test_nonmalignant_resume.py` adds **17 tests in each repository** for
candidate reuse, exact stage seals, source lineage, native final adoption and
tampering. The disease/search, native three-round screening and publication
tests exercise the repository-specific engines and UI/data paths separately.
Tests use synthetic artifacts and temporary directories; no paid classification
or old scientific-output modification is necessary to run them.
