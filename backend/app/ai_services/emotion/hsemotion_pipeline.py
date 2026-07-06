"""PyTorch face-emotion pipeline: YOLOv8-Face + ByteTrack + HSEmotion.

Replaces the DeepFace/TensorFlow per-frame emotion pass. The design is fully
PyTorch/ONNX-friendly and avoids the heavy TensorFlow init + RetinaFace cost:

    frame ─▶ YOLOv8-Face (CUDA) ─▶ ByteTrack (persistent IDs)
          ─▶ crop face ─▶ HSEmotion (EfficientNet/AffectNet, CUDA)
          ─▶ per-track emotion cache (skip recompute within refresh window)

Output preserves the existing ``FrameEmotionSignals`` contract (per-sample
valence/arousal in [0, 1] plus a mapped dominant-emotion label), so the rest of
the timeline/fusion/provenance pipeline keeps working unchanged.
"""

from __future__ import annotations

import functools
import logging
import os
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..emotion_analyzer import FrameEmotionSignals
from ..provider_exceptions import ProviderDependencyError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ...processing.frame_extractor import SampledFrame

logger = logging.getLogger(__name__)

# HSEmotion enet_b2_8 (AffectNet, 8 classes) → product emotion vocabulary.
_HSEMOTION_LABEL_MAP: dict[str, str] = {
    "anger": "Tension",
    "contempt": "Tension",
    "disgust": "Tension",
    "fear": "Tension",
    "happiness": "Joy",
    "neutral": "Neutral",
    "sadness": "Sadness",
    "surprise": "Surprise",
}

# Russell's circumplex weights for the 8 AffectNet classes → continuous V/A.
_VALENCE_WEIGHTS: dict[str, float] = {
    "happiness": 1.0,
    "surprise": 0.2,
    "neutral": 0.0,
    "contempt": -0.4,
    "anger": -0.6,
    "fear": -0.7,
    "sadness": -0.8,
    "disgust": -0.8,
}
_AROUSAL_WEIGHTS: dict[str, float] = {
    "anger": 0.8,
    "fear": 0.7,
    "surprise": 0.8,
    "happiness": 0.5,
    "contempt": 0.1,
    "disgust": 0.3,
    "neutral": -0.3,
    "sadness": -0.5,
}

# Pretrained YOLOv8-Face weights (single "FACE" class). Overridable via env.
_DEFAULT_FACE_REPO = "arnabdhar/YOLOv8-Face-Detection"
_DEFAULT_FACE_FILE = "model.pt"

_face_model = None
_hsemotion_model = None
_onnx_backend = None
_load_lock = threading.Lock()


def _torch_device() -> str:
    import torch

    return "cuda" if torch.cuda.is_available() else "cpu"


def _resolve_face_model_path() -> str:
    override = os.environ.get("AUREA_FACE_DETECTOR_PATH") or os.environ.get("FACE_DETECTOR_PATH")
    if override:
        return override
    from huggingface_hub import hf_hub_download

    repo = os.environ.get("AUREA_FACE_DETECTOR_REPO", _DEFAULT_FACE_REPO)
    filename = os.environ.get("AUREA_FACE_DETECTOR_FILE", _DEFAULT_FACE_FILE)
    return hf_hub_download(repo_id=repo, filename=filename)


def _load_face_detector():
    """Lazy-load and cache the YOLOv8-Face detector (process-wide)."""
    global _face_model
    if _face_model is not None:
        return _face_model
    with _load_lock:
        if _face_model is None:
            from ultralytics import YOLO

            path = _resolve_face_model_path()
            logger.info("Loading YOLOv8-Face detector from %s …", path)
            _face_model = YOLO(path)
            logger.info("YOLOv8-Face detector loaded.")
    return _face_model


def _patch_timm_version_drift(model) -> None:
    """Add attributes newer timm forwards expect but old pickles lack.

    HSEmotion checkpoints are full-pickled ``timm`` EfficientNet objects created
    with an older timm. Newer timm (>=1.0) EfficientNet block ``forward`` methods
    reference ``self.conv_s2d`` (space-to-depth) and ``self.aa`` (anti-aliasing),
    which those pickled block instances don't have. Setting the space-to-depth
    conv to ``None`` and anti-aliasing to identity restores the original
    behaviour (both were no-ops for these checkpoints) so inference runs.
    """
    import torch.nn as nn

    for module in model.modules():
        if type(module).__module__ == "timm.models._efficientnet_blocks":
            if not hasattr(module, "conv_s2d"):
                module.conv_s2d = None
            if not hasattr(module, "aa"):
                module.aa = nn.Identity()


def _load_hsemotion_model():
    """Lazy-load and cache the HSEmotion recognizer (process-wide).

    HSEmotion ships full-pickle checkpoints; PyTorch >= 2.6 defaults
    ``torch.load(weights_only=True)`` which rejects them, so ``torch.load`` is
    temporarily forced to ``weights_only=False`` only while the trusted,
    locally-cached checkpoint is loaded.
    """
    global _hsemotion_model
    if _hsemotion_model is not None:
        return _hsemotion_model
    with _load_lock:
        if _hsemotion_model is None:
            import torch
            from hsemotion.facial_emotions import HSEmotionRecognizer

            model_name = os.environ.get("AUREA_HSEMOTION_MODEL", "enet_b2_8")
            device = _torch_device()
            logger.info("Loading HSEmotion model %s on %s …", model_name, device)
            _orig_load = torch.load
            torch.load = functools.partial(_orig_load, weights_only=False)
            try:
                recognizer = HSEmotionRecognizer(model_name=model_name, device=device)
            finally:
                torch.load = _orig_load
            if getattr(recognizer, "model", None) is not None:
                _patch_timm_version_drift(recognizer.model)
            _hsemotion_model = recognizer
            logger.info("HSEmotion model loaded.")
    return _hsemotion_model


def validate_dependencies() -> None:
    try:
        import cv2  # noqa: F401
        import huggingface_hub  # noqa: F401
        import numpy  # noqa: F401
        import supervision  # noqa: F401
        import torch  # noqa: F401
        import ultralytics  # noqa: F401
        from hsemotion.facial_emotions import HSEmotionRecognizer  # noqa: F401
    except Exception as exc:  # pragma: no cover - dependency guard
        raise ProviderDependencyError(
            "HSEmotion emotion pipeline requested but required dependencies "
            "(ultralytics, supervision, hsemotion, torch, opencv) are not available"
        ) from exc


@dataclass
class _CachedEmotion:
    valence: float
    arousal: float
    dominant: str
    last_time: float


def _logits_to_va(logits, idx_to_class) -> tuple[float, float, str]:
    """Map an 8-class AffectNet logit row → (valence, arousal, dominant_label).

    Shared by the torch and ONNX backends so both produce identical semantics;
    only the source of ``logits`` differs.
    """
    import numpy as np

    logits = np.asarray(logits, dtype=float).ravel()
    exp = np.exp(logits - logits.max())
    probs = exp / (exp.sum() or 1.0)

    raw_valence = 0.0
    raw_arousal = 0.0
    for i, prob in enumerate(probs):
        key = str(idx_to_class.get(i, "")).lower()
        raw_valence += prob * _VALENCE_WEIGHTS.get(key, 0.0)
        raw_arousal += prob * _AROUSAL_WEIGHTS.get(key, 0.0)

    dominant_key = str(idx_to_class.get(int(np.argmax(probs)), "")).lower()
    valence = float(max(0.0, min(1.0, (raw_valence + 1.0) / 2.0)))
    arousal = float(max(0.0, min(1.0, (raw_arousal + 1.0) / 2.0)))
    dominant = _HSEMOTION_LABEL_MAP.get(dominant_key, "Neutral")
    return valence, arousal, dominant


class _TorchEmotionBackend:
    """HSEmotion inference via the PyTorch recognizer (face-by-face)."""

    kind = "torch"

    def __init__(self, recognizer):
        self._recognizer = recognizer
        self._idx_to_class = getattr(recognizer, "idx_to_class", {})

    def predict_batch(self, faces_rgb) -> list[tuple[float, float, str]]:
        out: list[tuple[float, float, str]] = []
        for face_rgb in faces_rgb:
            _, scores = self._recognizer.predict_emotions(face_rgb, logits=True)
            out.append(_logits_to_va(scores, self._idx_to_class))
        return out


class _OnnxEmotionBackend:
    """HSEmotion inference via ONNX Runtime with true batched face inference.

    The exported ONNX graph is HSEmotion's EfficientNet feature extractor
    (classifier head stripped to ``Identity`` inside HSEmotion). The linear
    head (``classifier_weights``/``bias``) stays in numpy, exactly reproducing
    ``get_probab`` = ``features @ Wᵀ + b``. Preprocessing reuses the identical
    torchvision transform HSEmotion applies, so outputs match the torch path.
    """

    kind = "onnx"

    def __init__(self, session, input_name, weights, bias, idx_to_class, img_size):
        from torchvision import transforms

        self._session = session
        self._input_name = input_name
        self._weights = weights
        self._bias = bias
        self._idx_to_class = idx_to_class
        self._img_size = img_size
        self._transforms = transforms.Compose(
            [
                transforms.Resize((img_size, img_size)),
                transforms.ToTensor(),
                transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
            ]
        )

    def _preprocess(self, faces_rgb):
        import numpy as np
        from PIL import Image

        tensors = [self._transforms(Image.fromarray(face)).numpy() for face in faces_rgb]
        return np.stack(tensors).astype(np.float32)

    def predict_batch(self, faces_rgb) -> list[tuple[float, float, str]]:
        if not faces_rgb:
            return []
        batch = self._preprocess(faces_rgb)
        features = self._session.run(None, {self._input_name: batch})[0]
        logits = features @ self._weights.T + self._bias
        return [_logits_to_va(row, self._idx_to_class) for row in logits]


# CUDA libraries ONNX Runtime needs from the venv ``nvidia`` packages. Kept to
# an explicit allow-list: loading everything (esp. nvblas/nccl/nvshmem) with
# RTLD_GLOBAL can crash the process.
_ORT_CUDA_LIB_PREFIXES = (
    "libcudart", "libcublas", "libcublasLt", "libcufft", "libcurand",
    "libcusparse", "libnvrtc", "libnvJitLink", "libcudnn",
)


def _import_onnxruntime():
    """Import ``onnxruntime`` with the venv CUDA libraries available.

    ``onnxruntime-gpu`` links against ``libcudart.so`` etc. that live under the
    ``nvidia`` pip packages and aren't on the default loader path. Importing
    ``torch`` first is enough on this box (it loads compatible CUDA libs
    globally). Only if that still isn't sufficient do we preload a narrow
    allow-list of CUDA/cuDNN libs — never the full ``nvidia`` tree, since
    globally loading nvblas/nccl/nvshmem can segfault.
    """
    try:
        import torch  # noqa: F401  # loads compatible CUDA libs for the process
    except Exception:  # pragma: no cover - torch is a hard dep of the pipeline
        pass

    try:
        import onnxruntime as ort

        return ort
    except ImportError:
        pass

    import ctypes
    import glob

    # ``nvidia`` is a namespace package (``__file__`` is None); use ``__path__``.
    nvidia_roots: list[str] = []
    try:
        import nvidia

        nvidia_roots = [p for p in getattr(nvidia, "__path__", []) if p]
    except Exception:  # pragma: no cover - only when nvidia pkgs absent
        nvidia_roots = []

    for nvidia_root in nvidia_roots:
        for pattern in ("cu13/lib", "cu12/lib", "cudnn/lib"):
            for lib_dir in sorted(glob.glob(os.path.join(nvidia_root, pattern))):
                for so in sorted(glob.glob(os.path.join(lib_dir, "lib*.so*"))):
                    name = os.path.basename(so)
                    if not name.startswith(_ORT_CUDA_LIB_PREFIXES):
                        continue
                    try:
                        ctypes.CDLL(so, mode=ctypes.RTLD_GLOBAL)
                    except OSError:
                        pass

    import onnxruntime as ort

    return ort


def _hsemotion_onnx_dir() -> str:
    directory = os.environ.get("AUREA_HSEMOTION_ONNX_DIR") or os.path.join(
        os.path.expanduser("~"), ".hsemotion"
    )
    os.makedirs(directory, exist_ok=True)
    return directory


def _export_hsemotion_onnx_if_needed(model_name: str) -> tuple[str, str]:
    """Export the HSEmotion feature extractor to ONNX once; cache on disk.

    Returns ``(onnx_path, head_path)``. The linear classifier head is saved
    alongside as ``.npz`` so subsequent runs skip loading the torch recognizer
    entirely. Uses a dynamic batch axis at (1, 3, img_size, img_size) — note
    ``enet_b2`` uses 260×260, not 224.
    """
    import numpy as np

    directory = _hsemotion_onnx_dir()
    onnx_path = os.path.join(directory, f"{model_name}.onnx")
    head_path = os.path.join(directory, f"{model_name}_head.npz")
    if os.path.exists(onnx_path) and os.path.exists(head_path):
        return onnx_path, head_path

    try:
        import onnx  # noqa: F401  # torch.onnx.export serialises via this package
    except ImportError as exc:
        raise ProviderDependencyError(
            "HSEmotion ONNX export requires the 'onnx' package to serialise the "
            "model (one-time, export only). Install it into the venv "
            "(e.g. `.venv/bin/pip install onnx`) or unset AUREA_HSEMOTION_BACKEND "
            "to keep using the torch backend."
        ) from exc

    import torch

    recognizer = _load_hsemotion_model()  # torch load + timm patch workarounds
    img_size = int(getattr(recognizer, "img_size", 260))
    model = recognizer.model.eval()
    dummy = torch.zeros(1, 3, img_size, img_size, device=recognizer.device)
    logger.info("Exporting HSEmotion %s to ONNX → %s", model_name, onnx_path)
    # dynamo=False forces the legacy TorchScript exporter, which does not pull
    # in the optional ``onnxscript`` dependency that the new dynamo path needs.
    torch.onnx.export(
        model,
        dummy,
        onnx_path,
        input_names=["input"],
        output_names=["features"],
        dynamic_axes={"input": {0: "batch"}, "features": {0: "batch"}},
        opset_version=17,
        dynamo=False,
    )
    idx_to_class = getattr(recognizer, "idx_to_class", {})
    np.savez(
        head_path,
        weights=np.asarray(recognizer.classifier_weights, dtype=np.float32),
        bias=np.asarray(recognizer.classifier_bias, dtype=np.float32),
        img_size=np.asarray(img_size, dtype=np.int64),
        idx_keys=np.asarray(list(idx_to_class.keys()), dtype=np.int64),
        idx_vals=np.asarray([str(idx_to_class[k]) for k in idx_to_class.keys()]),
    )
    return onnx_path, head_path


def _build_onnx_backend() -> "_OnnxEmotionBackend":
    import numpy as np

    model_name = os.environ.get("AUREA_HSEMOTION_MODEL", "enet_b2_8")
    onnx_path, head_path = _export_hsemotion_onnx_if_needed(model_name)

    ort = _import_onnxruntime()

    providers = []
    if _torch_device() == "cuda":
        providers.append("CUDAExecutionProvider")
    providers.append("CPUExecutionProvider")
    session = ort.InferenceSession(onnx_path, providers=providers)

    head = np.load(head_path, allow_pickle=False)
    idx_to_class = {int(k): str(v) for k, v in zip(head["idx_keys"], head["idx_vals"])}
    backend = _OnnxEmotionBackend(
        session=session,
        input_name=session.get_inputs()[0].name,
        weights=head["weights"],
        bias=head["bias"],
        idx_to_class=idx_to_class,
        img_size=int(head["img_size"]),
    )
    logger.info("HSEmotion ONNX backend ready (providers=%s)", session.get_providers())
    return backend


def _load_emotion_backend():
    """Return the active emotion backend (``onnx`` opt-in, else ``torch``).

    ``AUREA_HSEMOTION_BACKEND=onnx`` enables the batched ONNX Runtime path; any
    failure to build it (missing ORT, CUDA libs, export error) logs and falls
    back to the torch recognizer so emotion analysis never breaks.
    """
    global _onnx_backend
    backend = os.environ.get("AUREA_HSEMOTION_BACKEND", "torch").strip().lower()
    if backend == "onnx":
        if _onnx_backend is None:
            with _load_lock:
                if _onnx_backend is None:
                    try:
                        _onnx_backend = _build_onnx_backend()
                    except Exception:
                        logger.warning(
                            "HSEmotion ONNX backend unavailable; falling back to torch",
                            exc_info=True,
                        )
                        _onnx_backend = False
        if _onnx_backend:
            return _onnx_backend
    return _TorchEmotionBackend(_load_hsemotion_model())


def _iter_frames(samples, video_path, interval_seconds):
    """Yield (time_seconds, BGR frame) tuples for sampled frames."""
    import cv2

    if samples is not None:
        for sample in samples:
            frame = cv2.imread(str(sample.path))
            yield float(getattr(sample, "time_seconds", 0.0)), frame
        return

    if not video_path:
        return
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        logger.warning("Cannot open video for HSEmotion per-frame: %s", video_path)
        return
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    frame_step = max(1, int(fps * interval_seconds))
    frame_idx = 0
    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            if frame_idx % frame_step == 0:
                yield round(frame_idx / fps, 3), frame
            frame_idx += 1
    finally:
        cap.release()


def analyze_frames_hsemotion(
    video_path: str | None = None,
    interval_seconds: float = 1.0,
    samples: "Sequence[SampledFrame] | None" = None,
) -> FrameEmotionSignals | None:
    """Per-frame emotion via YOLOv8-Face + ByteTrack + HSEmotion.

    Produces one (valence, arousal, dominant_emotion) triple per sampled frame,
    aligned by index with ``samples`` (or the decoded interval frames). Frames
    with no detected face yield neutral (0.5, 0.5, ``None``) to match the prior
    DeepFace failure semantics. Returns ``None`` if dependencies are missing or
    no frames could be analysed.
    """
    validate_dependencies()

    import cv2
    import supervision as sv

    detector = _load_face_detector()
    backend = _load_emotion_backend()

    device = _torch_device()
    yolo_device = 0 if device == "cuda" else "cpu"
    conf = float(os.environ.get("AUREA_FACE_DETECTOR_CONF", "0.35"))
    refresh_seconds = float(os.environ.get("AUREA_EMOTION_REFRESH_SECONDS", "1.0"))

    frame_rate = max(1, round(1.0 / interval_seconds)) if interval_seconds > 0 else 30
    tracker = sv.ByteTrack(frame_rate=frame_rate)
    cache: dict[int, _CachedEmotion] = {}

    valence_list: list[float] = []
    arousal_list: list[float] = []
    dominant_list: list[str | None] = []
    analysed_faces = 0

    for time_seconds, frame in _iter_frames(samples, video_path, interval_seconds):
        if frame is None:
            valence_list.append(0.5)
            arousal_list.append(0.5)
            dominant_list.append(None)
            continue

        try:
            result = detector.predict(frame, conf=conf, device=yolo_device, verbose=False)[0]
            detections = sv.Detections.from_ultralytics(result)
            tracked = tracker.update_with_detections(detections)
        except Exception:
            logger.debug("YOLOv8-Face/ByteTrack failed on frame at %.2fs", time_seconds, exc_info=True)
            valence_list.append(0.5)
            arousal_list.append(0.5)
            dominant_list.append(None)
            continue

        # Prefer tracked boxes (persistent IDs); fall back to raw detections.
        if len(tracked) > 0:
            boxes = tracked.xyxy
            ids = tracked.tracker_id
        elif len(detections) > 0:
            boxes = detections.xyxy
            ids = [None] * len(detections)
        else:
            boxes = []
            ids = []

        h, w = frame.shape[:2]

        # Phase 1: resolve cache hits, collect uncached crops for one batched call.
        entries: list[dict] = []
        faces_to_compute: list = []
        compute_slots: list[int] = []

        for box, track_id in zip(boxes, ids):
            x1, y1, x2, y2 = (int(max(0, box[0])), int(max(0, box[1])),
                              int(min(w, box[2])), int(min(h, box[3])))
            if x2 <= x1 or y2 <= y1:
                continue
            area = float((x2 - x1) * (y2 - y1))
            tid = int(track_id) if track_id is not None else None

            cached = cache.get(tid) if tid is not None else None
            if cached is not None and (time_seconds - cached.last_time) < refresh_seconds:
                entries.append({"area": area, "tid": tid,
                                "result": (cached.valence, cached.arousal, cached.dominant)})
            else:
                face_bgr = frame[y1:y2, x1:x2]
                face_rgb = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2RGB)
                compute_slots.append(len(entries))
                faces_to_compute.append(face_rgb)
                entries.append({"area": area, "tid": tid, "result": None})

        # Phase 2: one batched inference for all uncached faces in this frame.
        if faces_to_compute:
            results = backend.predict_batch(faces_to_compute)
            analysed_faces += len(results)
            for slot, res in zip(compute_slots, results):
                entries[slot]["result"] = res
                tid = entries[slot]["tid"]
                if tid is not None:
                    v, a, dominant = res
                    cache[tid] = _CachedEmotion(v, a, dominant, time_seconds)

        best_area = -1.0
        best: tuple[float, float, str] | None = None
        for entry in entries:
            if entry["result"] is None:
                continue
            if entry["area"] > best_area:
                best_area = entry["area"]
                best = entry["result"]

        if best is None:
            valence_list.append(0.5)
            arousal_list.append(0.5)
            dominant_list.append(None)
        else:
            valence_list.append(best[0])
            arousal_list.append(best[1])
            dominant_list.append(best[2])

    if not valence_list:
        logger.warning("No frames analysed for HSEmotion per-frame emotion")
        return None

    logger.info(
        "HSEmotion per-frame emotion: %d frames, %d face inferences (cache-skipped the rest)",
        len(valence_list),
        analysed_faces,
    )
    return FrameEmotionSignals(
        valence=valence_list,
        arousal=arousal_list,
        dominant_emotions=dominant_list,
    )
