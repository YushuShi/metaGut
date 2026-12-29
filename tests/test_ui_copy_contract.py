import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_baujat_download_and_study_verification_labels_are_current():
    template = (ROOT / "templates" / "index.html").read_text()
    script = (ROOT / "static" / "script.js").read_text()
    catalog = json.loads((ROOT / "static" / "i18n-translations.json").read_text())

    assert 'id="download-baujat-png"' in template
    assert 'aria-disabled="true">Download</a>' in template
    assert "Download PNG" not in template
    assert ">VERIFY</th>" in template
    assert "'Quality Score', 'VERIFY', 'Exclusion Flags'" in script
    assert {"Download", "VERIFY"} <= catalog.keys()


def test_about_page_uses_metafemina_presentation_baseline():
    about = (ROOT / "templates" / "about.html").read_text()
    style = (ROOT / "static" / "style.css").read_text()

    assert about.index('class="background-globes"') < about.index('class="about-container"')
    assert about.index("_site_header.html") < about.index('class="about-container"')
    assert "<header" not in about
    assert "max-width: 800px" in about
    assert "background: rgba(255, 255, 255, 0.85)" in about
    assert "background-color: #ffabc0" in about
    assert "border: 1px solid #f48fb1" in about
    assert "color: #880e4f" in about
    assert ".about-toolbar {" in style

    assert "About MetaGut: Digestive System Cancer & Nutrition" in about
    assert "<strong>primary digestive system cancers</strong>" in about
    assert "selected digestive system cancer outcome" in about
    assert "Understanding Meta-Analysis in Digestive System Cancers" in about
    assert "This tool uses automated algorithms to extract data from scientific abstracts." in about
    assert 'When you enter a nutritional exposure (e.g., "Coffee", "Vitamin' in about
    assert "ratios) and confidence intervals." in about
    assert "Interpreting Heterogeneity (I²)" in about
    assert "Exposure Quantification" in about
    assert "JBI Quality Appraisal" in about
    assert "Bug Reporting & Feedback" in about
    assert all(f'id="jbi-{panel}"' in about for panel in ("rct", "cross-sectional", "cohort", "case-control"))
    assert all(label in about for label in ("Clinical Trials (RCTs) (13 items)", "Cross-Sectional (8 items)", "Cohort (11 items)", "Case-Control (10 items)"))
    assert "Was the trial design appropriate" in about
    assert "Were the criteria for inclusion in the sample clearly defined?" in about
    assert "Were the two groups similar and recruited from the same population?" in about
    assert "Were cases and controls matched appropriately?" in about
    assert "Calculated as the percentage of all checklist items rated as" in about
    assert "https://jbi.global/critical-appraisal-tools" in about
    assert "margauxdelporte@gmail.com" in about
    assert "shiyushu2006@gmail.com" in about
    assert "MetaFemina" not in about
    assert "Women's Cancer" not in about
    assert "breast, ovarian, or uterine" not in about

    localized_sources = {
        "This tool uses automated algorithms to extract data from scientific abstracts.",
        "MetaGut uses large language models to facilitate rapid synthesis of evidence regarding food supplements (nutrition) and",
        "primary digestive system cancers",
        '. When you enter a nutritional exposure (e.g., "Coffee", "Vitamin D", "Soy"), the tool:',
        "Searches PubMed",
        "for relevant clinical trials and observational studies linking the exposure to the selected digestive system cancer outcome.",
        "Finds Key Studies",
        "on PubMed using natural language processing to extract effect sizes (odds ratios, hazard ratios) and confidence intervals.",
        "If the article does not specify the method, MetaGut flags any intake inferred from the exposure list. Measurements that remain unresolved are marked unclear.",
        "MetaGut uses the measurement reported for each estimate. A study that reports both intake and blood levels can contribute different estimates to the two categories.",
        "Dietary intake or supplement only",
        "When available, the default reference is the 10-year SEER risk starting at age 60. The sample size calculator estimates how many participants a future study would need.",
        'Calculated as the percentage of all checklist items rated as "Yes"; "No", "Unclear", and "NA" receive no credit.',
    }
    catalog = json.loads((ROOT / "static" / "i18n-translations.json").read_text())
    for source in localized_sources:
        assert set(catalog[source]) == {"zh-CN", "es", "fr"}
        assert all(value.strip() for value in catalog[source].values())


def test_about_route_renders_the_complete_domain_specific_page():
    from app import app

    response = app.test_client().get("/about")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "About MetaGut: Digestive System Cancer & Nutrition" in html
    assert "Interpreting Heterogeneity (I²)" in html
    assert "Bug Reporting & Feedback" in html
