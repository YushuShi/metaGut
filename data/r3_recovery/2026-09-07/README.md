# metaGut R3 recovery, 2026-09-07

The authoritative current tracks are the two effective result packets in
`data/poolability_policy/2026-09-05/`. The original R2/R3 packets and prior error
ledgers are preserved. New accepted reviews are overlaid from this directory by
`scripts/build_poolability_effective_results.py` with source-digest checks.

- ChatGPT used the explicitly approved Cornell `gpt-5.6-luna` endpoint: 38 model
  responses, 35 accepted contexts, three still-invalid responses, one embargo.
- Gemini used `gemini-3.7-flash`: 27 responses including a bounded correction
  pass; all 19 contexts with verified usable text received completed reviews.
  There are 24 source deferrals across 14 PMIDs. JATS and canonical PMC HTML
  retrieval were checked; PDF-only sources were not sent to Gemini. Deferrals
  include retrieval/identity/completeness failures and are not scientific exclusions.
- Complete FAIR contexts no longer require another review solely to become
  poolable. They remain FAIR, visible, and unpooled.
- A completed review that explicitly reports missing quantitative data remains
  eligible but not poolable; no values are fabricated to force inclusion.
- Every source-returned response has a hash, model identity, usage, and available
  gateway cost receipt. Original responses are preserved after deterministic
  revalidation. Total gateway-reported cost is $0.66471130.
- No full text was sent to Astra. Its separate inputs contain title/abstract only.

`remaining_reviews.csv` lists the 28 remaining source/validation contexts.
`final_report.json` gives current counts and receipt validation.
`chatgpt/attempts.json` and `claude_gemini/attempts.json` preserve all attempt history;
when a context has multiple attempts, its last attempt is authoritative.

The current comparison, relative to the repo root, is `combined/current_discrepancies.json`
and `combined/metaGut_ChatGPT_ClaudeGemini_discrepancies_2026-09-07.csv`.
The authoritative comparison audit is `outputs/track_comparison_2026-09-07`.
The directory suffixed `_before_recovery_finished` is an obsolete intermediate
comparison retained for audit; it is not the current discrepancy list.

Reproducible commands (run from the metaGut root):

```
python scripts/retry_unresolved_r3.py --track chatgpt
python scripts/retry_unresolved_r3.py --track claude_gemini
python scripts/retry_unresolved_r3.py --track claude_gemini --repair-invalid
python scripts/retry_unresolved_r3.py --track chatgpt --revalidate-saved
python scripts/retry_unresolved_r3.py --track claude_gemini --revalidate-saved
python scripts/build_poolability_effective_results.py
python scripts/reconcile_screening_tracks.py --materialize
python scripts/prepare_astra_abstract_packets.py
```

The retry commands checkpoint their attempts and do not automatically repeat a
completed bounded pass. Source verification repairs may finish a context that
never reached the model. Reconciliation rebuilds combined data from the two
immutable effective tracks; reapply saved Astra decisions afterward when present.
