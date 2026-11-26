"""
classification_helper.py

Robot Framework library (put it next to the split robot file).

Classification screen (MIGO -> Batch tab -> Classification button):

    Characteristic Description | Value
    ---------------------------+----------
    SILICONE OIL (PDMS)        | [ input ]
    VENDOR FOR SILICONE OIL    | [ input ]

For every wanted {description, value} pair this library
  1. reads the WHOLE table first (scrolling if there are more rows than visible),
  2. compares the wanted description with the "Characteristic Description"
     column (case / extra-space insensitive, exact match),
  3. stops short of typing when the description is on two or more rows
     (DUPLICATE) or the cell already holds a different value
     (PREFILLED_DIFFERENT). A cell that already holds the wanted value is left
     alone and counts as OK,
  4. otherwise types the value into that row's Value box and presses Enter,
  5. reads the status bar after Enter: an error (E) or abort (A) gives
     SAP_ERROR and nothing else is typed (the rest are NOT_ATTEMPTED),
  6. at the end reads the table again to confirm every value is still there
     (SAP can overwrite a value through a characteristic dependency).
Descriptions that are not on the screen are never typed anywhere.
"""
import json
import os
import re
from decimal import Decimal

# "1234", "1,234.00 INR", "INR 1,23,456.50". A comma counts as a thousands
# separator only when the last group has 3 digits, so "12,50" is NOT 1250.
# A unit must be separated by a space, so the code "100A" is NOT the number 100.
_NUMBER = re.compile(
    r"(?:(?P<pre>[A-Z]{3})\s+)?"
    r"(?P<num>-?(?:\d{1,3}(?:,\d{2,3})*,\d{3}|\d+)(?:\.\d+)?)"
    r"(?:\s+(?P<post>[A-Z]{1,5}|%))?"
)


def _norm(text):
    """Upper-case, collapse whitespace: 'Silicone  oil (pdms) ' -> 'SILICONE OIL (PDMS)'."""
    return re.sub(r"\s+", " ", str(text if text is not None else "")).strip().upper()


def _cell_value(text):
    """Cell text without surrounding blanks. An empty SAP display mask ('____') -> ''."""
    s = str(text if text is not None else "").strip()
    if "_" in s and re.fullmatch(r"[_.,\s]+", s):
        return ""
    return s


def _as_number(text):
    m = _NUMBER.fullmatch(text)
    if not m:
        return None
    return Decimal(m.group("num").replace(",", "")), (m.group("pre") or m.group("post") or "")


def values_equal(shown, wanted):
    """
    True when the cell content means the wanted value: same text (case / space
    insensitive), same code ignoring leading zeros ("0010" == "10"), or the same
    number ("1,234.00 INR" == "1234"). Two different units are never equal.
    """
    s, w = _norm(shown), _norm(wanted)
    if not s or not w:
        return s == w
    if s == w:
        return True
    if s.lstrip("0") and s.lstrip("0") == w.lstrip("0"):
        return True
    a, b = _as_number(s), _as_number(w)
    if a is None or b is None:
        return False
    return a[0] == b[0] and (not a[1] or not b[1] or a[1] == b[1])


def _load_names():
    """
    Optional lookup file characteristic_names.json (next to this file, or the path in
    the CHAR_NAMES_FILE environment variable):
        {"SILICONE OIL (PDMS)": {"0010": "WACKER FLUID 1000", ...}, ...}
    After a code is typed SAP shows the value's NAME in the cell, so the name is an
    accepted read-back too. A missing or broken file is not an error.
    """
    path = os.environ.get("CHAR_NAMES_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "characteristic_names.json")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return {}
    out = {}
    for desc, codes in (raw or {}).items():
        if isinstance(codes, dict):
            out[_norm(desc)] = {_norm(c).lstrip("0"): str(n) for c, n in codes.items()}
    return out


def _accepted_values(w, names=None):
    """Everything SAP may legitimately show after the wanted value was typed."""
    acc = [w["value"]]
    if w.get("text"):
        acc.append(w["text"])
    if names is None:
        names = _load_names()
    nm = names.get(_norm(w["description"]), {}).get(_norm(w["value"]).lstrip("0"))
    if nm:
        acc.append(nm)
    return acc


def _matches(shown, accepted):
    return any(values_equal(shown, a) for a in accepted)


def normalize_characteristics(raw):
    """
    Accepts either
        [{"description": "SILICONE OIL (PDMS)", "value": "0010"}, ...]
    or  {"SILICONE OIL (PDMS)": "0010", ...}
    and returns a clean list of {"description": ..., "value": ...}.
    Entries with an empty description or an empty value are dropped.
    """
    out = []
    if not raw:
        return out
    if isinstance(raw, dict):
        items = [{"description": k, "value": v} for k, v in raw.items()]
    else:
        items = list(raw)
    for it in items:
        if not isinstance(it, dict):
            continue
        desc = it.get("description", it.get("desc", it.get("characteristic_desc", "")))
        val = it.get("value", it.get("char_value", ""))
        txt = it.get("text", it.get("value_text", it.get("value_desc", "")))
        desc = str(desc if desc is not None else "").strip()
        val = str(val if val is not None else "").strip()
        txt = str(txt if txt is not None else "").strip()
        if desc and val:
            item = {"description": desc, "value": val}
            if txt:
                item["text"] = txt
            out.append(item)
    return out


# --------------------------------------------------------------------------- #
# SAP GUI scripting helpers
# --------------------------------------------------------------------------- #
def _find_table(session, table_id):
    """findById(table_id); if the layout differs, search wnd[0]/usr for tblSAPLCTMSCHARS_S."""
    try:
        return session.findById(table_id)
    except Exception:
        pass

    def walk(node, depth):
        if depth > 8:
            return None
        try:
            if str(node.Id).endswith("tblSAPLCTMSCHARS_S"):
                return node
            kids = node.Children
            for i in range(kids.Count):
                found = walk(kids.ElementAt(i), depth + 1)
                if found is not None:
                    return found
        except Exception:
            return None
        return None

    table = walk(session.findById("wnd[0]/usr"), 0)
    if table is None:
        raise AssertionError("Classification characteristic table not found on the screen")
    return table


def _visible_rows(table):
    """
    Returns {visible_row_index: {"desc": text, "value_cell": comtype}} for the rows
    currently shown. Column 0 = Characteristic Description, column 1 = Value.
    """
    desc_cells, value_cells = {}, {}
    kids = table.Children
    for i in range(kids.Count):
        c = kids.ElementAt(i)
        m = re.search(r"\[(\d+),(\d+)\]$", str(c.Id))
        if not m:
            continue
        col, row = int(m.group(1)), int(m.group(2))
        if col == 0:
            desc_cells[row] = c
        elif col == 1:
            value_cells[row] = c
    rows = {}
    for r, dc in desc_cells.items():
        try:
            text = dc.Text
        except Exception:
            text = ""
        rows[r] = {"desc": str(text), "value_cell": value_cells.get(r)}
    return rows


def _popup_text(session):
    try:
        wnd = session.findById("wnd[1]")
    except Exception:
        return None
    texts = []
    try:
        usr = wnd.findById("usr")
        kids = usr.Children
        for i in range(kids.Count):
            try:
                t = str(kids.ElementAt(i).Text).strip()
                if t:
                    texts.append(t)
            except Exception:
                pass
    except Exception:
        pass
    return " | ".join(texts) or "(popup without text)"


def _status_bar(session):
    """(message type, text) of the main window's status bar. Not guarded on purpose:
    if it cannot be read, the row must end as ERROR, never as OK."""
    sbar = session.findById("wnd[0]/sbar")
    return str(sbar.MessageType or "").strip().upper(), str(sbar.Text or "").strip()


def _scroll_info(table):
    try:
        sb = table.verticalScrollbar
        return int(sb.Position), int(sb.Maximum)
    except Exception:
        return 0, 0


def _set_scroll(table, position):
    try:
        table.verticalScrollbar.Position = int(position)
        return True
    except Exception:
        return False


def _scan_table(session, table_id):
    """Reads the whole table: {absolute_row: {"desc": text, "value": text}}."""
    rows = {}
    _set_scroll(_find_table(session, table_id), 0)
    for _ in range(200):
        table = _find_table(session, table_id)
        pos, maximum = _scroll_info(table)
        visible = _visible_rows(table)
        page_has_text = False
        for vrow, info in visible.items():
            if not info["desc"].strip():
                continue
            page_has_text = True
            cell = info["value_cell"]
            rows[pos + vrow] = {
                "desc": info["desc"].strip(),
                "value": _cell_value(cell.Text) if cell is not None else "",
            }
        if not page_has_text:
            break
        new_pos = pos + max(len(visible), 1)
        if maximum and new_pos > maximum:
            new_pos = maximum
        if new_pos == pos or not _set_scroll(table, new_pos):
            break
        if _scroll_info(_find_table(session, table_id))[0] == pos:
            break  # scrollbar did not move -> end of the table
    return rows


def _show_row(session, table_id, abs_row):
    """Scrolls abs_row into view and returns its {"desc", "value_cell"} (or None)."""
    table = _find_table(session, table_id)
    pos, maximum = _scroll_info(table)
    visible = _visible_rows(table)
    if abs_row - pos not in visible:
        _set_scroll(table, min(abs_row, maximum) if maximum else abs_row)
        table = _find_table(session, table_id)
        pos = _scroll_info(table)[0]
        visible = _visible_rows(table)
    return visible.get(abs_row - pos)


def _rows_for(rows, key):
    return [r for r in sorted(rows) if _norm(rows[r]["desc"]) == key]


def _result(wanted, status="ERROR", names=None):
    return {
        "description": wanted["description"],
        "value": wanted["value"],
        "accepted": _accepted_values(wanted, names),
        "status": status,
        "row": -1,
        "readback": "",
        "popup": "",
        "message_type": "",
        "status_bar": "",
        "detail": "",
        "screen_descriptions": [],
    }


def characteristics_by_row(session, table_id, values_by_row):
    """
    For the old input style (char_value / license_type / exchange_rate), which names
    a table row instead of a description. values_by_row: {absolute_row: value}.
    Returns the {"description", "value"} list for fill_characteristics(), using the
    description SAP shows on each row. Empty values are left out.
    """
    wanted = {int(r): str(v).strip() for r, v in values_by_row.items() if str(v or "").strip()}
    if not wanted:
        return []
    rows = _scan_table(session, table_id)
    return [
        {
            "description": rows[r]["desc"] if r in rows else "(no characteristic on table row %d)" % r,
            "value": wanted[r],
        }
        for r in sorted(wanted)
    ]


def _type_value(session, cell, res):
    """Types the value + Enter and records popup / status bar. True = SAP raised an error."""
    cell.setFocus()
    cell.Text = res["value"]
    session.findById("wnd[0]").sendVKey(0)  # Enter
    mtype, text = _status_bar(session)
    # an info / warning popup after Enter would block the next row
    popup = _popup_text(session)
    if popup:
        res["popup"] = popup
        try:
            session.findById("wnd[1]/tbar[0]/btn[0]").press()
        except Exception:
            pass
        if mtype not in ("E", "A"):
            mtype, text = _status_bar(session)
    res["message_type"], res["status_bar"] = mtype, text
    return mtype in ("E", "A")


def fill_characteristics(session, table_id, wanted):
    """
    wanted: list/dict accepted by normalize_characteristics().
    Returns a list of result dicts, one per wanted characteristic:
        {"description", "value", "status", "row", "readback", "popup",
         "message_type", "status_bar", "detail", "screen_descriptions"}
    Only status OK is a success. Others: MISMATCH | NOT_FOUND | NOT_EDITABLE |
    DUPLICATE | PREFILLED_DIFFERENT | POPUP | SAP_ERROR | NOT_ATTEMPTED | ERROR
    """
    wanted = normalize_characteristics(wanted)
    names = _load_names()
    results = {}
    pending = {}  # normalised description -> wanted dict
    order = []

    for w in wanted:
        key = _norm(w["description"])
        if key not in order:
            order.append(key)
            pending[key] = w
        elif key in pending and not values_equal(pending[key]["value"], w["value"]):
            res = _result(w, "DUPLICATE", names)
            res["detail"] = "the input lists this description twice with different values: %r and %r" % (
                pending.pop(key)["value"], w["value"])
            results[key] = res

    if not order:
        return []

    stopped = False
    rows = None  # last full read of the table; None = it must be read (again)
    while pending and not stopped:
        # The screen only changes on Enter, so the read made right after one Enter is
        # also the starting point for the next value (one full read per value typed).
        if rows is None:
            rows = _scan_table(session, table_id)
        found = [(_rows_for(rows, k)[0], k) for k in pending if _rows_for(rows, k)]
        if not found:
            break
        _, key = min(found)  # screen order, top to bottom
        w = pending.pop(key)
        res = results[key] = _result(w, names=names)
        matches = _rows_for(rows, key)
        res["row"] = matches[0]
        try:
            if len(matches) > 1:
                res["status"] = "DUPLICATE"
                res["detail"] = "description is on %d screen rows: %s" % (
                    len(matches), ", ".join("row %d = %r" % (r, rows[r]["value"]) for r in matches))
                continue
            info = _show_row(session, table_id, matches[0])
            if info is None or _norm(info["desc"]) != key:
                res["detail"] = "table row moved while scrolling -- nothing typed"
                continue
            cell = info["value_cell"]
            if cell is None:
                res["status"] = "NOT_EDITABLE"
                continue
            current = _cell_value(cell.Text)
            if current:
                res["readback"] = current
                if _matches(current, res["accepted"]):
                    res["status"] = "OK"
                    res["detail"] = "already filled with the wanted value -- not typed"
                else:
                    res["status"] = "PREFILLED_DIFFERENT"
                    res["detail"] = (
                        "cell already holds %r, wanted %r -- not overwritten "
                        "(SAP may have set it from an earlier characteristic)" % (current, w["value"])
                    )
                continue
            if hasattr(cell, "Changeable") and not cell.Changeable:
                res["status"] = "NOT_EDITABLE"
                continue
            rows = None  # about to press Enter: SAP can redraw, add or move rows
            if _type_value(session, cell, res):
                res["status"] = "SAP_ERROR"
                res["detail"] = "SAP rejected the value: %s" % res["status_bar"]
                stopped = True
                continue
            rows = _scan_table(session, table_id)
            values = [rows[r]["value"] for r in _rows_for(rows, key)]
            good = [v for v in values if _matches(v, res["accepted"])]
            res["readback"] = good[0] if good else (values[0] if values else "")
            res["status"] = "OK" if good else "MISMATCH"
            if res["status"] == "OK" and res["popup"]:
                # SAP showed a popup after Enter (it was read and confirmed so the screen
                # stays usable). Nobody saw what SAP asked, so do not treat this as OK.
                res["status"] = "POPUP"
                res["detail"] = "SAP showed a popup after Enter: %s" % res["popup"]
        except Exception as exc:
            res["status"] = "ERROR"
            res["detail"] = str(exc)

    # last look: a later Enter may have changed an earlier value
    final_rows = {}
    if not stopped:
        final_rows = rows if rows is not None else _scan_table(session, table_id)
        for key, res in results.items():
            if res["status"] != "OK":
                continue
            filled = [final_rows[r]["value"] for r in _rows_for(final_rows, key) if final_rows[r]["value"]]
            if not any(_matches(v, res["accepted"]) for v in filled):
                res["status"] = "MISMATCH"
                res["readback"] = filled[0] if filled else ""
                res["detail"] = "value was gone or changed after all characteristics were entered"
            elif len(filled) > 1:
                res["status"] = "DUPLICATE"
                res["detail"] = "description now has several filled rows: %s" % filled

    # whatever is still pending was never reached or is not in the table
    shown = [final_rows[r]["desc"] for r in sorted(final_rows)]
    for key, w in pending.items():
        res = results[key] = _result(w, "NOT_ATTEMPTED" if stopped else "NOT_FOUND", names)
        if stopped:
            res["detail"] = "not typed because SAP raised an error on an earlier characteristic"
        else:
            res["screen_descriptions"] = shown
            res["detail"] = "SAP showed these descriptions: %s" % " ; ".join(shown)

    # return in the order the wanted list was given
    return [results[k] for k in order if k in results]
