# Monthly evidence update

The monthly workflow runs on the 28th and searches PubMed from the last
completed publication cutoff, resuming any unfinished interval first.

R1 screens titles, abstracts and MeSH terms with `gpt-6-luna` at `xhigh`.
For records that pass R1, `gpt-6.1-sol` and `claude-opus-5-5` independently
assess eligibility and extract estimates at `xhigh`. When a track requires
full text and a usable source is available, its R3 reviewer is `gpt-6-luna`
at `xhigh` for the Sol track or `gemini-3.8-flash` at `high` for the Opus
track. These settings also apply to extraction from the full text.

It preserves candidate
and exclusion audit records, updates only Moderate-or-Good/poolable conventional studies,
excludes Mendelian-randomization and other genetic-focus evidence, and
regenerates the affected workbook and paper plots. The complete criteria are in
[`SCREENING_PROTOCOL.md`](SCREENING_PROTOCOL.md).

The Sol round uses the Responses API with `store=false` and a strict JSON Schema
Structured Outputs contract. Its stage protocol, API style, and schema digest
are independent R2 lineage fields, so older Chat Completions progress cannot be
resumed as current work. A forced R2 migration archives and hash-verifies the
old R2 files while preserving the completed Luna R1 packet byte-for-byte.
`--stage prepare-second-screen` performs that archival check offline; it neither
loads credentials nor permits an NCBI or model request.

Each run writes a permanent dated directory under `data/monthly_reports/`.
That directory contains `summary.txt`, every unsaved candidate PMID in
`newCandidatePMIDs.txt`, every first-/second-/full-text exclusion with its
one-sentence reason in `newStudyExclusions.txt`, the final new-study report, and
`cost.txt`. Machine-readable screening packets are
retained under the matching date range in `data/monthly_updates/`.

For a bounded manual run, repeat `--exposure` with canonical names from
`static/exposures.json`, for example `--exposure Tomato --exposure "Pepper
(Capsicum)" --exposure "Ketogenic diet"`. Exposure matching is
case-insensitive; an unknown name fails before any NCBI request is made.

## Running the scheduled workflow

GitHub Actions checks out the default branch and uses `NCBI_EMAIL`,
`CORNELL_API_KEY` and either `CORNELL_API_BASE_URL` or `API_BASE_URI`.
A valid `NCBI_API_KEY` increases retrieval throughput. If NCBI rejects the
key, discovery can continue at the public rate.

Under **Actions → Monthly evidence update**, choose **preflight** to check
configuration and model availability. A completed **update** publishes the
validated results, reports and successful search cutoff together on `main`.
