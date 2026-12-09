"""
services/migo_split.py -- MIGO 105 split batch: request checks, bot data, bot output.

Pure functions only (no Flask, no database, no SAP), so every rule here can be
tested on its own. app.py calls build_split_request() before a job is queued;
services/rf_runner.py calls parse_bot_output() after the robot has finished.

What the browser sends (all of it is re-checked here, nothing is trusted):

    split = {"lines": [
        {"item_no": "10", "mode": "split",
         "parts": [{"qty": "2000", "location": "1010", "batch": "B-001",
                    "chars": [{"code": "SPS0067", "description": "SILICONE OIL (PDMS)",
                               "value": "0010", "text": "WACKER FLUID 1000"}]},
                   {...}]},
        {"item_no": "20", "mode": "normal"},
        {"item_no": "30", "mode": "normal", "location": "1010",
         "chars": [{"code": "SPS0067", "description": "SILICONE OIL (PDMS)", "value": "0010"}]}]}

    A normal line may carry "chars" (a classification without any split). It goes to the robot as
    ONE row for the item; the robot treats exactly one row as a normal line and classifies it.

What the robot gets (one row per split part, one row per normal line):

    {"item_no": "10", "qty": "2000", "location": "1010", "batch": "B-001",
     "characteristics": [{"description": "SILICONE OIL (PDMS)", "value": "0010",
                          "text": "WACKER FLUID 1000"}]}

The line data (item numbers, material codes, quantities) always comes from the
saved MIGO 103 entry (items_data), never from the browser.
"""
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Callable, Optional

MAX_PARTS = 10          # parts per split line
BATCH_MAX_LEN = 10      # width of SAP's batch field (CHARG)
CHAR_VALUE_MAX_LEN = 100
# Characteristics SAP fills itself (PS0010 ... PS0013: batch start/end date and time).
# They are shown in the portal but never sent to the bot.
_PS_RE = re.compile(r"^PS\d", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def norm_item(value) -> str:
    """PO item number without blanks and leading zeros: '00010' -> '10'."""
    return str(value if value is not None else "").strip().lstrip("0")


def norm_material(value) -> str:
    return str(value if value is not None else "").strip().lstrip("0").upper()


def norm_text(value) -> str:
    """Case and spacing insensitive form of a description."""
    return " ".join(str(value if value is not None else "").split()).upper()


def is_ps_characteristic(code) -> bool:
    return bool(_PS_RE.match(str(code or "").strip()))


def is_batch_number_characteristic(code, description) -> bool:
    """The "Batch Number" characteristic (PP0002). SAP fills it by itself with the batch of the
    split row (seen in the bot log: the cell already holds 1234 / 5678), and the bot refuses any
    other value, so it is never typed and never shown in the form."""
    return (str(code or "").strip().upper() == "PP0002"
            or norm_text(description) == "BATCH NUMBER")


def qty_to_milli(value) -> Optional[int]:
    """'1,234.500' -> 1234500 (thousandths). None when it is not a number with at most
    3 decimals. Whole numbers are used so that sums compare exactly."""
    s = str(value if value is not None else "").strip().replace(",", "")
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    m = d * 1000
    if m != m.to_integral_value():
        return None
    return int(m)


def milli_to_str(milli: int) -> str:
    """1234500 -> '1234.5', 2000000 -> '2000'. Same style as the MIGO 103 quantities."""
    sign = "-" if milli < 0 else ""
    milli = abs(int(milli))
    whole, frac = divmod(milli, 1000)
    if frac:
        return "%s%d.%s" % (sign, whole, ("%03d" % frac).rstrip("0"))
    return "%s%d" % (sign, whole)


def _as_dict_list(raw) -> list:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    return [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []


# --------------------------------------------------------------------------- #
# characteristics of one part
# --------------------------------------------------------------------------- #
def _clean_part_chars(raw_chars, master_chars, label, errors, warnings):
    """
    Returns the [{"description", "value", "text"?}] list for the robot.
    - blank values are skipped (the user left that characteristic out)
    - "Batch Number" (PP0002) is dropped: SAP fills it with the row's batch itself
    - PS characteristics are dropped (SAP fills them), EXCEPT a PS characteristic that has a
      value list in the master: SAP does not fill those, the user picks the value
    - a characteristic is recognised by its code, by its description, or by "code description"
      as shown on the material master page (e.g. "PS0001 INITIATOR TYPE 1")
    - description and name come from the material master whenever the characteristic is
      known there; a value that is not in the master is allowed (manual entry) and only
      produces a warning, SAP decides
    - the same description twice in one part is an error
    """
    master_chars = master_chars or []
    by_code = {norm_text(c.get("code")): c for c in master_chars if c.get("code")}
    by_desc = {norm_text(c.get("description")): c for c in master_chars if c.get("description")}
    by_full = {norm_text("%s %s" % (c.get("code"), c.get("description"))): c
               for c in master_chars if c.get("code") and c.get("description")}
    out, seen = [], set()
    if not isinstance(raw_chars, list):
        return out
    for ch in raw_chars:
        if not isinstance(ch, dict):
            continue
        code = str(ch.get("code") or "").strip()
        desc = str(ch.get("description") or ch.get("desc") or "").strip()
        value = str(ch.get("value") if ch.get("value") is not None else "").strip()
        text = str(ch.get("text") or "").strip()

        known = by_code.get(norm_text(code)) if code else None
        if known is None and desc:
            known = by_desc.get(norm_text(desc)) or by_full.get(norm_text(desc))
        if known is not None:
            desc = str(known.get("description") or desc).strip()
            code = str(known.get("code") or code).strip()
            if known.get("is_ps") and not (known.get("values") or []):
                continue          # SAP fills it (dates, times ...): never typed
        elif is_ps_characteristic(code):
            continue              # PS code the master does not know: SAP fills it
        if is_batch_number_characteristic(code, desc):
            continue              # SAP fills "Batch Number" from the split row's batch
        if not value:
            continue
        if not desc:
            errors.append("%s: a characteristic value was entered without its description." % label)
            continue
        if len(value) > CHAR_VALUE_MAX_LEN:
            errors.append("%s: the value for %s is longer than %d characters." % (label, desc, CHAR_VALUE_MAX_LEN))
            continue
        key = norm_text(desc)
        if key in seen:
            errors.append("%s: %s is listed twice." % (label, desc))
            continue
        seen.add(key)

        if known is None:
            warnings.append("%s: %s is not in the material master, SAP will decide." % (label, desc))
        else:
            allowed = known.get("values") or []
            if allowed:  # pick list
                hit = next((v for v in allowed if str(v.get("value") or "").strip().upper() == value.upper()), None)
                if hit is None:
                    warnings.append("%s: %s = %s is not in the material master list, SAP will decide." % (label, desc, value))
                else:
                    text = str(hit.get("text") or "").strip()  # the name always comes from the master
            else:        # free entry: typed as given, SAP shows no separate name
                text = ""
        item = {"description": desc, "value": value}
        if text:
            item["text"] = text
        out.append(item)
    return out


# --------------------------------------------------------------------------- #
# the whole request
# --------------------------------------------------------------------------- #
def build_split_request(
    split: dict,
    items_data,
    line_batches,
    document_location: str,
    allowed_locations: Optional[set],
    master_for: Callable[[str], dict],
) -> dict:
    """
    Checks a split request and builds the robot rows.

    split              the "split" object sent by the browser (see module docstring)
    items_data         migo_entries.items_data (the lines saved by MIGO 103)
    line_batches       [{"line": 1, "batch": "..."}] -- batches typed for NORMAL lines
    document_location  storage location of the document (fallback for a normal line that has none of its own; may be empty)
    allowed_locations  set of valid storage location codes (upper case), or None = not checked
    master_for         master_for(material_code) -> {"found": bool, "chars": [
                           {"code", "description", "is_ps", "values": [{"value", "text"}]}]}

    Returns {"ok", "errors", "warnings", "bot_rows", "entry", "summary"}.
    "entry" is the cleaned form of what the user entered (kept for the audit trail).
    """
    errors, warnings = [], []
    items = _as_dict_list(items_data)
    lines_in = split.get("lines") if isinstance(split, dict) else None
    if not isinstance(lines_in, list) or not lines_in:
        return {"ok": False, "errors": ["No split data was sent."], "warnings": [],
                "bot_rows": [], "entry": {}, "summary": {}}

    # ---- the document's lines, by PO item number ----
    by_item = {}
    for it in items:
        key = norm_item(it.get("item_no"))
        if not key:
            errors.append(
                "Line %s of this record has no PO item number (saved before item numbers were kept), "
                "so the split release cannot be used for it." % (it.get("line") or "?"))
            continue
        if key in by_item:
            errors.append("PO item %s appears twice in the saved MIGO 103 lines." % key)
            continue
        by_item[key] = it
    if errors:
        return {"ok": False, "errors": errors, "warnings": warnings, "bot_rows": [], "entry": {}, "summary": {}}

    # ---- what the user chose for each line ----
    chosen = {}
    for ln in lines_in:
        if not isinstance(ln, dict):
            continue
        key = norm_item(ln.get("item_no"))
        if key not in by_item:
            errors.append("PO item %s is not a line of this document." % (ln.get("item_no") or "?"))
            continue
        if key in chosen:
            errors.append("PO item %s was sent twice." % key)
            continue
        chosen[key] = ln
    def _has_classification(c):
        chars = c.get("chars") if str(c.get("mode")) != "split" else None
        return isinstance(chars, list) and any(
            isinstance(x, dict) and str(x.get("value") if x.get("value") is not None else "").strip()
            for x in chars)
    if not any(str(c.get("mode")) == "split" or _has_classification(c) for c in chosen.values()):
        errors.append("No line is set to split batch or to get a classification.")

    normal_batch = {}
    for b in _as_dict_list(line_batches):
        try:
            normal_batch[int(b.get("line"))] = str(b.get("batch") or "").strip()
        except (TypeError, ValueError):
            continue

    bot_rows, entry_lines = [], []
    used_batches = {}   # (material, batch) -> label, to catch the same batch twice
    n_parts = 0

    for it in items:   # keep the PO order of the document
        key = norm_item(it.get("item_no"))
        ln = chosen.get(key)
        material = norm_material(it.get("material_code"))
        label_line = "Item %s" % key

        if ln is None or str(ln.get("mode")) != "split":
            # NORMAL line: exactly what the normal 105 does (batch typed or blank, document location)
            try:
                batch = normal_batch.get(int(it.get("line")), str(it.get("batch") or "").strip())
            except (TypeError, ValueError):
                batch = str(it.get("batch") or "").strip()
            if len(batch) > BATCH_MAX_LEN:
                errors.append("%s: batch '%s' is longer than %d characters." % (label_line, batch, BATCH_MAX_LEN))
            if batch:
                k = (material, batch.upper())
                if k in used_batches:
                    errors.append("%s: batch '%s' is already used by %s." % (label_line, batch, used_batches[k]))
                used_batches[k] = label_line
            # the line's own storage location (chosen next to the line); the document location
            # is only the fallback. One of the two must exist and be an active location.
            nloc = str((ln or {}).get("location") or "").strip() or str(document_location or "").strip()
            if not nloc:
                errors.append("%s: choose a storage location." % label_line)
            elif allowed_locations is not None and nloc.upper() not in allowed_locations:
                errors.append("%s: storage location %s is not an active location." % (label_line, nloc))
            n_chars = []
            raw_n_chars = (ln or {}).get("chars")
            if isinstance(raw_n_chars, list) and raw_n_chars:
                n_master = master_for(material) or {}
                n_chars = _clean_part_chars(raw_n_chars, n_master.get("chars") or [], label_line, errors, warnings)
                if not n_chars:
                    warnings.append("%s: no usable characteristic value was left, the line is released "
                                    "without a classification." % label_line)
            bot_rows.append({"item_no": key, "location": nloc, "batch": batch,
                             "characteristics": n_chars})
            n_entry = {"item_no": key, "mode": "normal", "batch": batch, "location": nloc}
            if n_chars:
                n_entry["characteristics"] = n_chars
            entry_lines.append(n_entry)
            continue

        # ---- SPLIT line ----
        parts_in = ln.get("parts")
        if not isinstance(parts_in, list) or not (2 <= len(parts_in) <= MAX_PARTS):
            errors.append("%s: a split needs between 2 and %d parts." % (label_line, MAX_PARTS))
            continue
        master = master_for(material) or {}
        master_chars = master.get("chars") or []
        line_milli = qty_to_milli(it.get("qty_actual"))
        total = 0
        parts_out = []
        for idx, p in enumerate(parts_in, 1):
            label = "%s, part %d" % (label_line, idx)
            if not isinstance(p, dict):
                errors.append("%s: empty part." % label)
                continue
            milli = qty_to_milli(p.get("qty"))
            if milli is None or milli <= 0:
                errors.append("%s: quantity must be a number above 0 (at most 3 decimals)." % label)
                milli = 0
            total += milli
            loc = str(p.get("location") or "").strip()
            if not loc:
                errors.append("%s: storage location is required." % label)
            elif allowed_locations is not None and loc.upper() not in allowed_locations:
                errors.append("%s: storage location %s is not an active location." % (label, loc))
            batch = str(p.get("batch") or "").strip()
            if not batch:
                errors.append("%s: batch is required." % label)
            elif len(batch) > BATCH_MAX_LEN:
                errors.append("%s: batch '%s' is longer than %d characters." % (label, batch, BATCH_MAX_LEN))
            else:
                k = (material, batch.upper())
                if k in used_batches:
                    errors.append("%s: batch '%s' is already used by %s." % (label, batch, used_batches[k]))
                used_batches[k] = label
            chars = _clean_part_chars(p.get("chars"), master_chars, label, errors, warnings)
            row = {"item_no": key, "qty": milli_to_str(milli), "location": loc, "batch": batch,
                   "characteristics": chars}
            parts_out.append(row)
            bot_rows.append(row)
            n_parts += 1
        if line_milli is None:
            warnings.append("%s: the line quantity is not known, the parts total could not be compared "
                            "(the bot compares each part with SAP)." % label_line)
        elif total != line_milli:
            errors.append("%s: the parts add up to %s but the line quantity is %s."
                          % (label_line, milli_to_str(total), milli_to_str(line_milli)))
        entry_lines.append({"item_no": key, "mode": "split", "parts": parts_out})

    ok = not errors
    return {
        "ok": ok,
        "errors": errors,
        "warnings": warnings,
        "bot_rows": bot_rows if ok else [],
        "entry": {"lines": entry_lines},
        "summary": {"lines": len(items), "split_lines": sum(1 for e in entry_lines if e["mode"] == "split"),
                    "classified_lines": sum(1 for e in entry_lines
                                            if e["mode"] == "normal" and e.get("characteristics")),
                    "parts": n_parts},
    }


# --------------------------------------------------------------------------- #
# robot output
# --------------------------------------------------------------------------- #
def _marker(output: str, name: str) -> Optional[str]:
    m = None
    for m in re.finditer(r"RESULT:%s:(.*)" % re.escape(name), output or ""):
        pass   # the last one wins
    return m.group(1).strip() if m else None


def _json_marker(output: str, name: str):
    raw = _marker(output, name)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def parse_bot_output(output: str) -> dict:
    """
    Reads the RESULT: lines the split robot prints and returns

      {"outcome": "posted" | "check_only" | "blocked" | "manual_check" | "failed",
       "doc_number": "4900001234" | "",
       "status_message": SAP's status bar after Post, "check_message": {...} | None,
       "classification_messages": [...], "failure": {...} | None, "problems": [text, ...]}

    "problems" is a list of plain sentences that say what went wrong, for the user.
    """
    doc = _marker(output, "MATERIAL_DOC_NUMBER") or ""
    failure = _json_marker(output, "MIGO_SPLIT_FAILURE")
    check = _json_marker(output, "MIGO_CHECK_MESSAGE")
    cmsgs = _json_marker(output, "MIGO_CLASSIFICATION_MESSAGES") or []
    status_msg = _marker(output, "MIGO_SPLIT_STATUS_MSG") or ""

    problems = []
    if isinstance(failure, dict):
        for b in failure.get("blockers") or []:
            problems.append(str(b))
        if not problems and failure.get("message"):
            problems.append(str(failure["message"]))
    if isinstance(cmsgs, list):
        for m in cmsgs:
            if not isinstance(m, dict):
                continue
            step = str(m.get("step") or "")
            if step in ("characteristic_mismatch", "sap_error", "not_found", "error"):
                problems.append(_describe_message(m))

    if doc == "CHECK_ONLY_NOT_POSTED":
        outcome = "check_only"
    elif doc == "NOT_POSTED_CLASSIFICATION":
        outcome = "blocked"
    elif doc == "MANUAL_CHECK_REQUIRED":
        outcome = "manual_check"
    elif re.fullmatch(r"\d{8,12}", doc):
        outcome = "posted"
    else:
        outcome = "failed"
        doc = ""
    return {
        "outcome": outcome,
        "doc_number": doc if outcome == "posted" else "",
        "status_message": status_msg,
        "check_message": check if isinstance(check, dict) else None,
        "classification_messages": cmsgs if isinstance(cmsgs, list) else [],
        "failure": failure if isinstance(failure, dict) else None,
        "problems": problems,
    }


def _describe_message(m: dict) -> str:
    where = "item %s part %s" % (m.get("item_no", "?"), m.get("split_row", "?"))
    what = str(m.get("description") or "").strip()
    detail = str(m.get("detail") or m.get("status_bar") or m.get("popup") or "").strip()
    wanted = str(m.get("wanted") or "").strip()
    shows = str(m.get("cell_shows") or "").strip()
    bits = [where + (": " + what if what else "")]
    if wanted:
        bits.append("wanted %s" % wanted)
    if shows:
        bits.append("SAP shows %s" % shows)
    if detail:
        bits.append(detail)
    return " | ".join(bits)
