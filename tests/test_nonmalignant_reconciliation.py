"""Offline campaign matrix, source escalation, preservation and resume tests."""
import copy
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import nonmalignant_reconciliation as nr


class NonmalignantReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "new_campaign"
        self.quote = "A prospective cohort assessed the incidence of COPD."
        self.candidates = {"articles": [{
            "pmid": "123", "doi": "10.1000/original", "pmcid": "PMC123", "title": "A cohort study",
            "abstract": self.quote, "published_date": "2024-04-10", "authors": ["Author A"],
            "journal": "Journal", "full_text": "NEVER_SEND_WITH_ABSTRACT",
            "candidate_contexts": [{"exposure": "Dietary fiber", "cancer": "COPD"}],
        }]}
        self.cid = "123|Dietary fiber|COPD"
        self.criteria = {"eligibility": "Existing prospective human-study scope criteria.",
                         "poolability": "Existing coherent ratio and uncertainty/JBI criteria."}
        self.model = Mock(return_value=self.decision())
        self.loader = Mock(return_value={"status": "full_text", "text": "Full study. " + self.quote,
                                        "receipts": {"existing_source_sha256": "source-digest"}})

    def record(self, status, label="chatgpt", effect=1.2):
        return {"context_id": self.cid, "pmid": "123", "exposure": "Dietary fiber", "cancer": "COPD",
                "final_status": nr.NATIVE[status], "reason": label + " final rationale",
                "jbi": {"grade": "Good"}, "extraction": {
                    "effect_type": "RR", "effect_size": effect, "ci_lower": .9, "ci_upper": 1.8,
                    "total_n": 1000, "full_text": "NEVER_SEND_WITH_ABSTRACT",
                    "evidence": {"excerpt": "NEVER_SEND_WITH_ABSTRACT"}},
                "additional_extractions": [{"effect_type": "RR", "effect_size": .8,
                                            "ci_lower": .7, "ci_upper": .9, "total_n": 200}],
                "pipeline_rounds": {
                    "round1": {"decision": "PASS", "reason": label + " R1"},
                    "round2": {"eligibility": "INCLUDE", "reason": label + " R2",
                               "full_text": "NEVER_SEND_WITH_ABSTRACT"},
                    "round3": {"full_text_status": nr.NATIVE[status], "reason": label + " R3",
                               "source_text": "NEVER_SEND_WITH_ABSTRACT"}},
                "original_pipeline_record": {"native_record_receipt": label}}

    def decision(self, status=nr.INCLUDE, confidence="high", needed=False, selected="chatgpt", quote=None):
        return {"decision": status, "confidence": confidence, "reason": "The source supports this decision.",
                "full_text_needed": needed, "evidence_quote": quote if quote is not None else self.quote,
                "selected_pipeline": selected}

    def run_pair(self, a=nr.INCLUDE, b=nr.EXCLUDE, **kwargs):
        left = kwargs.pop("primary", {"results": [self.record(a)]})
        right = kwargs.pop("validation", {"results": [self.record(b, "validation", 1.4)]})
        return nr.reconcile(left, right, self.candidates, self.out, self.model, self.loader,
                            criteria=self.criteria, poolability_check=kwargs.pop("poolability_check", lambda row: True), **kwargs)

    def test_all_nine_ordered_matrix_combinations(self):
        expected = {
            (nr.INCLUDE, nr.INCLUDE): (nr.INCLUDE, False, "chatgpt"),
            (nr.EXCLUDE, nr.EXCLUDE): (nr.EXCLUDE, False, "chatgpt"),
            (nr.NONPOOLABLE, nr.NONPOOLABLE): (nr.NONPOOLABLE, False, "chatgpt"),
            (nr.NONPOOLABLE, nr.EXCLUDE): (nr.NONPOOLABLE, False, "chatgpt"),
            (nr.EXCLUDE, nr.NONPOOLABLE): (nr.NONPOOLABLE, False, "validation"),
            (nr.INCLUDE, nr.EXCLUDE): (nr.INCLUDE, True, "chatgpt"),
            (nr.EXCLUDE, nr.INCLUDE): (nr.INCLUDE, True, "chatgpt"),
            (nr.INCLUDE, nr.NONPOOLABLE): (nr.INCLUDE, True, "chatgpt"),
            (nr.NONPOOLABLE, nr.INCLUDE): (nr.INCLUDE, True, "chatgpt"),
        }
        self.assertEqual(set(nr.MATRIX), set(expected))
        for index, ((a, b), (status, astra, selected)) in enumerate(expected.items()):
            with self.subTest(a=a, b=b):
                self.out = Path(self.tmp.name) / str(index)
                self.model.reset_mock()
                packet = self.run_pair(a, b)
                row = packet["results"][0]
                self.assertTrue(packet["sealed"])
                self.assertEqual(row["final_classification"], status)
                self.assertEqual(row["astra_required"], astra)
                self.assertEqual(row["selected_pipeline"], selected)
                self.assertEqual(self.model.call_count, int(astra))
                self.assertEqual(row["display"], status != nr.EXCLUDE)
                self.assertEqual(row["pool"], status == nr.INCLUDE)
                self.assertEqual(packet["summary"]["human_review"], 0)
                self.loader.assert_not_called()

    def test_agreed_include_numeric_difference_does_not_invoke_astra(self):
        packet = self.run_pair(nr.INCLUDE, nr.INCLUDE)
        row = packet["results"][0]
        self.model.assert_not_called()
        self.assertEqual(row["extraction"]["effect_size"], 1.2)
        self.assertEqual(row["pipeline_records"]["validation"]["extraction"]["effect_size"], 1.4)
        self.assertEqual(len(packet["results"]), 1)

    def test_both_nonpoolable_retains_chatgpt_whole_result_even_other_has_more_values(self):
        left, right = self.record(nr.NONPOOLABLE), self.record(nr.NONPOOLABLE, "validation")
        left["extraction"] = {"qualitative_result": "Risk direction uncertain"}
        row = self.run_pair(primary={"results": [left]}, validation={"results": [right]})["results"][0]
        self.assertEqual(row["selected_record"], left)
        self.assertEqual(row["extraction"], left["extraction"])
        self.assertFalse(row["pool"])

    def test_astra_can_assign_each_of_exactly_three_statuses_in_all_disagreements(self):
        pairs = [(nr.INCLUDE, nr.EXCLUDE), (nr.EXCLUDE, nr.INCLUDE),
                 (nr.INCLUDE, nr.NONPOOLABLE), (nr.NONPOOLABLE, nr.INCLUDE)]
        for i, pair in enumerate(pairs):
            for j, status in enumerate(nr.STATUSES):
                with self.subTest(pair=pair, status=status):
                    self.out = Path(self.tmp.name) / f"{i}-{j}"
                    self.model.return_value = self.decision(status, selected="validation")
                    row = self.run_pair(*pair)["results"][0]
                    self.assertEqual(row["final_classification"], status)
                    self.assertEqual(row["final_decision_source"], "astra_abstract")
                    self.assertEqual(row["extraction"]["effect_size"], 1.4)
                    self.assertEqual(row["display"], status != nr.EXCLUDE)
                    self.assertEqual(row["pool"], status == nr.INCLUDE)

    def test_abstract_first_allowlist_and_criteria(self):
        self.run_pair()
        request = self.model.call_args.args[0]
        self.assertEqual(request["stage"], "abstract")
        self.assertEqual(request["source_scope"], "TITLE_ABSTRACT_ONLY")
        self.assertEqual(request["article"]["doi"], "10.1000/original")
        self.assertEqual(request["criteria"], self.criteria)
        self.assertNotIn("NEVER_SEND_WITH_ABSTRACT", json.dumps(request))
        self.assertNotIn("full_text", request)
        self.assertEqual(request["pipelines"]["chatgpt"]["reason"], "chatgpt final rationale")
        self.loader.assert_not_called()

    def test_low_confidence_escalates_then_full_text_confidence_resolves(self):
        self.model.side_effect = [self.decision(confidence="medium"), self.decision(selected="validation")]
        packet = self.run_pair()
        row = packet["results"][0]
        self.loader.assert_called_once()
        requests = [call.args[0] for call in self.model.call_args_list]
        self.assertEqual([value["stage"] for value in requests], ["abstract", "full_text"])
        self.assertNotIn("full_text", requests[0])
        self.assertIn(self.quote, requests[1]["full_text"])
        self.assertEqual(row["reconciliation"]["astra_abstract"]["confidence"], "medium")
        self.assertEqual(row["final_decision_source"], "astra_full_text")
        self.assertEqual(packet["summary"]["astra_full_text_available"], 1)
        self.assertEqual(packet["summary"]["human_review"], 0)

    def test_explicit_fulltext_request_escalates_even_high_confidence(self):
        self.model.side_effect = [self.decision(needed=True), self.decision()]
        row = self.run_pair()["results"][0]
        self.loader.assert_called_once()
        self.assertEqual(row["final_decision_source"], "astra_full_text")

    def test_verified_unavailable_is_human_scientific_uncertainty(self):
        self.model.return_value = self.decision(confidence="low", needed=True)
        self.loader.return_value = {"status": "unavailable", "verified": True,
                                    "reason": "No permitted usable full-text source", "receipts": {"checked": "existing-workflow"}}
        packet = self.run_pair()
        row = packet["results"][0]
        self.assertTrue(packet["sealed"])
        self.assertFalse(packet["scientific_review_complete"])
        self.assertTrue(row["manual_review_pending"])
        self.assertIsNone(row["final_status"])
        self.assertFalse(row["display"])
        self.assertFalse(row["pool"])
        self.assertFalse(row["reconciliation"]["full_text_available"])
        self.assertEqual(self.model.call_count, 1)
        with (self.out / "human_review.csv").open() as handle:
            humans = list(csv.DictReader(handle))
        self.assertEqual(len(humans), 1)
        self.assertEqual(humans[0]["doi"], "10.1000/original")
        self.assertEqual(humans[0]["publication_year"], "2024")
        self.assertEqual(humans[0]["chatgpt_round1_reason"], "chatgpt R1")
        self.assertEqual(humans[0]["validation_round3_reason"], "validation R3")
        self.assertEqual(humans[0]["human_review_decision"], "")
        self.assertEqual(humans[0]["human_review_notes"], "")

    def test_fulltext_remaining_low_confidence_enters_humans(self):
        self.model.side_effect = [self.decision(confidence="low"), self.decision(confidence="medium")]
        packet = self.run_pair()
        self.assertEqual(packet["summary"]["human_review"], 1)
        self.assertEqual(packet["summary"]["astra_full_text_resolved"], 0)
        self.assertEqual(packet["results"][0]["final_decision_source"], "human_review")

    def test_fulltext_still_needed_does_not_auto_apply(self):
        self.model.side_effect = [self.decision(confidence="low"), self.decision(needed=True)]
        packet = self.run_pair()
        self.assertEqual(packet["summary"]["human_review"], 1)

    def test_low_confidence_no_quote_is_valid_scientific_uncertainty(self):
        self.model.side_effect = [self.decision(confidence="low", quote=""), self.decision()]
        self.assertEqual(self.run_pair()["summary"]["astra_full_text_resolved"], 1)

    def test_uncertain_include_without_source_selection_can_escalate(self):
        self.model.side_effect = [self.decision(confidence="low", selected=None), self.decision()]
        self.assertEqual(self.run_pair()["summary"]["astra_full_text_resolved"], 1)

    def test_astra_include_is_preserved_when_extraction_fails_pooling(self):
        row = self.run_pair(poolability_check=lambda row: False)["results"][0]
        self.assertEqual(row["final_status"], "INCLUDE_META")
        self.assertTrue(row["display"])
        self.assertFalse(row["pool"])
        self.assertFalse(row["manual_review_pending"])

    def test_valid_additional_estimate_is_poolable_when_primary_incomplete(self):
        left = self.record(nr.INCLUDE)
        left["extraction"] = {"effect_type": "RR"}
        row = self.run_pair(primary={"results": [left]},
                            poolability_check=lambda record: bool(record["extraction"].get("effect_size")))["results"][0]
        self.assertTrue(row["pool"])
        self.assertEqual(row["extraction"], left["extraction"])
        self.assertEqual(row["additional_extractions"], left["additional_extractions"])

    def test_no_quantitative_extraction_cannot_pool_even_if_gate_returns_true(self):
        left = self.record(nr.INCLUDE)
        left["extraction"] = None
        left["additional_extractions"] = []
        row = self.run_pair(primary={"results": [left]})["results"][0]
        self.assertEqual(row["final_classification"], nr.INCLUDE)
        self.assertTrue(row["display"])
        self.assertFalse(row["pool"])

    def test_scientific_pooling_flags_are_preserved_and_nonpoolable_never_pools(self):
        for index, flag in enumerate(("manual_poolable", "policy_poolable", "scientific_pooling_eligible")):
            self.out = Path(self.tmp.name) / str(index)
            row = self.record(nr.INCLUDE)
            row[flag] = False
            result = self.run_pair(primary={"results": [row]})["results"][0]
            self.assertFalse(result["pool"])
            self.assertTrue(result["display"])
        self.out = Path(self.tmp.name) / "nonpoolable"
        self.model.return_value = self.decision(nr.NONPOOLABLE)
        result = self.run_pair(poolability_check=lambda row: True)["results"][0]
        self.assertFalse(result["pool"])
        self.assertFalse(result["scientific_pooling_eligible"])

    def test_raw_sources_and_all_rounds_and_doi_preserved_inputs_immutable(self):
        left, right = {"results": [self.record(nr.INCLUDE)]}, {"results": [self.record(nr.EXCLUDE, "validation")]}
        before = copy.deepcopy((left, right, self.candidates))
        row = self.run_pair(primary=left, validation=right)["results"][0]
        self.assertEqual((left, right, self.candidates), before)
        self.assertEqual(row["pipeline_records"]["chatgpt"], left["results"][0])
        self.assertEqual(row["pipeline_records"]["validation"], right["results"][0])
        self.assertEqual(row["pipeline_rounds"]["chatgpt"], left["results"][0]["pipeline_rounds"])
        self.assertEqual(row["doi"], "10.1000/original")
        self.assertEqual(row["original_pipeline_record"], left["results"][0]["original_pipeline_record"])

    def test_native_gut_full_text_status_and_breath_final_status(self):
        gut = self.record(nr.INCLUDE)
        gut["full_text_status"] = gut.pop("final_status")
        packet = self.run_pair(primary={"results": [gut]})
        self.assertEqual(packet["results"][0]["final_classification"], nr.INCLUDE)

    def test_exact_terminal_statuses_are_required(self):
        for index, status in enumerate(("INCLUDE", "PASS", "pending", "HUMAN_REVIEW", None)):
            self.out = Path(self.tmp.name) / str(index)
            left = self.record(nr.INCLUDE)
            left["final_status"] = status
            with self.assertRaises(ValueError):
                self.run_pair(primary={"results": [left]})
        self.model.assert_not_called()

    def test_terminal_status_fields_must_agree(self):
        left = self.record(nr.INCLUDE)
        left["full_text_status"] = "EXCLUDE"
        with self.assertRaises(ValueError):
            self.run_pair(primary={"results": [left]})

    def test_candidate_coverage_and_duplicates_fail_before_calls(self):
        with self.assertRaises(ValueError):
            self.run_pair(validation={"results": []})
        with self.assertRaises(ValueError):
            self.run_pair(primary={"results": [self.record(nr.INCLUDE), self.record(nr.INCLUDE)]})
        self.model.assert_not_called()

    def test_existing_scientific_directory_refused_and_bytes_preserved(self):
        self.out.mkdir()
        old = self.out / "final_screening.json"
        old.write_bytes(b"Previously saved immutable scientific results\n")
        before = old.read_bytes()
        with self.assertRaises(ValueError):
            self.run_pair()
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(list(self.out.iterdir()), [old])

    def test_success_resume_never_repeats_paid_or_fulltext_operations(self):
        self.model.side_effect = [self.decision(confidence="low"), {"result": self.decision(),
                                                                  "model": nr.MODEL, "usage": {"output_tokens": 123}}]
        first = self.run_pair()
        second = self.run_pair()
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.loader.call_count, 1)
        self.assertEqual(first["summary"], second["summary"])
        receipts = second["results"][0]["reconciliation"]["receipts"]
        self.assertTrue(all(receipt["cached"] for receipt in receipts))
        stored = json.loads(Path(receipts[-1]["path"]).read_text())
        self.assertEqual(stored["response"]["usage"]["output_tokens"], 123)
        self.assertEqual(nr.digest(stored["request"]), stored["request_digest"])
        self.assertEqual(nr.digest(stored["response"]), stored["response_digest"])

    def test_failed_paid_request_requires_explicit_retry_never_human_review(self):
        self.model.side_effect = RuntimeError("Gateway unavailable")
        first = self.run_pair()
        self.assertFalse(first["sealed"])
        self.assertEqual(first["summary"]["human_review"], 0)
        self.assertEqual(first["summary"]["operational_errors"], 1)
        second = self.run_pair()
        self.assertEqual(self.model.call_count, 1)
        self.assertIn("explicit retry_failed", second["operational_errors"][0]["reason"])
        self.model.side_effect = None
        third = self.run_pair(retry_failed=True)
        self.assertTrue(third["sealed"])
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(len(list(self.out.glob("astra/**/attempt-*.json"))), 2)

    def test_transport_exception_does_not_persist_provider_secrets(self):
        self.model.side_effect = RuntimeError("Gateway error authorization=SUPER_SECRET_TOKEN")
        self.run_pair()
        for path in self.out.rglob("*.json"):
            self.assertNotIn("SUPER_SECRET_TOKEN", path.read_text())

    def test_interrupted_paid_request_requires_explicit_retry(self):
        self.model.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_pair()
        self.model.side_effect = None
        packet = self.run_pair()
        self.assertFalse(packet["sealed"])
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(packet["summary"]["human_review"], 0)
        self.assertTrue(self.run_pair(retry_failed=True)["sealed"])

    def test_fulltext_network_failure_or_unverified_unavailable_is_not_human_work(self):
        for index, response in enumerate(({"status": "unavailable", "reason": "Timeout"},
                                         {"status": "error", "reason": "HTTP 429"},
                                         {"status": "full_text", "text": "", "receipts": {"x": 1}})):
            with self.subTest(response=response):
                self.out = Path(self.tmp.name) / str(index)
                self.model.return_value = self.decision(confidence="low")
                self.loader.return_value = response
                packet = self.run_pair()
                self.assertFalse(packet["sealed"])
                self.assertEqual(packet["summary"]["human_review"], 0)
                self.assertEqual(packet["summary"]["operational_errors"], 1)

    def test_invalid_astra_schema_quote_or_confidence_is_operational(self):
        bad = [self.decision(status="review"), self.decision(confidence=True),
               self.decision(quote="This sentence does not appear in the article."),
               self.decision(quote=""), self.decision(selected=None),
               {**self.decision(), "effect_size": 9.99}, self.decision(needed="false")]
        for index, value in enumerate(bad):
            with self.subTest(value=value):
                self.out = Path(self.tmp.name) / str(index)
                self.model.return_value = value
                packet = self.run_pair()
                self.assertFalse(packet["sealed"])
                self.assertEqual(packet["summary"]["human_review"], 0)
                self.loader.assert_not_called()

    def test_existing_confidence_scale_is_reused(self):
        for value in ("high", .9, .95, 1):
            self.assertTrue(nr.high_confidence({"confidence": value}))
        for value in ("medium", "low", True, .899, 1.01, -1, float("nan")):
            self.assertFalse(nr.high_confidence({"confidence": value}))

    def test_receipt_tampering_fails_closed_without_paid_retry(self):
        first = self.run_pair()
        path = Path(first["results"][0]["reconciliation"]["receipts"][0]["path"])
        receipt = json.loads(path.read_text())
        receipt["response"]["decision"] = nr.EXCLUDE
        path.write_text(json.dumps(receipt))
        packet = self.run_pair(retry_failed=True)
        self.assertFalse(packet["sealed"])
        self.assertIn("response digest mismatch", packet["operational_errors"][0]["reason"])
        self.assertEqual(self.model.call_count, 1)

    def test_changed_source_or_criteria_requires_new_additive_directory(self):
        self.run_pair()
        self.criteria["eligibility"] = "Different criteria"
        with self.assertRaises(ValueError):
            self.run_pair()
        self.assertEqual(self.model.call_count, 1)

    def test_receipt_exists_pending_before_paid_call(self):
        def transport(request):
            paths = list(self.out.glob("astra/**/attempt-*.json"))
            self.assertEqual(len(paths), 1)
            receipt = json.loads(paths[0].read_text())
            self.assertEqual(receipt["status"], "pending")
            self.assertEqual(receipt["request"], request)
            return self.decision()
        self.model.side_effect = transport
        self.assertTrue(self.run_pair()["sealed"])

    def test_saved_combined_packet_digest_is_verifiable(self):
        self.run_pair()
        value = json.loads((self.out / "combined_final_screening.json").read_text())
        claimed = value.pop("packet_digest")
        self.assertEqual(claimed, nr.digest(value))

    def test_large_deterministic_batch_writes_only_bounded_progress_counters(self):
        articles, rows = [], []
        for index in range(205):
            article = copy.deepcopy(self.candidates["articles"][0])
            article["pmid"] = str(index + 1)
            articles.append(article)
            row = self.record(nr.EXCLUDE)
            row.update(pmid=article["pmid"], context_id=f"{article['pmid']}|Dietary fiber|COPD")
            rows.append(row)
        packet = {"results": rows}
        with patch.object(nr, "_save", wraps=nr._save) as saved:
            result = nr.reconcile(packet, packet, {"articles": articles}, self.out,
                                  self.model, self.loader, criteria=self.criteria)
        checkpoints = [call.args[1] for call in saved.call_args_list if call.args[0].name == "progress.json"]
        self.assertEqual([value["processed_contexts"] for value in checkpoints], [100, 200, 205])
        self.assertTrue(all("results" not in value for value in checkpoints))
        self.assertEqual(result["summary"]["candidate_contexts"], 205)
        self.model.assert_not_called()

    def test_human_notes_preserved_on_resume(self):
        self.model.side_effect = [self.decision(confidence="low"), self.decision(confidence="medium")]
        self.run_pair()
        path = self.out / "human_review.csv"
        with path.open() as handle:
            rows = list(csv.DictReader(handle))
        rows[0]["human_review_notes"] = "Manual investigation begun"
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=nr.HUMAN_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        self.run_pair()
        with path.open() as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["human_review_notes"], "Manual investigation begun")


if __name__ == "__main__":
    unittest.main()
