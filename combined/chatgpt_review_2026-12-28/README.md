# December 28 review of 47 articles

The 45 shortlisted articles and the two reopened exclusions (PMIDs 2570969 and 9247480) cover 56 exposure and outcome comparisons. The list includes 38 cancer, 17 nonmalignant and one IBD comparison. The December 3 workbook and all historical decisions remain unchanged. PMIDs 23864539, 32285447 and 34271937 were outside the approved scope.

## Decision order

The latest saved Astra 6.3 Ultra findings take priority, including over earlier exclusions. ChatGPT fills gaps provisionally where Astra left a choice open. The review remains provisional. Astra flagged 29 comparisons for human review and 27 for source verification. An outstanding question may concern a secondary field. A separate scientific hold always blocks pooling, including under the optional Fair quality setting.

- `choices.json` contains the scoped inputs, source identifiers and adjudication findings. The ChatGPT fields describe the earlier record.
- `application.json` records the website disposition for every comparison. The ten eligible comparisons represent nine papers. One additional comparison is eligible within each sex only. The website shows 41 more comparisons without default pooling. Four comparisons from three papers await incidence eligibility and have no study row.
- `scripts/astra_review_priority.py` records how specific findings affect estimates and holds. `scripts/chatgpt_review.py` checks the review ID and context pairs against a fixed digest, preserves matching December 21 records and verifies every projection.

## Decisions that still need confirmation

- PMID 2570969 reports separate male and female estimates with 90% intervals. Incidence versus mortality remains unclear. Both rows stay out of pooling and their 95% fields remain empty.
- PMID 9247480 reports a standardized incidence ratio against a general population. A direct alcohol intake comparison remains unverified.
- PMID 8640692 has two sex-specific estimates with unverified reference comparability. Neither supplies a general-population estimate.
- PMID 22429001 uses the first equally adjusted all-case model extension in reported order, model 3 plus total fat. The other all-case models remain available as alternatives.
- PMID 18579337 uses the Astra-preferred female alcohol dose contrast provisionally. The reference category still needs checking.
- PMIDs 15688396 and 34771444 retain the provisional miso soup and Dietary Score estimates, respectively. The tofu and Mediterranean Diet Score alternatives remain in the evidence. Each population contributes once per analysis.

## Analysis rules

The site chooses the most recent eligible publication for each identifiable cohort. Where dates overlap it uses date precision, online dates and stable identifiers to break ties. Unidentified cohorts remain eligible. The EPIC vitamin D pair has overlapping October 2014 publication dates. The date reported to the day for PMID 24615266 takes precedence over the month for PMID 24644045 in two liver outcomes. The precise publication order remains uncertain.

The site-wide Wald rule also affects prior results outside this review. In the regenerated study caches, PMIDs 11837720, 19298334, 26398842, 3474437, 6685527 and 7922998 lose eligibility for previously inferred limits without verified two-sided Wald provenance. Their source adjudications are unchanged.

## Reproduction and verification

Starting from the December 21 release with the current code and scoped inputs, run `scripts/chatgpt_review.py` for each of `web`, `canonical`, `nonmalignant` and `ibd`, then `seal` and `report`. Rebuild extensions with `scripts/r3_december/extensions.py --seal`. Refresh journal bindings using `scripts/r3_rebuild_summaries.py --refresh-preprint-bindings`.

For both values of `--mode` (yes and no), rebuild the canonical `--base combined --latest no` summary and the `--base combined/provisional_ui` summaries with each value of `--latest`. Repeat the website variants with `--preprints`, completing the no path before the yes path for each mode. Both paths enforce cohort deduplication.

Run `scripts/verify_december_r3.py`, `scripts/chatgpt_review.py verify` and `tests/test_astra63_release.py` with pytest for the test file. Run `scripts/web_lfs.py verify-index` on the staged release. Bind the default sample-size pages to the release tree excluding their own snapshot and record the snapshot SHA-256 in the commit trailer.

## Article list

The website column describes the default setting before additional filters. A paper can contribute to a provisional analysis while a specific field remains open. Each review ID links the comparison to the question in [the saved findings](choices.json).

### Human review for 22 papers

| PMID | Exposure | Outcome | Website | Review ID |
| --- | --- | --- | --- | --- |
| [6849792](https://pubmed.ncbi.nlm.nih.gov/6849792/) | Alcohol, Dietary protein intake | Pancreatic ductal adenocarcinoma | Display only | C2157, C2158 |
| [9307184](https://pubmed.ncbi.nlm.nih.gov/9307184/) | Total dietary fiber intake | Colorectal cancer | Eligible | R8625 |
| [12384802](https://pubmed.ncbi.nlm.nih.gov/12384802/) | Beta-carotene | Esophagus cancer | Display only | C0203 |
| [15688396](https://pubmed.ncbi.nlm.nih.gov/15688396/) | Soy | Liver and intrahepatic bile duct cancer, Liver hepatocellular carcinoma | Eligible | C0336, C0337 |
| [16799882](https://pubmed.ncbi.nlm.nih.gov/16799882/) | Red meat | Stomach cancer | Eligible | R17379 |
| [17173682](https://pubmed.ncbi.nlm.nih.gov/17173682/) | Fermented foods | Esophagus cancer, Esophagus squamous cell carcinoma | Display only | C0441, C0442 |
| [19751746](https://pubmed.ncbi.nlm.nih.gov/19751746/) | Alcohol | Crohn's disease (CD) | Pending eligibility | R21318 |
| [21432494](https://pubmed.ncbi.nlm.nih.gov/21432494/) | Alcohol, Dairy | Colorectal cancer | Display only | C0757, C0758 |
| [22429001](https://pubmed.ncbi.nlm.nih.gov/22429001/) | Quercetin | Colorectal cancer | Eligible | C0840 |
| [23244132](https://pubmed.ncbi.nlm.nih.gov/23244132/) | Alcohol | Colorectal cancer | Display only | R24416 |
| [26900270](https://pubmed.ncbi.nlm.nih.gov/26900270/) | Tea, Vegetarian diet | MASLD / NAFLD | Pending eligibility | R27243, R27245 |
| [28662634](https://pubmed.ncbi.nlm.nih.gov/28662634/) | Legumes, Olive oil intake | Colorectal cancer | Display only | C1258, C1259 |
| [30911504](https://pubmed.ncbi.nlm.nih.gov/30911504/) | Alcohol | Gallstone disease / cholelithiasis | Display only | N1f0168e1ff33 |
| [33176428](https://pubmed.ncbi.nlm.nih.gov/33176428/) | Mediterranean diet | Acute pancreatitis | Display only | N0fbca5a27096 |
| [34190160](https://pubmed.ncbi.nlm.nih.gov/34190160/) | Polyunsaturated fat (PUFA) | MASLD / NAFLD | Display only | Ne1e559a637dd |
| [34771444](https://pubmed.ncbi.nlm.nih.gov/34771444/) | Mediterranean diet | Stomach cancer | Eligible | C1660 |
| [34995404](https://pubmed.ncbi.nlm.nih.gov/34995404/) | Alcohol | MASLD / NAFLD | Display only | N333003a21129 |
| [35975105](https://pubmed.ncbi.nlm.nih.gov/35975105/) | Fermented foods | Esophagus cancer | Display only | C1730 |
| [36327927](https://pubmed.ncbi.nlm.nih.gov/36327927/) | Folic acid, Processed meat intake | Esophagus squamous cell carcinoma | Display only | R31779, R31806 |
| [39702499](https://pubmed.ncbi.nlm.nih.gov/39702499/) | Copper | MASLD / NAFLD | Display only | Nae64b25ad4d7 |
| [40906027](https://pubmed.ncbi.nlm.nih.gov/40906027/) | L-tyrosine | Colorectal cancer | Eligible | L140 |
| [42467982](https://pubmed.ncbi.nlm.nih.gov/42467982/) | Vitamin D | Liver and intrahepatic bile duct cancer | Display only | C2130 |

### Source verification for 25 papers

| PMID | Exposure | Outcome | Website | Review ID |
| --- | --- | --- | --- | --- |
| [2570969](https://pubmed.ncbi.nlm.nih.gov/2570969/) | Alcohol | Colorectal cancer | Display only | C1093 |
| [8061592](https://pubmed.ncbi.nlm.nih.gov/8061592/) | Alcohol | Stomach cancer | Display only | C2218 |
| [8182766](https://pubmed.ncbi.nlm.nih.gov/8182766/) | Tea | Esophagus cancer | Eligible | C2228 |
| [8205538](https://pubmed.ncbi.nlm.nih.gov/8205538/) | Dairy | Colorectal cancer | Display only | C2229 |
| [8640692](https://pubmed.ncbi.nlm.nih.gov/8640692/) | Tea | Stomach cancer | Sex-specific only | C2264 |
| [9247480](https://pubmed.ncbi.nlm.nih.gov/9247480/) | Alcohol | Pancreatic cancer | Display only | C2299 |
| [11059562](https://pubmed.ncbi.nlm.nih.gov/11059562/) | Selenium | Colorectal cancer | Display only | C0092 |
| [11765910](https://pubmed.ncbi.nlm.nih.gov/11765910/) | Alcohol | Colorectal cancer | Display only | C0147 |
| [16438888](https://pubmed.ncbi.nlm.nih.gov/16438888/) | Tea | Gallbladder adenocarcinoma | Display only | C0400 |
| [18579337](https://pubmed.ncbi.nlm.nih.gov/18579337/) | Alcohol | Stomach cancer | Eligible | C0533 |
| [19505880](https://pubmed.ncbi.nlm.nih.gov/19505880/) | Tea | Stomach cancer | Eligible | C0618 |
| [22527845](https://pubmed.ncbi.nlm.nih.gov/22527845/) | Docosahexaenoic acid | MASLD / NAFLD | Display only | Nad23f3ae95c0 |
| [24443325](https://pubmed.ncbi.nlm.nih.gov/24443325/) | Dietary protein intake | Gallstone disease / cholelithiasis | Display only | Nb9e00425393b |
| [24611991](https://pubmed.ncbi.nlm.nih.gov/24611991/) | Vitamin D | MASLD / NAFLD | Display only | Na77f5adc43d1 |
| [25977560](https://pubmed.ncbi.nlm.nih.gov/25977560/) | Vitamin D | Pancreatic cancer | Display only | C1105 |
| [27107411](https://pubmed.ncbi.nlm.nih.gov/27107411/) | Alcohol | Esophagus cancer, Esophagus squamous cell carcinoma | Display only | C1168, C1169 |
| [27436528](https://pubmed.ncbi.nlm.nih.gov/27436528/) | DASH diet | MASLD / NAFLD | Display only | N7514b8d7b4c1 |
| [29260526](https://pubmed.ncbi.nlm.nih.gov/29260526/) | Fermented foods | Colorectal cancer | Display only | C1284 |
| [30870854](https://pubmed.ncbi.nlm.nih.gov/30870854/) | Iron | MASLD / NAFLD | Display only | N06562103ced2 |
| [35065369](https://pubmed.ncbi.nlm.nih.gov/35065369/) | Alcohol | Pancreatic cancer | Display only | C1673 |
| [35091747](https://pubmed.ncbi.nlm.nih.gov/35091747/) | Whole-grain intake | MASLD / NAFLD | Display only | Ncbe415f85ec7 |
| [35849258](https://pubmed.ncbi.nlm.nih.gov/35849258/) | Isoleucine, L-valine | MASLD / NAFLD | Display only | L087, L089 |
| [38777462](https://pubmed.ncbi.nlm.nih.gov/38777462/) | Plant-based diet | MASLD / NAFLD | Pending eligibility | R32902 |
| [38809499](https://pubmed.ncbi.nlm.nih.gov/38809499/) | Alcohol | Liver and intrahepatic bile duct cancer | Display only | L128 |
| [40317549](https://pubmed.ncbi.nlm.nih.gov/40317549/) | Alcohol | Gallstone disease / cholelithiasis | Display only | N40f103b68ef6 |
