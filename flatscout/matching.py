import re
from datetime import UTC, datetime

from .models import Campaign, Listing, Match


def normalize_text(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


def match_listing(listing: Listing, campaign: Campaign, now=None) -> Match:
    reasons, questions, exclusions = [], [], []
    score = 0
    if not campaign.active:
        exclusions.append("Campaign is inactive")
    if listing.status in ("unavailable", "rented"):
        exclusions.append("Property is unavailable")
    if listing.listing_type not in ("entire_flat", "unknown"):
        exclusions.append("Not an entire-property rental offer")
    if listing.listing_type == "unknown":
        questions.append("Is this an offer for an entire flat?")

    if listing.locality is None:
        questions.append("What is the exact locality?")
    elif any(
        f" {normalize_text(area)} " in f" {normalize_text(listing.locality)} "
        for area in campaign.target_localities
    ):
        score += 10
        reasons.append("Target locality")
    else:
        exclusions.append("Outside configured localities")

    if listing.bhk is None:
        questions.append("How many bedrooms?")
    elif listing.bhk in campaign.accepted_bhk:
        score += 10
        reasons.append("Accepted BHK")
    else:
        exclusions.append("BHK does not match")

    if listing.monthly_rent is None:
        questions.append("What is the monthly rent?")
    else:
        if campaign.min_rent is not None and listing.monthly_rent < campaign.min_rent:
            exclusions.append("Below configured minimum rent")
        if campaign.max_rent is not None and listing.monthly_rent > campaign.max_rent:
            exclusions.append("Above configured maximum rent")
    if listing.deposit is None:
        questions.append("What is the deposit?")
    elif campaign.max_deposit is not None and listing.deposit > campaign.max_deposit:
        exclusions.append("Above configured maximum deposit")
    if listing.furnishing is None:
        questions.append("What is the furnishing status?")
    elif campaign.furnishing and listing.furnishing not in campaign.furnishing:
        exclusions.append("Furnishing does not match")

    if campaign.requires_company_permission:
        if listing.company_accommodation is False:
            exclusions.append("Company accommodation explicitly refused")
        elif listing.company_accommodation is None:
            questions.append("Are rotating company employees permitted?")
        else:
            reasons.append("Company accommodation explicitly permitted")
    if campaign.prefer_owner and listing.contact_type == "owner":
        score += 3
        reasons.append("Direct owner preferred")
    if listing.verified_at is None:
        questions.append("Is the property still available?")
    if not listing.contact_channels:
        questions.append("How can we contact the advertiser through the source?")

    if listing.published_at is not None:
        age = ((now or datetime.now(UTC)) - listing.published_at).total_seconds() / 86400
        if 0 <= age <= 7:
            score += 5
            reasons.append("Published within seven days")
        elif 7 < age <= 30:
            score += 2
            reasons.append("Published within thirty days")
    else:
        reasons.append("Publication date unknown; discovery is not publication")

    if exclusions:
        qualification = "excluded"
    elif listing.listing_type == "unknown":
        qualification = "review"
    elif questions:
        qualification = "inquiry"
    else:
        qualification = "qualified"
    return Match(qualification=qualification, score=score,
                 reasons=exclusions + reasons, questions=questions)
