import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly


def discovery_envelope() -> dict:
    return {
        "schema_version": monthly.DISCOVERY_PROGRESS_SCHEMA_VERSION,
        "esearch_protocol_version": monthly.ESEARCH_PROTOCOL_VERSION,
        "updated_at": "2026-08-16T00:00:00+08:00",
        "publication_date_start": "2026-01-01",
        "publication_date_end": "2026-01-31",
        "exposures": ["Tomato"],
        "cancer_types": ["Stomach cancer"],
        "query_fingerprint": "test-query-fingerprint",
        "completed_queries": {
            "Tomato|Stomach cancer": {
                "exposure": "Tomato",
                "cancer": "Stomach cancer",
                "pmids": ["101", "102", "103", "104"],
                "reported_count": 4,
                "retrieved_count": 4,
                "esearch_requests": 1,
            }
        },
    }


def records_for(pmids: list[str]) -> dict[str, dict[str, str]]:
    return {pmid: {"pmid": pmid, "title": f"Article {pmid}"} for pmid in pmids}


class EFetchResumptionTests(unittest.TestCase):
    def test_interrupted_fetch_resumes_only_unfinished_batch(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            progress_path = output_dir / "discovery_progress.json"
            packet = discovery_envelope()
            calls: list[list[str]] = []

            def interrupt_on_second(batch):
                calls.append(list(batch))
                if len(calls) == 2:
                    raise RuntimeError("simulated EFetch interruption")
                return records_for(batch), 1

            with patch.object(
                monthly, "_entrez_fetch_batch", side_effect=interrupt_on_second
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated EFetch"):
                    monthly.checkpointed_entrez_fetch(
                        ["104", "101", "103", "102"],
                        output_dir,
                        packet,
                        progress_path,
                        batch_size=2,
                    )

            self.assertEqual(calls, [["101", "102"], ["103", "104"]])
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
            self.assertEqual(progress["schema_version"], 2)
            self.assertEqual(
                progress["completed_queries"], packet["completed_queries"]
            )
            self.assertEqual(
                progress["metadata_fetch"]["completed_batches"], [0]
            )

            # Simulate a crash after the atomic chunk rename but before the
            # compact manifest update. Resumption must discover the chunk.
            progress["metadata_fetch"]["completed_batches"] = []
            progress["metadata_fetch"]["records_retrieved"] = 0
            progress["metadata_fetch"]["requests_total"] = 0
            monthly.save_json(progress_path, progress)
            resumed_calls: list[list[str]] = []

            def finish(batch):
                resumed_calls.append(list(batch))
                return records_for(batch), 1

            with patch.object(
                monthly, "_entrez_fetch_batch", side_effect=finish
            ):
                records, stats = monthly.checkpointed_entrez_fetch(
                    ["101", "102", "103", "104"],
                    output_dir,
                    progress,
                    progress_path,
                    batch_size=2,
                )

            self.assertEqual(resumed_calls, [["103", "104"]])
            self.assertEqual(set(records), {"101", "102", "103", "104"})
            self.assertEqual(stats["resumed_batches"], 1)
            self.assertEqual(stats["executed_batches_this_run"], 1)
            self.assertEqual(stats["requests_total"], 2)
            self.assertEqual(stats["requests_this_run"], 1)

    def test_changed_pmid_set_uses_a_new_checkpoint_fingerprint(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            progress_path = output_dir / "discovery_progress.json"
            first_packet = discovery_envelope()
            with patch.object(
                monthly,
                "_entrez_fetch_batch",
                side_effect=lambda batch: (records_for(batch), 1),
            ):
                _, first_stats = monthly.checkpointed_entrez_fetch(
                    ["101", "102"],
                    output_dir,
                    first_packet,
                    progress_path,
                    batch_size=2,
                )

            calls: list[list[str]] = []

            def fetch_new_set(batch):
                calls.append(list(batch))
                return records_for(batch), 1

            second_packet = discovery_envelope()
            with patch.object(
                monthly, "_entrez_fetch_batch", side_effect=fetch_new_set
            ):
                _, second_stats = monthly.checkpointed_entrez_fetch(
                    ["101", "102", "103"],
                    output_dir,
                    second_packet,
                    progress_path,
                    batch_size=2,
                )

            self.assertNotEqual(
                first_stats["pmid_fingerprint"],
                second_stats["pmid_fingerprint"],
            )
            self.assertEqual(calls, [["101", "102"], ["103"]])
            self.assertEqual(second_stats["resumed_batches"], 0)

    def test_missing_pubmed_record_is_checkpointed_and_not_refetched(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            progress_path = output_dir / "discovery_progress.json"
            packet = discovery_envelope()
            with patch.object(
                monthly,
                "_entrez_fetch_batch",
                return_value=(records_for(["101"]), 1),
            ):
                records, first_stats = monthly.checkpointed_entrez_fetch(
                    ["101", "102"],
                    output_dir,
                    packet,
                    progress_path,
                    batch_size=2,
                )

            self.assertEqual(set(records), {"101"})
            self.assertEqual(first_stats["missing_pmids"], ["102"])
            resumed_packet = json.loads(progress_path.read_text(encoding="utf-8"))
            with patch.object(monthly, "_entrez_fetch_batch") as fetch:
                records, resumed_stats = monthly.checkpointed_entrez_fetch(
                    ["101", "102"],
                    output_dir,
                    resumed_packet,
                    progress_path,
                    batch_size=2,
                )

            fetch.assert_not_called()
            self.assertEqual(set(records), {"101"})
            self.assertEqual(resumed_stats["missing_pmids"], ["102"])
            self.assertEqual(resumed_stats["resumed_batches"], 1)


if __name__ == "__main__":
    unittest.main()
