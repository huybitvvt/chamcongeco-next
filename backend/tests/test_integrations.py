from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import tempfile
from time import sleep
import unittest
from zoneinfo import ZoneInfo

import cv2
from fastapi.testclient import TestClient
import httpx
import numpy as np

from backend.runtime.app import create_app
from backend.runtime.assets import MODEL_ID
from backend.runtime.integrations import OutboxWorker, sign_payload
from backend.runtime.rtsp_manager import CameraWorker
from backend.runtime.settings import Settings
from backend.runtime.store import replace_profile
from test_multiface import FakeMultiFaceVision


class FakeVideoCapture:
    def __init__(self, frame: np.ndarray, *, fail_after: int | None = None):
        self.frame = frame
        self.fail_after = fail_after
        self.reads = 0
        self.opened = True

    def isOpened(self):
        return self.opened

    def set(self, *_args):
        return True

    def read(self):
        self.reads += 1
        if self.fail_after is not None and self.reads > self.fail_after:
            return False, None
        return True, self.frame.copy()

    def release(self):
        self.opened = False


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.temp.name), webhook_poll_seconds=60.0)
        self.now = datetime(2026, 11, 14, 8, 0, tzinfo=ZoneInfo(self.settings.timezone))

    def tearDown(self):
        self.temp.cleanup()

    def test_hr_sync_preserves_biometrics_and_offboarding_removes_from_gallery(self):
        vec = np.eye(1, 512, dtype=np.float32).ravel()
        vision = FakeMultiFaceVision([{"x": 100, "y": 100, "size": 120, "vector": vec}])
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            core.outbox_worker.close()
            core.store.create_employee(
                replace_profile(
                    {"employee_id": "NV001", "name": "Trần Văn An", "created_at": self.now.isoformat()},
                    {
                        "image_filename": "an.jpg",
                        "face_model": MODEL_ID,
                        "face_encoding": vec.tolist(),
                        "face_templates": [vec.tolist()],
                    },
                )
            )
            core.gallery.refresh()
            self.assertEqual(core.gallery.match(vec, threshold=0.5, margin=0.08)[0], "NV001")

            sync = client.post(
                "/api/v2/employees/sync",
                json={
                    "employees": [
                        {"employee_id": "NV001", "name": "Trần Văn An", "department": "Cơ khí", "active": True},
                        {"employee_id": "NV002", "name": "Lê Thị Bình", "department": "Kho", "active": True},
                    ]
                },
            )
            self.assertEqual(sync.status_code, 200, sync.text)
            self.assertEqual(sync.json(), {"created": 1, "updated": 1, "deactivated": 0, "total": 2})
            # Existing face template is preserved after HR metadata sync!
            self.assertEqual(core.gallery.match(vec, threshold=0.5, margin=0.08)[0], "NV001")

            # Deactivating employee removes vector from RAM gallery immediately.
            off = client.put("/api/v2/employees/NV001/active", json={"active": False})
            self.assertEqual(off.status_code, 200)
            self.assertIsNone(core.gallery.match(vec, threshold=0.5, margin=0.08)[0])

    def test_webhook_hmac_signing_outbox_retry_dlq_and_csv_export(self):
        vec = np.eye(1, 512, dtype=np.float32).ravel()
        vision = FakeMultiFaceVision([{"x": 100, "y": 100, "size": 120, "vector": vec}])
        with TestClient(create_app(self.settings, vision=vision, clock=lambda: self.now)) as client:
            core = client.app.state.core
            core.outbox_worker.close()
            core.store.create_employee(
                replace_profile(
                    {"employee_id": "NV100", "name": "Phạm Minh Đức", "created_at": self.now.isoformat()},
                    {
                        "image_filename": "duc.jpg",
                        "face_model": MODEL_ID,
                        "face_encoding": vec.tolist(),
                        "face_templates": [vec.tolist()],
                    },
                )
            )
            core.gallery.refresh()

            # Create webhook endpoint; secret must never leak back over HTTP GET.
            created = client.post(
                "/api/v2/webhooks",
                json={
                    "name": "ERP Nội bộ",
                    "url": "https://erp.internal.local/hooks/attendance",
                    "secret": "super-secret-hmac-key",
                    "events": ["attendance.recorded"],
                    "enabled": True,
                },
            )
            self.assertEqual(created.status_code, 201, created.text)
            wh = created.json()
            self.assertTrue(wh["has_secret"])
            self.assertNotIn("secret", wh)

            # Record a group attendance event -> enqueues outbox item atomically.
            core.record_group_punch(
                event_id="evt-100",
                employee_id="NV100",
                camera_id="gate-01",
                direction="in",
                confidence=0.94,
                distance=0.06,
                is_masked=True,
                liveness_score=0.91,
                track_frames=3,
            )

            delivered_requests = []
            should_fail = [True]

            def handler(request: httpx.Request) -> httpx.Response:
                delivered_requests.append(request)
                if should_fail[0]:
                    return httpx.Response(503, text="ERP maintenance")
                return httpx.Response(200, json={"ok": True})

            mock_client = httpx.Client(transport=httpx.MockTransport(handler))
            worker = OutboxWorker(core.store, max_attempts=2, client=mock_client)
            try:
                # Attempt 1 fails -> marked 'failed' with backoff.
                self.assertEqual(worker.deliver_once(now_epoch=self.now.timestamp() + 1), 0)
                outbox = client.get("/api/v2/outbox").json()
                self.assertEqual(outbox[0]["status"], "failed")
                self.assertEqual(outbox[0]["attempts"], 1)

                # Attempt 2 fails -> hits max_attempts=2 -> marked 'dead' (DLQ).
                self.assertEqual(worker.deliver_once(now_epoch=self.now.timestamp() + 100), 0)
                outbox = client.get("/api/v2/outbox").json()
                self.assertEqual(outbox[0]["status"], "dead")

                # Admin clicks Retry -> resets to pending, then succeeds with valid HMAC signature!
                should_fail[0] = False
                retried = client.post(f"/api/v2/outbox/{outbox[0]['outbox_id']}/retry")
                self.assertEqual(retried.status_code, 200)
                self.assertEqual(worker.deliver_once(now_epoch=self.now.timestamp() + 200), 1)

                req = delivered_requests[-1]
                expected_sig = sign_payload("super-secret-hmac-key", req.headers["X-Attendly-Timestamp"], req.content)
                self.assertEqual(req.headers["X-Attendly-Signature-256"], expected_sig)
                payload = json.loads(req.content)
                self.assertEqual(payload["employee_id"], "NV100")
                self.assertTrue(payload["is_masked"])

                outbox_done = client.get("/api/v2/outbox?status=delivered").json()
                self.assertEqual(len(outbox_done), 1)
            finally:
                mock_client.close()

            # Verify CSV export has UTF-8 BOM and expected columns.
            csv_res = client.get("/api/v2/attendance-events/export")
            self.assertEqual(csv_res.status_code, 200)
            self.assertTrue(csv_res.content.startswith(b"\xef\xbb\xbf"))
            text = csv_res.content.decode("utf-8-sig")
            self.assertIn("Phạm Minh Đức", text)
            self.assertIn("gate-01", text)

    def test_station_idle_throttle_and_on_demand_preview(self):
        from unittest.mock import patch

        with TestClient(create_app(self.settings, vision=FakeMultiFaceVision())) as client:
            worker = CameraWorker(client.app.state.core, {"camera_id": "test"})
            self.assertEqual(worker._interval(10, 0), 1)
            self.assertAlmostEqual(worker._interval(11, 1), 1 / 6)
            self.assertAlmostEqual(worker._interval(13, 0), 1 / 6)
            self.assertEqual(worker._interval(14, 0), 1)
            with patch("backend.runtime.rtsp_manager.cv2.imencode", wraps=cv2.imencode) as encode:
                worker._publish({"metrics": {"fps": 1, "active_tracks": 0}}, np.zeros((32, 32, 3), np.uint8))
                encode.assert_not_called()
                self.assertIsNotNone(worker.latest_jpeg())
                self.assertIsNotNone(worker.latest_jpeg())
                encode.assert_called_once()

    def test_rtsp_camera_worker_ingests_frames_and_publishes_snapshot_and_events(self):
        vec = np.eye(1, 512, dtype=np.float32).ravel()
        vision = FakeMultiFaceVision([{"x": 120, "y": 120, "size": 120, "vector": vec}])
        frame = np.full((720, 1280, 3), 128, dtype=np.uint8)
        captures = []

        def factory(source_type, source_url):
            cap = FakeVideoCapture(frame)
            captures.append((source_type, source_url, cap))
            return cap

        with TestClient(
            create_app(self.settings, vision=vision, clock=lambda: self.now, capture_factory=factory)
        ) as client:
            core = client.app.state.core
            core.store.create_employee(
                replace_profile(
                    {"employee_id": "NV200", "name": "Võ Thị Hoa", "created_at": self.now.isoformat()},
                    {
                        "image_filename": "hoa.jpg",
                        "face_model": MODEL_ID,
                        "face_encoding": vec.tolist(),
                        "face_templates": [vec.tolist()],
                    },
                )
            )
            core.gallery.refresh()

            cam = client.post(
                "/api/cameras",
                json={
                    "camera_id": "gate_north",
                    "name": "Cổng Bắc",
                    "source_type": "rtsp",
                    "source_url": "rtsp://127.0.0.1:554/stream1",
                    "direction": "in",
                    "liveness_mode": "crowd_balanced",
                    "enabled": True,
                },
            )
            self.assertEqual(cam.status_code, 201, cam.text)

            # Wait briefly for worker thread to process >= 2 frames and record attendance.
            for _ in range(40):
                if client.get("/api/v2/attendance-events").json():
                    break
                sleep(0.05)

            events = client.get("/api/v2/attendance-events").json()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["employee_id"], "NV200")
            self.assertEqual(events[0]["camera_id"], "gate_north")
            snap = client.get("/api/cameras/gate_north/snapshot")
            self.assertEqual(snap.status_code, 200)
            self.assertEqual(snap.headers["content-type"], "image/jpeg")

            # Deleting camera cleanly stops the worker.
            self.assertEqual(client.delete("/api/cameras/gate_north").status_code, 204)
            self.assertIsNone(core.rtsp_manager.get_worker("gate_north"))

    def test_admin_only_rbac_for_cameras_webhooks_and_hr_sync(self):
        secured = replace(self.settings, admin_key="a" * 32, kiosk_key="k" * 32)
        vision = FakeMultiFaceVision()
        with TestClient(create_app(secured, vision=vision, clock=lambda: self.now)) as client:
            kiosk = {"Authorization": "Bearer " + "k" * 32}
            admin = {"Authorization": "Bearer " + "a" * 32}
            # Kiosk can view capabilities, cameras, events, and open kiosk sessions; cannot mutate admin resources.
            self.assertEqual(client.get("/api/system/capabilities", headers=kiosk).status_code, 200)
            self.assertEqual(client.get("/api/cameras", headers=kiosk).status_code, 200)
            self.assertEqual(client.get("/api/v2/attendance-events", headers=kiosk).status_code, 200)
            self.assertEqual(
                client.post(
                    "/api/cameras",
                    headers=kiosk,
                    json={"name": "X", "source_type": "rtsp", "source_url": "rtsp://127.0.0.1/s"},
                ).status_code,
                403,
            )
            self.assertEqual(client.get("/api/v2/webhooks", headers=kiosk).status_code, 403)
            self.assertEqual(client.get("/api/v2/outbox", headers=kiosk).status_code, 403)
            self.assertEqual(client.get("/api/v2/webhooks", headers=admin).status_code, 200)
            self.assertEqual(client.get("/api/v2/outbox", headers=admin).status_code, 200)
            self.assertEqual(client.get("/api/v2/employees", headers=admin).status_code, 200)
            self.assertEqual(client.get("/api/v2/employees", headers=kiosk).status_code, 403)

    def test_camera_probe_and_six_photo_masked_guided_enrollment_and_directory(self):
        vec = np.eye(1, 512, dtype=np.float32).ravel()
        noisy = vec * 0.46
        rest = np.zeros(512, dtype=np.float32)
        rest[501] = np.sqrt(max(0.0, 1.0 - float(np.dot(noisy, noisy))))
        masked_vec = (noisy + rest).astype(np.float32)
        masked_vec /= np.linalg.norm(masked_vec)

        vision = FakeMultiFaceVision([{"x": 100, "y": 100, "size": 120, "vector": vec}])
        call_count = [0]
        original_analyze = vision.analyze

        def analyze_seq(raw, *, liveness=True):
            call_count[0] += 1
            res = original_analyze(raw, liveness=liveness)
            if call_count[0] == 6:
                from backend.runtime.vision import Analysis, Face

                return Analysis(res.image, (Face(res.faces[0].location, masked_vec.copy(), is_masked=True),), {})
            return res

        vision.analyze = analyze_seq
        frame = np.full((720, 1280, 3), 128, dtype=np.uint8)

        with TestClient(
            create_app(
                self.settings,
                vision=vision,
                clock=lambda: self.now,
                capture_factory=lambda st, url: FakeVideoCapture(frame),
            )
        ) as client:
            probe_ok = client.post(
                "/api/cameras/probe", json={"source_type": "rtsp", "source_url": "rtsp://127.0.0.1:554/s1"}
            )
            self.assertEqual(probe_ok.status_code, 200)
            self.assertTrue(probe_ok.json()["ok"])
            self.assertEqual(probe_ok.json()["width"], 1280)

            probe_bad = client.post("/api/cameras/probe", json={"source_type": "rtsp", "source_url": "ftp://bad"})
            self.assertEqual(probe_bad.status_code, 200)
            self.assertFalse(probe_bad.json()["ok"])

            # 6-photo guided enrollment including optional masked sample passes using masked_cosine_threshold!
            enrolled = client.post(
                "/api/employees",
                data={
                    "name": "Nguyễn Khẩu Trang",
                    "consent": "true",
                    "capture_mode": "guided",
                    "pose_labels": json.dumps(["front", "left", "right", "up", "down", "masked"]),
                },
                files=[("image", (f"p{i}.jpg", b"fake", "image/jpeg")) for i in range(6)],
            )
            self.assertEqual(enrolled.status_code, 201, enrolled.text)
            self.assertEqual(enrolled.json()["template_count"], 6)

            directory = client.get("/api/v2/employees").json()
            self.assertEqual(len(directory), 1)
            self.assertEqual(directory[0]["template_count"], 6)
            self.assertTrue(directory[0]["active"])
            self.assertNotIn("face_encoding", json.dumps(directory))


if __name__ == "__main__":
    unittest.main()
