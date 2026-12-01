import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .matching import match_listing, normalize_text
from .models import Campaign, Listing

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    source_listing_id TEXT,
    data TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source, source_listing_id)
);
CREATE TABLE IF NOT EXISTS observations (
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    normalized_url TEXT NOT NULL,
    data TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    UNIQUE(listing_id, data)
);
CREATE INDEX IF NOT EXISTS observation_url ON observations(normalized_url);
CREATE TABLE IF NOT EXISTS campaign_listings (
    campaign_id TEXT NOT NULL REFERENCES campaigns(id),
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    status TEXT NOT NULL DEFAULT 'new'
        CHECK(status IN ('new', 'shortlisted', 'rejected')),
    PRIMARY KEY(campaign_id, listing_id)
);
CREATE TABLE IF NOT EXISTS property_intel (
    listing_id INTEGER PRIMARY KEY REFERENCES listings(id),
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS brokers (
    id INTEGER PRIMARY KEY,
    identity TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL,
    discovered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outreach (
    id INTEGER PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    listing_id INTEGER NOT NULL,
    channel TEXT NOT NULL CHECK(channel IN ('manual', 'email')),
    recipient TEXT NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending', 'approved', 'sending', 'sent', 'delivery_unknown', 'opted_out')),
    created_at TEXT NOT NULL,
    approved_at TEXT,
    attempted_at TEXT,
    sent_at TEXT,
    delivery_reference TEXT,
    UNIQUE(campaign_id, listing_id),
    FOREIGN KEY(campaign_id, listing_id) REFERENCES campaign_listings(campaign_id, listing_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS outreach_email_recipient ON outreach(campaign_id, recipient) WHERE channel='email';
CREATE UNIQUE INDEX IF NOT EXISTS outreach_phone_recipient ON outreach(campaign_id, recipient)
    WHERE channel='manual' AND recipient LIKE '+91%';
CREATE TABLE IF NOT EXISTS outreach_review (
    outreach_id INTEGER PRIMARY KEY REFERENCES outreach(id),
    approved_digest TEXT,
    hold TEXT CHECK(hold IN ('deferred', 'rejected')),
    contact_method TEXT CHECK(contact_method IN ('manual', 'phone', 'email'))
);
CREATE TABLE IF NOT EXISTS outreach_paused (
    campaign_id TEXT PRIMARY KEY REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS outreach_replies (
    outreach_id INTEGER NOT NULL REFERENCES outreach(id),
    source_reference TEXT NOT NULL,
    state TEXT NOT NULL,
    data TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY(outreach_id, source_reference)
);
CREATE TABLE IF NOT EXISTS company_notifications (
    chat_id INTEGER NOT NULL,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    message_id INTEGER,
    PRIMARY KEY(chat_id, listing_id)
);
CREATE TABLE IF NOT EXISTS company_reply_notifications (
    chat_id INTEGER NOT NULL,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    event TEXT NOT NULL CHECK(event IN ('positive_reply', 'visit_requested')),
    message_id INTEGER,
    PRIMARY KEY(chat_id, listing_id, event)
);
CREATE TABLE IF NOT EXISTS company_submissions (
    url TEXT PRIMARY KEY,
    sender_id INTEGER NOT NULL,
    submitted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS company_feedback (
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    sender_id INTEGER NOT NULL,
    note TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(listing_id, sender_id)
);
"""


def connect(path: Path, *, create=False):
    if not create and not path.is_file():
        raise ValueError(f"Database not found: {path}. Run init first.")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def init_campaigns(connection, campaigns: list[Campaign]):
    if len({campaign.id for campaign in campaigns}) != len(campaigns):
        raise ValueError("Duplicate campaign IDs")
    connection.executescript(SCHEMA)
    with connection:
        for campaign in campaigns:
            connection.execute(
                "INSERT INTO campaigns VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (campaign.id, campaign.model_dump_json()),
            )
            connection.execute(
                "INSERT OR IGNORE INTO campaign_listings(campaign_id, listing_id) "
                "SELECT ?, id FROM listings", (campaign.id,),
            )


def get_campaign(connection, campaign_id):
    row = connection.execute("SELECT data FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown campaign: {campaign_id}")
    return Campaign.model_validate_json(row["data"])


def normalized_url(url):
    parts = urlsplit(str(url))
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if not key.casefold().startswith("utm_")
             and key.casefold() not in ("gclid", "fbclid")]
    # Preserve meaningful query parameters and path case; either can identify a flat.
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") or "/",
                       urlencode(sorted(query)), ""))


def possible_duplicates(connection, listing, *, exclude_id=None):
    # shortcut: scan the small local dataset, add indexes when lead volume makes review slow.
    matches = []
    for row in connection.execute("SELECT id, data FROM listings ORDER BY id"):
        if row["id"] == exclude_id:
            continue
        other = Listing.model_validate_json(row["data"])
        signals = []
        if listing.contact_channels and other.contact_channels:
            def channel_key(value):
                digits = re.sub(r"\D", "", value)
                return digits if len(digits) >= 7 else value.strip().casefold()
            if {channel_key(c) for c in listing.contact_channels} & {
                channel_key(c) for c in other.contact_channels
            }:
                signals.append("Shared advertised contact; may be different flats")
        if (listing.locality and other.locality
                and normalize_text(listing.locality) == normalize_text(other.locality)
                and listing.bhk is not None and listing.bhk == other.bhk
                and listing.monthly_rent is not None and listing.monthly_rent == other.monthly_rent):
            signals.append("Same locality, BHK and rent")
        if (listing.description and other.description
                and normalize_text(listing.description) == normalize_text(other.description)):
            signals.append("Same normalized description")
        if signals:
            matches.append({"id": row["id"], "signals": signals})
    return matches


def ingest(connection, listings: list[Listing]):
    results = []
    # Serialize identity checks and writes so concurrent invocations cannot add duplicates.
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for listing in listings:
            url = normalized_url(listing.source_url)
            rows = connection.execute(
                "SELECT listing_id AS id FROM observations WHERE normalized_url=? "
                "UNION SELECT id FROM listings WHERE source=? AND source_listing_id=?",
                (url, listing.source, listing.source_listing_id),
            ).fetchall()
            if len(rows) > 1:
                raise ValueError("Conflicting URL/source ID identities; review manually")
            now = datetime.now(UTC).isoformat()
            payload = json.dumps(listing.model_dump(mode="json"), sort_keys=True)
            if rows:
                listing_id = rows[0]["id"]
                existing = connection.execute(
                    "SELECT source, source_listing_id FROM listings WHERE id=?", (listing_id,),
                ).fetchone()
                if (listing.source_listing_id and existing["source_listing_id"]
                        and (listing.source, listing.source_listing_id)
                        != (existing["source"], existing["source_listing_id"])):
                    raise ValueError("URL has a different source ID; review manually")
                if listing.source_listing_id and existing["source_listing_id"] is None:
                    connection.execute(
                        "UPDATE listings SET source=?, source_listing_id=? WHERE id=?",
                        (listing.source, listing.source_listing_id, listing_id),
                    )
                outcome = "duplicate"
            else:
                listing_id = connection.execute(
                    "INSERT INTO listings(source, source_listing_id, data, discovered_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (listing.source, listing.source_listing_id, payload, now, now),
                ).lastrowid
                outcome = "new"
            added = connection.execute(
                "INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?)",
                (listing_id, url, payload, now),
            ).rowcount
            if added:
                connection.execute("UPDATE listings SET updated_at=? WHERE id=?", (now, listing_id))
            connection.execute(
                "INSERT OR IGNORE INTO campaign_listings(campaign_id, listing_id) "
                "SELECT id, ? FROM campaigns", (listing_id,),
            )
            results.append({"id": listing_id, "outcome": outcome,
                            "possible_duplicates": possible_duplicates(
                                connection, listing, exclude_id=listing_id)})
    return results


def get_listing(connection, listing_id):
    row = connection.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown listing: {listing_id}")
    data = json.loads(row["data"])
    data.update(id=row["id"], discovered_at=row["discovered_at"], updated_at=row["updated_at"])
    data["observations"] = [
        {"observed_at": item["observed_at"], "listing": json.loads(item["data"])}
        for item in connection.execute(
            "SELECT data, observed_at FROM observations WHERE listing_id=? ORDER BY rowid",
            (listing_id,),
        )
    ]
    return data


def list_listings(connection, campaign_id, *, include_all=False):
    campaign = get_campaign(connection, campaign_id)
    results = []
    for row in connection.execute(
        "SELECT l.*, c.status AS campaign_status FROM listings l "
        "JOIN campaign_listings c ON l.id=c.listing_id WHERE c.campaign_id=?", (campaign_id,),
    ):
        listing = Listing.model_validate_json(row["data"])
        match = match_listing(listing, campaign)
        if not include_all and (match.qualification in ("excluded", "review")
                                or row["campaign_status"] == "rejected"):
            continue
        data = listing.model_dump(mode="json")
        data.update(id=row["id"], discovered_at=row["discovered_at"], updated_at=row["updated_at"],
                    campaign_status=row["campaign_status"], **match.model_dump())
        data["possible_duplicates"] = possible_duplicates(connection, listing, exclude_id=row["id"])
        results.append(data)
    # No discovery-time boost: an unknown publication date remains unknown.
    return sorted(results, key=lambda item: (item["score"], item["published_at"] or "", -item["id"]),
                  reverse=True)
