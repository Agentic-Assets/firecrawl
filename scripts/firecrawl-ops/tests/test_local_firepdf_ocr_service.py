#!/usr/bin/env python3
"""Unit tests for local FirePDF adapter helpers.

Run from the repo root:

    python3 scripts/firecrawl-ops/tests/test_local_firepdf_ocr_service.py
"""

from __future__ import annotations

import importlib.util
import json
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import DEFAULT, patch

SERVICE_PATH = Path(__file__).resolve().parents[1] / "local_firepdf_ocr_service.py"


def load_service_module():
    spec = importlib.util.spec_from_file_location("local_firepdf_ocr_service", SERVICE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


service = load_service_module()


class PhysicalPageMarkdownTests(unittest.TestCase):
    first_page = "# First page\n\nThis page has the opening paragraph."
    second_page = "## Second page\n\nThe extracted text continues on this page."

    def setUp(self) -> None:
        mocks = patch.multiple(
            service, count_pages=DEFAULT, post_json=DEFAULT, save_debug=DEFAULT, log=DEFAULT,
        )
        replacers = mocks.start()
        self.addCleanup(mocks.stop)
        self.mock_count_pages = replacers["count_pages"]
        self.mock_count_pages.return_value = 2
        self.mock_post = replacers["post_json"]
        self.request = {"pdf": "JVBERi0xLjQK", "include_page_markdown": True}

    def docling_result(self, *pages):
        text_items = [
            {
                "self_ref": f"#/texts/{index}",
                "text": markdown,
                "prov": [{"page_no": page}],
                "children": [],
            }
            for index, (page, markdown) in enumerate(pages)
        ]
        return {
            "status": "success",
            "document": {
                "md_content": f"\n\n{service.PHYSICAL_PAGE_MARKER}\n\n".join(
                    markdown for _, markdown in pages
                ),
                "json_content": {
                    "body": {
                        "self_ref": "#/body",
                        "children": [{"$ref": item["self_ref"]} for item in text_items],
                    },
                    "texts": text_items,
                },
            },
        }

    def test_inline_ocr_returns_markdown_for_each_physical_page(self) -> None:
        self.request["docling_options"] = {
            "to_formats": ["html"],
            "md_page_break_placeholder": "profile marker",
        }
        self.mock_post.return_value = self.docling_result(
            (1, self.first_page), (2, self.second_page)
        )
        with service.ThreadingHTTPServer(("127.0.0.1", 0), service.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with closing(
                    HTTPConnection(*server.server_address, timeout=5)
                ) as connection:
                    connection.request("POST", "/ocr", json.dumps(self.request))
                    result = connection.getresponse()
                    self.assertEqual(result.status, 200)
                    response = json.load(result)
            finally:
                server.shutdown()
                thread.join(timeout=5)

        self.assertEqual(
            response["pages"],
            [
                {"page": 1, "markdown": self.first_page},
                {"page": 2, "markdown": self.second_page},
            ],
        )
        self.assertEqual(
            response["markdown"], f"{self.first_page}\n\n{self.second_page}"
        )
        self.assertEqual(response["pages_processed"], 2)
        self.assertEqual(response["failed_pages"], [])
        self.assertEqual(
            response["metadata"]["page_boundaries"]["source"],
            "docling_markdown_page_break",
        )
        self.assertNotIn("markdown", response["metadata"]["pages"][0])
        options = self.mock_post.call_args.args[1]["options"]
        self.assertEqual(
            options["md_page_break_placeholder"], service.PHYSICAL_PAGE_MARKER
        )
        self.assertEqual(options["to_formats"], ["html", "md", "json"])

    def test_non_page_requests_keep_legacy_output(self) -> None:
        self.mock_post.return_value = {
            "document": {"md_content": self.first_page},
            "status": "success",
        }
        for flag in (None, False, "true"):
            with self.subTest(flag=flag):
                request = {"pdf": self.request["pdf"]}
                if flag is not None:
                    request["include_page_markdown"] = flag
                response = service.handle_ocr(request)
                self.assertEqual(response["markdown"], self.first_page)
                self.assertNotIn("pages", response)
                self.assertIn("pages", response["metadata"])

    def test_single_page_requires_no_separator_and_keeps_first_page_number(
        self,
    ) -> None:
        self.mock_count_pages.return_value = 1
        self.mock_post.return_value = self.docling_result((1, self.first_page))
        response = service.handle_ocr(self.request)
        self.assertEqual(response["pages"], [{"page": 1, "markdown": self.first_page}])

    def test_rejects_missing_or_ambiguous_page_evidence(self) -> None:
        result_cases = {
            "no second page": self.docling_result((1, self.first_page)),
            "unbounded extra page": self.docling_result(
                (1, self.first_page), (2, self.second_page), (3, "Extra")
            ),
            "blank chunk": self.docling_result((1, self.first_page), (2, "")),
            "reversed numbers": self.docling_result(
                (2, self.first_page), (1, self.second_page)
            ),
            "skipped page": self.docling_result(
                (1, self.first_page), (3, self.second_page)
            ),
            "partial conversion": {
                **self.docling_result((1, self.first_page), (2, self.second_page)),
                "status": "partial_success",
            },
        }
        for name in (
            "no raw marker",
            "inline marker",
            "no markdown",
            "bad reference",
            "cross-page node",
            "no JSON",
        ):
            result_cases[name] = self.docling_result(
                (1, self.first_page), (2, self.second_page)
            )
        result_cases["no raw marker"]["document"]["md_content"] = (
            f"{self.first_page}\n\n{self.second_page}"
        )
        result_cases["inline marker"]["document"]["md_content"] = (
            f"one {service.PHYSICAL_PAGE_MARKER} two"
        )
        result_cases["no markdown"]["document"]["md_content"] = None
        result_cases["bad reference"]["document"]["json_content"]["body"]["children"][
            0
        ]["$ref"] = "#/texts/999"
        result_cases["cross-page node"]["document"]["json_content"]["texts"][0][
            "prov"
        ].append({"page_no": 2})
        result_cases["no JSON"]["document"]["json_content"] = None
        for case, result in result_cases.items():
            with self.subTest(case=case):
                self.mock_post.return_value = result
                with self.assertRaises(service.AdapterError) as error:
                    service.handle_ocr(self.request)
                self.assertEqual(error.exception.status, 502)

    def test_page_range_is_capped_to_the_verified_pdf_count(self) -> None:
        self.request["max_pages"] = 8
        self.mock_post.return_value = self.docling_result(
            (1, self.first_page), (2, self.second_page)
        )
        response = service.handle_ocr(self.request)
        self.assertEqual(
            self.mock_post.call_args.args[1]["options"]["page_range"], [1, 2]
        )
        self.assertEqual(response["pages_processed"], 2)

    def test_uncut_pdf_still_requires_docling_to_honor_requested_page_range(
        self,
    ) -> None:
        self.request["max_pages"] = 1
        self.mock_post.return_value = self.docling_result((1, self.first_page))
        with patch.object(service.shutil, "which", return_value=None):
            response = service.handle_ocr(self.request)
            self.mock_post.return_value = self.docling_result(
                (1, self.first_page), (2, self.second_page)
            )
            with self.assertRaises(service.AdapterError) as error:
                service.handle_ocr(self.request)
        self.assertEqual(
            self.mock_post.call_args.args[1]["options"]["page_range"], [1, 1]
        )
        self.assertEqual(response["pages"], [{"page": 1, "markdown": self.first_page}])
        self.assertEqual(response["metadata"]["total_pages"], 2)
        self.assertEqual(error.exception.status, 502)

    def test_truncated_pdf_must_have_the_requested_physical_page_count(self) -> None:
        self.request["max_pages"] = 2
        self.mock_count_pages.side_effect = [3, 1, 3, 2]
        self.mock_post.return_value = self.docling_result((1, self.first_page), (2, self.second_page))

        def truncated_pdf(_original, _limit, _total, temp_dir):
            path = temp_dir / "limited.pdf"
            path.write_bytes(b"%PDF-1.4\n")
            return path, 2

        with patch.object(service, "limited_pdf_if_possible", side_effect=truncated_pdf):
            with self.assertRaises(service.AdapterError) as error:
                service.handle_ocr(self.request)
            self.assertEqual(error.exception.status, 502)
            self.mock_post.assert_not_called()
            response = service.handle_ocr(self.request)
        payload = self.mock_post.call_args.args[1]
        self.assertEqual(payload["sources"][0]["filename"], "limited.pdf")
        self.assertEqual(payload["options"]["page_range"], [1, 2])
        self.assertEqual(response["pages_processed"], 2)
        self.assertEqual(response["metadata"]["total_pages"], 3)

    def test_unknown_pdf_count_fails_before_docling_even_with_a_requested_limit(
        self,
    ) -> None:
        self.request["max_pages"] = 1
        self.mock_count_pages.return_value = None
        with (
            patch.object(service.shutil, "which", return_value=None),
            self.assertRaises(service.AdapterError) as error,
        ):
            service.handle_ocr(self.request)
        self.assertEqual(error.exception.status, 502)
        self.mock_post.assert_not_called()

    def test_page_markdown_still_obeys_low_quality_gate(self) -> None:
        boilerplate = (
            "Downloaded from Wiley Online Library. Terms and conditions license.\n"
            * 200
        )
        self.mock_post.return_value = self.docling_result(
            (1, boilerplate), (2, boilerplate)
        )
        with (
            patch.object(service, "FAIL_LOW_QUALITY", True),
            self.assertRaises(service.AdapterError) as error,
        ):
            service.handle_ocr(self.request)
        self.assertEqual(error.exception.status, 422)
        self.assertEqual(error.exception.details["code"], "LOCAL_FIREPDF_LOW_QUALITY")

    def test_quality_does_not_count_separators_as_repeated_text(self) -> None:
        bodies = ["Cedar grove.", "Marina lookout.", "Winter garden."]
        self.mock_count_pages.return_value = len(bodies)
        self.mock_post.return_value = self.docling_result(*enumerate(bodies, start=1))

        with patch.object(service, "FAIL_LOW_QUALITY", True):
            response = service.handle_ocr(self.request)

        quality = response["metadata"]["quality"]
        lengths = [len(body) for body in bodies]
        self.assertEqual(quality["chars_per_page"], lengths)
        self.assertEqual(quality["total_chars"], sum(lengths))
        self.assertEqual(quality["repeated_boilerplate_ratio"], 0)
        self.assertEqual(response["metadata"]["page_boundaries"]["marker_count"], 2)
        self.assertEqual([page["text_char_count"] for page in response["metadata"]["pages"]], lengths)

    def test_quality_does_not_count_separators_toward_text_density(self) -> None:
        topics = zip(("cedar", "marina", "winter", "summer"), "bwxy")
        bodies = [f"Distinct page about {topic}.".ljust(170, filler) for topic, filler in topics]
        self.mock_count_pages.return_value = len(bodies)
        self.mock_post.return_value = self.docling_result(*enumerate(bodies, start=1))

        with patch.object(service, "FAIL_LOW_QUALITY", True), self.assertRaises(service.AdapterError) as error:
            service.handle_ocr(self.request)

        self.assertEqual(error.exception.status, 422)
        quality = error.exception.details["metadata"]["quality"]
        self.assertEqual(quality["chars_per_expected_page"], 170)
        self.assertEqual(quality["warnings"], ["very_low_text_density"])

    def test_page_content_requires_provenance_inside_structural_groups(self) -> None:
        self.mock_post.return_value = self.docling_result((1, self.first_page), (2, self.second_page))
        document = self.mock_post.return_value["document"]
        content = document["json_content"]
        page_one_ref = content["body"]["children"][0]
        group = {"self_ref": "#/groups/0", "name": "group", "children": [page_one_ref]}
        content["groups"] = [group]
        content["body"]["children"][0] = {"$ref": group["self_ref"]}

        response = service.handle_ocr(self.request)
        self.assertEqual([page["page"] for page in response["pages"]], [1, 2])

        node = {"self_ref": "#/texts/2", "text": "Unproven text.", "children": []}
        content["texts"].append(node)
        group["children"].append({"$ref": node["self_ref"]})
        document["md_content"] = document["md_content"].replace(
            self.first_page, f"{self.first_page}\n\n{node['text']}",
        )
        with self.assertRaises(service.AdapterError) as error:
            service.handle_ocr(self.request)
        self.assertEqual(error.exception.status, 502)


class MarkdownQualityTests(unittest.TestCase):
    def test_flat_markdown_without_page_marker_is_not_treated_as_empty_pages(self) -> None:
        markdown = "This is substantive OCR text for a research paper. " * 400

        quality = service.analyze_markdown_quality(markdown, processed_pages=20, marker="")

        self.assertEqual(quality["page_count_observed"], 1)
        self.assertEqual(quality["empty_page_ratio"], 0.0)
        self.assertFalse(quality["low_quality"])

    def test_page_marker_preserves_empty_page_detection(self) -> None:
        markdown = "Only the first page has text." + ("\n\nFIRECRAWLPAGEBREAK\n\n" * 8)

        quality = service.analyze_markdown_quality(
            markdown,
            processed_pages=9,
            marker="FIRECRAWLPAGEBREAK",
        )

        self.assertIn("most_pages_empty", quality["warnings"])
        self.assertTrue(quality["low_quality"])

    def test_publisher_boilerplate_is_rejected(self) -> None:
        markdown = (
            "Downloaded from Wiley Online Library. Terms and conditions license.\n"
            * 200
        )

        quality = service.analyze_markdown_quality(markdown, processed_pages=10, marker="")

        self.assertIn("publisher_boilerplate_dominates", quality["warnings"])
        self.assertIn("wiley", quality["matched_boilerplate_families"])
        self.assertTrue(quality["low_quality"])

    def test_invalid_concurrency_env_falls_back_to_default(self) -> None:
        self.assertEqual(service.parse_int_env("__MISSING_LOCAL_FIREPDF_TEST_ENV__", 2), 2)

    def test_page_summaries_include_boundary_source_and_flags(self) -> None:
        markdown = "Substantive page text with enough words to avoid low text. " * 3
        markdown += "\n\nFIRECRAWLPAGEBREAK\n\n"

        pages = service.compact_page_summaries(
            service.quality_pages(markdown, processed_pages=2, marker="FIRECRAWLPAGEBREAK"),
            boundary_source="docling_markdown_page_break",
        )

        self.assertEqual(len(pages), 2)
        self.assertEqual(pages[0]["boundary_source"], "docling_markdown_page_break")
        self.assertIn("empty", pages[1]["quality_flags"])

    def test_settings_fingerprint_changes_with_options(self) -> None:
        first = service.settings_fingerprint({"ocr_preset": "auto", "table_mode": "accurate"})
        second = service.settings_fingerprint({"ocr_preset": "auto", "table_mode": "fast"})

        self.assertNotEqual(first, second)
        self.assertEqual(first, service.settings_fingerprint({"table_mode": "accurate", "ocr_preset": "auto"}))


class BackpressureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original_semaphore = service.OCR_SEMAPHORE
        self.original_active_count = service.OCR_ACTIVE_COUNT
        self.original_max_concurrent = service.MAX_CONCURRENT_OCR
        self.original_decode_pdf = service.decode_pdf
        self.original_count_pages = service.count_pages
        self.original_limited_pdf = service.limited_pdf_if_possible
        self.original_call_docling = service.call_docling

        service.MAX_CONCURRENT_OCR = 1
        service.OCR_SEMAPHORE = threading.BoundedSemaphore(1)
        service.OCR_ACTIVE_COUNT = 0

    def tearDown(self) -> None:
        service.OCR_SEMAPHORE = self.original_semaphore
        service.OCR_ACTIVE_COUNT = self.original_active_count
        service.MAX_CONCURRENT_OCR = self.original_max_concurrent
        service.decode_pdf = self.original_decode_pdf
        service.count_pages = self.original_count_pages
        service.limited_pdf_if_possible = self.original_limited_pdf
        service.call_docling = self.original_call_docling

    def test_second_concurrent_ocr_request_gets_backpressure(self) -> None:
        entered_call_docling = threading.Event()
        release_call_docling = threading.Event()
        first_result: list[dict[str, object]] = []
        first_error: list[BaseException] = []

        def fake_decode_pdf(_request_body, target: Path) -> None:
            target.write_bytes(b"%PDF-1.4\n")

        def fake_limited_pdf(pdf_path: Path, _max_pages, _total_pages, _tmpdir):
            return pdf_path, 1

        def fake_call_docling(_pdf_path, _timeout, _max_pages, _request_body):
            entered_call_docling.set()
            release_call_docling.wait(timeout=5)
            return {"markdown": "Substantive OCR text. " * 300}, {}

        service.decode_pdf = fake_decode_pdf
        service.count_pages = lambda _pdf_path: 1
        service.limited_pdf_if_possible = fake_limited_pdf
        service.call_docling = fake_call_docling

        def run_first_request() -> None:
            try:
                first_result.append(service.handle_ocr({"pdf": "ZmFrZQ==", "scrape_id": "first"}))
            except BaseException as exc:
                first_error.append(exc)

        worker = threading.Thread(target=run_first_request)
        worker.start()
        self.assertTrue(entered_call_docling.wait(timeout=5))

        with self.assertRaises(service.AdapterError) as raised:
            service.handle_ocr({"pdf": "ZmFrZQ==", "scrape_id": "second"})

        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(raised.exception.details["code"], "LOCAL_FIREPDF_BACKPRESSURE")
        self.assertEqual(raised.exception.details["max_concurrent_ocr"], 1)

        release_call_docling.set()
        worker.join(timeout=5)
        self.assertFalse(first_error)
        self.assertEqual(first_result[0]["pages_processed"], 1)


if __name__ == "__main__":
    unittest.main()
