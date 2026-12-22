from collections import OrderedDict
import csv
from datetime import datetime
from hashlib import sha256
from io import StringIO
import re
from threading import Lock
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

import numpy as np

from .assets import LEGACY_MODEL_ID
from .errors import AppError
from .evidence_queue import EvidenceQueue
from .gallery import Gallery
from .integrations import OutboxWorker, validate_webhook_url
from .rtsp_manager import RTSPManager, probe_camera_stream
from .settings import Settings
from .store import replace_profile, templates_for
from .stream_session import GroupRecognitionSession

ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


class AttendanceApplication:
    def __init__(self, settings: Settings, store, photos, vision, clock=None, *, capture_factory=None):
        self.settings, self.store, self.photos, self.vision = settings, store, photos, vision
        self.clock = clock or (lambda: datetime.now(ZoneInfo(settings.timezone)))
        self.gallery = Gallery(store, vision, settings.gallery_max_age_seconds)
        self.evidence_queue = EvidenceQueue(photos, store, maxsize=settings.evidence_queue_size)
        self.outbox_worker = OutboxWorker(
            store,
            timeout=settings.webhook_timeout_seconds,
            poll_seconds=settings.webhook_poll_seconds,
            max_attempts=settings.webhook_max_attempts,
        )
        self.rtsp_manager = (
            RTSPManager(self, capture_factory=capture_factory) if capture_factory is not None else RTSPManager(self)
        )
        self._enrollment_lock = Lock()
        self._preflight_lock = Lock()
        self._receipts = OrderedDict()
        self._receipt_lock = Lock()
        self._mask_votes = OrderedDict()
        self._mask_lock = Lock()
        self._kiosk_sessions: OrderedDict[str, GroupRecognitionSession] = OrderedDict()
        self._kiosk_lock = Lock()

    def warm_up(self):
        self.vision.warm_up()
        self.photos.initialize()
        self.gallery.refresh()
        self.evidence_queue.start()
        self.outbox_worker.start()
        self.rtsp_manager.sync()

    def close(self):
        self.rtsp_manager.close()
        self.evidence_queue.close()
        self.outbox_worker.close()
        self.photos.close()
        self.store.close()

    def capabilities(self) -> dict:
        outbox = self.store.outbox_summary() if hasattr(self.store, "outbox_summary") else {
            "pending": 0, "delivered": 0, "failed": 0, "dead": 0
        }
        return {
            "model_profile": self.settings.model_profile,
            "photo_backend": getattr(self.photos, "backend", "local"),
            "model_id": self.vision.model_id,
            "providers": list(getattr(self.vision, "active_providers", ["CPUExecutionProvider"])),
            "mask_detector_ready": getattr(self.vision, "mask_detector", None) is not None,
            "group_detector_size": self.settings.group_detector_size,
            "max_faces_per_frame": self.settings.max_faces_per_frame,
            "liveness_mode": self.settings.liveness_mode,
            "consensus_frames": self.settings.consensus_frames,
            "masked_consensus_frames": self.settings.masked_consensus_frames,
            "group_cooldown_seconds": self.settings.group_cooldown_seconds,
            "cameras_running": self.rtsp_manager.running_count(),
            "evidence_queue": self.evidence_queue.stats(),
            "outbox": outbox,
        }

    def employees(self, day=None):
        day = day or self.clock().date().isoformat()
        return self.gallery.employees_with_attendance(self.store.list_attendance(day))

    def validate_enrollment(self, raw: bytes, consent: bool, pose: str, reference: bytes | None = None):
        """Stateless: no profile, photo, receipt, gallery refresh or vector in HTTP."""
        if not consent:
            raise AppError("consent_required", "Cần xác nhận nhân viên đã đồng ý trước khi kiểm tra khuôn mặt.")
        if pose != "front" and reference is None:
            raise AppError("reference_required", "Cần ảnh nhìn thẳng đã được kiểm tra trước khi thu góc tiếp theo.")
        if not self._preflight_lock.acquire(blocking=False):
            raise AppError("busy", "Máy chủ đang kiểm tra ảnh khác. Vui lòng giữ yên một chút.", 429)
        try:
            analysis = self.vision.analyze(raw, liveness=False)
            if len(analysis.faces) != 1:
                raise AppError("face_count", "Mỗi ảnh đăng ký phải có đúng một khuôn mặt.")
            if reference is not None:
                try:
                    original = self.vision.analyze(reference, liveness=False)
                except AppError as error:
                    if error.status in {429, 503}:
                        raise
                    raise AppError("reference_invalid", "Ảnh nhìn thẳng chưa đạt. Hãy thu lại từ đầu.") from error
                if len(original.faces) != 1:
                    raise AppError("reference_invalid", "Ảnh nhìn thẳng chưa đạt. Hãy thu lại từ đầu.")
                if not self._same_person(
                    analysis.faces[0].embedding, original.faces[0].embedding, masked=(pose == "masked")
                ):
                    raise AppError(
                        "different_faces", "Ảnh chưa khớp với góc nhìn thẳng. Hãy để cùng một người trước camera."
                    )
            return dict(valid=True, pose=pose, reference_checked=reference is not None, quality=analysis.quality)
        finally:
            self._preflight_lock.release()

    def _same_person(self, vector, reference, *, masked: bool = False):
        threshold = self.settings.masked_cosine_threshold if masked else self.settings.cosine_threshold
        return (
            np.linalg.norm(np.asarray(vector) - reference) <= 0.45
            if self.vision.model_id == LEGACY_MODEL_ID
            else float(np.asarray(vector) @ reference) >= threshold
        )

    def enroll(
        self,
        name: str,
        images: list[tuple[str, bytes]],
        consent: bool,
        employee_id=None,
        *,
        capture_mode="upload",
        pose_labels=None,
    ):
        if not consent:
            raise AppError("consent_required", "Cần xác nhận nhân viên đã đồng ý trước khi lưu khuôn mặt.")
        name = " ".join(name.split())
        if not name or len(name) > 120:
            raise AppError("invalid_name", "Họ tên phải có từ 1 đến 120 ký tự.")
        if capture_mode == "upload":
            with_mask = bool(pose_labels and len(images) >= 2 and pose_labels == ["front"] * (len(images) - 1) + ["masked"])
            if pose_labels and not with_mask:
                raise AppError("pose_set", "Ảnh đeo khẩu trang phải đứng sau các ảnh rõ mặt.")
            if not 1 <= len(images) - int(with_mask) <= 5:
                raise AppError("image_count", "Chọn từ 1 đến 5 ảnh rõ mặt và một ảnh khẩu trang tùy chọn.")
        if not 1 <= len(images) <= 6:
            raise AppError("image_count", "Chọn từ 1 đến 6 ảnh rõ mặt.")
        valid_guided = (
            (len(images) == 5 and pose_labels == ["front", "left", "right", "up", "down"])
            or (len(images) == 6 and pose_labels == ["front", "left", "right", "up", "down", "masked"])
        )
        if capture_mode == "guided" and not valid_guided:
            raise AppError("pose_set", "Cần đủ 5 góc: thẳng, trái, phải, ngẩng và cúi.")
        vectors = []
        has_mask_sample = bool(pose_labels and pose_labels[-1] == "masked")
        for index, (_, raw) in enumerate(images):
            try:
                analysis = self.vision.analyze(raw, liveness=False)
            except AppError as error:
                raise AppError(error.code, error.message, error.status, image_index=index) from error
            if len(analysis.faces) != 1:
                raise AppError("face_count", "Mỗi ảnh đăng ký phải có đúng một khuôn mặt.", image_index=index)
            if has_mask_sample and index != len(images) - 1 and analysis.faces[0].is_masked:
                raise AppError(
                    "clear_face_required", "Cần ảnh rõ mặt trước khi thêm ảnh khẩu trang.", image_index=index
                )
            if has_mask_sample and index == len(images) - 1 and not analysis.faces[0].is_masked:
                raise AppError(
                    "mask_not_detected", "Chưa thấy khẩu trang ở ảnh bổ sung. Chụp lại hoặc bỏ ảnh này.",
                    image_index=index,
                )
            vectors.append(np.asarray(analysis.faces[0].embedding))
        for index, vector in enumerate(vectors[1:], start=1):
            is_masked_slot = bool(pose_labels and index < len(pose_labels) and pose_labels[index] == "masked")
            # Compare the mask sample only with verified, uncovered views.
            references = vectors[:index] if is_masked_slot else vectors[:1]
            if not any(self._same_person(vector, ref, masked=is_masked_slot) for ref in references):
                raise AppError(
                    "different_faces", "Các ảnh chưa khớp cùng một người. Hãy chụp lại rõ mặt.", image_index=index
                )
        with self._enrollment_lock:
            # Include enrollments completed on other workers before duplicate checks.
            self.gallery.refresh()
            duplicate, _ = self.gallery.match(
                vectors[0], threshold=max(0.65, self.settings.cosine_threshold), margin=0, exclude=employee_id
            )
            if duplicate:
                raise AppError("duplicate_face", "Khuôn mặt đã có hồ sơ. Hãy chọn cập nhật nhân viên đó.", 409)
            if has_mask_sample:
                other, _ = self.gallery.match(
                    vectors[-1], threshold=self.settings.masked_cosine_threshold, margin=0, exclude=employee_id
                )
                if other:
                    raise AppError(
                        "ambiguous_mask", "Ảnh khẩu trang giống hồ sơ khác. Hãy chụp lại hoặc bỏ ảnh này.",
                        409, image_index=len(vectors) - 1,
                    )
            now = self.clock().isoformat()
            changes = dict(
                face_encoding=vectors[0].tolist(),
                face_templates=[vector.tolist() for vector in vectors],
                face_model=self.vision.model_id,
                face_updated_at=now,
                consented_at=now,
                image_filename=images[0][0],
            )
            if employee_id:
                employee = self.store.update_face(employee_id, changes)
            else:
                employee = self.store.create_employee(replace_profile(dict(name=name, created_at=now), changes))
            self.gallery.refresh()
        return dict(
            employee_id=employee["employee_id"],
            name=employee["name"],
            image_filename=employee["image_filename"],
            template_count=len(vectors),
        )

    def request_status(self, request_id: str):
        with self._receipt_lock:
            cached = self._receipts.get(request_id)
            if cached and monotonic() - cached[0] < 300:
                return {**cached[1], "replayed": True}
        request = self.store.get_request(request_id)
        if request is None:
            return None
        if (
            request["status"] == "pending"
            and request["created_epoch"] < self.clock().timestamp() - self.settings.pending_timeout_seconds
        ):
            request = self.store.expire_request(request_id, self.clock())
        if request["status"] == "confirmed":
            return {**request["result"], "replayed": True}
        return dict(request_id=request_id, status=request["status"])

    def _masked_progress(self, request_id, employee_id=None, raw=None):
        """Keep only short-lived fingerprints, never frames or face vectors."""
        with self._mask_lock:
            previous = self._mask_votes.pop(request_id, None)
            if employee_id is None:
                return 0
            now = monotonic()
            if previous and previous[0] == employee_id and now - previous[1] <= 8:
                _, started, frames = previous
            else:
                started, frames = now, set()
            if len(frames) < self.settings.masked_consensus_frames:
                frames.add(sha256(raw).digest())
            self._mask_votes[request_id] = (employee_id, started, frames)
            if len(self._mask_votes) > 256:
                self._mask_votes.popitem(last=False)
            return len(frames)

    def recognize(self, raw: bytes, request_id: str, action: str = "auto"):
        previous = self.request_status(request_id)
        if previous and previous["status"] == "confirmed":
            return previous
        if previous and previous["status"] == "abandoned":
            raise AppError("request_expired", "Lượt trước đã hết hạn. Hãy bắt đầu lượt mới.", 409)
        try:
            analysis = self.vision.analyze(raw, liveness=True)
        except AppError:
            self._masked_progress(request_id)
            raise
        if len(analysis.faces) != 1 or not analysis.faces[0].is_masked:
            self._masked_progress(request_id)
        if len(analysis.faces) > 1:
            raise AppError("face_count", "Chỉ một người được đứng trước camera khi chấm công.")
        faces = []
        match = None
        for face in analysis.faces:
            threshold = self.settings.masked_cosine_threshold if face.is_masked else self.settings.cosine_threshold
            employee_id, distance = self.gallery.match(
                face.embedding, threshold=threshold, margin=self.settings.recognition_margin
            )
            required = self.settings.masked_consensus_frames if face.is_masked else 1
            progress = self._masked_progress(request_id, employee_id, raw) if face.is_masked else int(bool(employee_id))
            if progress < required:
                employee_id = None
            employee = next(
                (item for item in self.gallery.snapshot().employees if item["employee_id"] == employee_id), None
            )
            top, right, bottom, left = face.location
            faces.append(
                dict(
                    employee_id=employee_id,
                    name=employee["name"] if employee else "Chưa nhận diện",
                    is_masked=face.is_masked,
                    frames_collected=progress,
                    frames_required=required,
                    distance=distance,
                    location=dict(top=top, right=right, bottom=bottom, left=left),
                )
            )
            if employee:
                match = (employee_id, distance)
        if match is None:
            return dict(
                faces=faces,
                attendance_updated=[],
                attendance=[],
                request_id=request_id,
                status="unmatched",
                action=None,
                replayed=False,
            )
        request = self.store.reserve(
            request_id, match[0], action, self.clock(), self.vision.model_id,
            dict(faces=faces, distance=match[1], is_masked=analysis.faces[0].is_masked,
                 liveness_score=analysis.faces[0].liveness_score, track_frames=progress)
        )
        if request["status"] == "abandoned":
            raise AppError("request_expired", "Lượt trước đã hết hạn. Hãy bắt đầu lượt mới.", 409)
        if request["status"] == "confirmed":
            result = {**request["result"], "replayed": True}
        else:
            path = self.photos.save(request, analysis.jpeg())
            result = self.store.complete(request_id, path)
            self.outbox_worker.notify()
        self._masked_progress(request_id)
        with self._receipt_lock:
            self._receipts[request_id] = (monotonic(), result)
            self._receipts.move_to_end(request_id)
            while len(self._receipts) > 1000:
                self._receipts.popitem(last=False)
        return result

    # --- Group Multi-Face Attendance ---

    def record_group_punch(
        self,
        *,
        event_id: str,
        employee_id: str,
        camera_id: str,
        direction: str,
        confidence: float,
        distance: float,
        is_masked: bool,
        liveness_score: float | None,
        track_frames: int,
        image: np.ndarray | None = None,
        box: tuple[int, int, int, int] | None = None,
    ) -> dict:
        if not hasattr(self.store, "record_group_event"):
            raise AppError("not_supported", "Kho dữ liệu hiện tại chưa hỗ trợ chấm công tập thể.", 501)
        result = self.store.record_group_event(
            event_id=event_id,
            employee_id=employee_id,
            camera_id=camera_id,
            direction=direction,
            now=self.clock(),
            model_id=self.vision.model_id,
            confidence=confidence,
            distance=distance,
            is_masked=is_masked,
            liveness_score=liveness_score,
            track_frames=track_frames,
            cooldown_seconds=self.settings.group_cooldown_seconds,
        )
        if result["recorded"]:
            if image is not None and result["event"] is not None:
                self.evidence_queue.enqueue(
                    event_id=event_id,
                    employee_id=employee_id,
                    attendance_date=result["event"]["attendance_date"],
                    action=result["event"]["action"],
                    image=image,
                    box=box,
                )
            self.outbox_worker.notify()
        return result

    def create_kiosk_session(
        self, *, camera_id: str = "browser-kiosk", direction: str = "auto", liveness_mode: str | None = None
    ) -> tuple[str, GroupRecognitionSession]:
        self._prune_kiosk_sessions()
        session_id = str(uuid4())
        session = GroupRecognitionSession(
            self,
            camera_id=camera_id,
            direction=direction,
            liveness_mode=liveness_mode or self.settings.liveness_mode,
        )
        with self._kiosk_lock:
            self._kiosk_sessions[session_id] = session
            while len(self._kiosk_sessions) > 64:
                self._kiosk_sessions.popitem(last=False)
        return session_id, session

    def get_kiosk_session(self, session_id: str) -> GroupRecognitionSession:
        self._prune_kiosk_sessions()
        with self._kiosk_lock:
            session = self._kiosk_sessions.get(session_id)
            if session is None:
                raise AppError("session_not_found", "Phiên chấm công tập thể đã hết hạn. Hãy bật lại camera.", 404)
            self._kiosk_sessions.move_to_end(session_id)
            return session

    def close_kiosk_session(self, session_id: str) -> None:
        with self._kiosk_lock:
            self._kiosk_sessions.pop(session_id, None)

    def _prune_kiosk_sessions(self):
        cutoff = monotonic() - 300.0
        with self._kiosk_lock:
            stale = [sid for sid, sess in self._kiosk_sessions.items() if sess.last_activity < cutoff]
            for sid in stale:
                self._kiosk_sessions.pop(sid, None)

    # --- Cameras & Edge RTSP ---

    def list_cameras(self) -> list[dict]:
        if not hasattr(self.store, "list_cameras"):
            return []
        statuses = self.rtsp_manager.statuses()
        return [{**cam, "runtime": statuses.get(cam["camera_id"])} for cam in self.store.list_cameras()]

    def upsert_camera(
        self,
        *,
        camera_id: str | None,
        name: str,
        source_type: str,
        source_url: str,
        direction: str,
        liveness_mode: str,
        enabled: bool,
    ) -> dict:
        clean_name = " ".join(name.split())
        if not clean_name:
            raise AppError("invalid_camera", "Tên cổng camera không được để trống.")
        if camera_id is not None and not ID_PATTERN.fullmatch(camera_id.strip()):
            raise AppError("invalid_camera_id", "Mã camera chỉ gồm chữ, số, dấu gạch ngang hoặc gạch dưới.")
        clean_url = source_url.strip()
        if source_type == "rtsp" and not (
            clean_url.startswith("rtsp://") or clean_url.startswith("rtsps://") or clean_url.startswith("http://")
        ):
            raise AppError("invalid_camera_url", "Luồng RTSP phải bắt đầu bằng rtsp://, rtsps:// hoặc http://.")
        saved = self.store.upsert_camera(
            camera_id=camera_id,
            name=clean_name,
            source_type=source_type,
            source_url=clean_url,
            direction=direction,
            liveness_mode=liveness_mode,
            enabled=enabled,
            now_iso=self.clock().isoformat(),
        )
        self.rtsp_manager.sync()
        return {**saved, "runtime": self.rtsp_manager.statuses().get(saved["camera_id"])}

    def delete_camera(self, camera_id: str) -> None:
        if not self.store.delete_camera(camera_id):
            raise AppError("camera_not_found", "Không tìm thấy camera.", 404)
        self.rtsp_manager.sync()

    def probe_camera(self, source_type: str, source_url: str) -> dict:
        return probe_camera_stream(source_type, source_url, capture_factory=self.rtsp_manager._capture_factory)

    def list_directory(self) -> list[dict]:
        rows = self.store.list_employees()
        result = []
        for emp in rows:
            active = emp.get("active", True) is not False
            templates = templates_for({**emp, "active": True}, self.vision.model_id)
            result.append(
                {
                    "employee_id": emp["employee_id"],
                    "name": emp["name"],
                    "department": emp.get("department") or "",
                    "active": active,
                    "has_biometrics": bool(templates),
                    "template_count": len(templates),
                    "face_model": emp.get("face_model"),
                    "updated_at": emp.get("updated_at") or emp.get("face_updated_at") or emp.get("created_at"),
                }
            )
        return result

    # --- Raw Events & ERP/HRM Integrations ---

    def list_events(
        self,
        *,
        after_seq: int = 0,
        day: str | None = None,
        camera_id: str | None = None,
        employee_id: str | None = None,
        masked_only: bool = False,
        limit: int = 200,
        descending: bool = False,
    ) -> list[dict]:
        rows = self.store.list_events(
            after_seq=after_seq,
            day=day,
            camera_id=camera_id,
            employee_id=employee_id,
            masked_only=masked_only,
            limit=limit,
            descending=descending,
        )
        return [
            {
                "seq": row["seq"],
                "event_id": row["event_id"],
                "employee_id": row["employee_id"],
                "employee_name": row["employee_name"],
                "camera_id": row["camera_id"],
                "action": row["action"],
                "attendance_date": row["attendance_date"],
                "occurred_at": row["occurred_at"],
                "confidence": round(float(row["confidence"]), 4),
                "distance": round(float(row["distance"]), 4),
                "is_masked": bool(row["is_masked"]),
                "liveness_score": round(float(row["liveness_score"]), 4) if row["liveness_score"] is not None else None,
                "track_frames": int(row["track_frames"]),
                "model_id": row["model_id"],
                "has_evidence": bool(row.get("evidence_path")),
            }
            for row in rows
        ]

    def export_events_csv(self, *, day: str | None = None, camera_id: str | None = None) -> str:
        events = self.list_events(day=day, camera_id=camera_id, limit=1000, descending=False)
        buffer = StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "seq",
                "event_id",
                "employee_id",
                "employee_name",
                "attendance_date",
                "occurred_at",
                "action",
                "camera_id",
                "confidence",
                "is_masked",
                "track_frames",
                "has_evidence",
            ]
        )
        for ev in events:
            writer.writerow(
                [
                    ev["seq"],
                    ev["event_id"],
                    ev["employee_id"],
                    ev["employee_name"],
                    ev["attendance_date"],
                    ev["occurred_at"],
                    ev["action"],
                    ev["camera_id"],
                    ev["confidence"],
                    "true" if ev["is_masked"] else "false",
                    ev["track_frames"],
                    "true" if ev["has_evidence"] else "false",
                ]
            )
        return "\ufeff" + buffer.getvalue()

    def sync_employees(self, items: list[dict]) -> dict:
        for item in items:
            if not ID_PATTERN.fullmatch(item["employee_id"].strip()):
                raise AppError("invalid_employee_id", f"Mã nhân viên không hợp lệ: {item['employee_id']}")
        with self._enrollment_lock:
            result = self.store.sync_employees(items, self.clock().isoformat())
            self.gallery.refresh()
            return result

    def set_employee_active(self, employee_id: str, active: bool) -> dict:
        with self._enrollment_lock:
            updated = self.store.set_employee_active(employee_id, active, self.clock().isoformat())
            self.gallery.refresh()
            return {"employee_id": updated["employee_id"], "active": bool(updated.get("active", True))}

    def list_webhooks(self) -> list[dict]:
        return self.store.list_webhooks()

    def create_webhook(self, *, name: str, url: str, secret: str, events: list[str], enabled: bool) -> dict:
        try:
            clean_url = validate_webhook_url(url)
        except ValueError as error:
            raise AppError("invalid_webhook_url", str(error)) from error
        clean_name = " ".join(name.split())
        if not clean_name:
            raise AppError("invalid_webhook", "Tên webhook không được để trống.")
        return self.store.create_webhook(
            name=clean_name,
            url=clean_url,
            secret=secret,
            events=events or ["attendance.recorded"],
            enabled=enabled,
            now_iso=self.clock().isoformat(),
        )

    def update_webhook(self, endpoint_id: str, **changes) -> dict:
        if changes.get("url") is not None:
            try:
                changes["url"] = validate_webhook_url(changes["url"])
            except ValueError as error:
                raise AppError("invalid_webhook_url", str(error)) from error
        if changes.get("name") is not None:
            changes["name"] = " ".join(changes["name"].split())
        return self.store.update_webhook(endpoint_id, now_iso=self.clock().isoformat(), **changes)

    def delete_webhook(self, endpoint_id: str) -> None:
        if not self.store.delete_webhook(endpoint_id):
            raise AppError("webhook_not_found", "Không tìm thấy webhook.", 404)

    def test_webhook(self, endpoint_id: str) -> dict:
        endpoint = self.store.get_webhook(endpoint_id, include_secret=True)
        if endpoint is None:
            raise AppError("webhook_not_found", "Không tìm thấy webhook.", 404)
        return self.outbox_worker.send_test(endpoint)

    def list_outbox(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        rows = self.store.list_outbox(status=status, limit=limit)
        return [
            {
                "outbox_id": row["outbox_id"],
                "event_id": row["event_id"],
                "endpoint_id": row["endpoint_id"],
                "endpoint_name": row["endpoint_name"],
                "endpoint_url": row["endpoint_url"],
                "event_type": row["event_type"],
                "status": row["status"],
                "attempts": row["attempts"],
                "last_status_code": row["last_status_code"],
                "last_error": row["last_error"],
                "created_at": row["created_at"],
                "delivered_at": row["delivered_at"],
            }
            for row in rows
        ]

    def retry_outbox(self, outbox_id: int) -> dict:
        row = self.store.retry_outbox(outbox_id, self.clock().timestamp())
        self.outbox_worker.notify()
        return {
            "outbox_id": row["outbox_id"],
            "event_id": row["event_id"],
            "endpoint_id": row["endpoint_id"],
            "endpoint_name": row["endpoint_name"],
            "endpoint_url": row["endpoint_url"],
            "event_type": row["event_type"],
            "status": row["status"],
            "attempts": row["attempts"],
            "last_status_code": row["last_status_code"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "delivered_at": row["delivered_at"],
        }
