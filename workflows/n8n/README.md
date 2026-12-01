# Local executable discovery proof

The intended handoff is:

`n8n manual trigger → authenticated localhost HTTP request → codex exec with web search → Pydantic validation → SQLite ingestion → shortlist + run artifacts`

This uses the existing Codex ChatGPT login. No separate paid API, MCP server, arbitrary command endpoint, SSH keys or desktop browser session is required. The adapter exists because n8n's Docker container cannot directly execute the host's already authenticated CLI. It accepts only a configured campaign ID and a limit from 1 to 10. It does not accept a command, custom prompt, filesystem path or discovery URL from HTTP clients.

## What has been tested

- Installed Codex 0.170.0: noninteractive `exec` with saved ChatGPT auth successfully used live web search. The tested CLI worker had **no authenticated browser/computer-use tools**.
- Installed Claude Code 2.1.332: noninteractive print mode with saved subscription auth and only WebSearch/WebFetch tools successfully searched official documentation. Claude is a verified alternative capability, not a second runtime provider implemented in FlatScout.
- The connected Codex Chrome extension opened the user-shared Instagram reel and showed its caption, post timestamp and advertised inquiry channel. The public page was readable while signed out of Instagram. `codex exec` exposed no Chrome tools in a separate probe with browser flags enabled. OpenAI documents the connected Chrome surface as a desktop feature. [Chrome extension guide](https://learn.chatgpt.com/docs/chrome-extension)
- Claude Code `--print --chrome` used the configured extension from a noninteractive host process. The same n8n HTTP handoff launched Claude, which read a controlled local page, returned structured fields and closed its own tab. Python saved the synthetic row in a temporary SQLite database. An identical submission returned a duplicate. Authenticated property sites and operation when the desktop browser is closed remain untested. [Claude Chrome guide](https://code.claude.com/docs/en/chrome)
- n8n 3.4.1 is pinned by version and image digest in Compose. It has its own ignored SQLite state, separate from FlatScout's database.
- The current end-to-end execution outcome is recorded in ignored `data/automation-proof.md` and `data/n8n-execution.log`; inspect these for actual success/failure and counts.

## Initial setup (fish, repository root)

Python dependencies must already be installed (`uv sync --locked`), and the account must already be logged in through `codex login`. Never put API keys or copies of AI login files in this repo or container.

```fish
uv run python -m flatscout init
uv run python workflows/n8n/setup.py
docker compose -f workflows/n8n/compose.yaml up -d
docker compose -f workflows/n8n/compose.yaml exec -T n8n n8n import:credentials --input=/run/flatscout-worker-credential.json
docker compose -f workflows/n8n/compose.yaml exec -T n8n n8n import:workflow --input=/workflows/discover.json
```

Start n8n before importing its credential: n8n 3 initializes its active encryption state on server startup. Setup creates an ignored random adapter token and a private credential-import file with mode 0600; no secret is printed. n8n encrypts the imported credential at rest. It mounts only its own state, the workflow and the adapter credential—not the property database, home directory, AI credentials or Docker socket. Re-importing the fixed workflow ID updates this project's workflow, so don't overwrite editor changes accidentally.

Open <http://localhost:5678> and choose your own **instance owner login** if prompted. That is the manual UI setup step; the development agent does not choose your password. No n8n cloud account or paid plan is required for this local proof.

In a terminal on the same host:

```fish
uv run python -m flatscout.worker
```

The worker listens on `127.0.0.1:8765` with bearer authentication. Keep that terminal running during this development proof. It launches a fresh noninteractive Codex job per workflow execution; you do not open Codex or manually prompt discovery each time. No system service, SSH settings or existing infrastructure has been changed. Both this host process and n8n must be up when triggering a run. Persistent worker supervision is a later operational setup decision, not silently installed here.

## Trigger and review

Open the imported **FlatScout — Peenya discovery (manual proof)** workflow and click **Execute Workflow**. Its second node's output contains counts, limitations, and a shortlist with source links, reasons and unanswered questions. The workflow requests up to **five** candidates per run. Edit `limit` in its JSON body to choose a value from one to ten. A run may return fewer candidates if the evidence supports fewer offers. To change campaigns, use an existing active campaign ID.

The same imported workflow can be triggered without the editor:

```fish
docker compose -f workflows/n8n/compose.yaml exec -T -e N8N_RUNNERS_BROKER_PORT=5680 n8n n8n execute --id=flatscoutPeenyaDiscovery
```

A separate task-broker port prevents the execution CLI from conflicting with the running editor's broker. No schedule is published yet. Manual execution must work first; adding a Schedule Trigger is the next orchestration step, after choosing the always-on approved host and frequency. No approval-free outreach exists.

Run directories under `data/runs/` contain `run.json` with status, counts, elapsed seconds, web tool calls and token usage when emitted, plus `events.jsonl`, `findings.json`, worker stderr and `shortlist.json`. Failures keep their artifacts and return a non-success HTTP status. Invalid batches never partially ingest. Repeated source records are deduplicated, with changed facts stored as observations. A completed search with no supported offers can return an empty result. A response with no recorded web call fails the run. The prompt asks for at most three focused queries and caps detail pages at the candidate limit, with room for two detail pages when looking for a single candidate.

The worker has shell, apps, plugins, memories, permission requests and subagent delegation disabled for that invocation. It runs in an isolated temporary working directory in a read-only sandbox; the parent Python process alone validates/persists data. Account configuration and managed policies still apply. Jobs have a 240-second platform timeout with five seconds to terminate child processes; HTTP/n8n timeouts are longer. Concurrent discoveries against the same database are rejected instead of accumulating billable agent jobs. Automatic retries are deliberately off for this first proof.

## Boundaries and manual intervention

- Login expiry, account/tool quota, required organization policies and source permission barriers can stop a run. Renew auth interactively on the host when needed. Saved account auth is used; API-key environment variables are removed for the worker. Subscription limits still apply.
- Scheduled discovery can use the existing Codex web path after choosing an approved always-on host and cadence. Browser sessions rely on a live extension, approved site access and the desktop browser remaining connected. Keep browser jobs one at a time and close only the tabs they create.
- Use the assisted import for individually shared Instagram and Reddit posts. Keep social collection out of scheduled workflows until permitted access is established. A signed-in Chrome profile does not grant platform permission to automate collection. [Meta on automated collection](https://about.fb.com/news/2021/04/how-we-combat-scraping/) · [Reddit User Agreement](https://redditinc.com/policies/user-agreement)
- Company rotating-occupancy permission and availability remain unconfirmed until actually checked. Source extraction is evidence, not a landlord response.
- Compose uses Linux host networking so a loopback-only adapter is reachable without exposing it to a bridge network. n8n itself binds loopback. This development topology is not advertised as portable to Docker Desktop or ready for remote/public hosting.
- This is a local development setup. Do not move company workloads or contact data to the personal home server without company approval. There is no Docker restart policy or installed host service yet.

Stop this project's n8n container with `docker compose -f workflows/n8n/compose.yaml stop`; stop the worker with Ctrl+C. This preserves data. Do not delete `data/n8n/config` or its database: losing encryption material can make saved credentials unusable.

## Why no MCP server or new AI framework

n8n's [built-in MCP server](https://docs.n8n.io/connect/connect-to-n8n-mcp-server.md) lets clients create/trigger exposed n8n workflows. It does not make the host's CLI/browser automatically callable as a discovery worker. This tested direction uses n8n's native HTTP Request node and the officially supported [Codex noninteractive interface](https://developers.openai.com/codex/noninteractive). [Claude print mode](https://code.claude.com/docs/en/headless) is another supported interface, while [Chrome integration](https://code.claude.com/docs/en/chrome) has separate login, visible-browser and permission requirements. Neither FastMCP nor DeepSeek Harness solves a demonstrated gap in this proof.

## Repeat the local Chrome capability test

Set up n8n and import the local worker credential first. Keep Chrome open with the configured Claude extension connected. Import the synthetic workflow from the repository root:

```fish
docker compose -f workflows/n8n/compose.yaml cp workflows/n8n/chrome-validation.json n8n:/tmp/flatscout-chrome-validation.json
docker compose -f workflows/n8n/compose.yaml exec -T n8n n8n import:workflow --input=/tmp/flatscout-chrome-validation.json
uv run python workflows/n8n/chrome_smoke.py
```

Execute the unpublished **FlatScout — Chrome validation (synthetic)** workflow. The harness serves a synthetic rental page on port 8766 and uses an isolated Chrome tab to read it. Its SQLite database exists only during the test. Stop the harness after the run. The probe uses four allowed tools individually and keeps permission prompts off. The generated results go to `data/chrome-capability/`.
