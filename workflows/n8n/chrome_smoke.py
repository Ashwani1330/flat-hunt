"""Serve the synthetic fixture for the local n8n and Claude Chrome smoke test."""

from contextlib import closing
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import subprocess
import tempfile

from flatscout.database import connect, ingest, init_campaigns, list_listings
from flatscout.models import Campaign, Listing

root = Path.cwd()
artifacts = root / "data" / "chrome-capability"
artifacts.mkdir(exist_ok=True, mode=0o700)
nonce = secrets.token_hex(8)
page_url = "http://127.0.0.1:8766/listing"
token = (root / "data/worker-token").read_text().strip()
fields = {"locality": "string", "bhk": "integer", "monthly_rent": "integer", "proof": "string"}
schema = {"type": "object", "properties": {k: {"type": v} for k, v in fields.items()},
          "required": list(fields), "additionalProperties": False}
tools = ",".join(f"mcp__claude-in-chrome__{name}" for name in
                 ("tabs_context_mcp", "navigate", "get_page_text", "tabs_close_mcp"))
prompt = f"""One read-only fixture test. Call tabs_context_mcp with createIfEmpty true to get your own new tab.
Use navigate to visit exactly {page_url} in that tab. Do not use browser_batch. Read the visible page with
get_page_text. Close only your test tab with tabs_close_mcp. No login, approvals, other sites, files,
settings or contact. If navigation fails, stop. Extract locality, integer bhk, integer monthly_rent
and the displayed proof string into the supplied output schema."""
env = os.environ.copy()
for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
    env.pop(key, None)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/listing":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<h1>Synthetic FlatScout test</h1><p>Locality: HSR Layout</p><p>BHK: 1</p><p>Monthly rent INR: 17234</p><p>Proof: {nonce}</p>".encode())

    def do_POST(self):
        if self.path != "/probe" or not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
            self.send_error(401)
            return
        try:
            with tempfile.TemporaryDirectory(prefix="flatscout-cli-browser-") as cwd:
                result = subprocess.run([
                    "claude", "--print", "--chrome", "--no-session-persistence", "--strict-mcp-config",
                    "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "", "--tools", "",
                    "--allowedTools", tools, "--permission-mode", "dontAsk", "--permission-prompts", "none",
                    "--output-format", "stream-json", "--verbose", "--json-schema", json.dumps(schema), prompt,
                ], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=75, cwd=cwd, env=env)
            (artifacts/"n8n-claude-events.jsonl").write_text(result.stdout)
            (artifacts/"n8n-claude-stderr.txt").write_text(result.stderr)
            result.check_returncode()
            events = [json.loads(line) for line in result.stdout.splitlines()]
            final = next(e for e in reversed(events) if e["type"] == "result")
            fields = final.get("structured_output")
            if fields != {"locality":"HSR Layout", "bhk":1, "monthly_rent":17234, "proof":nonce}:
                raise ValueError("Claude did not prove it read the controlled fixture")
            fields.pop("proof")
            with tempfile.TemporaryDirectory() as cwd:
                db = Path(cwd)/"test.sqlite3"
                with closing(connect(db, create=True)) as connection:
                    campaign = Campaign.model_validate_json((root/"campaigns/hsr_personal.json").read_text())
                    init_campaigns(connection, [campaign])
                    item = Listing(source="synthetic", source_listing_id="chrome-fixture",
                                   source_url=page_url, title="SYNTHETIC controlled Chrome fixture",
                                   listing_type="entire_flat", evidence="Claude read the controlled visible fixture.",
                                   **fields)
                    first = ingest(connection, [item])
                    repeat = ingest(connection, [item])
                    shortlist = list_listings(connection, campaign.id)
            summary = {"status": "succeeded", "source": "synthetic local fixture",
                       "first": first, "repeat": repeat, "shortlist": shortlist,
                       "duration_ms": final.get("duration_ms"), "usage": final.get("usage")}
            (artifacts/"n8n-claude-proof.json").write_text(json.dumps(summary, indent=2))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(summary).encode())
        except Exception as error:
            print(f"Probe failed: {type(error).__name__}: {error}", flush=True)
            self.send_error(502, "Chrome probe failed; check local artifacts")

with ThreadingHTTPServer(("127.0.0.1", 8766), Handler) as server:
    print("Chrome probe ready", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
