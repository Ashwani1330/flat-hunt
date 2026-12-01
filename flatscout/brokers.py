"""Public residential rental broker queue for the Peenya campaign."""
import re
from datetime import UTC, datetime

from pydantic import Field, HttpUrl, StrictBool, field_validator, model_validator

from .database import normalized_url
from .matching import normalize_text
from .models import Model
from .outreach import EMAIL


class Broker(Model):
    name: str = Field(min_length=2, max_length=120)
    locality: str = Field(min_length=2, max_length=120)
    source_url: HttpUrl
    evidence: str = Field(min_length=10, max_length=600)
    phone: str | None = None
    email: str | None = None
    company_accommodation: StrictBool | None = None

    @field_validator("source_url")
    @classmethod
    def public_source(cls, url):
        if url.scheme != "https" or url.username or url.password:
            raise ValueError("Use a public HTTPS broker source")
        return url

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value):
        if value is None:
            return None
        digits = re.sub(r"[ ()+-]", "", value)
        if len(digits) == 10:
            digits = "91" + digits
        if not re.fullmatch(r"91[1-9][0-9]{9}", digits):
            raise ValueError("Use a publicly advertised Indian business phone number")
        return "+" + digits

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value):
        if value is not None and not EMAIL.fullmatch(value):
            raise ValueError("Use a publicly advertised business email")
        return value.casefold() if value else None

    @model_validator(mode="after")
    def has_contact(self):
        if not (self.email or self.phone):
            raise ValueError("A broker needs an advertised business contact")
        return self


class BrokerFindings(Model):
    brokers: list[Broker] = Field(max_length=10)
    sources_searched: list[str]
    limitations: list[str]


def store_brokers(db, brokers):
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = [(row["id"], Broker.model_validate_json(row["data"])) for row in db.execute("SELECT id,data FROM brokers")]
        results = []
        for broker in brokers:
            identity = normalize_text(broker.name)
            existing = next((ident for ident, item in rows if
                             (broker.email and broker.email == item.email)
                             or (broker.phone and broker.phone == item.phone)
                             or normalized_url(broker.source_url) == normalized_url(item.source_url)
                             or (identity == normalize_text(item.name) and
                                 normalize_text(broker.locality) == normalize_text(item.locality))), None)
            if existing is not None:
                results.append({"id": existing, "outcome": "duplicate"})
                continue
            key = identity + "|" + normalize_text(broker.locality)
            ident = db.execute("INSERT INTO brokers(identity,data,discovered_at) VALUES (?,?,?)",
                               (key, broker.model_dump_json(), datetime.now(UTC).isoformat())).lastrowid
            rows.append((ident, broker))
            results.append({"id": ident, "outcome": "new"})
    return results


def broker_queue(db, campaign):
    rows = []
    areas = [f" {normalize_text(area)} " for area in campaign.target_localities]
    for row in db.execute("SELECT id,data,discovered_at FROM brokers"):
        broker = Broker.model_validate_json(row["data"])
        locality = f" {normalize_text(broker.locality)} "
        score = (4 * any(area in locality for area in areas)
                 + 3 * (broker.company_accommodation is True) + bool(broker.email) + bool(broker.phone))
        budget = f" up to ₹{campaign.max_rent:,} per month" if campaign.max_rent is not None else ""
        draft = (f"Hi, I'm with {campaign.communication_identity}. Do you handle 1 or 2 BHK rentals "
                 f"around {broker.locality}{budget} for company guest accommodation? "
                 "If so, could you share available options, deposits, and brokerage? Thanks!")
        rows.append(dict(id=row["id"], discovered_at=row["discovered_at"], score=score,
                         suggested_inquiry=draft, **broker.model_dump(mode="json")))
    return sorted(rows, key=lambda row: (-row["score"], row["id"]))
