"""Offline-first ERP/HRM webhook delivery worker with HMAC-SHA256 signing and DLQ."""

from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from threading import Event, Thread
from time import perf_counter, time

import httpx

logger = logging.getLogger(__name__)


def sign_payload(secret: str, timestamp: str, body: bytes) -> str:
    """Compute hex HMAC-SHA256 over `<timestamp>.<body>` for replay-resistant ERP verification."""
    digest = hmac.new(secret.encode("utf-8"), timestamp.encode("utf-8") + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def backoff_seconds(attempts: int) -> float:
    return float(min(3600, 5 * (2 ** max(0, attempts - 1))))


def validate_webhook_url(url: str) -> str:
    cleaned = url.strip()
    if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise ValueError("Webhook URL phải bắt đầu bằng http:// hoặc https://")
    if len(cleaned) > 512 or any(ch.isspace() for ch in cleaned):
        raise ValueError("Webhook URL không hợp lệ.")
    return cleaned


class OutboxWorker:
    """Background dispatcher delivering durable outbox events to ERP/HRM webhooks."""

    def __init__(
        self,
        store,
        *,
        timeout: float = 8.0,
        poll_seconds: float = 2.0,
        max_attempts: int = 8,
        client: httpx.Client | None = None,
    ):
        self.store = store
        self.timeout = timeout
        self.poll_seconds = poll_seconds
        self.max_attempts = max_attempts
        self._owns_client = client is None
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(timeout, connect=min(3.0, timeout)),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            follow_redirects=False,
        )
        self._stop = Event()
        self._wake = Event()
        self._thread: Thread | None = None

    def start(self):
        if not hasattr(self.store, "claim_due_outbox"):
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(target=self._run, name="erp-outbox-worker", daemon=True)
        self._thread.start()

    def notify(self):
        self._wake.set()

    def close(self, timeout: float = 3.0):
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        if self._owns_client:
            self.client.close()

    def deliver_once(self, *, now_epoch: float | None = None, limit: int = 20) -> int:
        if not hasattr(self.store, "claim_due_outbox"):
            return 0
        now = time() if now_epoch is None else now_epoch
        due = self.store.claim_due_outbox(now, limit=limit)
        delivered_count = 0
        for item in due:
            body = json.dumps(item["payload"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            timestamp = str(int(now))
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "Attendly-ERP-Webhook/1.0",
                "X-Attendly-Event": item["event_type"],
                "X-Attendly-Delivery": item["event_id"],
                "X-Attendly-Timestamp": timestamp,
                "X-Attendly-Signature-256": sign_payload(item["secret"], timestamp, body),
            }
            try:
                response = self.client.post(item["url"], content=body, headers=headers)
                if 200 <= response.status_code < 300:
                    delivered_at = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                    self.store.mark_outbox_delivered(item["outbox_id"], response.status_code, delivered_at)
                    delivered_count += 1
                else:
                    attempts = item["attempts"] + 1
                    dead = attempts >= self.max_attempts
                    self.store.mark_outbox_failed(
                        item["outbox_id"],
                        attempts=attempts,
                        next_retry_epoch=now + backoff_seconds(attempts),
                        status_code=response.status_code,
                        error=f"HTTP {response.status_code}",
                        dead=dead,
                    )
            except httpx.HTTPError as error:
                attempts = item["attempts"] + 1
                dead = attempts >= self.max_attempts
                self.store.mark_outbox_failed(
                    item["outbox_id"],
                    attempts=attempts,
                    next_retry_epoch=now + backoff_seconds(attempts),
                    status_code=None,
                    error=type(error).__name__,
                    dead=dead,
                )
        return delivered_count

    def send_test(self, endpoint: dict) -> dict:
        now = time()
        payload = {
            "event": "integration.test",
            "endpoint_id": endpoint["endpoint_id"],
            "sent_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            "source": "attendly",
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        timestamp = str(int(now))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Attendly-ERP-Webhook/1.0",
            "X-Attendly-Event": "integration.test",
            "X-Attendly-Delivery": f"test-{timestamp}",
            "X-Attendly-Timestamp": timestamp,
            "X-Attendly-Signature-256": sign_payload(endpoint["secret"], timestamp, body),
        }
        started = perf_counter()
        try:
            response = self.client.post(endpoint["url"], content=body, headers=headers)
            duration_ms = round((perf_counter() - started) * 1000, 1)
            ok = 200 <= response.status_code < 300
            return {
                "ok": ok,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
                "error": None if ok else f"HTTP {response.status_code}",
            }
        except httpx.HTTPError as error:
            return {
                "ok": False,
                "status_code": None,
                "duration_ms": round((perf_counter() - started) * 1000, 1),
                "error": f"Lỗi kết nối ({type(error).__name__})",
            }

    def _run(self):
        while not self._stop.is_set():
            try:
                self.deliver_once()
            except Exception as error:
                logger.warning("outbox_worker_error | type=%s", type(error).__name__)
            self._wake.wait(timeout=self.poll_seconds)
            self._wake.clear()
