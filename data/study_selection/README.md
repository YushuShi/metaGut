# Initial-screen release indexes

These deterministic gzip JSON files supply the initial-screen counts used by the
Study selection page when the large local screening ledgers are absent from a
clean checkout. The application validates their compressed SHA-256 checksums,
source checksums, schema and row counts before using them.

The allowlist contains only `pmid`, `context_id`, `decision`, `disease`, `cancer`,
`exposure`, `outcome`, and `endpoint`, when present in the source. These are public
publication identifiers, scientific context labels and PASS/FAIL classifications.
Article prose, authors, participant information, prompts, model responses and
credentials are excluded. Detailed eligibility decisions and pooled estimates
continue to come from the existing tracked release evidence.

| Artifact | Source rows | Source SHA-256 | Compressed SHA-256 |
| --- | ---: | --- | --- |
| cancer_initial_screen.json.gz | 264044 | 69fe25e7fe62e5e50e2bf71ad693f5c90e27007963a9815436930e38ad57b126 | 24bf9f06dc516214e04b7296ae40ba9c71ce5fe3d705f1655242519f9b096a20 |
| nonmalignant_initial_screen.json.gz | 53415 | 5306b3dc8064d7abd7570be5bb821edce9990fc9ca3415467f102960acaf38ff | dbc18cbd1339f7eb168f0b116ea8465ad88315d5eecb8c16bba3b06d7df760ce |

Rebuild with `python scripts/build_study_selection_indexes.py --write` from the
full local source ledgers. Gzip timestamps are fixed at zero. Run the study
selection tests, including full-ledger versus release-index parity, after a
refresh. Source files and provenance are declared inside each artifact; the
producing code and both artifacts belong in the same release commit.
