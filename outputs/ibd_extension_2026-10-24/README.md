# IBD preservation audit

This tracked audit seals existing published results and durable release evidence before the isolated `ibd_extension_2026-10-24` campaign.

`preservation_baseline.json` is produced by `python scripts/run_ibd_extension.py --stage snapshot`; repeat invocations verify its hashes and never replace it. New campaign artifacts and scratch files are excluded. See `docs/IBD_EXTENSION.md` for the workflow.
