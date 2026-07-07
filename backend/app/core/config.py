from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "Aurea Viral Intelligence"
    version: str = "0.1.0"
    debug: bool = True

    # Environment: "local" | "staging" | "production"
    environment: str = "local"

    uploads_dir: Path = Path(__file__).resolve().parents[3] / "uploads"

    # Storage backend: "local" for filesystem, "s3" for future cloud storage
    storage_backend: str = "local"

    # When True, delete all intermediate artifacts (uploaded video, proxy,
    # frames, audio, feature tensors) once analysis finishes, keeping only
    # result.json. These artifacts are reproducible and are never reused across
    # uploads, so retaining them only wastes disk. Disabling this keeps the
    # source video available for on-demand clip export.
    cleanup_artifacts: bool = True

    # CORS — overridden per environment via AUREA_CORS_ORIGINS env var
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # Future: auth provider integration (Clerk JWT validation)
    auth_enabled: bool = False

    # Queue backend: "thread" for in-process (default), "redis" for RQ workers
    queue_backend: str = "thread"

    # Redis connection URL (used when queue_backend == "redis")
    redis_url: str = "redis://localhost:6379/0"

    # Phase 14: model-adapter provider flags (heuristic defaults)
    visual_analyzer_provider: str = "heuristic"  # heuristic | yolo
    emotion_analyzer_provider: str = "hsemotion"  # heuristic | hsemotion | deepface
    enable_temporal_analysis: bool = False
    temporal_analyzer_provider: str = "heuristic"  # heuristic | videomae
    explanation_provider: str = "heuristic"  # heuristic | qwen
    explanation_cache_enabled: bool = True

    model_config = {"env_prefix": "AUREA_"}


settings = Settings()

# Ensure uploads directory exists (local storage only)
if settings.storage_backend == "local":
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
