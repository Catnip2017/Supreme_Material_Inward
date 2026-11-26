"""
database/migo_split_operations.py -- audit trail of MIGO 105 split-batch runs.

Table comes from schema_migration_v34.sql (migo_105_split_runs). One row per run:
who entered what, what was sent to the bot, what SAP answered.

Best-effort, like the drafts: a failure here is logged and returns None/False. It must
never stop a job from being queued or a result from being saved.
"""
import json
from typing import Optional

import psycopg2.extras

from database.connection import get_connection
from config.logger import get_logger

logger = get_logger(__name__)


def _iso(v):
    return v.isoformat() if v is not None and hasattr(v, "isoformat") else v


def create_run(history_id: int, username: str, check_only: bool, entry: dict, warnings: list) -> Optional[int]:
    """Stores the entry before the job is queued. Returns the run id, or None."""
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO migo_105_split_runs (history_id, username, check_only, entry, sap_messages, status) "
                    "VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, 'queued') RETURNING id",
                    (history_id, username or "", bool(check_only), json.dumps(entry or {}),
                     json.dumps({"warnings": warnings or []})),
                )
                return cur.fetchone()[0]
    except Exception as e:
        logger.error(f"create_run failed history={history_id}: {e}")
        return None


def finish_run(run_id: int, status: str, doc_number: str = "", messages: Optional[dict] = None,
               error: str = "") -> bool:
    """status: posted | check_only | blocked | manual_check | failed"""
    if not run_id:
        return False
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                # keep the warnings written at create time and add the bot's messages next to them
                cur.execute(
                    "UPDATE migo_105_split_runs SET status = %s, material_doc_number = %s, "
                    "sap_messages = COALESCE(sap_messages, '{}'::jsonb) || %s::jsonb, "
                    "error_message = %s, finished_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (status, doc_number or None, json.dumps(messages or {}), error or None, run_id),
                )
        return True
    except Exception as e:
        logger.error(f"finish_run failed run_id={run_id}: {e}")
        return False


def get_runs(history_id: int, limit: int = 20) -> list:
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, username, check_only, status, material_doc_number, error_message, "
                    "entry, sap_messages, created_at, finished_at "
                    "FROM migo_105_split_runs WHERE history_id = %s ORDER BY id DESC LIMIT %s",
                    (history_id, int(limit)),
                )
                rows = []
                for r in cur.fetchall():
                    d = dict(r)
                    d["created_at"] = _iso(d.get("created_at"))
                    d["finished_at"] = _iso(d.get("finished_at"))
                    rows.append(d)
                return rows
    except Exception as e:
        logger.error(f"get_runs failed history={history_id}: {e}")
        return []
