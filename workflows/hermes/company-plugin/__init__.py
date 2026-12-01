"""Forward addressed Telegram commands to the company interface without an LLM turn."""
import json
import socket
from functools import partial

from gateway.session_context import get_session_env
from hermes_constants import get_hermes_home

SHORTCUTS = {
    "flats": ("browse", "Browse Peenya flats"),
    "saved": ("list", "See the shared shortlist"),
    "flat": ("show", "View a flat — /flat ID"),
    "saveflat": ("shortlist", "Shortlist a flat — /saveflat ID"),
    "addflat": ("submit", "Suggest a listing — /addflat URL"),
    "feedback": ("feedback", "Leave a note — /feedback ID NOTE"),
}


def register(ctx):
    binding = json.loads((get_hermes_home() / "group.json").read_text())
    group, owner = str(binding["chat_id"]), str(binding["creator_id"])

    def route(event, **_):
        source = event.source
        if source.platform.value != "telegram" or not source.user_id or getattr(source, "is_bot", False):
            return {"action": "skip"}
        command = event.get_command()
        if source.chat_type == "dm" and str(source.chat_id) == str(source.user_id) == owner:
            if command == "start":
                return {"action": "rewrite", "text": "/outreach"}
            return None if command in ("outreach", "flatscout") else {"action": "skip"}
        if source.chat_type != "group" or str(source.chat_id) != group:
            return {"action": "skip"}
        if command == "flatscout" or command in SHORTCUTS:
            return None
        if command:
            return {"action": "skip"}
        return {"action": "rewrite", "text": "/flatscout " + event.text}

    def lookup(text, *, action=None):
        if get_session_env("HERMES_SESSION_PLATFORM") != "telegram":
            return None
        chat_id = get_session_env("HERMES_SESSION_CHAT_ID")
        sender = get_session_env("HERMES_SESSION_USER_ID")
        if not sender.isdecimal() or (chat_id != group and not (chat_id == sender == owner and action is None)):
            return None
        command = (action + " " + text).strip() if action else text
        data = {"chat_id": int(chat_id), "sender_id": int(sender), "text": command}
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(20)
                client.connect("/run/flatscout/api.sock")
                client.sendall(json.dumps(data).encode() + b"\n")
                with client.makefile("rb") as response:
                    return json.loads(response.readline(16385))["reply"]
        except (OSError, ValueError):
            return "FlatScout is temporarily unavailable."

    ctx.register_hook("pre_gateway_dispatch", route)
    ctx.register_command("flatscout", lookup, "Browse and review Peenya flats", "<action>")
    ctx.register_command("outreach", lookup, "Review and approve Peenya inquiries", "<action>")
    for shortcut, (action, description) in SHORTCUTS.items():
        ctx.register_command(shortcut, partial(lookup, action=action), description)
