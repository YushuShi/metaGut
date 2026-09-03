import json
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly
from scripts import pmc_pdf_contract as pdf_contract
from scripts import screening_contract as contract


def candidate_packet(*, exposure="Tomato", abstract="Human cohort abstract."):
    return {
        "publication_date_start": None,
        "publication_date_end": "2026-08-29",
        "ncbi_requests": {"esearch": 0, "efetch": 0, "total": 0},
        "articles": [
            {
                "pmid": "123",
                "pmcid": "",
                "published_date": "2025-01-02",
                "title": f"{exposure} and stomach cancer",
                "abstract": abstract,
                "authors": ["Example A"],
                "journal": "Example Journal",
                "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
                "candidate_contexts": [
                    {"exposure": exposure, "cancer": "Stomach cancer"}
                ],
            }
        ],
    }


def canonical_extraction(**overrides):
    raw = {
        "effect_size": 0.80,
        "effect_type": "RR",
        "ci_lower": 0.70,
        "ci_upper": 0.92,
        "p_value": 0.01,
        "total_n": 1000,
        "cases": 100,
        "comparison_type": "highest versus lowest intake",
        "comparison_direction": "higher_vs_lower",
        "comparison_group": "highest intake",
        "reference_group": "lowest intake",
        "unit": None,
        "scale": None,
        "adjusted_model": "multivariable-adjusted model",
        "subgroup": None,
        "stratum": None,
        "design": "cohort",
        "timing": "baseline",
        "continent": "Asia",
        "exposure_measurement_type": "dietary_intake",
        "needs_inversion": False,
        "supporting_text": "The fully adjusted estimate compared highest with lowest intake.",
    }
    raw.update(overrides)
    return monthly.normalize_and_apply_inversion(raw)


def moderate_jbi():
    return monthly.normalise_jbi(
        {
            "checklist_type": "cohort",
            "answers": {
                f"q{index}": "Yes" if index <= 7 else "No"
                for index in range(1, 12)
            },
        }
    )


def write_sealed_abstract_pipeline(
    output: Path, *, exposure="Vitamin K1", gated=False
):
    candidates = candidate_packet(exposure=exposure)
    if gated:
        candidates["articles"][0]["pmcid"] = "PMC123"
    monthly.save_json(output / "candidates.json", candidates)
    candidates_sha = monthly.artifact_sha256(output / "candidates.json")
    expected = monthly.candidate_context_map(candidates)
    context_id, candidate = next(iter(expected.items()))
    first_result = {
        key: candidate[key]
        for key in (
            "context_id",
            "exposure",
            "cancer",
            "outcome",
            "catalog_source",
            "direct_search_context",
            "reclassification_roles",
            "approved_target_for_sources",
            "classification_instruction",
        )
    }
    first_result.update(
        {"decision": "PASS", "exclusion_code": None, "reason": "Potentially relevant."}
    )
    first_input = monthly.stage_input_digest(
        "first",
        monthly.configured_screening_model("first"),
        {"candidates_sha256": candidates_sha},
    )
    first = {
        "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
        "model": monthly.configured_screening_model("first"),
        "input_digest": first_input,
        "source_candidates_sha256": candidates_sha,
        "source_candidates": 1,
        "source_contexts": 1,
        "pass": 1,
        "fail": 0,
        "usage": monthly.empty_usage(monthly.configured_screening_model("first")),
        "results": [first_result],
    }
    monthly.seal_stage_packet(
        first,
        stage="first",
        results=[first_result],
        expected_context_ids=[context_id],
    )
    monthly.save_json(output / "first_screen.json", first)
    first_sha = monthly.artifact_sha256(output / "first_screen.json")

    extraction = canonical_extraction()
    jbi = (
        monthly.normalise_jbi(
            {"checklist_type": "cohort", "answers": {"q1": "Yes"}}
        )
        if gated
        else moderate_jbi()
    )
    second_result = {
        **monthly._candidate_final_metadata(candidate),
        "first_screen_reason": first_result["reason"],
        "eligibility": "INCLUDE",
        "exclusion_code": None,
        "reason": "The cohort directly evaluates the requested context.",
        "is_mendelian_randomization": False,
        "abstract_sufficient_for_meta": not gated,
        "abstract_sufficient_before_wald": True,
        "exposure_classification_ambiguous": False,
        "wald_confidence_interval_added_after_second_screen": False,
        "wald_p_value_added_after_second_screen": False,
        "missing_quantitative_fields": [],
        "needs_full_text": gated,
        "extraction": extraction,
        "jbi": jbi,
    }
    second_input = monthly.stage_input_digest(
        "second",
        monthly.configured_screening_model("second"),
        {
            "candidates_sha256": candidates_sha,
            "first_screen_sha256": first_sha,
        },
    )
    second = {
        "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
        "model": monthly.configured_screening_model("second"),
        "input_digest": second_input,
        "source_candidates_sha256": candidates_sha,
        "source_first_screen_sha256": first_sha,
        "source_first_screen_pass": 1,
        "include": 1,
        "exclude": 0,
        "needs_full_text": 1 if gated else 0,
        "pmcid_full_text_candidates": 1 if gated else 0,
        "usage": monthly.empty_usage(monthly.configured_screening_model("second")),
        "results": [second_result],
    }
    monthly.seal_stage_packet(
        second,
        stage="second",
        results=[second_result],
        expected_context_ids=[context_id],
    )
    monthly.validate_second_screen_packet(candidates, first, second)
    monthly.save_json(output / "second_screen.json", second)
    second_sha = monthly.artifact_sha256(output / "second_screen.json")

    if gated:
        return context_id

    full_input = monthly.stage_input_digest(
        "full_text",
        monthly.configured_screening_model("full_text"),
        {"second_screen_sha256": second_sha, "source_manifest": {}},
    )
    full = {
        "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
        "model": monthly.configured_screening_model("full_text"),
        "input_digest": full_input,
        "source_second_screen_sha256": second_sha,
        "source_manifest": {},
        "contexts": 0,
        "status_counts": {},
        "usage": monthly.empty_usage(
            monthly.configured_screening_model("full_text")
        ),
        "results": [],
    }
    monthly.seal_stage_packet(
        full,
        stage="full_text",
        results=[],
        expected_context_ids=[],
    )
    monthly.save_json(output / "full_text_review.json", full)
    return context_id


def finalize_first_fail_pipeline(output: Path, report: Path):
    candidates = candidate_packet(abstract="")
    monthly.save_json(output / "candidates.json", candidates)
    with patch.object(monthly, "load_runtime_environment"), patch.object(
        monthly, "write_run_cost_report"
    ):
        monthly.first_screen(output)
        monthly.second_screen(output)
        monthly.full_text_review(output)
        return monthly.finalize_evidence(output, report)


class StageSemanticContractTests(unittest.TestCase):
    def test_recomputed_packet_digests_cannot_hide_invalid_r1_semantics(self):
        candidates = candidate_packet()
        expected = monthly.candidate_context_map(candidates)
        context_id, candidate = next(iter(expected.items()))
        result = {
            key: candidate[key]
            for key in (
                "context_id",
                "exposure",
                "cancer",
                "outcome",
                "catalog_source",
                "direct_search_context",
                "reclassification_roles",
                "approved_target_for_sources",
                "classification_instruction",
            )
        }
        result.update(
            {
                "decision": "DROP_WITHOUT_VALIDATION",
                "exclusion_code": None,
                "reason": "Forged result.",
            }
        )
        packet = {
            "protocol_version": monthly.SCREENING_PROTOCOL_VERSION,
            "model": monthly.configured_screening_model("first"),
            "input_digest": "a" * 64,
            "usage": monthly.empty_usage(
                monthly.configured_screening_model("first")
            ),
            "results": [result],
        }
        monthly.seal_stage_packet(
            packet,
            stage="first",
            results=[result],
            expected_context_ids=[context_id],
        )
        with self.assertRaisesRegex(RuntimeError, "decision"):
            monthly.validate_first_screen_packet(candidates, packet)

    def test_model_response_is_all_or_nothing_exact_set(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            contract.exact_model_results(
                {"results": [{"context_id": "a"}, {"context_id": "a"}]},
                {"a"},
            )
        with self.assertRaisesRegex(ValueError, "unexpected"):
            contract.exact_model_results(
                {"results": [{"context_id": "a"}, {"context_id": "b"}]},
                {"a"},
            )
        with self.assertRaisesRegex(ValueError, "omitted"):
            contract.exact_model_results({"results": []}, {"a"})

    def test_recomputed_usage_digest_cannot_hide_torn_usage(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            write_sealed_abstract_pipeline(output)
            candidates = monthly.load_json(output / "candidates.json", {})
            first = monthly.load_json(output / "first_screen.json", {})
            second = monthly.load_json(output / "second_screen.json", {})
            second["usage"]["calls"] = 1
            second["usage_digest"] = contract.digest_json(second["usage"])
            second["packet_digest"] = contract.digest_json(
                {key: value for key, value in second.items() if key != "packet_digest"}
            )
            with self.assertRaisesRegex(RuntimeError, "call count"):
                monthly.validate_second_screen_packet(candidates, first, second)


class CompletePmcContractTests(unittest.TestCase):
    def _xml(self, pmcid="PMC123", pmid="123"):
        main_text = "Main article evidence. " * 350
        nested_text = "NESTED RESPONSE MUST NOT APPEAR. " * 350
        return f"""<pmc-articleset><article><front><article-meta>
        <article-id pub-id-type="pmc">{pmcid}</article-id>
        <article-id pub-id-type="pmid">{pmid}</article-id>
        <title-group><article-title>Main title</article-title></title-group>
        </article-meta></front><body><sec><p>{main_text}
        <sub-article><body><p>{nested_text}</p></body></sub-article></p>
        </sec></body></article></pmc-articleset>""".encode()

    def _html(self, pmcid="PMC123", pmid="123", *, narrative=True):
        abstract = "Abstract evidence. " * 350
        main = "Complete methods, results, and discussion evidence. " * 350
        narrative_markup = (
            f"<section id='methods'><h2>Methods</h2><p>{main}</p>"
            f"<p>{main}</p><p>{main}</p></section>"
            if narrative
            else ""
        )
        url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        return f"""<html><head>
        <link rel="canonical" href="{url}">
        <meta name="citation_pmid" content="{pmid}">
        <meta name="citation_title" content="Complete PMC article">
        <meta name="citation_fulltext_html_url" content="{url}">
        </head><body><div class="pmc-article-section"
        data-article-db="pmc" data-article-id="{pmcid}">
        <main id="main-content"><article><section class="body main-article-body">
        <section class="abstract"><h2>Abstract</h2><p>{abstract}</p></section>
        {narrative_markup}<section class="ref-list"><p>{main}</p></section>
        </section></article></main></div></body></html>""".encode()

    def _pdf_link_html(self):
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
        return f"""<html><head>
        <link rel="canonical" href="{url}">
        <meta name="citation_pmid" content="123">
        <meta name="citation_title" content="Complete PMC article">
        <meta name="citation_doi" content="10.1000/example">
        <meta name="citation_fulltext_html_url" content="{url}">
        <meta name="citation_pdf_url"
          content="{url}pdf/article.pdf">
        </head><body><div class="pmc-article-section"
        data-article-id="PMC123"></div></body></html>""".encode()

    @staticmethod
    def _pdf_inspection(encrypted="no"):
        page = "Complete PMC article. " + "Substantive evidence. " * 300
        return {
            "versions": {
                "pdfinfo": pdf_contract.PINNED_POPPLER_VERSION,
                "pdftotext": pdf_contract.PINNED_POPPLER_VERSION,
                "pdfdetach": pdf_contract.PINNED_POPPLER_VERSION,
            },
            "info": {
                "Pages": "2",
                "Encrypted": encrypted,
                "JavaScript": "no",
                "Form": "none",
                "PDF version": "1.4",
            },
            "javascript": "",
            "urls_sha256": "0" * 64,
            "embedded_file_count": 0,
            "pages": [page, "Results and discussion. " * 300],
            "text": page + "\n\n" + "Results and discussion. " * 300,
        }

    def test_passwordless_readable_encrypted_legacy_pdf_is_explicitly_receipted(self):
        pdf_bytes = b"%PDF-1.4\n" + b"x" * 20_000 + b"\n%%EOF"
        with patch.object(
            pdf_contract,
            "inspect_pdf",
            return_value=self._pdf_inspection(
                "yes (print:yes copy:yes change:yes addNotes:yes algorithm:RC4)"
            ),
        ):
            _text, receipt = pdf_contract.validate_and_extract_pmc_pdf(
                self._pdf_link_html(),
                pdf_bytes,
                expected_pmcid="PMC123",
                expected_pmid="123",
                expected_title="Complete PMC article",
                expected_doi="10.1000/example",
            )
        self.assertTrue(receipt["encrypted_but_readable"])
        self.assertFalse(receipt["password_argument_supplied"])
        self.assertEqual(receipt["schema_version"], 2)
        self.assertIn("algorithm:RC4", receipt["pdf_encryption_metadata"])

    def test_readable_pdf_still_rejects_invalid_encryption_or_active_content(self):
        pdf_bytes = b"%PDF-1.4\n" + b"x" * 20_000 + b"\n%%EOF"
        invalid = self._pdf_inspection("unknown")
        with patch.object(pdf_contract, "inspect_pdf", return_value=invalid):
            with self.assertRaisesRegex(
                pdf_contract.PmcPdfContractError, "encryption metadata"
            ):
                pdf_contract.validate_and_extract_pmc_pdf(
                    self._pdf_link_html(),
                    pdf_bytes,
                    expected_pmcid="PMC123",
                    expected_pmid="123",
                    expected_title="Complete PMC article",
                    expected_doi="10.1000/example",
                )
        active = self._pdf_inspection("yes")
        active["javascript"] = "this.print()"
        with patch.object(pdf_contract, "inspect_pdf", return_value=active):
            with self.assertRaisesRegex(
                pdf_contract.PmcPdfContractError, "active/embedded"
            ):
                pdf_contract.validate_and_extract_pmc_pdf(
                    self._pdf_link_html(),
                    pdf_bytes,
                    expected_pmcid="PMC123",
                    expected_pmid="123",
                    expected_title="Complete PMC article",
                    expected_doi="10.1000/example",
                )

    def test_raw_jats_receipt_binds_identity_direct_body_and_bytes(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt = monthly.persist_verified_pmc_source(
                root, pmcid="PMC123", pmid="123", xml_bytes=self._xml()
            )
            loaded = monthly.full_text_source_manifest(root, {"PMC123": "123"})
            self.assertIsNotNone(loaded)
            text, manifest = loaded
            self.assertIn("Main article evidence", text["PMC123"])
            self.assertNotIn("NESTED RESPONSE", text["PMC123"])
            self.assertEqual(manifest["PMC123"]["receipt_sha256"], receipt["receipt_sha256"])
            (root / "PMC123.txt").write_text(
                text["PMC123"] + "\nforged\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                monthly.full_text_source_manifest(root, {"PMC123": "123"})

    def test_jats_identity_mismatch_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "found 0"):
            contract.validate_and_extract_jats(
                self._xml(pmid="999"),
                expected_pmcid="PMC123",
                expected_pmid="123",
            )

    def test_jats_completeness_requires_direct_body_not_huge_title(self):
        oversized_title = "TITLE MATERIAL. " * 500
        nested_response = "NESTED TITLE RESPONSE. " * 500
        xml = f"""<pmc-articleset><article><front><article-meta>
        <article-id pub-id-type="pmc">PMC123</article-id>
        <article-id pub-id-type="pmid">123</article-id>
        <title-group><article-title>{oversized_title}
        <response>{nested_response}</response></article-title></title-group>
        </article-meta></front><body><sec><p>Tiny body.</p></sec></body>
        </article></pmc-articleset>""".encode()
        with self.assertRaisesRegex(ValueError, "direct main-article body"):
            contract.validate_and_extract_jats(
                xml,
                expected_pmcid="PMC123",
                expected_pmid="123",
            )

    def test_canonical_pmc_html_fallback_is_identity_bound_and_receipted(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt = monthly.persist_verified_pmc_html_source(
                root,
                pmcid="PMC123",
                pmid="123",
                html_bytes=self._html(),
            )
            loaded = monthly.full_text_source_manifest(root, {"PMC123": "123"})
            self.assertIsNotNone(loaded)
            text, manifest = loaded
            self.assertIn("Complete methods", text["PMC123"])
            self.assertNotIn("ref-list", text["PMC123"])
            self.assertEqual(manifest["PMC123"]["source_format"], "pmc_html")
            self.assertEqual(
                manifest["PMC123"]["receipt_sha256"], receipt["receipt_sha256"]
            )
            (root / "PMC123.html").write_bytes(
                self._html().replace(b"Complete methods", b"Tampered methods", 1)
            )
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                monthly.full_text_source_manifest(root, {"PMC123": "123"})

    def test_pmc_html_fallback_rejects_wrong_identity_and_abstract_only_shell(self):
        with self.assertRaisesRegex(ValueError, "PMID identity mismatch"):
            contract.validate_and_extract_pmc_html(
                self._html(pmid="999"),
                expected_pmcid="PMC123",
                expected_pmid="123",
            )
        with self.assertRaisesRegex(ValueError, "non-abstract"):
            contract.validate_and_extract_pmc_html(
                self._html(narrative=False),
                expected_pmcid="PMC123",
                expected_pmid="123",
            )

    def test_actual_r3_stage_uses_receipt_and_sealed_atomic_reaffirmation(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            context_id = write_sealed_abstract_pipeline(
                output, exposure="Tomato", gated=True
            )
            monthly.persist_verified_pmc_source(
                output / "full_text",
                pmcid="PMC123",
                pmid="123",
                xml_bytes=self._xml(),
            )
            second = monthly.load_json(output / "second_screen.json", {})
            r2 = second["results"][0]["extraction"]
            payload = {
                "results": [
                    {
                        "context_id": context_id,
                        "status": "INCLUDE_META",
                        "exclusion_code": None,
                        "reason": "The complete article confirms the target estimate.",
                        "reaffirms_r2_estimate": True,
                        "r2_estimate_identity_digest": contract.estimate_identity_digest(r2),
                        "extraction": r2,
                        "jbi": {
                            "checklist_type": "cohort",
                            "answers": {
                                f"q{index}": "Yes" for index in range(1, 12)
                            },
                        },
                    }
                ]
            }
            with patch.object(monthly, "load_runtime_environment"), patch.object(
                monthly, "configure_entrez", return_value="working"
            ), patch.object(
                monthly,
                "configure_cornell",
                return_value=(object(), "gpt-5.6-luna"),
            ), patch.object(
                monthly, "cornell_json_call", return_value=payload
            ), patch.object(
                monthly, "fetch_pmc_full_text"
            ) as fetch, patch.object(monthly, "write_run_cost_report"):
                packet = monthly.full_text_review(output)
            fetch.assert_not_called()
            self.assertEqual(packet["results"][0]["full_text_status"], "INCLUDE_META")
            self.assertEqual(
                packet["results"][0]["r3_estimate_source"],
                "r3_exact_reaffirmation",
            )
            monthly.validate_full_text_screen_packet(second, packet)


class QuantitativeContractTests(unittest.TestCase):
    def test_bare_rate_ratio_is_exactly_normalized_to_irr(self):
        normalized = contract.normalize_and_apply_inversion(
            canonical_extraction(effect_type="  rate   ratio  ")
        )
        self.assertEqual(normalized["effect_type"], "IRR")
        with self.assertRaisesRegex(ValueError, "supported ratio"):
            contract.normalize_and_apply_inversion(
                canonical_extraction(effect_type="hazard rate ratio")
            )

    def test_exact_subdistribution_hazard_aliases_map_to_hr_only(self):
        aliases = (
            "SHR",
            "sHR",
            "sub-hazard",
            "subhazard",
            "subdistribution hazard",
            "sub-hazard ratio",
            "subhazard ratio",
            "subdistribution hazard ratio",
        )
        for value in aliases:
            with self.subTest(value=value):
                normalized = contract.normalize_and_apply_inversion(
                    canonical_extraction(effect_type=value)
                )
                self.assertEqual(normalized["effect_type"], "HR")
        for value in ("adjusted SHR", "sub hazard ratio", "subdistribution HR"):
            with self.subTest(near_miss=value):
                with self.assertRaisesRegex(ValueError, "supported ratio"):
                    contract.normalize_and_apply_inversion(
                        canonical_extraction(effect_type=value)
                    )

    def test_highest_vs_lowest_direction_alias_is_canonical(self):
        normalized = contract.normalize_and_apply_inversion(
            canonical_extraction(comparison_direction="highest vs. lowest")
        )
        self.assertEqual(normalized["comparison_direction"], "higher_vs_lower")

    def test_inversion_is_explicit_reciprocal_and_idempotent(self):
        raw = {
            **canonical_extraction(),
            "effect_size": 2.0,
            "ci_lower": 1.25,
            "ci_upper": 4.0,
            "p_value": 0.04,
            "comparison_direction": "lower_vs_higher",
            "comparison_group": "lowest intake",
            "reference_group": "highest intake",
            "needs_inversion": True,
            "inversion_applied": False,
        }
        raw.pop("inversion_provenance", None)
        raw.pop("estimate_identity_digest", None)
        raw.pop("estimate_bundle_digest", None)
        transformed = contract.normalize_and_apply_inversion(raw)
        self.assertEqual(transformed["effect_size"], 0.5)
        self.assertEqual(transformed["ci_lower"], 0.25)
        self.assertEqual(transformed["ci_upper"], 0.8)
        self.assertEqual(transformed["p_value"], 0.04)
        self.assertEqual(transformed["comparison_group"], "highest intake")
        self.assertEqual(transformed["reference_group"], "lowest intake")
        self.assertEqual(
            contract.normalize_and_apply_inversion(transformed), transformed
        )

    def test_inversion_rejects_truthy_aliases_and_unsupported_effects(self):
        for value in ("false", "true", 0, 1, None):
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError, "JSON boolean"
            ):
                contract.normalize_and_apply_inversion(
                    {**canonical_extraction(), "needs_inversion": value}
                )
        with self.assertRaisesRegex(ValueError, "supported ratio"):
            contract.normalize_and_apply_inversion(
                {
                    **canonical_extraction(),
                    "effect_type": "MD",
                    "comparison_direction": "lower_vs_higher",
                    "needs_inversion": True,
                }
            )

    def test_inversion_resume_replays_ci_and_reference_transform(self):
        transformed = contract.normalize_and_apply_inversion(
            {
                **canonical_extraction(),
                "effect_size": 2.0,
                "ci_lower": 1.25,
                "ci_upper": 4.0,
                "comparison_direction": "lower_vs_higher",
                "comparison_group": "lowest intake",
                "reference_group": "highest intake",
                "needs_inversion": True,
                "inversion_applied": False,
            }
        )
        forged = json.loads(json.dumps(transformed))
        forged["ci_lower"] = 0.20
        forged["ci_upper"] = 0.90
        forged["comparison_group"] = "forged comparison"
        forged["reference_group"] = "forged reference"
        forged["inversion_provenance"]["transformed"]["ci_lower"] = 0.20
        forged["inversion_provenance"]["transformed"]["ci_upper"] = 0.90
        forged["inversion_provenance"]["transformed"][
            "comparison_group"
        ] = "forged comparison"
        forged["inversion_provenance"]["transformed"][
            "reference_group"
        ] = "forged reference"
        forged["estimate_identity_digest"] = contract.estimate_identity_digest(
            forged
        )
        forged["estimate_bundle_digest"] = contract.estimate_bundle_digest(
            forged
        )
        with self.assertRaisesRegex(ValueError, "does not exactly replay"):
            contract.normalize_and_apply_inversion(forged)

    def test_r3_new_estimate_never_inherits_stale_uncertainty(self):
        r2 = canonical_extraction()
        new_r3 = {
            **canonical_extraction(
                effect_size=1.30,
                ci_lower=None,
                ci_upper=None,
                p_value=None,
                comparison_type="per 10-unit increase",
                comparison_direction="per_unit_increase",
                comparison_group="10-unit higher exposure",
                reference_group="lower-exposure reference",
                unit="10 units",
                adjusted_model="different adjusted model",
            )
        }
        merged, source = contract.merge_r3_estimate_bundle(
            r2,
            new_r3,
            reaffirms_r2_estimate=False,
            claimed_r2_identity_digest=None,
        )
        self.assertEqual(source, "r3_new_estimate")
        self.assertIsNone(merged["ci_lower"])
        self.assertIsNone(merged["ci_upper"])
        self.assertIsNone(merged["p_value"])

    def test_r3_reaffirmation_and_no_estimate_fallback_are_atomic(self):
        r2 = canonical_extraction()
        reaffirmed, source = contract.merge_r3_estimate_bundle(
            r2,
            {**r2, "ci_lower": 0.68, "ci_upper": 0.94},
            reaffirms_r2_estimate=True,
            claimed_r2_identity_digest=contract.estimate_identity_digest(r2),
        )
        self.assertEqual(source, "r3_exact_reaffirmation")
        self.assertEqual((reaffirmed["ci_lower"], reaffirmed["ci_upper"]), (0.68, 0.94))
        fallback, fallback_source = contract.merge_r3_estimate_bundle(
            r2,
            {"effect_size": None, "ci_lower": 0.1, "ci_upper": 9.9},
            reaffirms_r2_estimate=False,
            claimed_r2_identity_digest=None,
        )
        self.assertEqual(fallback_source, "r2_no_r3_estimate")
        self.assertEqual(fallback["estimate_bundle_digest"], r2["estimate_bundle_digest"])
        one_bound = {**r2, "ci_lower": 0.65, "ci_upper": None, "p_value": None}
        with self.assertRaisesRegex(ValueError, "one CI bound"):
            contract.merge_r3_estimate_bundle(
                r2,
                one_bound,
                reaffirms_r2_estimate=True,
                claimed_r2_identity_digest=contract.estimate_identity_digest(r2),
            )

    def test_r3_uncertainty_refresh_clears_old_wald_source_lineage(self):
        r2 = canonical_extraction()
        r2["ci_wald_source_estimate_identity_digest"] = "old-ci-lineage"
        r2["p_value_wald_source_estimate_identity_digest"] = "old-p-lineage"
        r3 = {
            field: r2.get(field) for field in contract.ESTIMATE_IDENTITY_FIELDS
        }
        r3.update(
            {
                "needs_inversion": False,
                "ci_lower": 0.68,
                "ci_upper": 0.94,
            }
        )
        merged, source = contract.merge_r3_estimate_bundle(
            r2,
            r3,
            reaffirms_r2_estimate=True,
            claimed_r2_identity_digest=contract.estimate_identity_digest(r2),
        )
        self.assertEqual(source, "r3_exact_reaffirmation")
        self.assertIsNone(
            merged["ci_wald_source_estimate_identity_digest"]
        )
        self.assertIsNone(
            merged["p_value_wald_source_estimate_identity_digest"]
        )


class MetadataAndFinalContractTests(unittest.TestCase):
    def test_manual_exclusion_requires_and_persists_audit_timestamp(self):
        context = {
            "context_id": "123|Tomato|Stomach cancer",
            "pmid": "123",
        }
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            packet = {
                "schema_version": 1,
                "exclusions": [
                    {
                        "context_id": context["context_id"],
                        "exclusion_code": "S2-NO-TARGET-ESTIMATE",
                        "reason": "No separable target estimate was retained.",
                    }
                ],
            }
            monthly.save_json(
                output / monthly.FINAL_MANUAL_EXCLUSIONS_FILENAME, packet
            )
            with self.assertRaisesRegex(ValueError, "lacks recorded_at"):
                monthly.load_manual_final_exclusions(output, [context])

            packet["recorded_at"] = "2026-08-30T12:00:00+08:00"
            monthly.save_json(
                output / monthly.FINAL_MANUAL_EXCLUSIONS_FILENAME, packet
            )
            loaded = monthly.load_manual_final_exclusions(output, [context])
            self.assertEqual(
                loaded[context["context_id"]]["recorded_at"],
                packet["recorded_at"],
            )
            records = monthly.expected_exclusion_records(
                [
                    {
                        **context,
                        "exposure": "Tomato",
                        "cancer": "Stomach cancer",
                        "full_text_status": "EXCLUDE",
                        "screen_layer": "final_manual",
                        "source_model": "gpt-5.6-sol",
                        "exclusion_code": "S2-NO-TARGET-ESTIMATE",
                        "reason": "No separable target estimate was retained.",
                        "manual_adjudication": True,
                        "manual_adjudication_source": (
                            monthly.FINAL_MANUAL_EXCLUSIONS_FILENAME
                        ),
                        "manual_adjudication_recorded_at": packet["recorded_at"],
                    }
                ]
            )
            self.assertTrue(records[0]["manual_adjudication"])
            self.assertEqual(
                records[0]["manual_adjudication_source"],
                monthly.FINAL_MANUAL_EXCLUSIONS_FILENAME,
            )
            self.assertEqual(
                records[0]["manual_adjudication_recorded_at"],
                packet["recorded_at"],
            )

    def test_metadata_refresh_refuses_atomically_after_any_screening_artifact(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            monthly.save_json(output / "candidates.json", candidate_packet())
            monthly.save_json(output / "first_screen_progress.json", {"sentinel": True})
            before = {
                path.name: path.read_bytes()
                for path in (output / "candidates.json", output / "first_screen_progress.json")
            }
            with patch.object(monthly, "configure_entrez") as configure, patch.object(
                monthly, "entrez_fetch"
            ) as fetch, self.assertRaisesRegex(RuntimeError, "new discovery generation"):
                monthly.refresh_candidate_metadata(output)
            configure.assert_not_called()
            fetch.assert_not_called()
            after = {path.name: path.read_bytes() for path in before for path in [output / path]}
            self.assertEqual(after, before)

    def test_metadata_refresh_still_works_before_r1(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            packet = candidate_packet()
            monthly.save_json(output / "candidates.json", packet)
            refreshed = {
                **packet["articles"][0],
                "title": "Refreshed title",
                "published_date_candidates": ["2025-01-02"],
            }
            with patch.object(monthly, "configure_entrez", return_value="working"), patch.object(
                monthly, "entrez_fetch", return_value=({"123": refreshed}, 1)
            ), patch.object(monthly, "write_run_cost_report"):
                result = monthly.refresh_candidate_metadata(output)
            self.assertEqual(result["articles"][0]["title"], "Refreshed title")
            self.assertFalse((output / "first_screen.json").exists())

    def test_final_reconstruction_rejects_recomputed_metadata_exploit(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            report = Path(temporary) / "report"
            output.mkdir()
            finalize_first_fail_pipeline(output, report)
            final = monthly.load_json(output / "final_screening.json", {})
            final["results"][0]["exposure"] = "Forged exposure"
            unsigned = {
                key: value
                for key, value in final["results"][0].items()
                if key != "sealed_result_digest"
            }
            final["results"][0]["sealed_result_digest"] = contract.digest_json(unsigned)
            monthly.seal_final_packet(final)
            monthly.save_json(output / "final_screening.json", final)
            with self.assertRaisesRegex(RuntimeError, "deterministic reconstruction"):
                monthly.validate_final_screening(output)

    def test_first_fail_quantitative_payload_and_exclusion_tampering_fail(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            report = Path(temporary) / "report"
            output.mkdir()
            finalize_first_fail_pipeline(output, report)
            final = monthly.load_json(output / "final_screening.json", {})
            final["results"][0]["extraction"] = canonical_extraction()
            unsigned = {
                key: value
                for key, value in final["results"][0].items()
                if key != "sealed_result_digest"
            }
            final["results"][0]["sealed_result_digest"] = contract.digest_json(unsigned)
            monthly.seal_final_packet(final)
            monthly.save_json(output / "final_screening.json", final)
            with self.assertRaisesRegex(RuntimeError, "deterministic reconstruction"):
                monthly.validate_final_screening(output)

            # Restore the valid final, then forge and fully reseal the exclusion ledger.
            finalize_first_fail_pipeline(output, report)
            exclusions = monthly.load_json(output / "exclusions.json", {})
            exclusions["records"][0]["reason"] = "Forged reason."
            exclusions["records_digest"] = contract.digest_json(exclusions["records"])
            exclusions["packet_digest"] = contract.digest_json(
                {key: value for key, value in exclusions.items() if key != "packet_digest"}
            )
            monthly.save_json(output / "exclusions.json", exclusions)
            with self.assertRaisesRegex(RuntimeError, "not reconstructed exactly"):
                monthly.validate_final_screening(output)

            # Even a fully resealed derived packet cannot erase or extend its
            # exact provenance envelope.
            finalize_first_fail_pipeline(output, report)
            exclusions = monthly.load_json(output / "exclusions.json", {})
            exclusions["created_at"] = ""
            exclusions["packet_digest"] = contract.digest_json(
                {
                    key: value
                    for key, value in exclusions.items()
                    if key != "packet_digest"
                }
            )
            monthly.save_json(output / "exclusions.json", exclusions)
            with self.assertRaisesRegex(RuntimeError, "lacks created_at"):
                monthly.validate_final_screening(output)

            finalize_first_fail_pipeline(output, report)
            exclusions = monthly.load_json(output / "exclusions.json", {})
            exclusions["forged_provenance"] = "accepted nowhere"
            exclusions["packet_digest"] = contract.digest_json(
                {
                    key: value
                    for key, value in exclusions.items()
                    if key != "packet_digest"
                }
            )
            monthly.save_json(output / "exclusions.json", exclusions)
            with self.assertRaisesRegex(RuntimeError, "unsupported fields"):
                monthly.validate_final_screening(output)


class HierarchyApplyContractTests(unittest.TestCase):
    def test_child_projection_is_ui_visible_but_never_parent_pooled(self):
        calls = []

        def fake_meta(frame, cancer, exposure, **kwargs):
            calls.append((exposure, list(frame["PMID"])))
            return {
                "success": True,
                "studies": frame.to_dict("records"),
                "summary_html": "direct summary",
                "headline": {"n_studies": len(frame)},
                "screening_stats": kwargs.get("screening_stats"),
                "plot_url": None,
                "funnel_plot_url": None,
                "baujat_plot_url": None,
            }

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            report = root / "report"
            cache = root / "cache"
            output.mkdir()
            write_sealed_abstract_pipeline(output, exposure="Vitamin K1")
            monthly.finalize_evidence(output, report)
            with patch.object(monthly, "CACHE_DIR", cache), patch(
                "meta_analysis.perform_meta_analysis", side_effect=fake_meta
            ):
                monthly.apply_to_saved_results(output)
            self.assertEqual(calls, [("Vitamin K1", ["123"])])
            parent = json.loads(
                (cache / "vitamin_k" / "stomach_cancer_incidence_true_all.json").read_text()
            )
            self.assertIsNone(parent["headline"])
            self.assertIn("not pooled", parent["summary_html"])
            self.assertEqual(len(parent["studies"]), 1)
            self.assertTrue(parent["studies"][0]["hierarchy_projection_unpooled"])
            self.assertFalse(parent["studies"][0]["included_in_parent_meta_analysis"])

    def test_apply_rolls_back_every_target_cache_on_failure(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            report = root / "report"
            cache = root / "cache"
            output.mkdir()
            write_sealed_abstract_pipeline(output, exposure="Vitamin K1")
            monthly.finalize_evidence(output, report)
            direct = cache / "vitamin_k1" / "stomach_cancer_incidence_true_all.json"
            monthly.save_json(direct, {"sentinel": "original"})
            original = direct.read_bytes()
            parent = cache / "vitamin_k" / "stomach_cancer_incidence_true_all.json"

            def partial_then_fail(_output):
                monthly.save_json(direct, {"sentinel": "changed"})
                monthly.save_json(parent, {"sentinel": "new"})
                raise RuntimeError("simulated partial apply")

            with patch.object(monthly, "CACHE_DIR", cache), patch.object(
                monthly,
                "_apply_to_saved_results_nontransactional",
                side_effect=partial_then_fail,
            ), self.assertRaisesRegex(RuntimeError, "partial apply"):
                monthly.apply_to_saved_results(output)
            self.assertEqual(direct.read_bytes(), original)
            self.assertFalse(parent.exists())
            self.assertFalse((output / "applied_changes.json").exists())


if __name__ == "__main__":
    unittest.main()
