"""Company-only Telegram commands over a private Unix socket."""
import argparse
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import re
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
from sqlite3 import Error as SQLiteError
from threading import Event, Thread

from pydantic import Field, HttpUrl, TypeAdapter

from .company_telegram import CAMPAIGN, bot_token, pending_cards, send_card, telegram
from .database import connect, list_listings, normalized_url
from .mobile import clean, property_card
from .models import Model
from .outreach import approve, inquiry, now, offer, record_manual_send, review_change

HELP = ("Peenya commands: /flats · /saved · /flat ID · /saveflat ID · /addflat URL · /feedback ID NOTE.")
OUTREACH_HELP = ("Peenya outreach\n/outreach — list inquiries\n/outreach show ID — review a draft\n"
                 "/outreach approve ID CODE — approve a draft\n/outreach sent ID REFERENCE — record a portal send\n"
                 "/outreach called ID REFERENCE — record a call\n/outreach defer ID or /outreach reject ID — hold a draft")
logger = logging.getLogger(__name__)


class CompanyRequest(Model):
    chat_id: int = Field(strict=True)
    sender_id: int = Field(strict=True, gt=0)
    text: str = Field(max_length=2000)


def operator_outreach(db, text):
    if not text or text.casefold() == "list":
        rows = db.execute("SELECT id FROM outreach WHERE campaign_id=? ORDER BY id DESC LIMIT 10", (CAMPAIGN,))
        items = [inquiry(db, CAMPAIGN, row["id"]) for row in rows]
        listing = "\n".join(f"Inquiry #{item['id']} · Flat #{item['listing_id']} · {item['state'].replace('_', ' ')}"
                            for item in items)
        return (listing + "\n\n" if listing else "") + OUTREACH_HELP

    parsed = re.fullmatch(r"(show|approve|sent|called|defer|reject|reopen)\s+(?:Peenya\s+inquiry\s+)?"
                          r"([1-9][0-9]{0,11})(?:\s+(.+))?", text, flags=re.I)
    if not parsed:
        return OUTREACH_HELP
    action, raw_id, detail = parsed.groups()
    inquiry_id = int(raw_id)
    action = action.casefold()
    try:
        if action == "approve" and detail:
            approve(db, CAMPAIGN, inquiry_id, detail)
            return f"Inquiry #{inquiry_id} approved. Use the reviewed channel to contact the advertiser."
        if action in ("sent", "called") and detail:
            record_manual_send(db, CAMPAIGN, inquiry_id, detail, "phone" if action == "called" else "manual")
            return f"Recorded the contact outcome for inquiry #{inquiry_id}."
        if action in ("defer", "reject", "reopen") and detail is None:
            state = review_change(db, CAMPAIGN, inquiry_id, action)["state"]
            return f"Inquiry #{inquiry_id} is {state}."
        if action == "show" and detail is None:
            item = inquiry(db, CAMPAIGN, inquiry_id)
            channel = {"manual": "Listing portal (manual)", "phone": "Phone (manual)",
                       "email": "Email"}[item["delivery_channel"]]
            recipient, body = item["recipient"], item["body"]
            # Hermes handles attachment directives before formatting its Telegram replies.
            if len(body) + len(recipient) > 3300 or re.search(r"media:|\[\[|```|[\x00\x1b]", recipient + body, re.I):
                return f"Review this draft with the local command `flatscout outreach show {inquiry_id}`."
            card = (f"Peenya inquiry #{inquiry_id} · {item['state'].replace('_', ' ')}\n"
                    f"Channel: {channel}\nRecipient: {recipient}\n\n```\n{body}\n```")
            if item["state"] == "pending" or (item["state"] == "approved" and not item["approved_digest"]):
                card += f"\nApprove this exact draft with:\n`/outreach approve {inquiry_id} {item['review_code']}`"
            return card
    except ValueError as error:
        return str(error)
    return OUTREACH_HELP


def command(db, request, chat_id, deliver_photos=None, *, creator_id=None):
    if request.chat_id == creator_id == request.sender_id:
        return operator_outreach(db, request.text)
    if request.chat_id != chat_id:
        return "This chat is outside the FlatScout access list."
    action, _, argument = request.text.strip().partition(" ")
    action, argument = action.casefold(), argument.strip()
    if action not in ("browse", "list", "show", "shortlist", "submit", "feedback"):
        mentioned = re.findall(r"#([0-9]{1,12})\b", request.text)
        if len(mentioned) == 1 and "?" in request.text:
            action, argument = "show", mentioned[0]
    if action in ("browse", "list") and not argument:
        rows = list_listings(db, CAMPAIGN)
        if action == "list":
            rows = [row for row in rows if row["campaign_status"] == "shortlisted"]
        summary = []
        for row in rows[:10]:
            rent = row["monthly_rent"]
            price = f"₹{rent:,}/month" if rent is not None else "rent unknown"
            summary.append(f"#{row['id']} · {row['bhk'] or '?'} BHK · {price} · "
                           f"{clean(row['locality'] or 'location unknown')}")
        return "\n".join(summary) or "No properties found."
    if action == "submit":
        if not argument:
            return "Use /addflat followed by the listing URL."
        url = TypeAdapter(HttpUrl).validate_python(argument)
        if url.scheme != "https" or url.username or url.password:
            return "Send a public HTTPS listing URL."
        with db:
            added = db.execute("INSERT OR IGNORE INTO company_submissions VALUES (?,?,?)",
                               (normalized_url(url), request.sender_id, now())).rowcount
        return "Listing link saved for review." if added else "This link is already in the review queue."
    if action in ("show", "shortlist", "feedback"):
        ident, _, note = argument.partition(" ")
        if not ident.isascii() or not ident.isdigit() or len(ident) > 12:
            return "Use a listing number from /flats. For example, /flat 13 or /saveflat 13."
        listing_id = int(ident)
        offer(db, CAMPAIGN, listing_id)
        if action == "show" and not note:
            photo_status = ""
            if deliver_photos is not None:
                try:
                    if deliver_photos(db, listing_id):
                        return None  # The caption already contains all property details.
                    photo_status = "\nNo verified property photos saved."
                except ValueError:
                    photo_status = "\nTelegram did not confirm photo delivery."
            card = property_card(db, CAMPAIGN, listing_id, group=True)
            message = db.execute("SELECT message_id FROM company_notifications WHERE chat_id=? AND listing_id=?",
                                 (chat_id, listing_id)).fetchone()
            if message and message["message_id"] and str(chat_id).startswith("-100"):
                card += f"\n[Group property post](https://t.me/c/{str(chat_id)[4:]}/{message['message_id']})"
            return card + photo_status
        if action == "shortlist" and not note:
            with db:
                changed = db.execute("UPDATE campaign_listings SET status='shortlisted' "
                                     "WHERE campaign_id=? AND listing_id=? AND status!='rejected'",
                                     (CAMPAIGN, listing_id)).rowcount
            if not changed:
                return "That property is no longer in the Peenya shortlist."
            return f"Peenya property #{listing_id} added to the shared shortlist."
        if action == "feedback" and note.strip():
            with db:
                db.execute("INSERT INTO company_feedback VALUES (?,?,?,?) ON CONFLICT(listing_id,sender_id) "
                           "DO UPDATE SET note=excluded.note,updated_at=excluded.updated_at",
                           (listing_id, request.sender_id, note.strip(), now()))
            return f"Feedback saved for Peenya property #{listing_id}."
    return HELP


def watch_alerts(db_path, profile, destination, stop):
    while not stop.wait(60):
        try:
            with closing(connect(db_path)) as db:
                alerts = pending_cards(db, destination)[:5]
                if not alerts:
                    continue
                token = bot_token(profile)

                def call(method, **parameters):
                    return telegram(token, method, **parameters)

                if call("getMe")["id"] != destination["bot_id"]:
                    raise ValueError("The configured token does not match the company bot")
                for listing_id, event in alerts:
                    if stop.is_set():
                        return
                    try:
                        send_card(db, call, destination, listing_id, event)
                    except ValueError as error:
                        logger.warning("Company alert for listing %d: %s", listing_id, error)
        except (OSError, ValueError, SQLiteError) as error:
            logger.warning("Company alert check failed (%s)", type(error).__name__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/flatscout.sqlite3"))
    parser.add_argument("--group", type=Path, default=Path("data/hermes-company/group.json"))
    parser.add_argument("--socket", type=Path, default=Path("data/company-interface/api.sock"))
    args = parser.parse_args()
    destination = json.loads(args.group.read_text())
    chat_id, creator_id = destination["chat_id"], destination["creator_id"]
    if type(chat_id) is not int or chat_id >= 0 or type(creator_id) is not int or creator_id <= 0:
        parser.error("Bind the private company group first")

    def deliver_photos(db, listing_id):
        token = bot_token(args.group.parent)
        if int(token.partition(":")[0]) != destination["bot_id"]:
            raise ValueError("The configured token does not match the company bot")

        def call(method, **parameters):
            return telegram(token, method, http_timeout=8, **parameters)

        return send_card(db, call, destination, listing_id, on_demand=True)

    class Handler(StreamRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            try:
                request = CompanyRequest.model_validate_json(self.rfile.readline(8193))
                with closing(connect(args.db)) as db:
                    reply = command(db, request, chat_id, deliver_photos, creator_id=creator_id)
            except ValueError:
                reply = "Invalid command or unknown Peenya listing. " + HELP
            except OSError:
                return
            self.wfile.write(json.dumps({"reply": reply}).encode() + b"\n")

    os.umask(0o077)
    args.socket.parent.mkdir(exist_ok=True)
    if args.socket.parent.stat().st_mode & 0o077:
        parser.error("The socket directory must be private (mode 700)")
    stop = Event()
    try:
        with ThreadingUnixStreamServer(str(args.socket), Handler) as server:
            if "notify_after" in destination:
                Thread(target=watch_alerts, args=(args.db, args.group.parent, destination, stop), daemon=True).start()
            try:
                server.serve_forever()
            finally:
                stop.set()
                args.socket.unlink(missing_ok=True)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
