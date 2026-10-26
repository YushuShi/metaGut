# Latest-cohort summaries for completed IBD policy results

The existing summary selector and extracted-evidence setting apply to IBD,
Crohn’s disease and ulcerative colitis. The optional mode uses the same native
pooling eligibility and shared cohort selector as the other disease scopes.
Numbered cohorts remain distinct; unknown cohort names/dates remain included.

Default results and the original completed-policy manifest are immutable. New
summaries live under each active policy mode’s `Plot/cohort_latest` directory.
`cohort_latest_release.json` binds the original policy manifest, its exact saved
cache inventory, cohort registry, per-record metadata, cohort-selection code,
summary manifest and generated files. Downloads use this additive seal rather
than modifying the original policy inventory. Stale or damaged latest files
never fall back to default plots or to an older policy view.

After the cohort metadata writer explicitly freezes its outputs, run from the
repository root:

```sh
python -m scripts.build_ibd_latest_cohort --all-active --require-existing-numerics --languages en --report /path/to/summary_build_receipt.json
```

`--all-active` also refreshes the four existing cancer/nonmalignant latest views
because their manifests bind the global registry/record-metadata hashes. The
scientific cells in those existing workbooks must remain identical. Generation
uses local staging trees. Previous latest artifacts are backed up before new
files are promoted atomically, with manifests and the IBD seal written last.
Obsolete files are removed only from the derived latest directory. Original
caches, policy/default plots, policy manifest and pointer are never rewritten.

Use `--plan-only` to inspect the active roots without generating anything. Omit
`--all-active` to build only the two IBD modes when no global metadata refresh is
needed. No model, retrieval, extraction or source-screening calls are made.

Available single-study estimates remain in the workbooks. A standalone estimate
is not statistical pooling. When no exposure has two eligible estimates, the UI
explicitly reports that pooled forest/heterogeneity plots are unavailable;
workbooks and manifests retain the subexposure mode and latest-cohort labels.

Publication requires the completed IBD policy routing/configuration and its
immutable active policy generation from the IBD campaign, in addition to this
additive producing code and all generated latest artifacts. The small app
adapter is inert on older app versions without completed-IBD routing; it cannot
provide that separate campaign baseline by itself. Do not stage unrelated
campaign source packets, credentials or work-in-progress files wholesale.
