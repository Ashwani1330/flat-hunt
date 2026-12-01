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
from .outreach import now, offer

HELP = ("Peenya commands: /flatscout browse · list · show ID · shortlist ID · "
        "submit URL · feedback ID NOTE. You can also mention the bot with one of those actions.")
logger = logging.getLogger(__name__)


class CompanyRequest(Model):
    chat_id: int = Field(strict=True, lt=0)
    sender_id: int = Field(strict=True, gt=0)
    text: str = Field(max_length=2000)


def command(db, request, chat_id):
    if request.chat_id != chat_id:
        return "This bot is available only in the private Peenya group."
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
            return "Use a Peenya listing number from /flatscout browse."
        listing_id = int(ident)
        offer(db, CAMPAIGN, listing_id)
        if action == "show" and not note:
            card = property_card(db, CAMPAIGN, listing_id, group=True)
            message = db.execute("SELECT message_id FROM company_notifications WHERE chat_id=? AND listing_id=?",
                                 (chat_id, listing_id)).fetchone()
            if message and message["message_id"] and str(chat_id).startswith("-100"):
                card += f"\n[Group property post](https://t.me/c/{str(chat_id)[4:]}/{message['message_id']})"
            return card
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
    chat_id = destination["chat_id"]
    if type(chat_id) is not int or chat_id >= 0:
        parser.error("Bind the private company group first")

    class Handler(StreamRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            try:
                request = CompanyRequest.model_validate_json(self.rfile.readline(8193))
                with closing(connect(args.db)) as db:
                    reply = command(db, request, chat_id)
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
