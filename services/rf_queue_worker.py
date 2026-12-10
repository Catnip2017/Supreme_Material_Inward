"""
services/rf_queue_worker.py — Background RF queue worker.

v4 changes:
- _process_migo_105 now injects items_data into payload so per-line batches
  flow into rf_runner -> migo_105.robot via ITEMS_JSON_BATCH.
- Approval notification fires on Gate In completion (in addition to existing emails).
"""

import os
import shutil
import threading
import time
from datetime import datetime
from config.config import config
from database.po_operations import save_po_line_items
from database.gatein_operations import update_gatein_purchase_order
from database.scenario_operations import add_history_extra, delete_history_extras_by_doctype

from database.rf_queue_operations import (
    claim_next_pending_job,
    complete_rf_job,
    reset_stuck_running_jobs,
    enqueue_rf_job
)
from services.robot_lock import release_robot_lock
from services.credential_cache import (
    get_job_credential, clear_job_credential
)
from database.db_operations import (
    update_history_step, get_history_details_by_id, set_dms_status,
    get_dms_document_link, mark_migo_103_reversed,
    mark_migo_101_reversed, mark_migo_105_reversed, get_history_by_id,
)
# ADDED: auto re-open MIGO 103 the moment a reversal completes -- see
# _process_migo_103_reversal below. Reuses the exact same clean-slate
# logic the admin panel's manual "Reset MIGO 103" button already used
# (database/admin_operations.py), so this is the same, already-tested
# reset path -- just triggered automatically instead of requiring a
# SuperAdmin to click it for every reversed record.
from database.admin_operations import reset_migo_103_step, reset_migo_101_step, reset_migo_105_step
from services.doc_consolidator import consolidate_documents, write_staging_sidecar
# NOTE (2026-09-03): trigger_dms_upload_for import removed -- the per-event
# DMS trigger (_enqueue_dms_upload, called after every gate_in/po_fetch)
# was removed in favor of dms_upload_runner.py's hourly in-process
# scheduler (start_dms_hourly_scheduler(), started from app.py).
from database.gatein_operations import update_gatein_rf_result, get_gatein_entry
from database.vehicle_master_operations import upsert_vehicle_master_from_gate_in
from database.pending_po_operations import upsert_pending_po_update, mark_pending_po_resolved
from database.notifications_operations import create_notification
from database.migo_operations import (
    update_migo_103_rf_result,
    update_migo_105_rf_result,
    update_migo_101_rf_result,
    upsert_migo_entry,
    get_migo_entry,
    update_migo103_link_result,
    update_migo105_link_result,
    update_migo101_link_result,
)
from database.miro_operations import update_miro_rf_result, update_miro_link_result
from services.rf_runner import (
    execute_gate_in_sap,
    execute_migo_103_sap,
    execute_migo_103_reversal_sap,
    execute_migo_101_reversal_sap,
    execute_migo_105_reversal_sap,
    execute_migo_105_sap,
    execute_migo_101_sap,
    execute_miro_sap,
    execute_po_fetch_sap,
    execute_po_list_fetch_sap,
    execute_update_gatein_po_sap,
    execute_migo103_link_sap,
    execute_migo105_link_sap,
    execute_migo101_link_sap,
    execute_miro_link_sap,
    execute_zgrn_print_sap,
)
from services.mail_service import (
    send_gate_in_notification,
    send_migo_103_notification,
    send_migo_105_notification,
    send_migo_101_notification,
    send_miro_completion_notification
)
from config.logger import get_logger

logger = get_logger(__name__)

# SPEED-UP (MIGO 103 early-notification work): idle worker poll used to be a
# fixed 5s, so a freshly-queued job waited 0-5s (avg 2.5s) before being
# picked up. Now 1s by default (env RF_WORKER_POLL_SECONDS, floor 0.5s).
# Only the idle wait between "is there a job?" checks changes -- nothing
# inside any bot / SAP data-entry step is touched. Cost: ~2 tiny indexed
# queries per second instead of per 5 seconds.
def _read_poll_interval() -> float:
    try:
        v = float(os.environ.get("RF_WORKER_POLL_SECONDS", "1"))
    except (TypeError, ValueError):
        v = 1.0
    return max(0.5, v)


POLL_INTERVAL_SECONDS = _read_poll_interval()
# Must stay above the longest robot run: MIGO 103 can now run up to 19 minutes
# (config.MIGO_103_MAX_TIMEOUT_SECONDS), so a legitimately running job is never reset.
STUCK_JOB_TIMEOUT_MINUTES = 22


def _notify_submitter(history_id, payload, title, message, notification_type, fallback_role=None):
    """Bell notification aimed at the ONE user who clicked Post for this job
    (payload["_submitted_by_username"], stamped by app.py). If we don't know
    who that was (older queued job, or a system/auto job), fall back to a
    role broadcast (if fallback_role given) so the message is never lost.
    Best-effort -- must never break the job itself."""
    try:
        who = (payload or {}).get("_submitted_by_username")
        who = (who or "").strip() if isinstance(who, str) else ""
        if who and not who.lower().startswith("system"):
            create_notification(
                history_id=history_id, title=title, message=message,
                notification_type=notification_type, user_target=who,
            )
        elif fallback_role:
            create_notification(
                history_id=history_id, title=title, message=message,
                notification_type=notification_type, role_target=fallback_role,
            )
    except Exception as e:
        logger.warning(f"_notify_submitter failed (non-fatal) history_id={history_id}: {e}")


def _after_posting_cleanup(history_id, step):
    """Once a step has posted, saved drafts / 'X is on it' markers for it are
    obsolete -- clear them. Best-effort (table may not exist yet if the v33
    migration has not been run)."""
    try:
        from database.step_state_operations import clear_step_state
        clear_step_state(history_id, step)
    except Exception as e:
        logger.warning(f"clear_step_state failed (non-fatal) history_id={history_id} step={step}: {e}")

# MULTI-BOT FIX (2026-09-03): the worker used to be a single loop that
# claimed one job, ran it to completion (blocking on the robot subprocess
# the whole time), then looped back for the next -- genuinely one job at a
# time, on top of database/rf_queue_operations.py's own "only one 'running'
# row allowed" gate and every robot script's own unconditional taskkill.
# All three had to change together (see that module's docstring and
# sap_coordination.resource) for concurrency to do anything. This is the
# in-process half: once claim_next_pending_job() can hand out more than one
# job, something has to actually run them in parallel while keeping each
# distinct SAP username's own jobs within ITS OWN pool -- that's what
# _active_by_username / _held_jobs / _dispatch_if_capacity below do.
#
# REVISED (2026-09-03, same day): client design is that every distinct SAP
# username gets its OWN independent concurrency pool -- spl_rpa up to 6,
# every other individual LDAP username up to
# config.MAX_CONCURRENT_PER_LDAP_USER (4) each, with NO shared total across
# usernames. _active_by_username is already keyed by the real bucket string
# (the literal SAP username, or the _SPL_RPA_BUCKET sentinel below) rather
# than a single generic "ldap" bucket, so this was already the right shape
# -- a new, previously-unseen username simply gets its own fresh entry in
# this dict the first time one of its jobs is dispatched, with its own
# independent cap, never competing with spl_rpa's or any other user's
# count. The system-wide total is therefore not a fixed number -- it scales
# with however many distinct SAP usernames are concurrently active (spl_rpa's
# 6, plus 4 more per additional person actually running something right
# now). database/rf_queue_operations.py's DB-level check is now only a
# generous, non-binding total safety valve, not a real cap -- see that
# module's docstring.
#
# "spl_rpa" here is a fixed bucket key for every job NOT running under an
# individual LDAP user's own credential (the shared service account jobs
# use one username in practice, but the exact string doesn't matter --
# this key just needs to be distinct from any real LDAP username, which it
# is, since real usernames never collide with this literal).
_SPL_RPA_BUCKET = "spl_rpa"

# Guards _active_by_username (mutated by the dispatcher thread AND by every
# spawned job thread's completion). _held_jobs is only ever touched by the
# single dispatcher thread (main _worker_loop), so it needs no lock.
_active_lock = threading.Lock()
_active_by_username: dict = {}
_held_jobs: list = []


def _process_gate_in(history_id: int, payload: dict) -> dict:
    result = execute_gate_in_sap(payload)
    if result.get("success"):
        gin = result.get("gate_in_number")
        if not gin:
            return {"success": False, "error": "GIN not captured from SAP."}

        update_gatein_rf_result(
            history_id, gin, status="success",
            submitted_by=payload.get("_submitted_by_username")
        )
        update_history_step(history_id, "gate_in", generated_number=gin)
        upsert_migo_entry(history_id, {"migoHeaderText": gin})

        # ADDED (client request, 2026-08-26): accumulate driver data into
        # vehicle_master so the next Gate In for the same truck+driver
        # auto-fills, even if this combo was never in the client's
        # original Excel load -- see vehicle_master_operations.py's
        # upsert_vehicle_master_from_gate_in() docstring. Best-effort,
        # wrapped so any failure here can never affect Gate In's own
        # already-recorded success.
        try:
            upsert_vehicle_master_from_gate_in(
                truck_number=payload.get("truckNo", ""),
                driver_name=payload.get("driverName", ""),
                transporter_name=payload.get("transporter", ""),
                licence_number=payload.get("licenseNo", ""),
            )
        except Exception as exc:
            logger.error(
                f"vehicle_master upsert failed for history_id={history_id}: {exc}",
                exc_info=True
            )

        details = get_history_details_by_id(history_id)
        inv     = details.get("invoice_data") or {}
        eway    = details.get("ewaybill_data") or {}

        send_gate_in_notification(
            gate_in_number=gin,
            history_id=history_id,
            invoice_number=inv.get("invoice_number"),
            po_number=inv.get("po_number")
        )
        logger.info(f"Gate In complete — history_id={history_id} GIN={gin}")

        # v16: DMS staging moved here (post-Gate-In) from immediately-
        # after-OCR (v14/folder_watcher.py) -- per updated client decision,
        # so the consolidated filename can include the vendor code, which
        # isn't known/resolved until Gate In (see gate_in.html's vendor
        # lookup/verify flow against supplier_master -- the vendorName
        # field holds the resolved SAP vendor code once picked from the
        # type-ahead, not just free text). Naming:
        # {invoice_number}_{vendor_code}_{DD_MM_YY}.pdf.
        #
        # invoice_number here is OCR's extracted value (invoice_data.
        # invoice_number), not folder_watcher.py's filename-derived
        # group_key it preferred for the raw-file rename -- that value
        # never left folder_watcher.py's local scope and was never
        # persisted anywhere, so it isn't retrievable here. Using OCR's
        # value instead is safe at THIS point in the flow specifically
        # because Gate In cannot run until Compliance has approved the
        # record (see app.py._check_step_allowed), so a human has already
        # reviewed the extracted invoice_number by now -- unlike
        # immediately after OCR, when nobody had looked at it yet.
        #
        # Deliberately best-effort, same as the v14 version was: a
        # failure here does not affect Gate In's own success/failure or
        # anything downstream, it's logged for manual follow-up.
        try:
            def _safe_for_filename(value: str) -> str:
                value = (value or "").strip()
                cleaned = "".join(c for c in value if c.isalnum() or c in "-_")
                return cleaned or "NA"

            date_stamp      = datetime.now().strftime("%d_%m_%y")
            invoice_no_part = _safe_for_filename(inv.get("invoice_number"))
            vendor_code_part = _safe_for_filename(payload.get("vendorName"))
            # FIX: prefix with history_id (guaranteed unique) so two
            # invoices that sanitize to the same string (e.g. "INV/001" and
            # "INV-001" both stripping to "INV001") can never collide and
            # silently overwrite each other's consolidated PDF on disk. The
            # h{id} prefix is stripped back off before it's ever shown
            # inside Contentverse or written to the DMS links Excel --
            # see dms_upload.robot's Generate And Save Document Link --
            # so the client-visible document name is still exactly
            # invoice_vendorcode_date, as requested. Only the physical
            # staging filename (and DB's consolidated_doc_path, and the
            # Excel row used to match it back to this history_id) carries
            # the prefix.
            output_filename = f"h{history_id}_{invoice_no_part}_{vendor_code_part}_{date_stamp}.pdf"

            lr_data = details.get("lr_data") or {}
            consolidated_path = consolidate_documents(
                history_id,
                {"invoice_data": inv, "ewaybill_data": eway, "lr_data": lr_data},
                output_filename=output_filename
            )
            if consolidated_path:
                write_staging_sidecar(
                    history_id, consolidated_path,
                    invoice_number=inv.get("invoice_number", ""),
                    po_number=inv.get("po_number", ""),
                )
                set_dms_status(history_id, "staged", consolidated_path)
                logger.info(
                    f"DMS staged after Gate In — history_id={history_id}: {consolidated_path}"
                )
            else:
                logger.warning(
                    f"DMS consolidation returned None for history_id={history_id} — not staged"
                )
        except Exception as exc:
            logger.error(
                f"DMS consolidation error for history_id={history_id}: {exc}",
                exc_info=True
            )

        # Determine po_flow_type — set in DB by app.py save_gatein before enqueue
        history_rec  = details.get("history") or {}
        po_flow_type = (history_rec.get("po_flow_type") or "truck_with_po").strip()

        # Only enqueue po_fetch for flows that already have a PO number
        if po_flow_type in ("truck_with_po", "hand_with_po", "courier_with_po"):
            gatein_entry = get_gatein_entry(history_id) or {}
            po_number = (
                gatein_entry.get("purchase_order") or
                payload.get("purchaseOrder")       or
                inv.get("po_number")               or
                eway.get("po_number")              or
                ""
            )
            if po_number:
                # v16: po_fetch always runs under the shared spl_rpa/.env
                # SAP login regardless of who triggered the parent Gate In
                # (read-only PO lookup, not an attributable posting) -- no
                # credential propagation here, by explicit client decision.
                # See config/.env comments and execute_po_fetch_sap().
                po_job_id = enqueue_rf_job(
                    history_id, "po_fetch",
                    {"po_number": po_number, "history_id": history_id}
                )
                if po_job_id:
                    logger.info(
                        f"PO fetch enqueued — history_id={history_id} "
                        f"job_id={po_job_id} po={po_number}"
                    )
                else:
                    logger.warning(
                        f"PO fetch already queued for history_id={history_id}"
                    )
            else:
                logger.warning(
                    f"No PO number found for history_id={history_id} "
                    f"po_flow_type={po_flow_type}"
                )
        else:
            # without_po flows: PO will be fetched manually from MIGO 103 screen
            logger.info(
                f"Gate In done — po_flow_type={po_flow_type}, "
                f"skipping auto po_fetch for history_id={history_id}"
            )
            # v18: without_po flows never got a po_fetch job, which used to
            # be the normal trigger point for dms_upload -- so this file's
            # staging used to need triggering directly from here instead.
            # REMOVED (2026-09-03): dms_upload no longer runs per-event at
            # all -- it's a single hourly in-process sweep of the whole
            # staging folder now (see dms_upload_runner.py's
            # start_dms_hourly_scheduler()), so every staged file is picked
            # up regardless of po_flow_type without any special-casing
            # here. Nothing to enqueue.
    else:
        # v20: was silently relying on the raw RF-subprocess log inside
        # rf_runner.py for this -- no clearly-labeled failure line at this
        # level, so a "posted but GIN not captured" case (execute_gate_in_sap
        # already correctly returns success=False for this) was easy to miss
        # in the logs against the success line's "Gate In complete" wording.
        # This is deliberately its own ERROR line with FAILED in it so it
        # reads unambiguously different from the success case.
        logger.error(
            f"Gate In FAILED — history_id={history_id}: {result.get('error')}"
        )
        update_gatein_rf_result(
            history_id, "", status="failed",
            error_message=result.get("error"),
            submitted_by=payload.get("_submitted_by_username")
        )
        # ── Notify admin that Gate In needs manual check ──
        from database.notifications_operations import create_notification
        create_notification(
            history_id=history_id,
            title="Gate In Failed — Manual Check Required",
            message=result.get("error", "Gate In did not capture a GIN from SAP."),
            # v20 FIX: was "ocr_failed" -- a leftover/copy-paste value that
            # has nothing to do with a Gate In posting failure. See
            # database/notifications_operations.py's own create_notification
            # docstring, which documents "gate_in" as the intended type for
            # exactly this case.
            notification_type="gate_in",
            role_target="gate_in"
        )
    return result

# Fix:
def _process_po_fetch(history_id: int, payload: dict) -> dict:
    result = execute_po_fetch_sap(payload)
    if result.get("success"):
        po_items = result.get("po_items", [])
        # FIX (2026-08-21): save_po_line_items()'s return value was never
        # checked -- if the DB write failed for any reason (bad row,
        # connection hiccup, etc.), this function still logged "PO fetch
        # complete" and returned the SAP-side result unchanged
        # (success: True), so complete_rf_job() recorded the job as a
        # success with nothing actually saved to po_line_items. Since
        # po_line_items is the ONLY place item_no (the PO seat number
        # EBELP-based matching depends on) survives between PO Fetch
        # running and MIGO 103 being posted -- often days later, by a
        # different user -- a silent save failure here would surface as a
        # confusing "PO table is empty" on the MIGO 103 tab with no error
        # anywhere pointing back to why. Now genuinely fails the job so
        # it's visible and retriable.
        saved = save_po_line_items(history_id, po_items)
        if not saved:
            logger.error(
                f"PO fetch SAP read succeeded but saving to the database "
                f"failed — history_id={history_id}. PO line items will NOT "
                f"be available on the MIGO 103 tab until this is retried."
            )
            return {
                "success": False,
                "po_items": po_items,
                "error": (
                    "PO Fetch read the line items from SAP successfully, but "
                    "saving them to the database failed. Please retry PO "
                    "Fetch — nothing was posted to SAP, so a retry is safe."
                ),
            }
        fetched_po = (payload.get("po_number") or "").strip()
        if fetched_po:
            update_gatein_purchase_order(history_id, fetched_po)
        logger.info(
            f"PO fetch complete — history_id={history_id} "
            f"{len(po_items)} line(s)."
        )
        if not po_items:
            # SAP returned no lines — log it clearly so user knows
            logger.warning(
                f"PO fetch returned 0 items for history_id={history_id} "
                f"po={payload.get('po_number')} — PO may have no open lines."
            )
    else:
        logger.warning(
            f"PO fetch failed for history_id={history_id}: "
            f"{result.get('error')}"
        )
    # v18: dms_upload used to be enqueued here regardless of whether PO
    # fetch itself succeeded -- Contentverse upload only depends on the PDF
    # already staged at Gate In (see _process_gate_in), not on PO Fetch's
    # own result, so a PO Fetch failure must not also block the DMS link.
    # REMOVED (2026-09-03): dms_upload no longer runs per-event -- it's a
    # single hourly in-process sweep of the whole staging folder now (see
    # dms_upload_runner.py's start_dms_hourly_scheduler()), so this file
    # gets picked up on the next hourly run regardless of PO Fetch's
    # outcome, with no per-call trigger needed here.
    # Return actual success/failure so complete_rf_job records it correctly
    return result


def _process_po_list_fetch(history_id: int, payload: dict) -> dict:
    result = execute_po_list_fetch_sap(payload)
    if result.get("success"):
        logger.info(f"PO list fetch complete — history_id={history_id} {len(result.get('po_list', []))} PO(s).")
    else:
        logger.warning(f"PO list fetch failed — history_id={history_id}: {result.get('error')}")
    return {"success": True, "po_list": result.get("po_list", []), "error": result.get("error")}


def _process_migo_103(history_id: int, payload: dict) -> dict:
    # v17: SAP confirmed posting order between zgatein_update and MIGO 103
    # does not matter, so this no longer runs zgatein_update inline/
    # synchronously before MIGO 103 (v16's design). Instead, for a
    # without_po record, capturing a real PO number here just logs a
    # pending_po_updates row targeted at whoever originally submitted this
    # Gate In (gate_in_entries.submitted_by) -- they trigger the actual
    # zgatein_update job themselves, later, under their own live session
    # (see app.py's /api/pending_po_updates/<id>/run), so it's never
    # attributed to the MIGO 103 submitter. MIGO 103 itself always
    # proceeds immediately regardless -- see execute_migo_103_sap below --
    # its own PO_NUMBER field comes straight from this payload, not from
    # whether the Gate In record has been backfilled yet.
    details      = get_history_details_by_id(history_id)
    inv          = details.get("invoice_data") or {}
    history_rec  = details.get("history") or {}
    po_flow_type = (history_rec.get("po_flow_type") or "truck_with_po").strip()

    if "without_po" in po_flow_type:
        gatein_entry   = get_gatein_entry(history_id) or {}
        gate_in_number = gatein_entry.get("gate_in_number", "")
        po_number = (
            payload.get("purchaseOrder")       or  # actual key sent by migo_103.html's submit payload
            payload.get("migoPoNumber")        or  # same field, sent twice under this alias -- see _doSubmitMigo103()
            payload.get("purchaseOrderNumber") or  # kept as a fallback in case any other caller uses this name
            payload.get("po_number")           or
            history_rec.get("po_number")       or
            inv.get("po_number")               or
            ""
        )
        if gate_in_number and po_number:
            requested_by    = payload.get("_submitted_by_username")
            target_username = gatein_entry.get("submitted_by")
            try:
                upsert_pending_po_update(
                    history_id, po_number, gate_in_number,
                    requested_by, target_username
                )
                # v21: auto-trigger the actual zgatein_update (update_gatein_po)
                # job right here instead of waiting for the original submitter
                # to click "Update PO" on the History page. Safe to call
                # enqueue_rf_job directly (no Flask `session` needed) because
                # update_gatein_po is in FORCE_LOCAL_STEPS (app.py's
                # _enqueue_sap_job) -- it already always runs under the shared
                # spl_rpa/.env credential regardless of who/what submitted it,
                # so there's no credential-attribution change here, just no
                # longer requiring a human to manually click Retry. de-duped
                # by enqueue_rf_job itself (pending/running check), so if the
                # user's own Retry click race-condition-beats this, only one
                # job actually runs -- the pending_po_updates row from
                # upsert_pending_po_update above still logs/tracks it either way.
                po_job_id = enqueue_rf_job(history_id, "update_gatein_po", {
                    "gate_in_number": gate_in_number,
                    "po_number":      po_number,
                    "history_id":     history_id,
                    "_submitted_by_username": "system (auto)",
                })
                if po_job_id:
                    logger.info(
                        f"Auto-triggered update_gatein_po — history_id={history_id} "
                        f"job_id={po_job_id} GIN={gate_in_number} po={po_number}"
                    )
                    notif_message = (
                        f"MIGO 103 captured PO {po_number} for this record -- "
                        f"the Gate In entry (GIN {gate_in_number}) is being "
                        f"updated in SAP automatically. If it fails, it'll show "
                        f"up here again with a Retry option."
                    )
                else:
                    logger.info(
                        f"update_gatein_po already queued/running for "
                        f"history_id={history_id} -- skipped auto-trigger, "
                        f"pending_po_updates row still logged for visibility."
                    )
                    notif_message = (
                        f"MIGO 103 captured PO {po_number} for this record -- "
                        f"the Gate In entry (GIN {gate_in_number}) still needs "
                        f"it backfilled. Update it from the Pending PO Updates "
                        f"panel on the History page."
                    )
                create_notification(
                    history_id=history_id,
                    title="PO Number Ready for Gate In Update",
                    message=notif_message,
                    notification_type="po_update_pending",
                    user_target=target_username,
                    # Fallback broadcast to any gate_in-role user if we
                    # don't know who specifically submitted this Gate In
                    # (record predates submitted_by tracking).
                    role_target=None if target_username else "gate_in",
                )
                logger.info(
                    f"Pending PO update logged — history_id={history_id} "
                    f"GIN={gate_in_number} po={po_number} target={target_username!r}"
                )
            except Exception as e:
                # Best-effort -- never let this block MIGO 103's own posting.
                logger.error(
                    f"Failed to log pending PO update for history_id={history_id}: {e}",
                    exc_info=True
                )
        else:
            logger.warning(
                f"Pending PO update NOT logged — history_id={history_id} "
                f"gate_in_number={gate_in_number!r} po_number={po_number!r}"
            )

    result = execute_migo_103_sap(payload)
    if result.get("success"):
        mat_doc = result["material_doc_number"]
        update_migo_103_rf_result(history_id, mat_doc, status="success")
        update_history_step(history_id, "migo_103", generated_number=mat_doc)

        send_migo_103_notification(
            material_doc_number=mat_doc,
            history_id=history_id,
            invoice_number=inv.get("invoice_number")
        )
        logger.info(f"MIGO 103 complete — history_id={history_id} MatDoc={mat_doc}")

        # Per-user "your posting finished" bell entry (history). The live toast
        # is shown in the submitter's own browser by static/js/job_watcher.js.
        _after_posting_cleanup(history_id, "migo_103")
        _notify_submitter(
            history_id, payload,
            title="MIGO 103 Posted",
            message=f"Inv {inv.get('invoice_number') or history_id} — Material Doc {mat_doc}",
            notification_type="migo_103",
        )

        # PDF consolidation + DMS staging never happens here. v14 ran it
        # right after OCR (folder_watcher.py._process_batch()); v16 moved
        # it again, to right after Gate In posts successfully (see
        # _process_gate_in() above), so the consolidated filename can
        # include the vendor code -- not known until Gate In. See
        # doc_consolidator.py's docstring for the full history. Left
        # deliberately NOT re-run here even as a backstop, to avoid
        # double-consolidating (and overwriting) a file dms_upload.robot
        # may have already picked up by the time MIGO 103 completes.

        # v18: separate follow-up job, not embedded in this posting --
        # a DMS-link failure must never be able to make MIGO 103's own
        # result (already recorded above) look failed.
        _enqueue_link_attach(
            history_id, "migo103_link", mat_doc, update_migo103_link_result
        )
    else:
        # v20: MIGO 103 had no equivalent of Gate In's clearly-labeled
        # failure log line or failure notification at all -- a failed
        # posting was recorded correctly in the DB (migo_103_rf_status=
        # 'failed', history.migo_103 stays 0, so the button/status badge
        # correctly never shows green "Done" for it), but nothing
        # surfaced it the way Gate In's failure does. Added both, matching
        # Gate In's pattern.
        logger.error(
            f"MIGO 103 FAILED — history_id={history_id}: {result.get('error')}"
        )
        update_migo_103_rf_result(history_id, "", status="failed", error_message=result.get("error"))
        # Goes to the user who clicked Post (they are the one who must retry);
        # only if that is unknown does it fall back to the old role-wide alert.
        _notify_submitter(
            history_id, payload,
            title="MIGO 103 Failed — Manual Check Required",
            message=result.get(
                "error",
                "MIGO 103 NOT done — SAP posting failed. Please check manually and try again."
            ),
            notification_type="migo_103",
            fallback_role="migo_103",
        )
    return result


def _process_migo_103_reversal(history_id: int, payload: dict) -> dict:
    """
    ADDED (2026-08-21): reverses an already-posted MIGO 103 document (SAP
    action A03, via migo_reversal.robot -- a REAL, final SAP posting, not
    a dry run). This creates a NEW SAP document that references the
    original -- history.migo_103 / material_doc_number are deliberately
    left untouched here (see mark_migo_103_reversed's own docstring).
    Once recorded, MIGO 105/MIRO are blocked for this record going forward
    (see app.py's _check_step_allowed).
    """
    result = execute_migo_103_reversal_sap(payload)
    original_mat_doc = payload.get("material_doc_number")

    if result.get("success"):
        reversal_doc_number = result.get("reversal_doc_number")
        reversed_by = payload.get("_submitted_by_username")
        mark_migo_103_reversed(history_id, reversal_doc_number, reversed_by)
        logger.info(
            f"MIGO 103 reversed — history_id={history_id} "
            f"original_matdoc={original_mat_doc} reversal_doc={reversal_doc_number}"
        )

        # ADDED (client request, 2026-08-26): previously a reversed record
        # stayed permanently blocked from a fresh MIGO 103 until a
        # SuperAdmin manually clicked "Reset MIGO 103" in the admin panel
        # (app.py's _check_step_allowed blocks re-posting migo_103 while
        # history.migo_103 is still true, and blocks migo_105/miro while
        # migo_103_reversed is true -- see that function's comments).
        # Client wants this immediate and automatic: the moment a reversal
        # succeeds, the record should be postable again right away, no
        # manual admin step. reset_migo_103_step is the exact same
        # clean-slate logic the manual admin action already used (clears
        # history.migo_103/material_doc_number/migo_103_reversed* together,
        # resets migo_entries, drops any stale queued migo_103 job) --
        # reused here as-is rather than duplicating that logic. Client has
        # explicitly confirmed the old material doc / reversal doc numbers
        # do not need to be preserved anywhere after this.
        reset_ok = reset_migo_103_step(history_id, performed_by=reversed_by or "system (auto-reversal)")
        if reset_ok:
            logger.info(
                f"MIGO 103 auto-reset after reversal — history_id={history_id} "
                "is postable again immediately."
            )
        else:
            logger.error(
                f"MIGO 103 auto-reset FAILED after reversal — history_id={history_id}. "
                "Record may still show as blocked; use the admin panel's manual "
                "Reset MIGO 103 action as a fallback."
            )

        create_notification(
            history_id=history_id,
            title="MIGO 103 Reversed",
            message=(
                f"MIGO 103 (material doc {original_mat_doc}) was reversed in SAP"
                + (f" — new document {reversal_doc_number}" if reversal_doc_number else "")
                + ". MIGO 103 can now be posted again for this record; "
                + "MIGO 105 and MIRO stay blocked until it is."
            ),
            notification_type="migo_103_reversal",
            role_target="migo_103",
        )
    else:
        logger.error(
            f"MIGO 103 REVERSAL FAILED — history_id={history_id}: {result.get('error')}"
        )
        create_notification(
            history_id=history_id,
            title="MIGO 103 Reversal Failed — Manual Check Required",
            message=result.get(
                "error",
                "MIGO Reversal NOT done — SAP posting failed. Please check manually and try again."
            ),
            notification_type="migo_103_reversal",
            role_target="migo_103",
        )
    return result


# ADDED (2026-10-14, client request): MIGO 101 / MIGO 105 reversals -- same
# flow as _process_migo_103_reversal above (same bot, SAP action A03; record
# the reversal; auto-reset the step so it is postable again immediately;
# notify), written once and parameterised so 101 and 105 cannot drift apart.
# The 103 handler above is left exactly as it was.
def _process_step_reversal(history_id: int, payload: dict, *, step: str, label: str,
                           doc_column: str, execute_fn, mark_fn, reset_fn) -> dict:
    original_doc = str(payload.get("material_doc_number") or "").strip()

    # OWN-DOCUMENT GUARD: the number queued must still be exactly this
    # record's own document for THIS step. Catches any mix-up (wrong column
    # read upstream, or the record changed while the job sat in the queue)
    # BEFORE anything is sent to SAP.
    rec = get_history_by_id(history_id) or {}
    own_doc = str(rec.get(doc_column) or "").strip()
    if not original_doc or original_doc != own_doc:
        err = (
            f"{label} Reversal NOT run -- the document queued ({original_doc or 'none'}) "
            f"does not match this record's own {label} document ({own_doc or 'none'}). "
            "Nothing was sent to SAP."
        )
        logger.error(f"{label} reversal blocked — history_id={history_id}: {err}")
        create_notification(
            history_id=history_id,
            title=f"{label} Reversal Not Run — Document Mismatch",
            message=err,
            notification_type=f"{step}_reversal",
            role_target=step,
        )
        return {"success": False, "error": err}

    result = execute_fn(payload)

    if result.get("success"):
        reversal_doc_number = result.get("reversal_doc_number")
        reversed_by = payload.get("_submitted_by_username")
        mark_fn(history_id, reversal_doc_number, reversed_by)
        logger.info(
            f"{label} reversed — history_id={history_id} "
            f"original_matdoc={original_doc} reversal_doc={reversal_doc_number}"
        )

        reset_ok = reset_fn(history_id, performed_by=reversed_by or "system (auto-reversal)")
        if reset_ok:
            logger.info(
                f"{label} auto-reset after reversal — history_id={history_id} "
                "is postable again immediately."
            )
        else:
            logger.error(
                f"{label} auto-reset FAILED after reversal — history_id={history_id}. "
                f"Record may still show as blocked; use the admin panel's manual "
                f"Reset {label} action as a fallback."
            )

        create_notification(
            history_id=history_id,
            title=f"{label} Reversed",
            message=(
                f"{label} (material doc {original_doc}) was reversed in SAP"
                + (f" — new document {reversal_doc_number}" if reversal_doc_number else "")
                + f". {label} can now be posted again for this record."
            ),
            notification_type=f"{step}_reversal",
            role_target=step,
        )
    else:
        logger.error(
            f"{label} REVERSAL FAILED — history_id={history_id}: {result.get('error')}"
        )
        create_notification(
            history_id=history_id,
            title=f"{label} Reversal Failed — Manual Check Required",
            message=result.get(
                "error",
                f"{label} Reversal NOT done — SAP posting failed. Please check manually and try again."
            ),
            notification_type=f"{step}_reversal",
            role_target=step,
        )
    return result


def _process_migo_101_reversal(history_id: int, payload: dict) -> dict:
    return _process_step_reversal(
        history_id, payload,
        step="migo_101", label="MIGO 101", doc_column="migo_101_doc_number",
        execute_fn=execute_migo_101_reversal_sap,
        mark_fn=mark_migo_101_reversed, reset_fn=reset_migo_101_step,
    )


def _process_migo_105_reversal(history_id: int, payload: dict) -> dict:
    return _process_step_reversal(
        history_id, payload,
        step="migo_105", label="MIGO 105", doc_column="migo_105_doc_number",
        execute_fn=execute_migo_105_reversal_sap,
        mark_fn=mark_migo_105_reversed, reset_fn=reset_migo_105_step,
    )


def _finish_split_run(run_id, result: dict) -> None:
    """MIGO 105 split batch: writes what the bot answered into the audit row that
    /api/run_migo_105_split created. Best effort -- never allowed to disturb the job."""
    try:
        from database.migo_split_operations import finish_run
        ok = bool(result.get("success"))
        finish_run(
            run_id,
            result.get("split_outcome") or ("posted" if ok else "failed"),
            (result.get("miro_doc_number") or "") if ok else "",
            result.get("split_messages") or {},
            "" if ok else (result.get("error") or ""),
        )
    except Exception as e:
        logger.warning(f"_finish_split_run failed (non-fatal) run_id={run_id}: {e}")


def _notify_105(history_id, payload, ok, doc="", error="", inv_no="", check_only=False):
    """Bell entry for the ONE user who clicked Post on MIGO 105 (normal and split),
    the same pattern MIGO 103 uses: posted / failed. A split Check-only run posts
    nothing, so it gets its own wording instead of 'Failed'. Best-effort -- must
    never disturb the job itself."""
    try:
        if not inv_no:
            try:
                d = get_history_details_by_id(history_id) or {}
                inv_no = (d.get("invoice_data") or {}).get("invoice_number") or ""
            except Exception:
                inv_no = ""
        label = f"Inv {inv_no or history_id}"
        if ok:
            _notify_submitter(
                history_id, payload,
                title="MIGO 105 Posted",
                message=(f"{label} — MIGO 105 Doc {doc}" if doc else f"{label} — MIGO 105 posted"),
                notification_type="migo_105",
            )
        elif check_only:
            _notify_submitter(
                history_id, payload,
                title="MIGO 105 Check only — nothing posted",
                message=f"{label} — {error or 'SAP check finished; nothing was posted.'}",
                notification_type="migo_105",
            )
        else:
            _notify_submitter(
                history_id, payload,
                title="MIGO 105 Failed — Manual Check Required",
                message=f"{label} — " + (error or "MIGO 105 NOT done — SAP posting failed. Please check manually and try again."),
                notification_type="migo_105",
                fallback_role="migo_105",
            )
    except Exception as e:
        logger.warning(f"_notify_105 failed (non-fatal) history_id={history_id}: {e}")


def _process_migo_105(history_id: int, payload: dict) -> dict:
    """
    Inject material_doc_number AND items_data (with per-line batches) into payload
    before sending to rf_runner. This is what enables the per-line batch flow.
    """
    migo_entry = get_migo_entry(history_id)
    if not migo_entry:
        logger.error(f"MIGO 105 — no migo entry for history_id={history_id}")
        update_migo_105_rf_result(history_id, status="failed", error_message="No MIGO entry found")
        _notify_105(history_id, payload, False, error="No MIGO entry found for this record.")
        return {"success": False, "error": "No MIGO entry found"}

    mat_doc = (
        payload.get("material_doc_number_override") or  # user edited
        migo_entry.get("material_doc_number", "") or    # from DB
        ""
    )
    if not mat_doc:
        logger.error(f"MIGO 105 — material_doc_number empty for history_id={history_id}")
        update_migo_105_rf_result(history_id, status="failed", error_message="No material doc from MIGO 103")
        _notify_105(history_id, payload, False, error="No material document number from MIGO 103.")
        return {"success": False, "error": "No material doc number from MIGO 103"}

    # Inject mat_doc and items_data into payload before sending to bot
    payload["material_doc_number"] = mat_doc
    payload["items_data"] = migo_entry.get("items_data") or []
    logger.info(f"MIGO 105 — using mat_doc={mat_doc} with {len(payload['items_data'])} line(s)")

    result = execute_migo_105_sap(payload)
    if payload.get("split_run_id"):
        _finish_split_run(payload["split_run_id"], result)
    if result.get("success"):
        migo_105_doc = result.get("miro_doc_number", "")
        update_migo_105_rf_result(history_id, status="success")
        update_history_step(history_id, "migo_105", generated_number=migo_105_doc or None)

        details = get_history_details_by_id(history_id)
        inv = details.get("invoice_data") or {}
        send_migo_105_notification(
            history_id=history_id,
            invoice_number=inv.get("invoice_number"),
            migo_105_doc=migo_105_doc
        )
        logger.info(f"MIGO 105 complete — history_id={history_id} doc={migo_105_doc}")
        _after_posting_cleanup(history_id, "migo_105")   # drop everyone's unposted 105 drafts for this record
        _after_posting_cleanup(history_id, "migo_105_split")   # ... and the split form's drafts
        _notify_105(history_id, payload, True, doc=migo_105_doc, inv_no=inv.get("invoice_number") or "")

        # FIX: was passing mat_doc here -- MIGO 103's material document
        # number (the one this MIGO 105 posting was made AGAINST, resolved
        # earlier in this function purely as SAP posting input). That meant
        # migo105_link was attaching the Contentverse link to the WRONG SAP
        # document. migo105_link must use migo_105_doc -- the number THIS
        # posting just generated (already stored correctly above via
        # update_history_step(..., "migo_105", generated_number=migo_105_doc))
        # -- since that's the actual MIGO 105 document the link belongs on.
        if migo_105_doc:
            _enqueue_link_attach(
                history_id, "migo105_link", migo_105_doc, update_migo105_link_result
            )
        else:
            logger.warning(
                f"migo105_link NOT enqueued for history_id={history_id} — "
                "MIGO 105 posted successfully but no document number was captured."
            )
            update_migo105_link_result(
                history_id, "failed",
                error_message="No migo_105_doc_number available (not captured from SAP result)."
            )
    else:
        update_migo_105_rf_result(history_id, status="failed", error_message=result.get("error"))
        _notify_105(history_id, payload, False, error=result.get("error") or "",
                    check_only=(result.get("split_outcome") == "check_only"))
    return result


def _process_migo_101(history_id: int, payload: dict) -> dict:
    """
    MIGO 101 -- Goods Receipt against an Outbound Delivery. Mirrors
    _process_migo_103's shape (execute_migo_101_sap is called with the
    raw queued payload directly, same as execute_migo_103_sap -- both
    read items_data straight off it, no re-fetch from migo_entries the
    way _process_migo_105 does, since 101 -- like 103 -- does its own
    matching and already saved the confirmed items to migo_entries
    BEFORE this job was enqueued, via app.py's run_migo_101() ->
    save_migo_101_fields()).

    ADDED (2026-09-17): migo101_link DMS-link-attach follow-up job (the way
    migo103_link/migo105_link run after their own postings) and a success
    notification (the way send_migo_103_notification/send_migo_105_notification
    fire) are now wired in, same shape as MIGO 103's own success path --
    client confirmed a straightforward port is what's wanted, no separate
    "print bot" requirements needed after all. The failure notification
    below already existed, matching every other posting step's "something
    needs manual attention" pattern.
    """
    result = execute_migo_101_sap(payload)
    if result.get("success"):
        mat_doc = result.get("migo_101_doc_number")
        update_migo_101_rf_result(history_id, status="success")
        update_history_step(history_id, "migo_101", generated_number=mat_doc or None)

        details = get_history_details_by_id(history_id)
        inv = details.get("invoice_data") or {}
        send_migo_101_notification(
            material_doc_number=mat_doc,
            history_id=history_id,
            invoice_number=inv.get("invoice_number")
        )
        logger.info(f"MIGO 101 complete — history_id={history_id} MatDoc={mat_doc}")

        # v18-style separate follow-up job, not embedded in this posting --
        # a DMS-link failure must never be able to make MIGO 101's own
        # result (already recorded above) look failed. Same
        # skipped_no_link / catch-up handling as migo103_link/migo105_link
        # (see _enqueue_link_attach and services/dms_links_import.py).
        _enqueue_link_attach(
            history_id, "migo101_link", mat_doc, update_migo101_link_result
        )
    else:
        logger.error(
            f"MIGO 101 FAILED — history_id={history_id}: {result.get('error')}"
        )
        update_migo_101_rf_result(history_id, status="failed", error_message=result.get("error"))
        from database.notifications_operations import create_notification
        create_notification(
            history_id=history_id,
            title="MIGO 101 Failed — Manual Check Required",
            message=result.get(
                "error",
                "MIGO 101 NOT done — SAP posting failed. Please check manually and try again."
            ),
            notification_type="migo_101",
            role_target="migo_101"
        )
    return result


def _process_miro(history_id: int, payload: dict) -> dict:
    result = execute_miro_sap(payload)
    if result.get("success"):
        fi_doc = result.get("fi_doc_number", "")
        update_miro_rf_result(history_id, status="success")
        update_history_step(history_id, "miro", generated_number=fi_doc or None)
        details = get_history_details_by_id(history_id)
        inv = details.get("invoice_data") or {}
        send_miro_completion_notification(
            history_id=history_id,
            invoice_number=inv.get("invoice_number"),
            po_number=inv.get("po_number"),
            fi_doc_number=fi_doc
        )
        logger.info(f"MIRO complete — history_id={history_id} FI_DOC={fi_doc}")

        # FIX: was reading migo_entries.material_doc_number here -- that
        # column is MIGO 103's document number (schema.sql documents it as
        # "shared, pre-filled from 103 result", kept there only so MIGO
        # 105's own posting has something to reference as input). miro_link
        # needs MIGO 105's own document number instead
        # (history.migo_105_doc_number, written by this same worker's
        # _process_migo_105 above) -- MIRO's flow continues from MIGO 105,
        # not MIGO 103, so that's the document the link belongs on.
        # details was already fetched a few lines up for the notification
        # call, so this reuses it rather than a fresh migo_entries lookup.
        history_rec = details.get("history") or {}
        mat_doc = history_rec.get("migo_105_doc_number", "")
        if mat_doc:
            _enqueue_link_attach(
                history_id, "miro_link", mat_doc, update_miro_link_result
            )
        else:
            logger.warning(
                f"miro_link NOT enqueued for history_id={history_id} — "
                "no migo_105_doc_number found in history (MIGO 105 result missing)."
            )
            update_miro_link_result(
                history_id, "failed",
                error_message="No migo_105_doc_number available (MIGO 105 result missing)."
            )
    else:
        update_miro_rf_result(history_id, status="failed", error_message=result.get("error"))
    return result


def _enqueue_link_attach(history_id: int, step: str, material_doc_number: str, update_result_fn) -> None:
    """
    v18: shared enqueue logic for migo103_link / migo105_link / miro_link.

    Looks up the Contentverse link for this history_id right now. If it's
    already there, enqueue the attach job immediately. If it isn't there
    yet, mark this step 'skipped_no_link' rather than failing or blocking
    anything -- the posting step that called this has already recorded its
    own success and must not be affected either way.

    UPDATED (2026-09-03): DMS upload now runs on an hourly in-process
    cadence (dms_upload_runner.py's start_dms_hourly_scheduler()) instead
    of immediately after every gate_in/po_fetch -- so "link not there yet"
    is now the ORDINARY case for any MIGO 103/105/MIRO posted less than an
    hour after its Gate In, not a rare race. That's fine: the backfill
    mechanism below already exists for exactly this, it just used to
    handle a rare edge case and now handles the common one.

    services/dms_links_import.py's run_dms_links_import() is the other
    half of this: when a link lands late, it checks for any of these three
    steps sitting in 'skipped_no_link' for that history_id and enqueues
    them then -- same "whichever event happens second" resolution already
    used for pending_po_updates (see database/pending_po_operations.py).
    """
    try:
        link = get_dms_document_link(history_id)
        if not link:
            logger.info(
                f"{step} skipped for history_id={history_id} — no DMS link yet "
                "(will be caught up by dms_links_import.py once it lands)."
            )
            update_result_fn(history_id, "skipped_no_link")
            return

        job_id = enqueue_rf_job(
            history_id, step,
            {
                "history_id": history_id,
                "material_doc_number": material_doc_number,
                "document_link": link,
            }
        )
        if job_id:
            logger.info(f"{step} enqueued — history_id={history_id} job_id={job_id}")
        else:
            logger.info(f"{step} already queued for history_id={history_id}")
    except Exception as e:
        # Best-effort -- must never affect the posting step that just succeeded.
        logger.error(f"Failed to enqueue {step} for history_id={history_id}: {e}", exc_info=True)



def _process_update_gatein_po(history_id: int, payload: dict) -> dict:
    """
    Update the SAP Gate In entry with the fetched PO number.

    v17: no longer called synchronously from _process_migo_103. Enqueued
    as its own standalone job, either auto-triggered from _process_migo_103
    (v21, see above -- "system (auto)") when MIGO 103 captures a PO number
    for a without_po record, or manually via app.py's
    /api/pending_po_updates/<id>/run route if the auto-trigger already
    failed once and the original submitter clicks Retry.

    v20 correction: update_gatein_po is in FORCE_LOCAL_STEPS
    (app.py's _enqueue_sap_job), so this always runs under the shared
    spl_rpa/.env credential -- NOT "the calling user's own live session"
    as earlier revisions of this docstring claimed. That distinction no
    longer applies to this step regardless of whether it's the v21
    auto-trigger or a manual Retry click.

    On success, also writes po_number back to history.po_number and marks
    the corresponding pending_po_updates row resolved either way. On
    failure, also raises a notification (v21) since a failed auto-trigger
    is no longer witnessed live by anyone -- previously only the manual
    Retry path had a human watching for the result.
    """
    result = execute_update_gatein_po_sap(payload)
    po_number      = payload.get("po_number", "")
    gate_in_number = payload.get("gate_in_number", "")
    resolved_by    = payload.get("_submitted_by_username")

    if result.get("success"):
        # Persist the resolved PO number into history for display / downstream steps
        try:
            from database.connection import get_connection
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE history SET po_number = %s, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = %s AND (po_number IS NULL OR po_number = '' OR po_number = 'NA')",
                        (po_number, history_id)
                    )
                conn.commit()
            logger.info(
                f"update_gatein_po done — history_id={history_id} "
                f"GIN={gate_in_number} po={po_number}"
            )
        except Exception as e:
            logger.error(
                f"update_gatein_po: failed to update history.po_number "
                f"for history_id={history_id}: {e}",
                exc_info=True
            )
        mark_pending_po_resolved(history_id, True, resolved_by=resolved_by)
    else:
        logger.warning(
            f"update_gatein_po did not succeed for history_id={history_id}: "
            f"{result.get('error')}"
        )
        mark_pending_po_resolved(
            history_id, False, resolved_by=resolved_by,
            error_message=result.get("error")
        )
        # v21: the auto-trigger runs unattended (no human clicked a button
        # and is watching for the result), so a failure needs its own
        # notification -- otherwise it silently disappears back into
        # "pending" with nothing telling the original submitter it already
        # tried and failed once.
        try:
            from database.gate_in_operations import get_gatein_entry as _get_gatein_entry
            gatein_entry    = _get_gatein_entry(history_id) or {}
            target_username = gatein_entry.get("submitted_by")
            create_notification(
                history_id=history_id,
                title="PO Update Failed — Retry Needed",
                message=(
                    f"Automatic SAP update for PO {po_number} on Gate In "
                    f"{gate_in_number} did not succeed. Retry it from the "
                    f"Pending PO Updates panel on the History page."
                ),
                notification_type="po_update_pending",
                user_target=target_username,
                role_target=None if target_username else "gate_in",
            )
        except Exception as notif_err:
            logger.error(
                f"Failed to create po_update failure notification for "
                f"history_id={history_id}: {notif_err}"
            )
    return result


def _process_migo103_link(history_id: int, payload: dict) -> dict:
    """
    v18: attaches the DMS Contentverse link inside SAP against the MIGO
    103 material document. Always runs as its own job, always after
    MIGO 103's own posting has already succeeded and been recorded (see
    _enqueue_link_attach, called from _process_migo_103) -- this handler
    can fail freely without touching MIGO 103's own already-recorded result.
    """
    result = execute_migo103_link_sap(payload)
    if result.get("success"):
        update_migo103_link_result(history_id, "success")
        logger.info(f"migo103_link complete — history_id={history_id}")
    else:
        update_migo103_link_result(history_id, "failed", error_message=result.get("error"))
        logger.warning(f"migo103_link failed for history_id={history_id}: {result.get('error')}")
    return result


def _process_migo105_link(history_id: int, payload: dict) -> dict:
    """Same shape as _process_migo103_link, for the MIGO 105 follow-up job."""
    result = execute_migo105_link_sap(payload)
    if result.get("success"):
        update_migo105_link_result(history_id, "success")
        logger.info(f"migo105_link complete — history_id={history_id}")
    else:
        update_migo105_link_result(history_id, "failed", error_message=result.get("error"))
        logger.warning(f"migo105_link failed for history_id={history_id}: {result.get('error')}")
    return result


def _process_migo101_link(history_id: int, payload: dict) -> dict:
    """Same shape as _process_migo103_link, for the MIGO 101 follow-up job."""
    result = execute_migo101_link_sap(payload)
    if result.get("success"):
        update_migo101_link_result(history_id, "success")
        logger.info(f"migo101_link complete — history_id={history_id}")
    else:
        update_migo101_link_result(history_id, "failed", error_message=result.get("error"))
        logger.warning(f"migo101_link failed for history_id={history_id}: {result.get('error')}")
    return result


def _process_miro_link(history_id: int, payload: dict) -> dict:
    """Same shape as _process_migo103_link, for the MIRO follow-up job."""
    result = execute_miro_link_sap(payload)
    if result.get("success"):
        update_miro_link_result(history_id, "success")
        logger.info(f"miro_link complete — history_id={history_id}")
    else:
        update_miro_link_result(history_id, "failed", error_message=result.get("error"))
        logger.warning(f"miro_link failed for history_id={history_id}: {result.get('error')}")
    return result


def _run_zgrn_print(history_id: int, payload: dict) -> dict:
    """
    ADDED (2026-08-14): MIGO 103 tab's "Print" button -- runs zgrn.robot
    (always spl_rpa, see execute_zgrn_print_sap's own docstring) to print
    the posted MIGO document's GR Certificate (+ Certificate of Goods
    Delivery, if print_twice) to PDF, then copies whatever files it
    produced from config.ZGRN_PRINT_FOLDER (the bot machine's local print
    output) into UPLOAD_FOLDER so the app can serve them for viewing --
    same copy-then-attach pattern folder_watcher.py/_run_ocr_and_save
    already use for every other document type.

    Attached via history_extras (doc_type='zgrn_grn' / 'zgrn_cgd') rather
    than a new table -- same "at most one per record" reasoning as
    "others" (see _attach_others_document in app.py): a re-run of Print
    should REPLACE the previous PDF(s) for this record, not pile up
    duplicates, so any existing zgrn_grn/zgrn_cgd row (and its now-stale
    file under UPLOAD_FOLDER) is removed first.
    """
    result = execute_zgrn_print_sap(payload)
    if not result.get("success"):
        logger.warning(f"zgrn_print failed for history_id={history_id}: {result.get('error')}")
        return result

    files = result.get("files") or {}
    attached = []
    # ADDED (2026-08-14): collect filename/view_url per attached doc so the
    # frontend can build "View" links straight from this handler's return
    # value -- complete_rf_job() persists whatever dict we return here into
    # rf_queue.result, and /api/queue_status/<job_id> (get_job_status())
    # returns that column as-is, so no extra lookup endpoint is needed.
    attached_files = []
    for doc_type, src_path in (("zgrn_grn", files.get("grn")), ("zgrn_cgd", files.get("cgd"))):
        if not src_path or not os.path.isfile(src_path):
            continue
        try:
            # Replace, never accumulate -- delete any prior file(s) of this
            # doc_type for this record before attaching the new one.
            old_filenames = delete_history_extras_by_doctype(history_id, doc_type)
            for old_filename in old_filenames:
                try:
                    old_path = os.path.join(config.UPLOAD_FOLDER, old_filename)
                    if os.path.isfile(old_path):
                        os.remove(old_path)
                except Exception as e:
                    logger.warning(f"Could not remove superseded {doc_type} file {old_filename!r}: {e}")

            original_filename = os.path.basename(src_path)
            safe_name = f"h{history_id}_{original_filename}"
            os.makedirs(config.UPLOAD_FOLDER, exist_ok=True)
            shutil.copy2(src_path, os.path.join(config.UPLOAD_FOLDER, safe_name))
            add_history_extra(history_id, safe_name, original_filename, doc_type=doc_type)
            attached.append(doc_type)
            attached_files.append({
                "doc_type": doc_type,
                "label": "GR Certificate" if doc_type == "zgrn_grn" else "Certificate of Goods Delivery",
                "filename": safe_name,
                "original_filename": original_filename,
                # /view_document/<doctype>/<filename> is a generic existing
                # route (app.py) -- doctype in the URL isn't even used to
                # filter, _find_file() matches by filename alone -- so this
                # is reusable as-is, no new view route needed.
                "view_url": f"/view_document/{doc_type}/{safe_name}",
            })
        except Exception as e:
            logger.error(f"Failed to attach {doc_type} for history_id={history_id}: {e}", exc_info=True)

    if not attached:
        # execute_zgrn_print_sap() already verified the file(s) existed on
        # the bot machine right after the robot ran -- getting here means
        # something failed purely on the copy-into-the-app side (disk
        # full, permissions, etc.), not that the print itself failed.
        logger.error(f"zgrn_print for history_id={history_id}: robot succeeded but nothing could be attached.")
        return {"success": False, "error": "ZGRN print succeeded in SAP but the PDF(s) could not be attached to this record. Check server logs."}

    logger.info(f"zgrn_print complete — history_id={history_id} attached={attached}")
    return {"success": True, "error": None, "files": attached_files}


def _process_zgrn_print(history_id: int, payload: dict) -> dict:
    """
    Runs the Print job (_run_zgrn_print above, unchanged) and then drops a
    bell entry for the user who clicked Print, so they still find out when
    they have moved on to another invoice. The live toast is shown by
    static/js/job_watcher.js. Notification is best-effort and can never
    change the job's own result.
    """
    result = _run_zgrn_print(history_id, payload)
    try:
        inv_no = ""
        try:
            inv_no = ((get_history_details_by_id(history_id) or {}).get("invoice_data") or {}).get("invoice_number") or ""
        except Exception:
            inv_no = ""
        label = f"Inv {inv_no}" if inv_no else f"Record #{history_id}"
        if result.get("success"):
            names = ", ".join(f.get("label", "") for f in (result.get("files") or []) if f.get("label"))
            _notify_submitter(
                history_id, payload,
                title="Print Ready",
                message=f"{label} — {names or 'certificate'} ready to view",
                notification_type="migo_103",
            )
        else:
            err = str(result.get("error") or "Print failed.")
            _notify_submitter(
                history_id, payload,
                title="Print Failed",
                message=f"{label} — {err[:240]}",
                notification_type="migo_103",
            )
    except Exception as e:
        logger.warning(f"zgrn_print notification failed (non-fatal) history_id={history_id}: {e}")
    return result


# _process_dms_upload REMOVED (2026-08-14): dms_upload no longer runs as an
# rf_queue step at all. Nothing polls a job_id for this; outcome is logs +
# this record's own dms_status.
# UPDATED (2026-09-03): the v18 per-event trigger (_enqueue_dms_upload(),
# called from _process_gate_in/_process_po_fetch on every completion) is
# also removed now -- dms_upload_runner.py's run_dms_upload() runs on a
# single hourly in-process cadence instead (start_dms_hourly_scheduler(),
# started from app.py). See that module's docstring for the full
# reasoning.


STEP_HANDLERS = {
    "gate_in":            _process_gate_in,
    "po_fetch":           _process_po_fetch,
    "po_list_fetch":      _process_po_list_fetch,
    "migo_103":           _process_migo_103,
    "migo_103_reversal":  _process_migo_103_reversal,
    "migo_101_reversal":  _process_migo_101_reversal,
    "migo_105_reversal":  _process_migo_105_reversal,
    "migo_105":           _process_migo_105,
    "migo_101":           _process_migo_101,
    "miro":               _process_miro,
    "update_gatein_po":   _process_update_gatein_po,
    "migo103_link":       _process_migo103_link,
    "migo105_link":       _process_migo105_link,
    "migo101_link":       _process_migo101_link,
    "miro_link":          _process_miro_link,
    "zgrn_print":         _process_zgrn_print,
}


def _resolve_job_bucket(job_id, payload: dict):
    """Returns (bucket_key, error_message). bucket_key is either the LDAP
    user's own username (their personal concurrency bucket) or the
    _SPL_RPA_BUCKET sentinel for the shared service account -- mirrors the
    exact credential-resolution logic that used to live inline in the old
    single-job loop. error_message is set (bucket_key is meaningless) only
    when an LDAP job's credential was lost to an app restart while it sat
    queued (see credential_cache.py's module docstring) -- that job must
    fail cleanly here, before ever being dispatched, exactly as before.
    get_job_credential() is a plain read (never consumes/pops the entry --
    see credential_cache.py), so calling it here and again inside
    _execute_job is safe and returns the same value both times."""
    cred = get_job_credential(job_id)
    if cred:
        return cred[0], None
    if payload.get("_submitted_by_auth_type") == "ldap":
        return None, (
            "SAP credential unavailable (the app restarted while this "
            "job was queued). Please resubmit — no fallback to the "
            "shared account is used for LDAP-authenticated jobs."
        )
    return _SPL_RPA_BUCKET, None


def _cap_for_bucket(bucket: str) -> int:
    """Each bucket (spl_rpa, or one specific person's own SAP username) has
    its OWN independent cap -- this never compares against or shares
    capacity with any other bucket. spl_rpa's pool is sized larger (6)
    because every user's shared/backend jobs funnel through it; every
    other bucket is one real person's own login, capped smaller (4,
    raise via MAX_CONCURRENT_PER_LDAP_USER in .env as observation
    supports it)."""
    return config.MAX_CONCURRENT_SPL_RPA if bucket == _SPL_RPA_BUCKET else config.MAX_CONCURRENT_PER_LDAP_USER


def _execute_job(job: dict) -> None:
    """Runs one already-claimed job to completion and records the result.
    Safe to call from any thread -- each job only ever touches its own
    row/payload/credential, and complete_rf_job/clear_job_credential are
    each keyed by this job's own id."""
    job_id     = job["id"]
    history_id = job["history_id"]
    step       = job["step"]
    payload    = job["payload"]

    # ADDED (2026-08-21): guarantees every execute_*_sap() call in
    # rf_runner.py can rely on data.get("history_id") being present
    # -- used to segregate RF logs per record (_run_rf_script's
    # output_dir). Previously only some handlers bothered to set
    # this key in their own payload before calling execute_*_sap;
    # setting it once, centrally, here means it's never missing
    # regardless of which handler runs. Never overwrites a
    # differing value if one's already there (shouldn't happen --
    # this IS that job's own history_id -- but never second-guess
    # data a handler deliberately set).
    payload.setdefault("history_id", history_id)

    _job_t0 = time.time()
    logger.info(
        f"Worker processing job_id={job_id} history_id={history_id} "
        f"step={step} (SAP bucket: {job.get('_sap_bucket')})"
    )

    handler = STEP_HANDLERS.get(step)
    if not handler:
        logger.error(f"No handler for step '{step}' — job_id={job_id}")
        complete_rf_job(job_id, False, {"error": f"Unknown step: {step}"})
        return

    # v16: attach this job's per-user SAP credential (LDAP users only --
    # see credential_cache.py + app.py's _enqueue_sap_job). The
    # error/restart case was already handled by _resolve_job_bucket()
    # before this job was ever dispatched to a thread -- reaching here
    # means either cred exists, or this is a normal shared-account job.
    cred = get_job_credential(job_id)
    if cred:
        payload["_sap_username"], payload["_sap_password"] = cred

    try:
        result = handler(history_id, payload)
        success = result.get("success", False)
    except Exception as e:
        logger.error(
            f"Handler crashed for job_id={job_id} step={step}: {e}",
            exc_info=True
        )
        result = {"success": False, "error": str(e)}
        success = False
    finally:
        complete_rf_job(job_id, success, result)
        # v16: this job's credential (if any) has done its work --
        # never let it linger in memory past this point.
        clear_job_credential(job_id)
        logger.info(
            f"[JobTiming] job_id={job_id} step={step} history_id={history_id} "
            f"success={success} handler_total={time.time() - _job_t0:.1f}s"
        )


def _run_job_in_thread(job: dict) -> None:
    """Thread target for one dispatched job. Always frees its concurrency
    slot when done, even if _execute_job somehow raises past its own
    internal try/except (belt and braces)."""
    bucket = job["_sap_bucket"]
    try:
        _execute_job(job)
    except Exception as e:
        logger.error(
            f"Unexpected error running job_id={job.get('id')}: {e}",
            exc_info=True
        )
    finally:
        with _active_lock:
            _active_by_username[bucket] = max(0, _active_by_username.get(bucket, 0) - 1)


def _dispatch_if_capacity(job: dict) -> bool:
    """Starts job now in its own thread if its SAP-username bucket has a
    free slot. Returns True if dispatched, False if the bucket is at
    capacity (caller should hold the job and retry on a later poll)."""
    bucket = job["_sap_bucket"]
    with _active_lock:
        if _active_by_username.get(bucket, 0) >= _cap_for_bucket(bucket):
            return False
        _active_by_username[bucket] = _active_by_username.get(bucket, 0) + 1
    threading.Thread(
        target=_run_job_in_thread, args=(job,), daemon=True,
        name=f"RFJob-{job['id']}"
    ).start()
    return True


def _worker_loop() -> None:
    logger.info("RF Queue Worker started.")
    # FIX: this used to pass minutes=STUCK_JOB_TIMEOUT_MINUTES (15) here too,
    # same as the periodic in-loop check below. That's wrong specifically at
    # startup: a fresh process boot means nothing could possibly still be
    # legitimately running from before (the old worker thread/subprocess is
    # gone the moment the app restarts), so ANY row still marked 'running'
    # at this point is orphaned by definition, regardless of how recently it
    # started. The 15-minute-old threshold left recently-started jobs stuck
    # forever after a restart (e.g. a job that started 2 minutes before an
    # intentional restart stayed 'running' in the DB -- and kept blocking
    # new enqueues for that history_id+step -- until 15 real minutes had
    # passed since its OWN started_at, not since the restart). minutes=0
    # makes "started_at < NOW()" match everything still marked running,
    # so startup always clears the slate. The periodic check further below
    # (while the worker keeps running) still uses the real 15-minute
    # threshold, since jobs actively in-flight during normal operation must
    # not be reset just because they're mid-run.
    reset_stuck_running_jobs(minutes=0)
    logger.warning(
        "Worker started — reset any jobs left in 'running' state from "
        "before this restart (they cannot have survived it)."
    )
    # FIX: same "orphaned by restart" class of bug as the reset above, but
    # for services/robot_lock.py's cross-process desktop lock file
    # (C:\material_inward\robot.lock). That file already has its own
    # 20-minute staleness auto-clear (see _STALE_LOCK_SECONDS), but a job
    # that was killed by an app restart shortly after acquiring the lock
    # left it sitting there well under 20 minutes old -- so every SAP/DMS
    # robot attempted after a restart (every _run_rf_script call, plus
    # dms_upload_runner.py's own acquire around its subprocess run) had to
    # sit and wait out the rest of that 20-minute window before the lock
    # self-cleared, even though nothing was actually holding it anymore.
    # Same reasoning as reset_stuck_running_jobs(minutes=0) above: a fresh
    # process boot means nothing could have survived to still legitimately
    # hold this lock, so it's always safe to clear it unconditionally here.
    release_robot_lock()
    last_stuck_check = datetime.now()

    while True:
        try:
            now = datetime.now()
            if (now - last_stuck_check).total_seconds() > (STUCK_JOB_TIMEOUT_MINUTES * 60):
                reset_stuck_running_jobs(minutes=STUCK_JOB_TIMEOUT_MINUTES)
                last_stuck_check = now

            # MULTI-BOT FIX (2026-09-03): retry any jobs held earlier
            # because their SAP-username bucket was at capacity -- a slot
            # may have freed up since (another job for that same bucket
            # finished). These are already marked 'running' in the DB (they
            # were genuinely claimed), so this is purely an in-process
            # retry, not a new claim.
            global _held_jobs
            if _held_jobs:
                still_held = []
                for held in _held_jobs:
                    if not _dispatch_if_capacity(held):
                        still_held.append(held)
                _held_jobs = still_held

            job = claim_next_pending_job()
            if not job:
                time.sleep(POLL_INTERVAL_SECONDS)
                continue

            job_id  = job["id"]
            step    = job["step"]
            payload = job["payload"]

            if not STEP_HANDLERS.get(step):
                logger.error(f"No handler for step '{step}' — job_id={job_id}")
                complete_rf_job(job_id, False, {"error": f"Unknown step: {step}"})
                continue

            # v16: resolve which SAP-username bucket this job belongs to
            # (LDAP users only -- see credential_cache.py + app.py's
            # _enqueue_sap_job). A restart-lost LDAP credential fails the
            # job right here, before it's ever dispatched -- same as before
            # this change, just moved earlier so capacity is never spent on
            # a job that can't run anyway.
            bucket, cred_error = _resolve_job_bucket(job_id, payload)
            if cred_error:
                logger.error(f"job_id={job_id} step={step}: {cred_error}")
                complete_rf_job(job_id, False, {"error": cred_error})
                continue

            job["_sap_bucket"] = bucket
            if not _dispatch_if_capacity(job):
                logger.info(
                    f"job_id={job_id} step={step}: SAP bucket '{bucket}' "
                    f"already at its concurrency cap ({_cap_for_bucket(bucket)}) "
                    "-- holding until a slot frees up."
                )
                _held_jobs.append(job)

        except Exception as e:
            logger.error(f"Unexpected error in RF worker loop: {e}", exc_info=True)
            time.sleep(POLL_INTERVAL_SECONDS)



def start_worker() -> threading.Thread:
    thread = threading.Thread(target=_worker_loop, daemon=True, name="RFQueueWorker")
    thread.start()
    logger.info("RF Queue Worker thread started.")
    return thread