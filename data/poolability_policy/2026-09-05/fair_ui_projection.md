# Eligible Fair studies in saved UI tables

Applied 2026-09-05 without gateway calls.

| Source | Eligible Fair contexts | Articles | Table rows across cache variants | Updated caches | New Fair-only caches |
| --- | ---: | ---: | ---: | ---: | ---: |
| ChatGPT | 2,132 | 1,115 | 4,264 | 894 | 337 |
| Claude + Gemini | 703 | 382 | 1,406 | 400 | 98 |

The ChatGPT total contains 2,068 ELIGIBLE_NOT_POOLABLE and 64 UNRESOLVED_R3 contexts; the Claude + Gemini total contains 689 and 14 respectively. Unresolved R3 rows explicitly retain their unresolved status and review marker. They are visible only for review. Clinical exclusions and MR rows are not projected.

Fair rows have a display-only marker, disabled pooling checkboxes and unchanged scientific status. Missing estimates/interval limits remain null and render as NA. Existing reported or estimated cases retain their UI meaning. The pooling function rejects Fair rows even if submitted directly or without the display flag. Select All, case-edit handlers and exported selection status respect disabled checkboxes. Switching to a Fair-only scope clears the prior pooled headline and plots.

Existing pooled headline, plot and availability payloads are unchanged. No plots needed rerendering because pooling inputs did not change. The effective-cache builder and future monthly publication paths apply the same projection. Original effective screening sources and model artifacts remain unchanged.

Audit files: `chatgpt_fair_ui_projection.json`, `claude_gemini_fair_ui_projection.json` and the corresponding `_validation.json` files. The helper is `scripts/project_fair_ui.py`.

Validation: 100 tests passed, covering Fair-only public API responses, unchanged pooling with Fair rows in the returned table, missing values, preserved eligibility and exclusions, digestive scope, localization, exports and screening policy. JavaScript syntax and git diff whitespace checks passed.
