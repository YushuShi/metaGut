# Completed IBD cohort metadata generation

This additive metadata generation covers the active completed source-skip policy
view for inflammatory bowel disease, Crohn's disease, and ulcerative colitis.
It adds 120 publication entries and 302 stable record entries without changing
any previous 1,182 publication or 5,882 record values, helper code, or source cache.
The per-record overlay covers all 2,504 row occurrences in both hierarchy modes,
all/core views, and exclude-meta variants with explicit source row references.

The native latest-off engine was evaluated for 1,072 combined/dietary queries.
Its 40 successful results were single-row estimates from three publications;
there were zero contexts with two or more retained estimates. Consequently no
Luna calls were made or permitted. Additional model cost is $0. Names were reused
only where already saved: 16 records from 10 publications. Unnamed nonpooled
records use not_screened_not_pooled, which does not assert that a model found no
reported name. Explicit NHS and NHSII remain separate. Exact record maps take
precedence over publication-level name unions; empty row maps remain unknown.

Original PubMed JournalIssue/PubDate XML supplied publication dates and genuine
precision for all 120 publications. Saved padded candidate dates are retained
separately. Source XML, request receipts, producing scripts, record mappings,
native witnesses, source hashes, and compressed original metadata snapshots are
included here. Initial audit proposals describe the prepublication state; the
final record metadata and publication verification identify the current overlay.

manifest.json identifies the current registry/sidecar hashes and explicitly links
to the unchanged historical screening snapshot in the parent audit directory.
The historical shared financial ledger, cross-repository archive and raw model
responses were not overwritten. Their old metadata bindings identify that earlier
screening generation and are not current-overlay hashes.

To audit or reproduce, set COHORT_WORKSPACE_ROOT to the directory containing the
metaGut repository. Run ibd_initial_cohort_audit.py for a read-only native audit.
Run ibd_publish_record_metadata.py to regenerate the overlay from saved names and
cached original-date XML; this performs no model calls. Original baseline JSON is
restored from baselines/*.gz when necessary, and prior entries are checked for
exact semantic preservation. Use a new dated work directory for later releases.
The --fetch-dates --dates-only option retrieves public PubMed dates without models.
