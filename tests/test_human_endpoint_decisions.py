import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts import human_endpoint_decisions as decisions


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=False, allow_nan=False).encode()).hexdigest()


class HumanEndpointDecisionTests(unittest.TestCase):
    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        repo = Path(temporary.name) / "metaGut"
        combined = repo / "combined"
        sources = repo / "data"
        combined.mkdir(parents=True)
        sources.mkdir()
        instruction = sources / "instruction.txt"
        appraisal = sources / "appraisal.md"
        instruction.write_text("diagnosis only\n")
        appraisal.write_text("mortality is not incidence\n")
        decision = {
            "context_id": "1|Alcohol|Esophagus cancer",
            "status": "EXCLUDE",
            "exclusion_code": "S2-WRONG-OUTCOME",
            "reported_endpoint": "mortality",
            "reason": "Exclude mortality from an incidence review.",
            "source_appraisal": "data/appraisal.md",
        }
        decision["decision_sha256"] = digest(decision)
        packet = {
            "version": decisions.VERSION,
            "repository": "metaGut",
            "source_documents": [
                {"path": "data/instruction.txt", "role": "user_instruction",
                 "sha256": hashlib.sha256(instruction.read_bytes()).hexdigest()},
                {"path": "data/appraisal.md", "role": "source_appraisal",
                 "sha256": hashlib.sha256(appraisal.read_bytes()).hexdigest()},
            ],
            "decisions": [decision],
        }
        (combined / decisions.CHECKPOINT).write_text(json.dumps(packet))
        return temporary, combined

    def test_exclusion_is_human_authoritative_and_not_a_candidate(self):
        temporary, combined = self.fixture()
        self.addCleanup(temporary.cleanup)
        source = {
            "context_id": "1|Alcohol|Esophagus cancer", "pmid": "1",
            "exposure": "Alcohol", "disease": "Esophagus cancer",
            "eligibility": "INCLUDE", "final_status": "INCLUDE_META",
            "extraction": {"effect_type": "HR", "effect_size": 1.5,
                           "ci_lower": 1.1, "ci_upper": 2.0, "total_n": 100},
        }
        mapped, audit = decisions.apply_records({source["context_id"]: source}, combined)
        row = mapped[source["context_id"]]
        self.assertEqual("EXCLUDE", row["final_status"])
        self.assertEqual("S2-WRONG-OUTCOME", row["exclusion_code"])
        self.assertEqual(decisions.AUTHORITY, row["decision_authority"])
        self.assertFalse(row["manual_review_pending"])
        self.assertEqual([], decisions.candidates_for_record(row, {}))
        self.assertTrue(audit[0]["applied"])

    def test_changed_source_document_is_rejected(self):
        temporary, combined = self.fixture()
        self.addCleanup(temporary.cleanup)
        (combined.parent / "data/instruction.txt").write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "missing or changed"):
            decisions.excluded_contexts(combined)


if __name__ == "__main__":
    unittest.main()
