"""Downscaled video proxy — one GPU/NVDEC decode instead of many 4K decodes.

Several pipeline stages (frame sampling, CLIP memorability, VideoMAE, scene
detection) each open and decode the source video. On 4K footage that decode
dominates the pipeline cost. Producing a single downscaled proxy once (decoded
and re-encoded on the GPU via NVDEC + scale_cuda + NVENC when available) lets all
those stages run on a small file, collapsing several full 4K decodes into one.

The proxy keeps the original frame rate and duration (only the spatial
resolution is reduced and audio is dropped), so frame-index/timestamp maths in
the downstream stages stay valid. Audio-dependent stages keep using the original.

Everything here is best-effort: any failure returns ``None`` so callers fall
back to the original video without breaking.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_gpu_caps: bool | None = None


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def _gpu_transcode_available() -> bool:
    """True when ffmpeg can decode on NVDEC/CUDA and encode with NVENC."""
    global _gpu_caps
    if _gpu_caps is not None:
        return _gpu_caps
    _gpu_caps = False
    if not _ffmpeg_available():
        return _gpu_caps
    try:
        hwaccels = subprocess.run(
            ["ffmpeg", "-hide_banner", "-hwaccels"],
            capture_output=True, text=True, timeout=15,
        ).stdout
        encoders = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=15,
        ).stdout
        _gpu_caps = ("cuda" in hwaccels) and ("h264_nvenc" in encoders)
    except Exception:
        logger.debug("Could not probe ffmpeg GPU capabilities", exc_info=True)
        _gpu_caps = False
    return _gpu_caps


def _max_height() -> int:
    try:
        return int(os.environ.get("AUREA_PROXY_MAX_HEIGHT", "720"))
    except ValueError:
        return 720


def ensure_downscaled_proxy(
    video_path: str,
    output_dir: str,
    *,
    source_height: int | None = None,
    max_height: int | None = None,
) -> str | None:
    """Return a path to a downscaled proxy of *video_path*, or ``None``.

    Returns ``None`` (so the caller uses the original) when:
      * proxying is disabled (``AUREA_PROXY_MAX_HEIGHT<=0``),
      * ffmpeg is unavailable,
      * the source is already at/below ``max_height``,
      * or transcoding fails.

    The proxy is written to ``<output_dir>/proxy.mp4`` and reused if it already
    exists (idempotent per analysis directory).
    """
    target_h = max_height if max_height is not None else _max_height()
    if target_h <= 0:
        return None
    if not _ffmpeg_available():
        logger.debug("ffmpeg not available — skipping proxy, using original video")
        return None
    if source_height is not None and source_height > 0 and source_height <= target_h:
        # Already small enough; downscaling would only waste time/quality.
        return None

    proxy_path = Path(output_dir) / "proxy.mp4"
    if proxy_path.exists() and proxy_path.stat().st_size > 0:
        return str(proxy_path)
    proxy_path.parent.mkdir(parents=True, exist_ok=True)

    use_gpu = _gpu_transcode_available()
    if use_gpu:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
            "-i", str(video_path),
            "-vf", f"scale_cuda=-2:{target_h}",
            "-c:v", "h264_nvenc", "-preset", "p1",
            "-an", str(proxy_path),
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path),
            "-vf", f"scale=-2:{target_h}",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-an", str(proxy_path),
        ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception:
        logger.warning("Proxy transcode raised; falling back to original video", exc_info=True)
        return None

    if result.returncode != 0 or not proxy_path.exists() or proxy_path.stat().st_size == 0:
        # GPU path can fail for unsupported codecs; retry once on CPU.
        if use_gpu:
            logger.info("GPU proxy transcode failed (%s); retrying on CPU", result.stderr.strip()[:200])
            cpu_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(video_path),
                "-vf", f"scale=-2:{target_h}",
                "-c:v", "libx264", "-preset", "ultrafast",
                "-an", str(proxy_path),
            ]
            try:
                result = subprocess.run(cpu_cmd, capture_output=True, text=True, timeout=600)
            except Exception:
                logger.warning("CPU proxy transcode raised; using original", exc_info=True)
                return None
        if result.returncode != 0 or not proxy_path.exists() or proxy_path.stat().st_size == 0:
            logger.warning("Proxy transcode failed; using original video: %s", result.stderr.strip()[:200])
            return None

    logger.info(
        "Downscaled proxy created (%s, %d KB) via %s",
        proxy_path.name,
        proxy_path.stat().st_size // 1024,
        "GPU/NVENC" if use_gpu else "CPU/libx264",
    )
    return str(proxy_path)
