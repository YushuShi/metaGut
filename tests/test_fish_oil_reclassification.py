import json
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
CACHE_ROOT = REPO_ROOT / "Cached_results"
RECLASSIFIED = {
    "colorectal_cancer": {"27916893", "32138465", "36746393", "39704623"},
    "stomach_cancer": {"38703225"},
}


def cache_path(exposure: str, disease: str, scope: str) -> Path:
    return (
        CACHE_ROOT
        / exposure
        / f"{disease}_incidence_true_{scope}.json"
    )


@unittest.skipUnless(CACHE_ROOT.is_dir(), "local evidence cache is not present")
class FishOilReclassificationTests(unittest.TestCase):
    def test_omega_only_pmids_are_removed_from_fish_oil_but_retained_in_omega_3(self):
        for disease, expected_pmids in RECLASSIFIED.items():
            for scope in ("core", "all"):
                fish = json.loads(
                    cache_path("fish_oil", disease, scope).read_text(encoding="utf-8")
                )
                omega = json.loads(
                    cache_path("omega_3_fatty_acids", disease, scope).read_text(
                        encoding="utf-8"
                    )
                )
                fish_pmids = {str(study.get("PMID")) for study in fish["studies"]}
                omega_pmids = {str(study.get("PMID")) for study in omega["studies"]}
                self.assertTrue(expected_pmids.isdisjoint(fish_pmids))
                self.assertTrue(expected_pmids.issubset(omega_pmids))

    def test_paired_fish_oil_caches_and_plot_urls_are_coherent(self):
        for disease in RECLASSIFIED:
            payloads = [
                json.loads(
                    cache_path("fish_oil", disease, scope).read_text(encoding="utf-8")
                )
                for scope in ("core", "all")
            ]
            pmid_lists = [
                [str(study.get("PMID")) for study in payload["studies"]]
                for payload in payloads
            ]
            self.assertEqual(pmid_lists[0], pmid_lists[1])
            for payload in payloads:
                for key in ("plot_url", "funnel_plot_url", "baujat_plot_url"):
                    url = payload.get(key)
                    if url:
                        relative = url.split("?", 1)[0]
                        self.assertTrue((REPO_ROOT / relative).is_file(), relative)
                    elif not payload["studies"]:
                        self.assertIsNone(url)

