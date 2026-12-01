"""Local operations status from durable n8n and FlatScout state."""
from contextlib import closing
import json
import sqlite3
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .database import get_campaign

WORKFLOWS = {"peenya_company": ("flatscoutPeenyaDiscovery", "flatscoutPeenyaBrokers"),
             "hsr_personal": ("flatscoutHsrDiscovery",)}


def operational_status(db, db_path, campaign_id, n8n_path):
    get_campaign(db, campaign_id)
    runs = []
    for path in (db_path.parent / "runs").glob("*/run.json"):
        try:
            run = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if run.get("campaign") == campaign_id:
            runs.append(run)
    runs.sort(key=lambda run: run.get("started_at", ""), reverse=True)

    def summary(run):
        return {key: run[key] for key in ("kind", "status", "ended_at", "started_at", "new", "error_type") if key in run}

    last = {}
    for run in runs:
        if run.get("status") == "succeeded":
            last.setdefault(run.get("kind", "properties"), summary(run))
    schedules = {}
    schedule_failures = []
    try:
        with closing(sqlite3.connect(n8n_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as n8n:
            for workflow in WORKFLOWS.get(campaign_id, ()):
                row = n8n.execute("SELECT min(nextRunAt) FROM scheduled_job WHERE ownerId=? AND enabled=1",
                                  (workflow,)).fetchone()
                if row[0]:
                    instant = datetime.fromisoformat(row[0])
                    if instant.tzinfo is None:
                        instant = instant.replace(tzinfo=UTC)
                    schedules[workflow] = instant.astimezone(ZoneInfo("Asia/Kolkata")).isoformat()
                schedule_failures.extend({"workflow": workflow, "execution_id": row[0], "status": row[1], "ended_at": row[2]}
                                         for row in n8n.execute("SELECT id,status,stoppedAt FROM execution_entity "
                                                                "WHERE workflowId=? AND mode='trigger' "
                                                                "AND status IN ('error','crashed','canceled') "
                                                                "ORDER BY id DESC LIMIT 5", (workflow,)))
    except (sqlite3.Error, ValueError):
        schedules = None
    outreach = dict(db.execute("""
        SELECT CASE WHEN o.state='pending' AND r.hold IS NOT NULL THEN r.hold
                    WHEN o.state='approved' AND r.approved_digest IS NULL THEN 'pending'
                    WHEN o.state='sent' AND NOT EXISTS(SELECT 1 FROM outreach_replies WHERE outreach_id=o.id)
                        THEN 'awaiting_reply' ELSE o.state END AS state, COUNT(*)
        FROM outreach o LEFT JOIN outreach_review r ON o.id=r.outreach_id
        WHERE o.campaign_id=? GROUP BY 1
    """, (campaign_id,)))
    return {"campaign": campaign_id, "last_success": last, "next_scheduled_ist": schedules,
            "outreach": outreach, "outreach_paused": bool(db.execute(
                "SELECT 1 FROM outreach_paused WHERE campaign_id=?", (campaign_id,)).fetchone()),
            "recent_schedule_failures": sorted(schedule_failures, key=lambda row: row["execution_id"], reverse=True)[:5],
            "recent_failures": [summary(run) for run in runs if run.get("status") in ("failed", "busy")][:5]}
