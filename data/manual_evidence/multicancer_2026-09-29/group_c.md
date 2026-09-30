# Primary-source cancer review: group C

Read-only assessment dated September 28, 2026. Structured estimates, counts, exact contrasts, and gates are in the companion JSON. Current-repository coverage belongs to the root review; these are source candidates, not automatic additions.

## PMID 23011480 — De Stefani, 2012

**Processed meat consumption and risk of cancer: a multisite case-control study in Uruguay.** The Montevideo hospital study (1996–2004) contains 3,528 cases/2,532 controls and sex-specific processed-meat ORs for gastrointestinal, lung, breast, prostate, bladder, and renal-cell cancers. Table 3 compares ≥28.3 with ≤11.4 g/day. Kidney is explicitly RCC-only. Full text and PDF were retrieved; Tables 3–4 were visually checked. [Primary article](https://pmc.ncbi.nlm.nih.gov/articles/PMC3493769/)

Candidate destinations: metaGut (gastrointestinal sites), metaBreath (lung/larynx), metaFemina (breast, held), MetaVir (prostate), and metaPee (RCC/bladder), with urinary results carried into derivative metaUro. Oral/pharynx combined and upper aerodigestive aggregates do not map to these active scopes. **Deduplicate against PMID 19640186**: the two reports share recruitment years, hospitals, and questionnaire, so independence is unsupported. Breast OR 1.79 (1.83–2.40) is invalid as printed; hold it. Kidney total 144 conflicts with 77+37=114; larynx counts also disagree across tables.

Root's existing metaPee OR **0.51 (0.24–1.10)** is Table 4 **bacon in women**, not total processed meat in men. The component contrast/unit is unresolved. Recommend holding that row; the two total-processed-meat RCC estimates are Table 3's 1.21 (0.65–2.25) and 2.15 (0.90–5.13). [Publisher PDF, Tables 3–4](https://www.nature.com/articles/bjc2012433.pdf)

## PMID 31029049 — Accardi, 2019

**Dietary inflammatory index and cancer risk in the elderly: A pooled-analysis of Italian case-control studies.** Original Italian case-control data (1991–2014), 16 cancer sites, 13,563 hospital controls; DII uses 31 dietary parameters. It examines age strata, not an established elderly-only sample. Candidate scopes are metaGut (esophagus, stomach, colon, rectum, liver, pancreas), metaFemina (breast/endometrium/ovary), metaBreath (larynx), MetaVir (prostate), and metaPee (kidney/bladder), with derivative urinary coverage in metaUro. Liver belongs to metaGut only if a supported estimate and exact histology can be extracted. There is no lung result; oral cavity/pharynx are unsupported, and nasopharynx must not be equated with nasal cancer. [PubMed](https://pubmed.ncbi.nlm.nih.gov/31029049/)

**Hold quantitative inclusion.** Primary ORs/CIs, contrast units, age cutoffs, site-control denominators, and complete adjustment were not accessible. Publisher partial text was available; the Milan PDF is restricted and Palermo retrieval failed. [Publisher](https://www.sciencedirect.com/science/article/abs/pii/S0899900718311699), [Palermo record](https://iris.unipa.it/handle/10447/359320)

DII direction must be explicit before mapping to “Anti-inflammatory diet.” Deduplicate prior network reports; the earlier pancreatic DII study also has 326 cases in a nested recruitment period, strongly suggesting overlap. [Earlier primary study](https://pmc.ncbi.nlm.nih.gov/articles/PMC4470878/)

## PMID 29463332 — Hodge, 2018

**Consumption of sugar-sweetened and artificially sweetened soft drinks and risk of obesity-related cancers.** MCCS prospective incidence analysis: 35,593 participants, 3,283 cases, follow-up through June 2013. Full text/PDF and Table 4 were verified. Seven outcomes have separate SSB and ASB HRs: aggressive prostate, ovary, kidney, colorectal, postmenopausal breast, endometrium, and gastric cardia. [Primary article, Table 4](https://www.cambridge.org/core/journals/public-health-nutrition/article/consumption-of-sugarsweetened-and-artificially-sweetened-soft-drinks-and-risk-of-obesityrelated-cancers/14DB5E8634853560209984B07CED68B1)

**SSB candidates map to metaGut (colorectal/gastric cardia), metaFemina (postmenopausal breast/ovary/endometrium), MetaVir (aggressive prostate), and metaPee (kidney). Aggressive prostate explicitly also maps to derivative metaUro, alongside eligible kidney results.** The JSON records all 14 highest-category HRs/CIs (≥1/day versus <1/month). Preserve outcome restrictions; kidney histology is not established as RCC-only. ASB cannot be relabeled SSB. Liver, gallbladder, esophageal adenocarcinoma, and pancreas have counts but no separate HRs. Neither composite cancer HR belongs in a site-specific pool. Avoid counting MCCS baseline and its wave-2 subset independently. The breast HR 1.21 is a middle category; highest-category HR is 1.11 (0.85–1.45).

All three papers concern cancer occurrence, not cancer mortality or prognosis. No direct additions apply to current metaHeart or metaNeuro outcomes, and metaMeta is downstream only. No repositories, pools, or saved artifacts were changed.

Additional overlap checks requested by root: existing DII records [PMID 27262447](https://pubmed.ncbi.nlm.nih.gov/27262447/) (ovary, 1,031 cases, 1992–1999), [PMID 26507451](https://www.cambridge.org/core/journals/british-journal-of-nutrition/article/dietary-inflammatory-index-and-endometrial-cancer-risk-in-an-italian-casecontrol-study/5DAD813FF82213BFA8882554473D2BA4) (endometrium, 454 cases, 1992–2006), and [PMID 27636679](https://pmc.ncbi.nlm.nih.gov/articles/PMC5154551/) (stomach, 230 cases, 1997–2007) match the 2019 site case counts and nested Italian recruitment periods. Treat these as likely overlapping reports pending full-text linkage; absence of PMID 31029049 is not new independent evidence.
