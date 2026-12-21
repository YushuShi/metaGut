# MetaGut

The **Minimum cases** control defaults to **0** (no case-count cutoff). A positive
cutoff uses reported cases, or a labelled estimate of `round(N × selected baseline
risk)` when cases are unreported. Estimates update with the applicable sex,
race/ethnicity, starting-age and observation-period settings. Missing N or an
unavailable baseline leaves the estimate unknown; a cutoff of 0 still passes the
case-count filter. Other study eligibility rules continue to apply. Visitor
estimates do not overwrite reported counts or saved evidence caches.

An eligible ratio estimate can contribute to the pooled effect when a usable
confidence interval is reported, even if the study sample size is unknown.
If only a ratio and exact coefficient p-value are available, pooling still
requires the study sample size. The sample size calculator separately estimates
the participants needed for a future study.

**Meta-Analysis Tool for Digestive System Cancers & Nutrition**

MetaGut synthesizes evidence about nutritional exposures and primary digestive system cancers. The digestive-cancer evidence library starts without saved article-level results or generated plots.

## Key Features

- **Automated Evidence Synthesis**: Automatically searches PubMed for relevant studies based on a specific nutritional exposure (e.g., Coffee, Vitamin D, Fat intake).
- **Hierarchical Scope**: Expand a digestive cancer category and select either the general category or an indented histology/subtype loaded from `digestive_cancer_types.csv`.
- **Reference Risk Inputs**: Interactive calculations use the population and observation interval selected in Settings; unavailable disease baselines remain unavailable.
- **Clean Evidence Store**: Starts without saved analysis records, article-screening records, or generated plots.
- **Data Extraction**:  Parses abstracts to extract sample sizes, effect sizes, confidence intervals, and study metadata (Year, Journal, Design).
- **Statistical Analysis**: Performs a **Random-Effects Meta-Analysis** to calculate a pooled effect size.
- **Visualization**:
  - **Forest Plots**: Visual representation of individual study results and the overall pooled effect.
  - **Funnel Plots**: Assessment of potential publication bias.
- **Interactive Web Interface**: User-friendly Flask application for easy searching and filtering.

## Cross-exposure summary

The header's **Summary** link opens `/summary`, between the language selector
and About. Select a digestive cancer parent site or subtype to view protective
and harmful forest plots across exposure categories, dietary-intake-only
versions, and heterogeneity diagnostics. Downloadable MetaFemina-style
workbooks and the PDF figures are stored in `Plot/` and can be rebuilt with:

```bash
python scripts/build_summary_plots.py
```

The monthly evidence workflow rebuilds these artifacts whenever saved
meta-analyses change.

## Installation

1.  **Clone the repository** (or download the source code).
2.  **Install dependencies**:
    ```bash
    pip install -r requirements.txt
    ```
3.  **Set up Environment Variables**:
    - Create a file named `mykey.env` in the root directory.
    - Add your PubMed API email (optional but recommended for higher rate limits):
      ```
      PUBMED_EMAIL=your_email@example.com
      ```
    - Configure an SMTP account so matching crowdsourced submissions and repeated
      exclusion flags can email the developer review list without changing results:
      ```
      SMTP_HOST=smtp.gmail.com
      SMTP_PORT=587
      SMTP_USE_TLS=true
      SMTP_USE_SSL=false
      SMTP_USERNAME=your_sender@gmail.com
      SMTP_PASSWORD=your_app_password
      SMTP_FROM=your_sender@gmail.com
      ```
      For Gmail, use an app password rather than the account's normal password.

## Usage

1.  Start the application:
    ```bash
    python app.py
    ```
2.  Open your web browser and navigate to:
    `http://127.0.0.1:5003`
3.  Select a digestive cancer site, enter a nutritional exposure (e.g., "Coffee"), and click **Analyze Evidence**.
4.  View the generated Forest Plot, Funnel Plot, and detailed table of extracted studies.

Each meta-analysis repository uses a distinct default local port so multiple apps
can run together. Use the address printed at startup. Setting `PORT` overrides
this default; choose an unused port.

## Technology Stack

- **Backend**: Python, Flask, Pandas, Statsmodels, Biopython (Entrez)
- **Frontend**: HTML, CSS, JavaScript
- **Visualization**: Matplotlib


The 2026-09-05 quantitative completion policy is recorded in
`data/poolability_policy/2026-09-05/screening_criteria.txt`. It applies to new
ChatGPT and Claude/Gemini extraction and to versioned effective saved results.
`data/poolability_policy/2026-09-05/application_summary.json` records the effective
counts and source lineage. Original model packets remain the historical audit.

The UI reads the saved combined view in `combined/provisional_ui/`, including
both subexposure modes and their summary figures. While human review is pending,
it uses ChatGPT when both pipelines have complete quantitative values, or the
eligible complete pipeline when only one does, with the higher saved JBI rating.
The article review CSV is in `combined/human_review/`; finalized human decisions
remain authoritative.

The two large combined result JSON files use Git LFS. After cloning, run
`git lfs install` and `git lfs pull` to obtain their full contents. Published UI
caches and plots are also versioned, so browsing saved results does not require
rerunning model screening.

Web hosts that receive Git LFS pointers restore these two exact JSON files from
the versioned gzip copies in `data/web_deployment/` before starting Gunicorn.
`python scripts/web_lfs.py hydrate` checks each pointer's SHA-256 and byte count,
then verifies the compressed and restored bytes before atomic replacement.
The existing saved-view integrity gate remains mandatory. Monthly publication
refreshes and verifies these bundles in the same commit as updated results.
For a manual saved-result release, run `python scripts/web_lfs.py package` after
hydrating the intended JSON files and include its manifest and both bundles.
