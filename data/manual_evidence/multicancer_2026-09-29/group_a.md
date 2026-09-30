# Primary-source review: PMIDs 29444771, 36889863, 36880051

Reviewed 28 September 2026. Read-only: no repository, screening decision, cache, workbook or pooled result changed. The accompanying JSON contains 76 site rows and nine breast-food subgroup rows, alternative contrasts, denominators, source locations, correction notices and SHA-256 receipts for downloaded primary sources. Rows are candidates for protocol-based selection, **not independent additions to one pool**.

All three papers are prospective observational studies of measured dietary NOVA food intake. They can enrich the dietary UPF exposure; discussion of additives/nutrients does not supply separate measured-exposure estimates. Their directly reported CIs require no reconstruction from trend p values. The full texts and supplements include null site-specific estimates omitted from abstracts.

| PMID | Cohort and eligible participants | Follow-up | Existing coverage reported by root's repository audit |
|---|---|---|---|
| 29444771, Fiolet 2018 | French NutriNet-Santé: 104,980; women82,159, men22,821 | Median5years; 2,228 cancers | Femina breast; Gut colorectal |
| 36889863, Kliemann 2023 | EPIC: 450,111; women318,686, men131,425; nine countries analyzed | Mean14.1years; 47,573 cancers | Gut colon/substitution, liver/substitution, HCC, oesophagealSCC; Femina breast excluded |
| 36880051, Chang 2023 | UK Biobank: 197,426; women107,919, men89,507 | Median9.8years; 15,921 incident cancers | Femina ovary |

Primary articles: [NutriNet-Santé](https://pmc.ncbi.nlm.nih.gov/articles/PMC5811844/), [EPIC](https://pmc.ncbi.nlm.nih.gov/articles/PMC10009757/), [UK Biobank](https://pmc.ncbi.nlm.nih.gov/articles/PMC9985039/).

## Actionable extraction examples

The following are **direct highest-versus-lowest quartile HRs (95% CI)**. EPIC uses fully adjusted Model2, Supplementary Table5; UKB uses fully adjusted main Table2. These are distinct from dose increments and substitution models. Non-significance is not an exclusion reason.

| Supported site / repository | EPIC Q4/Q1; cases | UKB Q4/Q1; cases |
|---|---|---|
| Prostate / MetaVir | 1.01(0.93–1.10);6,926 | 1.05(0.93–1.17);3,621 |
| Kidney, RCC / metaPee | RCC1.36(0.97–1.91);464 | Kidney1.25(0.90–1.72);451; RCC1.43(0.76–2.70);130 |
| Bladder / metaPee | 1.05(0.88–1.25);1,586 | 1.18(0.79–1.77);320 |
| Lung / metaBreath | 0.85(0.76–0.96);3,783 | 1.25(1.00–1.57);935 |
| Thyroid / metaThyroid | 1.21(0.92–1.58);759 | 1.59(0.85–3.00);126 |
| Melanoma / MetaCutis_et_ Capillus | 1.15(0.98–1.35);2,312 | 0.98(0.79–1.21);974 |
| Breast / metaFemina | Premenopausal1.00(0.82–1.22);2,223; postmenopausal1.05(0.95–1.16);7,724 | Overall1.03(0.91–1.16);3,030 |
| Endometrium / metaFemina | 1.03(0.86–1.25);1,932 | 1.06(0.77–1.45);429 |
| Ovary / metaFemina | 0.95(0.75–1.18);1,415 | 1.45(0.98–2.15);291; already represented by continuous estimate |
| Oesophageal adenocarcinoma / metaGut | 1.72(1.01–2.91);223 | 1.09(0.65–1.81);186 |
| Oesophageal SCC / metaGut | 0.84(0.48–1.44);194 | 0.77(0.31–1.87);67 |
| Gastric cardia / metaGut | 0.95(0.61–1.50);239 | 0.80(0.36–1.77);75 |
| Gastric non-cardia / metaGut | 1.40(0.98–2.00);379 | 1.71(0.56–5.20);48 |
| Colon / metaGut: histology hold | 1.07(0.95–1.21);3,993 | 1.15(0.93–1.41);1,091 |
| Rectum / metaGut: histology hold | 0.97(0.83–1.15);2,162 | 0.89(0.67–1.18);579 |
| HCC / metaGut | 0.99(0.63–1.55);215 | 1.31(0.57–3.02);74 |
| Pancreas / metaGut | 0.94(0.76–1.16);1,236 | 1.02(0.73–1.43);386 |

Sources: [EPIC supplement, printed pp10–12/PDF pp11–13](https://ars.els-cdn.com/content/image/1-s2.0-S2542519623000219-mmc1.pdf), [UKB Table2](https://pmc.ncbi.nlm.nih.gov/articles/PMC9985039/#tbl2), [UKB supplement TableS1 for site codes and counts](https://ars.els-cdn.com/content/image/1-s2.0-S2589537023000172-mmc1.pdf). PDF tables were visually checked. The JSON additionally records gallbladder, combinedCRC, overall stomach/liver, smallintestine and intrahepatic bile-duct estimates where reported; these require exact-scope matching. Gallbladder and colon/rectal subtypes in the active repository require adenocarcinoma, which these anatomic labels do not establish. Anal and cervical estimates are retained only as outside-current-scope evidence. Gastric cardia is not automatically GEJ adenocarcinoma; intrahepatic bile-duct or liver labels must not be promoted to histologic cholangiocarcinoma. Restricted gastric phenotypes may be considered only under a compatible stomach-parent policy.

## Existing-row issues and source corrections

**NutriNet (29444771).** Prostate is a missing candidate for MetaVir: per10percentage-point UPF HR0.98(0.83–1.16), Q4/Q1 0.93(0.61–1.40),281cases/22,821men. Existing Femina breast HR1.11(1.02–1.22) is Model1 per10points; its effect-matched denominator is82,159women (739cases+81,420noncases), not104,980. Model4 instead reports continuous1.11(1.01–1.21) and Q4/Q1 1.13(0.89–1.42); do not mix models. Appendix6 supplies nine additional UPF-food subgroups for breast, per10g/day: e.g. sugaryproducts1.02(1.01–1.03), processedmeat0.98(0.94–1.02). Retain the UPF qualifier and composite definitions. [Main Table2 and supplement](https://www.bmj.com/content/360/bmj.k322).

Existing Gut CRC1.23(1.08–1.40) is indeed printed as Model4 Q4/Q1. However, the prose describes no significant colorectal association, and this value duplicates the overall-cancer Q4 result. **Flag for source clarification; this review has not verified a typo.** Quartile-trend P and Q4/Q1 test different hypotheses, so their disagreement does not mathematically invalidate the CI. The separately reported Model4 per10point HR1.16(0.95–1.42) and Model1 Q4/Q1 1.49(0.92–2.43) are alternative estimands/models, not silent replacements. [Table2](https://pmc.ncbi.nlm.nih.gov/articles/PMC5811844/).

A **16July2026 correction** changes *minimally/unprocessed-food*, not UPF, breast Model1 per10point HR to0.92(0.85–0.99). It does not resolve the CRC discrepancy. [Publisher correction, PMID42463237](https://www.bmj.com/content/394/bmj-2026-100298).

**EPIC (36889863).** Femina's recorded reason that only processed-food breast associations are available is contradicted by NOVA4 estimates in Table3 and Supplementary Table5. Restore to full-text assessment, including overlap review; absence of a statistically significant association does not make it ineligible.

Gut's reciprocal0.93 and reciprocal0.73 entries are **reverse substitution estimates** from Table4: replacing10%UPF with minimallyprocessed food for **colon** and **HCC**, respectively. They are not ordinary direct UPF dose effects or high-versus-low contrasts. Colon is not combinedCRC; the parent liver substitution and directHCC row also share the same underlying215HCCcases. These estimand/site/duplication issues need correction before enrichment. Existing direct Table3 SCC0.90(0.72–1.11) and HCC1.14(0.97–1.34) are printed, but the main table caption does not explicitly state the continuous increment. Do not assume10percentagepoints; explicit Q4/Q1 estimates above avoid that unresolved harmonization detail. [EPIC Tables3–4](https://pmc.ncbi.nlm.nih.gov/articles/PMC10009757/).

The **8May2023 published correction** changes Table3 NOVA4 Model2 oesophagealadenocarcinoma to **1.20(1.03–1.41)**. The downloaded PMC XML and institutional PDF still show the superseded0.79(0.64–0.96), so apply the correction explicitly. [Correction, PMID37164511](https://pmc.ncbi.nlm.nih.gov/articles/PMC10186176/).

**UKB (36880051).** Existing Femina ovary1.19(1.08–1.30),N107,919 matches per10percentage-point incidence and is already covered. Other supported sites can be assessed. Use women-only breast Table2 count3,030, not supplementary all-sex count3,053; sex-specific cohort denominators are107,919women and89,507men. Incidence censoring differs by nation and predates the January2021 mortality cutoff. Table3 cancer mortality is a separate endpoint from incidence and from postdiagnosis survival; use only in an explicitly compatible scope. [Main article, Methods and Tables1–3](https://pmc.ncbi.nlm.nih.gov/articles/PMC9985039/).

## Selection and overlap holds

- EPIC's later [2024 breast analysis](https://pmc.ncbi.nlm.nih.gov/articles/PMC11468235/) uses the same318,686women with14,933cases; the [2025 CRC analysis](https://doi.org/10.1002/ijc.35361) reports6,155cases, matching this paper's3,993colon+2,162rectal. Select one compatible record per cohort/site/estimand under existing policy.
- Cohort, parent/subtype, sex/menopause stratum, model and contrast alternatives must be identified before adding rows. NutriNet pre/postmenopause risk sets overlap over time; do not sum their denominators. Exact EPIC and UKB menopausal-stratum denominators need confirmation; do not substitute total cohortN.
- MetaUro may inherit eligible MetaVir/metaPee source rows, without counting them as another cohort. These papers add no malignant outcomes to current metaHeart or metaNeuro. Head/neck and oral/pharyngeal composites are outside current metaBreath/metaGut scopes; anal cancer is outside Gut and cervical cancer outside Femina's current uterine-corpus scope. Do not infer BCC/SCC results from melanoma or excluded nonmelanoma cancers.

The three source cohorts are different, but any other publications from the same cohort still require the existing within-cohort selection policy. This packet recommends extraction/review actions only; it does not authorize automatic inclusion or substitute significance for eligibility.
