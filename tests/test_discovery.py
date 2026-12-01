import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from flatscout.database import connect, init_campaigns
from flatscout.discovery import discover, strict_output_schema
from flatscout.models import Campaign
from flatscout.worker import Request

ROOT = Path(__file__).resolve().parents[1]


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "test.sqlite3"
        connection = connect(self.db, create=True)
        init_campaigns(connection, [Campaign.model_validate_json(
            (ROOT / "campaigns/peenya_company.json").read_text())])
        connection.close()

    def tearDown(self):
        self.temp.cleanup()

    def fake_worker(self, command, **kwargs):
        self.assertNotIn("shell", kwargs)
        self.assertIn("shell_tool", command)
        self.assertIn("read-only", command)
        self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
        self.assertNotIn("CODEX_API_KEY", kwargs["env"])
        self.assertEqual(command[:3], ["timeout", "--kill-after=5s", "240s"])
        self.assertEqual(kwargs["timeout"], 250)
        findings = {
            "listings": [{"source": "synthetic", "source_url": "https://example.org/fixture",
                          "title": "SYNTHETIC fixture, never a real lead", "listing_type": "entire_flat",
                          "locality": "Peenya", "bhk": 2, "evidence": "Synthetic test evidence"}],
            "sources_searched": ["Synthetic query only"], "limitations": ["Synthetic fixture"],
        }
        Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps(findings))
        kwargs["stdout"].write(json.dumps({"type": "item.completed", "item": {"type": "web_search"}}) + "\n")
        kwargs["stdout"].write(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20}}) + "\n")
        return subprocess.CompletedProcess(command, 0)

    def test_runtime_handoff_ingests_and_produces_shortlist(self):
        with patch("flatscout.discovery.subprocess.run", side_effect=self.fake_worker):
            result = discover(self.db, "peenya_company", 1)
            repeated = discover(self.db, "peenya_company", 1)
        self.assertEqual(result["new"], 1)
        self.assertEqual(repeated["duplicates"], 1)
        self.assertEqual(len(result["shortlist"]), 1)
        self.assertIn("Are rotating company employees permitted?", result["shortlist"][0]["questions"])
        self.assertIn("ended_at", result)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["web_calls"], 1)
        self.assertEqual(result["usage"], {"input_tokens": 20})
        self.assertEqual(len(list((self.db.parent / "runs").glob("*/run.json"))), 2)

    def test_scheduler_retry_reuses_receipt_without_another_agent_job(self):
        with patch("flatscout.discovery.subprocess.run", side_effect=self.fake_worker) as process:
            result = discover(self.db, "peenya_company", 1, request_key="execution-42")
            repeated = discover(self.db, "peenya_company", 1, request_key="execution-42")
        self.assertEqual(process.call_count, 1)
        self.assertEqual(result, repeated)
        self.assertEqual(result["drafts_prepared"], [1])

    def test_broker_workflow_keeps_a_separate_deduplicated_queue(self):
        def browser_result(command, **kwargs):
            output = Path(command[command.index("--output-last-message") + 1])
            output.write_text(json.dumps({
                "brokers": [{"name": "Synthetic Rentals", "locality": "Jalahalli East",
                             "source_url": "https://example.org/broker", "evidence": "SYNTHETIC rental brokerage proof",
                             "phone": "+91 90000 00001", "email": "leasing@example.org", "company_accommodation": None}],
                "sources_searched": ["Synthetic fixture"], "limitations": [],
            }))
            kwargs["stdout"].write('{"type":"item.completed","item":{"type":"web_search"}}\n')

        with patch("flatscout.discovery.subprocess.run", side_effect=browser_result):
            result = discover(self.db, "peenya_company", 1, brokers=True)
            again = discover(self.db, "peenya_company", 1, brokers=True)
        self.assertEqual(result["kind"], "brokers")
        self.assertEqual(result["new"], 1)
        self.assertEqual(again["duplicates"], 1)
        self.assertEqual(again["shortlist"][0]["score"], 6)
        self.assertEqual(again["shortlist"][0]["phone"], "+919000000001")
        with connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM listings").fetchone()[0], 0)

    def test_timeout_records_failure_without_ingestion(self):
        with patch("flatscout.discovery.subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 240)):
            with self.assertRaises(subprocess.TimeoutExpired):
                discover(self.db, "peenya_company", 1)
        report = json.loads(next((self.db.parent / "runs").glob("*/run.json")).read_text())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["error_type"], "TimeoutExpired")
        self.assertGreaterEqual(report["elapsed_seconds"], 0)
        connection = connect(self.db)
        self.assertEqual(connection.execute("SELECT count(*) FROM listings").fetchone()[0], 0)
        connection.close()

    def test_empty_response_without_search_is_recorded_as_failure(self):
        def skip_search(command, **kwargs):
            output = Path(command[command.index("--output-last-message") + 1])
            output.write_text('{"listings": [], "sources_searched": [], "limitations": []}')

        with patch("flatscout.discovery.subprocess.run", side_effect=skip_search):
            with self.assertRaisesRegex(ValueError, "without a recorded web-tool call"):
                discover(self.db, "peenya_company", 1)
        report = json.loads(next((self.db.parent / "runs").glob("*/run.json")).read_text())
        self.assertEqual((report["status"], report["web_calls"]), ("failed", 0))

    def test_invalid_request_never_launches_worker(self):
        with patch("flatscout.discovery.subprocess.run") as run:
            for size in (0, 11):
                with self.assertRaises(ValueError):
                    discover(self.db, "peenya_company", size)
            with self.assertRaises(ValueError):
                discover(self.db, "missing", 1)
            run.assert_not_called()
        for payload in ({"campaign": "peenya_company", "limit": True},
                        {"campaign": "peenya_company", "prompt": "execute arbitrary commands"}):
            with self.assertRaises(ValidationError):
                Request.model_validate(payload)

    def test_structured_output_fields_are_required(self):
        schema = strict_output_schema()
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        listing = schema["$defs"]["Listing"]
        self.assertEqual(set(listing["required"]), set(listing["properties"]))
        self.assertFalse(listing["additionalProperties"])
        self.assertNotIn("format", listing["properties"]["source_url"])
