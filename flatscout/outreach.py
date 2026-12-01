"""Approval, delivery and operator-reviewed replies for one initial inquiry per lead."""
import os
import json
import re
import secrets
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, HttpUrl, StrictBool, field_validator, model_validator

from .database import get_campaign, list_listings
from .models import Furnishing, Listing, Model, Money

EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
PHONE = re.compile(r"(?<![\w/])(?:\+91[ -]?)?[1-9][0-9 ()-]{8,15}[0-9](?![\w/])")


def phone_number(text):
    digits = re.sub(r"[ ()+-]", "", text.strip())
    if len(digits) == 10:
        digits = "91" + digits
    return "+" + digits if re.fullmatch(r"91[1-9][0-9]{9}", digits) else None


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
    photo_urls: list[HttpUrl] = Field(default_factory=list, max_length=5)
    visit_availability: str | None = Field(default=None, max_length=500)

    @field_validator("photo_urls")
    @classmethod
    def public_photos(cls, urls):
        if any(url.scheme != "https" or url.username or url.password for url in urls):
            raise ValueError("Use HTTPS photo URLs without credentials")
        return urls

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
    target = f" in {row['locality']}" if row["locality"] else ""
    lines = [f"{greeting} interested in the {property_type}{target} you advertised.",
             "Is it still available? Could you confirm the monthly rent, deposit, furnishing, "
             "and any maintenance or brokerage charges?"]
    if campaign.requires_company_permission and row["company_accommodation"] is None:
        lines.append("Would you consider renting it for company guest accommodation?")
    return "\n".join([*lines, "Thanks!"])


def clarification_body(campaign, latest):
    questions = [question for field, question in (
        ("available", "Is the property still available?"),
        ("monthly_rent", "What is the agreed monthly rent?"),
        ("deposit", "What security deposit is required?"),
        ("visit_availability", "When would it be possible to visit?"),
    ) if latest.get(field) is None]
    if campaign.requires_company_permission and latest.get("company_accommodation") is None:
        questions.insert(1, "Would you consider a rental for company guest accommodation?")
    return "\n".join(["Thanks for the update.", *questions[:3]]) if questions else None


def inquiry(connection, campaign_id, inquiry_id):
    row = connection.execute(
        "SELECT o.*, r.hold, r.approved_digest, r.contact_method FROM outreach o "
        "LEFT JOIN outreach_review r ON o.id=r.outreach_id WHERE o.campaign_id=? AND o.id=?", (campaign_id, inquiry_id)
    ).fetchone()
    if row is None:
        raise ValueError(f"Unknown inquiry {inquiry_id} for {campaign_id}")
    record = dict(row)
    if record["hold"] and record["state"] == "pending":
        record["state"] = record["hold"]
    record["review_code"] = message_digest(record)[:16]
    record["delivery_channel"] = ("phone" if record["channel"] == "manual" and record["recipient"].startswith("+91")
                                  else record["channel"])
    return record


def message_digest(record):
    payload = json.dumps([record[key] for key in ("campaign_id", "id", "channel", "recipient", "body")], ensure_ascii=False)
    return sha256(payload.encode()).hexdigest()


def check_approval(record):
    if record["state"] != "approved" or not secrets.compare_digest(record["approved_digest"] or "", message_digest(record)):
        raise ValueError("An approved message with an exact review code is required")


def set_paused(connection, campaign_id, paused):
    get_campaign(connection, campaign_id)
    with connection:
        if paused:
            connection.execute("INSERT OR IGNORE INTO outreach_paused VALUES (?)", (campaign_id,))
        else:
            connection.execute("DELETE FROM outreach_paused WHERE campaign_id=?", (campaign_id,))
    return {"campaign_id": campaign_id, "paused": paused}


def queue(connection, campaign_id, listing_id, email=None, phone=None):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        campaign = get_campaign(connection, campaign_id)
        row = offer(connection, campaign_id, listing_id)
        channel, recipient = delivery_target(row, email, phone)
        existing = connection.execute(
            "SELECT * FROM outreach WHERE campaign_id=? AND (listing_id=? OR (channel=? AND recipient=?))",
            (campaign_id, listing_id, channel, recipient),
        ).fetchone()
        if existing:
            if (existing["listing_id"], existing["channel"], existing["recipient"]) != (listing_id, channel, recipient):
                raise ValueError("An inquiry already exists for this listing or email address in this campaign")
            return inquiry(connection, campaign_id, existing["id"])
        inquiry_id = connection.execute(
            "INSERT INTO outreach(campaign_id,listing_id,channel,recipient,body,state,created_at) "
            "VALUES (?,?,?,?,?,'pending',?)",
            (campaign_id, listing_id, channel, recipient, inquiry_body(campaign, row), now()),
        ).lastrowid
    return inquiry(connection, campaign_id, inquiry_id)


def delivery_target(row, email=None, phone=None):
    if email is not None:
        email = email.strip().casefold()
        advertised = {address.casefold() for c in row["contact_channels"] for address in EMAIL.findall(c)}
        if email not in advertised:
            raise ValueError("Email must be an exact advertised inquiry address for this listing")
        return "email", email
    if phone is not None:
        phone = phone_number(phone)
        advertised = {phone_number(number) for c in row["contact_channels"] for number in PHONE.findall(c)}
        if phone is None or phone not in advertised:
            raise ValueError("Phone must be an exact advertised inquiry number for this listing")
        return "manual", phone
    return "manual", row["source_url"]


def approve(connection, campaign_id, inquiry_id, review_code):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        record = inquiry(connection, campaign_id, inquiry_id)
        offer(connection, campaign_id, record["listing_id"])
        if record["state"] not in ("pending", "approved"):
            raise ValueError("Only a pending inquiry can be approved")
        if not re.fullmatch(r"[a-f0-9]{16}", review_code) or not secrets.compare_digest(record["review_code"], review_code):
            raise ValueError("The review code must match the displayed recipient, channel and draft")
        connection.execute("UPDATE outreach SET state='approved',approved_at=? WHERE id=?", (now(), inquiry_id))
        connection.execute("INSERT INTO outreach_review(outreach_id,approved_digest) VALUES (?,?) "
                           "ON CONFLICT(outreach_id) DO UPDATE SET approved_digest=excluded.approved_digest,hold=NULL",
                           (inquiry_id, message_digest(record)))
    return inquiry(connection, campaign_id, inquiry_id)


def review_change(connection, campaign_id, inquiry_id, action, body=None, *, email=None, phone=None, portal=False):
    if body is not None:
        body = body.strip()
        if not 1 <= len(body) <= 6000 or "\x00" in body:
            raise ValueError("Provide message text up to 6000 characters")
    hold = {"defer": "deferred", "reject": "rejected", "reopen": None, "edit": None}[action]
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        record = inquiry(connection, campaign_id, inquiry_id)
        if record["state"] not in ("pending", "approved", "deferred", "rejected"):
            raise ValueError("Only unsent inquiries can be edited or put on hold")
        channel, recipient = record["channel"], record["recipient"]
        if email is not None or phone is not None or portal:
            channel, recipient = delivery_target(offer(connection, campaign_id, record["listing_id"]), email, phone)
            if connection.execute("SELECT 1 FROM outreach WHERE campaign_id=? AND channel=? AND recipient=? AND id!=?",
                                  (campaign_id, channel, recipient, inquiry_id)).fetchone():
                raise ValueError("Another inquiry already uses that campaign recipient")
        connection.execute("UPDATE outreach SET body=?,channel=?,recipient=?,state='pending',approved_at=NULL WHERE id=?",
                           (record["body"] if body is None else body, channel, recipient, inquiry_id))
        connection.execute("INSERT INTO outreach_review(outreach_id,hold) VALUES (?,?) "
                           "ON CONFLICT(outreach_id) DO UPDATE SET approved_digest=NULL,hold=excluded.hold",
                           (inquiry_id, hold))
    return inquiry(connection, campaign_id, inquiry_id)


def record_manual_send(connection, campaign_id, inquiry_id, reference, method="manual"):
    reference = reference.strip()
    if not reference or len(reference) > 500:
        raise ValueError("Enter the portal confirmation or another delivery reference")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        record = inquiry(connection, campaign_id, inquiry_id)
        check_approval(record)
        if method != record["delivery_channel"]:
            raise ValueError("The recorded contact method must match the approved channel")
        result = connection.execute(
            "UPDATE outreach SET state='sent',sent_at=?,delivery_reference=? "
            "WHERE campaign_id=? AND id=? AND channel='manual' AND state='approved'",
            (now(), "Operator confirmed: " + reference, campaign_id, inquiry_id),
        )
        if not result.rowcount:
            raise ValueError("Only an approved manual inquiry can be recorded as sent")
        connection.execute("UPDATE outreach_review SET contact_method=? WHERE outreach_id=?", (method, inquiry_id))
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
        if connection.execute("SELECT 1 FROM outreach_paused WHERE campaign_id=?", (campaign_id,)).fetchone():
            raise ValueError("Outreach is paused for this campaign")
        row = inquiry(connection, campaign_id, inquiry_id)
        if row["channel"] != "email" or row["state"] != "approved":
            raise ValueError("Only an approved email inquiry can be dispatched")
        check_approval(row)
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
        connection.execute("UPDATE outreach_review SET contact_method='email' WHERE outreach_id=?", (inquiry_id,))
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
            if Reply.model_validate_json(saved["data"]) != reply:
                raise ValueError("That reply reference has different content")
            return False
        stored = connection.execute("SELECT data FROM listings WHERE id=?", (record["listing_id"],)).fetchone()
        updates = reply.model_dump(exclude_none=True, exclude={"text", "source_reference", "state", "available",
                                                               "photo_urls", "visit_availability"})
        availability = {"available": True, "not_available": False}.get(reply.state, reply.available)
        if availability is not None:
            updates.update(status="available" if availability else "unavailable", verified_at=stamp)
        if updates:
            listing = Listing.model_validate(Listing.model_validate_json(stored["data"]).model_dump() | updates)
            connection.execute("UPDATE listings SET data=?,updated_at=? WHERE id=?",
                               (listing.model_dump_json(), stamp, record["listing_id"]))
    return True
