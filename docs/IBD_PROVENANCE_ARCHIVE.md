# IBD provenance archive

The completed IBD campaign's canonical screening decisions, original packets,
source/policy receipts, cost ledgers, recovery evidence, review records and
preservation baseline are retained byte for byte in
`data/cohort_registry_audit/ibd_extension_2026-10-24/provenance/`.
The manifest maps every original repository-relative filename to its original
SHA-256 and byte count. Identical files share one deterministic gzip stream;
streams are stored in independently checksummed parts no larger than 50 MiB.
Canonical files already present locally are retained unchanged.

The original `reconciliation/combined_final_screening.json` is the sealed
1,423,487,287-byte source packet, SHA-256
`029361a87a8f2c36a76b244a458d139dededd09de246a0e2496e453a061154e2`.
The separately sealed primary and comparison packets remain separate archive
entries even where the reconciliation also carries their scientific records.
No byte-exact inverse reconstruction of those independent packets is assumed.

Verify the archived streams without restoring native files:

```sh
python scripts/ibd_provenance_archive.py verify
```

Restore a specific original packet explicitly:

```sh
python scripts/ibd_provenance_archive.py hydrate --path data/monthly_updates/ibd_extension_2026-10-24/reconciliation/combined_final_screening.json
```

To rerun the original source-bound policy/publisher validation, restore the
complete provenance tree explicitly (about 3.3 GB of original logical files):

```sh
python scripts/ibd_provenance_archive.py hydrate --all
python scripts/verify_ibd_source_skip_publication.py --old-root combined/ibd_extension_2026-10-24 --new-root combined/ibd_extension_2026-10-24/policy_views/source_skips_2026-10-25
```

Hydration verifies every source and refuses to overwrite differing local files.
It preserves existing review compatibility links and writes their exact targets.
Application startup and normal result viewing never expand the archive. The
served default caches, summary workbooks/plots, active policy pointer, and sealed
policy manifest remain ordinary release artifacts outside this archive.

The single named `tmp/ibd_streaming_r1_2026-10-24.log` is also archived because
it is the original source for native transport failures with unknown billing.
It was checked for credential material before inclusion. Other runtime logs and
other `tmp/` paths are not archive candidates.

The excluded-local-files inventory identifies raw retrieval bodies, temporary
locks, editor/system files and credential-operation material. They are not
scientific output substitutions. Original title/abstract inputs, scientific
screening output packets, source identity/availability receipts and financial
lineage remain archived. No models, retrieval services, LFS or uploads are used
by archive packing, verification or hydration.
