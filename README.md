# FlatScout

A rental search pipeline that turns scheduled web research into a shortlist you can review from Telegram. AI discovers candidates; Python validates, deduplicates and ranks them, with human approval before outreach.

## Architecture

```mermaid
flowchart TB
    N[n8n · Docker] -->|Authenticated loopback HTTP| W[Python worker]
    W -->|Noninteractive job| C[Codex CLI · web search]
    C -->|Structured JSON| V[Pydantic validation]
    V --> D[(SQLite · listings and history)]
    D --> M[Python campaign matching]
    M --> A[Notification service]
    A --> T[Telegram]
    T <-->|Commands and responses| H[Hermes gateway · Docker]
    H <-->|Private Unix socket| I[Python review interface]
    I <--> D
    CLI[Local CLI · imports and review] <--> D
```

Python 3.12 and SQLite form the core. Pydantic is the only direct Python runtime dependency; n8n, Codex and Hermes run as separate processes connected through small, explicit interfaces.

## How discovery works

1. **n8n triggers a job.** A manual or scheduled workflow posts a campaign, candidate limit and execution key to the [loopback adapter](flatscout/worker.py). The container reaches the host's authenticated CLI through HTTP; AI credentials stay on the host.
2. **Codex researches.** The [discovery runner](flatscout/discovery.py) launches `codex exec` with live web search and a generated JSON Schema. The job has a timeout, a candidate cap and no shell or database access. It returns source links, evidence, unknowns and access limitations.
3. **Python saves and matches.** [Pydantic models](flatscout/models.py) validate the result before [atomic SQLite ingestion](flatscout/database.py). Exact source identities and normalized URLs deduplicate records; changed submissions become observations. [Matching](flatscout/matching.py) applies campaign rules and ranks offers with unanswered questions kept visible.
4. **Results reach Telegram.** A separate [notification service](flatscout/company_interface.py) checks saved matches and reviewed replies, then sends property cards and available photos. SQLite delivery claims prevent automatic repeat posts, including after an uncertain send.

The workflow execution key reuses a completed result on HTTP retry. A shared lock prevents overlapping discovery jobs. Each run keeps findings, events, counts, limitations and its shortlist under ignored `data/runs/`.

## Review through chat

The dedicated [Hermes plugin](workflows/hermes/company-plugin/__init__.py) routes supported Telegram commands directly to a [Python interface](flatscout/company_interface.py) over a private Unix socket, without a model turn. Its container has no direct database mount. The plugin and host interface both check chat and sender IDs.

Users can browse, shortlist, suggest links and leave feedback. The operator reviews inquiries privately. [Approval](flatscout/outreach.py) binds the exact recipient, channel and message; edits require fresh approval. Sending is a separate operator action, and reviewed replies update listing facts while retaining history.

Campaign JSON supplies search criteria and communication identity. Listings can match several campaigns while review and outreach state stay campaign-specific. Private datasets use separate database paths and access contexts.

## Run locally

With Python 3.12 and uv installed, from the repository root:

```fish
uv sync --locked
uv run python -m flatscout init
uv run python -m flatscout list
```

This starts the local data workflow. Scheduled discovery and Telegram need their own setup:

- [n8n, Codex login and worker setup](workflows/n8n/README.md)
- [Telegram gateway and isolated review interface](workflows/hermes/company-group.md)
- [CLI, imports and data rules](docs/usage.md)
- [Operations, status and outreach](workflows/n8n/operations.md)

```fish
uv run python -m unittest discover -s tests -v
```

Scheduled discovery through Telegram delivery has been verified locally. The host must remain running; authenticated property-site automation and browser operation without a live desktop remain unverified. Source evidence does not confirm current availability.
