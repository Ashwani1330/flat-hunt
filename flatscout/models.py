from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl,
    StrictBool, field_validator, model_validator,
)

Money = Annotated[int, Field(strict=True, ge=0)]
BHK = Annotated[int, Field(strict=True, ge=1, le=20)]
ContactType = Literal["owner", "broker", "tenant", "unknown"]
Furnishing = Literal["unfurnished", "semi_furnished", "furnished"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Campaign(Model):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    communication_identity: str = Field(min_length=1)
    data_scope: Literal["company", "personal"]
    target_localities: list[str] = Field(min_length=1)
    accepted_bhk: list[BHK] = Field(default_factory=lambda: [1, 2], min_length=1)
    min_rent: Money | None = None
    max_rent: Money | None = None
    max_deposit: Money | None = None
    furnishing: list[Furnishing] = Field(default_factory=list)
    requires_company_permission: StrictBool = False
    prefer_owner: StrictBool = False
    active: StrictBool = True

    @field_validator("target_localities")
    @classmethod
    def nonempty_localities(cls, values):
        if any(not value.strip() for value in values):
            raise ValueError("target localities must be nonempty")
        return [value.strip() for value in values]

    @model_validator(mode="after")
    def rent_bounds(self):
        if self.min_rent is not None and self.max_rent is not None:
            if self.min_rent > self.max_rent:
                raise ValueError("min_rent must not exceed max_rent")
        return self


class Listing(Model):
    source: str = Field(min_length=1, max_length=200)
    source_listing_id: str | None = Field(default=None, min_length=1)
    source_url: HttpUrl
    title: str = Field(min_length=1, max_length=1000)
    description: str | None = Field(default=None, max_length=10000)
    listing_type: Literal["entire_flat", "shared_flat", "wanted", "other", "unknown"] = "unknown"
    locality: str | None = Field(default=None, min_length=1)
    address: str | None = None
    bhk: BHK | None = None
    monthly_rent: Money | None = None
    deposit: Money | None = None
    maintenance: Money | None = None
    brokerage: Money | None = None
    furnishing: Furnishing | None = None
    availability: str | None = None
    contact_type: ContactType = "unknown"
    contact_name: str | None = None
    # Only channels explicitly advertised for rental inquiries, never inferred.
    contact_channels: list[str] = Field(default_factory=list)
    company_accommodation: StrictBool | None = None
    published_at: AwareDatetime | None = None
    verified_at: AwareDatetime | None = None
    status: Literal["unverified", "available", "unavailable", "rented"] = "unverified"
    evidence: str = Field(min_length=1, max_length=10000)
    access_notes: str | None = None

    @model_validator(mode="after")
    def source_name(self):
        # Agent brand labels vary; source IDs need one stable platform namespace.
        self.source = self.source_url.host.removeprefix("www.")
        return self

    @field_validator("source_url")
    @classmethod
    def no_url_credentials(cls, value):
        if value.username or value.password:
            raise ValueError("source URL must not contain credentials")
        return value

    @field_validator("published_at", "verified_at")
    @classmethod
    def past_timestamp(cls, value):
        if value is not None:
            value = value.astimezone(UTC)
            if value > datetime.now(UTC):
                raise ValueError("publication and verification cannot be in the future")
        return value


class Match(Model):
    qualification: Literal["qualified", "inquiry", "review", "excluded"]
    score: int
    reasons: list[str]
    questions: list[str]
