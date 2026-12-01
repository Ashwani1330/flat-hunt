"""Bind a dedicated bot to one private group and send a Peenya property card."""
import argparse
import json
import os
import re
from html import unescape
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from .database import connect, list_listings
from .mobile import Intel, property_card
from .outreach import now, offer

CAMPAIGN = "peenya_company"
REPLY_ALERTS = {"positive_reply": "Positive owner response", "visit_requested": "Visit requested · confirm a time"}
COMPANY_COMMANDS = ["flats", "saved", "flat", "saveflat", "addflat", "feedback"]
COMPANY_COMMAND_PATTERN = r"^/(?:" + "|".join(COMPANY_COMMANDS) + r")(?=\s|$)"


def telegram(token, method, *, http_timeout=35, **parameters):
    request = Request(f"https://api.telegram.org/bot{token}/{method}",
                      data=json.dumps(parameters).encode(), headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=http_timeout) as response:
            result = json.load(response)
    except (URLError, OSError, ValueError):
        raise ValueError(f"Telegram could not confirm {method}") from None
    if result.get("ok") is not True:
        raise ValueError(f"Telegram rejected {method}")
    return result["result"]


def private_group(call, chat_id):
    chat = call("getChat", chat_id=chat_id)
    if (type(chat.get("id")) is not int or chat["id"] != chat_id or chat_id >= 0
            or chat.get("type") not in ("group", "supergroup")
            or chat.get("username") or chat.get("active_usernames")):
        raise ValueError("The destination must be the bound private group")
    return chat


def bind_group(call, bot, owner_id):
    command = f"/flatsetup@{bot['username']}".casefold()
    candidates = set()
    for update in call("getUpdates", allowed_updates=["message"], limit=100, timeout=0):
        message = update.get("message", {})
        chat = message.get("chat", {})
        user = message.get("from", {})
        if (message.get("text", "").strip().casefold() == command
                and chat.get("type") in ("group", "supergroup") and type(chat.get("id")) is int
                and chat["id"] < 0 and user.get("id") == owner_id and not user.get("is_bot")):
            candidates.add(chat["id"])
    if not candidates:
        raise ValueError(f"The group creator should send /flatsetup@{bot['username']} in the private group")
    if len(candidates) > 1:
        raise ValueError("Send the setup command in exactly one private Telegram group")
    chat_id = next(iter(candidates))
    private_group(call, chat_id)
    creator = next((item["user"]["id"] for item in call("getChatAdministrators", chat_id=chat_id)
                    if item.get("status") == "creator" and item["user"]["id"] == owner_id), None)
    if creator is None:
        raise ValueError("The group creator must send the setup command")
    member = call("getChatMember", chat_id=chat_id, user_id=bot["id"])
    if member.get("status") != "member" or bot.get("can_read_all_group_messages"):
        raise ValueError("Add the bot as a regular member with Group Privacy enabled")
    return {"chat_id": chat_id, "creator_id": creator, "bot_id": bot["id"]}


def send_card(connection, call, destination, listing_id, event=None, *, on_demand=False):
    chat_id = destination["chat_id"]
    offer(connection, CAMPAIGN, listing_id)
    markup = property_card(connection, CAMPAIGN, listing_id, telegram=True, group=True)
    record = connection.execute("SELECT data FROM property_intel WHERE listing_id=?", (listing_id,)).fetchone()
    photos = [str(media.url) for media in Intel.model_validate_json(record["data"]).media
              if media.kind == "photo"] if record else []
    if on_demand and not photos:
        return 0
    if event:
        markup = f"<b>{REPLY_ALERTS[event]}</b>\n{markup}"
    if not photos:
        markup += "\nPhotos may be available on the original listing."
    plain = unescape(re.sub(r"<[^>]*>", "", markup))
    if photos and len(plain.encode("utf-16-le")) > 2048:
        raise ValueError("Property card exceeds Telegram's photo caption limit")
    private_group(call, chat_id)
    if on_demand:
        post_card(call, chat_id, markup, photos)
        return len(photos)

    if event:
        table, keys, parameters = "company_reply_notifications", "chat_id, listing_id, event", (chat_id, listing_id, event)
    else:
        table, keys, parameters = "company_notifications", "chat_id, listing_id", (chat_id, listing_id)
    placeholders = ", ".join("?" for _ in parameters)
    with connection:
        delivery = connection.execute(f"INSERT OR IGNORE INTO {table} ({keys}) VALUES ({placeholders})", parameters)
        if not delivery.rowcount:
            raise ValueError("A delivery already exists for this group and listing. Check Telegram for its outcome.")

    # A timeout or crash may follow acceptance. Keep the claim to avoid duplicate sends.
    message_id = post_card(call, chat_id, markup, photos)
    with connection:
        where = " AND ".join(f"{key}=?" for key in keys.split(", "))
        connection.execute(f"UPDATE {table} SET message_id=? WHERE {where}", (message_id, *parameters))
    return len(photos)


def post_card(call, chat_id, markup, photos):
    if len(photos) > 1:
        media = [{"type": "photo", "media": url} for url in photos]
        media[0].update(caption=markup, parse_mode="HTML")
        sent = call("sendMediaGroup", chat_id=chat_id, media=media)
    elif photos:
        sent = [call("sendPhoto", chat_id=chat_id, photo=photos[0], caption=markup, parse_mode="HTML")]
    else:
        sent = [call("sendMessage", chat_id=chat_id, text=markup, parse_mode="HTML",
                     link_preview_options={"is_disabled": True})]
    if len(sent) != (len(photos) or 1) or any(
        item.get("chat", {}).get("id") != chat_id or (photos and not item.get("photo")) for item in sent
    ):
        raise ValueError("Telegram returned an unexpected delivery result")
    return sent[0]["message_id"]


def pending_cards(connection, destination):
    chat_id, started = destination["chat_id"], destination["notify_after"]
    shortlisted = list_listings(connection, CAMPAIGN)
    eligible_ids = {row["id"] for row in shortlisted}
    posted = {row["listing_id"] for row in connection.execute(
        "SELECT listing_id FROM company_notifications WHERE chat_id=?", (chat_id,))}
    alerts = [(row["id"], None) for row in shortlisted
              if row["id"] not in posted and row["discovered_at"] >= started]
    replies = connection.execute("""
        SELECT o.listing_id, r.state
        FROM outreach o JOIN outreach_replies r ON r.rowid = (
            SELECT rowid FROM outreach_replies WHERE outreach_id=o.id ORDER BY recorded_at DESC, rowid DESC LIMIT 1
        )
        WHERE o.campaign_id=? AND r.recorded_at>=?
    """, (CAMPAIGN, started))
    notified = {(row["listing_id"], row["event"]) for row in connection.execute(
        "SELECT listing_id,event FROM company_reply_notifications WHERE chat_id=?", (chat_id,))}
    for row in replies:
        state = row["state"]
        if state in ("available", "interested", "visit_requested") and row["listing_id"] in eligible_ids:
            event = "visit_requested" if state == "visit_requested" else "positive_reply"
            item = (row["listing_id"], event)
            if item not in notified:
                alerts.insert(0, item)
    return alerts


def bot_token(profile):
    env = (profile / ".env").read_text()
    token = next((line.partition("=")[2].strip() for line in env.splitlines()
                  if line.startswith("TELEGRAM_BOT_TOKEN=")), "")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", token):
        raise ValueError("Set the dedicated bot token in the company profile .env file")
    return token


def configure_profile(profile, destination):
    chat_id, owner_id = str(destination["chat_id"]), str(destination["creator_id"])
    config = {
        "gateway": {"multiplex_profiles": False, "group_sessions_per_user": True},
        "platforms": {"telegram": {
            "enabled": True, "gateway_restart_notification": False, "typing_indicator": False,
            "extra": {"dm_policy": "allowlist", "allow_from": [owner_id], "group_policy": "allowlist",
                      "disable_link_previews": True,
                      "group_allow_admin_from": [owner_id],
                      "group_user_allowed_commands": ["flatscout", *COMPANY_COMMANDS],
                      "command_menu": {"priority_mode": "replace", "priority": COMPANY_COMMANDS,
                                       "max_commands": len(COMPANY_COMMANDS)}},
        }},
        "telegram": {"allowed_chats": [chat_id], "group_allowed_chats": [chat_id], "require_mention": True,
                     "observe_unmentioned_group_messages": False, "free_response_chats": [],
                     "mention_patterns": [COMPANY_COMMAND_PATTERN], "guest_mode": False},
        "plugins": {"enabled": ["flatscout-company"]},
        "platform_toolsets": {"telegram": []},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "security": {"allow_lazy_installs": False},
        "display": {"tool_progress": "off"},
    }
    (profile / "home").mkdir(exist_ok=True)
    (profile / "plugins" / "flatscout-company").mkdir(parents=True, exist_ok=True)
    fd = os.open(profile / "config.yaml", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        json.dump(config, output, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=Path("data/hermes-company"))
    parser.add_argument("--db", type=Path, default=Path("data/flatscout.sqlite3"))
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("bind")
    commands.add_parser("configure", help="Write the isolated Hermes configuration for the bound group")
    send = commands.add_parser("send")
    send.add_argument("listing_id", type=int)
    args = parser.parse_args()
    try:
        target = args.profile / "group.json"
        if args.action == "configure":
            configure_profile(args.profile, json.loads(target.read_text()))
            print("Wrote the dedicated company Hermes configuration")
            return
        token = bot_token(args.profile)

        def call(method, **parameters):
            return telegram(token, method, **parameters)

        if args.action == "bind" and target.exists():
            raise ValueError("The company group is already bound")
        bot = call("getMe")
        if args.action == "bind":
            owner_id = int((args.profile / "owner-id").read_text().strip())
            if owner_id <= 0:
                raise ValueError("The company profile owner-id must be a Telegram user ID")
            destination = bind_group(call, bot, owner_id)
            destination["notify_after"] = now()
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as output:
                json.dump(destination, output)
            print("Bound the dedicated bot to the private company group")
        else:
            destination = json.loads(target.read_text())
            if destination["bot_id"] != bot["id"]:
                raise ValueError("The bot token does not match the bound group")
            with connect(args.db) as database:
                count = send_card(database, call, destination, args.listing_id)
            print(f"Telegram confirmed property delivery with {count} photo(s)")
    except (ValueError, OSError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
