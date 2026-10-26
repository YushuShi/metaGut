"""Offline financial receipt checks, including scientifically invalid replies."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from scripts import ibd_astra_costs as costs
from scripts import nonmalignant_reconciliation as reconciliation
from scripts import run_ibd_extension as ibd
from scripts import run_nonmalignant_extension as runner


class Usage:
    def model_dump(self):
        return {"prompt_tokens": 1000, "completion_tokens": 200,
                "prompt_tokens_details": {"cached_tokens": 100},
                "completion_tokens_details": {"reasoning_tokens": 150}}


def request(stage="abstract"):
    return {"model": "gpt-6-astra", "stage": stage,
            "article": {"exposure": "Fiber", "context_id": "123|Fiber|IBD"},
            "response_schema": {"type": "object"}}


class AstraCostsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.run = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def transport(self, *, content='{"decision":"include"}', model="gpt-6-astra",
                  effort="xhigh", charge="0.125", parse_error=False, create_error=False):
        response = SimpleNamespace(model=model, id="response-123", usage=Usage(),
            reasoning_effort=effort, choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        parse = Mock(side_effect=RuntimeError("Invalid response") if parse_error else None,
                     return_value=response)
        headers = {"x-litellm-response-cost": charge, "authorization": "never-save-this"}
        raw = SimpleNamespace(headers=headers, parse=parse)
        create = Mock(side_effect=RuntimeError("Transport unavailable") if create_error else None,
                      return_value=raw)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=create))))
        self.client_options = Mock(return_value=client)
        comparison = SimpleNamespace(_configure_client=Mock(return_value=SimpleNamespace(
            with_options=self.client_options)))
        with runner.campaign_profile(ibd.PROFILE):
            operation = runner.astra_transport(comparison, run=self.run)
        return operation, create

    def execute(self, operation, payload=None):
        payload = payload or request()
        return reconciliation._cached_operation(
            self.run / "reconciliation" / "astra" / "context" / payload["stage"],
            payload, operation, lambda value: value["result"], False)

    def test_new_gateway_charge_is_authoritative_and_not_counted_twice(self):
        operation, create = self.transport()
        self.execute(operation)
        self.execute(operation)
        rows = costs.collect_astra_costs(self.run)
        self.assertEqual(create.call_count, 1)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["exposure"], "Fiber")
        self.assertEqual(row["stage"], "astra_abstract")
        self.assertEqual(row["effective_cost_usd"], 0.125)
        self.assertAlmostEqual(row["calculated_cost_usd"], 0.0191)
        self.assertEqual(row["cost_source"], "gateway_reported")
        self.assertEqual(row["reasoning_tokens"], 150)
        self.assertEqual(len(row["source_paths"]), 2)
        self.assertTrue(create.call_args.kwargs["reasoning_effort"] == "xhigh")
        self.client_options.assert_called_once_with(max_retries=0, timeout=600)
        for path in (self.run / "reconciliation" / "astra_cost_receipts").glob("*/*.json"):
            self.assertNotIn("never-save-this", path.read_text())

    def test_invalid_json_wrong_model_and_wrong_effort_still_preserve_charge(self):
        for options in ({"content": "invalid JSON"}, {"model": "another-model"}, {"effort": "medium"}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as temporary:
                self.run = Path(temporary)
                operation, create = self.transport(**options)
                with self.assertRaises(reconciliation.OperationalError):
                    self.execute(operation)
                rows = costs.collect_astra_costs(self.run)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["effective_cost_usd"], 0.125)
                self.assertEqual(rows[0]["scientific_status"], "failed")
                self.assertEqual(create.call_count, 1)

    def test_unparseable_response_preserves_header_charge(self):
        operation, _ = self.transport(parse_error=True, charge="0.25")
        with self.assertRaises(reconciliation.OperationalError):
            self.execute(operation)
        row = costs.collect_astra_costs(self.run)[0]
        self.assertEqual(row["effective_cost_usd"], 0.25)
        self.assertFalse(row["token_usage_available"])

    def test_unknown_transport_billing_is_unavailable_not_zero(self):
        operation, _ = self.transport(create_error=True)
        with self.assertRaises(reconciliation.OperationalError):
            self.execute(operation)
        rows = costs.collect_astra_costs(self.run)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["effective_cost_usd"])
        self.assertEqual(rows[0]["billing_status"], "unknown")

    def test_old_native_receipts_are_estimated_and_source_calls_are_excluded(self):
        for stage in ("abstract", "full_text"):
            self.execute(lambda value: {"result": {"decision": "include"}, "model": "gpt-6-astra",
                "response_id": stage, "usage": Usage().model_dump()}, request(stage))
        payload = {"article": {"exposure": "Fiber"}, "version": "source"}
        reconciliation._cached_operation(self.run / "reconciliation" / "astra" / "context" / "source",
            payload, lambda value: {"source": "PMC"}, lambda value: value, False)
        rows = costs.collect_astra_costs(self.run)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["cost_source"] == "published_rate_estimate" for row in rows))
        self.assertAlmostEqual(sum(row["effective_cost_usd"] for row in rows), 0.0382)

    def test_partial_old_usage_does_not_claim_complete_estimated_spend(self):
        self.execute(lambda value: {"result": {}, "model": "gpt-6-astra", "usage": {"output_tokens": 123}})
        row = costs.collect_astra_costs(self.run)[0]
        self.assertFalse(row["token_usage_available"])
        self.assertIsNone(row["effective_cost_usd"])
        self.assertEqual(row["output_tokens"], 123)

    def test_zero_gateway_charge_is_authoritative(self):
        operation, _ = self.transport(charge="0")
        self.execute(operation)
        row = costs.collect_astra_costs(self.run)[0]
        self.assertEqual(row["effective_cost_usd"], 0)
        self.assertEqual(row["cost_source"], "gateway_reported")

    def test_multiple_actual_gateway_calls_are_preserved_for_one_native_operation(self):
        operation, create = self.transport()

        def twice(payload):
            operation(payload)
            return operation(payload)

        self.execute(twice)
        rows = costs.collect_astra_costs(self.run)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row["effective_cost_usd"] for row in rows), 0.25)

    def test_copied_financial_receipt_does_not_count_as_another_call(self):
        operation, _ = self.transport()
        self.execute(operation)
        path = next((self.run / "reconciliation" / "astra_cost_receipts").glob("*/*.json"))
        path.with_name("copy.json").write_bytes(path.read_bytes())
        rows = costs.collect_astra_costs(self.run)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["effective_cost_usd"], 0.125)

    def test_legacy_default_transport_stays_unchanged(self):
        response = SimpleNamespace(model="gpt-6-astra", id="response", usage=Usage(),
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"decision":"include"}'))])
        create = Mock(return_value=response)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        comparison = SimpleNamespace(_configure_client=Mock(return_value=SimpleNamespace(
            with_options=Mock(return_value=client))))
        result = runner.astra_transport(comparison, run=self.run)(request())
        comparison._configure_client.return_value.with_options.assert_called_once_with(max_retries=0, timeout=180)
        self.assertEqual(set(result), {"result", "model", "response_id", "usage"})
        self.assertNotIn("reasoning_effort", create.call_args.kwargs)
        self.assertFalse((self.run / "reconciliation" / "astra_cost_receipts").exists())

    def test_cost_receipt_tampering_is_rejected(self):
        operation, _ = self.transport()
        self.execute(operation)
        path = next((self.run / "reconciliation" / "astra_cost_receipts").glob("*/*.json"))
        packet = costs._read(path)
        packet["gateway_reported_cost_usd"] = 999
        path.write_text(__import__("json").dumps(packet))
        with self.assertRaisesRegex(RuntimeError, "receipt digest changed"):
            costs.collect_astra_costs(self.run)


if __name__ == "__main__":
    unittest.main()
