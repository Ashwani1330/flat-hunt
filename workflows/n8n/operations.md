# FlatScout operations

## Schedules and status

| Workflow | Pilot schedule (IST) | Database |
| --- | --- | --- |
| Peenya property discovery | Every two hours, 8 AM through 10 PM. Up to five candidates. | `data/flatscout.sqlite3` |
| Peenya broker discovery | Daily at 9:15 AM. Up to five brokers. | `data/flatscout.sqlite3` |
| HSR property discovery | Imported and unpublished. The editable default is 11 AM daily. | `data/personal.sqlite3` |

Edit the Schedule Trigger or HTTP node limit in n8n, then publish the version. The dedicated company service reads SQLite for new Peenya matches and reviewed reply alerts. Telegram delivery claims prevent repeat posts. The broker queue shows public business contacts, supporting sources and draft suggestions. Company permission and live availability need confirmation.

```fish
.venv/bin/python -m flatscout status
.venv/bin/python -m flatscout brokers
.venv/bin/python -m flatscout --db data/personal.sqlite3 status --campaign hsr_personal
systemctl --user status flatscout-discovery.service flatscout-company.service
```

The status command reads the next fire time from n8n's durable scheduler, plus recent failures, last successful runs, new lead counts and outreach counts. The local run metadata in `data/runs/` includes search limitations and worker errors. The Docker daemon, n8n and worker must be running when a run is due. Laptop suspension or shutdown prevents execution during that period. The pilot uses enabled systemd user units for the discovery and company services, an enabled personal Hermes service and an n8n restart policy. A reboot has not been part of the live test. After a Codex login expiry, renew the existing account login on the host; installed Chrome is only needed for assisted browsing.

## Approve an exact draft

Use the private Hermes chat for company review. Run `/flatscout show Peenya inquiry 7` with the correct ID. Return the displayed code when approving. The company group can suggest listings but cannot authorize or dispatch. Use `outreach edit ID FILE` for revised text; `--email`, `--phone` or `--portal` changes the destination. The next review code covers the exact saved channel, recipient and body.

```fish
.venv/bin/python -m flatscout outreach list
.venv/bin/python -m flatscout outreach show 7
.venv/bin/python -m flatscout outreach pause
.venv/bin/python -m flatscout outreach unpause
```

- **Portal and phone**. Use the approved manual handoff and record delivery with a reference only after it happens. The `--method phone` option records a confirmed call to the approved advertised number.
- **Email**. `outreach send-email ID` is a separate operator action after approval. Supply the authorized sender settings from `.env.example` through the operator's environment. A paused campaign rejects dispatch. Uncertain delivery stays visible for manual reconciliation and is never retried by the scheduler.
- **Replies**. Submit a reviewed `outreach reply ID FILE` record with a stable reference. The command updates existing listing facts and stores visit details and photo URLs alongside the reply. A response needing more information yields a clarification draft. Group alerts use the saved reply state and omit private reply text. Live mail or portal reply monitoring needs an authorized channel.

## Assisted social discovery

Public search can surface an individual Reddit result for manual review in Chrome. Save a concise, supported lead to the correct campaign using the existing import flow, with publication time kept separate from discovery and availability. A shared Instagram link can be handled the same way. Keep scheduled scraping and account-session collection disabled. [Reddit Responsible Builder Policy](https://support.reddithelp.com/hc/en-us/articles/42728983564564-Responsible-Builder-Policy) · [Meta on automated collection](https://about.fb.com/news/2021/04/how-we-combat-scraping/)
