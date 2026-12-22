"""Walk-through group recognition session uniting ByteTrack, batched Vision, and durable recording."""

from collections import deque
import math
from threading import Lock
from time import monotonic, perf_counter
from uuid import uuid4

import numpy as np

from .errors import AppError
from .tracker import ByteTrack, FaceTrack
from .vision import DetectedFace, FaceBatchResult

QUALITY_HINTS = {
    "face_too_small": "Lại gần camera hơn",
    "face_blurry": "Giữ nét khuôn mặt",
    "face_dark": "Thiếu sáng",
    "face_bright": "Ngược sáng",
    "face_pose": "Nhìn thẳng hơn",
    "masked_unknown": "Chưa khớp danh tính. Nhìn thẳng hoặc bổ sung ảnh đeo khẩu trang.",
    "pad_failed": "Chưa xác minh được người thật. Tránh ngược sáng và để rõ vùng mắt.",
    "save_failed": "Chưa ghi công. Đang thử lại.",
}


class GroupRecognitionSession:
    """Stateful per-stream session supporting 10+ simultaneous faces and 6+ punches/sec."""

    def __init__(
        self,
        core,
        *,
        camera_id: str = "browser-kiosk",
        direction: str = "auto",
        liveness_mode: str | None = None,
        max_batch_per_frame: int = 10,
    ):
        self.core = core
        self.settings = core.settings
        self.camera_id = camera_id
        self.direction = direction if direction in {"auto", "in", "out"} else "auto"
        self.liveness_mode = liveness_mode or self.settings.liveness_mode
        self.max_batch_per_frame = max(1, min(20, max_batch_per_frame))
        self.tracker = ByteTrack(max_tracks=max(20, self.settings.max_faces_per_frame * 2))
        self._lock = Lock()
        self._frame_times: deque[float] = deque(maxlen=30)
        self.last_activity = monotonic()

    def _effective_pad_threshold(self, is_masked: bool) -> float:
        if self.liveness_mode == "off":
            return 0.0
        base = self.settings.liveness_threshold
        if self.liveness_mode == "crowd_balanced":
            return max(0.50, base - (0.20 if is_masked else 0.12))
        return max(0.65, base - 0.12) if is_masked else base

    def _quality_gate(self, image: np.ndarray, track: FaceTrack, det: DetectedFace) -> tuple[bool, float]:
        top, right, bottom, left = det.location
        if min(right - left, bottom - top) < self.settings.min_face_pixels:
            track.quality_issue = "face_too_small"
            return False, 0.0
        if det.frontal_score < 0.42:
            track.quality_issue = "face_pose"
            return False, 0.0
        quality, issue = self.core.vision.assess_face_quality(image, det.location)
        if issue is not None or quality is None:
            track.quality_issue = issue or "face_blurry"
            return False, 0.0
        track.quality_issue = None
        score = math.log1p(max(0.0, float(quality["sharpness"]))) * 20.0 + det.frontal_score * 50.0 + det.score * 30.0
        track.quality_score = round(score, 2)
        return True, score

    def process_frame(self, image: np.ndarray, *, now_mono: float | None = None) -> dict:
        """Run fast detection + tracking + slow batched evaluation on one BGR frame."""
        with self._lock:
            now = monotonic() if now_mono is None else now_mono
            # A quiet kiosk can pause uploads after an empty frame. Don't
            # associate the next person with a lost track's votes or receipt.
            if now - self.last_activity >= 3 and self.tracker.tracks and all(
                track.lost_frames > 0 for track in self.tracker.tracks
            ):
                self.tracker.reset()
            self.last_activity = now
            t_start = perf_counter()
            height, width = image.shape[:2]

            t_det = perf_counter()
            detections = self.core.vision.detect_faces(
                image,
                detector_size=self.settings.group_detector_size,
                max_faces=self.settings.max_faces_per_frame,
            )
            detect_ms = (perf_counter() - t_det) * 1000.0

            active_tracks = self.tracker.update(detections, width, height)

            # Pick tracks eligible for batched evaluation (skip already confirmed/cooldown tracks!).
            candidates: list[tuple[FaceTrack, DetectedFace, float]] = []
            for track in active_tracks:
                if track.is_locked() or track.last_detection is None:
                    continue
                if now < track.next_eval_time:
                    continue
                ok, q_score = self._quality_gate(image, track, track.last_detection)
                if ok:
                    candidates.append((track, track.last_detection, q_score))

            candidates.sort(key=lambda item: item[2], reverse=True)
            selected = candidates[: self.max_batch_per_frame]

            batch_ms = 0.0
            new_events: list[dict] = []
            if selected:
                t_batch = perf_counter()
                batch_faces = [det for _, det, _ in selected]
                batch_results: list[FaceBatchResult] = self.core.vision.evaluate_faces_batch(
                    image, batch_faces, liveness_mode=self.liveness_mode
                )

                # Filter PAD failures and prepare mean embeddings for vectorized gallery match.
                live_tracks: list[tuple[FaceTrack, FaceBatchResult]] = []
                mean_vectors: list[np.ndarray] = []
                thresholds: list[float] = []
                for (track, _det, _q), res in zip(selected, batch_results, strict=True):
                    if track.is_masked != res.is_masked:
                        track.votes.clear()
                        track.embeddings.clear()
                        track.unknown_attempts = 0
                        track.employee_id = None
                    track.is_masked = res.is_masked
                    track.mask_score = res.mask_score
                    track.liveness_score = res.liveness_score
                    pad_threshold = self._effective_pad_threshold(res.is_masked)
                    pad_failed = res.liveness_score < pad_threshold
                    if (
                        not pad_failed
                        and self.liveness_mode == "strict"
                        and not track.has_natural_motion()
                        and res.liveness_score < pad_threshold + 0.05
                    ):
                        pad_failed = True
                    if pad_failed:
                        track.quality_issue = "pad_failed"
                        track.votes.clear()
                        track.embeddings.clear()
                        track.spoof_strikes += 1
                        limit = 1 if self.liveness_mode == "strict" else 2
                        if track.spoof_strikes >= limit:
                            track.status = "spoof"
                            track.next_eval_time = now + 2.0
                        continue

                    track.spoof_strikes = 0
                    track.status = "scanning"
                    track.embeddings.append(res.embedding)
                    if len(track.embeddings) > 5:
                        track.embeddings.pop(0)
                    mean_vec = track.mean_embedding()
                    if mean_vec is not None:
                        live_tracks.append((track, res))
                        mean_vectors.append(mean_vec)
                        thresholds.append(
                            self.settings.masked_cosine_threshold if res.is_masked else self.settings.cosine_threshold
                        )

                if live_tracks:
                    matches = self.core.gallery.match_batch(
                        mean_vectors,
                        thresholds=thresholds,
                        margin=self.settings.recognition_margin,
                    )
                    for (track, res), (emp_id, emp_name, confidence, distance) in zip(
                        live_tracks, matches, strict=True
                    ):
                        track.confidence = round(confidence, 4)
                        track.distance = round(distance, 4) if distance is not None else None
                        if emp_id is None:
                            track.unknown_attempts += 1
                            track.votes.clear()
                            if track.unknown_attempts >= 3:
                                track.status = "unknown"
                                track.name = "Chưa nhận diện"
                                if track.is_masked:
                                    track.quality_issue = "masked_unknown"
                                track.next_eval_time = now + 1.0
                            continue

                        track.unknown_attempts = 0
                        if track.employee_id != emp_id:
                            track.votes.clear()
                        track.votes.append(emp_id)
                        required = (
                            self.settings.masked_consensus_frames
                            if track.is_masked
                            else self.settings.consensus_frames
                        )
                        agree_count = track.votes.count(emp_id)
                        track.employee_id = emp_id
                        track.name = emp_name
                        if agree_count >= required:
                            try:
                                punch = self.core.record_group_punch(
                                    event_id=str(uuid4()),
                                    employee_id=emp_id,
                                    camera_id=self.camera_id,
                                    direction=self.direction,
                                    confidence=confidence,
                                    distance=distance if distance is not None else max(0.0, 1.0 - confidence),
                                    is_masked=track.is_masked,
                                    liveness_score=res.liveness_score,
                                    track_frames=agree_count,
                                    image=image,
                                    box=track.location,
                                )
                                event = punch["event"]
                                track.status = "confirmed" if punch["recorded"] else "cooldown"
                                track.action = event["action"] if event else None
                                track.occurred_at = event["occurred_at"] if event else None
                                if punch["recorded"] and event is not None:
                                    new_events.append(
                                        {
                                            **event,
                                            "track_id": track.track_id,
                                            "attendance": punch["attendance"],
                                        }
                                    )
                            except AppError:
                                track.quality_issue = "save_failed"
                                track.votes.clear()
                                track.next_eval_time = now + 1.0

                batch_ms = (perf_counter() - t_batch) * 1000.0

            total_ms = (perf_counter() - t_start) * 1000.0
            self._frame_times.append(now)
            fps = 0.0
            if len(self._frame_times) >= 2:
                span = self._frame_times[-1] - self._frame_times[0]
                if span > 1e-3:
                    fps = round((len(self._frame_times) - 1) / span, 1)

            track_payloads = []
            for track in active_tracks[: self.settings.max_faces_per_frame]:
                top, right, bottom, left = track.location
                required = (
                    self.settings.masked_consensus_frames if track.is_masked else self.settings.consensus_frames
                )
                collected = track.votes.count(track.employee_id) if track.employee_id else 0
                track_payloads.append(
                    {
                        "track_id": track.track_id,
                        "location": {"top": top, "right": right, "bottom": bottom, "left": left},
                        "status": track.status,
                        "employee_id": track.employee_id if track.status in {"confirmed", "cooldown"} else None,
                        "name": track.name if track.status in {"confirmed", "cooldown"} else (
                            "Nghi giả mạo"
                            if track.status == "spoof"
                            else ("Chưa nhận diện" if track.status == "unknown" else "Đang nhận diện…")
                        ),
                        "action": track.action,
                        "occurred_at": track.occurred_at,
                        "confidence": track.confidence,
                        "is_masked": track.is_masked,
                        "quality_hint": QUALITY_HINTS.get(track.quality_issue or "", None),
                        "frames_collected": min(required, collected),
                        "frames_required": required,
                    }
                )

            return {
                "type": "frame_result",
                "camera_id": self.camera_id,
                "frame_size": {"width": width, "height": height},
                "tracks": track_payloads,
                "events": new_events,
                "metrics": {
                    "detect_ms": round(detect_ms, 2),
                    "batch_ms": round(batch_ms, 2),
                    "total_ms": round(total_ms, 2),
                    "fps": fps,
                    "active_tracks": len(track_payloads),
                    "batch_size": len(selected),
                },
            }
