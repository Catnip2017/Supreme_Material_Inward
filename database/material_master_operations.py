"""
database/material_master_operations.py -- READ-ONLY view of the nightly ZMM07 load.

The ZMM07 bot (scheduled in the Ecosystem Dashboard) writes the table
zmm07_batch_classification and its zmm07_batch_classification_load_log. The portal
only ever reads them: nothing here inserts, updates or schedules anything.

One row in the table = one material + class + characteristic + allowed value.
  - char_value is blank when SAP lists no fixed values: the characteristic is typed
    ("free entry": dates, voyage number, exchange rate ...)
  - rows that disappeared from SAP stay in the table with is_active = FALSE; they are
    never shown here.

Material codes are matched without leading zeros ('000000000022001885' = '22001885').

Every function returns an empty / "not loaded" answer when the table does not exist
yet (for example on a test database), instead of raising.
"""
import re
from typing import Optional

import psycopg2.extras

from database.connection import get_connection
from config.logger import get_logger

logger = get_logger(__name__)

MASTER_TABLE = "zmm07_batch_classification"
LOAD_LOG_TABLE = MASTER_TABLE + "_load_log"
STALE_AFTER_HOURS = 36        # the load runs nightly; older than this = probably failed
BROWSE_LIMIT = 300            # rows on the browse page
SEARCH_LIMIT = 30             # materials in a search list
_PS_RE = re.compile(r"^PS\d", re.IGNORECASE)   # characteristics SAP fills itself


def _norm_material(value) -> str:
    return str(value if value is not None else "").strip().lstrip("0").upper()


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _table_exists(cur, name: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (name,))
    return bool(cur.fetchone()["ok"])


def _search_clause(q: str):
    """(sql, params) matching a material code prefix OR every typed word in the description."""
    q = (q or "").strip()
    if not q:
        return "TRUE", []
    code = _like_escape(q.lstrip("0").upper()) + "%"
    words = [w for w in q.split() if w]
    desc_sql = " AND ".join(["material_description ILIKE %s ESCAPE '\\'"] * len(words))
    params = [code] + ["%" + _like_escape(w) + "%" for w in words]
    return "(ltrim(upper(material), '0') LIKE %s ESCAPE '\\' OR (" + desc_sql + "))", params


def get_master_status() -> dict:
    """
    {"loaded": bool, "last_load": ISO text | None, "age_hours": float | None,
     "stale": bool, "materials": int, "rows": int}
    "stale" = no successful load for STALE_AFTER_HOURS (the load log only records
    successful runs, so a failed night shows up as an ageing last_load).
    """
    empty = {"loaded": False, "last_load": None, "age_hours": None, "stale": False,
             "materials": 0, "rows": 0}
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if not _table_exists(cur, MASTER_TABLE):
                    return empty
                cur.execute(
                    "SELECT count(*) AS rows, count(DISTINCT ltrim(material, '0')) AS materials, "
                    "max(last_seen_at) AS last_seen FROM " + MASTER_TABLE + " WHERE is_active"
                )
                agg = cur.fetchone()
                last = agg["last_seen"]
                if _table_exists(cur, LOAD_LOG_TABLE):
                    cur.execute("SELECT max(run_at) AS run_at FROM " + LOAD_LOG_TABLE)
                    run_at = cur.fetchone()["run_at"]
                    if run_at is not None:
                        last = run_at
                age = None
                if last is not None:
                    cur.execute("SELECT EXTRACT(EPOCH FROM (now() - %s)) / 3600.0 AS h", (last,))
                    age = float(cur.fetchone()["h"])
                return {
                    "loaded": agg["rows"] > 0,
                    "last_load": last.isoformat() if last is not None else None,
                    "age_hours": round(age, 1) if age is not None else None,
                    "stale": bool(age is not None and age > STALE_AFTER_HOURS),
                    "materials": agg["materials"],
                    "rows": agg["rows"],
                }
    except Exception as e:
        logger.error(f"get_master_status failed: {e}")
        return empty


def search_materials(q: str, limit: int = SEARCH_LIMIT) -> list:
    """Materials matching a code prefix or description words:
    [{"material", "material_description", "characteristics"}]"""
    clause, params = _search_clause(q)
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if not _table_exists(cur, MASTER_TABLE):
                    return []
                cur.execute(
                    "SELECT ltrim(material, '0') AS material, "
                    "max(material_description) AS material_description, "
                    "count(DISTINCT characteristic) AS characteristics "
                    "FROM " + MASTER_TABLE + " WHERE is_active AND " + clause +
                    " GROUP BY ltrim(material, '0') ORDER BY ltrim(material, '0') LIMIT %s",
                    params + [int(limit)],
                )
                return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"search_materials failed: {e}")
        return []


def get_material_characteristics(material) -> dict:
    """
    Every active characteristic of one material, grouped:
      {"found": bool, "material": "22001885", "material_description": "...",
       "chars": [{"code", "description", "class_code", "class_description", "is_ps",
                  "free_entry", "values": [{"value", "text"}]}]}
    A characteristic is a pick list when it has non-blank values, free entry when it
    has a blank one (or none at all).
    """
    mat = _norm_material(material)
    out = {"found": False, "material": mat, "material_description": "", "chars": []}
    if not mat:
        return out
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if not _table_exists(cur, MASTER_TABLE):
                    return out
                cur.execute(
                    "SELECT material_description, class_code, class_description, characteristic, "
                    "characteristic_desc, char_value, value_description "
                    "FROM " + MASTER_TABLE + " WHERE is_active AND ltrim(upper(material), '0') = %s "
                    "ORDER BY class_code, characteristic, char_value",
                    (mat,),
                )
                rows = cur.fetchall()
    except Exception as e:
        logger.error(f"get_material_characteristics failed for {mat}: {e}")
        return out
    if not rows:
        return out
    grouped = {}
    for r in rows:
        key = (r["class_code"], r["characteristic"])
        g = grouped.get(key)
        if g is None:
            g = grouped[key] = {
                "code": r["characteristic"],
                "description": r["characteristic_desc"],
                "class_code": r["class_code"],
                "class_description": r["class_description"],
                "is_ps": bool(_PS_RE.match(str(r["characteristic"] or "").strip())),
                "free_entry": False,
                "values": [],
            }
        if (r["char_value"] or "") == "":
            g["free_entry"] = True
        else:
            g["values"].append({"value": r["char_value"], "text": r["value_description"] or ""})
    out["found"] = True
    out["material_description"] = rows[0]["material_description"] or ""
    out["chars"] = list(grouped.values())
    return out


def browse_rows(q: str, limit: int = BROWSE_LIMIT) -> dict:
    """Flat rows for the browse page: {"rows": [...], "truncated": bool}."""
    clause, params = _search_clause(q)
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if not _table_exists(cur, MASTER_TABLE):
                    return {"rows": [], "truncated": False}
                cur.execute(
                    "SELECT ltrim(material, '0') AS material, material_description, class_code, "
                    "class_description, characteristic, characteristic_desc, char_value, value_description "
                    "FROM " + MASTER_TABLE + " WHERE is_active AND " + clause +
                    " ORDER BY ltrim(material, '0'), class_code, characteristic, char_value LIMIT %s",
                    params + [int(limit) + 1],
                )
                rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"browse_rows failed: {e}")
        return {"rows": [], "truncated": False}
    truncated = len(rows) > limit
    return {"rows": rows[:limit], "truncated": truncated}
