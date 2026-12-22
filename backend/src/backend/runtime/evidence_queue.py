"""Non-blocking bounded evidence writer for high-throughput group attendance."""

from dataclasses import dataclass
import logging
from queue import Full, Queue
from threading import Lock, Thread

import cv2
import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EvidenceJob:
    event_id: str
    employee_id: str
    attendance_date: str
    action: str
    image: np.ndarray
    box: tuple[int, int, int, int] | None = None  # top, right, bottom, left


def encode_evidence(image: np.ndarray, box: tuple[int, int, int, int] | None = None) -> bytes:
    """Crop context around the subject face when provided, then encode JPEG."""
    target = image
    if box is not None and image.size > 0:
        height, width = image.shape[:2]
        top, right, bottom, left = box
        face_w = max(1, right - left)
        face_h = max(1, bottom - top)
        pad_x = int(face_w * 0.9)
        pad_y = int(face_h * 0.9)
        y1 = max(0, top - pad_y)
        y2 = min(height, bottom + pad_y)
        x1 = max(0, left - pad_x)
        x2 = min(width, right + pad_x)
        cropped = image[y1:y2, x1:x2]
        if cropped.size > 0:
            target = cropped
    if max(target.shape[:2]) > 960:
        scale = 960 / max(target.shape[:2])
        target = cv2.resize(target, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", target, [cv2.IMWRITE_JPEG_QUALITY, 82])
    if not ok:
        raise RuntimeError("JPEG encoding failed")
    return encoded.tobytes()


class EvidenceQueue:
    """Persists evidence photos asynchronously so video recognition never stalls."""

    def __init__(self, photos, store, *, maxsize: int = 256):
        self.photos = photos
        self.store = store
        self._queue: Queue[EvidenceJob | None] = Queue(maxsize=max(1, maxsize))
        self._lock = Lock()
        self._stats = {"enqueued": 0, "saved": 0, "dropped": 0, "failed": 0}
        self._closed = False
        self._worker: Thread | None = None

    def start(self):
        if self._worker is not None and self._worker.is_alive():
            return
        self._closed = False
        self._worker = Thread(target=self._run, name="evidence-writer", daemon=True)
        self._worker.start()

    def enqueue(
        self,
        *,
        event_id: str,
        employee_id: str,
        attendance_date: str,
        action: str,
        image: np.ndarray,
        box: tuple[int, int, int, int] | None = None,
    ) -> bool:
        if self._closed:
            return False
        if self._worker is None:
            self.start()
        job = EvidenceJob(
            event_id=event_id,
            employee_id=employee_id,
            attendance_date=attendance_date,
            action=action,
            image=image.copy(),
            box=box,
        )
        try:
            self._queue.put_nowait(job)
            with self._lock:
                self._stats["enqueued"] += 1
            return True
        except Full:
            with self._lock:
                self._stats["dropped"] += 1
            logger.warning("evidence_queue_full | event_id=%s", event_id)
            return False

    def stats(self) -> dict:
        with self._lock:
            return {**self._stats, "pending": self._queue.qsize()}

    def _run(self):
        while True:
            job = self._queue.get()
            if job is None:
                self._queue.task_done()
                break
            try:
                jpeg = encode_evidence(job.image, job.box)
                action_segment = job.action if job.action in {"in", "out"} else "punch"
                path = self.photos.save(
                    {
                        "request_id": job.event_id,
                        "group": True,
                        "employee_id": job.employee_id,
                        "attendance_date": job.attendance_date,
                        "action": action_segment,
                    },
                    jpeg,
                )
                if hasattr(self.store, "update_event_evidence"):
                    self.store.update_event_evidence(job.event_id, path)
                with self._lock:
                    self._stats["saved"] += 1
            except Exception as error:
                with self._lock:
                    self._stats["failed"] += 1
                logger.warning("evidence_write_failed | event_id=%s | type=%s", job.event_id, type(error).__name__)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0):
        """Wait briefly for pending jobs during tests or shutdown."""
        if self._worker is None or not self._worker.is_alive():
            return
        from time import monotonic

        deadline = monotonic() + timeout
        while self._queue.unfinished_tasks > 0 and monotonic() < deadline:
            from time import sleep

            sleep(0.01)

    def close(self, timeout: float = 5.0):
        self._closed = True
        worker = self._worker
        if worker is None or not worker.is_alive():
            return
        self.flush(timeout=timeout)
        try:
            self._queue.put(None, timeout=1.0)
        except Full:
            pass
        worker.join(timeout=timeout)
        self._worker = None
