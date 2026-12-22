"""Pure-NumPy ByteTrack multi-face tracker with Best-Shot selection and consensus voting."""

from dataclasses import dataclass, field
import math

import numpy as np

from .vision import DetectedFace


def _loc_to_xyxy(loc: tuple[int, int, int, int]) -> np.ndarray:
    top, right, bottom, left = loc
    return np.array([float(left), float(top), float(right), float(bottom)], dtype=np.float64)


def _xyxy_to_loc(xyxy: np.ndarray, width: int, height: int) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = xyxy
    left = max(0, min(width - 1, int(round(x1))))
    top = max(0, min(height - 1, int(round(y1))))
    right = max(left + 1, min(width, int(round(x2))))
    bottom = max(top + 1, min(height, int(round(y2))))
    return (top, right, bottom, left)


def iou_matrix(boxes_a: np.ndarray, boxes_b: np.ndarray) -> np.ndarray:
    """Vectorized IoU between (M, 4) and (N, 4) xyxy arrays."""
    if len(boxes_a) == 0 or len(boxes_b) == 0:
        return np.zeros((len(boxes_a), len(boxes_b)), dtype=np.float64)
    ax1, ay1, ax2, ay2 = boxes_a[:, 0:1], boxes_a[:, 1:2], boxes_a[:, 2:3], boxes_a[:, 3:4]
    bx1, by1, bx2, by2 = boxes_b[:, 0][None, :], boxes_b[:, 1][None, :], boxes_b[:, 2][None, :], boxes_b[:, 3][None, :]
    ix1 = np.maximum(ax1, bx1)
    iy1 = np.maximum(ay1, by1)
    ix2 = np.minimum(ax2, bx2)
    iy2 = np.minimum(ay2, by2)
    inter = np.maximum(0.0, ix2 - ix1) * np.maximum(0.0, iy2 - iy1)
    area_a = np.maximum(0.0, ax2 - ax1) * np.maximum(0.0, ay2 - ay1)
    area_b = np.maximum(0.0, bx2 - bx1) * np.maximum(0.0, by2 - by1)
    union = np.maximum(area_a + area_b - inter, 1e-6)
    return inter / union


def match_iou(tracks_xyxy: np.ndarray, dets_xyxy: np.ndarray, min_iou: float) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    """Fast optimal-greedy assignment for N <= 50 face boxes (<0.1ms pure NumPy)."""
    n_tracks, n_dets = len(tracks_xyxy), len(dets_xyxy)
    if n_tracks == 0 or n_dets == 0:
        return [], list(range(n_tracks)), list(range(n_dets))
    ious = iou_matrix(tracks_xyxy, dets_xyxy)
    pairs = []
    used_tracks: set[int] = set()
    used_dets: set[int] = set()
    flat_order = np.argsort(-ious, axis=None, kind="stable")
    for flat_idx in flat_order:
        t_idx = int(flat_idx // n_dets)
        d_idx = int(flat_idx % n_dets)
        score = float(ious[t_idx, d_idx])
        if score < min_iou:
            break
        if t_idx in used_tracks or d_idx in used_dets:
            continue
        used_tracks.add(t_idx)
        used_dets.add(d_idx)
        pairs.append((t_idx, d_idx))
    unmatched_tracks = [i for i in range(n_tracks) if i not in used_tracks]
    unmatched_dets = [j for j in range(n_dets) if j not in used_dets]
    return pairs, unmatched_tracks, unmatched_dets


@dataclass
class FaceTrack:
    track_id: int
    xyxy: np.ndarray
    location: tuple[int, int, int, int]
    velocity: np.ndarray = field(default_factory=lambda: np.zeros(4, dtype=np.float64))
    score: float = 0.0
    age: int = 1
    lost_frames: int = 0
    last_detection: DetectedFace | None = None
    status: str = "scanning"  # scanning | confirmed | cooldown | spoof | unknown
    employee_id: str | None = None
    name: str = ""
    action: str | None = None
    occurred_at: str | None = None
    confidence: float = 0.0
    distance: float | None = None
    is_masked: bool = False
    mask_score: float = 0.0
    liveness_score: float | None = None
    quality_issue: str | None = None
    quality_score: float = 0.0
    next_eval_time: float = 0.0
    unknown_attempts: int = 0
    spoof_strikes: int = 0
    embeddings: list[np.ndarray] = field(default_factory=list)
    votes: list[str] = field(default_factory=list)
    motion_history: list[tuple[float, float, float]] = field(default_factory=list)

    def predict(self, width: int, height: int):
        # Damped constant-velocity prediction keeps boxes smooth during short occlusions.
        self.xyxy = self.xyxy + self.velocity
        self.velocity *= 0.80
        self.location = _xyxy_to_loc(self.xyxy, width, height)

    def update(self, det: DetectedFace, width: int, height: int):
        new_xyxy = _loc_to_xyxy(det.location)
        delta = new_xyxy - self.xyxy
        self.velocity = 0.55 * self.velocity + 0.45 * delta
        self.xyxy = new_xyxy
        self.location = _xyxy_to_loc(self.xyxy, width, height)
        self.score = det.score
        self.age += 1
        self.lost_frames = 0
        self.last_detection = det
        cx = 0.5 * (new_xyxy[0] + new_xyxy[2])
        cy = 0.5 * (new_xyxy[1] + new_xyxy[3])
        area = max(1.0, (new_xyxy[2] - new_xyxy[0]) * (new_xyxy[3] - new_xyxy[1]))
        self.motion_history.append((cx, cy, area))
        if len(self.motion_history) > 12:
            self.motion_history.pop(0)

    def mean_embedding(self) -> np.ndarray | None:
        if not self.embeddings:
            return None
        stacked = np.stack(self.embeddings, axis=0).astype(np.float32)
        mean = stacked.mean(axis=0)
        norm = float(np.linalg.norm(mean))
        return (mean / norm) if norm > 1e-8 else self.embeddings[-1]

    def has_natural_motion(self) -> bool:
        """Detect subtle natural head movement across frames (vs frozen printed photo)."""
        if len(self.motion_history) < 4:
            return True
        arr = np.asarray(self.motion_history, dtype=np.float64)
        pos_std = float(math.hypot(arr[:, 0].std(), arr[:, 1].std()))
        area_rel_std = float(arr[:, 2].std() / max(arr[:, 2].mean(), 1.0))
        return pos_std >= 0.4 or area_rel_std >= 0.005

    def is_locked(self) -> bool:
        return self.status in {"confirmed", "cooldown"}


class ByteTrack:
    """Two-stage ByteTrack multi-face association engine."""

    def __init__(
        self,
        *,
        high_thresh: float = 0.60,
        low_thresh: float = 0.35,
        match_iou_high: float = 0.25,
        match_iou_low: float = 0.20,
        max_lost_frames: int = 12,
        max_tracks: int = 30,
    ):
        self.high_thresh = high_thresh
        self.low_thresh = low_thresh
        self.match_iou_high = match_iou_high
        self.match_iou_low = match_iou_low
        self.max_lost_frames = max_lost_frames
        self.max_tracks = max_tracks
        self._next_id = 1
        self.tracks: list[FaceTrack] = []

    def reset(self):
        self.tracks.clear()
        self._next_id = 1

    def update(self, detections: list[DetectedFace], width: int, height: int) -> list[FaceTrack]:
        for track in self.tracks:
            track.predict(width, height)
            track.last_detection = None

        high_dets = [d for d in detections if d.score >= self.high_thresh]
        low_dets = [d for d in detections if self.low_thresh <= d.score < self.high_thresh]

        active = [t for t in self.tracks if t.lost_frames == 0]
        lost = [t for t in self.tracks if t.lost_frames > 0]
        pool = active + lost

        # Stage 1: match high-confidence detections against all active & lost tracks.
        pool_boxes = np.stack([t.xyxy for t in pool], axis=0) if pool else np.zeros((0, 4))
        high_boxes = np.stack([_loc_to_xyxy(d.location) for d in high_dets], axis=0) if high_dets else np.zeros((0, 4))
        matched_1, unmatched_pool_idx, unmatched_high_idx = match_iou(pool_boxes, high_boxes, self.match_iou_high)

        matched_tracks: set[int] = set()
        for t_i, d_i in matched_1:
            track = pool[t_i]
            track.update(high_dets[d_i], width, height)
            matched_tracks.add(track.track_id)

        # Stage 2: match lower-confidence detections against remaining active tracks (occlusion recovery).
        rem_active = [pool[i] for i in unmatched_pool_idx if pool[i].lost_frames == 0]
        rem_active_boxes = np.stack([t.xyxy for t in rem_active], axis=0) if rem_active else np.zeros((0, 4))
        low_boxes = np.stack([_loc_to_xyxy(d.location) for d in low_dets], axis=0) if low_dets else np.zeros((0, 4))
        matched_2, _, _ = match_iou(rem_active_boxes, low_boxes, self.match_iou_low)
        for t_i, d_i in matched_2:
            track = rem_active[t_i]
            track.update(low_dets[d_i], width, height)
            matched_tracks.add(track.track_id)

        # Age unmatched tracks and prune stale lost tracks.
        surviving: list[FaceTrack] = []
        for track in self.tracks:
            if track.track_id not in matched_tracks:
                track.lost_frames += 1
            if track.lost_frames <= self.max_lost_frames:
                surviving.append(track)

        # Spawn new tracks from remaining high-confidence detections.
        for d_i in unmatched_high_idx:
            if len(surviving) >= self.max_tracks:
                break
            det = high_dets[d_i]
            xyxy = _loc_to_xyxy(det.location)
            track = FaceTrack(
                track_id=self._next_id,
                xyxy=xyxy,
                location=_xyxy_to_loc(xyxy, width, height),
                score=det.score,
                last_detection=det,
            )
            cx = 0.5 * (xyxy[0] + xyxy[2])
            cy = 0.5 * (xyxy[1] + xyxy[3])
            area = max(1.0, (xyxy[2] - xyxy[0]) * (xyxy[3] - xyxy[1]))
            track.motion_history.append((cx, cy, area))
            self._next_id += 1
            surviving.append(track)

        self.tracks = surviving
        return [t for t in self.tracks if t.lost_frames == 0]
