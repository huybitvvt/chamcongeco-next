"""Background RTSP/USB edge camera workers with latest-frame buffering and pub/sub."""

from collections.abc import Callable
import logging
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic, perf_counter, sleep

import cv2
import numpy as np

from .stream_session import GroupRecognitionSession

logger = logging.getLogger(__name__)


def _open_capture(source_type: str, source_url: str):
    if source_type == "usb":
        source = int(source_url) if source_url.strip().isdigit() else 0
        cap = cv2.VideoCapture(source)
    else:
        cap = cv2.VideoCapture(source_url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 8000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 6000,
        ])
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:
        pass
    return cap


def probe_camera_stream(
    source_type: str,
    source_url: str,
    *,
    capture_factory: Callable[[str, str], object] = _open_capture,
) -> dict:
    """Open an RTSP or USB camera briefly, read 1 frame, and report resolution/latency."""
    started = perf_counter()
    clean_url = source_url.strip()
    if source_type == "rtsp" and not (
        clean_url.startswith("rtsp://") or clean_url.startswith("rtsps://") or clean_url.startswith("http://")
    ):
        return {
            "ok": False,
            "width": None,
            "height": None,
            "duration_ms": round((perf_counter() - started) * 1000, 1),
            "error": "Luồng RTSP phải bắt đầu bằng rtsp://, rtsps:// hoặc http://.",
        }
    cap = None
    try:
        cap = capture_factory(source_type, clean_url)
        if not cap or not cap.isOpened():
            return {
                "ok": False,
                "width": None,
                "height": None,
                "duration_ms": round((perf_counter() - started) * 1000, 1),
                "error": "Không mở được kết nối tới camera.",
            }
        ok, frame = cap.read()
        if not ok or frame is None or getattr(frame, "size", 0) == 0:
            return {
                "ok": False,
                "width": None,
                "height": None,
                "duration_ms": round((perf_counter() - started) * 1000, 1),
                "error": "Đã mở luồng nhưng không nhận được khung hình.",
            }
        h, w = int(frame.shape[0]), int(frame.shape[1])
        return {
            "ok": True,
            "width": w,
            "height": h,
            "duration_ms": round((perf_counter() - started) * 1000, 1),
            "error": None,
        }
    except Exception as error:
        return {
            "ok": False,
            "width": None,
            "height": None,
            "duration_ms": round((perf_counter() - started) * 1000, 1),
            "error": f"Lỗi đọc luồng ({type(error).__name__})",
        }
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


class CameraWorker:
    """Single RTSP/USB stream ingestion + tracking + pub/sub broadcaster."""

    def __init__(
        self,
        core,
        config: dict,
        *,
        capture_factory: Callable[[str, str], object] = _open_capture,
        target_fps: float = 6.0,
    ):
        self.core = core
        self.config = dict(config)
        self.camera_id: str = config["camera_id"]
        self._capture_factory = capture_factory
        self._min_interval = 1.0 / max(1.0, target_fps)
        self._active_until = 0.0
        self._session = GroupRecognitionSession(
            core,
            camera_id=self.camera_id,
            direction=config.get("direction", "auto"),
            liveness_mode=config.get("liveness_mode", core.settings.liveness_mode),
        )
        self._stop = Event()
        self._lock = Lock()
        self._thread: Thread | None = None
        self._subscribers: set[Queue] = set()
        self._latest_jpeg: bytes | None = None
        self._latest_frame: np.ndarray | None = None
        self._latest_result: dict | None = None
        self._state = "stopped"
        self._last_error: str | None = None
        self._frames_processed = 0
        self._reconnects = 0
        self._fps = 0.0
        self._active_tracks = 0

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        with self._lock:
            self._state = "starting"
            self._last_error = None
        self._thread = Thread(target=self._run, name=f"cam-{self.camera_id}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        with self._lock:
            self._state = "stopped"
            for queue in list(self._subscribers):
                try:
                    queue.put_nowait(None)
                except Full:
                    pass

    def subscribe(self) -> Queue:
        queue: Queue = Queue(maxsize=4)
        with self._lock:
            self._subscribers.add(queue)
            if self._latest_result is not None:
                try:
                    queue.put_nowait(self._latest_result)
                except Full:
                    pass
        return queue

    def unsubscribe(self, queue: Queue):
        with self._lock:
            self._subscribers.discard(queue)

    def latest_jpeg(self) -> bytes | None:
        with self._lock:
            preview = self._latest_frame
            if self._latest_jpeg is not None or preview is None:
                return self._latest_jpeg
        # Encode only if someone is actually looking at the preview.
        original = preview
        if max(preview.shape[:2]) > 960:
            scale = 960 / max(preview.shape[:2])
            preview = cv2.resize(preview, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 72])
        jpeg = encoded.tobytes() if ok else None
        with self._lock:
            if self._latest_frame is original:
                self._latest_jpeg = jpeg
        return jpeg

    def _interval(self, now: float, tracks: int) -> float:
        if tracks:
            self._active_until = now + 3
        return self._min_interval if now < self._active_until else 1.0

    def latest_result(self) -> dict | None:
        with self._lock:
            return self._latest_result

    def status(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "fps": self._fps,
                "active_tracks": self._active_tracks,
                "frames_processed": self._frames_processed,
                "reconnects": self._reconnects,
                "last_error": self._last_error,
            }

    def _publish(self, result: dict, frame: np.ndarray):
        with self._lock:
            self._latest_result = result
            self._latest_frame = frame
            self._latest_jpeg = None
            self._frames_processed += 1
            self._fps = float(result["metrics"]["fps"])
            self._active_tracks = int(result["metrics"]["active_tracks"])
            subscribers = list(self._subscribers)
        for queue in subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except Empty:
                    pass
            try:
                queue.put_nowait(result)
            except Full:
                pass

    def _run(self):
        backoff = 1.0
        while not self._stop.is_set():
            cap = None
            try:
                cap = self._capture_factory(self.config["source_type"], self.config.get("source_url", ""))
                if not cap or not cap.isOpened():
                    raise RuntimeError("Không mở được luồng camera.")
                with self._lock:
                    self._state = "running"
                    self._last_error = None
                self._session.tracker.reset()
                self._active_until = monotonic() + 3
                while not self._stop.is_set():
                    started = monotonic()
                    ok, frame = cap.read()
                    if self._stop.is_set():
                        break
                    if not ok or frame is None or getattr(frame, "size", 0) == 0:
                        raise RuntimeError("Mất tín hiệu khung hình từ camera.")
                    backoff = 1.0
                    result = self._session.process_frame(frame)
                    self._publish(result, frame)
                    deadline = started + self._interval(started, result["metrics"]["active_tracks"])
                    if self.config["source_type"] == "rtsp" and hasattr(cap, "grab"):
                        # Drain the live stream to avoid recognizing old, buffered frames.
                        while not self._stop.is_set() and monotonic() < deadline:
                            if not cap.grab():
                                raise RuntimeError("Mất tín hiệu khung hình từ camera.")
                    else:
                        self._stop.wait(timeout=max(0.0, deadline - monotonic()))
            except Exception as error:
                if self._stop.is_set():
                    break
                with self._lock:
                    self._state = "reconnecting"
                    self._latest_frame = self._latest_jpeg = self._latest_result = None
                    self._active_tracks = 0
                    self._fps = 0.0
                    self._reconnects += 1
                    self._last_error = str(error)[:200]
                logger.warning("camera_worker_reconnecting | camera_id=%s | backoff=%.1fs", self.camera_id, backoff)
                self._stop.wait(timeout=backoff)
                backoff = min(15.0, backoff * 2.0)
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                # Avoid keeping stale tracks across camera disconnects.
                self._session.tracker.reset()
        with self._lock:
            self._state = "stopped"


class RTSPManager:
    """Supervises all configured backend RTSP/USB edge camera workers."""

    def __init__(self, core, *, capture_factory: Callable[[str, str], object] = _open_capture):
        self.core = core
        self._capture_factory = capture_factory
        self._lock = Lock()
        self._workers: dict[str, CameraWorker] = {}

    def sync(self):
        if not hasattr(self.core.store, "list_cameras"):
            return
        desired = {
            cam["camera_id"]: cam
            for cam in self.core.store.list_cameras()
            if cam.get("enabled") and cam.get("source_type") in {"rtsp", "usb"}
        }
        to_stop: list[CameraWorker] = []
        to_start: list[CameraWorker] = []
        with self._lock:
            for cid in list(self._workers):
                worker = self._workers[cid]
                if cid not in desired or worker.config != desired[cid]:
                    to_stop.append(self._workers.pop(cid))
            for cid, cfg in desired.items():
                if cid not in self._workers:
                    worker = CameraWorker(self.core, cfg, capture_factory=self._capture_factory)
                    self._workers[cid] = worker
                    to_start.append(worker)
        for worker in to_stop:
            worker.stop()
        for worker in to_start:
            worker.start()

    def get_worker(self, camera_id: str) -> CameraWorker | None:
        with self._lock:
            return self._workers.get(camera_id)

    def statuses(self) -> dict[str, dict]:
        with self._lock:
            items = list(self._workers.items())
        return {cid: worker.status() for cid, worker in items}

    def running_count(self) -> int:
        return sum(1 for status in self.statuses().values() if status["state"] == "running")

    def close(self):
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.stop()
            # Yield briefly so daemon thread finishes cleanly.
            sleep(0.01)
