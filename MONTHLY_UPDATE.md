# Monthly evidence update

The `Monthly evidence update` GitHub Actions workflow runs on the 28th day of
each month and screens PubMed records published during the previous calendar
month. It uses `gpt-5.6-luna` for the sensitive title/abstract/MeSH screen,
`gpt-5.6-sol` for detailed eligibility and abstract extraction, and
`gpt-5.6-luna` for eligible PMCID full-text fallbacks. It preserves candidate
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

## Required GitHub Secrets

Add these under **Repository Settings → Secrets and variables → Actions**:

- `NCBI_API_KEY`
- `NCBI_EMAIL`
- `CORNELL_API_KEY`
- `CORNELL_API_BASE_URL`
- `SMTP_HOST`
- `SMTP_PORT`
- `SMTP_USERNAME`
- `SMTP_PASSWORD`
- `SMTP_FROM`
- `SMTP_USE_SSL` (`true` or `false`)
- `SMTP_USE_TLS` (`true` or `false`)

Do not commit `mykey.env`, an NCBI key, a Cornell key, or an SMTP password. The
workflow treats a missing or rejected NCBI key as a failure instead of silently
using the public endpoint.

Failure alerts are sent to `margauxdelporte@gmail.com` and
`shiyushu2006@gmail.com`. The message includes the GitHub Actions run link and
the end of the diagnostic log.

## Scheduling requirement

GitHub runs scheduled workflows only when the workflow file exists on the
repository's default branch. The repository default is currently `main`, while
the evidence updates target `YSClose2Submission`. Therefore this workflow file
must also be merged or copied to `main`; it deliberately checks out, commits,
and pushes the resulting evidence changes to `YSClose2Submission`.

Use **Actions → Monthly evidence update → Run workflow** for a manual test after
the secrets are configured. The workflow has write permission for repository
contents; branch protection must allow `github-actions[bot]` to push to
`YSClose2Submission`.
