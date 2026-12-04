*** Settings ***
Documentation     MIGO Split Bot -- Action A05 against Material Document (R02)
...
...               Steps:
...                 1. Login (coordinated, same as migo_105.robot)
...                 2. MIGO -> Action A05 first, then Ref Doc R02 (Material Document)
...                 3. Enter Material Document number (txtGODYNPRO-MAT_DOC) + Enter
...                 6. Where tab -> Storage Location (LGOBE)
...                 7. Tick Item OK
...                 8. Read the whole item table (logged), select row where EBELP = item_no from SPLIT_JSON
...                 9. Press Split Quantity
...               10. Split, Adopt and classify -- item by item from SPLIT_JSON
...                   Per row, in the Classification screen: every JSON value is typed
...                   straight into its Value box + Enter (no F4 lists), then back to MIGO
...                   An item with only ONE JSON row is a normal line (no split):
...                   location, batch, Item OK, classification (steps 8-9 skipped)
...               11. Normal lines not in SPLIT_JSON: location + Item OK
...               12. Confirm Item OK on every line to be released
...               13. Remarks (first released line) + Vendor Invoice Amount (header), as in 105
...               14. Stop here if any classification problem was found (nothing posted)
...               15. Check. Post only when CHECK_ONLY=FALSE is set in the .env file
...                   (and never when the portal set SPLIT_FORCE_CHECK_ONLY=TRUE for an admin test run)
...               Before a row is classified the bot compares SAP's quantity (and the batch,
...               when both SAP and the JSON have one) with the JSON row; a difference blocks posting.
...
...               Bill of Lading, Header Text, quantities and line number from 103
...               are never typed.
...
...               SPEED: instead of fixed 1-3 second sleeps the bot waits only while SAP
...               is busy, plus a short settle time (${SAP_SETTLE}). If a screen is not
...               ready in time on your system, raise SAP_SETTLE (for example 0.5s).
...               Lines starting with TIME: show where the run time goes.
Library           SapGuiLibrary    screenshots_on_error=False
Library           Process
Library           OperatingSystem
Library           String
Library           DateTime
Library           Collections
Library           ${CURDIR}/sap_bot_coordination.py
Library           ${CURDIR}/migo_table_helper.py
Library           ${CURDIR}/classification_helper.py

*** Variables ***
# Material document number typed on the MIGO first line (pass it as MATERIAL_DOCUMENT).
${MATERIAL_DOCUMENT}    ${EMPTY}
${STORAGE_LOCATION}     ${EMPTY}
${VENDOR_INVOICE}       ${EMPTY}
${REMARKS}              ${EMPTY}

# --- Item overview table ---
${GOITEM_TABLE}         wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMLIST:SAPLMIGO:0200/tblSAPLMIGOTV_GOITEM
${COL_ZEILE}            0
${COL_EBELP}            39
# --- Split popup (Distribute Quantity) ---
# One entry per split row, entered top to bottom. Any number of rows (3, 7, ...).
# Keys: qty (Qty in UnE), location (storage location), batch.
# "characteristics" = list of {description, value} taken from the database.
#   After the Classification button is pressed the bot reads the characteristic table,
#   and ONLY when a "Characteristic Description" on the screen matches (case-insensitive)
#   it types "value" into that row's Value box and presses Enter. Non-matching
#   descriptions are never typed.
# (OLD style, still supported when "characteristics" is absent:
#   char_value / license_type / exchange_rate -- empty or missing = field not filled.
#   They are typed the same way, on table rows 0 / ROW_LICENSE_TYPE / ROW_EXCHANGE_RATE.)
# item_no = PO item (EBELP) the row belongs to; rows are processed item by item.
# 2+ rows for an item = SPLIT line. Exactly 1 row = NORMAL line (not split): its
# location (empty = STORAGE_LOCATION), batch and classification are applied and
# Item OK is ticked. "qty" on a normal line is never typed: when given, it is only
# compared with SAP's quantity and a difference stops the run.
#
# CHECK ONLY: there is deliberately NO Robot variable for this. The bot posts only when
# the .env file (DOTENV_PATH) contains the line CHECK_ONLY=FALSE. Missing, empty or any
# other value = Check only. Restrict write access to that file to admins.
${SPLIT_JSON}     ${EMPTY}
# True (default) = lines whose item is NOT in the JSON are released as normal lines:
#   STORAGE_LOCATION (when given) + Item OK, batch left as SAP shows it.
# False = those lines are left alone and are NOT released.
${RELEASE_UNLISTED_LINES}    ${TRUE}
${CHAR_CONFIRM_BTN}     wnd[1]/tbar[0]/btn[8]
# Classification screen: characteristic table (Value column = ctxtRCTMS-MWERT[1,<row>])
# Rows: 0 TYPE OF EX-BONDING, 1 LICENSE TYPE, 2 VOYAGE NO, 3 VESSEL NO, 4 BOE Number,
#       5 BOE Quantity, 6 Custom Exchange Rate
${CHAR_TABLE}           wnd[0]/usr/subSUBSCR_BEWERT:SAPLCTMS:5000/tabsTABSTRIP_CHAR/tabpTAB1/ssubTABSTRIP_CHAR_GR:SAPLCTMS:5100/tblSAPLCTMSCHARS_S
${ROW_LICENSE_TYPE}     1
${ROW_EXCHANGE_RATE}    6
# Optional: same JSON base64-encoded (used instead of SPLIT_JSON when set -- safer from a runner)
${SPLIT_JSON_B64}       ${EMPTY}
${SPLIT_TABLE}          wnd[1]/usr/tblSAPLMIGOTV_GOSPLIT
${SPLIT_ADOPT_BTN}      wnd[1]/tbar[0]/btn[5]
${SPLIT_BTN}            wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMLIST:SAPLMIGO:0200/subSUB_BUTTONS:SAPLMIGO:0210/btnOK_SPLIT_QUANTITY

${PATH_TREE_CLOSE_BTN}    wnd[0]/shellcont/shell/shellcont[1]/shell[0]
${session}              ${NONE}
${ITEM_ROWS}            ${NONE}
# Messages shown after pressing the Classification button (filled while the bot runs)
${CLASS_MESSAGES}       ${NONE}
# Classification problems. Any entry here means the document is NOT posted.
${CLASS_BLOCKERS}       ${NONE}
${SPLIT_START_ROW}      ${0}
# Pause after each SAP action, before checking that SAP is no longer busy
${SAP_SETTLE}           0.2s
${RUN_STARTED}          ${0}

*** Test Cases ***
Execute MIGO Split
    [Setup]    Initialize SAP And Login
    ${result}=    Fill MIGO Split
    Log To Console    RESULT:MIGO_SPLIT_STATUS:${result}
    Sleep    1s
    [Teardown]    Finish Run

*** Keywords ***
Finish Run
    [Documentation]    Test teardown. When the run failed, prints ONE JSON line the portal can read
    ...    (RESULT:MIGO_SPLIT_FAILURE), then always closes SAP.
    Run Keyword And Ignore Error    Emit Failure Result
    Close SAP Session


Emit Failure Result
    IF    $TEST_STATUS == 'FAIL'
        ${payload}=    Evaluate
        ...    __import__('json').dumps({'message': $TEST_MESSAGE, 'blockers': $CLASS_BLOCKERS, 'classification_messages': $CLASS_MESSAGES}, ensure_ascii=False, default=str)
        Log To Console    RESULT:MIGO_SPLIT_FAILURE:${payload}
    END


Initialize SAP And Login
    ${started}=    Evaluate    __import__('time').time()
    Set Suite Variable    ${RUN_STARTED}    ${started}
    Evaluate    __import__('dotenv').load_dotenv(__import__('os').getenv('DOTENV_PATH', '.env'), override=True)
    ${CLIENT}=      Evaluate    __import__('os').getenv('SAP_CLIENT')
    ${CONN_NAME}=   Evaluate    __import__('os').getenv('SAP_CONNECTION_NAME')
    ${LOGON_PATH}=  Evaluate    __import__('os').getenv('SAP_LOGON_PATH')

    ${USER_OVERRIDE}=    Evaluate    __import__('os').getenv('SAP_USER_OVERRIDE', '')
    ${PASS_OVERRIDE}=    Evaluate    __import__('os').getenv('SAP_PASS_OVERRIDE', '')
    IF    $USER_OVERRIDE != '' and $PASS_OVERRIDE != ''
        ${USERNAME}=    Set Variable    ${USER_OVERRIDE}
        ${PASSWORD}=    Set Variable    ${PASS_OVERRIDE}
        Log To Console    SAP LOGIN: using per-user credential for ${USERNAME}
    ELSE
        ${USERNAME}=    Evaluate    __import__('os').getenv('SAP_USERNAME')
        ${PASSWORD}=    Evaluate    __import__('os').getenv('SAP_PASSWORD')
        Log To Console    SAP LOGIN: using shared .env credential (${USERNAME})
    END

    ${session}=    Coordinated SAP Login    ${LOGON_PATH}    ${CONN_NAME}    ${CLIENT}    ${USERNAME}    ${PASSWORD}    ${TRUE}
    Set Suite Variable    ${session}
    Log Elapsed    login done
    Handle Multi Logon Popup
    Log Elapsed    login popups handled


Handle Multi Logon Popup
    [Documentation]    SAP's "License Information for Multiple Logon" popup (trailing
    ...    check after login; the shared login already handles it first).
    ...    PRODUCTION shows only TWO options on this popup, so the bots always pick
    ...    OPT1 ("continue with this logon" -- it ends any other logon of the same SAP
    ...    user, exactly as the shared login in sap_bot_coordination.py does). The
    ...    QUALITY system shows THREE options, where the choice would be OPT2 -- the
    ...    bots are configured for PRODUCTION, so OPT1 is correct and OPT2 is not used.
    ...    Then presses Enter. Only acts when radMULTI_LOGON_OPT1 exists; any other
    ...    trailing popup is dismissed afterwards.
    Sleep    0.5s
    ${multi}=    Run Keyword And Return Status    Element Should Be Present    wnd[1]/usr/radMULTI_LOGON_OPT1
    IF    ${multi}
        Log To Console    Multiple-logon popup found -- choosing OPT1 (production layout: 2 options)
        Evaluate    setattr($session.findById('wnd[1]/usr/radMULTI_LOGON_OPT1'), 'selected', True)
        Evaluate    $session.findById('wnd[1]/tbar[0]/btn[0]').press()
        Sleep    0.5s
    ELSE
        Log To Console    No multiple-logon popup
    END
    Dismiss Any Popup


Fill MIGO Split
    ${matdoc}=  Clean Value    ${MATERIAL_DOCUMENT}
    ${class_msgs}=    Create List
    Set Suite Variable    ${CLASS_MESSAGES}    ${class_msgs}
    ${blockers}=    Create List
    Set Suite Variable    ${CLASS_BLOCKERS}    ${blockers}
    ${sloc}=    Clean Value    ${STORAGE_LOCATION}
    ${invoice}=    Clean Value    ${VENDOR_INVOICE}
    # Remarks are free text: trimmed only, commas are kept
    ${remarks}=    Evaluate    str($REMARKS).strip()
    Log To Console    INPUT -- MaterialDoc=${matdoc} SLoc=${sloc} VendorInvoice=${invoice} Remarks=${remarks}
    ${check_only}=    Read Check Only Switch
    Log To Console    MODE: CHECK_ONLY=${check_only}

    # --- Step 1: MIGO ---
    Evaluate    $session.findById('wnd[0]').maximize()
    Log Elapsed    entering tcode MIGO
    Run Transaction    MIGO
    Wait SAP Ready    1s
    Log Elapsed    MIGO screen is up
    Dismiss Any Popup
    Dismiss Overview Tree Sidebar
    Log Elapsed    popups and overview tree dismissed
    Ensure Header And Detail Open
    Log Elapsed    header and detail opened

    # --- Step 2: Action A05 first, then Ref Doc R02 (Material Document) ---
    ${firstline}=    Get Firstline Path
    Evaluate    $session.findById('${firstline}/cmbGODYNPRO-ACTION').setFocus()
    Evaluate    setattr($session.findById('${firstline}/cmbGODYNPRO-ACTION'), 'key', 'A05')
    Wait SAP Ready
    ${firstline}=    Get Firstline Path
    Evaluate    $session.findById('${firstline}/cmbGODYNPRO-REFDOC').setFocus()
    Evaluate    setattr($session.findById('${firstline}/cmbGODYNPRO-REFDOC'), 'key', 'R02')
    Wait SAP Ready
    Log To Console    Action=A05, RefDoc=R02 (Material Document)
    Log Elapsed    action A05 and ref doc R02 set

    # --- Step 3: Material Document number ---
    ${firstline}=    Get Firstline Path
    Should Not Be Empty    ${matdoc}    msg=No material document number given (pass MATERIAL_DOCUMENT)
    ${matdoc_path}=    Set Variable    ${firstline}/subSUB_FIRSTLINE_REFDOC:SAPLMIGO:2010/txtGODYNPRO-MAT_DOC
    Safe Input Text    ${matdoc_path}    ${matdoc}
    Evaluate    $session.findById('${matdoc_path}').setFocus()
    Send VKey    0
    Wait SAP Ready    1s
    Dismiss Any Popup
    Log To Console    Material document ${matdoc} entered
    Log Elapsed    material document number entered
    Ensure Header And Detail Open

    # --- Step 6+: every line of the document is handled in this one run ---
    # JSON rows are grouped by "item_no" in the order they first appear:
    #   2 or more rows for an item  -> SPLIT line (split + classify)
    #   exactly 1 row for an item   -> NORMAL line (location, batch, Item OK + classify)
    # Table lines whose item is not in the JSON are NORMAL lines too
    # (see ${RELEASE_UNLISTED_LINES}).
    ${all_rows}=    Parse Split JSON
    ${no_item}=    Evaluate    [i + 1 for i, r in enumerate($all_rows) if not str(r.get('item_no') or '').strip().lstrip('0')]
    IF    $no_item
        # Skipping such a row would let its line be released as an unlisted normal line.
        Fail    JSON row(s) ${no_item} have no "item_no" -- nothing posted
    END
    ${groups}=    Evaluate    (lambda rows: (lambda order: [(k, [r for r in rows if str(r['item_no']).strip().lstrip('0') == k]) for k in order])(list(dict.fromkeys(str(r['item_no']).strip().lstrip('0') for r in rows))))($all_rows)
    ${n_items}=    Get Length    ${groups}
    Log To Console    SPLIT_JSON contains ${n_items} item(s): ${groups}

    Log Elapsed    material document loaded

    # Pre-flight: compare the JSON with the table BEFORE any line is changed
    ${unlisted_before}=    Check Document Lines    ${groups}

    @{done}=    Create List
    FOR    ${g}    IN    @{groups}
        ${this_item}=    Set Variable    ${g}[0]
        ${this_rows}=    Set Variable    ${g}[1]
        ${cnt}=    Get Length    ${this_rows}
        IF    ${cnt} == 1
            Process Normal Item    ${this_item}    ${this_rows}    ${sloc}
            Append To List    ${done}    ${this_item}:NORMAL
        ELSE
            ${status}=    Process One Item    ${this_item}    ${this_rows}    ${sloc}
            IF    $status == 'SKIPPED'
                Fail    Item ${this_item} disappeared from the item table during the run -- nothing posted. Done so far: ${done}
            END
            Append To List    ${done}    ${this_item}:${cnt}
        END
    END

    # Lines that are not in the JSON at all
    ${unlisted_done}=    Process Unlisted Lines    ${groups}    ${unlisted_before}    ${sloc}
    Append To List    ${done}    @{unlisted_done}

    ${summary}=    Evaluate    ",".join($done)
    Log To Console    Items processed: ${summary}
    Log Elapsed    all items processed

    # Same two optional fields the normal 105 fills
    Fill Remarks    ${groups}    ${remarks}
    Fill Vendor Invoice Amount    ${invoice}

    # Every line to be released must have Item OK ticked (after the last field edit)
    Ensure All Lines Item OK    ${groups}
    Log Elapsed    Item OK confirmed

    # --- All messages SAP showed after the Classification button, as JSON ---
    Emit Classification Messages

    # --- Post gate: any classification problem means nothing is posted ---
    ${n_block}=    Get Length    ${CLASS_BLOCKERS}
    IF    ${n_block} > 0
        ${why}=    Evaluate    ' || '.join($CLASS_BLOCKERS)
        Log To Console    RESULT:MATERIAL_DOC_NUMBER:NOT_POSTED_CLASSIFICATION
        Fail    ${n_block} classification problem(s) -- NOT posted: ${why}
    END

    # --- Final step: Check, then Post only when allowed by the .env file ---
    ${doc}=    Check And Post
    Log Elapsed    Check / Post finished
    RETURN    ${doc}


Emit Classification Messages
    ${n_msgs}=    Get Length    ${CLASS_MESSAGES}
    ${msgs_json}=    Evaluate    __import__('json').dumps($CLASS_MESSAGES, ensure_ascii=False)
    Log To Console    RESULT:MIGO_CLASSIFICATION_MESSAGES:${msgs_json}
    Log    Classification messages (${n_msgs}): ${msgs_json}    level=WARN


Add Classification Blocker
    [Arguments]    ${text}
    Append To List    ${CLASS_BLOCKERS}    ${text}
    Log To Console    POSTING BLOCKED: ${text}
    Log    POSTING BLOCKED: ${text}    level=WARN


Read Check Only Switch
    [Documentation]    True unless the .env FILE says CHECK_ONLY=FALSE. Robot variables and
    ...    process environment variables can NEVER turn Check only off, so a normal run
    ...    cannot post by accident.
    ...    The one extra input only turns Check only ON: the portal sets the environment
    ...    variable SPLIT_FORCE_CHECK_ONLY=TRUE for a SuperAdmin's test run, and then
    ...    nothing is posted even when the .env file allows posting.
    ${value}=    Evaluate
    ...    str(__import__('dotenv').dotenv_values(__import__('os').getenv('DOTENV_PATH', '.env')).get('CHECK_ONLY') or '').strip().upper()
    ${forced}=    Evaluate    str(__import__('os').getenv('SPLIT_FORCE_CHECK_ONLY', '')).strip().upper() == 'TRUE'
    ${check_only}=    Evaluate    $value != 'FALSE' or $forced
    RETURN    ${check_only}


Fill Remarks
    [Documentation]    As the normal 105: item text (SGTXT) on the Where tab of line 1. With
    ...    RELEASE_UNLISTED_LINES=False it goes on the first line that is released.
    ...    Runs after all splits, so "line 1" is the final first line.
    [Arguments]    ${groups}    ${remarks}
    IF    $remarks == ''    RETURN
    Read MIGO Item Table
    ${listed}=    Evaluate    [g[0] for g in $groups]
    ${all}=    Evaluate    bool(${RELEASE_UNLISTED_LINES})
    ${row}=    Evaluate    (lambda rows, keys, every: next(r['row'] for r in rows if every or str(r['ebelp']).strip().lstrip('0') in keys))($ITEM_ROWS, $listed, $all)
    Click Item Row    ${row}
    Dismiss Any Popup
    ${where_tab}=    Set Variable
    ...    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMDETAIL:SAPLMIGO:0301/subSUB_DETAIL:SAPLMIGO:0300/tabsTS_GOITEM/tabpOK_GOITEM_DESTINAT.
    Evaluate    $session.findById('${where_tab}').select()
    Wait SAP Ready
    ${sgtxt}=    Set Variable    ${where_tab}/ssubSUB_TS_GOITEM_DESTINATION:SAPLMIGO:0325/txtGOITEM-SGTXT
    Safe Input Text    ${sgtxt}    ${remarks}
    Send VKey    0
    Wait SAP Ready
    Dismiss Any Popup
    Fail On SAP Error    table row ${row}    remarks
    ${chk}=    Read Field Text    ${sgtxt}
    IF    $chk != $remarks
        Fail    Remarks wanted "${remarks}" but SAP shows "${chk}" -- NOT posted
    END
    Log To Console    Remarks set on table row ${row}: "${chk}"


Fill Vendor Invoice Amount
    [Documentation]    As the normal 105: header tab OK_GOHEAD_EXT_1, field ZIBS_AUTO_MIRO-DMBTR.
    [Arguments]    ${invoice}
    IF    $invoice == ''    RETURN
    ${hdr_ext}=    Set Variable
    ...    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_HEADER:SAPLMIGO:0101/subSUB_HEADER:SAPLMIGO:0100/tabsTS_GOHEAD/tabpOK_GOHEAD_EXT_1
    Evaluate    $session.findById('${hdr_ext}').select()
    Wait SAP Ready
    ${field}=    Set Variable    ${hdr_ext}/ssubSUB_TS_GOHEAD_EXT_1:SAPLZIBS_MIRO_MIGO:0901/txtZIBS_AUTO_MIRO-DMBTR
    Safe Input Text    ${field}    ${invoice}
    Send VKey    0
    Wait SAP Ready
    Dismiss Any Popup
    Fail On SAP Error    header    vendor invoice amount ${invoice}
    ${chk}=    Read Field Text    ${field}
    ${same}=    Amounts Equal    ${chk}    ${invoice}
    IF    not ${same}
        Fail    Vendor invoice amount wanted "${invoice}" but SAP shows "${chk}" -- NOT posted
    END
    Log To Console    Vendor invoice amount set: "${chk}"


Check And Post
    [Documentation]    1. Check (btn[7]); any popup -> message logged, popup CANCELLED.
    ...    With check only (the default) the run ends here: Post is never pressed.
    ...    2. Post (btn[23]); any popup -> message logged, popup CANCELLED,
    ...       then Post clicked a 2nd time. No popup -> already posted, no 2nd click.
    ...    3. Material document number read from the status bar.
    Log To Console    Clicking Check (btn[7])...
    Evaluate    $session.findById('wnd[0]/tbar[1]/btn[7]').press()
    Wait SAP Ready    1s
    ${check_msg}=    Capture And Cancel Popup
    ${check_sbar}=    Read Field Text    wnd[0]/sbar
    Log To Console    CHECK -- popup: "${check_msg}" | status bar: "${check_sbar}"
    ${check_json}=    Evaluate    __import__('json').dumps({'popup': $check_msg, 'status_bar': $check_sbar}, ensure_ascii=False)
    Log To Console    RESULT:MIGO_CHECK_MESSAGE:${check_json}

    # Read here, right before Post, so nothing earlier in the run can change it
    ${check_only}=    Read Check Only Switch
    IF    ${check_only}
        Log To Console    CHECK_ONLY is on -- Post NOT pressed
        Log To Console    RESULT:MATERIAL_DOC_NUMBER:CHECK_ONLY_NOT_POSTED
        RETURN    CHECK_ONLY_NOT_POSTED
    END

    Log To Console    Clicking Post (1st time)...
    Evaluate    $session.findById('wnd[0]/tbar[1]/btn[23]').press()
    Sleep    3s
    ${post_msg_1}=    Capture And Cancel Popup    ${FALSE}
    Log To Console    POST 1 -- popup: "${post_msg_1}"

    ${post_msg_2}=    Set Variable    ${EMPTY}
    IF    $post_msg_1 != ''
        Log To Console    Popup after 1st Post -- cancelled, clicking Post (2nd time)...
        Evaluate    $session.findById('wnd[0]/tbar[1]/btn[23]').press()
        Sleep    3s
        ${post_msg_2}=    Capture And Cancel Popup    ${FALSE}
        Log To Console    POST 2 -- popup: "${post_msg_2}"
    ELSE
        Log To Console    No popup after 1st Post -- 2nd Post not needed.
    END

    ${status_msg}=    Read Status Bar With Retry    \\d{8,}
    Log To Console    RESULT:MIGO_SPLIT_STATUS_MSG:${status_msg}
    @{matches}=    Get Regexp Matches    ${status_msg}    \\d{8,12}
    IF    len($matches) == 0
        ${last_popup}=    Set Variable If    $post_msg_2 != ''    ${post_msg_2}    ${post_msg_1}
        Log    Post did not return a document number. Status: "${status_msg}" | last popup: "${last_popup}"    level=WARN
        Log To Console    RESULT:MATERIAL_DOC_NUMBER:MANUAL_CHECK_REQUIRED
        RETURN    MANUAL_CHECK_REQUIRED
    END
    Log To Console    RESULT:MATERIAL_DOC_NUMBER:${matches}[0]
    RETURN    ${matches}[0]


Capture And Cancel Popup
    [Documentation]    If a popup (wnd[1]) is open: read its message
    ...    (txtSPOP-TEXT_LINE1..4, else all texts in the popup), log it, then
    ...    CANCEL it (Cancel button btn[12], else close the window). Returns
    ...    the message, or EMPTY when there was no popup.
    ...    strict=False is used for the popups after Post (see Wait SAP Ready).
    [Arguments]    ${strict}=${TRUE}
    ${present}=    Run Keyword And Return Status    Element Should Be Present    wnd[1]
    IF    not ${present}
        RETURN    ${EMPTY}
    END
    ${msg}=    migo_table_helper.Popup Text    ${session}
    Log To Console    Popup message: "${msg}" -- cancelling
    Log    Popup message: ${msg}    level=WARN
    ${cancelled}=    Run Keyword And Return Status
    ...    Evaluate    $session.findById('wnd[1]/tbar[0]/btn[12]').press()
    IF    not ${cancelled}
        Run Keyword And Ignore Error    Evaluate    $session.findById('wnd[1]').close()
    END
    Wait SAP Ready    ${SAP_SETTLE}    ${strict}
    RETURN    ${msg}


Read Status Bar With Retry
    [Arguments]    ${pattern}
    ${msg}=    Set Variable    ${EMPTY}
    FOR    ${attempt}    IN RANGE    5
        ${msg}=    Read Field Text    wnd[0]/sbar
        ${ok}=    Run Keyword And Return Status    Should Match Regexp    ${msg}    ${pattern}
        IF    ${ok}    RETURN    ${msg}
        Sleep    1s
    END
    RETURN    ${msg}


Process One Item
    [Documentation]    Full flow for ONE PO item: read table -> find row by
    ...    EBELP -> open that row -> Storage Location + Item OK -> select row ->
    ...    Split -> fill this item's rows -> Adopt -> classify this item's rows.
    ...    The table is re-read for every item because earlier splits add rows
    ...    and shift the positions of later items.
    [Arguments]    ${item_no}    ${split_rows}    ${sloc}
    ${n}=    Get Length    ${split_rows}
    Log To Console    ======== ITEM ${item_no}: ${n} split row(s) ========
    ${det_base}=    Set Variable
    ...    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMDETAIL:SAPLMIGO:0301/subSUB_DETAIL:SAPLMIGO:0300

    # 1. Read table, locate this item's row
    ${rows_json}=    Read MIGO Item Table
    ${exists}=    Evaluate    (lambda rows, it: any(str(r['ebelp']).strip().lstrip('0') == str(it).strip().lstrip('0') for r in rows))($ITEM_ROWS, $item_no)
    IF    not ${exists}
        ${msg}=    Set Variable    Item ${item_no}: no row with EBELP ${item_no} in the MIGO item table -- ${n} JSON row(s) for this item SKIPPED (rows in table: ${ITEM_ROWS})
        Log To Console    ⚠ ${msg}
        Log    ${msg}    level=WARN
        Log To Console    RESULT:MIGO_ITEM_SKIPPED:${item_no}
        RETURN    SKIPPED
    END
    Select Row By EBELP    ${item_no}
    ${item_row}=    Set Variable    ${SPLIT_START_ROW}

    # 2. Load the row into item detail, then Storage Location + Item OK
    Click Item Row    ${item_row}
    Dismiss Any Popup
    ${where_tab}=    Set Variable    ${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_DESTINAT.
    Evaluate    $session.findById('${where_tab}').select()
    Wait SAP Ready
    ${lgobe}=    Set Variable    ${where_tab}/ssubSUB_TS_GOITEM_DESTINATION:SAPLMIGO:0325/ctxtGOITEM-LGOBE
    # An empty STORAGE_LOCATION is not typed -- it would blank the value from 103
    IF    $sloc != ''
        Safe Input Text    ${lgobe}    ${sloc}
        Evaluate    $session.findById('${lgobe}').setFocus()
        Send VKey    0
        Wait SAP Ready
        Dismiss Any Popup
    END
    ${sloc_chk}=    Read Field Text    ${lgobe}
    Log To Console    Item ${item_no}: Storage Location READBACK "${sloc_chk}"
    ${item_ok}=    Set Variable    ${det_base}/subSUB_DETAIL_TAKE:SAPLMIGO:0304/chkGODYNPRO-DETAIL_TAKE
    Evaluate    setattr($session.findById('${item_ok}'), 'selected', True)
    Evaluate    $session.findById('${item_ok}').setFocus()
    Wait SAP Ready
    Log To Console    Item ${item_no}: Item OK ticked

    # 3. Select the EBELP row again (cursor in its EBELP cell) and Split
    Select Row By EBELP    ${item_no}
    Evaluate    $session.findById('${SPLIT_BTN}').press()
    Wait SAP Ready    0.5s
    Log To Console    Item ${item_no}: Split Quantity pressed

    # 4. Distribute Quantity popup -- this item's rows only
    Wait For Element    ${SPLIT_TABLE}    20
    ${fill_log}=    migo_table_helper.Fill Split Table    ${session}    ${SPLIT_TABLE}    ${split_rows}
    FOR    ${e}    IN    @{fill_log}
        Log To Console    ITEM ${item_no} SPLIT ROW ${e}[row]: qty=${e}[qty] location=${e}[location] batch=${e}[batch]
        Log    ITEM ${item_no} SPLIT ROW ${e}[row]: qty=${e}[qty] location=${e}[location] batch=${e}[batch]
    END
    ${fill_json}=    Evaluate    __import__('json').dumps($fill_log)
    Log To Console    RESULT:MIGO_SPLIT_ROWS:${item_no}:${fill_json}

    # 5. Adopt
    Evaluate    $session.findById('${SPLIT_ADOPT_BTN}').press()
    Wait SAP Ready    0.5s
    ${still_open}=    Run Keyword And Return Status    Element Should Be Present    ${SPLIT_TABLE}
    IF    ${still_open}
        ${msg}=    Read Field Text    wnd[1]/sbar
        ${msg0}=    Read Field Text    wnd[0]/sbar
        Fail    Item ${item_no}: split popup did not close after Adopt -- SAP message: "${msg}" / "${msg0}"
    END
    Log To Console    Item ${item_no}: Adopt pressed -- split popup closed

    # 6. Classification for this item's split rows (start at the item's row)
    Set Suite Variable    ${SPLIT_START_ROW}    ${item_row}
    Classify All Split Rows    ${item_no}    ${split_rows}
    Log To Console    ======== ITEM ${item_no} DONE ========
    RETURN    DONE


Check Document Lines
    [Documentation]    Pre-flight, run before any line is changed. Reads the item table
    ...    and stops the run (nothing posted) when:
    ...    - the table is empty,
    ...    - a JSON item is not in the table,
    ...    - a JSON item already sits on more than one table line (only the first
    ...    one would be processed and the others would never be released).
    ...    Returns the table lines whose item is not in the JSON.
    [Arguments]    ${groups}
    Read MIGO Item Table
    ${n_lines}=    Get Length    ${ITEM_ROWS}
    IF    ${n_lines} == 0
        Fail    No item lines found in the MIGO item table -- nothing posted
    END
    ${ebelps}=    Evaluate    [str(r['ebelp']).strip().lstrip('0') for r in $ITEM_ROWS]
    ${listed}=    Evaluate    [g[0] for g in $groups]
    ${missing}=    Evaluate    (lambda keys, found: [k for k in keys if k not in found])($listed, $ebelps)
    IF    $missing
        Fail    JSON item(s) ${missing} not found in the MIGO item table -- nothing posted. Table: ${ITEM_ROWS}
    END
    ${multi}=    Evaluate    (lambda keys, found: [k for k in keys if found.count(k) > 1])($listed, $ebelps)
    IF    $multi
        Fail    Item(s) ${multi} are on more than one table line before processing -- not supported, nothing posted. Table: ${ITEM_ROWS}
    END
    ${unlisted}=    Find Unlisted Lines    ${groups}
    ${n_unlisted}=    Get Length    ${unlisted}
    Log To Console    Document lines: ${n_lines} | not in SPLIT_JSON: ${n_unlisted}
    RETURN    ${unlisted}


Find Unlisted Lines
    [Documentation]    Lines of the last table read (${ITEM_ROWS}) whose item is not in the JSON.
    [Arguments]    ${groups}
    ${listed}=    Evaluate    [g[0] for g in $groups]
    ${unlisted}=    Evaluate    (lambda rows, keys: [r for r in rows if str(r['ebelp']).strip().lstrip('0') not in keys])($ITEM_ROWS, $listed)
    RETURN    ${unlisted}


Process Normal Item
    [Documentation]    NORMAL line with data in the JSON (exactly one row for the item):
    ...    no split. Storage Location (row "location", else STORAGE_LOCATION), batch,
    ...    Item OK, then classification. A row "qty" is only compared, never typed.
    [Arguments]    ${item_no}    ${json_rows}    ${sloc}
    Log To Console    ======== ITEM ${item_no}: normal line (no split) ========
    ${jrow}=    Set Variable    ${json_rows}[0]
    ${location}=    Evaluate    str($jrow.get('location') or '').strip() or $sloc
    ${batch}=    Evaluate    str($jrow.get('batch') or '').strip()
    ${qty}=    Evaluate    str($jrow.get('qty') or '').strip().replace(',', '')

    # Re-read: earlier splits add rows and shift the position of this line
    Read MIGO Item Table
    Select Row By EBELP    ${item_no}
    ${item_row}=    Set Variable    ${SPLIT_START_ROW}
    Release Line    ${item_no}    ${item_row}    ${location}    ${batch}    ${qty}

    # Same classification step as a split row (skipped when the row has no classification data)
    Classify All Split Rows    ${item_no}    ${json_rows}
    Log To Console    ======== ITEM ${item_no} DONE ========


Process Unlisted Lines
    [Documentation]    NORMAL lines that are not in the JSON. They get STORAGE_LOCATION
    ...    (when given) and Item OK. The JSON holds no batch for them, so the batch
    ...    SAP already shows is left as it is. To give such a line its own batch,
    ...    location or classification, add ONE row for its item to SPLIT_JSON.
    ...    Returns "item:NORMAL_UNLISTED" / "item:NOT_RELEASED" summary entries.
    [Arguments]    ${groups}    ${unlisted_before}    ${sloc}
    Read MIGO Item Table
    ${unlisted}=    Find Unlisted Lines    ${groups}
    # After the splits the same unlisted items must still be there. A difference means
    # a split row lost its item number, and it must not be treated as a normal line.
    ${same}=    Evaluate    sorted(str(r['ebelp']) for r in $unlisted) == sorted(str(r['ebelp']) for r in $unlisted_before)
    IF    not ${same}
        Fail    Lines outside SPLIT_JSON changed during the run -- nothing posted. Before: ${unlisted_before} | after: ${unlisted}
    END
    @{done}=    Create List
    FOR    ${r}    IN    @{unlisted}
        ${label}=    Evaluate    str($r['ebelp']).strip().lstrip('0') or 'line ' + str($r['line'])
        IF    ${RELEASE_UNLISTED_LINES}
            Log To Console    ======== ITEM ${label}: normal line, not in SPLIT_JSON ========
            Release Line    ${label}    ${r}[row]    ${sloc}    ${EMPTY}    ${EMPTY}
            Append To List    ${done}    ${label}:NORMAL_UNLISTED
        ELSE
            ${msg}=    Set Variable    Item ${label}: not in SPLIT_JSON and RELEASE_UNLISTED_LINES is False -- line NOT released
            Log To Console    ⚠ ${msg}
            Log    ${msg}    level=WARN
            Append To List    ${done}    ${label}:NOT_RELEASED
        END
    END
    RETURN    ${done}


Release Line
    [Documentation]    Opens table row ${abs_row} in item detail, compares the quantity,
    ...    sets Storage Location and batch (an empty value is not typed), then ticks
    ...    Item OK. Item OK is last, after every field has been written. Stops the
    ...    run when SAP reports an error or a wanted value does not stick.
    [Arguments]    ${label}    ${abs_row}    ${location}    ${batch}    ${qty}
    ${det_base}=    Set Variable
    ...    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMDETAIL:SAPLMIGO:0301/subSUB_DETAIL:SAPLMIGO:0300
    Click Item Row    ${abs_row}
    Dismiss Any Popup

    # 1. Quantity: read only. The quantity from 103 is never overwritten.
    IF    $qty != ''
        Evaluate    $session.findById('${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_QUANTITIES').select()
        Wait SAP Ready
        ${qty_chk}=    Read Field Text
        ...    ${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_QUANTITIES/ssubSUB_TS_GOITEM_QUANTITIES:SAPLMIGO:0315/txtGOITEM-ERFMG
        ${qty_same}=    Amounts Equal    ${qty_chk}    ${qty}
        IF    not ${qty_same}
            Fail    Item ${label}: the JSON quantity "${qty}" differs from SAP's "${qty_chk}" -- nothing posted
        END
    END

    # 2. Storage Location (SAP may show the description instead of the code)
    ${where_tab}=    Set Variable    ${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_DESTINAT.
    Evaluate    $session.findById('${where_tab}').select()
    Wait SAP Ready
    ${lgobe}=    Set Variable    ${where_tab}/ssubSUB_TS_GOITEM_DESTINATION:SAPLMIGO:0325/ctxtGOITEM-LGOBE
    IF    $location != ''
        Safe Input Text    ${lgobe}    ${location}
        Evaluate    $session.findById('${lgobe}').setFocus()
        Send VKey    0
        Wait SAP Ready
        Dismiss Any Popup
        Fail On SAP Error    ${label}    storage location ${location}
    END
    ${sloc_chk}=    Read Field Text    ${lgobe}
    Log To Console    Item ${label}: Storage Location READBACK "${sloc_chk}"
    IF    $location != '' and $sloc_chk == ''
        Fail    Item ${label}: storage location "${location}" did not stick -- nothing posted
    END
    IF    $sloc_chk == ''
        Log    Item ${label}: no storage location given and the field is empty    level=WARN
    END

    # 3. Batch
    ${batch_tab}=    Set Variable    ${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_BATCH
    ${charg}=    Set Variable    ${batch_tab}/ssubSUB_TS_GOITEM_BATCH:SAPLMIGO:0335/ctxtGOITEM-CHARG
    IF    $batch != ''
        Evaluate    $session.findById('${batch_tab}').select()
        Wait SAP Ready
        ${cur}=    Read Field Text    ${charg}
        # Already correct (the field can be display-only then) -> not typed again
        IF    $cur.upper() != $batch.upper()
            Safe Input Text    ${charg}    ${batch}
            Evaluate    $session.findById('${charg}').setFocus()
            Send VKey    0
            Wait SAP Ready
            Dismiss Any Popup
            Fail On SAP Error    ${label}    batch ${batch}
        END
        ${batch_chk}=    Read Field Text    ${charg}
        Log To Console    Item ${label}: Batch READBACK "${batch_chk}"
        IF    $batch_chk.upper().lstrip('0') != $batch.upper().lstrip('0')
            Fail    Item ${label}: batch wanted "${batch}" but SAP shows "${batch_chk}" -- nothing posted
        END
    ELSE
        # Read only, for the log: not every material has a Batch tab
        ${tab}=    Run Keyword And Ignore Error    Evaluate    $session.findById('${batch_tab}').select()
        IF    '${tab}[0]' == 'PASS'
            Wait SAP Ready
            ${batch_chk}=    Read Field Text    ${charg}
            Log To Console    Item ${label}: no batch given -- SAP batch field shows "${batch_chk}"
        END
    END

    # 4. Item OK
    ${item_ok}=    Set Variable    ${det_base}/subSUB_DETAIL_TAKE:SAPLMIGO:0304/chkGODYNPRO-DETAIL_TAKE
    Evaluate    setattr($session.findById('${item_ok}'), 'selected', True)
    Evaluate    $session.findById('${item_ok}').setFocus()
    Wait SAP Ready
    Log To Console    Item ${label}: Item OK ticked
    ${released}=    Evaluate
    ...    __import__('json').dumps({'item_no': $label, 'location': $sloc_chk, 'batch_wanted': $batch, 'qty_wanted': $qty})
    Log To Console    RESULT:MIGO_NORMAL_LINE:${released}


Fail On SAP Error
    [Documentation]    Stops the run when the status bar shows an error (E) or abort (A).
    [Arguments]    ${label}    ${step}
    ${res}=    Run Keyword And Ignore Error    Evaluate    str($session.findById('wnd[0]/sbar').MessageType).strip().upper()
    IF    '${res}[0]' == 'PASS' and '${res}[1]' in ('E', 'A')
        ${sbar}=    Read Field Text    wnd[0]/sbar
        Fail    SAP error (${label}) after entering ${step}: "${sbar}" -- nothing posted
    END


Ensure All Lines Item OK
    [Documentation]    Last gate before Check/Post. Opens every table line and reads
    ...    Item OK. Pass 1 ticks any line that is not ticked (logged as WARN). Only when
    ...    it had to tick one, pass 2 reads all lines again and stops the run if one is
    ...    still not ticked.
    ...    With RELEASE_UNLISTED_LINES=False the unlisted lines are left alone.
    [Arguments]    ${groups}
    Read MIGO Item Table
    IF    ${RELEASE_UNLISTED_LINES}
        ${targets}=    Set Variable    ${ITEM_ROWS}
    ELSE
        ${listed}=    Evaluate    [g[0] for g in $groups]
        ${targets}=    Evaluate    (lambda rows, keys: [r for r in rows if str(r['ebelp']).strip().lstrip('0') in keys])($ITEM_ROWS, $listed)
    END
    ${item_ok}=    Set Variable
    ...    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMDETAIL:SAPLMIGO:0301/subSUB_DETAIL:SAPLMIGO:0300/subSUB_DETAIL_TAKE:SAPLMIGO:0304/chkGODYNPRO-DETAIL_TAKE
    @{unticked}=    Create List
    ${changed}=    Set Variable    ${FALSE}
    FOR    ${pass}    IN    1    2
        FOR    ${r}    IN    @{targets}
            Click Item Row    ${r}[row]
            Dismiss Any Popup
            ${ticked}=    Evaluate    bool($session.findById('${item_ok}').selected)
            IF    ${ticked}    CONTINUE
            IF    '${pass}' == '1'
                Log    Item ${r}[ebelp] (line ${r}[line]): Item OK was not ticked -- ticking it now    level=WARN
                ${changed}=    Set Variable    ${TRUE}
                Evaluate    setattr($session.findById('${item_ok}'), 'selected', True)
                Evaluate    $session.findById('${item_ok}').setFocus()
                Wait SAP Ready
            ELSE
                Append To List    ${unticked}    line ${r}[line] (item ${r}[ebelp])
            END
        END
        # Every line was already ticked: reading them all a second time changes nothing
        IF    not ${changed}    BREAK
    END
    IF    $unticked
        Fail    Item OK could not be ticked on ${unticked} -- nothing posted
    END
    ${n}=    Get Length    ${targets}
    Log To Console    Item OK confirmed on ${n} line(s)


Classify All Split Rows
    [Documentation]    After Adopt, the split rows sit in the item table
    ...    starting at the row that was selected for the split
    ...    (${SPLIT_START_ROW}), one row per JSON entry. No table re-read,
    ...    no extra scrolling: for each row -> press its line button (scrolls
    ...    ONLY when the row is below the visible area) -> Batch tab ->
    ...    Classification -> type each value + Enter -> back to MIGO.
    [Arguments]    ${item_no}    ${split_rows}
    ${count}=    Get Length    ${split_rows}
    Log To Console    Classification: ${count} split row(s), starting at table row ${SPLIT_START_ROW}

    ${det_base}=    Set Variable
    ...    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMDETAIL:SAPLMIGO:0301/subSUB_DETAIL:SAPLMIGO:0300

    FOR    ${i}    IN RANGE    ${count}
        ${abs_row}=    Evaluate    ${SPLIT_START_ROW} + ${i}
        ${jrow}=    Set Variable    ${split_rows}[${i}]
        ${num}=    Evaluate    ${i} + 1
        ${cv}=      Evaluate    str($jrow.get('char_value') or '').strip()
        ${lic}=     Evaluate    str($jrow.get('license_type') or '').strip()
        ${rate}=    Evaluate    str($jrow.get('exchange_rate') or '').strip()
        ${batch}=    Evaluate    $jrow.get('batch', '')
        ${raw_chars}=    Evaluate    $jrow.get('characteristics') or $jrow.get('chars') or []
        ${chars}=   classification_helper.Normalize Characteristics    ${raw_chars}
        # Empty / missing value in the JSON -> that field is simply not filled (next step).
        # If all three classification values are empty, the whole row is skipped.
        IF    not $chars and $cv == '' and $lic == '' and $rate == ''
            Log To Console    Row ${num}: no characteristics / char_value / license_type / exchange_rate -- classification skipped
            CONTINUE
        END
        Log To Console    --- Classifying split row ${num}/${count} (table row ${abs_row}, batch=${batch}) value=${cv} license=${lic} rate=${rate} ---

        # 1. Select the row: setFocus + press btnGOITEM-ZEILE[0,<visible row>]
        #    (scrolls only when the row is below the visible area)
        Click Item Row    ${abs_row}
        Dismiss Any Popup

        # 1b. Is this really the row of this JSON part? Compare SAP's quantity with the JSON row.
        #     (SAP does not always show the batch the user typed, the quantity is always there.)
        ${qty_json}=    Evaluate    str($jrow.get('qty') or '').strip().replace(',', '')
        IF    $qty_json != ''
            Evaluate    $session.findById('${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_QUANTITIES').select()
            Wait SAP Ready
            ${qty_chk}=    Read Field Text
            ...    ${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_QUANTITIES/ssubSUB_TS_GOITEM_QUANTITIES:SAPLMIGO:0315/txtGOITEM-ERFMG
            ${qty_same}=    Amounts Equal    ${qty_chk}    ${qty_json}
            IF    not ${qty_same}
                Add Classification Blocker    item ${item_no} row ${num}: table row ${abs_row} shows quantity "${qty_chk}" but the JSON says "${qty_json}" -- not classified
                CONTINUE
            END
        END

        # 2. Batch tab -> Classification button
        Evaluate    $session.findById('${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_BATCH').select()
        Wait SAP Ready
        # Batch: compared only when SAP shows one AND the JSON has one
        ${charg}=    Set Variable    ${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_BATCH/ssubSUB_TS_GOITEM_BATCH:SAPLMIGO:0335/ctxtGOITEM-CHARG
        ${batch_shown}=    Read Field Text    ${charg}
        ${batch_str}=    Evaluate    str($batch or '').strip()
        IF    $batch_str != '' and $batch_shown != '' and $batch_shown.upper().lstrip('0') != $batch_str.upper().lstrip('0')
            Add Classification Blocker    item ${item_no} row ${num}: table row ${abs_row} shows batch "${batch_shown}" but the JSON says "${batch_str}" -- not classified
            CONTINUE
        END
        ${sbar_before}=    Read Field Text    wnd[0]/sbar
        Evaluate    $session.findById('${det_base}/tabsTS_GOITEM/tabpOK_GOITEM_BATCH/ssubSUB_TS_GOITEM_BATCH:SAPLMIGO:0335/btnOK_BATCH_CLASS').press()
        Wait SAP Ready    0.5s

        # 2b. Any message after pressing Classification (popup or status bar, e.g. "no class
        #     could be determined") is stored as JSON and shown in the log. If the
        #     classification screen did not open, this row's classification is skipped.
        ${opened}=    Capture Classification Message    ${item_no}    ${num}    ${batch}    ${sbar_before}
        IF    not ${opened}
            Add Classification Blocker    item ${item_no} row ${num} (batch ${batch}): classification screen did not open
            CONTINUE
        END

        # 3. Old-style fields name a table row: look up the description SAP shows there,
        #    so both input styles are typed and checked by the same step.
        IF    not $chars
            ${by_row}=    Evaluate    {0: $cv, int($ROW_LICENSE_TYPE): $lic, int($ROW_EXCHANGE_RATE): $rate}
            ${chars}=    classification_helper.Characteristics By Row    ${session}    ${CHAR_TABLE}    ${by_row}
        END

        # 4. Type each value straight into its Value box + Enter (no F4 list)
        Fill Characteristics By Description    ${item_no}    ${num}    ${batch}    ${chars}

        # 6. Back to MIGO (F3), confirm any "save data?" prompt
        Return To MIGO    item ${item_no} row ${num}
    END
    Log To Console    Classification done for ${count} row(s)


Capture Classification Message
    [Documentation]    Called right after the Classification button was pressed.
    ...    Collects every message SAP showed: a popup (read, logged, cancelled) and/or
    ...    the status bar text (only when it is new, or when the classification screen
    ...    did not open). The message is stored as a JSON object in ${CLASS_MESSAGES},
    ...    printed to the console and written to the Robot log (WARN).
    ...    Returns True when the classification screen opened (MIGO item table is gone),
    ...    False when we are still on the MIGO screen.
    [Arguments]    ${item_no}    ${num}    ${batch}    ${sbar_before}
    ${popup_msg}=    Capture And Cancel Popup
    ${sbar}=    Read Field Text    wnd[0]/sbar
    ${tres}=    Run Keyword And Ignore Error    Evaluate    $session.findById('wnd[0]/sbar').MessageType
    IF    '${tres}[0]' == 'PASS'
        ${mtype}=    Evaluate    str($tres[1]).strip()
    ELSE
        ${mtype}=    Set Variable    ${EMPTY}
    END
    ${still_migo}=    Run Keyword And Return Status    Element Should Be Present    ${GOITEM_TABLE}
    ${opened}=    Evaluate    not $still_migo
    ${new_sbar}=    Set Variable    ${EMPTY}
    IF    $sbar != '' and ($sbar != $sbar_before or not $opened)
        ${new_sbar}=    Set Variable    ${sbar}
    END
    ${combined}=    Evaluate    ' | '.join([m for m in [$popup_msg, $new_sbar] if m])
    IF    $combined == '' and $opened
        RETURN    ${opened}
    END
    IF    $combined == ''
        ${combined}=    Set Variable    (no message shown, classification screen did not open)
    END
    ${entry}=    Evaluate
    ...    {'item_no': $item_no, 'split_row': int($num), 'batch': str($batch), 'message_type': $mtype, 'popup': $popup_msg, 'status_bar': $new_sbar, 'message': $combined, 'classification_screen_opened': $opened}
    Append To List    ${CLASS_MESSAGES}    ${entry}
    ${json}=    Evaluate    __import__('json').dumps($entry, ensure_ascii=False)
    Log To Console    CLASSIFICATION MESSAGE (item ${item_no}, row ${num}): ${json}
    Log    CLASSIFICATION MESSAGE (item ${item_no}, row ${num}): ${json}    level=WARN
    RETURN    ${opened}


Fill Characteristics By Description
    [Documentation]    Classification screen is open. Reads the table
    ...    (Characteristic Description | Value) and for every {description, value}
    ...    coming from the JSON/database: if the description exists on the screen ->
    ...    types the value into that row's Value box and presses Enter.
    ...    Descriptions not on the screen are NOT typed; they are logged and added to
    ...    ${CLASS_MESSAGES} as JSON. Popups raised by Enter are logged and confirmed.
    [Arguments]    ${item_no}    ${num}    ${batch}    ${chars}
    ${log}=    classification_helper.Fill Characteristics    ${session}    ${CHAR_TABLE}    ${chars}
    FOR    ${e}    IN    @{log}
        Log To Console    Row ${num}: "${e}[description]" wanted="${e}[value]" -> ${e}[status] (table row ${e}[row], readback="${e}[readback]") ${e}[popup]
        Log    CLASSIFICATION ROW ${num}: batch=${batch} desc=${e}[description] value=${e}[value] status=${e}[status] readback=${e}[readback] popup=${e}[popup]
        IF    $e['status'] != 'OK'
            ${entry}=    Evaluate
            ...    {'item_no': $item_no, 'split_row': int($num), 'batch': str($batch), 'step': 'characteristic_' + $e['status'].lower(), 'description': $e['description'], 'wanted': $e['value'], 'cell_shows': $e['readback'], 'popup': $e['popup'], 'message_type': $e['message_type'], 'status_bar': $e['status_bar'], 'detail': $e['detail'], 'screen_descriptions': $e['screen_descriptions']}
            Append To List    ${CLASS_MESSAGES}    ${entry}
            Log    ${entry}    level=WARN
            Add Classification Blocker    item ${item_no} row ${num}: "${e}[description]" -> ${e}[status] (wanted "${e}[value]", shows "${e}[readback]") ${e}[detail]
        END
    END
    # An SAP error stops the run at once
    ${sap_errors}=    Evaluate    [e['status_bar'] for e in $log if e['status'] == 'SAP_ERROR']
    IF    $sap_errors
        Emit Classification Messages
        Fail    Item ${item_no} row ${num}: SAP error on the classification screen ${sap_errors} -- NOT posted
    END
    Dismiss Any Popup


Close Value Popup
    [Documentation]    Closes a popup that is still open: Cancel (btn[12]) first, then the
    ...    confirm button, then the window's own close. Does nothing when no popup is open.
    FOR    ${btn}    IN    wnd[1]/tbar[0]/btn[12]    ${CHAR_CONFIRM_BTN}
        ${open}=    Run Keyword And Return Status    Element Should Be Present    wnd[1]
        IF    not ${open}
            RETURN
        END
        Run Keyword And Ignore Error    Evaluate    $session.findById($btn).press()
        Wait SAP Ready
    END
    ${open}=    Run Keyword And Return Status    Element Should Be Present    wnd[1]
    IF    ${open}
        Run Keyword And Ignore Error    Evaluate    $session.findById('wnd[1]').close()
        Wait SAP Ready
    END


Describe Popup Buttons
    [Documentation]    Diagnostic: lists the buttons of the open popup's toolbar as
    ...    (button id, tooltip, text) so the right confirm button can be seen in the log.
    ${res}=    Run Keyword And Ignore Error    Evaluate
    ...    [(str(c.Id).split('/')[-1], str(c.Tooltip), str(c.Text)) for c in (lambda tb: [tb.Children.ElementAt(i) for i in range(tb.Children.Count)])($session.findById('wnd[1]/tbar[0]'))]
    IF    '${res}[0]' == 'PASS'
        RETURN    ${res}[1]
    END
    RETURN    (popup buttons could not be listed)


Amounts Equal
    [Documentation]    True when the numeric parts of two values are equal, ignoring
    ...    thousands separators, decimals and currency text ("1,234.00 INR" == "1234").
    [Arguments]    ${a}    ${b}
    ${na}=    Evaluate    float((__import__('re').findall(r'[0-9]+(?:[.][0-9]+)?', str($a).replace(',', '')) or ['nan'])[0])
    ${nb}=    Evaluate    float((__import__('re').findall(r'[0-9]+(?:[.][0-9]+)?', str($b).replace(',', '')) or ['nan'])[0])
    ${eq}=    Evaluate    $na == $nb
    RETURN    ${eq}


Click Item Row
    [Documentation]    Clicks the line button of absolute table row ${abs_row}
    ...    exactly like the recording: btnGOITEM-ZEILE[0,g].setFocus + press,
    ...    where g = position of the row inside the visible window.
    ...    Rows on screen -> no scrolling. Row below the window (e.g. row 4
    ...    of 10 with 3 visible) -> scroll so it becomes the top row, then g=0.
    [Arguments]    ${abs_row}
    ${abs_row}=    Convert To Integer    ${abs_row}
    ${visible}=    Evaluate    int($session.findById($GOITEM_TABLE).VisibleRowCount)
    ${pos}=        Evaluate    int($session.findById($GOITEM_TABLE).verticalScrollbar.position)

    IF    ${abs_row} < ${pos} or ${abs_row} >= ${pos} + ${visible}
        Evaluate    setattr($session.findById($GOITEM_TABLE).verticalScrollbar, 'position', ${abs_row})
        Wait SAP Ready
        ${pos}=    Evaluate    int($session.findById($GOITEM_TABLE).verticalScrollbar.position)
        Log To Console    Scrolled item table: position=${pos} (row ${abs_row} was off screen)
    END

    ${g}=    Evaluate    ${abs_row} - ${pos}
    ${btn}=    Set Variable    ${GOITEM_TABLE}/btnGOITEM-ZEILE[0,${g}]
    Log To Console    Clicking table row ${abs_row} -> ${btn} (visible=${visible}, scroll pos=${pos})
    Evaluate    $session.findById($btn).setFocus()
    Evaluate    $session.findById($btn).press()
    Wait SAP Ready

    # Confirm the detail area loaded this row (line field shows the line no.)
    ${detail_line}=    Read Field Text
    ...    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_ITEMDETAIL:SAPLMIGO:0301/subSUB_DETAIL:SAPLMIGO:0300/txtGODYNPRO-DETAIL_ZEILE
    Log To Console    Row ${abs_row} clicked -- item detail line field = "${detail_line}"


Return To MIGO
    [Documentation]    Leaves the classification screen with Back (F3) until the MIGO item
    ...    table is visible again (max 6 tries).
    ...    - A popup that is still open (for example an F4 list) blocks the main window, so
    ...      it is closed first (Cancel, then Continue) and its text is logged.
    ...    - If F3 does not leave the screen (e.g. SAP says "No value was assigned to ..."),
    ...      Cancel (F12) is pressed to leave without saving that row's classification.
    ...      That also blocks posting.
    [Arguments]    ${label}
    FOR    ${try}    IN RANGE    6
        ${back}=    Run Keyword And Return Status    Element Should Be Present    ${GOITEM_TABLE}
        IF    ${back}
            Log To Console    Back on MIGO screen
            RETURN
        END
        ${popup}=    Run Keyword And Return Status    Element Should Be Present    wnd[1]
        IF    ${popup}
            ${ptxt}=    Run Keyword And Ignore Error    migo_table_helper.Popup Text    ${session}
            ${btns}=    Describe Popup Buttons
            Log To Console    Return To MIGO: a popup is open (${ptxt}[1]) buttons (id, tooltip, text): ${btns} -- closing it
            Log    Return To MIGO: popup open: ${ptxt}[1] | buttons: ${btns} -- closed    level=WARN
            Close Value Popup
            CONTINUE
        END
        ${vk}=    Run Keyword And Return Status    Send VKey    3
        IF    not ${vk}
            Log    F3 could not be sent    level=WARN
        END
        Wait SAP Ready
        Dismiss Any Popup
        ${back2}=    Run Keyword And Return Status    Element Should Be Present    ${GOITEM_TABLE}
        IF    not ${back2} and ${try} >= 2
            ${sb}=    Read Field Text    wnd[0]/sbar
            Log To Console    Return To MIGO: F3 did not leave the classification screen ("${sb}") -- pressing Cancel (F12)
            Log    Return To MIGO: F3 did not leave the classification screen ("${sb}") -- Cancel (F12) pressed    level=WARN
            Add Classification Blocker    ${label}: classification not saved, left with Cancel (F12): "${sb}"
            Run Keyword And Ignore Error    Send VKey    12
            Wait SAP Ready
            Dismiss Any Popup
        END
    END
    ${ok}=    Run Keyword And Return Status    Element Should Be Present    ${GOITEM_TABLE}
    IF    not ${ok}
        ${sbar}=    Read Field Text    wnd[0]/sbar
        Fail    Could not return to MIGO from classification -- status: "${sbar}"
    END

Parse Split JSON
    [Documentation]    Returns the split rows as a list of dicts. Uses
    ...    SPLIT_JSON_B64 (base64) if set, otherwise SPLIT_JSON. Fails on an
    ...    empty list or invalid JSON.
    IF    $SPLIT_JSON_B64 != ''
        ${raw}=    Evaluate    __import__('base64').b64decode($SPLIT_JSON_B64).decode('utf-8')
    ELSE
        ${raw}=    Set Variable    ${SPLIT_JSON}
    END
    ${rows}=    Evaluate    __import__('json').loads($raw)
    ${n}=    Get Length    ${rows}
    IF    ${n} == 0
        Fail    SPLIT_JSON is empty -- nothing to distribute
    END
    Log To Console    SPLIT_JSON parsed: ${n} row(s) -> ${raw}
    RETURN    ${rows}


Wait SAP Ready
    [Documentation]    Replaces the fixed sleeps: pauses ${settle}, then waits only as long
    ...    as SAP GUI reports it is busy (max about 60 seconds).
    ...    strict=True (default): still busy after that -> the run fails (nothing posted yet).
    ...    strict=False: used AFTER Post was pressed. The document may already be posted, so
    ...    a long wait only logs a warning and the run carries on to read the status bar,
    ...    instead of reporting a failure for a document that was posted.
    [Arguments]    ${settle}=${SAP_SETTLE}    ${strict}=${TRUE}
    Sleep    ${settle}
    FOR    ${i}    IN RANGE    600
        ${res}=    Run Keyword And Ignore Error    Evaluate    bool($session.Busy)
        IF    $res[0] == 'PASS' and not $res[1]    RETURN
        Sleep    0.1s
    END
    IF    not ${strict}
        Log    SAP GUI still busy after 60 seconds (after Post) -- carrying on: ${res}[1]    level=WARN
        Log To Console    WARNING: SAP GUI still busy after 60 seconds (after Post) -- carrying on
        RETURN
    END
    Fail    SAP GUI is still busy (or not answering) after 60 seconds: ${res}[1]


Log Elapsed
    [Arguments]    ${step}
    ${sec}=    Evaluate    round(__import__('time').time() - $RUN_STARTED, 1)
    Log To Console    TIME: ${sec}s -- ${step}
    Log    TIME: ${sec}s -- ${step}


Wait For Element
    [Arguments]    ${id}    ${timeout_sec}=20
    FOR    ${i}    IN RANGE    ${{int($timeout_sec) * 4}}
        ${found}=    Run Keyword And Return Status    Element Should Be Present    ${id}
        IF    ${found}    RETURN
        Sleep    0.25s
    END
    Fail    Element ${id} did not appear within ${timeout_sec}s


Read Field Text
    [Documentation]    Reads .Text straight from SAP GUI Scripting (works for
    ...    txt / ctxt / table cells, where SapGuiLibrary Get Value can fail).
    ...    Returns EMPTY if the element can't be read.
    [Arguments]    ${id}
    ${res}=    Run Keyword And Ignore Error    Evaluate    $session.findById($id).Text
    IF    '${res}[0]' == 'PASS'
        ${txt}=    Evaluate    str($res[1]).strip()
        RETURN    ${txt}
    END
    Log    Could not read ${id}: ${res}[1]    level=WARN
    RETURN    ${EMPTY}


Strip Mask
    # Empty SAP grid cells come back as display masks ("____", "_.___") -- strip them.
    [Arguments]    ${raw}
    ${v}=    Clean Value    ${raw}
    ${v}=    Replace String    ${v}    _    ${EMPTY}
    ${v}=    Strip String    ${v}
    RETURN    ${v}


Read MIGO Item Table
    [Documentation]    Reads the item overview grid row by row (scrolling past
    ...    the visible rows): Line (ZEILE) and PO Item (EBELP). Stops at the
    ...    first row whose line number is blank/mask. Every row is logged to
    ...    the console AND the Robot log, and the whole table is returned
    ...    as JSON (also logged as RESULT:MIGO_ITEM_TABLE).
    # Python helper: finds cells by name (GOITEM-ZEILE / GOITEM-EBELP),
    # scrolling the table sideways when EBELP (col 39) is off-screen.
    ${rows}=    migo_table_helper.Read Migo Item Table    ${session}    ${GOITEM_TABLE}
    FOR    ${r}    IN    @{rows}
        Log To Console    TABLE ROW ${r}[row]: line=${r}[line] EBELP=${r}[ebelp]
        Log    TABLE ROW ${r}[row]: line=${r}[line] EBELP=${r}[ebelp]
    END

    ${count}=    Get Length    ${rows}
    ${json}=    Evaluate    __import__('json').dumps($rows)
    Log To Console    Read ${count} item row(s) from MIGO table
    Log To Console    RESULT:MIGO_ITEM_TABLE:${json}
    Log    RESULT:MIGO_ITEM_TABLE:${json}
    Set Suite Variable    ${ITEM_ROWS}    ${rows}
    RETURN    ${json}


Select Row By EBELP
    [Documentation]    Finds the row whose EBELP equals ${item_no} (leading zeros
    ...    ignored: 20 == 00020), scrolls it into view, selects the row and
    ...    puts the cursor in its EBELP cell. Fails if not found.
    [Arguments]    ${item_no}
    ${match}=    migo_table_helper.Select Migo Item Row    ${session}    ${GOITEM_TABLE}    ${item_no}    ${ITEM_ROWS}
    Log To Console    Selected table row ${match}[row] (line=${match}[line], EBELP=${match}[ebelp])
    Log    Selected table row ${match}[row] (line=${match}[line], EBELP=${match}[ebelp])
    # Split rows will appear starting at this row -- remembered for classification
    ${start}=    Convert To Integer    ${match}[row]
    Set Suite Variable    ${SPLIT_START_ROW}    ${start}


Get Firstline Path
    ${path_0003}=    Set Variable    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0003/subSUB_FIRSTLINE:SAPLMIGO:0011
    ${path_0007}=    Set Variable    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:0007/subSUB_FIRSTLINE:SAPLMIGO:0011
    ${found_0003}=    Run Keyword And Return Status    Element Should Be Present    ${path_0003}
    IF    ${found_0003}    RETURN    ${path_0003}
    ${found_0007}=    Run Keyword And Return Status    Element Should Be Present    ${path_0007}
    IF    ${found_0007}    RETURN    ${path_0007}
    Fail    Neither SAPLMIGO:0003 nor SAPLMIGO:0007 firstline subscreen found -- MIGO screen state unrecognized.


Ensure Header And Detail Open
    # Only ever OPENS header/detail (btnOK_HEADER / btnBUTTON_DETAIL); never closes.
    FOR    ${scr}    IN    0002    0003    0004    0005
        ${candidate}=    Set Variable    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:${scr}/subSUB_HEADER:SAPLMIGO:0102/btnOK_HEADER
        ${found}=    Run Keyword And Return Status    Element Should Be Present    ${candidate}
        IF    ${found}
            Run Keyword And Ignore Error    Evaluate    $session.findById('${candidate}').press()
            Wait SAP Ready
            Log To Console    Header data opened (${candidate})
            BREAK
        END
    END
    FOR    ${scr}    IN    0002    0003    0004    0005
        ${candidate}=    Set Variable    wnd[0]/usr/ssubSUB_MAIN_CARRIER:SAPLMIGO:${scr}/subSUB_ITEMDETAIL:SAPLMIGO:0302/btnBUTTON_DETAIL
        ${found}=    Run Keyword And Return Status    Element Should Be Present    ${candidate}
        IF    ${found}
            Run Keyword And Ignore Error    Evaluate    $session.findById('${candidate}').press()
            Wait SAP Ready
            Log To Console    Item detail opened (${candidate})
            BREAK
        END
    END


Dismiss Overview Tree Sidebar
    ${hide}=    Run Keyword And Return Status    SapGuiLibrary.Element Should Be Present    wnd[0]/tbar[1]/btn[21]
    IF    ${hide}
        Evaluate    $session.findById('wnd[0]/tbar[1]/btn[21]').press()
        Wait SAP Ready    1s
    END
    ${tree}=    Run Keyword And Return Status    SapGuiLibrary.Element Should Be Present    ${PATH_TREE_CLOSE_BTN}
    IF    ${tree}
        Evaluate    $session.findById('${PATH_TREE_CLOSE_BTN}').pressButton('OK_CLOSE')
        Wait SAP Ready    1s
    END


Safe Input Text
    [Arguments]    ${locator}    ${value}
    ${status}=    Run Keyword And Return Status    Input Text    ${locator}    ${value}
    IF    not ${status}
        Log    Input Text failed for ${locator} -- dismissing popup and retrying.    level=WARN
        Dismiss Any Popup
        Sleep    1s
        ${status2}=    Run Keyword And Return Status    Input Text    ${locator}    ${value}
        IF    not ${status2}
            Dismiss Any Popup
            Sleep    2s
            Input Text    ${locator}    ${value}
        END
    END


Clean Value
    [Arguments]    ${raw_value}
    ${val}=        Convert To String    ${raw_value}
    ${cleaned}=    Strip String    ${val}
    ${cleaned}=    Replace String    ${cleaned}    ₹    ${EMPTY}
    ${cleaned}=    Replace String    ${cleaned}    $    ${EMPTY}
    ${cleaned}=    Replace String    ${cleaned}    €    ${EMPTY}
    ${cleaned}=    Replace String    ${cleaned}    £    ${EMPTY}
    ${cleaned}=    Replace String    ${cleaned}    ,    ${EMPTY}
    ${cleaned}=    Strip String    ${cleaned}
    RETURN         ${cleaned}


Dismiss Any Popup
    ${p1}=    Run Keyword And Return Status    Element Should Be Present    wnd[1]
    IF    ${p1}
        Run Keyword And Ignore Error    Click Element    wnd[1]/tbar[0]/btn[0]
        Wait SAP Ready
    END
    ${p2}=    Run Keyword And Return Status    Element Should Be Present    wnd[2]
    IF    ${p2}
        Run Keyword And Ignore Error    Click Element    wnd[2]/tbar[0]/btn[0]
        Wait SAP Ready
    END


Close SAP Session
    Log Elapsed    closing SAP
    Coordinated Close SAP Session    ${session}
    Log Elapsed    run finished
