"""Opt-in, per-WebSocket updates. Every attendance event travels in a full frame."""

from time import monotonic


class FrameUpdates:
    def __init__(self):
        self._state = None
        self._boxes = {}
        self._refresh_at = 0.0

    def encode(self, result: dict) -> dict | int:
        state = (
            result["camera_id"], result["frame_size"],
            [{k: v for k, v in t.items() if k not in {"location", "confidence"}} for t in result["tracks"]],
        )
        boxes = {}
        for track in result["tracks"]:
            loc = track["location"]
            boxes[track["track_id"]] = [
                loc["top"], loc["right"], loc["bottom"], loc["left"], track["confidence"]
            ]
        now = monotonic()
        before, self._boxes = self._boxes, boxes
        if result["events"] or state != self._state or now >= self._refresh_at:
            self._state = state
            self._refresh_at = now + (5 if boxes else 30)
            return result
        changed = [[key, *value] for key, value in boxes.items() if before.get(key) != value]
        # The kiosk sends only one frame at a time and must receive an ACK.
        return {"type": "boxes", "boxes": changed} if changed else 0
