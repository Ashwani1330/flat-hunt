"""Source-linked property cards for the existing Hermes Telegram bot."""
import re
from datetime import UTC, datetime
from html import escape
from urllib.parse import urlencode
from typing import Literal

from pydantic import Field, HttpUrl, field_validator

from .database import get_campaign
from .models import Model
from .outreach import offer


class Media(Model):
    kind: Literal["photo", "gallery", "video"]
    label: str = Field(min_length=1, max_length=80)
    url: HttpUrl

    @field_validator("url")
    @classmethod
    def public_link(cls, value):
        if value.scheme != "https" or value.username or value.password:
            raise ValueError("Use a public HTTPS media link")
        return value


class Coordinates(Model):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)


class Intel(Model):
    evidence: str = Field(min_length=1, max_length=700)
    media: list[Media] = Field(default_factory=list, max_length=5)
    coordinates: Coordinates | None = None
    nearby: list[str] = Field(default_factory=list, max_length=4)
    concerns: list[str] = Field(default_factory=list, max_length=3)
    observations: list[str] = Field(default_factory=list, max_length=3)


def save_intel(connection, campaign_id, listing_id, intel):
    offer(connection, campaign_id, listing_id)
    with connection:
        connection.execute("INSERT INTO property_intel VALUES (?,?) ON CONFLICT(listing_id) DO UPDATE SET data=excluded.data",
                           (listing_id, intel.model_dump_json()))


def clean(value, length=140):
    # Hermes recognizes MEDIA: and bracket directives. Listing text must stay text.
    text = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value)).split())[:length]
    return re.sub(r"(?i)media:", "media —", text).replace("[[", "[ [")


def safe_link(url):
    # Skip URLs that could be interpreted as attachment directives by the relay.
    value = str(url)
    return value if not re.search(r"media:|\[\[", value, re.IGNORECASE) else "link withheld"


def place_links(row, intel, destination):
    coords = intel.coordinates if intel else None
    place = f"{coords.lat},{coords.lon}" if coords else ", ".join(
        clean(part) for part in (row["address"], row["locality"], "Bengaluru") if part
    )
    if not coords and not (row["address"] or row["locality"]):
        return []
    base = "https://www.google.com/maps/"
    approx = "" if coords else " (approximate)"
    links = [("Google Maps" + approx, base + "search/?" + urlencode({"api": 1, "query": place}))]
    if coords:
        links.append(("Street View near the confirmed coordinates", base + "@?" + urlencode(
            {"api": 1, "map_action": "pano", "viewpoint": place})))
    if destination:
        links.append(("Directions" + approx, base + "dir/?" + urlencode(
            {"api": 1, "origin": place, "destination": destination})))
    return links


def property_card(connection, campaign_id, listing_id, destination=None, *, telegram=False, group=False):
    campaign = get_campaign(connection, campaign_id)
    row = offer(connection, campaign_id, listing_id, include_all=True)
    record = connection.execute("SELECT data FROM property_intel WHERE listing_id=?", (listing_id,)).fetchone()
    intel = Intel.model_validate_json(record["data"]) if record else None
    inquiry = connection.execute("""
        SELECT o.id, CASE
            WHEN o.state='pending' AND r.hold IS NOT NULL THEN r.hold
            WHEN o.state='approved' AND r.approved_digest IS NULL THEN 'needs review'
            WHEN o.state='sent' AND r.contact_method='phone' THEN 'manually called'
            WHEN o.state='sent' AND r.contact_method='manual' THEN 'manually contacted'
            ELSE o.state END AS state
        FROM outreach o LEFT JOIN outreach_review r ON r.outreach_id=o.id
        WHERE o.campaign_id=? AND o.listing_id=?
    """, (campaign_id, listing_id)).fetchone()
    reply = connection.execute("SELECT state FROM outreach_replies WHERE outreach_id=? ORDER BY recorded_at DESC LIMIT 1",
                               (inquiry["id"],)).fetchone() if inquiry else None

    def price(key):
        return f"₹{row[key]:,}" if row[key] is not None else "unknown"

    location = clean(row["address"] or row["locality"] or "unknown")
    status = f"#{inquiry['id']} {inquiry['state'].replace('_', ' ')}" if inquiry else "no inquiry yet"
    published = row["published_at"]
    published_text = "unknown"
    if published:
        timestamp = datetime.fromisoformat(published)
        published_text = f"{timestamp.date()} ({(datetime.now(UTC) - timestamp).days} days ago)"
    lines = [f"FlatScout · {clean(campaign.name)} · #{listing_id}",
             f"{row['bhk'] or '?'} BHK · {price('monthly_rent')}/month · {location}",
             f"Deposit {price('deposit')} · Maintenance {price('maintenance')} · Brokerage {price('brokerage')}",
             f"Furnishing: {clean(row['furnishing'] or 'unknown').replace('_', ' ')}",
             f"Published: {published_text} · Found: {row['discovered_at'][:10]} · Availability: {row['status']}",
             f"Contact: {clean((None if group else row['contact_name']) or row['contact_type'])} · Review: {row['campaign_status']}",
             f"Outreach: {status}" + (f" · Reply: {reply['state'].replace('_', ' ')}" if reply else ""), ""]
    if row["contact_channels"] and not group:
        lines.append("Advertised contact: " + ", ".join(clean(channel, 100) for channel in row["contact_channels"][:2]))
    links = [("Original listing / photos" if group else "Original listing / contact", row["source_url"]),
             *place_links(row, intel, destination)]
    if intel:
        links.extend((clean(link.label), link.url) for link in intel.media
                     if not (telegram or group) or link.kind != "photo")
        if not group:
            for label, items in (("Nearby (source-reported)", intel.nearby), ("Concerns to check", intel.concerns),
                                 ("AI photo observations", intel.observations)):
                if items:
                    lines.append(f"{label}: " + "; ".join(clean(item, 150) for item in items))
            lines.append(f"Enrichment evidence: {clean(intel.evidence, 260)}")
    lines.append("")
    if telegram:
        links = [(label, safe_link(url)) for label, url in links]
        taps = " · ".join(f'<a href="{escape(url)}">{escape(label)}</a>'
                          for label, url in links if url != "link withheld")
        return "\n".join([*(escape(line) for line in lines), taps])
    if group:
        for label, url in links:
            link = safe_link(url).replace("(", "%28").replace(")", "%29")
            if link != "link withheld":
                lines.append(f"[{label.replace('[', '').replace(']', '')}]({link})")
        return "\n".join(lines)
    lines.extend(f"{label}: {safe_link(url)}" for label, url in links)
    return "\n".join(lines)
