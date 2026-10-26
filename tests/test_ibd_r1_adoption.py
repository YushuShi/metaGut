"""Offline source, usage, replay and native-seal checks for early R1 adoption."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly
from scripts import screening_usage
from scripts.ibd_r1_adoption import adopt_shards, r1_article_source_digest


DISEASES = ["Inflammatory bowel disease (IBD)", "Crohn's disease (CD)", "Ulcerative colitis (UC)"]
MODEL = "gpt-6-luna"


def article(exposures, pmid="123"):
    return {"pmid": pmid, "pmcid": "PMC123", "title": "Diet and incident bowel disease",
            "abstract": "A prospective incidence study.", "mesh": ["Humans"],
            "publication_types": ["Journal Article"], "authors": ["Author A"],
            "journal": "Journal", "doi": "10.example/123", "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "published_date": "2026-02-01", "journal_publication_date": "2026-02-01",
            "electronic_publication_date": "2026-01-20",
            "candidate_contexts": [{"exposure": exposure, "cancer": disease,
                 "outcome": "Incidence", "catalog_source": "current",
                 "direct_search_context": True, "included_source_context": False}
                for exposure in exposures for disease in DISEASES]}


def candidates(exposures, records):
    return {"schema_version": 1, "publication_date_start": None,
            "publication_date_end": "2026-10-24", "exposures": exposures,
            "selected_exposures": exposures, "cancer_types": DISEASES,
            "catalog": "combined", "articles": records}


class AdoptionTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        monthly.configure_screening_profile(
            models={"first": MODEL, "second": "gpt-6.1-sol", "full_text": MODEL},
            efforts={stage: "high" for stage in ("first", "second", "full_text")})
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.run = self.root / "global"
        self.run.mkdir()

    def tearDown(self):
        monthly.clear_screening_profile()
        self.environment.stop()
        self.temporary.cleanup()

    def global_candidates(self, exposures=("Fiber", "Coffee"), records=None):
        value = candidates(list(exposures), records if records is not None else [article(exposures)])
        monthly.save_json(self.run / "candidates.json", value)
        return value

    def shard(self, exposure, *, directory=None, records=None, reported_model=MODEL, cache_writes=0):
        directory = directory or self.root / exposure
        directory.mkdir(parents=True)
        value = candidates([exposure], records if records is not None else [article([exposure])])
        monthly.save_json(directory / "candidates.json", value)
        expected = monthly.candidate_context_map(value)
        fields = ("context_id", "exposure", "cancer", "outcome", "catalog_source",
                  "direct_search_context", "reclassification_roles", "approved_target_for_sources",
                  "classification_instruction")
        rows = [{**{field: row[field] for field in fields}, "decision": "PASS",
                 "exclusion_code": None, "reason": "Plausible prospective incident disease evidence."}
                for row in expected.values()]
        usage = monthly.empty_stage_usage("first")
        if rows:
            response = SimpleNamespace(model=reported_model, reasoning_effort="high",
                usage=SimpleNamespace(input_tokens=1000, output_tokens=30,
                    input_tokens_details=SimpleNamespace(cached_tokens=0, cache_write_tokens=cache_writes,
                        cache_write_tokens_details=SimpleNamespace(ttl_12h_tokens=cache_writes // 2))))
            screening_usage.add_usage(usage, response, {"x-litellm-response-cost": "0.02"}, exposure=exposure)
        source_sha = monthly.artifact_sha256(directory / "candidates.json")
        packet = {"protocol_version": monthly.SCREENING_PROTOCOL_VERSION, "model": MODEL,
                  "input_digest": monthly.stage_input_digest("first", MODEL, {"candidates_sha256": source_sha}),
                  "source_candidates_sha256": source_sha, "source_candidates": len(value["articles"]),
                  "source_contexts": len(rows), "pass": len(rows), "fail": 0,
                  "usage": usage, "results": rows, "unresolved_failures": 0}
        monthly.seal_stage_packet(packet, stage="first", results=rows, expected_context_ids=expected)
        monthly.validate_first_screen_packet(value, packet)
        monthly.save_json(directory / "first_screen.json", packet)
        return directory

    def test_partial_then_complete_adoption_merges_calls_once(self):
        final_candidates = self.global_candidates()
        fiber, coffee = self.shard("Fiber", cache_writes=200), self.shard("Coffee")
        source_hashes = [(monthly.artifact_sha256(path / "candidates.json"),
                          monthly.artifact_sha256(path / "first_screen.json")) for path in (fiber, coffee)]
        first = adopt_shards(self.run, [fiber], monthly)
        self.assertEqual(first["adopted_contexts"], 3)
        second = adopt_shards(self.run, [fiber, coffee], monthly)
        progress = monthly.load_json(self.run / "first_screen_progress.json", {})
        monthly.validate_first_screen_packet(final_candidates, progress, progress=True)
        self.assertEqual(progress["usage"]["calls"], 2)
        self.assertEqual(progress["usage"]["call_ledger"][0]["cache_write_tokens"], 200)
        progress_hash = monthly.artifact_sha256(self.run / "first_screen_progress.json")
        self.assertEqual(adopt_shards(self.run, [coffee, fiber], monthly), second)
        self.assertEqual(monthly.artifact_sha256(self.run / "first_screen_progress.json"), progress_hash)
        self.assertEqual(source_hashes, [(monthly.artifact_sha256(path / "candidates.json"),
                          monthly.artifact_sha256(path / "first_screen.json")) for path in (fiber, coffee)])
        with (patch.object(monthly, "load_runtime_environment"),
              patch.object(monthly, "configure_cornell") as gateway,
              patch.object(monthly, "write_run_cost_report")):
            final = monthly.first_screen(self.run)
        gateway.assert_not_called()
        self.assertEqual(final["usage"]["calls"], 2)
        self.assertEqual(final["pass"], 6)
        self.assertNotEqual(final["result_units"], monthly.load_json(fiber / "first_screen.json", {})["result_units"])
        self.assertEqual(adopt_shards(self.run, [fiber, coffee], monthly), second)

    def test_changed_source_metadata_is_rejected_even_if_context_map_agrees(self):
        for field, value in (("abstract", "Different abstract"), ("mesh", ["Mice"]),
                             ("publication_types", ["Review"]), ("doi", "10.changed/123")):
            with self.subTest(field=field):
                self.global_candidates(["Fiber"])
                source = article(["Fiber"])
                source[field] = value
                shard = self.shard("Fiber", directory=self.root / field, records=[source])
                with self.assertRaisesRegex(RuntimeError, "metadata or contexts changed"):
                    adopt_shards(self.run, [shard], monthly)
                self.assertFalse((self.run / "first_screen_progress.json").exists())

    def test_native_resume_calls_only_remaining_exposure(self):
        self.global_candidates()
        fiber = self.shard("Fiber")
        receipt = adopt_shards(self.run, [fiber], monthly)
        called_exposures = []

        def classify(client, model, system, prompt, usage, *, exposure, stage):
            called_exposures.append(exposure)
            supplied = json.loads(prompt.split("\n\nARTICLES:\n", 1)[1])
            response = SimpleNamespace(model=MODEL, reasoning_effort="high",
                usage=SimpleNamespace(input_tokens=1000, output_tokens=30))
            screening_usage.add_usage(usage, response, {}, exposure=exposure)
            return {"results": [{"context_id": context["context_id"], "decision": "PASS",
                    "exclusion_code": None, "reason": "Plausible incident disease evidence."}
                    for row in supplied for context in row["contexts"]]}

        with (patch.object(monthly, "load_runtime_environment"),
              patch.object(monthly, "configure_cornell", return_value=(object(), MODEL)),
              patch.object(monthly, "cornell_json_call", side_effect=classify),
              patch.object(monthly, "write_run_cost_report")):
            final = monthly.first_screen(self.run)
        self.assertEqual(called_exposures, ["Coffee"])
        self.assertEqual(final["usage"]["calls"], 2)
        self.assertEqual(adopt_shards(self.run, [fiber], monthly), receipt)

    def test_final_exposure_universe_must_be_exact(self):
        self.global_candidates(["Fiber"], records=[article(["Fiber"]), article(["Fiber"], pmid="456")])
        source = self.shard("Fiber")
        with self.assertRaisesRegex(RuntimeError, "final exposure context universe"):
            adopt_shards(self.run, [source], monthly)

    def test_duplicate_shard_contexts_are_rejected(self):
        self.global_candidates(["Fiber"])
        one = self.shard("Fiber")
        duplicate = self.shard("Fiber", directory=self.root / "duplicate")
        with self.assertRaisesRegex(RuntimeError, "duplicate contexts"):
            adopt_shards(self.run, [one, duplicate], monthly)

    def test_wrong_response_model_is_not_adopted(self):
        self.global_candidates(["Fiber"])
        source = self.shard("Fiber", reported_model="gpt-5.6-luna")
        with self.assertRaisesRegex(RuntimeError, "model, exposure or reasoning"):
            adopt_shards(self.run, [source], monthly)

    def test_changed_candidate_bytes_or_original_decision_cannot_be_resealed_silently(self):
        self.global_candidates(["Fiber"])
        source = self.shard("Fiber")
        value = monthly.load_json(source / "candidates.json", {})
        value["created_at"] = "changed"
        monthly.save_json(source / "candidates.json", value)
        with self.assertRaisesRegex(RuntimeError, "exact candidate bytes"):
            adopt_shards(self.run, [source], monthly)

    def test_receipt_recovers_packet_publication_without_a_paid_call(self):
        self.global_candidates(["Fiber"])
        source = self.shard("Fiber")
        receipt = adopt_shards(self.run, [source], monthly)
        (self.run / "first_screen_progress.json").unlink()
        self.assertEqual(adopt_shards(self.run, [source], monthly), receipt)
        restored = monthly.load_json(self.run / "first_screen_progress.json", {})
        self.assertEqual(restored, receipt["target_packet"])

    def test_stream_source_proof_is_bound_and_cannot_change_after_adoption(self):
        self.global_candidates(["Fiber"])
        source = self.shard("Fiber")
        monthly.save_json(source / "stream_source.json", {"query_snapshot_digest": "abc"})
        receipt = adopt_shards(self.run, [source], monthly)
        self.assertEqual(receipt["shards"][0]["stream_source_sha256"], monthly.artifact_sha256(source / "stream_source.json"))
        monthly.save_json(source / "stream_source.json", {"query_snapshot_digest": "changed"})
        with self.assertRaisesRegex(RuntimeError, "already adopted R1 shard changed"):
            adopt_shards(self.run, [source], monthly)

    def test_empty_exposure_shard_and_empty_global_set_are_valid(self):
        self.global_candidates(["Fiber"], records=[])
        source = self.shard("Fiber", records=[])
        receipt = adopt_shards(self.run, [source], monthly)
        self.assertEqual(receipt["adopted_contexts"], 0)
        self.assertEqual(receipt["target_packet"]["usage"]["calls"], 0)

    def test_source_digest_ignores_only_other_exposure_contexts(self):
        one, combined = article(["Fiber"]), article(["Fiber", "Coffee"])
        self.assertEqual(r1_article_source_digest(one, "Fiber"), r1_article_source_digest(combined, "Fiber"))
        combined["authors"] = ["Changed author"]
        self.assertNotEqual(r1_article_source_digest(one, "Fiber"), r1_article_source_digest(combined, "Fiber"))


if __name__ == "__main__":
    unittest.main()
