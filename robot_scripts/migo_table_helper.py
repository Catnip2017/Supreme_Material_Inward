"""
migo_table_helper.py -- reads the MIGO item overview table (tblSAPLMIGOTV_GOITEM)
and selects a row by PO item (EBELP).

Why a helper: SAP GUI only creates cell objects for columns currently scrolled
into view. EBELP sits at column 39 (far right), so a fixed findById(...[39,row])
or table.GetCell(row, 39) fails / returns nothing until that column is visible.
This helper finds cells by NAME among the table's live children and scrolls the
table horizontally until the wanted column appears.

Used from migo_split.robot as a Robot Framework library:
    Library    ${CURDIR}/migo_table_helper.py
"""
import time


def _clean(v):
    """Strip SAP display masks ('____', '_.___') and whitespace."""
    return str(v or "").replace("_", "").strip()


def _norm_item(v):
    """'00020' -> '20', '20' -> '20', '' -> ''."""
    s = _clean(v)
    return s.lstrip("0") or ("0" if s else "")


def _find_in_children(table, field, visual_row):
    """Return the live cell whose Name == field and whose Id ends with ',row]'."""
    suffix = ",%d]" % int(visual_row)
    try:
        count = table.Children.Count
    except Exception:
        return None
    for i in range(count):
        try:
            c = table.Children.ElementAt(i)
            if str(c.Name) == field and str(c.Id).endswith(suffix):
                return c
        except Exception:
            continue
    return None


def find_cell(session, table_id, field, visual_row):
    """Find a cell by field name in the given visible row; scrolls the table
    horizontally if the column is not currently rendered. Returns the COM
    object or None."""
    table = session.findById(table_id)
    cell = _find_in_children(table, field, visual_row)
    if cell is not None:
        return cell
    try:
        hs = table.horizontalScrollbar
        maximum = int(hs.Maximum)
    except Exception:
        return None
    for pos in range(0, maximum + 1):
        try:
            session.findById(table_id).horizontalScrollbar.position = pos
        except Exception:
            break
        time.sleep(0.15)
        table = session.findById(table_id)
        cell = _find_in_children(table, field, visual_row)
        if cell is not None:
            return cell
    return None


def _scroll_vertical(session, table_id, pos):
    try:
        session.findById(table_id).verticalScrollbar.position = int(pos)
        time.sleep(0.4)
    except Exception:
        pass


def _scroll_horizontal_home(session, table_id):
    try:
        session.findById(table_id).horizontalScrollbar.position = 0
        time.sleep(0.2)
    except Exception:
        pass


def _column_index(table, field):
    """Index of the column whose Name is `field` (columns collection holds
    ALL columns, visible or not)."""
    try:
        for i in range(table.Columns.Count):
            if str(table.Columns.ElementAt(i).Name) == field:
                return i
    except Exception:
        pass
    return None


def show_column_once(session, table_id, field):
    """Bring column `field` on screen with as little scrolling as possible:
    1) already visible -> do nothing
    2) jump the horizontal scrollbar straight to the column's index (one move)
    3) only if that misses, step right until it appears
    Returns True if the column is on screen."""
    table = session.findById(table_id)
    if _find_in_children(table, field, 0) is not None:
        return True
    try:
        hs = table.horizontalScrollbar
        maximum = int(hs.Maximum)
    except Exception:
        return False
    idx = _column_index(table, field)
    if idx is not None:
        for pos in (idx, idx - 1, idx - 2, idx - 5):
            if 0 <= pos <= maximum:
                session.findById(table_id).horizontalScrollbar.position = pos
                time.sleep(0.3)
                if _find_in_children(session.findById(table_id), field, 0) is not None:
                    return True
    for pos in range(0, maximum + 1):
        session.findById(table_id).horizontalScrollbar.position = pos
        time.sleep(0.1)
        if _find_in_children(session.findById(table_id), field, 0) is not None:
            return True
    return False


def read_migo_item_table(session, table_id, max_rows=200):
    """Read every item row: line (GOITEM-ZEILE) + PO item (GOITEM-EBELP).
    Horizontal scrolling happens ONCE: jump to the EBELP column, read all rows
    (line number column stays fixed on the left), jump back once.
    Stops at the first row whose line number is blank.
    Returns a list of dicts: {row, line, ebelp}."""
    rows = []
    _scroll_vertical(session, table_id, 0)
    ebelp_visible = show_column_once(session, table_id, "GOITEM-EBELP")
    visible = int(session.findById(table_id).VisibleRowCount)
    scroll = 0
    row_idx = 0
    while row_idx < int(max_rows):
        if row_idx - scroll >= visible:
            scroll = row_idx
            _scroll_vertical(session, table_id, scroll)
        g = row_idx - scroll
        table = session.findById(table_id)

        zcell = _find_in_children(table, "GOITEM-ZEILE", g)
        if zcell is None:
            # line column not fixed in this layout -> read it at home position
            _scroll_horizontal_home(session, table_id)
            zcell = _find_in_children(session.findById(table_id), "GOITEM-ZEILE", g)
            if ebelp_visible:
                show_column_once(session, table_id, "GOITEM-EBELP")
        if zcell is None:
            break
        line = _clean(zcell.Text).replace(".", "")
        if not line:
            break

        ecell = _find_in_children(session.findById(table_id), "GOITEM-EBELP", g)
        ebelp = _clean(ecell.Text) if ecell is not None else ""

        rows.append({"row": row_idx, "line": line, "ebelp": ebelp})
        row_idx += 1

    _scroll_vertical(session, table_id, 0)
    _scroll_horizontal_home(session, table_id)
    return rows


def select_migo_item_row(session, table_id, item_no, rows):
    """Select the row whose EBELP == item_no (leading zeros ignored) and put
    the cursor in its EBELP cell. Returns the matched row dict; raises if
    the item is not in the table."""
    target = _norm_item(item_no)
    match = next((r for r in rows if _norm_item(r["ebelp"]) == target), None)
    if match is None:
        raise AssertionError(
            "Item %s (EBELP) not found in MIGO item table -- rows read: %s" % (item_no, rows))

    abs_row = int(match["row"])
    visible = int(session.findById(table_id).VisibleRowCount)
    scroll = 0 if abs_row < visible else abs_row
    _scroll_vertical(session, table_id, scroll)
    g = abs_row - scroll

    # Select the whole row (row selector) -- ignore if table has no row selection
    try:
        session.findById(table_id).getAbsoluteRow(abs_row).selected = True
    except Exception:
        pass

    show_column_once(session, table_id, "GOITEM-EBELP")
    cell = _find_in_children(session.findById(table_id), "GOITEM-EBELP", g)
    if cell is None:
        raise AssertionError("EBELP cell for table row %d could not be located" % abs_row)
    cell.setFocus()
    try:
        cell.caretPosition = 2
    except Exception:
        pass
    time.sleep(0.3)
    return match


# ---------------------------------------------------------------------------
# Item table: press the line button of a given absolute row (scrolls first)
# ---------------------------------------------------------------------------
def press_item_row(session, table_id, abs_row):
    """Scroll the MIGO item table so abs_row is visible and press its line
    (GOITEM-ZEILE) button -- loads that row into the item detail area."""
    abs_row = int(abs_row)
    table = session.findById(table_id)
    visible = int(table.VisibleRowCount)
    try:
        pos = int(table.verticalScrollbar.position)
    except Exception:
        pos = 0
    # Scroll ONLY if the row is not already on screen
    if pos <= abs_row < pos + visible:
        scroll = pos
    else:
        scroll = abs_row
        _scroll_vertical(session, table_id, scroll)
    g = abs_row - scroll
    # Line button is column 0 -- look in the visible cells first; find_cell
    # only scrolls sideways if it is really not rendered.
    cell = _find_in_children(session.findById(table_id), "GOITEM-ZEILE", g)
    if cell is None:
        cell = find_cell(session, table_id, "GOITEM-ZEILE", g)
    if cell is None:
        raise AssertionError("Line button for item-table row %d not found" % abs_row)
    cell.press()
    time.sleep(1.0)
    return g


# ---------------------------------------------------------------------------
# Classification screen: focus the first characteristic value cell (for F4)
# ---------------------------------------------------------------------------
def _walk(elem, depth=0, max_depth=8):
    yield elem
    if depth >= max_depth:
        return
    try:
        n = elem.Children.Count
    except Exception:
        return
    for i in range(n):
        try:
            child = elem.Children.ElementAt(i)
        except Exception:
            continue
        for x in _walk(child, depth + 1, max_depth):
            yield x


def focus_char_value_cell(session, row=0):
    """Puts the cursor in the Value cell of characteristic row `row` on the
    classification screen (field RCTMS-MWERT). Returns True if found."""
    suffix = ",%d]" % int(row)
    usr = session.findById("wnd[0]/usr")
    for e in _walk(usr):
        try:
            if "RCTMS-MWERT" in str(e.Name) and str(e.Id).endswith(suffix):
                e.setFocus()
                return True
        except Exception:
            continue
    return False


# ---------------------------------------------------------------------------
# F4 value-help popup (wnd[1]/usr/tblSAPLCTMSVALUE_S): pick a value by code
# ---------------------------------------------------------------------------
def _norm_code(v):
    s = str(v or "").strip()
    return s.lstrip("0") or s


def select_char_value(session, table_id, value):
    """Finds the row whose Characteristic Value (e.g. 0050) or Description
    equals `value`, scrolling through the popup list, then selects that row's
    radio button (RCTMS-SEL01). Returns the matched text."""
    target = str(value).strip()
    target_n = _norm_code(target)
    table = session.findById(table_id)
    visible = int(table.VisibleRowCount)
    try:
        total = int(table.RowCount)
    except Exception:
        total = 500
    scroll = 0
    _scroll_vertical(session, table_id, 0)

    while scroll < max(total, 1):
        table = session.findById(table_id)
        for g in range(visible):
            suffix = ",%d]" % g
            texts = []
            radio = None
            for i in range(table.Children.Count):
                try:
                    c = table.Children.ElementAt(i)
                    if not str(c.Id).endswith(suffix):
                        continue
                    if "RCTMS-SEL01" in str(c.Name):
                        radio = c
                    else:
                        texts.append(str(c.Text).strip())
                except Exception:
                    continue
            for t in texts:
                if t and (t == target or _norm_code(t) == target_n or t.upper() == target.upper()):
                    if radio is None:
                        raise AssertionError("Value %s found but its radio button is missing" % target)
                    radio.selected = True
                    radio.setFocus()
                    time.sleep(0.3)
                    return t
        scroll += visible
        if scroll >= total:
            break
        _scroll_vertical(session, table_id, scroll)

    raise AssertionError("Characteristic value '%s' not found in value list" % target)


# ---------------------------------------------------------------------------
# Split popup (wnd[1]/usr/tblSAPLMIGOTV_GOSPLIT) -- "Distribute Quantity"
# ---------------------------------------------------------------------------
SPLIT_FIELDS = {
    "qty":      ["GOSPLIT-ERFMG"],
    "location": ["GOSPLIT-LGOBE", "GOSPLIT-LGORT"],
    "batch":    ["GOSPLIT-CHARG"],
}


def _find_any(session, table_id, names, visual_row):
    for n in names:
        c = find_cell(session, table_id, n, visual_row)
        if c is not None:
            return c, n
    return None, None


def _find_any_visible(session, table_id, names, visual_row):
    """Like _find_any but looks ONLY at the cells already on screen -- never
    scrolls the popup sideways."""
    table = session.findById(table_id)
    for n in names:
        c = _find_in_children(table, n, visual_row)
        if c is not None:
            return c, n
    return None, None


# Columns the bot must find. The Distribute Quantity popup only shows
# Qty in UnE / Stock Type / Movmt Type / Location -- there is NO batch column
# (batch is handled later by the classification step), so batch and location
# are filled only when their column is really in the popup and are otherwise
# skipped (and logged as such) instead of failing the run.
SPLIT_REQUIRED = ("qty",)


def fill_split_table(session, table_id, split_rows):
    """Fill the Distribute Quantity popup row by row, using ONLY the columns
    that are visible -- no horizontal scrolling at all.
    split_rows: list of dicts with keys qty / location / batch (any may be
    empty -> that cell is left untouched). qty is mandatory; location / batch
    are skipped (logged) when the popup has no such column. Scrolls the popup
    table VERTICALLY when the row index goes past the visible rows. Returns a
    log list of what was entered (with read-back values)."""
    log = []
    table = session.findById(table_id)
    visible = int(table.VisibleRowCount)
    scroll = 0
    _scroll_vertical(session, table_id, 0)

    for i, row in enumerate(split_rows):
        if i - scroll >= visible:
            scroll = i
            _scroll_vertical(session, table_id, scroll)
        g = i - scroll
        entry = {"row": i + 1}
        for key in ("qty", "location", "batch"):
            value = str(row.get(key, "") or "").strip()
            if not value:
                entry[key] = "(skipped)"
                continue
            cell, name = _find_any_visible(session, table_id, SPLIT_FIELDS[key], g)
            if cell is None:
                if key in SPLIT_REQUIRED:
                    raise AssertionError(
                        "Split row %d: field %s not found in popup table" % (i + 1, SPLIT_FIELDS[key]))
                entry[key] = "(no %s column in popup - skipped)" % key
                continue
            cell.text = value
            try:
                entry[key] = str(cell.Text).strip()
            except Exception:
                entry[key] = value
        log.append(entry)

    _scroll_vertical(session, table_id, 0)
    return log


# ---------------------------------------------------------------------------
# "Tip" popup that SAP can show right after Split Quantity (title like
# "SPA(1)/400 Tip", text "Delete lines ...", checkbox "Skip this in future")
# ---------------------------------------------------------------------------
def dismiss_tip_popup(session, wnd="wnd[1]"):
    """If wnd[1] is a Tip popup: tick 'Skip this in future' (when present) and
    press the green tick (Continue/Enter). Returns True if a tip popup was
    dismissed, False if there is no popup or it is not a tip (a real
    Distribute Quantity popup / error popup is left alone)."""
    win = session.findById(wnd, False)
    if win is None:
        return False
    try:
        title = str(win.Text).strip().lower()
    except Exception:
        title = ""
    # Never touch the real split popup
    if session.findById(wnd + "/usr/tblSAPLMIGOTV_GOSPLIT", False) is not None:
        return False
    checkbox = None
    for e in _walk(win):
        try:
            if str(e.Type) == "GuiCheckBox" and "skip" in str(e.Text).lower():
                checkbox = e
                break
        except Exception:
            continue
    if "tip" not in title and checkbox is None:
        return False
    if checkbox is not None:
        try:
            checkbox.selected = True
        except Exception:
            pass
    time.sleep(0.3)
    session.findById(wnd + "/tbar[0]/btn[0]").press()      # green tick
    time.sleep(1.0)
    return True


# ---------------------------------------------------------------------------
# Popup text (for logging before a popup is cancelled)
# ---------------------------------------------------------------------------
def popup_text(session, wnd="wnd[1]"):
    """All meaningful texts of a popup window: the standard SPOP lines first,
    otherwise every text of 12+ characters (log-style popups), otherwise the
    window title. Returns '' if the popup is not open."""
    win = session.findById(wnd, False)
    if win is None:
        return ""
    lines = []
    for i in range(1, 5):
        e = session.findById("%s/usr/txtSPOP-TEXT_LINE%d" % (wnd, i), False)
        if e is not None and str(e.Text).strip():
            lines.append(str(e.Text).strip())
    if lines:
        return " ".join(lines)
    texts = []
    for e in _walk(win):
        try:
            t = str(e.Text).strip()
        except Exception:
            continue
        if len(t) >= 12 and t not in texts:
            texts.append(t)
    if texts:
        return " | ".join(texts)
    try:
        return str(win.Text).strip()
    except Exception:
        return "(popup without readable text)"
