# MetaGut

**Meta-Analysis Tool for Digestive System Cancers & Nutrition**

MetaGut synthesizes evidence about nutritional exposures and primary digestive system cancers. The digestive-cancer evidence library starts without saved article-level results or generated plots.

## Key Features

- **Automated Evidence Synthesis**: Automatically searches PubMed for relevant studies based on a specific nutritional exposure (e.g., Coffee, Vitamin D, Fat intake).
- **Hierarchical Scope**: Expand a digestive cancer category and select either the general category or an indented histology/subtype loaded from `digestive_cancer_types.csv`.
- **Lifetime-Incidence Inputs**: Sample-size calculations use the selected row's explicit `50:50 lifetime risk (%)`; general categories use their own parent rows rather than a derived sum.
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
    `http://localhost:5000`
3.  Select a digestive cancer site, enter a nutritional exposure (e.g., "Coffee"), and click **Analyze Evidence**.
4.  View the generated Forest Plot, Funnel Plot, and detailed table of extracted studies.

## Technology Stack

- **Backend**: Python, Flask, Pandas, Statsmodels, Biopython (Entrez)
- **Frontend**: HTML, CSS, JavaScript
- **Visualization**: Matplotlib
