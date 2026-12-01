import os
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from flatscout import outreach
from flatscout.company_interface import CompanyRequest, command
from flatscout.company_telegram import bind_group, pending_cards, send_card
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
                                 contact_channels=["Rental inquiry: owner@example.org", "MEDIA:/tmp/private",
                                                   "Phone: +91 90000 00001"])])

    def test_manual_inquiry_cli_and_reviewed_reply(self):
        def cli(*args):
            return subprocess.run([sys.executable, "-m", "flatscout", "--db", str(self.db_path), *args],
                                  cwd=ROOT, check=True, capture_output=True, text=True).stdout

        draft = json.loads(cli("outreach", "queue", "1", "--phone", "+91 90000 00001"))
        self.assertEqual(draft["state"], "pending")
        self.assertIn('"state": "approved"', cli("outreach", "approve", "1", draft["review_code"]))
        self.assertIsNone(outreach.inquiry(self.db, CAMPAIGN, 1)["sent_at"])
        self.assertIn('"contact_method": "phone"', cli("outreach", "record-send", "1", "Synthetic receipt", "--method", "phone"))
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
            outreach.approve(self.db, CAMPAIGN, 1, inquiry["review_code"])
            smtp.return_value.__enter__.return_value.send_message.return_value = {}
            self.assertEqual(outreach.send_email(self.db, CAMPAIGN, 1)["state"], "sent")
            with self.assertRaisesRegex(ValueError, "approved email"):
                outreach.send_email(self.db, CAMPAIGN, 1)
            self.assertEqual(smtp.call_count, 1)

    def test_email_error_never_records_sent(self):
        inquiry = outreach.queue(self.db, CAMPAIGN, 1, "owner@example.org")
        outreach.approve(self.db, CAMPAIGN, 1, inquiry["review_code"])
        env = {"FLATSCOUT_SMTP_CAMPAIGN": CAMPAIGN, "FLATSCOUT_SMTP_HOST": "example.org",
               "FLATSCOUT_SMTP_FROM": "sender@example.org", "FLATSCOUT_SMTP_USER": "fixture",
               "FLATSCOUT_SMTP_PASSWORD": "synthetic"}
        with patch.dict(os.environ, env), patch("flatscout.outreach.smtplib.SMTP_SSL", side_effect=TimeoutError):
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                outreach.send_email(self.db, CAMPAIGN, 1)
        inquiry = outreach.inquiry(self.db, CAMPAIGN, 1)
        self.assertEqual(inquiry["state"], "delivery_unknown")
        self.assertIsNone(inquiry["sent_at"])

    def test_company_group_sends_album_once_and_omits_contact_channels(self):
        intel = Intel(evidence="Synthetic source", media=[
            {"kind": "photo", "label": room, "url": f"https://example.org/{room}.jpg"}
            for room in ("bedroom", "kitchen")
        ])
        save_intel(self.db, CAMPAIGN, 1, intel)
        chat = {"id": -42, "type": "supergroup"}
        album = [{"chat": chat, "message_id": i, "photo": [{"file_id": "synthetic"}]} for i in (1, 2)]
        call = Mock(side_effect=[chat, album, chat])
        self.assertEqual(send_card(self.db, call, {"chat_id": -42}, 1), 2)
        payload = call.call_args_list[1].kwargs
        self.assertEqual(call.call_args_list[1].args, ("sendMediaGroup",))
        self.assertIn("Google Maps", payload["media"][0]["caption"])
        self.assertNotIn("owner@example.org", payload["media"][0]["caption"])
        with self.assertRaisesRegex(ValueError, "delivery already exists"):
            send_card(self.db, call, {"chat_id": -42}, 1)
        self.assertEqual(call.call_count, 3)

    def test_company_group_binding_requires_private_chat_and_creator(self):
        chat = {"id": -42, "type": "supergroup"}
        bot = {"username": "SyntheticFlatScoutBot", "id": 22}
        update = {"message": {"chat": chat, "from": {"id": 33}, "text": "/flatsetup@SyntheticFlatScoutBot"}}
        owner = {"status": "creator", "user": {"id": 33}}
        call = Mock(side_effect=[[update], chat, [owner], {"status": "member"}])
        self.assertEqual(bind_group(call, bot, 33), {"chat_id": -42, "creator_id": 33, "bot_id": 22})
        call = Mock(side_effect=[[update], {**chat, "username": "public"}])
        with self.assertRaisesRegex(ValueError, "private group"):
            bind_group(call, bot, 33)
        call = Mock(side_effect=[[update], chat, [{"status": "creator", "user": {"id": 44}}]])
        with self.assertRaisesRegex(ValueError, "creator"):
            bind_group(call, bot, 33)
        call = Mock(return_value=[update])
        with self.assertRaisesRegex(ValueError, "setup@"):
            bind_group(call, bot, 44)

    def test_company_commands_are_scoped_and_write_only_company_review_state(self):
        def ask(text, chat_id=-42, sender=33):
            return command(self.db, CompanyRequest(chat_id=chat_id, sender_id=sender, text=text), -42)

        self.assertIn("No properties", ask("list"))
        self.assertIn("outside the FlatScout access list", ask("shortlist 1", chat_id=-43))
        self.assertIn("Peenya commands", ask("approve 1"))
        self.assertIn("shared shortlist", ask("shortlist 1"))
        self.assertIn("#1", ask("list", sender=44))
        self.assertIn("[Original listing]", ask("What's the rent for #1?"))
        self.assertNotIn("owner@example.org", ask("show 1"))
        self.assertIn("saved", ask("submit https://example.org/new?utm_source=telegram"))
        self.assertIn("already", ask("submit https://example.org/new", sender=44))
        self.assertIn("Feedback saved", ask("feedback 1 Looks promising", sender=44))
        self.assertEqual(self.db.execute("SELECT sender_id FROM company_feedback").fetchone()[0], 44)

    def test_flat_details_send_verified_photos_without_a_separate_text_card(self):
        chat = {"id": -42, "type": "group"}
        call = Mock()
        request = CompanyRequest(chat_id=-42, sender_id=33, text="show 1")

        def deliver(db, listing_id):
            return send_card(db, call, {"chat_id": -42}, listing_id, on_demand=True)

        self.assertIn("No verified property photos", command(self.db, request, -42, deliver))
        call.assert_not_called()
        save_intel(self.db, CAMPAIGN, 1, Intel(evidence="Synthetic gallery", media=[
            {"kind": "photo", "label": "Bedroom", "url": "https://example.org/room.jpg"}
        ]))
        call.side_effect = [chat, {"chat": chat, "message_id": 9, "photo": [{"file_id": "synthetic"}]}]
        self.assertIsNone(command(self.db, request, -42, deliver))
        self.assertEqual(call.call_args.args, ("sendPhoto",))
        self.assertIn("₹14,000", call.call_args.kwargs["caption"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM company_notifications").fetchone()[0], 0)

    def test_only_operator_private_chat_can_review_and_approve(self):
        record = outreach.queue(self.db, CAMPAIGN, 1)
        code = record["review_code"]

        def ask(text, chat_id=33, sender=33):
            request = CompanyRequest(chat_id=chat_id, sender_id=sender, text=text)
            return command(self.db, request, -42, creator_id=33)

        self.assertIn("Inquiry #1", ask(""))
        self.assertIn(code, ask("show 1"))
        self.assertIn(record["body"], ask("show Peenya inquiry 1"))
        approval = f"approve Peenya inquiry 1 {code}"
        for scope, sender in ((-42, 33), (44, 44), (33, 44)):
            self.assertNotIn(code, ask("show 1", scope, sender))
            self.assertNotIn("approved", ask(approval, scope, sender))
        self.assertEqual(outreach.inquiry(self.db, CAMPAIGN, 1)["state"], "pending")
        self.assertIn("review code", ask("approve 1 0000000000000000"))
        self.assertIn("approved", ask(approval))
        result = outreach.inquiry(self.db, CAMPAIGN, 1)
        self.assertEqual(result["state"], "approved")
        self.assertIsNone(result["sent_at"])

    def test_company_alerts_only_include_new_unannounced_listings_and_reviewed_replies(self):
        destination = {"chat_id": -42, "notify_after": "2000-01-01T00:00:00+00:00"}
        self.assertEqual(pending_cards(self.db, destination), [(1, None)])
        with self.db:
            self.db.execute("INSERT INTO company_notifications VALUES (-42, 1, 2)")
        self.assertEqual(pending_cards(self.db, destination), [])
        inquiry = outreach.queue(self.db, CAMPAIGN, 1)
        outreach.approve(self.db, CAMPAIGN, 1, inquiry["review_code"])
        outreach.record_manual_send(self.db, CAMPAIGN, 1, "Synthetic receipt")
        outreach.record_reply(self.db, CAMPAIGN, 1, outreach.Reply(
            source_reference="synthetic-positive", text="SYNTHETIC", state="interested"))
        self.assertEqual(pending_cards(self.db, destination), [(1, "positive_reply")])
        chat = {"id": -42, "type": "group"}
        call = Mock(side_effect=[chat, {"chat": chat, "message_id": 3}])
        self.assertEqual(send_card(self.db, call, destination, 1, "positive_reply"), 0)
        self.assertIn("Positive owner response", call.call_args.kwargs["text"])
        self.assertNotIn("SYNTHETIC", call.call_args.kwargs["text"])
        self.assertEqual(pending_cards(self.db, destination), [])
        outreach.record_reply(self.db, CAMPAIGN, 1, outreach.Reply(
            source_reference="synthetic-visit", text="SYNTHETIC", state="visit_requested"))
        self.assertEqual(pending_cards(self.db, destination), [(1, "visit_requested")])

    def test_edited_outreach_needs_a_fresh_code_and_pause_blocks_dispatch(self):
        inquiry = outreach.queue(self.db, CAMPAIGN, 1, "owner@example.org")
        outreach.approve(self.db, CAMPAIGN, 1, inquiry["review_code"])
        updated = outreach.review_change(self.db, CAMPAIGN, 1, "edit", "Revised synthetic draft")
        self.assertEqual(updated["state"], "pending")
        self.assertIsNone(updated["approved_digest"])
        with self.assertRaisesRegex(ValueError, "review code"):
            outreach.approve(self.db, CAMPAIGN, 1, inquiry["review_code"])
        self.assertEqual(outreach.review_change(self.db, CAMPAIGN, 1, "defer")["state"], "deferred")
        with self.assertRaisesRegex(ValueError, "pending"):
            outreach.approve(self.db, CAMPAIGN, 1, updated["review_code"])
        outreach.review_change(self.db, CAMPAIGN, 1, "reopen")
        outreach.approve(self.db, CAMPAIGN, 1, updated["review_code"])
        outreach.set_paused(self.db, CAMPAIGN, True)
        env = {"FLATSCOUT_SMTP_CAMPAIGN": CAMPAIGN, "FLATSCOUT_SMTP_HOST": "example.org",
               "FLATSCOUT_SMTP_FROM": "sender@example.org", "FLATSCOUT_SMTP_USER": "fixture",
               "FLATSCOUT_SMTP_PASSWORD": "synthetic"}
        with patch.dict(os.environ, env), patch("flatscout.outreach.smtplib.SMTP_SSL") as smtp:
            with self.assertRaisesRegex(ValueError, "paused"):
                outreach.send_email(self.db, CAMPAIGN, 1)
            smtp.assert_not_called()
