"""
services/watsonx_check.py -- One-shot WatsonX health probe.

Used by the Supreme Ecosystem Dashboard's "Check WatsonX" button (through
GET /internal/watsonx-check in services/restart_control.py). It tests what the
OCR actually needs, from this server and with this server's own .env values,
in three stages so the answer says WHERE it broke:

    1. DNS      can this server look up the WatsonX host name?
    2. Connect  can it open a connection to port 443?
    3. Call     does WatsonX accept the key/project/model and answer a
                1-token test question? (a fresh connection every time, not
                the cached model services/extract.py keeps for OCR)

Never raises. Returns a plain dict; the API key is never put into it.
"""

import socket
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

from config.config import config
from config.logger import get_logger

logger = get_logger(__name__)

OVERALL_TIMEOUT_SECONDS = 45
CONNECT_TIMEOUT_SECONDS = 8


def _clean(text: str) -> str:
    """Shorten and make sure the API key can never leak into a message."""
    text = " ".join(str(text).split())
    key = (config.WATSONX_API_KEY or "").strip()
    if key:
        text = text.replace(key, "***")
    return text[:220]


def _status_code(exc: Exception):
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if isinstance(code, int):
        return code
    for token in str(exc).replace("(", " ").replace(")", " ").replace(",", " ").replace(":", " ").split():
        if token in ("401", "403", "404", "429", "500", "502", "503", "504"):
            return int(token)
    return None


def _classify(exc: Exception):
    """Map an SDK/network exception to (status, plain-words message)."""
    code = _status_code(exc)
    low = str(exc).lower()
    if code in (401, 403) or "invalid api key" in low or "apikey" in low and "invalid" in low:
        return "auth", "WatsonX rejected the API key (expired or wrong). Update WATSONX_API_KEY."
    if code == 404 or "not found" in low or "does not exist" in low or "not_found" in low:
        return "not_found", "WatsonX could not find the project or model. Check WATSONX_PROJECT_ID and WATSONX_MODEL_ID."
    if code == 429 or "rate limit" in low or "quota" in low or "too many requests" in low:
        return "rate_limit", "WatsonX is refusing requests (rate limit or quota used up)."
    if code in (500, 502, 503, 504):
        return "service_down", f"WatsonX is reachable but returned a server error (HTTP {code}). This is on IBM's side."
    if isinstance(exc, TimeoutError) or "timed out" in low or "timeout" in low:
        return "timeout", "WatsonX did not answer in time."
    if isinstance(exc, (ConnectionError, socket.gaierror)) or any(
        s in low for s in ("max retries", "connection aborted", "connection refused", "name or service",
                           "getaddrinfo", "newconnectionerror", "failed to establish")
    ):
        return "unreachable", "The server could not reach WatsonX (network or DNS problem)."
    return "error", "Unexpected error: " + _clean(exc)


def _probe(state: dict) -> dict:
    url = config.WATSONX_URL or ""
    key = (config.WATSONX_API_KEY or "").strip()
    project = (config.WATSONX_PROJECT_ID or "").strip()
    model_id = config.WATSONX_MODEL_ID

    if not key or not project:
        return {"status": "not_configured",
                "message": "WATSONX_API_KEY or WATSONX_PROJECT_ID is blank in Material Inward's .env."}

    host = urlparse(url).hostname
    if not host:
        return {"status": "not_configured", "message": "WATSONX_URL in the .env is not a valid address."}

    state["stage"] = "dns"
    try:
        socket.getaddrinfo(host, 443)
    except OSError as e:
        return {"status": "unreachable",
                "message": f"This server cannot look up {host} (DNS problem on the server, not WatsonX itself)."}

    state["stage"] = "connect"
    try:
        socket.create_connection((host, 443), timeout=CONNECT_TIMEOUT_SECONDS).close()
    except OSError:
        return {"status": "unreachable",
                "message": f"This server cannot open a connection to {host} (firewall, proxy or internet problem)."}

    state["stage"] = "call"
    try:
        from ibm_watsonx_ai import Credentials
        from ibm_watsonx_ai.foundation_models import ModelInference
    except ImportError:
        return {"status": "sdk_missing", "message": "The ibm_watsonx_ai package is not installed in Material Inward's environment."}

    try:
        model = ModelInference(
            model_id=model_id,
            credentials=Credentials(url=url, api_key=key),
            project_id=project,
            params={"max_tokens": 5},
        )
        resp = model.chat(messages=[{"role": "user", "content": [{"type": "text", "text": "Reply with the word OK."}]}])
        # Any well-formed answer means the service works; we don't care what it says.
        resp["choices"][0]["message"]
    except Exception as e:  # noqa: BLE001 -- classified below
        status, message = _classify(e)
        logger.warning(f"WatsonX check failed ({status}): {_clean(e)}")
        return {"status": status, "message": message}
    return {"status": "ok", "message": ""}


def check_watsonx(overall_timeout: float = OVERALL_TIMEOUT_SECONDS) -> dict:
    started = time.time()
    state = {"stage": "start"}
    box = {}

    def run():
        try:
            box["result"] = _probe(state)
        except Exception as e:  # noqa: BLE001
            box["result"] = {"status": "error", "message": "Unexpected error: " + _clean(e)}

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(overall_timeout)

    if "result" in box:
        result = box["result"]
    else:
        where = {"dns": "looking up the host name", "connect": "opening the connection",
                 "call": "waiting for WatsonX to answer"}.get(state["stage"], "starting")
        result = {"status": "timeout", "message": f"No answer within {int(overall_timeout)} seconds (stuck {where})."}

    seconds = round(time.time() - started, 1)
    result["ok"] = result["status"] == "ok"
    if result["ok"]:
        result["message"] = f"WatsonX answered in {seconds} s."
    result.update({
        "seconds": seconds,
        "model": config.WATSONX_MODEL_ID,
        "host": urlparse(config.WATSONX_URL or "").hostname,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    })
    return result
