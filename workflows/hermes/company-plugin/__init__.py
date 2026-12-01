"""Forward addressed Telegram commands to the company interface without an LLM turn."""
import json
import socket
from pathlib import Path

from gateway.session_context import get_session_env
from hermes_constants import get_hermes_home


def register(ctx):
    group = str(json.loads((get_hermes_home() / "group.json").read_text())["chat_id"])

    def route(event, **_):
        source = event.source
        if (source.platform.value != "telegram" or str(source.chat_id) != group
                or source.chat_type != "group" or not source.user_id or getattr(source, "is_bot", False)):
            return {"action": "skip"}
        command = event.get_command()
        if command == "flatscout":
            return None
        if command:
            return {"action": "skip"}
        return {"action": "rewrite", "text": "/flatscout " + event.text}

    def lookup(text):
        if get_session_env("HERMES_SESSION_PLATFORM") != "telegram":
            return None
        chat_id = get_session_env("HERMES_SESSION_CHAT_ID")
        sender = get_session_env("HERMES_SESSION_USER_ID")
        if chat_id != group or not sender.isdecimal():
            return None
        data = {"chat_id": int(chat_id), "sender_id": int(sender), "text": text}
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect("/run/flatscout/api.sock")
                client.sendall(json.dumps(data).encode() + b"\n")
                with client.makefile("rb") as response:
                    return json.loads(response.readline(16385))["reply"]
        except (OSError, ValueError):
            return "FlatScout is temporarily unavailable."

    ctx.register_hook("pre_gateway_dispatch", route)
    ctx.register_command("flatscout", lookup, "Browse and review Peenya flats", "<action>")
