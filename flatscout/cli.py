import argparse
import csv
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pydantic import ValidationError

from .database import connect, get_campaign, get_listing, ingest, init_campaigns, list_listings
from .models import Campaign, Listing


def read_json(path):
    text = sys.stdin.read() if str(path) == "-" else Path(path).read_text(encoding="utf-8")
    return json.loads(text)


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def csv_cell(value):
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False)
    # Listing text is untrusted; prevent spreadsheet formula execution on export.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def print_inquiry(connection, campaign_id, listing_id):
    campaign = get_campaign(connection, campaign_id)
    row = next((row for row in list_listings(connection, campaign_id) if row["id"] == listing_id), None)
    if row is None:
        raise ValueError(f"Listing {listing_id} is not on the {campaign_id} shortlist")

    print(f"Source: {row['source_url']}")
    if row["contact_channels"]:
        print("Advertised contact: " + json.dumps(row["contact_channels"]))
    property_type = f"{row['bhk']} BHK rental" if row["bhk"] is not None else "rental"
    greeting = f"Hi, I'm with {campaign.communication_identity}. We're" if campaign.data_scope == "company" else "Hi, I'm"
    print(f"\n{greeting} interested in the {property_type} you advertised.")
    print("Is it still available? Could you confirm the monthly rent, deposit, furnishing, "
          "and any maintenance or brokerage charges?")
    if campaign.requires_company_permission and row["company_accommodation"] is None:
        print("Would you allow us to use the flat as guest accommodation for employees who rotate in and out?")
    print("Thanks!")


def main(argv=None):
    parser = argparse.ArgumentParser(description="FlatScout: local rental discovery, no automated outreach")
    parser.add_argument("--db", type=Path, default=Path(os.getenv("FLATSCOUT_DB", "data/flatscout.sqlite3")))
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Initialize DB or reload campaign JSON; preserve listings")
    init.add_argument("--campaign-dir", type=Path, default=Path("campaigns"))
    campaign = commands.add_parser("campaign", help="Show one campaign and its communication identity")
    campaign.add_argument("id")
    schema = commands.add_parser("schema", help="Print the agent submission JSON Schema")
    schema.add_argument("--campaign", action="store_true")
    add = commands.add_parser("add", help="Ingest one JSON object or an array, atomically; '-' reads stdin")
    add.add_argument("file")
    get = commands.add_parser("get", help="Get listing and all submitted observations")
    get.add_argument("id", type=int)
    draft = commands.add_parser("draft", help="Prepare an inquiry for a shortlisted listing")
    draft.add_argument("id", type=int)
    draft.add_argument("--campaign", default="peenya_company")
    listings = commands.add_parser("list", help="Rank relevant offers and show open questions")
    listings.add_argument("--campaign", default="peenya_company")
    listings.add_argument("--all", action="store_true", help="Include excluded/review/rejected records")
    listings.add_argument("--format", choices=("table", "json", "csv"), default="table")
    args = parser.parse_args(argv)
    try:
        if args.command == "schema":
            print_json((Campaign if args.campaign else Listing).model_json_schema())
            return
        # Validate the complete batch/config before any database write.
        if args.command == "init":
            paths = sorted(args.campaign_dir.glob("*.json"))
            if not paths:
                raise ValueError("No campaign JSON files found")
            campaigns = [Campaign.model_validate(read_json(path)) for path in paths]
        elif args.command == "add":
            data = read_json(args.file)
            submissions = data if isinstance(data, list) else [data]
            if not submissions:
                raise ValueError("Submission batch is empty")
            validated = [Listing.model_validate(item) for item in submissions]
        with closing(connect(args.db, create=args.command == "init")) as connection:
            if args.command == "init":
                init_campaigns(connection, campaigns)
                print_json({"database": str(args.db), "campaigns": [c.id for c in campaigns]})
            elif args.command == "campaign":
                print_json(get_campaign(connection, args.id).model_dump(mode="json"))
            elif args.command == "add":
                results = ingest(connection, validated)
                print_json({"new": sum(r["outcome"] == "new" for r in results),
                            "duplicates": sum(r["outcome"] == "duplicate" for r in results),
                            "results": results})
            elif args.command == "get":
                print_json(get_listing(connection, args.id))
            elif args.command == "draft":
                print_inquiry(connection, args.campaign, args.id)
            elif args.command == "list":
                rows = list_listings(connection, args.campaign, include_all=args.all)
                if args.format == "json":
                    print_json(rows)
                elif args.format == "csv":
                    fields = ["id", "qualification", "score", "title", "locality", "bhk", "monthly_rent",
                              "deposit", "furnishing", "contact_type", "company_accommodation",
                              "source_url", "published_at", "discovered_at", "verified_at", "updated_at",
                              "campaign_status", "reasons", "questions", "possible_duplicates", "access_notes"]
                    writer = csv.DictWriter(sys.stdout, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows({key: csv_cell(row[key]) for key in fields} for row in rows)
                else:
                    print("ID\tMATCH\tSCORE\tBHK\tRENT INR/MONTH\tLOCALITY\tTITLE")
                    for row in rows:
                        values = [row["id"], row["qualification"], row["score"], row["bhk"],
                                  row["monthly_rent"], row["locality"], row["title"]]
                        # JSON escaping keeps control characters out of terminal output.
                        print("\t".join(json.dumps(v, ensure_ascii=True) if v is not None else "?"
                                        for v in values))
                        print("  Source: " + json.dumps(row["source_url"]))
                        print("  Why: " + json.dumps(row["reasons"]))
                        print("  Ask: " + json.dumps(row["questions"]))
                        if row["possible_duplicates"]:
                            print("  Review duplicates: " + json.dumps(row["possible_duplicates"]))
    except (OSError, ValueError, ValidationError, sqlite3.Error) as error:
        # Validation messages can include contacts; do not echo submitted data on failure.
        message = ("Invalid structured input; check field types, required fields and schema"
                   if isinstance(error, ValidationError) else str(error))
        parser.exit(2, f"flatscout: {message}\n")
