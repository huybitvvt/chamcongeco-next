import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import date as Date
import hmac
import json
import logging
from pathlib import Path
from queue import Empty
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, File, Form, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException
from backend.logging_config import configure_logging

from .errors import AppError
from .frame_updates import FrameUpdates
from .cloudfly import CloudFlyPhotos
from .photos import LocalPhotos, SupabasePhotos
from .quality import quality_policy
from .schemas import (
    AttendanceEventOut,
    CameraOut,
    CameraProbeRequest,
    CameraProbeResult,
    CameraUpsert,
    EmployeeActiveUpdate,
    EmployeeAttendance,
    EmployeeCreated,
    EmployeeDirectoryOut,
    EmployeeSyncRequest,
    EmployeeSyncResult,
    EnrollmentValidation,
    GroupFrameResult,
    KioskSessionCreate,
    KioskSessionOut,
    OutboxEntryOut,
    PendingRequest,
    QualityPolicy,
    RecognitionResponse,
    Session,
    SystemCapabilities,
    WebhookCreate,
    WebhookOut,
    WebhookTestResult,
    WebhookUpdate,
)
from .service import AttendanceApplication
from .settings import Settings
from .store import SqliteStore
from .stream_session import GroupRecognitionSession
from .supabase import SupabaseStore, create_client
from .vision import Vision, decode_fast

logger = logging.getLogger(__name__)


class BodyLimit:
    def __init__(self, app, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = self.limit + 1
        if length > self.limit:
            return await JSONResponse(
                {"code": "upload_too_large", "detail": "Tổng dung lượng ảnh quá lớn."}, status_code=413
            )(scope, receive, send)
        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    raise HTTPException(413, "Tổng dung lượng ảnh quá lớn.")
            return message

        return await self.app(scope, bounded_receive, send)


def build_core(settings, *, vision=None, store=None, photos=None, clock=None, capture_factory=None):
    if store is None:
        if settings.storage_backend == "supabase":
            client = create_client(settings.supabase_url, settings.supabase_secret_key)
            store = SupabaseStore(
                client,
                cooldown=settings.min_punch_interval_seconds,
                pending_timeout=settings.pending_timeout_seconds,
                group_cooldown=settings.group_cooldown_seconds,
            )
            if settings.photo_backend == "auto":
                photos = photos or SupabasePhotos(client)
        else:
            store = SqliteStore(
                settings.data_dir / "attendance.sqlite3",
                cooldown=settings.min_punch_interval_seconds,
                pending_timeout=settings.pending_timeout_seconds,
                group_cooldown=settings.group_cooldown_seconds,
            )
    if photos is None and settings.photo_backend == "cloudfly":
        record = store.record_cloudfly_receipt if isinstance(store, SupabaseStore) else None
        photos = CloudFlyPhotos(settings, record=record)
    photos = photos or LocalPhotos(settings.data_dir / "photos")
    return AttendanceApplication(
        settings, store, photos, vision or Vision(settings), clock, capture_factory=capture_factory
    )


def create_app(
    settings: Settings | None = None, *, vision=None, store=None, photos=None, clock=None, capture_factory=None
):
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application):
        configure_logging(settings.log_level)
        core = build_core(
            settings,
            vision=vision,
            store=store,
            photos=photos,
            clock=clock,
            capture_factory=capture_factory,
        )
        application.state.core = core
        refresher = None
        try:
            await asyncio.to_thread(core.warm_up)
            logger.info(
                "runtime_ready | engine=%s | profile=%s | storage=%s | employees=%d",
                settings.engine,
                settings.model_profile,
                settings.storage_backend,
                len(core.gallery.snapshot().employees),
            )

            async def refresh_gallery():
                while True:
                    await asyncio.sleep(settings.gallery_refresh_seconds)
                    try:
                        await asyncio.to_thread(core.gallery.refresh)
                    except Exception:
                        logger.error("gallery_refresh_failed; stale snapshots fail closed after configured max age")

            refresher = asyncio.create_task(refresh_gallery())
            yield
        finally:
            if refresher is not None:
                refresher.cancel()
                with suppress(asyncio.CancelledError):
                    await refresher
            core.close()

    application = FastAPI(title="Attendly Attendance API", version="0.3.0", lifespan=lifespan)

    @application.exception_handler(AppError)
    async def application_error(request, error: AppError):
        return JSONResponse(
            {
                "code": error.code,
                "detail": error.message,
                **({"image_index": error.image_index} if error.image_index is not None else {}),
            },
            status_code=error.status,
            headers={"Retry-After": "1"} if error.status in {429, 503} else None,
        )

    @application.exception_handler(Exception)
    async def unexpected_error(request, error):
        logger.error("request_failed | type=%s", type(error).__name__)
        return JSONResponse(
            {"code": "internal_error", "detail": "Máy chủ chưa xử lý được yêu cầu. Vui lòng thử lại."}, status_code=500
        )

    @application.middleware("http")
    async def request_headers(request: Request, call_next):
        start = perf_counter()
        response = await call_next(request)
        response.headers.update(
            {
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
            }
        )
        response.headers["Server-Timing"] = f"total;dur={(perf_counter() - start) * 1000:.1f}"
        logger.info(
            "http_completed | method=%s | route=%s | status=%d | duration_ms=%.1f",
            request.method,
            request.scope.get("route").path if request.scope.get("route") else "unknown",
            response.status_code,
            (perf_counter() - start) * 1000,
        )
        return response

    def verify_token(token: str) -> str:
        if not settings.admin_key:
            return "admin"
        if hmac.compare_digest(token.encode(), settings.admin_key.encode()):
            return "admin"
        if settings.kiosk_key and hmac.compare_digest(token.encode(), settings.kiosk_key.encode()):
            return "kiosk"
        raise AppError("authentication_required", "Nhập mã truy cập của trạm để tiếp tục.", 401)

    def role(request: Request):
        if not settings.admin_key:
            return "admin"
        value = request.headers.get("authorization", "")
        token = value[7:] if value.startswith("Bearer ") else ""
        return verify_token(token)

    def admin(current: Annotated[str, Depends(role)]):
        if current != "admin":
            raise AppError("admin_required", "Chỉ quản trị viên được thực hiện thao tác này.", 403)

    def core(request: Request):
        return request.app.state.core

    def read_images(files: list[UploadFile]):
        try:
            if not 1 <= len(files) <= 6:
                raise AppError("image_count", "Chọn từ 1 đến 6 ảnh.")
            result = []
            for index, file in enumerate(files):
                filename = Path((file.filename or "").replace("\\", "/")).name[:160]
                if Path(filename).suffix.lower() not in {".jpg", ".jpeg", ".png"} or file.content_type not in {
                    "image/jpeg",
                    "image/png",
                }:
                    raise AppError("image_type", "Chỉ nhận ảnh JPG hoặc PNG.", 415, image_index=index)
                raw = file.file.read(settings.max_upload_bytes + 1)
                if len(raw) > settings.max_upload_bytes:
                    raise AppError("upload_too_large", "Mỗi ảnh được phép tối đa 5 MB.", 413, image_index=index)
                if not raw:
                    raise AppError("empty_image", "Tệp ảnh rỗng.", image_index=index)
                result.append((filename, raw))
            return result
        finally:
            for file in files:
                file.file.close()

    @application.head("/healthz", include_in_schema=False)
    @application.get("/healthz")
    def health():
        return {"status": "ok"}

    def poses(raw: str):
        try:
            if len(raw) > 256:
                raise ValueError("too many poses")
            value = json.loads(raw) if raw else None
            if value is not None and (
                not isinstance(value, list) or len(value) > 6 or any(not isinstance(item, str) for item in value)
            ):
                raise ValueError("invalid poses")
            return value
        except (ValueError, TypeError) as error:
            raise AppError("pose_set", "Danh sách góc khuôn mặt không hợp lệ.") from error

    @application.get("/readyz")
    def ready(current: Annotated[AttendanceApplication, Depends(core)]):
        current.gallery.snapshot()
        current.store.check_health()
        if not current.vision.ready:
            raise AppError("models_unavailable", "Bộ nhận diện chưa sẵn sàng.", 503)
        return {"status": "ready"}

    @application.get("/api/session", response_model=Session)
    def session(current: Annotated[str, Depends(role)]):
        return {"role": current, "authentication_required": bool(settings.admin_key)}

    @application.get("/api/system/capabilities", dependencies=[Depends(role)], response_model=SystemCapabilities)
    def system_capabilities(current: Annotated[AttendanceApplication, Depends(core)]):
        return current.capabilities()

    @application.get("/api/enrollment/policy", dependencies=[Depends(admin)], response_model=QualityPolicy)
    def enrollment_policy():
        return quality_policy(settings)

    @application.post("/api/enrollment/validate", dependencies=[Depends(admin)], response_model=EnrollmentValidation)
    def validate_enrollment(
        current: Annotated[AttendanceApplication, Depends(core)],
        image: Annotated[UploadFile, File()],
        consent: Annotated[bool, Form()] = False,
        pose: Annotated[Literal["front", "left", "right", "up", "down", "masked"], Form()] = "front",
        reference: Annotated[UploadFile | None, File()] = None,
    ):
        images = read_images([image] + ([reference] if reference else []))
        return current.validate_enrollment(images[0][1], consent, pose, images[1][1] if reference else None)

    @application.get("/api/employees", dependencies=[Depends(role)], response_model=list[EmployeeAttendance])
    def employees(current: Annotated[AttendanceApplication, Depends(core)]):
        return current.employees()

    @application.get("/api/attendance", dependencies=[Depends(role)], response_model=list[EmployeeAttendance])
    def attendance(current: Annotated[AttendanceApplication, Depends(core)], date: Date | None = None):
        return current.employees(date.isoformat() if date else None)

    @application.post("/api/employees", status_code=201, dependencies=[Depends(admin)], response_model=EmployeeCreated)
    def enroll(
        current: Annotated[AttendanceApplication, Depends(core)],
        name: Annotated[str, Form()],
        image: Annotated[list[UploadFile], File()],
        consent: Annotated[bool, Form()] = False,
        capture_mode: Annotated[Literal["upload", "guided"], Form()] = "upload",
        pose_labels: Annotated[str, Form()] = "",
    ):
        return current.enroll(
            name, read_images(image), consent, capture_mode=capture_mode, pose_labels=poses(pose_labels)
        )

    @application.put("/api/employees/{employee_id}/face", dependencies=[Depends(admin)], response_model=EmployeeCreated)
    def reenroll(
        employee_id: str,
        current: Annotated[AttendanceApplication, Depends(core)],
        name: Annotated[str, Form()],
        image: Annotated[list[UploadFile], File()],
        consent: Annotated[bool, Form()] = False,
        capture_mode: Annotated[Literal["upload", "guided"], Form()] = "upload",
        pose_labels: Annotated[str, Form()] = "",
    ):
        return current.enroll(
            name, read_images(image), consent, employee_id, capture_mode=capture_mode, pose_labels=poses(pose_labels)
        )

    @application.post("/api/recognize", dependencies=[Depends(role)], response_model=RecognitionResponse)
    def recognize(
        current: Annotated[AttendanceApplication, Depends(core)],
        image: Annotated[UploadFile, File()],
        request_id: Annotated[UUID, Form()],
        action: Annotated[Literal["auto", "in", "out"], Form()] = "auto",
    ):
        return current.recognize(read_images([image])[0][1], str(request_id), action)

    @application.get(
        "/api/recognition-requests/{request_id}",
        dependencies=[Depends(role)],
        response_model=RecognitionResponse | PendingRequest,
    )
    def receipt(request_id: UUID, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.request_status(str(request_id)) or {"request_id": str(request_id), "status": "not_found"}

    # --- Group Multi-Face Streaming (WebSocket + HTTP Keep-Alive Session Fallback) ---

    @application.post("/api/kiosk/sessions", dependencies=[Depends(role)], response_model=KioskSessionOut)
    def create_kiosk_session(body: KioskSessionCreate, current: Annotated[AttendanceApplication, Depends(core)]):
        session_id, sess = current.create_kiosk_session(
            camera_id=body.camera_id, direction=body.direction, liveness_mode=body.liveness_mode
        )
        return {
            "session_id": session_id,
            "camera_id": sess.camera_id,
            "direction": sess.direction,
            "liveness_mode": sess.liveness_mode,
        }

    @application.post(
        "/api/kiosk/sessions/{session_id}/frame",
        dependencies=[Depends(role)],
        response_model=GroupFrameResult,
    )
    def process_kiosk_frame(
        session_id: str,
        current: Annotated[AttendanceApplication, Depends(core)],
        image: Annotated[UploadFile, File()],
    ):
        sess = current.get_kiosk_session(session_id)
        raw = read_images([image])[0][1]
        bgr = decode_fast(raw, settings.max_image_pixels)
        return sess.process_frame(bgr)

    @application.delete("/api/kiosk/sessions/{session_id}", dependencies=[Depends(role)], status_code=204)
    def close_kiosk_session(session_id: str, current: Annotated[AttendanceApplication, Depends(core)]):
        current.close_kiosk_session(session_id)
        return Response(status_code=204)

    async def _authenticate_ws(websocket: WebSocket, initial_msg: dict | None = None) -> str:
        header = websocket.headers.get("authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        if not token and initial_msg and isinstance(initial_msg.get("token"), str):
            token = initial_msg["token"]
        return verify_token(token)

    @application.websocket("/api/ws/kiosk")
    async def ws_kiosk(websocket: WebSocket):
        await websocket.accept()
        current: AttendanceApplication = websocket.app.state.core
        group_session: GroupRecognitionSession | None = None
        updates = None
        try:
            # Optional header auth works immediately; browser clients send first JSON config+token frame.
            header_auth = not settings.admin_key or websocket.headers.get("authorization", "").startswith("Bearer ")
            if header_auth:
                await _authenticate_ws(websocket)
                group_session = GroupRecognitionSession(current)

            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("text") is not None:
                    try:
                        payload = json.loads(message["text"])
                    except ValueError:
                        await websocket.send_json({"type": "error", "code": "invalid_json", "detail": "Dữ liệu không hợp lệ."})
                        continue
                    msg_type = payload.get("type")
                    if msg_type in {"auth", "config"}:
                        await _authenticate_ws(websocket, payload)
                        updates = FrameUpdates() if payload.get("updates") == "changes-v1" else None
                        group_session = GroupRecognitionSession(
                            current,
                            camera_id=str(payload.get("camera_id") or "browser-kiosk")[:64],
                            direction=str(payload.get("direction") or "auto"),
                            liveness_mode=payload.get("liveness_mode") or settings.liveness_mode,
                        )
                        await websocket.send_json(
                            {
                                "type": "ready",
                                "camera_id": group_session.camera_id,
                                "direction": group_session.direction,
                                "liveness_mode": group_session.liveness_mode,
                            }
                        )
                    elif msg_type == "reset" and group_session is not None:
                        group_session.tracker.reset()
                        if updates is not None:
                            updates = FrameUpdates()
                        await websocket.send_json({"type": "reset_ok"})
                    elif msg_type == "ping":
                        await websocket.send_json({"type": "pong"})
                elif message.get("bytes") is not None:
                    if group_session is None:
                        await websocket.send_json(
                            {"type": "error", "code": "authentication_required", "detail": "Cần xác thực phiên trước khi gửi ảnh."}
                        )
                        await websocket.close(code=4401)
                        return
                    raw = message["bytes"]
                    if len(raw) > settings.max_upload_bytes:
                        await websocket.send_json({"type": "error", "code": "upload_too_large", "detail": "Ảnh quá lớn."})
                        continue
                    try:
                        bgr = await asyncio.to_thread(decode_fast, raw, settings.max_image_pixels)
                        result = await asyncio.to_thread(group_session.process_frame, bgr)
                        await websocket.send_json(updates.encode(result) if updates else result)
                    except AppError as error:
                        await websocket.send_json({"type": "error", "code": error.code, "detail": error.message})
        except AppError as error:
            with suppress(Exception):
                await websocket.send_json({"type": "error", "code": error.code, "detail": error.message})
                await websocket.close(code=4401 if error.status == 401 else 4403)
        except WebSocketDisconnect:
            pass

    # --- Edge RTSP / USB Cameras ---

    @application.get("/api/cameras", response_model=list[CameraOut])
    def list_cameras(current: Annotated[AttendanceApplication, Depends(core)], access: Annotated[str, Depends(role)]):
        cameras = current.list_cameras()
        if access == "admin":
            return cameras
        # RTSP connection strings can contain device credentials.
        return [{**camera, "source_url": ""} for camera in cameras]

    @application.post("/api/cameras", status_code=201, dependencies=[Depends(admin)], response_model=CameraOut)
    def create_camera(body: CameraUpsert, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.upsert_camera(**body.model_dump())

    @application.put("/api/cameras/{camera_id}", dependencies=[Depends(admin)], response_model=CameraOut)
    def update_camera(camera_id: str, body: CameraUpsert, current: Annotated[AttendanceApplication, Depends(core)]):
        data = body.model_dump()
        data["camera_id"] = camera_id
        return current.upsert_camera(**data)

    @application.post("/api/cameras/probe", dependencies=[Depends(admin)], response_model=CameraProbeResult)
    def probe_camera(body: CameraProbeRequest, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.probe_camera(body.source_type, body.source_url)

    @application.delete("/api/cameras/{camera_id}", dependencies=[Depends(admin)], status_code=204)
    def delete_camera(camera_id: str, current: Annotated[AttendanceApplication, Depends(core)]):
        current.delete_camera(camera_id)
        return Response(status_code=204)

    @application.get("/api/cameras/{camera_id}/snapshot", dependencies=[Depends(role)])
    def camera_snapshot(camera_id: str, current: Annotated[AttendanceApplication, Depends(core)]):
        worker = current.rtsp_manager.get_worker(camera_id)
        jpeg = worker.latest_jpeg() if worker else None
        if jpeg is None:
            raise AppError("camera_unavailable", "Camera chưa có khung hình trực tiếp.", 503)
        return Response(content=jpeg, media_type="image/jpeg")

    @application.get("/api/cameras/{camera_id}/stream", dependencies=[Depends(role)])
    async def camera_mjpeg(camera_id: str, current: Annotated[AttendanceApplication, Depends(core)]):
        worker = current.rtsp_manager.get_worker(camera_id)
        if worker is None:
            raise AppError("camera_unavailable", "Camera chưa hoạt động.", 503)

        async def generate():
            queue = worker.subscribe()
            try:
                while True:
                    item = await asyncio.to_thread(queue.get)
                    if item is None:
                        break
                    jpeg = worker.latest_jpeg()
                    if jpeg:
                        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
            finally:
                worker.unsubscribe(queue)

        return StreamingResponse(generate(), media_type="multipart/x-mixed-replace; boundary=frame")

    @application.get("/api/cameras/{camera_id}/events", dependencies=[Depends(role)])
    async def camera_sse(camera_id: str, current: Annotated[AttendanceApplication, Depends(core)]):
        worker = current.rtsp_manager.get_worker(camera_id)
        if worker is None:
            raise AppError("camera_unavailable", "Camera chưa hoạt động.", 503)

        async def generate():
            queue = worker.subscribe()
            try:
                while True:
                    try:
                        item = await asyncio.to_thread(queue.get, True, 15.0)
                    except Empty:
                        yield ": keep-alive\n\n"
                        continue
                    if item is None:
                        break
                    yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
            finally:
                worker.unsubscribe(queue)

        return StreamingResponse(generate(), media_type="text/event-stream")

    @application.websocket("/api/ws/cameras/{camera_id}")
    async def ws_camera_stream(websocket: WebSocket, camera_id: str):
        await websocket.accept()
        updates = FrameUpdates() if websocket.query_params.get("updates") == "changes-v1" else None
        current: AttendanceApplication = websocket.app.state.core
        try:
            if settings.admin_key and not websocket.headers.get("authorization", "").startswith("Bearer "):
                first = await websocket.receive_json()
                await _authenticate_ws(websocket, first)
            else:
                await _authenticate_ws(websocket)
            worker = current.rtsp_manager.get_worker(camera_id)
            if worker is None:
                await websocket.send_json({"type": "error", "code": "camera_unavailable", "detail": "Camera chưa hoạt động."})
                await websocket.close(code=4404)
                return
            queue = worker.subscribe()
            try:
                while True:
                    try:
                        item = await asyncio.to_thread(queue.get, True, 15.0)
                    except Empty:
                        await websocket.send_json({"type": "ping"})
                        continue
                    if item is None:
                        break
                    packet = updates.encode(item) if updates else item
                    if packet != 0:
                        await websocket.send_json(packet)
            finally:
                worker.unsubscribe(queue)
        except AppError as error:
            with suppress(Exception):
                await websocket.send_json({"type": "error", "code": error.code, "detail": error.message})
                await websocket.close(code=4401 if error.status == 401 else 4403)
        except WebSocketDisconnect:
            pass

    # --- ERP / HRM Integration API v2 ---

    @application.get("/api/v2/attendance-events", dependencies=[Depends(role)], response_model=list[AttendanceEventOut])
    def attendance_events(
        current: Annotated[AttendanceApplication, Depends(core)],
        after_seq: Annotated[int, Query(ge=0)] = 0,
        date: Date | None = None,
        camera_id: str | None = None,
        employee_id: str | None = None,
        masked_only: bool = False,
        limit: Annotated[int, Query(ge=1, le=1000)] = 200,
        order: Literal["asc", "desc"] = "asc",
    ):
        return current.list_events(
            after_seq=after_seq,
            day=date.isoformat() if date else None,
            camera_id=camera_id,
            employee_id=employee_id,
            masked_only=masked_only,
            limit=limit,
            descending=(order == "desc"),
        )

    @application.get("/api/v2/attendance-events/export", dependencies=[Depends(role)])
    def export_attendance_events(
        current: Annotated[AttendanceApplication, Depends(core)],
        date: Date | None = None,
        camera_id: str | None = None,
    ):
        day_str = date.isoformat() if date else None
        csv_text = current.export_events_csv(day=day_str, camera_id=camera_id)
        filename = f"attendance-events-{day_str or 'all'}.csv"
        return Response(
            content=csv_text.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @application.get("/api/v2/employees", dependencies=[Depends(admin)], response_model=list[EmployeeDirectoryOut])
    def employee_directory(current: Annotated[AttendanceApplication, Depends(core)]):
        return current.list_directory()

    @application.post("/api/v2/employees/sync", dependencies=[Depends(admin)], response_model=EmployeeSyncResult)
    def sync_employees(body: EmployeeSyncRequest, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.sync_employees([item.model_dump() for item in body.employees])

    @application.put("/api/v2/employees/{employee_id}/active", dependencies=[Depends(admin)])
    def set_employee_active(
        employee_id: str,
        body: EmployeeActiveUpdate,
        current: Annotated[AttendanceApplication, Depends(core)],
    ):
        return current.set_employee_active(employee_id, body.active)

    @application.get("/api/v2/webhooks", dependencies=[Depends(admin)], response_model=list[WebhookOut])
    def list_webhooks(current: Annotated[AttendanceApplication, Depends(core)]):
        return current.list_webhooks()

    @application.post("/api/v2/webhooks", status_code=201, dependencies=[Depends(admin)], response_model=WebhookOut)
    def create_webhook(body: WebhookCreate, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.create_webhook(**body.model_dump())

    @application.put("/api/v2/webhooks/{endpoint_id}", dependencies=[Depends(admin)], response_model=WebhookOut)
    def update_webhook(endpoint_id: str, body: WebhookUpdate, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.update_webhook(endpoint_id, **body.model_dump())

    @application.delete("/api/v2/webhooks/{endpoint_id}", dependencies=[Depends(admin)], status_code=204)
    def delete_webhook(endpoint_id: str, current: Annotated[AttendanceApplication, Depends(core)]):
        current.delete_webhook(endpoint_id)
        return Response(status_code=204)

    @application.post(
        "/api/v2/webhooks/{endpoint_id}/test", dependencies=[Depends(admin)], response_model=WebhookTestResult
    )
    def test_webhook(endpoint_id: str, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.test_webhook(endpoint_id)

    @application.get("/api/v2/outbox", dependencies=[Depends(admin)], response_model=list[OutboxEntryOut])
    def list_outbox(
        current: Annotated[AttendanceApplication, Depends(core)],
        status: Literal["pending", "delivered", "failed", "dead"] | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ):
        return current.list_outbox(status=status, limit=limit)

    @application.post("/api/v2/outbox/{outbox_id}/retry", dependencies=[Depends(admin)], response_model=OutboxEntryOut)
    def retry_outbox(outbox_id: int, current: Annotated[AttendanceApplication, Depends(core)]):
        return current.retry_outbox(outbox_id)

    application.add_middleware(BodyLimit, limit=settings.max_upload_bytes * 6 + 1024 * 1024)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    return application


app = create_app()
