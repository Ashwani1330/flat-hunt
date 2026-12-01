"""Approval, delivery and operator-reviewed replies for one initial inquiry per lead."""
import os
import re
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, StrictBool, model_validator

from .database import get_campaign, list_listings
from .models import Furnishing, Listing, Model, Money

EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


class Reply(Model):
    source_reference: str = Field(min_length=1, max_length=500)
    text: str = Field(min_length=1, max_length=8000)
    state: Literal["needs_info", "available", "not_available", "interested", "visit_requested",
                   "manual_call", "rejected", "finalized"]
    available: StrictBool | None = None
    monthly_rent: Money | None = None
    deposit: Money | None = None
    maintenance: Money | None = None
    brokerage: Money | None = None
    furnishing: Furnishing | None = None
    company_accommodation: StrictBool | None = None
    address: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def consistent_availability(self):
        if (self.state, self.available) in (("available", False), ("not_available", True)):
            raise ValueError("Reply availability disagrees with the conversation state")
        return self


def now():
    return datetime.now(UTC).isoformat()


def offer(connection, campaign_id, listing_id, *, include_all=False):
    rows = list_listings(connection, campaign_id, include_all=include_all)
    row = next((item for item in rows if item["id"] == listing_id), None)
    if row is None:
        raise ValueError(f"Listing {listing_id} is not on the {campaign_id} shortlist")
    return row


def inquiry_body(campaign, row):
    property_type = f"{row['bhk']} BHK rental" if row["bhk"] is not None else "rental"
    greeting = (f"Hi, I'm with {campaign.communication_identity}. We're"
                if campaign.data_scope == "company" else "Hi, I'm")
    lines = [f"{greeting} interested in the {property_type} you advertised.",
             "Is it still available? Could you confirm the monthly rent, deposit, furnishing, "
             "and any maintenance or brokerage charges?"]
    if campaign.requires_company_permission and row["company_accommodation"] is None:
        lines.append("Would you consider renting it for company guest accommodation?")
    return "\n".join([*lines, "Thanks!"])


def inquiry(connection, campaign_id, inquiry_id):
    row = connection.execute(
        "SELECT * FROM outreach WHERE campaign_id=? AND id=?", (campaign_id, inquiry_id)
    ).fetchone()
    if row is None:
        raise ValueError(f"Unknown inquiry {inquiry_id} for {campaign_id}")
    return dict(row)


def queue(connection, campaign_id, listing_id, email=None):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        campaign = get_campaign(connection, campaign_id)
        row = offer(connection, campaign_id, listing_id)
        if email is not None:
            email = email.strip().casefold()
            advertised = {address.casefold() for c in row["contact_channels"] for address in EMAIL.findall(c)}
            if email not in advertised:
                raise ValueError("Email must be an exact advertised inquiry address for this listing")
        channel, recipient = ("email", email) if email is not None else ("manual", row["source_url"])
        existing = connection.execute(
            "SELECT * FROM outreach WHERE campaign_id=? AND (listing_id=? OR (channel='email' AND recipient=?))",
            (campaign_id, listing_id, email),
        ).fetchone()
        if existing:
            if (existing["listing_id"], existing["channel"], existing["recipient"]) != (listing_id, channel, recipient):
                raise ValueError("An inquiry already exists for this listing or email address in this campaign")
            return dict(existing)
        inquiry_id = connection.execute(
            "INSERT INTO outreach(campaign_id,listing_id,channel,recipient,body,state,created_at) "
            "VALUES (?,?,?,?,?,'pending',?)",
            (campaign_id, listing_id, channel, recipient, inquiry_body(campaign, row), now()),
        ).lastrowid
    return inquiry(connection, campaign_id, inquiry_id)


def approve(connection, campaign_id, inquiry_id):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        record = inquiry(connection, campaign_id, inquiry_id)
        offer(connection, campaign_id, record["listing_id"])
        if record["state"] != "pending":
            raise ValueError("Only a pending inquiry can be approved")
        connection.execute("UPDATE outreach SET state='approved',approved_at=? WHERE id=?", (now(), inquiry_id))
    return inquiry(connection, campaign_id, inquiry_id)


def record_manual_send(connection, campaign_id, inquiry_id, reference):
    reference = reference.strip()
    if not reference or len(reference) > 500:
        raise ValueError("Enter the portal confirmation or another delivery reference")
    with connection:
        result = connection.execute(
            "UPDATE outreach SET state='sent',sent_at=?,delivery_reference=? "
            "WHERE campaign_id=? AND id=? AND channel='manual' AND state='approved'",
            (now(), "Operator confirmed: " + reference, campaign_id, inquiry_id),
        )
        if not result.rowcount:
            raise ValueError("Only an approved manual inquiry can be recorded as sent")
    return inquiry(connection, campaign_id, inquiry_id)


def send_email(connection, campaign_id, inquiry_id):
    env = os.environ
    if env.get("FLATSCOUT_SMTP_CAMPAIGN") != campaign_id or not all(
        env.get(f"FLATSCOUT_SMTP_{key}") for key in ("HOST", "USER", "PASSWORD", "FROM")
    ):
        raise ValueError("Configure an SMTP sender explicitly for this campaign before sending")
    sender = env["FLATSCOUT_SMTP_FROM"]
    port = int(env.get("FLATSCOUT_SMTP_PORT", "465"))
    limit = int(env.get("FLATSCOUT_SMTP_DAILY_LIMIT", "5"))
    if not EMAIL.fullmatch(sender) or not 1 <= port <= 65535 or not 1 <= limit <= 50:
        raise ValueError("Invalid SMTP sender, port or daily limit")
    start = datetime.now(ZoneInfo("Asia/Kolkata")).replace(hour=0, minute=0, second=0, microsecond=0)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row = inquiry(connection, campaign_id, inquiry_id)
        if row["channel"] != "email" or row["state"] != "approved":
            raise ValueError("Only an approved email inquiry can be dispatched")
        offer(connection, campaign_id, row["listing_id"])
        count = connection.execute("SELECT COUNT(*) FROM outreach WHERE campaign_id=? AND attempted_at>=?",
                                   (campaign_id, start.astimezone(UTC).isoformat())).fetchone()[0]
        if count >= limit:
            raise ValueError("The campaign reached its daily email attempt limit")
        connection.execute("UPDATE outreach SET state='sending',attempted_at=? WHERE id=?", (now(), inquiry_id))

    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, row["recipient"], "Inquiry about your rental listing"
    message.set_content(row["body"])
    try:
        with smtplib.SMTP_SSL(env["FLATSCOUT_SMTP_HOST"], port, timeout=15, context=ssl.create_default_context()) as smtp:
            smtp.login(env["FLATSCOUT_SMTP_USER"], env["FLATSCOUT_SMTP_PASSWORD"])
            if smtp.send_message(message):
                raise RuntimeError("SMTP refused the message")
    except (OSError, RuntimeError, smtplib.SMTPException):
        with connection:
            connection.execute("UPDATE outreach SET state='delivery_unknown',delivery_reference=? WHERE id=?",
                               ("SMTP dispatch did not confirm acceptance. Check the sender before retrying.", inquiry_id))
        raise ValueError("Email dispatch failed or was unconfirmed. Review the stored outcome.") from None
    with connection:
        connection.execute("UPDATE outreach SET state='sent',sent_at=?,delivery_reference=? WHERE id=?",
                           (now(), "SMTP server accepted the message", inquiry_id))
    return inquiry(connection, campaign_id, inquiry_id)


def opt_out(connection, campaign_id, inquiry_id):
    with connection:
        result = connection.execute("UPDATE outreach SET state='opted_out' WHERE campaign_id=? AND id=? AND state!='sending'",
                                    (campaign_id, inquiry_id))
        if not result.rowcount:
            raise ValueError("Unknown inquiry or dispatch is still in progress")
    return inquiry(connection, campaign_id, inquiry_id)


def record_reply(connection, campaign_id, inquiry_id, reply):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        record = inquiry(connection, campaign_id, inquiry_id)
        if record["sent_at"] is None:
            raise ValueError("Record the successful send before attaching a reply")
        stamp = now()
        result = connection.execute(
            "INSERT OR IGNORE INTO outreach_replies VALUES (?,?,?,?,?)",
            (inquiry_id, reply.source_reference, reply.state, reply.model_dump_json(), stamp),
        )
        if not result.rowcount:
            saved = connection.execute("SELECT data FROM outreach_replies WHERE outreach_id=? AND source_reference=?",
                                       (inquiry_id, reply.source_reference)).fetchone()
            if saved["data"] != reply.model_dump_json():
                raise ValueError("That reply reference has different content")
            return False
        stored = connection.execute("SELECT data FROM listings WHERE id=?", (record["listing_id"],)).fetchone()
        updates = reply.model_dump(exclude_none=True, exclude={"text", "source_reference", "state", "available"})
        availability = {"available": True, "not_available": False}.get(reply.state, reply.available)
        if availability is not None:
            updates.update(status="available" if availability else "unavailable", verified_at=stamp)
        if updates:
            listing = Listing.model_validate(Listing.model_validate_json(stored["data"]).model_dump() | updates)
            connection.execute("UPDATE listings SET data=?,updated_at=? WHERE id=?",
                               (listing.model_dump_json(), stamp, record["listing_id"]))
    return True
