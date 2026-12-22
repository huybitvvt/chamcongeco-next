from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Settings:
    environment: str = "development"
    log_level: str = "INFO"
    storage_backend: str = "sqlite"
    photo_backend: str = "auto"
    cloudfly_bucket: str = ""
    cloudfly_access_key_id: str = field(default="", repr=False)
    cloudfly_secret_access_key: str = field(default="", repr=False)
    data_dir: Path = field(default_factory=lambda: ROOT / "data" / "runtime")
    model_dir: Path = field(default_factory=lambda: ROOT / "models")
    engine: str = "insightface"
    model_profile: str = "fast"
    execution_provider: str = "auto"
    enable_mask_detector: bool = True
    timezone: str = "Asia/Ho_Chi_Minh"
    cosine_threshold: float = 0.50
    masked_cosine_threshold: float = 0.42
    recognition_margin: float = 0.08
    liveness_threshold: float = 0.85
    liveness_mode: str = "crowd_balanced"
    min_face_pixels: int = 80
    min_sharpness: float = 40.0
    min_brightness: float = 45.0
    max_brightness: float = 220.0
    detector_size: int = 320
    group_detector_size: int = 640
    max_faces_per_frame: int = 15
    consensus_frames: int = 2
    masked_consensus_frames: int = 3
    group_cooldown_seconds: int = 60
    cpu_threads: int = 1
    max_upload_bytes: int = 5 * 1024 * 1024
    max_image_pixels: int = 12_000_000
    gallery_refresh_seconds: float = 30
    gallery_max_age_seconds: float = 120
    min_punch_interval_seconds: int = 30
    pending_timeout_seconds: int = 120
    evidence_queue_size: int = 256
    webhook_timeout_seconds: float = 8.0
    webhook_poll_seconds: float = 2.0
    webhook_max_attempts: int = 8
    admin_key: str = ""
    kiosk_key: str = ""
    supabase_url: str = ""
    supabase_secret_key: str = ""
    cors_origins: tuple[str, ...] = ("http://localhost:5173", "http://127.0.0.1:5173")

    def __post_init__(self):
        for name in (
            "min_sharpness",
            "min_brightness",
            "max_brightness",
            "gallery_refresh_seconds",
            "gallery_max_age_seconds",
            "webhook_timeout_seconds",
            "webhook_poll_seconds",
        ):
            if not math.isfinite(getattr(self, name)):
                raise ValueError(f"{name} must be finite")
        if self.environment not in {"development", "production"}:
            raise ValueError("APP_ENV must be development or production")
        if self.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("FACE_LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        if self.storage_backend not in {"sqlite", "supabase"}:
            raise ValueError("STORAGE_BACKEND must be sqlite or supabase; import CSV first")
        if self.photo_backend not in {"auto", "cloudfly"}:
            raise ValueError("FACE_PHOTO_BACKEND must be auto or cloudfly")
        if self.photo_backend == "cloudfly":
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", self.cloudfly_bucket):
                raise ValueError("Set CLOUDFLY_BUCKET to a private bucket name (letters, digits and hyphens)")
            if not self.cloudfly_access_key_id.strip() or not self.cloudfly_secret_access_key.strip():
                raise ValueError("CloudFly requires CLOUDFLY_ACCESS_KEY_ID and CLOUDFLY_SECRET_ACCESS_KEY")
        if self.engine not in {"insightface", "dlib"}:
            raise ValueError("FACE_ENGINE must be insightface or dlib")
        if self.model_profile not in {"fast", "balanced", "lvface_t", "max_mask"}:
            raise ValueError("FACE_MODEL_PROFILE must be fast, balanced, lvface_t or max_mask")
        if self.execution_provider not in {"auto", "cpu", "cuda", "tensorrt", "openvino"}:
            raise ValueError("FACE_EXECUTION_PROVIDER must be auto, cpu, cuda, tensorrt or openvino")
        if self.liveness_mode not in {"strict", "crowd_balanced", "off"}:
            raise ValueError("FACE_LIVENESS_MODE must be strict, crowd_balanced or off")
        for name in ("cosine_threshold", "masked_cosine_threshold", "recognition_margin", "liveness_threshold"):
            if not 0 < getattr(self, name) < 1:
                raise ValueError(f"{name} must be between 0 and 1")
        for field_name, env_name in (
            ("detector_size", "FACE_DETECTOR_SIZE"),
            ("group_detector_size", "FACE_GROUP_DETECTOR_SIZE"),
        ):
            size = getattr(self, field_name)
            if size < 160 or size > 1280 or size % 32:
                raise ValueError(f"{env_name} must be 160..1280, divisible by 32")
        if not 1 <= self.max_faces_per_frame <= 50:
            raise ValueError("FACE_MAX_FACES_PER_FRAME must be 1..50")
        if not 1 <= self.consensus_frames <= 10 or not 1 <= self.masked_consensus_frames <= 10:
            raise ValueError("Consensus frame counts must be 1..10")
        if self.group_cooldown_seconds < 0:
            raise ValueError("FACE_GROUP_COOLDOWN_SECONDS must be non-negative")
        if not 1 <= self.cpu_threads <= 16 or self.min_face_pixels < 24 or self.min_sharpness < 0:
            raise ValueError("Invalid vision limits")
        if not 0 <= self.min_brightness < self.max_brightness <= 255:
            raise ValueError("Invalid face brightness range")
        if self.max_upload_bytes < 1 or self.max_image_pixels < 1:
            raise ValueError("Invalid upload limits")
        if not 1 <= self.gallery_refresh_seconds < self.gallery_max_age_seconds:
            raise ValueError("Gallery refresh must be positive and smaller than max age")
        if self.min_punch_interval_seconds < 0 or self.pending_timeout_seconds < 10:
            raise ValueError("Invalid attendance time limits")
        if self.evidence_queue_size < 1 or self.webhook_timeout_seconds <= 0 or self.webhook_poll_seconds <= 0:
            raise ValueError("Invalid queue or webhook timing limits")
        if self.webhook_max_attempts < 1:
            raise ValueError("FACE_WEBHOOK_MAX_ATTEMPTS must be at least 1")
        ZoneInfo(self.timezone)
        if self.environment == "production" and len(self.admin_key) < 32:
            raise ValueError("Production requires FACE_ADMIN_API_KEY of at least 32 characters")
        if self.kiosk_key and (len(self.kiosk_key) < 32 or self.kiosk_key == self.admin_key):
            raise ValueError("FACE_KIOSK_API_KEY must be distinct and at least 32 characters")
        if self.admin_key and len(self.admin_key) < 32:
            raise ValueError("FACE_ADMIN_API_KEY must have at least 32 characters")
        if self.kiosk_key and not self.admin_key:
            raise ValueError("Kiosk authentication requires an admin key")
        if any(
            not key.isascii() or any(character.isspace() for character in key)
            for key in (self.admin_key, self.kiosk_key)
        ):
            raise ValueError("API keys must be ASCII without whitespace")
        if "*" in self.cors_origins:
            raise ValueError("Use explicit FACE_CORS_ORIGINS")
        if self.storage_backend == "supabase" and (
            not self.supabase_url.startswith("https://") or not self.supabase_secret_key
        ):
            raise ValueError("Supabase requires an HTTPS URL and server secret key")

    @classmethod
    def from_env(cls):
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env", override=False)
        d = cls()

        def value(key, default, convert=str):
            return convert(os.environ[key]) if key in os.environ else default

        def flag(key, default):
            if key not in os.environ:
                return default
            return os.environ[key].strip().lower() not in {"0", "false", "no", "off", ""}

        return cls(
            environment=value("APP_ENV", d.environment),
            log_level=value("FACE_LOG_LEVEL", d.log_level).upper(),
            storage_backend=value("STORAGE_BACKEND", d.storage_backend),
            photo_backend=value("FACE_PHOTO_BACKEND", d.photo_backend),
            cloudfly_bucket=value("CLOUDFLY_BUCKET", d.cloudfly_bucket),
            cloudfly_access_key_id=value("CLOUDFLY_ACCESS_KEY_ID", d.cloudfly_access_key_id),
            cloudfly_secret_access_key=value("CLOUDFLY_SECRET_ACCESS_KEY", d.cloudfly_secret_access_key),
            data_dir=value("FACE_DATA_DIR", d.data_dir, Path),
            model_dir=value("FACE_MODEL_DIR", d.model_dir, Path),
            engine=value("FACE_ENGINE", d.engine),
            model_profile=value("FACE_MODEL_PROFILE", d.model_profile).strip().lower(),
            execution_provider=value("FACE_EXECUTION_PROVIDER", d.execution_provider).strip().lower(),
            enable_mask_detector=flag("FACE_ENABLE_MASK_DETECTOR", d.enable_mask_detector),
            timezone=value("FACE_TIMEZONE", d.timezone),
            cosine_threshold=value("FACE_COSINE_THRESHOLD", d.cosine_threshold, float),
            masked_cosine_threshold=value("FACE_MASKED_COSINE_THRESHOLD", d.masked_cosine_threshold, float),
            recognition_margin=value("FACE_RECOGNITION_MARGIN", d.recognition_margin, float),
            liveness_threshold=value("FACE_LIVENESS_THRESHOLD", d.liveness_threshold, float),
            liveness_mode=value("FACE_LIVENESS_MODE", d.liveness_mode).strip().lower(),
            min_face_pixels=value("FACE_MIN_FACE_PIXELS", d.min_face_pixels, int),
            min_sharpness=value("FACE_MIN_SHARPNESS", d.min_sharpness, float),
            min_brightness=value("FACE_MIN_BRIGHTNESS", d.min_brightness, float),
            max_brightness=value("FACE_MAX_BRIGHTNESS", d.max_brightness, float),
            detector_size=value("FACE_DETECTOR_SIZE", d.detector_size, int),
            group_detector_size=value("FACE_GROUP_DETECTOR_SIZE", d.group_detector_size, int),
            max_faces_per_frame=value("FACE_MAX_FACES_PER_FRAME", d.max_faces_per_frame, int),
            consensus_frames=value("FACE_CONSENSUS_FRAMES", d.consensus_frames, int),
            masked_consensus_frames=value("FACE_MASKED_CONSENSUS_FRAMES", d.masked_consensus_frames, int),
            group_cooldown_seconds=value("FACE_GROUP_COOLDOWN_SECONDS", d.group_cooldown_seconds, int),
            cpu_threads=value("FACE_CPU_THREADS", d.cpu_threads, int),
            max_upload_bytes=value("FACE_MAX_UPLOAD_BYTES", d.max_upload_bytes, int),
            max_image_pixels=value("FACE_MAX_IMAGE_PIXELS", d.max_image_pixels, int),
            gallery_refresh_seconds=value("FACE_GALLERY_REFRESH_SECONDS", d.gallery_refresh_seconds, float),
            gallery_max_age_seconds=value("FACE_GALLERY_MAX_AGE_SECONDS", d.gallery_max_age_seconds, float),
            min_punch_interval_seconds=value("FACE_MIN_PUNCH_INTERVAL_SECONDS", d.min_punch_interval_seconds, int),
            pending_timeout_seconds=value("FACE_PENDING_TIMEOUT_SECONDS", d.pending_timeout_seconds, int),
            evidence_queue_size=value("FACE_EVIDENCE_QUEUE_SIZE", d.evidence_queue_size, int),
            webhook_timeout_seconds=value("FACE_WEBHOOK_TIMEOUT_SECONDS", d.webhook_timeout_seconds, float),
            webhook_poll_seconds=value("FACE_WEBHOOK_POLL_SECONDS", d.webhook_poll_seconds, float),
            webhook_max_attempts=value("FACE_WEBHOOK_MAX_ATTEMPTS", d.webhook_max_attempts, int),
            admin_key=value("FACE_ADMIN_API_KEY", ""),
            kiosk_key=value("FACE_KIOSK_API_KEY", ""),
            supabase_url=value("SUPABASE_URL", ""),
            supabase_secret_key=value("SUPABASE_SECRET_KEY", ""),
            cors_origins=tuple(
                x.strip() for x in value("FACE_CORS_ORIGINS", ",".join(d.cors_origins)).split(",") if x.strip()
            ),
        )
