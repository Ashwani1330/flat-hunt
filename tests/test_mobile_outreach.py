import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flatscout import outreach
from flatscout.database import connect, get_listing, ingest, init_campaigns
from flatscout.mobile import Intel, property_card, save_intel
from flatscout.models import Campaign, Listing

ROOT = Path(__file__).resolve().parents[1]
CAMPAIGN = "peenya_company"


class MobileOutreachTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "synthetic.sqlite3"
        self.db = connect(self.db_path, create=True)
        self.addCleanup(self.db.close)
        init_campaigns(self.db, [Campaign.model_validate_json(
            (ROOT / "campaigns/peenya_company.json").read_text())])
        ingest(self.db, [Listing(source="synthetic", source_url="https://example.org/flat/1",
                                 title="Synthetic fixture", listing_type="entire_flat", locality="Peenya",
                                 bhk=1, monthly_rent=14000, evidence="Synthetic fixture",
                                 contact_channels=["Rental inquiry: owner@example.org", "MEDIA:/tmp/private"])])

    def test_manual_inquiry_cli_and_reviewed_reply(self):
        def cli(*args):
            return subprocess.run([sys.executable, "-m", "flatscout", "--db", str(self.db_path), *args],
                                  cwd=ROOT, check=True, capture_output=True, text=True).stdout

        self.assertIn('"state": "pending"', cli("outreach", "queue", "1"))
        self.assertIn('"state": "approved"', cli("outreach", "approve", "1"))
        self.assertIsNone(outreach.inquiry(self.db, CAMPAIGN, 1)["sent_at"])
        self.assertIn('"state": "sent"', cli("outreach", "record-send", "1", "Synthetic receipt"))
        reply_file = Path(self.tmp.name) / "reply.json"
        reply = outreach.Reply(source_reference="synthetic-reply-1", text="SYNTHETIC: Yes, rent is 13500",
                               state="available", available=True, monthly_rent=13500)
        reply_file.write_text(reply.model_dump_json())
        self.assertIn('"reply_recorded": true', cli("outreach", "reply", "1", str(reply_file)))
        self.assertIn('"reply_recorded": false', cli("outreach", "reply", "1", str(reply_file)))
        self.assertIn("Reply: available", cli("card", "1"))
        listing = get_listing(self.db, 1)
        self.assertEqual((listing["monthly_rent"], listing["status"]), (13500, "available"))
        self.assertEqual(listing["observations"][0]["listing"]["monthly_rent"], 14000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM listings").fetchone()[0], 1)

        withdrawn = outreach.Reply(source_reference="synthetic-reply-2", text="SYNTHETIC: Already taken",
                                   state="not_available")
        reply_file.write_text(withdrawn.model_dump_json())
        cli("outreach", "reply", "1", str(reply_file))
        self.assertIn("Availability: unavailable", cli("card", "1"))
        self.assertNotIn('"id": 1', cli("list", "--format", "json"))

    def test_card_media_and_maps_do_not_imply_exact_coordinates_or_attach_files(self):
        intel = Intel(evidence="Synthetic source", media=[{"kind": "photo", "label": "Bedroom",
                                                             "url": "https://example.org/bedroom.jpg"}])
        save_intel(self.db, CAMPAIGN, 1, intel)
        card = property_card(self.db, CAMPAIGN, 1, "Example workplace")
        self.assertIn("Bedroom: https://example.org/bedroom.jpg", card)
        self.assertIn("Directions (approximate)", card)
        self.assertIn("destination=Example+workplace", card)
        self.assertNotIn("Street View", card)
        self.assertNotIn("MEDIA:", card)
        telegram = property_card(self.db, CAMPAIGN, 1, telegram=True)
        self.assertIn('<a href="https://example.org/flat/1">Original listing / contact</a>', telegram)
        self.assertIn("&amp;query=", telegram)
        self.assertNotIn("bedroom.jpg", telegram)

    def test_email_requires_approval_and_records_provider_acceptance_once(self):
        with self.assertRaisesRegex(ValueError, "advertised"):
            outreach.queue(self.db, CAMPAIGN, 1, "other@example.org")
        inquiry = outreach.queue(self.db, CAMPAIGN, 1, "owner@example.org")
        self.assertEqual(outreach.queue(self.db, CAMPAIGN, 1, "owner@example.org")["id"], inquiry["id"])
        env = {"FLATSCOUT_SMTP_CAMPAIGN": CAMPAIGN, "FLATSCOUT_SMTP_HOST": "example.org",
               "FLATSCOUT_SMTP_FROM": "sender@example.org", "FLATSCOUT_SMTP_USER": "fixture",
               "FLATSCOUT_SMTP_PASSWORD": "synthetic"}
        with patch.dict(os.environ, env), patch("flatscout.outreach.smtplib.SMTP_SSL") as smtp:
            with self.assertRaisesRegex(ValueError, "approved email"):
                outreach.send_email(self.db, CAMPAIGN, 1)
            smtp.assert_not_called()
            outreach.approve(self.db, CAMPAIGN, 1)
            smtp.return_value.__enter__.return_value.send_message.return_value = {}
            self.assertEqual(outreach.send_email(self.db, CAMPAIGN, 1)["state"], "sent")
            with self.assertRaisesRegex(ValueError, "approved email"):
                outreach.send_email(self.db, CAMPAIGN, 1)
            self.assertEqual(smtp.call_count, 1)

    def test_email_error_never_records_sent(self):
        outreach.queue(self.db, CAMPAIGN, 1, "owner@example.org")
        outreach.approve(self.db, CAMPAIGN, 1)
        env = {"FLATSCOUT_SMTP_CAMPAIGN": CAMPAIGN, "FLATSCOUT_SMTP_HOST": "example.org",
               "FLATSCOUT_SMTP_FROM": "sender@example.org", "FLATSCOUT_SMTP_USER": "fixture",
               "FLATSCOUT_SMTP_PASSWORD": "synthetic"}
        with patch.dict(os.environ, env), patch("flatscout.outreach.smtplib.SMTP_SSL", side_effect=TimeoutError):
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                outreach.send_email(self.db, CAMPAIGN, 1)
        inquiry = outreach.inquiry(self.db, CAMPAIGN, 1)
        self.assertEqual(inquiry["state"], "delivery_unknown")
        self.assertIsNone(inquiry["sent_at"])
