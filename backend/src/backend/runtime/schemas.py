"""Public HTTP contracts. Biometric profiles and internal photo paths stay private."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class PublicModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class EmployeeAttendance(PublicModel):
    employee_id: str
    name: str
    is_arrive: bool
    arrived_at: datetime | None
    departed_at: datetime | None
    requires_reenrollment: bool


class EmployeeCreated(PublicModel):
    employee_id: str
    name: str
    image_filename: str
    template_count: int


class Location(PublicModel):
    top: int
    right: int
    bottom: int
    left: int


class RecognizedFace(PublicModel):
    employee_id: str | None
    name: str
    distance: float | None
    location: Location
    is_masked: bool = False
    frames_collected: int = 0
    frames_required: int = 1


class RecognitionResponse(PublicModel):
    faces: list[RecognizedFace]
    attendance_updated: list[str]
    attendance: list[EmployeeAttendance]
    request_id: str
    status: Literal["confirmed", "unmatched"]
    action: Literal["in", "out"] | None
    replayed: bool


class PendingRequest(PublicModel):
    request_id: str
    status: Literal["pending", "abandoned", "not_found"]


class Session(PublicModel):
    role: Literal["admin", "kiosk"]
    authentication_required: bool


class QualityPolicy(PublicModel):
    version: Literal["face-quality-v2"]
    crop_size: Literal[128]
    min_sharpness: float
    min_brightness: float
    max_brightness: float
    min_face_pixels: int


class ImageQuality(PublicModel):
    brightness: float
    sharpness: float
    face_pixels: int
    policy_version: Literal["face-quality-v2"]


class EnrollmentValidation(PublicModel):
    valid: Literal[True]
    pose: Literal["front", "left", "right", "up", "down", "masked"]
    reference_checked: bool
    quality: ImageQuality | None


# --- Multi-Face, Cameras & ERP/HRM Contracts ---


class EvidenceStats(PublicModel):
    enqueued: int
    saved: int
    dropped: int
    failed: int
    pending: int


class OutboxSummary(PublicModel):
    pending: int
    delivered: int
    failed: int
    dead: int


class SystemCapabilities(PublicModel):
    photo_backend: Literal["local", "supabase", "cloudfly"]
    model_profile: Literal["fast", "balanced", "lvface_t", "max_mask"]
    model_id: str
    providers: list[str]
    mask_detector_ready: bool
    group_detector_size: int
    max_faces_per_frame: int
    liveness_mode: Literal["strict", "crowd_balanced", "off"]
    consensus_frames: int
    masked_consensus_frames: int
    group_cooldown_seconds: int
    cameras_running: int
    evidence_queue: EvidenceStats
    outbox: OutboxSummary


class CameraStatus(PublicModel):
    state: Literal["starting", "running", "reconnecting", "stopped", "error"]
    fps: float
    active_tracks: int
    frames_processed: int
    reconnects: int
    last_error: str | None


class CameraUpsert(PublicModel):
    camera_id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    source_type: Literal["rtsp", "usb", "browser"] = "rtsp"
    source_url: str = Field(default="", max_length=512)
    direction: Literal["auto", "in", "out"] = "auto"
    liveness_mode: Literal["strict", "crowd_balanced", "off"] = "crowd_balanced"
    enabled: bool = True


class CameraOut(PublicModel):
    camera_id: str
    name: str
    source_type: Literal["rtsp", "usb", "browser"]
    source_url: str
    direction: Literal["auto", "in", "out"]
    liveness_mode: Literal["strict", "crowd_balanced", "off"]
    enabled: bool
    created_at: str
    updated_at: str
    runtime: CameraStatus | None = None


class CameraProbeRequest(PublicModel):
    source_type: Literal["rtsp", "usb"] = "rtsp"
    source_url: str = Field(default="", max_length=512)


class CameraProbeResult(PublicModel):
    ok: bool
    width: int | None
    height: int | None
    duration_ms: float
    error: str | None


class EmployeeDirectoryOut(PublicModel):
    employee_id: str
    name: str
    department: str
    active: bool
    has_biometrics: bool
    template_count: int
    face_model: str | None
    updated_at: str | None


class AttendanceEventOut(PublicModel):
    seq: int
    event_id: str
    employee_id: str
    employee_name: str
    camera_id: str
    action: Literal["in", "out", "punch"]
    attendance_date: str
    occurred_at: str
    confidence: float
    distance: float
    is_masked: bool
    liveness_score: float | None
    track_frames: int
    model_id: str
    has_evidence: bool


class EmployeeSyncItem(PublicModel):
    employee_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=120)
    department: str = Field(default="", max_length=120)
    active: bool = True


class EmployeeSyncRequest(PublicModel):
    employees: list[EmployeeSyncItem] = Field(min_length=1, max_length=2000)


class EmployeeSyncResult(PublicModel):
    created: int
    updated: int
    deactivated: int
    total: int


class EmployeeActiveUpdate(PublicModel):
    active: bool


class WebhookCreate(PublicModel):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=8, max_length=512)
    secret: str = Field(min_length=8, max_length=256)
    events: list[str] = Field(default_factory=lambda: ["attendance.recorded"])
    enabled: bool = True


class WebhookUpdate(PublicModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    url: str | None = Field(default=None, min_length=8, max_length=512)
    secret: str | None = Field(default=None, min_length=8, max_length=256)
    events: list[str] | None = None
    enabled: bool | None = None


class WebhookOut(PublicModel):
    endpoint_id: str
    name: str
    url: str
    events: list[str]
    enabled: bool
    has_secret: bool
    created_at: str
    updated_at: str


class WebhookTestResult(PublicModel):
    ok: bool
    status_code: int | None
    duration_ms: float
    error: str | None


class OutboxEntryOut(PublicModel):
    outbox_id: int
    event_id: str
    endpoint_id: str
    endpoint_name: str
    endpoint_url: str
    event_type: str
    status: Literal["pending", "delivered", "failed", "dead"]
    attempts: int
    last_status_code: int | None
    last_error: str | None
    created_at: str
    delivered_at: str | None


class KioskSessionCreate(PublicModel):
    camera_id: str = Field(default="browser-kiosk", max_length=64)
    direction: Literal["auto", "in", "out"] = "auto"
    liveness_mode: Literal["strict", "crowd_balanced", "off"] | None = None


class KioskSessionOut(PublicModel):
    session_id: str
    camera_id: str
    direction: Literal["auto", "in", "out"]
    liveness_mode: Literal["strict", "crowd_balanced", "off"]


class TrackOverlayOut(PublicModel):
    track_id: int
    location: Location
    status: Literal["scanning", "confirmed", "cooldown", "spoof", "unknown"]
    employee_id: str | None
    name: str
    action: Literal["in", "out", "punch"] | None
    occurred_at: str | None
    confidence: float
    is_masked: bool
    quality_hint: str | None
    frames_collected: int
    frames_required: int


class FrameMetricsOut(PublicModel):
    detect_ms: float
    batch_ms: float
    total_ms: float
    fps: float
    active_tracks: int
    batch_size: int


class FrameSizeOut(PublicModel):
    width: int
    height: int


class GroupFrameResult(PublicModel):
    type: Literal["frame_result"]
    camera_id: str
    frame_size: FrameSizeOut
    tracks: list[TrackOverlayOut]
    events: list[dict[str, Any]]
    metrics: FrameMetricsOut
