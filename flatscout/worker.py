"""Local authenticated n8n adapter; no arbitrary commands, URLs or prompts accepted."""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import subprocess

from pydantic import Field, ValidationError

from .discovery import discover
from .models import Model


class Request(Model):
    campaign: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=1, strict=True, ge=1, le=10)


def handler(db_path, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, data):
            payload = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            if not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                self.reply(401, {"error": "Unauthorized"})
                return
            if self.path != "/discover":
                self.reply(404, {"error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024:
                    self.reply(413, {"error": "Expected a JSON body of at most 1024 bytes"})
                    return
                self.connection.settimeout(5)
                request = Request.model_validate_json(self.rfile.read(length))
            except (ValueError, ValidationError, OSError):
                self.reply(400, {"error": "Invalid discovery request"})
                return
            try:
                self.reply(200, discover(db_path, request.campaign, request.limit))
            except subprocess.TimeoutExpired:
                self.reply(504, {"error": "Worker timed out; inspect the local run artifacts"})
            except ValueError:
                self.reply(409, {"error": "Campaign, input or concurrent-run conflict; inspect local run artifacts"})
            except Exception:
                self.reply(502, {"error": "Worker failed; inspect local run artifacts"})
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/flatscout.sqlite3"))
    parser.add_argument("--token-file", type=Path, default=Path("data/worker-token"))
    args = parser.parse_args()
    if not args.db.is_file() or not args.token_file.is_file():
        parser.error("Initialize the database and local worker token first; see workflows/n8n/README.md")
    token = args.token_file.read_text().strip()
    if len(token) < 32:
        parser.error("Worker token must contain at least 32 characters")
    server = ThreadingHTTPServer(("127.0.0.1", 8765), handler(args.db.resolve(), token))
    print("FlatScout worker listening on http://127.0.0.1:8765 (authenticated POST /discover)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
