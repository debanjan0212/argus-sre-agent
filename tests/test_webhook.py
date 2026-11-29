import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from argus import webhook


@pytest.fixture
def server(monkeypatch):
    """The real handler on a free local port, with investigations recorded instead of run."""
    started = []
    monkeypatch.setattr(webhook, "handle_alert", started.append)
    monkeypatch.setattr(webhook, "seen", {})
    monkeypatch.setenv("ARGUS_WEBHOOK_TOKEN", "t0k")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), webhook.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(body: bytes, headers: dict) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        conn.putrequest("POST", "/alertmanager")
        for k, v in {"Content-Length": str(len(body)), **headers}.items():
            conn.putheader(k, v)
        conn.endheaders(body)
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read() or b"{}")

    yield post, started
    httpd.shutdown()
    webhook.workers.submit(lambda: None).result()  # let submitted stubs finish


def alerts(*fingerprints: str) -> bytes:
    return json.dumps({"alerts": [{"status": "firing", "fingerprint": f} for f in fingerprints]}).encode()


def test_alertmanager_needs_the_bearer_token(server):
    post, started = server
    assert post(alerts("a"), {})[0] == 401
    assert post(alerts("a"), {"Authorization": "Bearer wrong"})[0] == 401
    assert post(alerts("a"), {"Authorization": "t0k"})[0] == 401
    assert post(alerts("a"), {"Authorization": "Bearer t0k"}) == (202, {"accepted": 1})
    assert post(alerts("a"), {"Authorization": "Bearer t0k"}) == (202, {"accepted": 0})  # deduped
    webhook.workers.submit(lambda: None).result()
    assert started == [{"status": "firing", "fingerprint": "a"}]


def test_body_size_is_checked_before_reading(server):
    post, started = server
    auth = {"Authorization": "Bearer t0k"}
    assert post(b"", {**auth, "Content-Length": str(webhook.MAX_BODY + 1)})[0] == 413
    assert post(b"", {**auth, "Content-Length": "-1"})[0] == 400
    assert post(b"[1]", auth)[0] == 400
    assert started == []


def test_dedupe_memory_is_bounded(server, monkeypatch):
    post, _ = server
    monkeypatch.setattr(webhook, "MAX_SEEN", 3)
    webhook.seen["old"] = 0.0  # long expired
    assert post(alerts("a", "b", "c", "d", "e"), {"Authorization": "Bearer t0k"})[1] == {"accepted": 5}
    assert list(webhook.seen) == ["c", "d", "e"]


def test_refuses_a_public_address_without_a_token(monkeypatch):
    monkeypatch.setenv("ARGUS_HOST", "0.0.0.0")
    monkeypatch.delenv("ARGUS_WEBHOOK_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="ARGUS_WEBHOOK_TOKEN"):
        webhook.main()
