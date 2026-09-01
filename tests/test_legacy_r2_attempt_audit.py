import json
import unittest
from pathlib import Path

from scripts.screening_contract import digest_json


REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIT_PATH = (
    REPO_ROOT
    / "data"
    / "legacy_second_screen_request_attempt_audit_2026-08-29.json"
)


class LegacySecondScreenAttemptAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))

    def test_audit_is_self_sealed_and_lineage_bound(self):
        unsigned = {
            key: value for key, value in self.audit.items() if key != "audit_digest"
        }
        self.assertEqual(self.audit["audit_digest"], digest_json(unsigned))
        lineage = self.audit["lineage"]
        self.assertEqual(lineage["api_style"], "chat_completions")
        self.assertFalse(lineage["structured_output"])
        for field in (
            "candidates_sha256",
            "first_screen_sha256",
            "legacy_second_screen_input_digest",
            "second_screen_progress_sha256",
            "second_screen_errors_sha256",
        ):
            self.assertRegex(str(lineage[field]), r"^[0-9a-f]{64}$")

    def test_38_durable_attempts_are_distinct_from_4_observations(self):
        accounting = self.audit["attempt_accounting"]
        durable = self.audit["durably_evidenced_failed_pre_response_attempts"]
        observed = self.audit["interrupted_uncommitted_observations"]
        self.assertEqual(len(durable), 38)
        self.assertEqual(len(observed), 4)
        self.assertEqual(
            accounting["durable_failure_count_independently_derivable_from_files"],
            38,
        )
        self.assertEqual(accounting["observed_request_attempts_lower_bound"], 42)
        self.assertFalse(accounting["request_attempt_count_exact"])
        self.assertFalse(accounting["failed_attempt_cost_imputed"])

        for item in durable + observed:
            self.assertIsNone(item["failed_at"])
            self.assertFalse(item["scientific_response_received"])
            self.assertFalse(item["response_usage_available"])
            self.assertIsNone(item["token_usage"])
            self.assertIsNone(item["cost_usd"])
            self.assertTrue(item["cost_unknown_not_imputed"])
            self.assertEqual(item["scientific_rows_accepted"], 0)

        self.assertTrue(
            all(
                item["provenance"]
                == "terminal_observation_plus_deterministic_reconstruction"
                for item in observed
            )
        )

    def test_terminal_observation_prompt_and_job_hashes_are_exact(self):
        observed = self.audit["interrupted_uncommitted_observations"]
        by_batch = {}
        for item in observed:
            by_batch.setdefault(item["batch_number_this_run"], item)
        self.assertEqual(
            by_batch[20]["prompt_sha256"],
            "78f4bb4829da604bba1559dbe0a43a3ddcfa9eacee2733cf09e36dcea993b38b",
        )
        self.assertEqual(
            by_batch[20]["job_digest"],
            "4f699035b8cd40fc10e776b0f43b8cb3990a4bd81eca293842da2d0effd61de1",
        )
        self.assertEqual(
            by_batch[21]["prompt_sha256"],
            "a9aa9129eb763e42e7c0919c14bd325ab56ab03d827d86f8d75a60805373309c",
        )
        self.assertEqual(
            by_batch[21]["job_digest"],
            "7333fe6eb3106f5e672a5560b5c927048a8e373803a27ccb73e07d0c351476e0",
        )


if __name__ == "__main__":
    unittest.main()
