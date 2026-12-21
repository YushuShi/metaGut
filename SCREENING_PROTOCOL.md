# MetaGut article-screening protocol

## Disease searches

The PubMed/NCBI fetch list is generated from `digestive_cancer_types.csv` by
`digestive_cancer_fetch_manifest()`. Every record carries its canonical scope,
generic cancer name, aliases, optional subcategory, MeSH term, exact query, and
scope-specific lifetime incidence. Aliases are OR-ed within a scope query; they
are not issued as extra searches.

The 23 canonical hierarchical scopes are:

- Esophagus cancer
  - Esophagus squamous cell carcinoma
  - Esophagus adenocarcinoma
- Gastroesophageal junction adenocarcinoma
- Stomach cancer
  - Stomach adenocarcinoma
  - Stomach gastrointestinal stromal tumor (GIST)
- Small intestine cancer
  - Small intestine adenocarcinoma
  - Jejunum and ileum neuroendocrine tumor (NET)
- Ampulla of Vater adenocarcinoma
- Colorectal cancer
  - Colon adenocarcinoma
  - Rectum adenocarcinoma
- Liver and intrahepatic bile duct cancer
  - Liver hepatocellular carcinoma
  - Intrahepatic cholangiocarcinoma
- Perihilar cholangiocarcinoma (Klatskin tumor)
- Distal extrahepatic cholangiocarcinoma
- Gallbladder adenocarcinoma
- Pancreatic cancer
  - Pancreatic ductal adenocarcinoma
  - Pancreatic neuroendocrine tumor (PanNET)

Example: the Stomach cancer search contains both “stomach cancer” and “gastric
cancer” plus other aliases and the Stomach Neoplasms MeSH term. Stomach
adenocarcinoma is also screened as its own child context.

Every exposure–scope query is issued in fixed, non-overlapping 10-year PubMed
publication-date periods anchored at 1900: 1900–1909, 1910–1919, and so on,
with the final 2020 period clipped to the requested end date. Each period's
reported count, retrieved count, and actual request count are audited. A period
with more than PubMed's 10,000 retrievable UIDs is recursively split by date;
every resulting window must reconcile exactly before it can be checkpointed.
If PubMed assigns the same PMID to more than one fixed period, every period must
still reconcile independently. The run retains the sum of raw period matches,
audits the overlapping PMID list and its per-PMID period counts, and deduplicates
the union before metadata retrieval and screening. “Duplicate occurrences” means
appearances after a PMID's first occurrence, so it equals raw period matches
minus unique PMIDs. The same overlap accounting applies between child windows
created by recursive splitting; duplicates within a single paginated leaf remain
an integrity failure.
The run writes `pubmed_search_periods.json` and `esearch_audit.json` so this
retrieval evidence remains available after resumable progress is cleaned up.

## Screen 1 — sensitive relevance screen

Model: `gpt-5.6-luna`

Input: title, abstract, and MeSH terms. The screen
passes plausible nutritional-exposure/incident-primary-digestive-cancer
evidence. It excludes only:

- records for which PubMed supplies no abstract; these stop deterministically as
  `S1-NO-ABSTRACT` before any Luna call;
- a clearly irrelevant lexical or exposure/cancer match;
- treatment, survival, prognosis, recurrence, or mechanism-only work with no
  incident-cancer question; and
- a clear review, systematic review, scoping review, narrative review, umbrella
  review, or meta-analysis.

Missing effect estimates, confidence intervals, sample size, or case count is
never by itself a first-screen exclusion. Every failure, including a missing
abstract, records an auditable first-screen code.

## Screen 2 — eligibility, extraction, and preliminary JBI

Model: `gpt-5.6-sol`

Transport/output contract: OpenAI Responses API with `store=false` and strict
JSON Schema Structured Outputs. The second-screen packet records its independent
R2 protocol version, API style, structured-output version, and exact schema
digest. Legacy Chat Completions/free-form JSON progress is never resumed or
merged. An explicit `--force` R2 restart first copies and SHA-256 verifies those
legacy R2 artifacts under `superseded_second_screen_generations/`; the completed
Luna `first_screen.json` is outside that migration and remains unchanged.
Use the offline `--stage prepare-second-screen` step first when the archive
should be inspected before any credential is loaded or API call is possible;
then start `--stage second-screen` without `--force`.

Input: title, abstract, and MeSH terms. The screen
requires an original human study of the requested nutritional exposure and
incident requested cancer scope. It excludes reviews/non-primary publications,
preclinical studies, exposure or cancer mismatches, inseparable compound
exposures, wrong/post-diagnosis outcomes, benign/precursor-only endpoints,
diagnostic/mechanistic-only studies, and duplicate or non-separable estimates.
Benign-only exclusions include nonmalignant adenomas or adenomatous polyps of
the esophagus, stomach, duodenum/small bowel, ampulla, colon/rectum, liver, bile
duct, gallbladder, and pancreas. The deterministic title guard does not exclude
a title that also names cancer, carcinoma, or another malignant outcome; Sol
must evaluate whether that cancer result is separable.

It also excludes—not separately pools—studies focused on:

- Mendelian randomization or instrumental variables;
- genetically predicted exposure, genetic risk scores, or GWAS proxies;
- genotype, SNP, polymorphism, mutation, or gene-expression effects;
- gene–exposure or genotype–exposure interactions; or
- family-history/hereditary risk as the study exposure or central analysis.

Merely adjusting an otherwise conventional exposure analysis for family history
or a genetic covariate is not a genetic-focus exclusion.

For eligible contexts, Sol extracts the effect estimate and type (RR, IRR, OR,
or HR), both confidence limits, p-value, total sample, case count, comparison,
design, timing, continent, measurement method, inversion direction, and direct
supporting text. It applies the appropriate JBI cohort, case-control,
cross-sectional, or RCT checklist. Grades are Good (>80%), Moderate (51–80%),
and Fair (<51%). Unreported checklist facts are Unclear, never assumed Yes.

A conventional study is poolable when it has a coherent RR, IRR, OR, or HR
with both 95% confidence limits and its JBI grade is Moderate or Good. Fair
studies remain eligible and are excluded from the default analysis. Quantitative
or endpoint problems remain non-poolable regardless of JBI grade.

For a usable reported ratio interval, the study may contribute even if the
analytic sample size (N) and case count are unknown. If the ratio itself is
absent, the pipeline can use the geometric midpoint of the interval under the
log-symmetry assumption and flags that derivation. Extract N whenever reported.
Never substitute an overall cohort size for an unknown analysis-specific N.

When both confidence limits are unreported but a positive ratio effect and an
invertible two-sided p-value are available, the pipeline derives a 95% Wald
interval on the log scale and records the method. Pooling this p-derived
interval still requires a positive analytic sample size. A reported upper bound such
as `p<0.01`, a lower bound, p=0/1, or an effect exactly equal to 1 is not
uniquely invertible and remains unfilled.

## PMCID full-text screen

Model: `gpt-5.6-luna`

An included context with an available PMCID is sent to full text when
quantitative evidence remains insufficient after completion or the preliminary
JBI grade is Fair. Missing N alone does not trigger full-text review when the
ratio has a usable reported confidence interval. The PMC JATS
article is then re-extracted and the JBI checklist is reappraised. No value may
be inferred or invented.

## Failure isolation and deferred retry

A failed model batch never cancels unrelated screening work. S1, S2, and
full-text workers checkpoint every successful batch, record a failed batch, and
continue through the rest of the queue. Only after that queue is exhausted are
failed batches retried, with a 30-second pause before each of two bounded
deferred retry passes. If a batch remains unresolved, the stage exits only after
all other work is saved; a later invocation resumes just the missing contexts.
When a response supplies only part of a batch, valid returned contexts are saved
immediately and only omitted or invalid contexts are placed in the deferred
queue.

The persistent `first_screen_errors.json`, `second_screen_errors.json`, and
`full_text_review_errors.json` audit files identify the exposure, PMID/PMCID,
cancer scopes, all batch context IDs, exact omitted/invalid context IDs when
known, exception type and message, deferred pass, and resolution time. They do
not contain article text, credentials, or gateway URLs.
Second-screen failure packets also bind the exact R2 input digest, Responses API
style, stage-protocol version, and strict-schema digest, so failures from the
retired Chat Completions generation cannot be silently attached to new work.

## Effect-measure conversion

Every OR or HR, including both confidence limits, is converted with the exact
selected cancer or subtype's 50:50 lifetime incidence from
`digestive_cancer_types.csv`:

- `RR = OR / (1 - p0 + p0 * OR)`
- `RR = (1 - (1 - p0) ** HR) / p0`

RR is unchanged. IRR is treated unchanged as RR for pooling. There is no breast
cancer value or generic cancer fallback. The selected disease scope, lifetime
risk, formula, and IRR handling are saved with the analysis result.

## Cost accounting

AI calls are exposure-homogeneous so charges can be attributed exactly. Every
call records its model, input/cached-input/output/reasoning tokens, exposure,
published-rate calculation, and gateway-reported response cost. The gateway
cost is authoritative when present; the published rate is only a fallback.
`cost.txt` reports Luna and Sol calls, tokens, and USD separately for every
catalog exposure, including zero-cost exposures, followed by model and run
totals. NCBI request counts are shown separately at $0.
