"""Alertmanager webhook receiver. Alerts in, RCA reports (and GitOps PRs) out.

POST /alertmanager   Alertmanager webhook payload; needs "Authorization: Bearer $ARGUS_WEBHOOK_TOKEN" when that is set
GET  /reports        recent investigations (JSON)
GET  /metrics        Prometheus metrics about Argus itself
GET  /healthz
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import threading
import time
import urllib.request
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from argus.agent import investigate, to_markdown
from argus.guardrails import Guardrails
from argus.llm import load_llm
from argus.net import open_http
from argus.remediation import clone_gitops, propose_change

DEDUPE_SECONDS = int(os.getenv("ARGUS_DEDUPE_SECONDS", "1800"))
MAX_BODY = 1_000_000  # bytes; an Alertmanager batch is a few KB per alert
MAX_SEEN = 10_000  # alert keys remembered for dedupe, oldest dropped first
reports: OrderedDict[str, dict] = OrderedDict()
seen: dict[str, float] = {}  # alert key -> when it was accepted, oldest first
workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="investigate")  # not one thread per alert
metrics = Counter()
duration_sum = 0.0
lock = threading.Lock()


def handle_alert(alert: dict) -> None:
    global duration_sum
    guard = Guardrails(audit_path=os.getenv("ARGUS_AUDIT_LOG"))
    try:
        result = asyncio.run(investigate(alert, load_llm(), guard))
        if repo := os.getenv("ARGUS_GITOPS_DIR"):
            with lock:  # one git operation at a time
                result["change"] = propose_change(result, repo)
        if hook := os.getenv("ARGUS_NOTIFY_WEBHOOK"):  # Slack / Google Chat incoming webhooks
            req = urllib.request.Request(
                hook, data=json.dumps({"text": to_markdown(result)}).encode(), headers={"Content-Type": "application/json"}
            )
            open_http(req, timeout=10).close()
        status = "ok"
    except Exception as exc:  # noqa: BLE001 - a failed investigation must not kill the receiver
        result, status = {"incident_id": alert.get("fingerprint", "?"), "error": str(exc)}, "error"
    with lock:
        metrics[f'argus_investigations_total{{status="{status}"}}'] += 1
        if status == "ok":
            metrics[f'argus_remediations_total{{action="{result["remediation"]["action"]}"}}'] += 1
            metrics["argus_tool_calls_total"] += result["tool_calls"]
            duration_sum += result["duration_s"]
        reports[result["incident_id"]] = result
        while len(reports) > 100:
            reports.popitem(last=False)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: str, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, '{"ok": true}')
        if self.path == "/reports":
            with lock:
                return self._send(200, json.dumps(list(reports.values())[::-1], default=str))
        if self.path == "/metrics":
            with lock:
                lines = [f"{k} {v}" for k, v in sorted(metrics.items())]
                lines.append(f"argus_investigation_duration_seconds_sum {duration_sum}")
            return self._send(200, "\n".join(lines) + "\n", "text/plain; version=0.0.4")
        self._send(404, '{"error": "not found"}')

    def do_POST(self):
        if self.path != "/alertmanager":
            return self._send(404, '{"error": "not found"}')
        size = self.headers.get("Content-Length", "0")
        if not size.isdecimal():
            return self._send(400, '{"error": "bad Content-Length"}')
        if int(size) > MAX_BODY:
            return self._send(413, '{"error": "payload too large"}')
        body = self.rfile.read(int(size))  # read even when refusing, so the caller gets the 401 and not a reset
        token = os.getenv("ARGUS_WEBHOOK_TOKEN", "")
        given = self.headers.get("Authorization", "").encode()
        if token and not hmac.compare_digest(given, b"Bearer " + token.encode()):
            return self._send(401, '{"error": "missing or wrong bearer token"}')
        try:
            payload = json.loads(body)
            alerts = [a for a in payload.get("alerts", []) if isinstance(a, dict)]
        except (ValueError, AttributeError, TypeError):
            return self._send(400, '{"error": "invalid JSON"}')
        now, accepted = time.time(), 0
        with lock:
            for key in [k for k, at in seen.items() if now - at >= DEDUPE_SECONDS]:
                del seen[key]  # expired, so the dict stays in time order and small
        for alert in alerts:
            key = alert.get("fingerprint") or json.dumps(alert.get("labels", {}), sort_keys=True)
            with lock:
                if alert.get("status") != "firing" or key in seen:
                    continue  # Alertmanager re-sends; investigate each incident once per window
                seen[key] = now
                while len(seen) > MAX_SEEN:
                    del seen[next(iter(seen))]
            workers.submit(handle_alert, alert)
            accepted += 1
        self._send(202, json.dumps({"accepted": accepted}))

    def log_message(self, fmt, *args):  # quieter access log
        pass


def main():
    repo, token, gitops = os.getenv("ARGUS_GITHUB_REPO"), os.getenv("GITHUB_TOKEN"), os.getenv("ARGUS_GITOPS_DIR")
    if repo and token and gitops and not os.path.isdir(gitops):  # in-cluster: clone the GitOps repo once
        clone_gitops(repo, gitops)
    port = int(os.getenv("ARGUS_PORT", "8080"))
    # Local by default. The image sets ARGUS_HOST=0.0.0.0, which needs a token: with GITHUB_TOKEN set,
    # a forged alert would otherwise open pull requests.
    host = os.getenv("ARGUS_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "::1", "localhost") and not os.getenv("ARGUS_WEBHOOK_TOKEN"):
        raise SystemExit(f"refusing to listen on {host} without ARGUS_WEBHOOK_TOKEN; set it, or ARGUS_HOST=127.0.0.1")
    print(f"argus webhook listening on {host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
