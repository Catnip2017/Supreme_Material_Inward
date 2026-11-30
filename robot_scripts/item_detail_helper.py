"""Item Detail tab helper for the ME23N PO Fetch bot.

Finds a tab of the item detail strip (tabsITEM_DETAIL) by its name (for example
tabpTABIDT6) wherever it sits on the screen, so the bot no longer depends on the screen
number in the path (0010 / 0015 / 0019 ...), which changes with the PO type and layout.

If the tab is not there, the error text says whether the Item Detail strip itself is
open and which tabs it does contain, so the real cause is visible in the log.
"""


def _walk(elem, depth=0, max_depth=14):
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


def _scan(session):
    """Returns (strip_found, {tab_key: element}) for the item detail strip."""
    root = session.findById("wnd[0]/usr")
    strip_found = False
    tabs = {}
    for e in _walk(root):
        try:
            eid = str(e.Id)
        except Exception:
            continue
        if eid.endswith("/tabsITEM_DETAIL"):
            strip_found = True
        elif "/tabsITEM_DETAIL/" in eid:
            tail = eid.split("/tabsITEM_DETAIL/", 1)[1]
            if "/" not in tail:          # direct child only (the tab itself)
                tabs[tail] = e
    return strip_found, tabs


def list_detail_tabs(session):
    """Names of the tabs currently on the item detail strip (for logging)."""
    strip_found, tabs = _scan(session)
    if not strip_found:
        return "(Item Detail strip is not open)"
    return ", ".join(sorted(tabs)) or "(strip is open but has no tabs)"


def select_detail_tab(session, tab_key):
    """Selects the item detail tab `tab_key` (e.g. 'tabpTABIDT6'). Returns the id of the
    tab that was selected. Raises AssertionError with the reason when it is not there."""
    strip_found, tabs = _scan(session)
    tab = tabs.get(tab_key)
    if tab is None:
        if not strip_found:
            raise AssertionError(
                "%s not found: the Item Detail strip (tabsITEM_DETAIL) is not on the "
                "screen -- Item Detail is probably closed" % tab_key)
        raise AssertionError(
            "%s not found on this PO. Tabs on the Item Detail strip: %s"
            % (tab_key, ", ".join(sorted(tabs)) or "(none)"))
    tab_id = str(tab.Id)
    try:
        tab.select()
        return "selected %s" % tab_id.split("/tabsITEM_DETAIL/")[-1]
    except Exception as first_error:
        # Selecting a tab can rebuild the screen (and change its screen number) while the
        # call is still running; SAP then reports a COM error ("The server threw an
        # exception") although the tab WAS selected. Let the screen settle, then check.
        time.sleep(1.5)
        strip_found2, tabs2 = _scan(session)
        selected = _selected_tab(session)
        if strip_found2 and tab_key in tabs2:
            if selected == tab_key:
                return "selected %s (screen was rebuilt during the call)" % tab_key
            try:
                tabs2[tab_key].select()
                return "selected %s (second attempt)" % tab_key
            except Exception as second_error:
                if _selected_tab(session) == tab_key:
                    return "selected %s (screen was rebuilt during the call)" % tab_key
                raise AssertionError("%s could not be selected: %s | %s"
                                     % (tab_key, first_error, second_error))
        raise AssertionError("%s could not be selected and the tab strip changed: %s"
                             % (tab_key, first_error))


def _selected_tab(session):
    """Name of the tab currently selected on the item detail strip, or None if unknown."""
    try:
        root = session.findById("wnd[0]/usr")
        for e in _walk(root):
            try:
                if str(e.Id).endswith("/tabsITEM_DETAIL"):
                    return str(e.SelectedTab.Name)
            except Exception:
                continue
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Opening Item Overview / Item Detail by their toggle buttons (found by caption,
# not by a fixed screen number) and finding the item grid wherever it is.
# ---------------------------------------------------------------------------
import time


def _toggle_buttons(session):
    """All section toggle buttons of the PO screen (Header / Item Overview / Item Detail)."""
    root = session.findById("wnd[0]/usr")
    found = []
    for e in _walk(root):
        try:
            if str(e.Type) == "GuiButton" and "DYN_4000-BUTTON" in str(e.Id):
                found.append(e)
        except Exception:
            continue
    return found


def _caption(btn):
    parts = []
    for attr in ("Text", "Tooltip"):
        try:
            parts.append(str(getattr(btn, attr)))
        except Exception:
            pass
    return " | ".join(parts)


def _describe_buttons(buttons):
    return "; ".join("%s [%s]" % (str(b.Id).split("/")[-2] + "/" + str(b.Id).split("/")[-1],
                                  _caption(b)) for b in buttons) or "(none)"


def find_item_table_path(session):
    """Path (starting at wnd[0]) of the item grid tblSAPLMEGUITC_1211, wherever it is."""
    root = session.findById("wnd[0]/usr")
    for e in _walk(root):
        try:
            eid = str(e.Id)
        except Exception:
            continue
        if eid.endswith("/tblSAPLMEGUITC_1211"):
            return eid[eid.index("wnd[0]"):]
    raise AssertionError("Item grid (tblSAPLMEGUITC_1211) is not on the screen")


def _grid_present(session):
    try:
        find_item_table_path(session)
        return True
    except AssertionError:
        return False


def ensure_item_detail_open(session, tries=3, wait=1.5):
    """Makes sure the Item Detail section (tabsITEM_DETAIL) is open. Presses its toggle
    button only while the section is closed, and checks the result every time."""
    for attempt in range(int(tries)):
        strip_found, _tabs = _scan(session)
        if strip_found:
            return "open" if attempt == 0 else "opened (attempt %d)" % attempt
        buttons = _toggle_buttons(session)
        target = _pick_toggle(buttons, DETAIL_TOGGLE_SUFFIX, "item detail")
        if target is None:
            raise AssertionError("Item Detail toggle button not found. Toggle buttons on the "
                                 "screen: %s" % _describe_buttons(buttons))
        target.press()
        time.sleep(float(wait))
    strip_found, _tabs = _scan(session)
    if strip_found:
        return "opened"
    raise AssertionError("Item Detail is still closed after %s attempts. Toggle buttons: %s"
                         % (tries, _describe_buttons(_toggle_buttons(session))))


def ensure_item_overview_open(session, tries=3, wait=1.5):
    """Makes sure the Item Overview grid is on the screen (opens it when closed)."""
    for attempt in range(int(tries)):
        if _grid_present(session):
            return "open" if attempt == 0 else "opened (attempt %d)" % attempt
        buttons = _toggle_buttons(session)
        target = _pick_toggle(buttons, OVERVIEW_TOGGLE_SUFFIX, "item overview")
        if target is None:
            raise AssertionError("Item Overview toggle button not found. Toggle buttons on "
                                 "the screen: %s" % _describe_buttons(buttons))
        target.press()
        time.sleep(float(wait))
    if _grid_present(session):
        return "opened"
    raise AssertionError("Item Overview is still closed after %s attempts. Toggle buttons: %s"
                         % (tries, _describe_buttons(_toggle_buttons(session))))


# ---------------------------------------------------------------------------
# Exact toggle buttons (from the GUI recording) and screen-number handling.
#   Item Overview toggle: ...subSUB2:SAPLMEVIEWS:1100/subSUB1:SAPLMEVIEWS:4001/btnDYN_4000-BUTTON
#   Item Detail   toggle: ...subSUB3:SAPLMEVIEWS:1100/subSUB1:SAPLMEVIEWS:4002/btnDYN_4000-BUTTON
# The SAPLMEGUI screen number in front of them (0013 / 0015 / 0016 / 0019 ...) changes
# with the layout, so the buttons are found by the END of their id.
# ---------------------------------------------------------------------------
import re

OVERVIEW_TOGGLE_SUFFIX = "/subSUB2:SAPLMEVIEWS:1100/subSUB1:SAPLMEVIEWS:4001/btnDYN_4000-BUTTON"
DETAIL_TOGGLE_SUFFIX = "/subSUB3:SAPLMEVIEWS:1100/subSUB1:SAPLMEVIEWS:4002/btnDYN_4000-BUTTON"


def _pick_toggle(buttons, suffix, caption_key):
    """The toggle whose id ends with `suffix`; falls back to a caption match."""
    for b in buttons:
        try:
            if str(b.Id).endswith(suffix):
                return b
        except Exception:
            continue
    for b in buttons:
        if caption_key in _caption(b).lower():
            return b
    return None


def ensure_item_sections_open(session, tries=4, wait=2.0):
    """Makes sure BOTH the Item Overview (grid) and the Item Detail (tabs) are open.
    Already open -> nothing is pressed. One open and the other closed -> only the closed
    one is opened. The state is re-checked after every press (the layout, and with it
    the ids, change each time a section opens). Returns a short text for the log."""
    pressed = []
    for _attempt in range(int(tries)):
        overview_open = _grid_present(session)
        detail_open, _tabs = _scan(session)
        if overview_open and detail_open:
            note = "pressed: " + ", ".join(pressed) if pressed else "both were already open"
            return "Item Overview open, Item Detail open (%s)" % note
        if not overview_open:
            name, suffix, caption = "Item Overview", OVERVIEW_TOGGLE_SUFFIX, "item overview"
        else:
            name, suffix, caption = "Item Detail", DETAIL_TOGGLE_SUFFIX, "item detail"
        buttons = _toggle_buttons(session)
        target = _pick_toggle(buttons, suffix, caption)
        if target is None:
            raise AssertionError("%s toggle button not found. Toggle buttons on the screen: %s"
                                 % (name, _describe_buttons(buttons)))
        target.press()
        pressed.append(name)
        time.sleep(float(wait))
    overview_open = _grid_present(session)
    detail_open, _tabs = _scan(session)
    if overview_open and detail_open:
        return "Item Overview open, Item Detail open (pressed: %s)" % ", ".join(pressed)
    raise AssertionError("Could not open both sections after %s attempts: Item Overview %s, "
                         "Item Detail %s (pressed: %s)"
                         % (tries, "open" if overview_open else "CLOSED",
                            "open" if detail_open else "CLOSED", ", ".join(pressed) or "nothing"))


def get_screen_number(session):
    """The current SAPLMEGUI screen number (e.g. '0013') taken from the item grid's path."""
    path = find_item_table_path(session)
    m = re.search(r"subSUB0:SAPLMEGUI:(\d{4})", path)
    if not m:
        raise AssertionError("Screen number not found in %s" % path)
    return m.group(1)


def rebase_path(path, screen):
    """Replaces the screen number in a recorded path: ...subSUB0:SAPLMEGUI:0015/... ->
    ...subSUB0:SAPLMEGUI:<screen>/..."""
    return re.sub(r"subSUB0:SAPLMEGUI:\d{4}", "subSUB0:SAPLMEGUI:%s" % screen, str(path))
