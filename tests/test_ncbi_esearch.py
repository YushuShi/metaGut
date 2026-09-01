import concurrent.futures
import copy
import json
import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from scripts import monthly_evidence_update as monthly


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeHandle:
    def __init__(self, payload=None):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class NcbiRateLimiterTests(unittest.TestCase):
    def test_ncbi_socket_timeout_is_bounded_and_configurable(self):
        with patch.dict(
            monthly.os.environ, {"NCBI_REQUEST_TIMEOUT_SECONDS": "45"}
        ), patch.object(monthly.socket, "setdefaulttimeout") as set_timeout:
            configured = monthly.configure_ncbi_socket_timeout()

        self.assertEqual(configured, 45.0)
        set_timeout.assert_called_once_with(45.0)

    def test_keyed_and_public_spacing_share_request_history(self):
        clock = FakeClock()
        limiter = monthly.NcbiRateLimiter(
            clock=clock.monotonic, sleeper=clock.sleep
        )
        limiter.configure(keyed=True)
        starts = [limiter.wait() for _ in range(3)]
        for actual, expected in zip(starts, [100.0, 100.1, 100.2]):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(limiter.minimum_interval_seconds, 0.1)

        limiter.configure(keyed=False)
        public_start = limiter.wait()
        self.assertAlmostEqual(public_start, 100.57)
        self.assertEqual(limiter.minimum_interval_seconds, 0.37)

    def test_concurrent_callers_receive_globally_spaced_starts(self):
        clock = FakeClock()
        limiter = monthly.NcbiRateLimiter(
            clock=clock.monotonic, sleeper=clock.sleep
        )
        limiter.configure(keyed=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            starts = sorted(executor.map(lambda _value: limiter.wait(), range(5)))
        for previous, current in zip(starts, starts[1:]):
            self.assertGreaterEqual(round(current - previous, 9), 0.1)

    def test_rejected_key_switches_shared_limiter_to_public_mode(self):
        environment = {
            "NCBI_EMAIL": "test@example.org",
            "NCBI_API_KEY": "rejected-test-key",
        }

        def reject_key(**_kwargs):
            self.assertEqual(monthly.Entrez.max_tries, 1)
            raise RuntimeError("HTTP 400")

        with patch.object(monthly, "load_runtime_environment"), patch.dict(
            os.environ, environment, clear=True
        ), patch.object(monthly.Entrez, "email", None), patch.object(
            monthly.Entrez, "api_key", None
        ), patch.object(
            monthly.Entrez, "max_tries", 3
        ), patch.object(
            monthly.NCBI_RATE_LIMITER, "configure"
        ) as configure, patch.object(
            monthly.NCBI_RATE_LIMITER, "wait"
        ) as wait, patch.object(
            monthly.Entrez, "esearch", side_effect=reject_key
        ):
            status = monthly.configure_entrez()

        self.assertEqual(status, "rejected_http_400")
        self.assertEqual(monthly.Entrez.max_tries, 3)
        self.assertEqual(configure.call_args_list, [call(keyed=True), call(keyed=False)])
        wait.assert_called_once_with()

    def test_api_key_validation_retries_runtime_wrapped_502(self):
        environment = {
            "NCBI_EMAIL": "test@example.org",
            "NCBI_API_KEY": "working-test-key",
        }
        backend_502 = RuntimeError(
            "Search Backend failed: Pubmed 2.0 search API: "
            "HTTP request returned 502 status."
        )
        with patch.object(monthly, "load_runtime_environment"), patch.dict(
            os.environ, environment, clear=True
        ), patch.object(monthly.Entrez, "email", None), patch.object(
            monthly.Entrez, "api_key", None
        ), patch.object(
            monthly.Entrez, "max_tries", 3
        ), patch.object(
            monthly.NCBI_RATE_LIMITER, "configure"
        ), patch.object(
            monthly.NCBI_RATE_LIMITER, "wait"
        ) as wait, patch.object(
            monthly.Entrez,
            "esearch",
            side_effect=[backend_502, FakeHandle({"Count": "0", "IdList": []})],
        ) as esearch, patch.object(
            monthly.Entrez, "read", side_effect=lambda handle: handle.payload
        ), patch.object(monthly.time, "sleep") as sleep:
            status = monthly.configure_entrez()

        self.assertEqual(status, "working")
        self.assertEqual(esearch.call_count, 2)
        self.assertEqual(wait.call_count, 2)
        sleep.assert_called_once_with(1)


class PubMedPaginationTests(unittest.TestCase):
    def test_runtime_wrapped_502_retries_but_http_400_stops(self):
        backend_502 = RuntimeError(
            "Search Backend failed: Pubmed 2.0 search API: "
            "HTTP request returned 502 status."
        )
        with patch.object(
            monthly.NCBI_RATE_LIMITER, "wait"
        ) as wait, patch.object(
            monthly.Entrez,
            "esearch",
            side_effect=[
                backend_502,
                backend_502,
                FakeHandle({"Count": "1", "IdList": ["123"]}),
            ],
        ) as esearch, patch.object(
            monthly.Entrez, "read", side_effect=lambda handle: handle.payload
        ), patch.object(monthly.time, "sleep") as sleep:
            record, requests = monthly._entrez_search_page(
                "query",
                date(2026, 1, 1),
                date(2026, 1, 1),
                retstart=0,
                retmax=monthly.ESEARCH_PAGE_SIZE,
            )
        self.assertEqual(record["IdList"], ["123"])
        self.assertEqual(requests, 3)
        self.assertEqual(esearch.call_count, 3)
        self.assertEqual(wait.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

        with patch.object(
            monthly.NCBI_RATE_LIMITER, "wait"
        ) as wait, patch.object(
            monthly.Entrez,
            "esearch",
            side_effect=RuntimeError("HTTP request returned 400 status."),
        ) as esearch, patch.object(monthly.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "after 1 request"):
                monthly._entrez_search_page(
                    "bad query",
                    date(2026, 1, 1),
                    date(2026, 1, 1),
                    retstart=0,
                    retmax=monthly.ESEARCH_PAGE_SIZE,
                )
        self.assertEqual(esearch.call_count, 1)
        self.assertEqual(wait.call_count, 1)
        sleep.assert_not_called()

    def test_efetch_counts_failed_attempts_and_stops_on_http_400(self):
        backend_502 = RuntimeError("HTTP request returned 502 status.")
        payload = {"PubmedArticle": [], "PubmedBookArticle": []}
        with patch.object(
            monthly.NCBI_RATE_LIMITER, "wait"
        ) as wait, patch.object(
            monthly.Entrez,
            "efetch",
            side_effect=[backend_502, FakeHandle(payload)],
        ) as efetch, patch.object(
            monthly.Entrez, "read", side_effect=lambda handle: handle.payload
        ), patch.object(monthly.time, "sleep") as sleep:
            records, requests = monthly._entrez_fetch_batch(["1"])
        self.assertEqual(records, {})
        self.assertEqual(requests, 2)
        self.assertEqual(efetch.call_count, 2)
        self.assertEqual(wait.call_count, 2)
        sleep.assert_called_once_with(1)

        with patch.object(
            monthly.NCBI_RATE_LIMITER, "wait"
        ) as wait, patch.object(
            monthly.Entrez,
            "efetch",
            side_effect=RuntimeError("HTTP request returned 400 status."),
        ) as efetch, patch.object(monthly.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "after 1 request"):
                monthly._entrez_fetch_batch(["1"])
        self.assertEqual(efetch.call_count, 1)
        self.assertEqual(wait.call_count, 1)
        sleep.assert_not_called()

    def test_pmc_fetch_reports_retry_attempt_count(self):
        class BytesHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"<article>complete text</article>"

        with patch.object(
            monthly.NCBI_RATE_LIMITER, "wait"
        ) as wait, patch.object(
            monthly.Entrez,
            "efetch",
            side_effect=[
                RuntimeError("HTTP request returned 502 status."),
                BytesHandle(),
            ],
        ) as efetch, patch.object(monthly.time, "sleep") as sleep:
            payload, requests = monthly.fetch_pmc_full_text("PMC123")
        self.assertEqual(payload, b"<article>complete text</article>")
        self.assertEqual(requests, 2)
        self.assertEqual(efetch.call_count, 2)
        self.assertEqual(wait.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_all_history_uses_thirteen_fixed_non_overlapping_periods(self):
        calls = []

        def empty_page(_query, start, end, *, retstart, retmax):
            calls.append((start.isoformat(), end.isoformat(), retstart, retmax))
            return {"Count": "0", "IdList": []}, 1

        with patch.object(
            monthly, "_entrez_search_page", side_effect=empty_page
        ):
            pmids, requests, audit = monthly.entrez_search(
                "query", "1900-01-01", "2026-08-16"
            )

        self.assertEqual(pmids, [])
        self.assertEqual(requests, 13)
        periods = audit["search_periods"]
        self.assertEqual(len(periods), 13)
        self.assertEqual(calls[0][:2], ("1900-01-01", "1909-12-31"))
        self.assertEqual(calls[1][:2], ("1910-01-01", "1919-12-31"))
        self.assertEqual(calls[-1][:2], ("2020-01-01", "2026-08-16"))
        for previous, current in zip(periods, periods[1:]):
            previous_end = date.fromisoformat(previous["period_end"])
            current_start = date.fromisoformat(current["period_start"])
            self.assertEqual(current_start, previous_end + monthly.timedelta(days=1))
        self.assertEqual(audit["total_period_reported_matches"], 0)
        self.assertEqual(audit["total_period_retrieved_matches"], 0)
        self.assertEqual(audit["unique_pmid_count"], 0)
        self.assertEqual(audit["cross_period_duplicate_occurrences"], 0)
        self.assertEqual(audit["cross_period_duplicate_pmids"], [])
        self.assertEqual(audit["cross_period_duplicate_counts"], {})

    def test_fixed_periods_clip_requested_first_and_last_decades(self):
        periods = monthly.fixed_pubmed_search_periods(
            date(1905, 6, 1), date(1921, 3, 4)
        )
        self.assertEqual(
            periods,
            [
                (date(1905, 6, 1), date(1909, 12, 31)),
                (date(1910, 1, 1), date(1919, 12, 31)),
                (date(1920, 1, 1), date(1921, 3, 4)),
            ],
        )

    def test_complete_multi_page_search_uses_retstart_and_counts_requests(self):
        calls = []

        def page(_query, start, end, *, retstart, retmax):
            calls.append((start, end, retstart, retmax))
            ids = {
                0: ["1", "2"],
                2: ["3", "4"],
                4: ["5"],
            }[retstart]
            return {"Count": "5", "IdList": ids}, 1

        with patch.object(monthly, "ESEARCH_PAGE_SIZE", 2), patch.object(
            monthly, "_entrez_search_page", side_effect=page
        ):
            pmids, requests, audit = monthly.entrez_search(
                "query", "2026-01-01", "2026-01-31"
            )

        self.assertEqual(pmids, ["1", "2", "3", "4", "5"])
        self.assertEqual(requests, 3)
        self.assertEqual([item[2] for item in calls], [0, 2, 4])
        self.assertEqual([item[3] for item in calls], [2, 2, 1])
        self.assertEqual(len(audit["search_periods"]), 1)
        self.assertEqual(audit["search_periods"][0]["reported_count"], 5)
        self.assertEqual(audit["search_periods"][0]["esearch_requests"], 3)

    def test_zero_results_use_exactly_one_request(self):
        with patch.object(
            monthly,
            "_entrez_search_page",
            return_value=({"Count": "0", "IdList": []}, 1),
        ) as page:
            pmids, requests, audit = monthly.entrez_search(
                "query", "2026-01-01", "2026-01-01"
            )
        self.assertEqual(pmids, [])
        self.assertEqual(requests, 1)
        self.assertEqual(audit["search_periods"][0]["reported_count"], 0)
        page.assert_called_once()

    def test_exact_pubmed_uid_limit_is_fully_retrieved(self):
        calls = []

        def page(_query, _start, _end, *, retstart, retmax):
            calls.append((retstart, retmax))
            ids = ["1", "2"] if retstart == 0 else ["3", "4"]
            return {"Count": "4", "IdList": ids}, 1

        with patch.object(monthly, "ESEARCH_PAGE_SIZE", 2), patch.object(
            monthly, "PUBMED_ESEARCH_UID_LIMIT", 4
        ), patch.object(monthly, "_entrez_search_page", side_effect=page):
            pmids, requests, _ = monthly.entrez_search(
                "query", "2026-01-01", "2026-01-01"
            )
        self.assertEqual(pmids, ["1", "2", "3", "4"])
        self.assertEqual(requests, 2)
        self.assertEqual(calls, [(0, 2), (2, 2)])

    def test_oversized_range_is_split_by_date_before_pubmed_uid_limit(self):
        calls = []

        def page(_query, start, end, *, retstart, retmax):
            calls.append((start.isoformat(), end.isoformat(), retstart, retmax))
            if start != end:
                return {"Count": "6", "IdList": ["1", "2"]}, 1
            if start == date(2026, 1, 1):
                ids = ["1", "2"] if retstart == 0 else ["3"]
            else:
                ids = ["4", "5"] if retstart == 0 else ["6"]
            return {"Count": "3", "IdList": ids}, 1

        with patch.object(monthly, "ESEARCH_PAGE_SIZE", 2), patch.object(
            monthly, "PUBMED_ESEARCH_UID_LIMIT", 4
        ), patch.object(monthly, "_entrez_search_page", side_effect=page):
            pmids, requests, audit = monthly.entrez_search(
                "query", "2026-01-01", "2026-01-02"
            )

        self.assertEqual(pmids, ["1", "2", "3", "4", "5", "6"])
        self.assertEqual(requests, 5)
        period = audit["search_periods"][0]
        self.assertTrue(period["recursive_split_required"])
        self.assertEqual(
            sum(
                item["direct_esearch_requests"]
                for item in period["recursive_windows"]
            ),
            5,
        )
        self.assertEqual(
            [(start, end, offset) for start, end, offset, _ in calls],
            [
                ("2026-01-01", "2026-01-02", 0),
                ("2026-01-01", "2026-01-01", 0),
                ("2026-01-01", "2026-01-01", 2),
                ("2026-01-02", "2026-01-02", 0),
                ("2026-01-02", "2026-01-02", 2),
            ],
        )

    def test_single_day_over_uid_limit_fails_loudly(self):
        with patch.object(monthly, "PUBMED_ESEARCH_UID_LIMIT", 4), patch.object(
            monthly,
            "_entrez_search_page",
            return_value=({"Count": "5", "IdList": ["1", "2"]}, 1),
        ):
            with self.assertRaisesRegex(RuntimeError, "Refusing to silently truncate"):
                monthly.entrez_search("query", "2026-01-01", "2026-01-01")

    def test_recursive_children_must_contain_parent_probe_ids(self):
        def page(_query, start, end, *, retstart, retmax):
            if start != end:
                return {"Count": "4", "IdList": ["99", "2"]}, 1
            ids = ["1", "2"] if start == date(2026, 1, 1) else ["3", "4"]
            return {"Count": "2", "IdList": ids}, 1

        with patch.object(monthly, "PUBMED_ESEARCH_UID_LIMIT", 3), patch.object(
            monthly, "_entrez_search_page", side_effect=page
        ):
            with self.assertRaisesRegex(RuntimeError, "parent page"):
                monthly.entrez_search("query", "2026-01-01", "2026-01-02")

    def test_recursive_child_overlap_is_deduplicated_and_audited(self):
        def page(_query, start, end, *, retstart, retmax):
            self.assertEqual(retstart, 0)
            if start != end:
                return {"Count": "4", "IdList": ["1", "2"]}, 1
            ids = ["1", "2", "3"] if start.day == 1 else ["3", "4"]
            return {"Count": str(len(ids)), "IdList": ids}, 1

        with patch.object(monthly, "PUBMED_ESEARCH_UID_LIMIT", 3), patch.object(
            monthly, "_entrez_search_page", side_effect=page
        ):
            pmids, requests, audit = monthly.entrez_search(
                "query", "2026-01-01", "2026-01-02"
            )
            expected = monthly.pubmed_search_period_manifest(
                [(date(2026, 1, 1), date(2026, 1, 2))]
            )
            validated = monthly.validated_search_period_audit(
                audit["search_periods"], expected
            )

        self.assertEqual(pmids, ["1", "2", "3", "4"])
        self.assertEqual(requests, 3)
        root = audit["search_periods"][0]["recursive_windows"][0]
        self.assertEqual(root["child_window_reported_matches"], 5)
        self.assertEqual(root["cross_child_duplicate_occurrences"], 1)
        self.assertEqual(root["cross_child_duplicate_pmids"], ["3"])
        self.assertEqual(root["cross_child_duplicate_counts"], {"3": 2})
        self.assertIsNotNone(validated)

    def test_duplicate_pmid_across_fixed_periods_is_deduplicated_and_audited(self):
        def page(_query, start, _end, *, retstart, retmax):
            self.assertEqual(retstart, 0)
            self.assertEqual(retmax, monthly.ESEARCH_PAGE_SIZE)
            ids = ["1", "2"] if start.year == 1900 else ["1", "3"]
            return {"Count": "2", "IdList": ids}, 1

        with patch.object(monthly, "_entrez_search_page", side_effect=page):
            pmids, requests, audit = monthly.entrez_search(
                "query", "1900-01-01", "1919-12-31"
            )

        self.assertEqual(pmids, ["1", "2", "3"])
        self.assertEqual(requests, 2)
        self.assertEqual(audit["total_period_reported_matches"], 4)
        self.assertEqual(audit["total_period_retrieved_matches"], 4)
        self.assertEqual(audit["unique_pmid_count"], 3)
        self.assertEqual(audit["cross_period_duplicate_occurrences"], 1)
        self.assertEqual(audit["cross_period_duplicate_pmids"], ["1"])
        self.assertEqual(audit["cross_period_duplicate_counts"], {"1": 2})

    def test_cross_period_duplicate_counts_use_numeric_order_and_extra_occurrences(self):
        def page(_query, start, _end, *, retstart, retmax):
            self.assertEqual(retstart, 0)
            ids_by_year = {
                1900: ["2", "10", "20"],
                1910: ["2", "10", "30"],
                1920: ["2", "40"],
            }
            ids = ids_by_year[start.year]
            return {"Count": str(len(ids)), "IdList": ids}, 1

        with patch.object(monthly, "_entrez_search_page", side_effect=page):
            pmids, _, audit = monthly.entrez_search(
                "query", "1900-01-01", "1929-12-31"
            )

        self.assertEqual(pmids, ["2", "10", "20", "30", "40"])
        self.assertEqual(audit["total_period_reported_matches"], 8)
        self.assertEqual(audit["unique_pmid_count"], 5)
        self.assertEqual(audit["cross_period_duplicate_occurrences"], 3)
        self.assertEqual(audit["cross_period_duplicate_pmids"], ["2", "10"])
        self.assertEqual(
            audit["cross_period_duplicate_counts"], {"2": 3, "10": 2}
        )

    def test_unbounded_history_adds_one_pre_1900_catchall_period(self):
        periods = monthly.fixed_pubmed_search_periods(
            date(1, 1, 1), date(1900, 1, 1)
        )
        self.assertEqual(
            periods,
            [
                (date(1, 1, 1), date(1899, 12, 31)),
                (date(1900, 1, 1), date(1900, 1, 1)),
            ],
        )
        with self.assertRaisesRegex(ValueError, "must not be after"):
            monthly.entrez_search("query", "2026-02-01", "2026-01-01")

    def test_count_change_or_duplicate_page_cannot_be_checkpointed(self):
        changing = [
            ({"Count": "3", "IdList": ["1", "2"]}, 1),
            ({"Count": "4", "IdList": ["3"]}, 1),
        ]
        with patch.object(monthly, "ESEARCH_PAGE_SIZE", 2), patch.object(
            monthly, "_entrez_search_page", side_effect=changing
        ):
            with self.assertRaisesRegex(RuntimeError, "Count changed"):
                monthly.entrez_search("query", "2026-01-01", "2026-01-01")

        duplicate = [
            ({"Count": "3", "IdList": ["1", "2"]}, 1),
            ({"Count": "3", "IdList": ["2"]}, 1),
        ]
        with patch.object(monthly, "ESEARCH_PAGE_SIZE", 2), patch.object(
            monthly, "_entrez_search_page", side_effect=duplicate
        ):
            with self.assertRaisesRegex(RuntimeError, "2 unique PMIDs"):
                monthly.entrez_search("query", "2026-01-01", "2026-01-01")

    def test_each_retry_reacquires_shared_rate_limiter(self):
        handle = FakeHandle({"Count": "0", "IdList": []})
        with patch.object(monthly.NCBI_RATE_LIMITER, "wait") as wait, patch.object(
            monthly.Entrez,
            "esearch",
            side_effect=[TimeoutError("temporary"), handle],
        ) as esearch, patch.object(
            monthly.Entrez, "read", side_effect=lambda value: value.payload
        ), patch.object(monthly.time, "sleep"):
            record, request_count = monthly._entrez_search_page(
                "query",
                date(2026, 1, 1),
                date(2026, 1, 2),
                retstart=5,
                retmax=5,
            )

        self.assertEqual(record["Count"], "0")
        self.assertEqual(request_count, 2)
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(esearch.call_count, 2)
        self.assertEqual(
            [item.kwargs["retstart"] for item in esearch.call_args_list], [5, 5]
        )

    def test_pubmed_efetch_uses_the_same_limiter(self):
        handle = FakeHandle({"PubmedArticle": [], "PubmedBookArticle": []})
        with patch.object(monthly.NCBI_RATE_LIMITER, "wait") as wait, patch.object(
            monthly.Entrez, "efetch", return_value=handle
        ), patch.object(
            monthly.Entrez, "read", side_effect=lambda value: value.payload
        ):
            with self.assertRaisesRegex(RuntimeError, "omitted requested PMID"):
                monthly.entrez_fetch(["1"])
        wait.assert_called_once_with()


class DiscoveryProgressVersionTests(unittest.TestCase):
    def test_legacy_capped_progress_is_never_reused(self):
        jobs = [("Tomato", "Stomach cancer", "query")]
        fingerprint = monthly.discovery_query_fingerprint(jobs)
        fixed_periods = monthly.pubmed_search_period_manifest(
            monthly.fixed_pubmed_search_periods(
                date(1900, 1, 1), date(2026, 8, 16)
            )
        )
        base = {
            "esearch_protocol_version": monthly.ESEARCH_PROTOCOL_VERSION,
            "publication_date_start": "1900-01-01",
            "publication_date_end": "2026-08-16",
            "exposures": ["Tomato"],
            "cancer_types": ["Stomach cancer"],
            "fixed_search_periods": fixed_periods,
            "query_fingerprint": fingerprint,
            "completed_queries": {},
        }
        self.assertFalse(
            monthly.discovery_progress_is_reusable(
                {**base, "schema_version": 1},
                start_date="1900-01-01",
                end_date="2026-08-16",
                exposures=["Tomato"],
                cancer_types=["Stomach cancer"],
                fixed_search_periods=fixed_periods,
                query_fingerprint=fingerprint,
            )
        )
        for old_protocol in (2, 3):
            with self.subTest(old_protocol=old_protocol):
                self.assertFalse(
                    monthly.discovery_progress_is_reusable(
                        {
                            **base,
                            "schema_version": monthly.DISCOVERY_PROGRESS_SCHEMA_VERSION,
                            "esearch_protocol_version": old_protocol,
                        },
                        start_date="1900-01-01",
                        end_date="2026-08-16",
                        exposures=["Tomato"],
                        cancer_types=["Stomach cancer"],
                        fixed_search_periods=fixed_periods,
                        query_fingerprint=fingerprint,
                    )
                )
        self.assertTrue(
            monthly.discovery_progress_is_reusable(
                {
                    **base,
                    "schema_version": monthly.DISCOVERY_PROGRESS_SCHEMA_VERSION,
                },
                start_date="1900-01-01",
                end_date="2026-08-16",
                exposures=["Tomato"],
                cancer_types=["Stomach cancer"],
                fixed_search_periods=fixed_periods,
                query_fingerprint=fingerprint,
            )
        )

    def test_only_count_verified_current_entries_resume(self):
        jobs = [("Tomato", "Stomach cancer", "query")]
        key = "Tomato|Stomach cancer"
        fixed_periods = [
            {
                "period_label": "2026-2026",
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
            }
        ]
        search_periods = [
            {
                **fixed_periods[0],
                "reported_count": 2,
                "retrieved_count": 2,
                "esearch_requests": 1,
                "recursive_split_required": False,
            }
        ]
        valid = {
            "exposure": "Tomato",
            "cancer": "Stomach cancer",
            "pmids": ["1", "2"],
            "reported_count": 2,
            "retrieved_count": 2,
            "unique_pmid_count": 2,
            "cross_period_duplicate_occurrences": 0,
            "cross_period_duplicate_pmids": [],
            "cross_period_duplicate_counts": {},
            "esearch_requests": 1,
            "pmid_sha256": monthly.pmid_list_sha256(["1", "2"]),
            "search_periods": search_periods,
        }
        self.assertEqual(
            monthly.reusable_discovery_queries(
                {key: valid}, jobs, fixed_periods
            ),
            {key: valid},
        )
        self.assertEqual(
            monthly.reusable_discovery_queries(
                {key: {**valid, "reported_count": 10000}},
                jobs,
                fixed_periods,
            ),
            {},
        )
        self.assertEqual(
            monthly.reusable_discovery_queries(
                {key: {**valid, "pmids": ["1", "1"]}},
                jobs,
                fixed_periods,
            ),
            {},
        )
        self.assertEqual(
            monthly.reusable_discovery_queries(
                {key: {**valid, "search_periods": []}},
                jobs,
                fixed_periods,
            ),
            {},
        )
        old_v3_entry = dict(valid)
        for field in (
            "unique_pmid_count",
            "cross_period_duplicate_occurrences",
            "cross_period_duplicate_pmids",
            "cross_period_duplicate_counts",
        ):
            old_v3_entry.pop(field)
        self.assertEqual(
            monthly.reusable_discovery_queries(
                {key: old_v3_entry}, jobs, fixed_periods
            ),
            {},
        )

    def test_duplicate_bearing_checkpoint_round_trips_and_mutations_fail(self):
        jobs = [("Tomato", "Stomach cancer", "query")]
        key = "Tomato|Stomach cancer"
        fixed_periods = [
            {
                "period_label": "1900-1909",
                "period_start": "1900-01-01",
                "period_end": "1909-12-31",
            },
            {
                "period_label": "1910-1919",
                "period_start": "1910-01-01",
                "period_end": "1919-12-31",
            },
        ]
        search_periods = [
            {
                **period,
                "reported_count": 2,
                "retrieved_count": 2,
                "esearch_requests": 1,
                "recursive_split_required": False,
            }
            for period in fixed_periods
        ]
        valid = {
            "exposure": "Tomato",
            "cancer": "Stomach cancer",
            "pmids": ["1", "2", "3"],
            "reported_count": 4,
            "retrieved_count": 4,
            "unique_pmid_count": 3,
            "cross_period_duplicate_occurrences": 1,
            "cross_period_duplicate_pmids": ["1"],
            "cross_period_duplicate_counts": {"1": 2},
            "esearch_requests": 2,
            "pmid_sha256": monthly.pmid_list_sha256(["1", "2", "3"]),
            "search_periods": search_periods,
        }
        self.assertEqual(
            monthly.reusable_discovery_queries(
                {key: valid}, jobs, fixed_periods
            ),
            {key: valid},
        )

        mutations = {
            "wrong reported total": ("reported_count", 3),
            "wrong retrieved total": ("retrieved_count", 3),
            "wrong unique total": ("unique_pmid_count", 4),
            "wrong duplicate total": ("cross_period_duplicate_occurrences", 0),
            "duplicate list mismatch": ("cross_period_duplicate_pmids", []),
            "duplicate outside union": ("cross_period_duplicate_pmids", ["9"]),
            "count below two": ("cross_period_duplicate_counts", {"1": 1}),
            "count above periods": ("cross_period_duplicate_counts", {"1": 3}),
            "boolean duplicate count": ("cross_period_duplicate_counts", {"1": True}),
            "float duplicate count": ("cross_period_duplicate_counts", {"1": 2.0}),
            "bad digest": ("pmid_sha256", "bad"),
            "string total": ("reported_count", "4"),
            "float total": ("reported_count", 4.0),
            "boolean total": ("reported_count", True),
        }
        for label, (field, replacement) in mutations.items():
            malformed = copy.deepcopy(valid)
            malformed[field] = replacement
            if label == "duplicate outside union":
                malformed["cross_period_duplicate_counts"] = {"9": 2}
            with self.subTest(label=label):
                self.assertEqual(
                    monthly.reusable_discovery_queries(
                        {key: malformed}, jobs, fixed_periods
                    ),
                    {},
                )

        for missing_field in (
            "unique_pmid_count",
            "cross_period_duplicate_occurrences",
            "cross_period_duplicate_pmids",
            "cross_period_duplicate_counts",
        ):
            malformed = copy.deepcopy(valid)
            malformed.pop(missing_field)
            with self.subTest(missing_field=missing_field):
                self.assertEqual(
                    monthly.reusable_discovery_queries(
                        {key: malformed}, jobs, fixed_periods
                    ),
                    {},
                )

    def test_all_history_checkpoint_preserves_all_thirteen_period_audits(self):
        jobs = [("Tomato", "Stomach cancer", "query")]
        key = "Tomato|Stomach cancer"
        fixed_periods = monthly.pubmed_search_period_manifest(
            monthly.fixed_pubmed_search_periods(
                date(1900, 1, 1), date(2026, 8, 16)
            )
        )
        search_periods = [
            {
                **period,
                "reported_count": 0,
                "retrieved_count": 0,
                "esearch_requests": 1,
                "recursive_split_required": False,
            }
            for period in fixed_periods
        ]
        value = {
            "exposure": "Tomato",
            "cancer": "Stomach cancer",
            "pmids": [],
            "reported_count": 0,
            "retrieved_count": 0,
            "unique_pmid_count": 0,
            "cross_period_duplicate_occurrences": 0,
            "cross_period_duplicate_pmids": [],
            "cross_period_duplicate_counts": {},
            "esearch_requests": 13,
            "pmid_sha256": monthly.pmid_list_sha256([]),
            "search_periods": search_periods,
        }
        reusable = monthly.reusable_discovery_queries(
            {key: value}, jobs, fixed_periods
        )
        self.assertEqual(len(reusable[key]["search_periods"]), 13)
        self.assertEqual(reusable[key]["esearch_requests"], 13)


class DiscoveryDuplicateArtifactTests(unittest.TestCase):
    def test_discovery_audits_raw_period_matches_but_fetches_unique_pmids(self):
        with TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            periods = [
                {
                    "period_label": "1900-1909",
                    "period_start": "1900-01-01",
                    "period_end": "1909-12-31",
                    "reported_count": 2,
                    "retrieved_count": 2,
                    "esearch_requests": 1,
                    "recursive_split_required": False,
                },
                {
                    "period_label": "1910-1919",
                    "period_start": "1910-01-01",
                    "period_end": "1919-12-31",
                    "reported_count": 2,
                    "retrieved_count": 2,
                    "esearch_requests": 1,
                    "recursive_split_required": False,
                },
            ]
            search_result = (
                ["1", "2", "3"],
                2,
                {
                    "search_periods": periods,
                    "total_period_reported_matches": 4,
                    "total_period_retrieved_matches": 4,
                    "unique_pmid_count": 3,
                    "cross_period_duplicate_occurrences": 1,
                    "cross_period_duplicate_pmids": ["1"],
                    "cross_period_duplicate_counts": {"1": 2},
                },
            )
            records = {
                pmid: {
                    "pmid": pmid,
                    "published_date": "1915-01-01",
                    "journal_publication_date": "1915-01-01",
                    "electronic_publication_date": "Unknown",
                }
                for pmid in ("1", "2", "3")
            }
            fetch_stats = {
                "pmid_fingerprint": monthly.pmid_list_sha256(records),
                "total_batches": 1,
                "resumed_batches": 0,
                "executed_batches_this_run": 1,
                "requests_total": 1,
                "requests_this_run": 1,
                "records_retrieved": 3,
                "missing_pmids": [],
            }
            patches = (
                patch.object(
                    monthly, "CANCER_QUERIES", {"Stomach cancer": "query"}
                ),
                patch.object(monthly, "write_protocol_artifacts", return_value={}),
                patch.object(
                    monthly, "exposure_terms", return_value={"Tomato": ["tomato"]}
                ),
                patch.object(
                    monthly,
                    "exposure_excluded_terms",
                    return_value={"Tomato": []},
                ),
                patch.object(monthly, "configure_entrez", return_value="working"),
                patch.object(monthly, "saved_contexts", return_value=set()),
                patch.object(monthly, "entrez_search", return_value=search_result),
                patch.object(
                    monthly,
                    "checkpointed_entrez_fetch",
                    return_value=(records, fetch_stats),
                ),
                patch.object(monthly, "cleanup_efetch_checkpoint"),
                patch.object(monthly, "write_run_cost_report"),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9]:
                packet = monthly.discover(
                    "1900-01-01", "1919-12-31", output_dir
                )

            self.assertEqual(packet["candidate_pmids"], 3)
            self.assertEqual(
                packet["esearch_match_totals"],
                {
                    "total_period_reported_matches": 4,
                    "total_period_retrieved_matches": 4,
                    "sum_query_unique_pmids": 3,
                },
            )
            self.assertEqual(
                packet["cross_period_duplicates"],
                {
                    "queries_with_duplicates": 1,
                    "duplicate_occurrences": 1,
                    "duplicate_pmids": ["1"],
                },
            )
            audit = json.loads(
                (output_dir / "esearch_audit.json").read_text(encoding="utf-8")
            )
            query_audit = audit["queries"]["Tomato|Stomach cancer"]
            self.assertEqual(query_audit["reported_count"], 4)
            self.assertEqual(query_audit["unique_pmid_count"], 3)
            self.assertEqual(query_audit["cross_period_duplicate_occurrences"], 1)
            self.assertEqual(query_audit["cross_period_duplicate_pmids"], ["1"])
            self.assertEqual(query_audit["cross_period_duplicate_counts"], {"1": 2})


if __name__ == "__main__":
    unittest.main()
