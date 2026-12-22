"""Multi-profile ONNX inference with batched multi-face support and auto HW providers.

SCRFD decode/alignment follows InsightFace (Jia Guo, MIT); MiniFASNet context
cropping follows MiniVision (Apache-2.0). See THIRD_PARTY_NOTICES.md.
"""

from dataclasses import dataclass
from io import BytesIO
import logging
from threading import Lock
from time import perf_counter
import warnings

import cv2
import numpy as np
from PIL import Image, UnidentifiedImageError

from .assets import LEGACY_MODEL_ID, MASK_FILE, PAD_FILES, model_id_for, profile_spec, verify
from .errors import AppError
from .quality import check_quality
from .settings import Settings

logger = logging.getLogger(__name__)
ALIGNMENT = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]],
    dtype=np.float64,
)


@dataclass(frozen=True)
class Face:
    location: tuple[int, int, int, int]
    embedding: np.ndarray | None = None
    is_masked: bool = False
    liveness_score: float | None = None


@dataclass(frozen=True)
class DetectedFace:
    location: tuple[int, int, int, int]  # top, right, bottom, left
    box: np.ndarray  # x, y, w, h
    score: float
    landmarks: np.ndarray | None
    yaw: float = 0.0
    pitch: float = 0.0
    roll: float = 0.0
    frontal_score: float = 1.0


@dataclass(frozen=True)
class FaceBatchResult:
    embedding: np.ndarray
    is_masked: bool
    mask_score: float
    liveness_score: float


@dataclass(frozen=True)
class Analysis:
    image: np.ndarray
    faces: tuple[Face, ...]
    stages_ms: dict[str, float]
    quality: dict | None = None

    def jpeg(self) -> bytes:
        image = self.image
        if max(image.shape[:2]) > 1280:
            scale = 1280 / max(image.shape[:2])
            image = cv2.resize(image, None, fx=scale, fy=scale)
        ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise AppError("image_encoding", "Không tạo được ảnh minh chứng.")
        return encoded.tobytes()


def select_providers(preference: str, available: list[str] | None = None) -> list[str]:
    """Choose the fastest available ONNX Runtime execution provider cleanly."""
    avail = list(available) if available is not None else ["CPUExecutionProvider"]
    pref = preference.strip().lower()
    if pref == "cpu":
        return ["CPUExecutionProvider"]
    mapping = {
        "tensorrt": ["TensorrtExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider"],
        "cuda": ["CUDAExecutionProvider", "CPUExecutionProvider"],
        "openvino": ["OpenVINOExecutionProvider", "CPUExecutionProvider"],
        "auto": [
            "TensorrtExecutionProvider",
            "CUDAExecutionProvider",
            "OpenVINOExecutionProvider",
            "CPUExecutionProvider",
        ],
    }
    preferred = mapping.get(pref, ["CPUExecutionProvider"])
    chosen = [provider for provider in preferred if provider in avail]
    return chosen or ["CPUExecutionProvider"]


def estimate_head_pose(landmarks: np.ndarray | None) -> tuple[float, float, float, float]:
    """Fast 5-point landmark pose proxy: returns (yaw_deg, pitch_deg, roll_deg, frontal_score)."""
    if landmarks is None:
        return 0.0, 0.0, 0.0, 1.0
    pts = np.asarray(landmarks, dtype=np.float64)
    if pts.shape != (5, 2) or not np.isfinite(pts).all():
        return 0.0, 0.0, 0.0, 0.0
    left_eye, right_eye, nose, left_mouth, right_mouth = pts
    eye_vec = right_eye - left_eye
    iod = float(np.hypot(eye_vec[0], eye_vec[1]))
    if iod < 1e-3:
        return 0.0, 0.0, 0.0, 0.0
    roll_deg = float(np.degrees(np.arctan2(eye_vec[1], eye_vec[0])))
    eye_mid = (left_eye + right_eye) * 0.5
    mouth_mid = (left_mouth + right_mouth) * 0.5
    # Horizontal nose displacement relative to inter-ocular distance approximates yaw.
    yaw_ratio = float((nose[0] - eye_mid[0]) / iod)
    yaw_deg = float(np.clip(yaw_ratio * 90.0, -90.0, 90.0))
    vertical_span = max(float(mouth_mid[1] - eye_mid[1]), iod * 0.5)
    pitch_ratio = float(((nose[1] - eye_mid[1]) / vertical_span) - 0.52)
    pitch_deg = float(np.clip(pitch_ratio * 90.0, -60.0, 60.0))
    frontal = max(0.0, 1.0 - (abs(yaw_deg) / 55.0) * 0.65 - (abs(pitch_deg) / 45.0) * 0.25 - (abs(roll_deg) / 40.0) * 0.1)
    return round(yaw_deg, 1), round(pitch_deg, 1), round(roll_deg, 1), round(frontal, 3)


def decode(raw: bytes, max_pixels: int) -> np.ndarray:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw)) as source:
                if source.format not in {"JPEG", "PNG"} or source.width * source.height > max_pixels:
                    raise AppError("image_dimensions", "Ảnh không hợp lệ hoặc có kích thước quá lớn.")
                if min(source.size) < 32:
                    raise AppError("image_dimensions", "Ảnh quá nhỏ để nhận diện.")
                rgb = np.asarray(source.convert("RGB"), dtype=np.uint8)
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as error:
        raise AppError("invalid_image", "Không đọc được ảnh JPG/PNG.") from error
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def decode_fast(raw: bytes, max_pixels: int) -> np.ndarray:
    """Zero-copy OpenCV JPEG/PNG decode (~4-5x faster than Pillow) for real-time video streams."""
    if not raw:
        raise AppError("invalid_image", "Tệp ảnh rỗng.")
    arr = np.frombuffer(raw, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None or bgr.ndim != 3 or bgr.shape[2] != 3:
        raise AppError("invalid_image", "Không đọc được ảnh JPG/PNG.")
    h, w = bgr.shape[:2]
    if min(w, h) < 32 or w * h > max_pixels:
        raise AppError("image_dimensions", "Ảnh không hợp lệ hoặc có kích thước quá lớn.")
    return bgr


def align(image: np.ndarray, points: np.ndarray) -> np.ndarray:
    src = np.asarray(points, dtype=np.float64)
    if src.shape != (5, 2) or not np.isfinite(src).all():
        raise AppError("face_alignment", "Không xác định được các điểm khuôn mặt.")
    src_mean, dst_mean = src.mean(0), ALIGNMENT.mean(0)
    src_center, dst_center = src - src_mean, ALIGNMENT - dst_mean
    variance = np.square(src_center).sum() / 5
    if variance < 1e-8:
        raise AppError("face_alignment", "Hãy nhìn thẳng và giữ rõ khuôn mặt.")
    u, singular, vt = np.linalg.svd(dst_center.T @ src_center / 5)
    signs = np.ones(2)
    if np.linalg.det(u @ vt) < 0:
        signs[-1] = -1
    rotation = (u * signs) @ vt
    scale = (singular * signs).sum() / variance
    affine = np.column_stack((scale * rotation, dst_mean - scale * rotation @ src_mean))
    return cv2.warpAffine(image, affine, (112, 112), borderValue=0)


def context_crop(image: np.ndarray, box: np.ndarray, scale: float) -> np.ndarray:
    height, width = image.shape[:2]
    x, y, w, h = (float(n) for n in box[:4])
    scale = min((height - 1) / max(h, 1), (width - 1) / max(w, 1), scale)
    nw, nh = w * scale, h * scale
    left, top = x + w / 2 - nw / 2, y + h / 2 - nh / 2
    right, bottom = left + nw, top + nh
    if left < 0:
        right -= left
        left = 0
    if top < 0:
        bottom -= top
        top = 0
    if right > width - 1:
        left -= right - width + 1
        right = width - 1
    if bottom > height - 1:
        top -= bottom - height + 1
        bottom = height - 1
    roi = image[max(0, int(top)) : int(bottom) + 1, max(0, int(left)) : int(right) + 1]
    if roi.size == 0:
        raise AppError("face_crop", "Hãy đưa khuôn mặt vào giữa khung hình.")
    return cv2.resize(roi, (80, 80))


def _box_location(image: np.ndarray, box: np.ndarray) -> tuple[int, int, int, int]:
    x, y, w, h = box[:4]
    return (
        max(0, int(y)),
        min(image.shape[1], int(x + w)),
        min(image.shape[0], int(y + h)),
        max(0, int(x)),
    )


class Vision:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.profile = settings.model_profile
        self.model_id = (
            model_id_for(settings.model_dir, settings.model_profile)
            if settings.engine == "insightface"
            else LEGACY_MODEL_ID
        )
        self.dimensions = 512 if settings.engine == "insightface" else 128
        self.ready = False
        self.active_providers: list[str] = ["CPUExecutionProvider"]
        self.mask_detector = None
        self._lock = Lock()

    def warm_up(self):
        import onnxruntime as ort

        verify(self.settings.model_dir, profile=self.profile)
        if self.settings.engine == "insightface":
            self.model_id = model_id_for(self.settings.model_dir, self.profile)
        cv2.setNumThreads(self.settings.cpu_threads)
        cv2.ocl.setUseOpenCL(False)
        options = ort.SessionOptions()
        options.intra_op_num_threads = self.settings.cpu_threads
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        providers = select_providers(self.settings.execution_provider, ort.get_available_providers())
        self.active_providers = providers

        def load(name):
            return ort.InferenceSession(
                str(self.settings.model_dir / name), sess_options=options, providers=providers
            )

        self.pad = [load(name) for name in PAD_FILES]
        spec = profile_spec(self.profile)
        if self.settings.engine == "insightface":
            self.detector = load(spec.detector)
            self.recognizer = load(spec.recognizer)
            self._detect(np.zeros((480, 640, 3), dtype=np.uint8))
            self.recognizer.run(
                None, {self.recognizer.get_inputs()[0].name: np.zeros((1, 3, 112, 112), dtype=np.float32)}
            )
        else:
            import dlib
            import face_recognition_models as models

            self.detector = dlib.get_frontal_face_detector()
            self.predictor = dlib.shape_predictor(models.pose_predictor_five_point_model_location())
            self.recognizer = dlib.face_recognition_model_v1(models.face_recognition_model_location())
        for model in self.pad:
            model.run(None, {model.get_inputs()[0].name: np.zeros((1, 80, 80, 3), dtype=np.float32)})

        mask_path = self.settings.model_dir / MASK_FILE
        if self.settings.enable_mask_detector and mask_path.is_file() and mask_path.stat().st_size > 0:
            try:
                self.mask_detector = load(MASK_FILE)
                logger.info("mask_detector_loaded | path=%s", mask_path.name)
            except Exception as error:
                logger.warning("mask_detector_skipped | type=%s", type(error).__name__)
                self.mask_detector = None
        else:
            self.mask_detector = None

        self.ready = True

    def _detect_with_scores(self, image: np.ndarray, *, size: int | None = None, score_threshold: float = 0.6):
        if self.settings.engine == "dlib":
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            smaller = cv2.resize(rgb, None, fx=0.5, fy=0.5)
            result = []
            for box in self.detector(smaller, 1):
                x, y, right, bottom = [int(n * 2) for n in (box.left(), box.top(), box.right(), box.bottom())]
                result.append((np.array([x, y, right - x, bottom - y], dtype=np.float32), None, 0.99))
            return result
        det_size = size or self.settings.detector_size
        ratio = min(det_size / image.shape[0], det_size / image.shape[1])
        new_w, new_h = max(1, int(image.shape[1] * ratio)), max(1, int(image.shape[0] * ratio))
        canvas = np.zeros((det_size, det_size, 3), dtype=np.uint8)
        canvas[:new_h, :new_w] = cv2.resize(image, (new_w, new_h))
        blob = cv2.dnn.blobFromImage(canvas, 1 / 128, (det_size, det_size), (127.5, 127.5, 127.5), swapRB=True)
        outputs = self.detector.run(None, {self.detector.get_inputs()[0].name: blob})
        boxes, scores, points = [], [], []
        scale = new_h / image.shape[0]
        for level, stride in enumerate((8, 16, 32)):
            score = outputs[level].reshape(-1)
            distance = outputs[level + 3].reshape(-1, 4) * stride
            keypoints = outputs[level + 6].reshape(-1, 10) * stride
            centers = (
                np.stack(np.mgrid[: det_size // stride, : det_size // stride][::-1], axis=-1)
                .astype(np.float32)
                .reshape(-1, 2)
                * stride
            )
            centers = np.repeat(centers, 2, axis=0)
            keep = np.where(score >= score_threshold)[0]
            if not len(keep):
                continue
            center = centers[keep]
            dist = distance[keep]
            boxes.append(
                np.column_stack(
                    (
                        center[:, 0] - dist[:, 0],
                        center[:, 1] - dist[:, 1],
                        center[:, 0] + dist[:, 2],
                        center[:, 1] + dist[:, 3],
                    )
                )
                / scale
            )
            points.append((keypoints[keep].reshape(-1, 5, 2) + center[:, None, :]) / scale)
            scores.append(score[keep])
        if not boxes:
            return []
        boxes, points, scores = np.vstack(boxes), np.vstack(points), np.concatenate(scores)
        order = np.argsort(-scores, kind="stable")
        chosen = []
        while len(order):
            i = order[0]
            chosen.append(i)
            remaining = order[1:]
            xx1 = np.maximum(boxes[i, :2], boxes[remaining, :2])
            xx2 = np.minimum(boxes[i, 2:], boxes[remaining, 2:])
            overlap = np.prod(np.maximum(0, xx2 - xx1 + 1), axis=1)
            area_i = np.prod(boxes[i, 2:] - boxes[i, :2] + 1)
            area_r = np.prod(boxes[remaining, 2:] - boxes[remaining, :2] + 1, axis=1)
            order = remaining[overlap / (area_i + area_r - overlap) <= 0.4]
        return [
            (
                np.array([boxes[i, 0], boxes[i, 1], boxes[i, 2] - boxes[i, 0], boxes[i, 3] - boxes[i, 1]]),
                points[i],
                float(scores[i]),
            )
            for i in chosen
        ]

    def _detect(self, image):
        return [(box, pts) for box, pts, _ in self._detect_with_scores(image)]

    def detect_faces(
        self,
        image: np.ndarray,
        *,
        detector_size: int | None = None,
        max_faces: int | None = None,
        score_threshold: float = 0.40,
    ) -> list[DetectedFace]:
        """Multi-face detection for tracking loop (keeps lower scores for ByteTrack stage-2)."""
        if not self.ready:
            raise AppError("models_unavailable", "Bộ nhận diện chưa sẵn sàng.", 503)
        if not self._lock.acquire(timeout=0.05):
            raise AppError("busy", "Trạm đang xử lý. Vui lòng giữ mặt trong khung hình.", 429)
        try:
            raw = self._detect_with_scores(
                image,
                size=detector_size or self.settings.group_detector_size,
                score_threshold=score_threshold,
            )
        finally:
            self._lock.release()
        limit = max_faces or self.settings.max_faces_per_frame
        faces = []
        for box, landmarks, score in raw[:limit]:
            loc = _box_location(image, box)
            yaw, pitch, roll, frontal = estimate_head_pose(landmarks)
            faces.append(
                DetectedFace(
                    location=loc,
                    box=box,
                    score=score,
                    landmarks=landmarks,
                    yaw=yaw,
                    pitch=pitch,
                    roll=roll,
                    frontal_score=frontal,
                )
            )
        return faces

    def assess_face_quality(self, image: np.ndarray, location: tuple[int, int, int, int]) -> tuple[dict | None, str | None]:
        top, right, bottom, left = location
        roi = image[top:bottom, left:right]
        if roi.size == 0:
            return None, "face_too_small"
        try:
            return check_quality(roi, self.settings), None
        except AppError as error:
            return None, error.code

    def _embedding(self, image, box, landmarks):
        if self.settings.engine == "dlib":
            import dlib

            x, y, w, h = (int(n) for n in box)
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            shape = self.predictor(rgb, dlib.rectangle(x, y, x + w, y + h))
            return np.asarray(self.recognizer.compute_face_descriptor(rgb, shape, 1), dtype=np.float64)
        aligned = align(image, landmarks)
        blob = cv2.dnn.blobFromImage(aligned, 1 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
        vector = self.recognizer.run(None, {self.recognizer.get_inputs()[0].name: blob})[0].reshape(-1)
        if vector.shape != (512,) or not np.isfinite(vector).all() or np.linalg.norm(vector) < 1e-8:
            raise AppError("model_output", "Bộ nhận diện chưa sẵn sàng.", 503)
        return vector / np.linalg.norm(vector)

    def _run_batched_or_loop(self, session, tensor: np.ndarray) -> np.ndarray:
        input_name = session.get_inputs()[0].name
        if tensor.shape[0] == 1:
            return np.asarray(session.run(None, {input_name: tensor})[0])
        try:
            return np.asarray(session.run(None, {input_name: tensor})[0])
        except Exception:
            # Fallback for ONNX exports compiled with a static batch=1 dimension.
            return np.concatenate([session.run(None, {input_name: tensor[i : i + 1]})[0] for i in range(len(tensor))], axis=0)

    def _detect_masks_batch(self, image: np.ndarray, faces: list[DetectedFace]) -> list[tuple[bool, float]]:
        if self.mask_detector is None or not faces:
            return [(False, 0.0) for _ in faces]
        meta = self.mask_detector.get_inputs()[0]
        shape = meta.shape
        # Support both NHWC (N, H, W, 3) and NCHW (N, 3, H, W) mask classifiers.
        nchw = len(shape) == 4 and shape[1] == 3
        h = int(shape[2] if nchw else shape[1]) if isinstance(shape[2 if nchw else 1], int) else 224
        w = int(shape[3] if nchw else shape[2]) if isinstance(shape[3 if nchw else 2], int) else 224
        crops = []
        for face in faces:
            top, right, bottom, left = face.location
            roi = image[top:bottom, left:right]
            if roi.size == 0:
                roi = np.zeros((h, w, 3), dtype=np.uint8)
            rgb = cv2.cvtColor(cv2.resize(roi, (w, h)), cv2.COLOR_BGR2RGB).astype(np.float32)
            norm = (rgb / 127.5) - 1.0
            crops.append(np.transpose(norm, (2, 0, 1)) if nchw else norm)
        tensor = np.ascontiguousarray(np.stack(crops, axis=0), dtype=np.float32)
        outputs = self._run_batched_or_loop(self.mask_detector, tensor)
        results = []
        for row in outputs:
            vals = np.asarray(row, dtype=np.float64).reshape(-1)
            if vals.size >= 2:
                # MobileNetV2 mask classifiers typically emit [with_mask, without_mask] probabilities or logits.
                if vals.min() < 0 or vals.max() > 1.01 or abs(vals.sum() - 1.0) > 0.05:
                    ex = np.exp(vals - vals.max())
                    vals = ex / ex.sum()
                mask_prob = float(vals[0])
            else:
                mask_prob = float(1.0 / (1.0 + np.exp(-vals[0]))) if vals.size == 1 else 0.0
            results.append((mask_prob >= 0.55, round(mask_prob, 4)))
        return results

    def _liveness_batch(self, image: np.ndarray, faces: list[DetectedFace], *, mode: str) -> list[float]:
        if not faces or mode == "off":
            return [1.0 for _ in faces]
        models_and_scales = (
            [(self.pad[0], 2.7)] if mode == "crowd_balanced" else list(zip(self.pad, (2.7, 4.0), strict=True))
        )
        probs = np.zeros((len(faces), 3), dtype=np.float64)
        for model, scale in models_and_scales:
            crops = np.ascontiguousarray(
                np.stack([context_crop(image, face.box, scale) for face in faces], axis=0), dtype=np.float32
            )
            out = self._run_batched_or_loop(model, crops)
            if out.shape != (len(faces), 3) or not np.isfinite(out).all():
                raise AppError("liveness_unavailable", "Chưa xác minh được khuôn mặt thật.", 503)
            probs += out / len(models_and_scales)
        return [float(row[1]) if int(np.argmax(row)) == 1 else 0.0 for row in probs]

    def evaluate_faces_batch(
        self,
        image: np.ndarray,
        faces: list[DetectedFace],
        *,
        liveness_mode: str = "crowd_balanced",
    ) -> list[FaceBatchResult]:
        """Run batched mask detection, PAD, and embedding extraction for N candidate faces."""
        if not self.ready:
            raise AppError("models_unavailable", "Bộ nhận diện chưa sẵn sàng.", 503)
        if not faces:
            return []
        if not self._lock.acquire(timeout=0.05):
            raise AppError("busy", "Trạm đang xử lý. Vui lòng giữ mặt trong khung hình.", 429)
        try:
            masks = self._detect_masks_batch(image, faces)
            liveness_scores = self._liveness_batch(image, faces, mode=liveness_mode)
            if self.settings.engine == "dlib":
                embeddings = [self._embedding(image, f.box, f.landmarks) for f in faces]
            else:
                aligned = [align(image, face.landmarks) for face in faces]
                blobs = cv2.dnn.blobFromImages(
                    aligned, 1 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True
                )
                raw_vecs = self._run_batched_or_loop(self.recognizer, np.ascontiguousarray(blobs, dtype=np.float32))
                raw_vecs = raw_vecs.reshape(len(faces), -1)
                if raw_vecs.shape != (len(faces), 512) or not np.isfinite(raw_vecs).all():
                    raise AppError("model_output", "Bộ nhận diện chưa sẵn sàng.", 503)
                norms = np.linalg.norm(raw_vecs, axis=1, keepdims=True)
                if np.any(norms < 1e-8):
                    raise AppError("model_output", "Bộ nhận diện chưa sẵn sàng.", 503)
                embeddings = [row for row in (raw_vecs / norms).astype(np.float32)]
            return [
                FaceBatchResult(
                    embedding=emb,
                    is_masked=mask_flag,
                    mask_score=mask_prob,
                    liveness_score=live_score,
                )
                for emb, (mask_flag, mask_prob), live_score in zip(embeddings, masks, liveness_scores, strict=True)
            ]
        finally:
            self._lock.release()

    def analyze(self, raw: bytes, *, liveness: bool = True) -> Analysis:
        if not self.ready:
            raise AppError("models_unavailable", "Bộ nhận diện chưa sẵn sàng.", 503)
        if not self._lock.acquire(timeout=0.05):
            raise AppError("busy", "Trạm đang xử lý. Vui lòng giữ mặt trong khung hình.", 429)
        stages = {}

        def timed(name, operation):
            start = perf_counter()
            result = operation()
            stages[name] = round((perf_counter() - start) * 1000, 2)
            return result

        try:
            image = timed("decode", lambda: decode(raw, self.settings.max_image_pixels))
            detected = timed("detect", lambda: self._detect(image))
            if len(detected) != 1:
                return Analysis(image, tuple(Face(_box_location(image, box)) for box, _ in detected), stages)
            box, landmarks = detected[0]
            top, right, bottom, left = _box_location(image, box)
            roi = image[top:bottom, left:right]
            quality = timed("quality", lambda: check_quality(roi, self.settings))
            candidate = DetectedFace((top, right, bottom, left), box, 1.0, landmarks)
            masked = False
            if self.mask_detector is not None and self.settings.engine != "dlib":
                masked = timed("mask", lambda: self._detect_masks_batch(image, [candidate])[0][0])
            score = None
            if liveness:
                score = timed("pad", lambda: self.liveness_score(image, box))
                if score < self.settings.liveness_threshold:
                    if masked:
                        raise AppError(
                            "spoof_detected", "Chưa xác minh được người thật khi đeo khẩu trang. "
                            "Nhìn thẳng, tránh ngược sáng và để rõ vùng mắt.", 403
                        )
                    raise AppError(
                        "spoof_detected", "Chưa xác minh được khuôn mặt thật. Không dùng ảnh hoặc màn hình.", 403
                    )
            embedding = timed("embedding", lambda: self._embedding(image, box, landmarks))
            return Analysis(image, (Face(candidate.location, embedding, masked, score),), stages, quality)
        finally:
            self._lock.release()
            logger.info("vision_completed | stages_ms=%s", stages)

    def liveness_score(self, image, box):
        probabilities = np.zeros(3)
        for model, scale in zip(self.pad, (2.7, 4.0), strict=True):
            crop = context_crop(image, box, scale)
            tensor = np.ascontiguousarray(crop[None], dtype=np.float32)
            out = model.run(None, {model.get_inputs()[0].name: tensor})[0].reshape(-1)
            if (
                out.shape != (3,)
                or not np.isfinite(out).all()
                or np.any(out < 0)
                or np.any(out > 1)
                or abs(out.sum() - 1) > 0.01
            ):
                raise AppError("liveness_unavailable", "Chưa xác minh được khuôn mặt thật.", 503)
            probabilities += out / 2
        return float(probabilities[1]) if np.argmax(probabilities) == 1 else 0.0
