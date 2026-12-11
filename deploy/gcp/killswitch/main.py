import base64
import json
import logging
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("billing-killswitch")

PROJECT_ID = os.environ["TARGET_PROJECT_ID"]
VM_ZONE = os.environ.get("TARGET_VM_ZONE", "us-east1-b")
VM_NAME = os.environ.get("TARGET_VM_NAME", "dikaria-vps")
HARD_CAP_AMOUNT = float(os.environ.get("HARD_CAP_USD", os.environ.get("HARD_CAP_AMOUNT", "1.0")))


def _get_access_token() -> str:
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))["access_token"]


def _api_call(method: str, url: str, token: str, payload: dict | None = None) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _trigger_kill_switch(reason: str) -> None:
    logger.warning("KILL SWITCH TRIGGERED for %s: %s", PROJECT_ID, reason)
    token = _get_access_token()

    stop_url = (
        f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}"
        f"/zones/{VM_ZONE}/instances/{VM_NAME}/stop"
    )
    status, body = _api_call("POST", stop_url, token)
    logger.info("Stop VM %s/%s -> HTTP %s: %s", VM_ZONE, VM_NAME, status, body[:300])

    billing_url = f"https://cloudbilling.googleapis.com/v1/projects/{PROJECT_ID}/billingInfo"
    status, body = _api_call("PUT", billing_url, token, {"billingAccountName": ""})
    logger.info("Disable billing on %s -> HTTP %s: %s", PROJECT_ID, status, body[:300])


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            envelope = json.loads(raw.decode("utf-8"))
            encoded = envelope.get("message", {}).get("data", "")
            payload = json.loads(base64.b64decode(encoded).decode("utf-8")) if encoded else {}
        except Exception as exc:
            logger.error("Invalid Pub/Sub payload: %s", exc)
            self.send_response(204)
            self.end_headers()
            return

        cost_amount = float(payload.get("costAmount", 0.0))
        budget_amount = float(payload.get("budgetAmount", HARD_CAP_AMOUNT))
        budget_name = payload.get("budgetDisplayName", "unknown")
        logger.info(
            "Budget event [%s]: costAmount=%.4f, budgetAmount=%.4f, hardCap=%.4f",
            budget_name,
            cost_amount,
            budget_amount,
            HARD_CAP_AMOUNT,
        )

        if cost_amount >= HARD_CAP_AMOUNT or cost_amount >= budget_amount:
            _trigger_kill_switch(
                f"costAmount={cost_amount:.4f} >= threshold (budget={budget_amount:.4f}, cap={HARD_CAP_AMOUNT:.4f})"
            )

        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
