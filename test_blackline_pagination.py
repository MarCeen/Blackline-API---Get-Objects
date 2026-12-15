"""Offline regression tests. All BlackLine responses are simulated."""

import json
import tempfile
import unittest
from pathlib import Path

from unittest.mock import Mock, patch

import Blackline_Export_Objects as exporter
from Blackline_Export_Objects import BlackLineClient, PaginationError, enrich_ajd_last_activity, enrich_with_details


class PassRuleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "Match_Sets_test.json"
        self.client = BlackLineClient("https://example.test/", 14)
        self.client.request_json = Mock()

    def export(self, ids):
        rules = [{"passRuleId": i, "name": f"Rule {i}"} for i in ids]
        self.source.write_text(json.dumps({"records": [
            {"matchSetId": 6, "name": "Set A", "passRules": rules},
            {"matchSetId": 7, "name": "Set B", "passRules": None}]}))
        result = exporter.export_pass_rules(self.client, self.source, "test", workers=1)
        return result.read_text(encoding="utf-8")

    def test_nested_details_and_duplicate_refs(self):
        detail = {"passRuleId": 42, "active": False, "name": "Caf\u00e9",
                  "mappings": [{"columns": [{"fieldId": 17}]}], "filters": [{"value": 0}]}
        self.client.request_json.return_value = (detail, {})
        report = self.export([42, 42])
        self.client.request_json.assert_called_once_with("GET", "/v2/matching/match-sets/6/pass-rules/42")
        self.assertIn("Match Set [6]  Set A", report)
        self.assertIn(json.dumps(detail, ensure_ascii=False, indent=2), report)
        self.assertIn("Details retrieved: 1/1", report)

    def test_errors_do_not_prevent_later_details(self):
        self.client.request_json.side_effect = [
            (None, {}), ({"passRuleId": 88}, {}), exporter.ApiError(403, "/", "private"),
            exporter.requests.Timeout(), ({"passRuleId": 5}, {})]
        report = self.export([1, 2, 3, 4, 5])
        self.assertEqual(report.count("Summary only"), 4)
        self.assertNotIn("private", report)
        self.assertIn("Details retrieved: 1/5 | Failed: 4", report)

    @patch("blackline_client.time.sleep")
    def test_quota_retry_respects_server_delay(self, sleep):
        client = BlackLineClient("https://example.test/", 14)
        client._ensure_token = Mock()
        limited = Mock(status_code=429, headers={"Retry-After": "45"})
        success = Mock(status_code=200, headers={}, text="{}")
        success.json.return_value = {"passRuleId": 1}
        client.session.request = Mock(side_effect=[limited, success])
        detail, _ = client.request_json("GET", "/pass-rules/1")
        self.assertEqual(detail["passRuleId"], 1)
        sleep.assert_called_once_with(45)

    def test_empty_rules(self):
        self.assertIn("Details retrieved: 0/0", self.export([]))
        self.client.request_json.assert_not_called()


@patch("builtins.print")
class PaginationTests(unittest.TestCase):
    def setUp(self):
        self.client = BlackLineClient("https://example.test/", 1)
        self.client.request_json = Mock()

    def test_ajd_configuration_nested_export(self, _):
        rows = [{"externalId": str(i), "name": "same",
                 "lineDefinitions": [{"mappings": [{"column": "account"}]}]}
                for i in range(2)]
        self.client.request_json.side_effect = [
            ({"items": [row], "totalItems": 2, "pageStartIndex": i}, {})
            for i, row in enumerate(rows)
        ]
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            output = exporter.export_ajd_configurations(self.client, Path(folder), "test", 200)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["records"], rows)
            self.assertEqual(result["record_count"], 2)
        for i, call in enumerate(self.client.request_json.call_args_list):
            self.assertEqual(call.args, ("GET", "https://example.test/v1/journalsconfigurations/ajd-definitions"))
            self.assertEqual(call.kwargs["params"], {"PageStartIndex": i, "PageSize": 100})

    def test_template_export(self, _):
        field = {"fieldName": "account", "orderNumber": 1, "headerField": True}
        self.client.request_json.side_effect = [
            ({"data": [{"templateId": 4, "name": "A"}], "numberOfPages": 1, "numberOfRecords": 1}, {}),
            ({"items": [{"name": "A", "fields": [field]}], "totalItems": 1}, {}),
            ([{"fieldName": "account"}], {}),
            ([dict(field, headerField=False)], {}), ([], {})
        ]
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            out = Path(folder)
            source = out / "source.json"
            source.write_text(json.dumps({"records": [
                {"externalId": str(i), "name": "same", "templateName": name}
                for i, name in enumerate(["A", "unknown"])]}))
            exporter.export_journal_templates(self.client, out, "test", source)
            links = json.loads((out / "AJD_Template_Links_test.json").read_text())["records"]
            self.assertEqual([x["templateId"] for x in links], [4, None])
            csv_text = (out / "Journal_Template_Fields_test.csv").read_text(encoding="utf-8-sig")
            self.assertIn("Header,1,account", csv_text)
            self.assertTrue(csv_text.strip().endswith("False"))

    def test_template_rejects_partial_response(self, _):
        self.client.request_json.return_value = ({"items": [], "totalItems": 2}, {})
        with self.assertRaises(PaginationError):
            exporter.export_journal_templates(self.client, Path.cwd(), "test")

    def test_match_set_v2_inventory_and_v3_details(self, _):
        rows = [{"matchSetId": 5, "isGroup": False}, {"matchSetId": 9, "isGroup": True}]
        self.client.request_json.side_effect = [
            ({"items": rows, "totalItems": 2}, {}),
            (dict(rows[0], roleAssignments=[{"roleId": 1}]), {}),
            (dict(rows[1], children=[rows[0]]), {}),
        ]
        with patch.object(exporter, "write_output_json") as save:
            exporter.export_object(self.client, "Match Sets", "/v2/matching/match-sets",
                                   "Match_Sets", ["matchSetId", "id"], "match_set",
                                   Path.cwd(), "test", 100, base_params={"ShowAll": "true"},
                                   detail_endpoint=exporter.MATCH_SET_DETAIL)
        calls = self.client.request_json.call_args_list
        self.assertEqual(calls[0].kwargs["params"]["ShowAll"], "true")
        self.assertEqual([x.args[1] for x in calls[1:]],
                         ["/v3/matching/match-sets/5", "/v3/matching/match-sets/9"])
        records = save.call_args.kwargs["records"]
        self.assertEqual(records[0]["detail_record"]["roleAssignments"][0]["roleId"], 1)
        self.assertEqual(records[1]["children"], [rows[0]])

    def test_missing_and_mismatched_match_details_keep_summary(self, _):
        rows = [{"matchSetId": i} for i in [3, 5]]
        self.client.request_json.side_effect = [(None, {}), ({"matchSetId": 1}, {})]
        records = enrich_with_details(self.client, rows, exporter.MATCH_SET_DETAIL,
                                      ["matchSetId"], "match_set")
        self.assertEqual([x["matchSetId"] for x in records], [3, 5])
        self.assertTrue(all("detail_error" in x and "detail_record" not in x for x in records))

    def test_ajd_list_only(self, _):
        rows = [{"id": 7, "lastRunDate": "2026-01-02"}]
        result = enrich_with_details(self.client, rows, None, ["id"], "automated_journal_definition")
        self.client.request_json.assert_not_called()
        self.assertEqual(result[0]["extracted_metadata"]["extracted_id"], 7)
        self.assertEqual(result[0]["lastRunDate"], rows[0]["lastRunDate"])

    def test_refuse_external_next_link(self, _):
        self.client.request_json.return_value = (
            {"items": [{"id": 1}], "nextLink": "https://other.invalid/page2"}, {}
        )
        with self.assertRaises(PaginationError):
            self.client.fetch_all_paginated("/objects")
        self.client.request_json.assert_called_once()

    def test_link_chain_without_final_page_is_incomplete(self, _):
        self.client.request_json.side_effect = [
            ({"items": [{"id": 1}], "totalPages": 3, "nextLink": "?page=2"}, {}),
            ({"items": [{"id": 2}]}, {}),
        ]
        with self.assertRaises(PaginationError):
            self.client.fetch_all_paginated("/objects")

    def test_missing_inventories_do_not_reuse_previous_files(self, _):
        with patch.object(exporter, "export_object", return_value=None) as inventory, \
             patch.object(exporter, "export_ajd_configurations", side_effect=PaginationError()), \
             patch.object(exporter, "export_journal_templates") as templates, \
             patch.object(exporter, "export_pass_rules") as rules:
            exporter.run_exports(self.client, Path.cwd(), "test", 100)
        self.assertEqual(inventory.call_count, 3)
        templates.assert_called_once_with(self.client, Path.cwd(), "test", None)
        rules.assert_not_called()

    def test_existing_run_date_avoids_journal_scan(self, _):
        ajd = {"id": 7, "extracted_metadata": {"date_and_run_fields": {"lastRunDate": "2026-01-02"}}}
        self.assertEqual(enrich_ajd_last_activity(self.client, [ajd]), [ajd])
        self.client.request_json.assert_not_called()

    def test_short_pages_without_metadata(self, _):
        for size in (10, 25):
            rows = [{"id": i} for i in range(size * 2 + 3)]
            self.client.request_json.reset_mock()
            self.client.request_json.side_effect = [
                (rows[start:start + size], {}) for start in range(0, len(rows) + size, size)
            ]
            self.assertEqual(self.client.fetch_all_paginated("/objects", {"ShowAll": "true"}), rows)
            calls = self.client.request_json.call_args_list
            self.assertEqual(len(calls), 4)
            for page, call in enumerate(calls, 1):
                self.assertEqual(call.kwargs["params"], {
                    "pageStartIndex": page - 1, "pageSize": 100, "ShowAll": "true"
                })

    def test_blackline_index_and_totals(self, _):
        for total in (390, 708, 510):
            def respond(method, url, params):
                index = params.get("pageStartIndex", 0)
                size = params["pageSize"]
                start = index * size
                rows = [{"id": i} for i in range(start, min(start + size, total))]
                return {"items": rows, "itemsPerPage": len(rows),
                        "pageStartIndex": index, "totalItems": total}, {}

            self.client.request_json.side_effect = respond
            rows = self.client.fetch_all_paginated("/objects")
            self.assertEqual([row["id"] for row in rows], list(range(total)))

    def test_wrong_start_index(self, _):
        self.client.request_json.side_effect = [
            ({"items": [{"id": i}], "pageStartIndex": 0, "totalItems": 2}, {})
            for i in (1, 2)
        ]
        with self.assertRaises(PaginationError):
            self.client.fetch_all_paginated("/objects")

    def test_total_headers_and_overlap(self, _):
        self.client.request_json.side_effect = [
            ({"items": [{"id": 1}]}, {"x-total-count": "2"}),
            ({"items": [{"id": 1}, {"id": 2}]}, {}),
        ]
        self.assertEqual(len(self.client.fetch_all_paginated("/objects")), 2)

    def test_next_link(self, _):
        self.client.request_json.side_effect = [
            ([{"id": 1}], {"Link": '<?cursor=abc>; rel="next"'}),
            ([{"id": 2}], {}),
        ]
        self.assertEqual(len(self.client.fetch_all_paginated("/objects")), 2)
        self.client.request_json.assert_called_with("GET", "https://example.test/objects?cursor=abc", params=None)

    def test_offset(self, _):
        self.client.request_json.side_effect = [
            ({"items": [{"id": 1}], "pagination": {"offset": 0, "totalPages": 2}}, {}),
            ([{"id": 2}], {}),
        ]
        self.assertEqual(len(self.client.fetch_all_paginated("/objects")), 2)
        self.assertEqual(self.client.request_json.call_args.kwargs["params"], {"offset": 1, "limit": 100})

    def test_repeated_page(self, _):
        self.client.request_json.return_value = ([{"id": 1}], {})
        with self.assertRaises(PaginationError):
            self.client.fetch_all_paginated("/objects")

    def test_incomplete(self, _):
        self.client.request_json.side_effect = [([{"id": 1}], {"X-Total-Count": "3"}), ([], {})]
        with self.assertRaises(PaginationError):
            self.client.fetch_all_paginated("/objects")

    @patch.dict("os.environ", {}, clear=True)
    def test_current_period_without_ajd_reference(self, _):
        self.client.request_json.side_effect = [
            ({"items": [{"id": 17, "isCurrent": True}], "totalItems": 1}, {}),
            ({"items": [{"journalId": 2, "templateId": 7, "title": "Same name"}]}, {}),
        ]
        rows = [{"id": 7, "name": "Same name", "lastRunDate": None}]
        self.assertEqual(enrich_ajd_last_activity(self.client, rows), rows)
        self.assertNotIn("extracted_metadata", rows[0])
        calls = self.client.request_json.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].args[1], "/v1/periods")
        self.assertEqual(calls[1].kwargs["params"]["periodId"], 17)

    @patch.dict("os.environ", {"JOURNAL_PERIOD_ID": "42"}, clear=True)
    def test_latest_journal_on_second_page(self, _):
        pages = [
            ([{"journalId": i, "automatedJournalDefinitionId": 7, "createdDate": f"2026-01-0{i}"}], {})
            for i in (1, 2)
        ]
        self.client.request_json.side_effect = [pages[0], *pages, ([], {})]
        ajds = enrich_ajd_last_activity(self.client, [{"id": 7}])
        for call in self.client.request_json.call_args_list:
            self.assertEqual(call.kwargs["params"]["periodId"], 42)
        self.assertEqual(ajds[0]["extracted_metadata"]["inferred_last_activity_from_journals"]["journal_id"], 2)


if __name__ == "__main__":
    unittest.main()
