# FlatScout

Local rental discovery, shortlisting and approved inquiries. Python 3.12, Pydantic and SQLite.

Two independent search campaigns:

- **Peenya:** Antropi Robotics guest accommodation for rotating employees. 1–2 BHK, up to ₹30,000/month.
- **HSR Layout:** personal accommodation. 1–2 BHK, owner listings preferred.

Preferences live in [`campaigns/`](campaigns/).

## Architecture

```mermaid
flowchart LR
    N[n8n trigger] --> W[Local HTTP adapter]
    W --> C[Codex web discovery]
    C --> J[Listing JSON]
    I[Assisted imports] --> J
    J --> V[Pydantic validation]
    V --> D[(SQLite)]
    D --> M[Campaign matching]
    M --> O[CLI / exports]
    M --> H[Hermes / Telegram]
```

n8n orchestrates; Python owns validation, storage and matching. The discovery agent returns JSON and never writes to the database. Hermes calls the CLI for property cards and inquiry approval.

| Code | Responsibility |
| --- | --- |
| [`worker.py`](flatscout/worker.py), [`discovery.py`](flatscout/discovery.py) | Authenticated loopback adapter and bounded Codex jobs |
| [`models.py`](flatscout/models.py) | Campaign and listing validation |
| [`database.py`](flatscout/database.py) | Atomic ingestion, deduplication and observation history |
| [`matching.py`](flatscout/matching.py) | Campaign eligibility, ranking and open questions |
| [`cli.py`](flatscout/cli.py), [`mobile.py`](flatscout/mobile.py), [`outreach.py`](flatscout/outreach.py) | Review, property cards and approved inquiries |

Properties can match multiple campaigns; review state and inquiries stay campaign-specific. Exact source identities or normalized URLs deduplicate records. Changed submissions become observations rather than overwriting the original facts.

## Quick start

From the repository root, with Python 3.12 and uv installed:

```fish
uv sync --locked
uv run python -m flatscout init
uv run python -m flatscout list --campaign peenya_company
```

Edit the campaign JSON and rerun `init` to reload preferences while preserving listings and review state. The default database is `data/flatscout.sqlite3`.

Tests:

```fish
uv run python -m unittest discover -s tests -v
```

## Guides

- [CLI usage, imports and data rules](docs/usage.md)
- [n8n setup and discovery worker](workflows/n8n/README.md)
- [Daily operations and controlled outreach](workflows/n8n/operations.md)
- [Hermes, Telegram and inquiry approval](workflows/hermes/README.md)

## Current limits

The Peenya schedule has run hands-free through n8n, Codex web discovery, SQLite and the private company Telegram group. The laptop must be running and reachable for scheduled jobs. Authenticated property-site automation and Chrome operation without a live desktop remain unverified.

Availability and rotating-employee permission need confirmation. Contacting owners or brokers requires your approval. Real listings, contacts and run artifacts stay in ignored storage; use separate database paths and approved access contexts for private company and personal data.
