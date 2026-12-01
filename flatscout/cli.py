import argparse
import csv
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pydantic import ValidationError

from . import outreach
from .brokers import broker_queue
from .database import connect, get_campaign, get_listing, ingest, init_campaigns, list_listings
from .mobile import Intel, property_card, save_intel
from .models import Campaign, Listing
from .status import operational_status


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
    row = outreach.offer(connection, campaign_id, listing_id)
    print(f"Source: {row['source_url']}")
    if row["contact_channels"]:
        print("Advertised contact: " + json.dumps(row["contact_channels"]))
    print("\n" + outreach.inquiry_body(campaign, row))


def manage_outreach(connection, args):
    campaign, ident = args.campaign, getattr(args, "id", None)
    match args.action:
        case "queue":
            return outreach.queue(connection, campaign, ident, args.email, args.phone)
        case "show":
            record = outreach.inquiry(connection, campaign, ident)
            record["replies"] = [json.loads(row["data"]) for row in connection.execute(
                "SELECT data FROM outreach_replies WHERE outreach_id=? ORDER BY recorded_at", (ident,))]
            if record["replies"] and record["replies"][-1]["state"] == "needs_info":
                record["suggested_follow_up"] = outreach.clarification_body(get_campaign(connection, campaign),
                                                                           record["replies"][-1])
            return record
        case "list":
            rows = connection.execute("SELECT id FROM outreach WHERE campaign_id=? ORDER BY id DESC LIMIT 20", (campaign,))
            return [outreach.inquiry(connection, campaign, row["id"]) for row in rows]
        case "approve":
            return outreach.approve(connection, campaign, ident, args.review_code)
        case "edit":
            body = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
            return outreach.review_change(connection, campaign, ident, args.action, body,
                                          email=args.email, phone=args.phone, portal=args.portal)
        case "defer" | "reject" | "reopen":
            return outreach.review_change(connection, campaign, ident, args.action)
        case "pause" | "unpause":
            return outreach.set_paused(connection, campaign, args.action == "pause")
        case "record-send":
            return outreach.record_manual_send(connection, campaign, ident, args.reference, args.method)
        case "send-email":
            return outreach.send_email(connection, campaign, ident)
        case "opt-out":
            return outreach.opt_out(connection, campaign, ident)
        case "reply":
            added = outreach.record_reply(connection, campaign, ident, outreach.Reply.model_validate(read_json(args.file)))
            return {"inquiry_id": ident, "reply_recorded": added}


def main(argv=None):
    parser = argparse.ArgumentParser(description="FlatScout: local rental discovery and approved outreach")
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
    card = commands.add_parser("card", help="Print a source-linked mobile property card")
    enrich = commands.add_parser("enrich", help="Save reviewed property evidence and media links")
    review = commands.add_parser("review", help="Shortlist or reject a saved property")
    for command in (card, enrich, review):
        command.add_argument("id", type=int)
        command.add_argument("--campaign", default="peenya_company")
    card.add_argument("--destination", help="Optional destination for Google Maps directions")
    card.add_argument("--telegram", action="store_true", help="Use compact HTML links for Telegram")
    enrich.add_argument("file")
    review.add_argument("status", choices=("shortlisted", "rejected"))
    outreach_parser = commands.add_parser("outreach", help="Manage inquiry approval, contact and replies")
    actions = outreach_parser.add_subparsers(dest="action", required=True)
    for action in ("queue", "show", "list", "approve", "edit", "defer", "reject", "reopen", "pause", "unpause",
                   "record-send", "send-email", "opt-out", "reply"):
        action_parser = actions.add_parser(action)
        if action not in ("list", "pause", "unpause"):
            action_parser.add_argument("id", type=int, help="Listing ID for queue, inquiry ID for other actions")
        action_parser.add_argument("--campaign", default="peenya_company")
        if action in ("queue", "edit"):
            delivery = action_parser.add_mutually_exclusive_group()
            delivery.add_argument("--email", help="Exact advertised email")
            delivery.add_argument("--phone", help="Exact advertised phone for a manual call")
            if action == "edit":
                delivery.add_argument("--portal", action="store_true", help="Use the original listing's contact route")
        if action == "record-send":
            action_parser.add_argument("reference", help="Reported portal confirmation or delivery reference")
            action_parser.add_argument("--method", choices=("manual", "phone"), default="manual")
        elif action == "approve":
            action_parser.add_argument("review_code", help="Review code printed for the exact draft")
        elif action == "edit":
            action_parser.add_argument("file", help="Revised message text file, or '-' for stdin")
        elif action == "reply":
            action_parser.add_argument("file", help="Reviewed structured reply JSON")
    listings = commands.add_parser("list", help="Rank relevant offers and show open questions")
    listings.add_argument("--campaign", default="peenya_company")
    listings.add_argument("--all", action="store_true", help="Include excluded/review/rejected records")
    listings.add_argument("--format", choices=("table", "json", "csv"), default="table")
    commands.add_parser("brokers", help="Print the Peenya broker queue and suggested inquiries")
    status = commands.add_parser("status", help="Show discovery schedule, recent runs and outreach status")
    status.add_argument("--campaign", default="peenya_company")
    status.add_argument("--n8n-db", type=Path, default=Path("data/n8n/database.sqlite"))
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
            elif args.command == "card":
                print(property_card(connection, args.campaign, args.id, args.destination, telegram=args.telegram))
            elif args.command == "enrich":
                save_intel(connection, args.campaign, args.id, Intel.model_validate(read_json(args.file)))
                print_json({"listing_id": args.id, "enriched": True})
            elif args.command == "review":
                with connection:
                    result = connection.execute("UPDATE campaign_listings SET status=? WHERE campaign_id=? AND listing_id=?",
                                                (args.status, args.campaign, args.id))
                    if not result.rowcount:
                        raise ValueError("Unknown listing for this campaign")
                print_json({"campaign": args.campaign, "listing_id": args.id, "status": args.status})
            elif args.command == "outreach":
                print_json(manage_outreach(connection, args))
            elif args.command == "brokers":
                print_json(broker_queue(connection, get_campaign(connection, "peenya_company")))
            elif args.command == "status":
                print_json(operational_status(connection, args.db, args.campaign, args.n8n_db))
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
