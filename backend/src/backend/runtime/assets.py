"""Pinned model identity and offline preparation across fast/balanced/lvface_t/max_mask profiles."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import shutil
import tempfile
from urllib.request import Request, urlopen
from zipfile import ZipFile

ASSETS = {
    "det_500m.onnx": "5e4447f50245bbd7966bd6c0fa52938c61474a04ec7def48753668a9d8b4ea3a",
    "w600k_mbf.onnx": "9cc6e4a75f0e2bf0b1aed94578f144d15175f357bdc05e815e5c4a02b319eb4f",
    "2.7_80x80_MiniFASNetV2.onnx": "2e0b0bdcdaf2ed0e8ceae7a8588a8b029c0f1bf2b15876eee942b68ce51bbb29",
    "4_0_0_80x80_MiniFASNetV1SE.onnx": "1e2645be6e42759714f19ee23641366cf3d86cba5f169964880894a1fc188275",
}
PAD_FILES = ("2.7_80x80_MiniFASNetV2.onnx", "4_0_0_80x80_MiniFASNetV1SE.onnx")
MASK_FILE = "mask_detector.onnx"
MASK_HASH = "fcc9e8d5a19b8000e11fbae4e2cb40315c477c32c5dbf533d3a00f84fd258c00"
MASK_URL = "https://huggingface.co/Dao-Dung/face-mask-detector-onnx/resolve/main/mask_detector.onnx"

MODEL_ID = "buffalo_sc:" + ASSETS["w600k_mbf.onnx"]
LEGACY_MODEL_ID = "dlib-v1"
PACK_URL = "https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_sc.zip"
PACK_HASH = "57d31b56b6ffa911c8a73cfc1707c73cab76efe7f13b675a05223bf42de47c72"
BUFFALO_L_URL = "https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip"
LVFACE_T_URL = "https://huggingface.co/bytedance-research/LVFace/resolve/main/LVFace-T_Glint360K/LVFace-T_Glint360K.onnx"
LVFACE_S_URL = "https://huggingface.co/bytedance-research/LVFace/resolve/main/LVFace-S_Glint360K/LVFace-S_Glint360K.onnx"
PAD_BASE = "https://github.com/serengil/deepface_models/releases/download/v1.0/"


@dataclass(frozen=True)
class ModelProfileSpec:
    name: str
    prefix: str
    detector: str
    recognizer: str
    detector_pack_url: str
    detector_pack_hash: str | None
    recognizer_pack_url: str | None  # None when recognizer is downloaded as direct ONNX file
    recognizer_direct_url: str | None
    pinned_hashes: dict[str, str]


PROFILES: dict[str, ModelProfileSpec] = {
    "fast": ModelProfileSpec(
        name="fast",
        prefix="buffalo_sc",
        detector="det_500m.onnx",
        recognizer="w600k_mbf.onnx",
        detector_pack_url=PACK_URL,
        detector_pack_hash=PACK_HASH,
        recognizer_pack_url=PACK_URL,
        recognizer_direct_url=None,
        pinned_hashes=ASSETS,
    ),
    "balanced": ModelProfileSpec(
        name="balanced",
        prefix="buffalo_l",
        detector="det_10g.onnx",
        recognizer="w600k_r50.onnx",
        detector_pack_url=BUFFALO_L_URL,
        detector_pack_hash=None,
        recognizer_pack_url=BUFFALO_L_URL,
        recognizer_direct_url=None,
        pinned_hashes={name: ASSETS[name] for name in PAD_FILES},
    ),
    "lvface_t": ModelProfileSpec(
        name="lvface_t",
        prefix="lvface",
        detector="det_10g.onnx",
        recognizer="lvface_t.onnx",
        detector_pack_url=BUFFALO_L_URL,
        detector_pack_hash=None,
        recognizer_pack_url=None,
        recognizer_direct_url=LVFACE_T_URL,
        pinned_hashes={name: ASSETS[name] for name in PAD_FILES},
    ),
    "max_mask": ModelProfileSpec(
        name="max_mask",
        prefix="lvface",
        detector="det_10g.onnx",
        recognizer="lvface_s.onnx",
        detector_pack_url=BUFFALO_L_URL,
        detector_pack_hash=None,
        recognizer_pack_url=None,
        recognizer_direct_url=LVFACE_S_URL,
        pinned_hashes={name: ASSETS[name] for name in PAD_FILES},
    ),
}


def profile_spec(profile: str = "fast") -> ModelProfileSpec:
    if profile not in PROFILES:
        raise ValueError(f"Unknown model profile: {profile}")
    return PROFILES[profile]


def digest(path: Path) -> str:
    hasher = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def model_id_for(directory: Path, profile: str = "fast") -> str:
    spec = profile_spec(profile)
    if profile == "fast":
        return MODEL_ID
    recognizer_path = directory / spec.recognizer
    if recognizer_path.is_file():
        return f"{spec.prefix}:{digest(recognizer_path)}"
    return f"{spec.prefix}:unverified"


def verify(directory: Path, *, profile: str = "fast"):
    spec = profile_spec(profile)
    required = (spec.detector, spec.recognizer, *PAD_FILES)
    for name in required:
        path = directory / name
        expected = spec.pinned_hashes.get(name)
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(
                f"Missing model {name} for profile '{profile}'. Run: python scripts/download_models.py --profile {profile}"
            )
        if expected and digest(path) != expected:
            raise RuntimeError(
                f"Invalid checksum for model {name}. Run: python scripts/download_models.py --profile {profile}"
            )


def prepare(directory: Path, *, profile: str = "fast", include_mask: bool = False):
    spec = profile_spec(profile)
    directory.mkdir(parents=True, exist_ok=True)

    def fetch(url: str, target: Path):
        with (
            urlopen(Request(url, headers={"User-Agent": "Attendly-model-setup"}), timeout=300) as response,
            target.open("wb") as handle,
        ):
            shutil.copyfileobj(response, handle, 1024 * 1024)

    def is_valid(name: str) -> bool:
        path = directory / name
        if not path.is_file() or path.stat().st_size == 0:
            return False
        expected = spec.pinned_hashes.get(name)
        return True if expected is None else digest(path) == expected

    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        temp = Path(temporary)
        zip_targets = [spec.detector]
        if spec.recognizer_pack_url == spec.detector_pack_url:
            zip_targets.append(spec.recognizer)
        missing_zip = [name for name in zip_targets if not is_valid(name)]
        if missing_zip:
            archive = temp / "pack.zip"
            fetch(spec.detector_pack_url, archive)
            if spec.detector_pack_hash and digest(archive) != spec.detector_pack_hash:
                raise RuntimeError("InsightFace archive checksum mismatch")
            with ZipFile(archive) as zipped:
                for name in missing_zip:
                    member = next(item for item in zipped.infolist() if Path(item.filename).name == name)
                    with zipped.open(member) as source, (temp / name).open("wb") as target:
                        shutil.copyfileobj(source, target)
                    expected = spec.pinned_hashes.get(name)
                    if expected and digest(temp / name) != expected:
                        raise RuntimeError(f"Checksum mismatch: {name}")
                    (temp / name).replace(directory / name)

        if spec.recognizer_direct_url and not is_valid(spec.recognizer):
            target = temp / spec.recognizer
            fetch(spec.recognizer_direct_url, target)
            if target.stat().st_size == 0:
                raise RuntimeError(f"Downloaded empty model: {spec.recognizer}")
            target.replace(directory / spec.recognizer)

        for name in PAD_FILES:
            if is_valid(name):
                continue
            fetch(PAD_BASE + name, temp / name)
            if digest(temp / name) != ASSETS[name]:
                raise RuntimeError(f"Checksum mismatch: {name}")
            (temp / name).replace(directory / name)

        if include_mask and (not (directory / MASK_FILE).is_file() or digest(directory / MASK_FILE) != MASK_HASH):
            mask_tmp = temp / MASK_FILE
            fetch(MASK_URL, mask_tmp)
            if digest(mask_tmp) != MASK_HASH:
                raise RuntimeError("Checksum mismatch: mask_detector.onnx")
            mask_tmp.replace(directory / MASK_FILE)

    verify(directory, profile=profile)
