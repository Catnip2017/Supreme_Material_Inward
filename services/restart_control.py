"""
services/restart_control.py -- Admin-triggered restart of Material Inward.

Called by the Supreme Ecosystem Dashboard (Settings -> System Restart), never
by a browser user. Two routes, both protected by a shared secret:

    GET  /internal/restart-status   -> how many bot jobs are running / waiting
    POST /internal/restart          -> restart this app
    GET  /internal/watsonx-check    -> is WatsonX (the OCR service) working? (services/watsonx_check.py)

HOW THE RESTART WORKS
    This process simply exits with code 75 about 1.5 seconds after replying.
    start_server.bat already has a restart loop: any exit code other than 0
    (clean stop) or Ctrl+C brings run_server.py back after 5 seconds, in the
    same console window and the same Windows session (which SAP GUI needs).
    The app therefore has to be started through start_server.bat, exactly as
    watchdog.py already assumes.

SAFETY
    - Blocked with HTTP 409 while any bot job is running, unless the caller
      sends force=true. A forced restart marks the running jobs as failed (same
      as the 15-minute stuck-job reset) and also ends any robot/SAP processes
      started by this app, so nothing keeps posting to SAP unseen.
    - Needs MI_RESTART_KEY (config) to be set; blank = endpoint disabled.
    - Calls that arrive through nginx (X-Forwarded-For / X-Real-IP present) are
      refused; the Ecosystem backend calls 127.0.0.1:5003 directly.
    - Writes logs/admin_restart.flag so watchdog.py does not treat the short
      gap during the restart as a hung app.
"""

import hmac
import os
import subprocess
import threading
import time

from flask import Blueprint, jsonify, request

from config.config import config
from config.logger import get_logger
from database.rf_queue_operations import queue_counts, reset_stuck_running_jobs

logger = get_logger(__name__)

restart_bp = Blueprint("restart_control", __name__)

RESTART_EXIT_CODE = 75          # any non-zero code makes start_server.bat relaunch
RESTART_DELAY_SECONDS = 1.5     # lets the HTTP reply reach the caller first
ADMIN_RESTART_FLAG = os.path.join(config.APP_ROOT, "logs", "admin_restart.flag")


def _reject():
    """Return None when the call is allowed, otherwise a (response, status)."""
    expected = (config.MI_RESTART_KEY or "").strip()
    if not expected:
        return jsonify({
            "success": False,
            "error": "Remote restart is switched off (MI_RESTART_KEY is blank in Material Inward's .env).",
        }), 503
    if request.headers.get("X-Forwarded-For") or request.headers.get("X-Real-IP"):
        logger.warning("Restart endpoint: refused a call that came through the proxy.")
        return jsonify({"success": False, "error": "Not allowed from here."}), 403
    given = (request.headers.get("X-Restart-Key") or "").strip()
    if not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
        logger.warning(f"Restart endpoint: wrong key from {request.remote_addr}.")
        return jsonify({"success": False, "error": "Wrong restart key."}), 403
    return None


def _write_flag() -> None:
    try:
        os.makedirs(os.path.dirname(ADMIN_RESTART_FLAG), exist_ok=True)
        with open(ADMIN_RESTART_FLAG, "w") as f:
            f.write(str(time.time()))
    except OSError as e:
        logger.warning(f"Could not write {ADMIN_RESTART_FLAG}: {e}")


def _exit_now(kill_children: bool) -> None:
    if kill_children and os.name == "nt":
        # /T also ends robot / SAP helper processes this app started.
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(os.getpid())],
                capture_output=True, timeout=10,
            )
        except Exception as e:
            logger.error(f"taskkill /T failed, exiting normally: {e}")
    os._exit(RESTART_EXIT_CODE)


@restart_bp.route("/internal/restart-status", methods=["GET"])
def restart_status():
    bad = _reject()
    if bad:
        return bad
    counts = queue_counts()
    return jsonify({
        "success": True,
        "running": counts["running"],     # -1 = could not be read
        "pending": counts["pending"],
    })


@restart_bp.route("/internal/watsonx-check", methods=["GET"])
def watsonx_check_route():
    bad = _reject()
    if bad:
        return bad
    from services.watsonx_check import check_watsonx   # imported here so app start-up never depends on it
    result = check_watsonx()
    result["success"] = True
    return jsonify(result)


@restart_bp.route("/internal/restart", methods=["POST"])
def restart_now():
    bad = _reject()
    if bad:
        return bad

    body = request.get_json(silent=True) or {}
    who = str(body.get("requested_by") or "unknown")[:80]
    force = body.get("force") is True

    counts = queue_counts()
    running, pending = counts["running"], counts["pending"]
    busy = running != 0              # includes -1: if we cannot tell, treat as busy

    if busy and not force:
        logger.warning(f"Restart by {who} blocked: running={running} pending={pending}.")
        return jsonify({
            "success": False,
            "blocked": True,
            "running": running,
            "pending": pending,
            "error": (
                "Could not check the job queue, so the restart was not done."
                if running < 0 else
                f"{running} bot job(s) are running. Wait for them to finish, or restart with force."
            ),
        }), 409

    logger.warning(
        f"ADMIN RESTART requested by {who} (force={force}, running={running}, pending={pending})."
    )
    _write_flag()
    if busy:
        # Same effect as the 15-minute stuck-job reset, just immediate.
        reset_stuck_running_jobs(0)

    t = threading.Timer(RESTART_DELAY_SECONDS, _exit_now, args=(busy,))
    t.daemon = True
    t.start()
    return jsonify({
        "success": True,
        "restarting": True,
        "running_at_request": running,
        "pending": pending,
    })
