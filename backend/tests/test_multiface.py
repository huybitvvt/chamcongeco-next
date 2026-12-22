from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image

from backend.runtime.app import create_app
from backend.runtime.assets import MODEL_ID
from backend.runtime.evidence_queue import MAX_EVIDENCE_BYTES, encode_evidence
from backend.runtime.frame_updates import FrameUpdates
from backend.runtime.settings import Settings
from backend.runtime.store import replace_profile
from backend.runtime.stream_session import GroupRecognitionSession
from backend.runtime.vision import Analysis, DetectedFace, Face, FaceBatchResult


def make_jpeg(width: int = 1280, height: int = 720) -> bytes:
    buf = BytesIO()
    Image.fromarray(np.full((height, width, 3), 128, dtype=np.uint8)).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class FakeMultiFaceVision:
    model_id = MODEL_ID
    dimensions = 512
    ready = True
    active_providers = ["CPUExecutionProvider"]
    mask_detector = object()

    def __init__(self, face_specs: list[dict] | None = None):
        self.face_specs = face_specs or []
        self.detect_calls = 0
        self.batch_calls = 0
        self.batch_faces_total = 0

    def warm_up(self):
        self.ready = True

    def analyze(self, raw, *, liveness=True):
        vec = self.face_specs[0]["vector"] if self.face_specs else np.eye(1, 512, dtype=np.float32).ravel()
        return Analysis(np.full((192, 192, 3), 120, dtype=np.uint8), (Face((10, 180, 180, 10), vec.copy()),), {})

    def detect_faces(self, image, *, detector_size=None, max_faces=None, score_threshold=0.4):
        self.detect_calls += 1
        result = []
        for spec in self.face_specs[: max_faces or 15]:
            x, y, size = spec["x"], spec["y"], spec.get("size", 110)
            result.append(
                DetectedFace(
                    location=(y, x + size, y + size, x),
                    box=np.array([float(x), float(y), float(size), float(size)], dtype=np.float32),
                    score=spec.get("score", 0.95),
                    landmarks=np.array(
                        [
                            [x + size * 0.35, y + size * 0.38],
                            [x + size * 0.65, y + size * 0.38],
                            [x + size * 0.50, y + size * 0.56],
                            [x + size * 0.38, y + size * 0.74],
                            [x + size * 0.62, y + size * 0.74],
                        ],
                        dtype=np.float32,
                    ),
                    frontal_score=spec.get("frontal_score", 0.95),
                )
            )
        return result

    def assess_face_quality(self, image, location):
        return {"brightness": 128.0, "sharpness": 120.0, "face_pixels": 110, "policy_version": "face-quality-v2"}, None

    def evaluate_faces_batch(self, image, faces, *, liveness_mode="crowd_balanced"):
        self.batch_calls += 1
        self.batch_faces_total += len(faces)
        results = []
        for face in faces:
            top, right, bottom, left = face.location
            spec = min(self.face_specs, key=lambda s: abs(s["x"] - left) + abs(s["y"] - top))
            results.append(
                FaceBatchResult(
                    embedding=spec["vector"].copy(),
                    is_masked=bool(spec.get("is_masked", False)),
                    mask_score=0.92 if spec.get("is_masked") else 0.04,
                    liveness_score=float(spec.get("liveness_score", 0.96)),
                )
            )
        return results


class MultiFaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            data_dir=Path(self.temp.name),
            consensus_frames=2,
            masked_consensus_frames=3,
            group_cooldown_seconds=60,
        )
        self.now = datetime(2026, 11, 14, 7, 55, tzinfo=ZoneInfo(self.settings.timezone))
        self.jpeg = make_jpeg(1920, 1080)

    def tearDown(self):
        self.temp.cleanup()

    def _seed_employees(self, store, count: int) -> list[np.ndarray]:
        vectors = []
        for i in range(count):
            vec = np.zeros(512, dtype=np.float32)
            vec[i % 512] = 1.0
            if i >= 512:
                vec[(i + 7) % 512] = 0.5
                vec /= np.linalg.norm(vec)
            vectors.append(vec)
            store.create_employee(
                replace_profile(
                    {"name": f"Công nhân {i + 1:03d}", "created_at": self.now.isoformat(), "department": "Xưởng A"},
                    {
                        "image_filename": f"emp_{i + 1}.jpg",
                        "face_model": MODEL_ID,
                        "face_encoding": vec.tolist(),
                        "face_templates": [vec.tolist()],
                    },
                )
            )
        return vectors

    def test_ten_simultaneous_people_confirmed_via_websocket_and_locked_against_re_inference(self):
        vision = FakeMultiFaceVision()
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            vecs = self._seed_employees(core.store, 12)
            core.gallery.refresh()
            vision.face_specs = [
                {"x": 40 + i * 180, "y": 140 + (i % 2) * 260, "size": 120, "vector": vecs[i]}
                for i in range(10)
            ]
            with client.websocket_connect("/api/ws/kiosk") as ws:
                ws.send_json({"type": "config", "camera_id": "gate-main", "direction": "auto"})
                ready = ws.receive_json()
                self.assertEqual(ready["type"], "ready")

                # Frame 1: collects 1/2 consensus vote for all 10 tracks.
                ws.send_bytes(self.jpeg)
                frame1 = ws.receive_json()
                self.assertEqual(len(frame1["tracks"]), 10)
                self.assertEqual(frame1["events"], [])
                self.assertEqual(frame1["metrics"]["batch_size"], 10)

                # Frame 2: reaches 2/2 consensus -> confirms all 10 simultaneous people!
                ws.send_bytes(self.jpeg)
                frame2 = ws.receive_json()
                self.assertEqual(len(frame2["events"]), 10)
                self.assertTrue(all(t["status"] == "confirmed" for t in frame2["tracks"]))

                # Frame 3: all 10 tracks are locked -> batch_size MUST be 0 (no wasted AI!).
                ws.send_bytes(self.jpeg)
                frame3 = ws.receive_json()
                self.assertEqual(frame3["metrics"]["batch_size"], 0)
                self.assertEqual(frame3["events"], [])
                self.assertEqual(len(frame3["tracks"]), 10)

            core.evidence_queue.flush(timeout=5.0)
            events = client.get("/api/v2/attendance-events").json()
            self.assertEqual(len(events), 10)
            self.assertTrue(all(ev["camera_id"] == "gate-main" and ev["action"] == "in" for ev in events))
            self.assertTrue(all(ev["has_evidence"] for ev in events))
            self.assertEqual(len(list(self.settings.data_dir.rglob("*.jpg"))), 10)

    def test_compact_ws_ack_motion_single_event_reset_and_legacy_fallback(self):
        vision = FakeMultiFaceVision()
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            vec, = self._seed_employees(core.store, 1)
            core.gallery.refresh()
            with client.websocket_connect("/api/ws/kiosk") as ws:
                def frame():
                    ws.send_bytes(self.jpeg)
                    return ws.receive_json()

                ws.send_json({"type": "config", "updates": "changes-v1"})
                self.assertEqual(ws.receive_json()["type"], "ready")
                self.assertEqual(frame()["tracks"], [])
                self.assertEqual(frame(), 0)
                vision.face_specs = [{"x": 160, "y": 80, "vector": vec}]
                self.assertEqual(frame()["tracks"][0]["status"], "scanning")
                receipt = frame()
                self.assertEqual(len(receipt["events"]), 1)
                self.assertEqual(frame(), 0)
                vision.face_specs[0]["x"] += 12
                moved = frame()
                self.assertEqual(moved["type"], "boxes")
                self.assertEqual(moved["boxes"][0][0], receipt["tracks"][0]["track_id"])
                self.assertNotIn("events", moved)
                vision.face_specs = []
                self.assertEqual(frame()["tracks"], [])
                ws.send_json({"type": "reset"})
                self.assertEqual(ws.receive_json()["type"], "reset_ok")
                self.assertEqual(frame()["type"], "frame_result")
                ws.send_json({"type": "config"})
                self.assertEqual(ws.receive_json()["type"], "ready")
                for _ in range(2):
                    self.assertEqual(frame()["type"], "frame_result")

    def test_empty_gap_does_not_carry_votes_to_next_person(self):
        vision = FakeMultiFaceVision()
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            vec, = self._seed_employees(core.store, 1)
            core.gallery.refresh()
            session = GroupRecognitionSession(core, camera_id="browser-kiosk", direction="auto")
            image = np.full((480, 640, 3), 128, dtype=np.uint8)
            face = {"x": 160, "y": 80, "vector": vec}
            vision.face_specs = [face]
            self.assertEqual(session.process_frame(image, now_mono=1)["tracks"][0]["frames_collected"], 1)
            vision.face_specs = []
            self.assertFalse(session.process_frame(image, now_mono=2)["tracks"])
            vision.face_specs = [face]
            next_frame = session.process_frame(image, now_mono=17)
            self.assertEqual(next_frame["tracks"][0]["frames_collected"], 1)
            self.assertEqual(next_frame["events"], [])

    def test_frame_updates_never_suppress_an_event_or_reuse_state_across_clients(self):
        channel = FrameUpdates()
        base = dict(type="frame_result", camera_id="kiosk", frame_size={"width": 320, "height": 240},
                    tracks=[], events=[])
        self.assertEqual(channel.encode(base), base)
        self.assertEqual(channel.encode(base), 0)
        self.assertEqual(FrameUpdates().encode(base), base)
        for event_id in ("first", "next"):
            packet = {**base, "events": [{"event_id": event_id}]}
            self.assertEqual(channel.encode(packet), packet)
        self.assertEqual(channel.encode(base), 0)

    def test_individual_and_group_jpeg_budget_preserves_input_and_crop(self):
        rng = np.random.default_rng(11)
        raw = rng.integers(0, 256, (1080, 1920, 3), dtype=np.uint8)
        original = raw.copy()
        for photo in (Analysis(raw, (), {}).jpeg(), encode_evidence(raw, (50, 1100, 850, 300))):
            self.assertLessEqual(len(photo), MAX_EVIDENCE_BYTES)
            with Image.open(BytesIO(photo)) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertGreater(min(image.size), 200)
                image.load()
        self.assertTrue(np.array_equal(raw, original))
        with Image.open(BytesIO(encode_evidence(raw, (300, 420, 400, 320)))) as crop:
            self.assertEqual(crop.size, (280, 280))
        with Image.open(BytesIO(encode_evidence(original[:80, :96]))) as small:
            self.assertEqual(small.size, (96, 80))

    def test_masked_face_requires_stricter_consensus_and_records_mask_flag(self):
        vision = FakeMultiFaceVision()
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            vecs = self._seed_employees(core.store, 5)
            core.gallery.refresh()
            # Masked query vector has cosine ~0.46 (below normal 0.50, above masked 0.42).
            noisy = vecs[0] * 0.46 + vecs[4] * 0.15
            rest = np.zeros(512, dtype=np.float32)
            rest[500] = np.sqrt(max(0.0, 1.0 - float(np.dot(noisy, noisy))))
            masked_vec = (noisy + rest).astype(np.float32)
            masked_vec /= np.linalg.norm(masked_vec)

            vision.face_specs = [
                {"x": 200, "y": 200, "size": 120, "vector": masked_vec, "is_masked": True, "liveness_score": 0.72}
            ]
            # Test HTTP streaming session fallback too!
            sess = client.post("/api/kiosk/sessions", json={"camera_id": "cleanroom-1"}).json()
            sid = sess["session_id"]

            def send_frame():
                return client.post(
                    f"/api/kiosk/sessions/{sid}/frame",
                    files={"image": ("f.jpg", self.jpeg, "image/jpeg")},
                ).json()

            r1 = send_frame()
            r2 = send_frame()
            self.assertEqual(r1["events"], [])
            self.assertEqual(r2["events"], [])  # Needs 3 consensus frames when masked!
            r3 = send_frame()
            self.assertEqual(len(r3["events"]), 1)
            self.assertTrue(r3["events"][0]["is_masked"])
            self.assertEqual(r3["events"][0]["track_frames"], 3)
            self.assertEqual(client.delete(f"/api/kiosk/sessions/{sid}").status_code, 204)

    def test_spoof_track_is_rejected_and_never_creates_event(self):
        vision = FakeMultiFaceVision()
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            vecs = self._seed_employees(core.store, 2)
            core.gallery.refresh()
            vision.face_specs = [{"x": 180, "y": 180, "size": 120, "vector": vecs[0], "liveness_score": 0.15}]
            sess = client.post("/api/kiosk/sessions", json={"liveness_mode": "crowd_balanced"}).json()
            sid = sess["session_id"]
            for _ in range(3):
                res = client.post(
                    f"/api/kiosk/sessions/{sid}/frame",
                    files={"image": ("f.jpg", self.jpeg, "image/jpeg")},
                ).json()
            self.assertEqual(res["tracks"][0]["status"], "spoof")
            self.assertEqual(client.get("/api/v2/attendance-events").json(), [])

    def test_websocket_enforces_token_authentication_when_keys_configured(self):
        secured = replace(self.settings, admin_key="a" * 32, kiosk_key="k" * 32)
        vision = FakeMultiFaceVision()
        with TestClient(create_app(secured, vision=vision, clock=lambda: self.now)) as client:
            with client.websocket_connect("/api/ws/kiosk") as ws:
                ws.send_json({"type": "auth", "token": "wrong-key"})
                reply = ws.receive_json()
                self.assertEqual(reply["code"], "authentication_required")

            with client.websocket_connect("/api/ws/kiosk") as ws:
                ws.send_json({"type": "auth", "token": "k" * 32, "camera_id": "kiosk-1"})
                ready = ws.receive_json()
                self.assertEqual(ready["type"], "ready")
                self.assertEqual(ready["camera_id"], "kiosk-1")

    def test_gallery_match_batch_1000_employees_respects_margin_and_cooldown(self):
        vision = FakeMultiFaceVision()
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            rng = np.random.default_rng(2026)
            targets = []
            import json

            with core.store.connection(write=True) as db:
                for idx in range(1000):
                    templates = rng.normal(size=(5, 512)).astype(np.float32)
                    templates /= np.linalg.norm(templates, axis=1, keepdims=True)
                    if idx < 10:
                        targets.append(templates[0])
                    emp_id = f"emp_{idx + 1:03d}"
                    profile = replace_profile(
                        {"employee_id": emp_id, "name": f"NV {idx + 1:04d}", "created_at": self.now.isoformat(), "active": True},
                        {
                            "image_filename": "x.jpg",
                            "face_model": MODEL_ID,
                            "face_encoding": templates[0].tolist(),
                            "face_templates": templates.tolist(),
                        },
                    )
                    db.execute(
                        "INSERT INTO employees(employee_id,name_key,profile) VALUES(?,?,?)",
                        (emp_id, profile["name"].casefold(), json.dumps(profile)),
                    )
            core.gallery.refresh()
            matches = core.gallery.match_batch(targets, thresholds=0.50, margin=0.08)
            self.assertEqual(len(matches), 10)
            self.assertEqual([m[0] for m in matches], [f"emp_{i + 1:03d}" for i in range(10)])

            # Cooldown prevents duplicate punch within 60s, then records 'out' after cooldown.
            p1 = core.record_group_punch(
                event_id="ev-1", employee_id="emp_001", camera_id="g1", direction="auto",
                confidence=0.95, distance=0.05, is_masked=False, liveness_score=0.95, track_frames=2,
            )
            self.assertTrue(p1["recorded"])
            self.assertEqual(p1["event"]["action"], "in")
            p2 = core.record_group_punch(
                event_id="ev-2", employee_id="emp_001", camera_id="g1", direction="auto",
                confidence=0.95, distance=0.05, is_masked=False, liveness_score=0.95, track_frames=2,
            )
            self.assertFalse(p2["recorded"])
            self.assertTrue(p2["cooldown"])
            self.now += timedelta(seconds=90)
            p3 = core.record_group_punch(
                event_id="ev-3", employee_id="emp_001", camera_id="g1", direction="auto",
                confidence=0.95, distance=0.05, is_masked=False, liveness_score=0.95, track_frames=2,
            )
            self.assertTrue(p3["recorded"])
            self.assertEqual(p3["event"]["action"], "out")


if __name__ == "__main__":
    unittest.main()
