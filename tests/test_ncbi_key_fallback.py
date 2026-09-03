from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stdout
from unittest import mock

from Bio import Entrez

from scripts import monthly_evidence_update as monthly


class Http400(RuntimeError):
    code = 400


class Http503(RuntimeError):
    code = 503


class ReadableHandle:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return b"<article/>"


class NcbiKeyFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original = (
            monthly._ENTREZ_VALIDATED_KEY_DIGEST,
            monthly._ENTREZ_REJECTED_KEY_DIGEST,
            Entrez.email,
            Entrez.api_key,
        )
        monthly._ENTREZ_VALIDATED_KEY_DIGEST = None
        monthly._ENTREZ_REJECTED_KEY_DIGEST = None

    def tearDown(self) -> None:
        (
            monthly._ENTREZ_VALIDATED_KEY_DIGEST,
            monthly._ENTREZ_REJECTED_KEY_DIGEST,
            Entrez.email,
            Entrez.api_key,
        ) = self.original

    def test_http_400_is_validated_and_warned_only_once_per_process(self) -> None:
        calls = 0

        def rejected_esearch(**_kwargs):
            nonlocal calls
            calls += 1
            raise Http400("HTTP 400 invalid api key")

        output = io.StringIO()
        environment = {
            "NCBI_EMAIL": "review@example.org",
            "NCBI_API_KEY": "rejected-secret",
            "MONTHLY_REQUIRE_VALID_NCBI_KEY": "false",
        }
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(monthly, "load_runtime_environment"),
            mock.patch.object(monthly, "configure_ncbi_socket_timeout"),
            mock.patch.object(Entrez, "esearch", side_effect=rejected_esearch),
            mock.patch.object(monthly.NCBI_RATE_LIMITER, "wait"),
            redirect_stdout(output),
        ):
            self.assertEqual(monthly.configure_entrez(), "rejected_http_400")
            self.assertEqual(monthly.configure_entrez(), "rejected_http_400")

        self.assertEqual(calls, 1)
        self.assertIsNone(Entrez.api_key)
        self.assertEqual(output.getvalue().count("NCBI_API_KEY was rejected"), 1)
        self.assertEqual(
            monthly.NCBI_RATE_LIMITER.minimum_interval_seconds,
            monthly.NCBI_PUBLIC_MIN_INTERVAL_SECONDS,
        )

    def test_keyed_efetch_400_retries_once_without_key(self) -> None:
        attempts = []

        def efetch(**_kwargs):
            attempts.append(Entrez.api_key)
            if len(attempts) == 1:
                raise Http400("HTTP 400 invalid api key")
            return ReadableHandle()

        Entrez.api_key = "rejected-secret"
        with (
            mock.patch.object(Entrez, "efetch", side_effect=efetch),
            mock.patch.object(monthly.NCBI_RATE_LIMITER, "wait"),
            redirect_stdout(io.StringIO()),
        ):
            body, requests = monthly.fetch_pmc_full_text("PMC1")
        self.assertEqual(body, b"<article/>")
        self.assertEqual(requests, 2)
        self.assertEqual(attempts, ["rejected-secret", None])

    def test_pubmed_metadata_efetch_400_retries_once_without_key(self) -> None:
        attempts = []

        def efetch(**_kwargs):
            attempts.append(Entrez.api_key)
            if len(attempts) == 1:
                raise Http400("HTTP 400 invalid api key")
            return ReadableHandle()

        Entrez.api_key = "rejected-secret"
        with (
            mock.patch.object(Entrez, "efetch", side_effect=efetch),
            mock.patch.object(Entrez, "read", return_value={}),
            mock.patch.object(monthly.NCBI_RATE_LIMITER, "wait"),
            redirect_stdout(io.StringIO()),
        ):
            records, requests = monthly._entrez_fetch_batch(["1"])
        self.assertEqual(records, {})
        self.assertEqual(requests, 2)
        self.assertEqual(attempts, ["rejected-secret", None])

    def test_failed_public_retry_is_not_retried(self) -> None:
        attempts = []

        def efetch(**_kwargs):
            attempts.append(Entrez.api_key)
            if len(attempts) == 1:
                raise Http400("HTTP 400 invalid api key")
            raise Http503("HTTP 503 public endpoint unavailable")

        Entrez.api_key = "rejected-secret"
        with (
            mock.patch.object(Entrez, "efetch", side_effect=efetch),
            mock.patch.object(monthly.NCBI_RATE_LIMITER, "wait"),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(
                monthly.PmcSourceFetchError, r"2 request\(s\)"
            ):
                monthly.fetch_pmc_full_text("PMC1")
        self.assertEqual(attempts, ["rejected-secret", None])

    def test_strict_mode_never_falls_back_to_public_endpoint(self) -> None:
        attempts = []

        def efetch(**_kwargs):
            attempts.append(Entrez.api_key)
            raise Http400("HTTP 400 invalid api key")

        Entrez.api_key = "rejected-secret"
        with (
            mock.patch.dict(
                os.environ,
                {"MONTHLY_REQUIRE_VALID_NCBI_KEY": "true"},
                clear=True,
            ),
            mock.patch.object(Entrez, "efetch", side_effect=efetch),
            mock.patch.object(monthly.NCBI_RATE_LIMITER, "wait"),
        ):
            with self.assertRaises(monthly.PmcSourceFetchError):
                monthly.fetch_pmc_full_text("PMC1")
        self.assertEqual(attempts, ["rejected-secret"])
        self.assertEqual(Entrez.api_key, "rejected-secret")

    def test_public_request_starts_are_spaced_conservatively(self) -> None:
        clock = mock.Mock(side_effect=[1.0, 1.1, 1.37])
        sleeper = mock.Mock()
        limiter = monthly.NcbiRateLimiter(clock=clock, sleeper=sleeper)
        limiter.configure(keyed=False)
        limiter.wait()
        limiter.wait()
        sleeper.assert_called_once()
        self.assertAlmostEqual(sleeper.call_args.args[0], 0.27)


if __name__ == "__main__":
    unittest.main()
