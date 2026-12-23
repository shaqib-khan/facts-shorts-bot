"""Configuration and Facts/Science/History topic presets."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

DEFAULT_QUERIES: list[str] = [
    "amazing science facts explained",
    "mind blowing space discoveries documentary",
    "ancient history mysteries uncovered",
    "weird biology facts you didn't know",
    "physics paradoxes explained simply",
    "forgotten historical turning points",
    "deep ocean discoveries science",
]


@dataclass
class PipelineConfig:
    """Runtime configuration loaded from environment variables."""

    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", "").strip())
    llm_base_url: str = field(
        default_factory=lambda: os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1").strip().rstrip("/")
    )
    llm_model: str = field(
        default_factory=lambda: os.getenv("LLM_MODEL", "llama-3.3-70b-versatile").strip()
    )
    llm_max_rpm: int = field(default_factory=lambda: max(1, int(os.getenv("LLM_MAX_RPM", "10"))))
    llm_max_rpd: int = field(default_factory=lambda: max(1, int(os.getenv("LLM_MAX_RPD", "100"))))
    llm_max_retries: int = field(default_factory=lambda: max(0, int(os.getenv("LLM_MAX_RETRIES", "2"))))
    llm_cache_ttl_days: int = field(default_factory=lambda: max(1, int(os.getenv("LLM_CACHE_TTL_DAYS", "30"))))
    whisper_model: str = field(default_factory=lambda: os.getenv("WHISPER_MODEL", "base").strip())
    whisper_device: str = field(default_factory=lambda: os.getenv("WHISPER_DEVICE", "auto").strip())
    whisper_compute_type: str = field(default_factory=lambda: os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip())
    clip_min_sec: int = field(default_factory=lambda: int(os.getenv("CLIP_MIN_SEC", "25")))
    clip_max_sec: int = field(default_factory=lambda: int(os.getenv("CLIP_MAX_SEC", "55")))
    max_short_sec: int = field(default_factory=lambda: min(60, int(os.getenv("MAX_SHORT_SEC", "60"))))
    min_source_sec: int = field(default_factory=lambda: int(os.getenv("MIN_SOURCE_SEC", "90")))
    max_source_sec: int = field(default_factory=lambda: int(os.getenv("MAX_SOURCE_SEC", "2700")))
    output_dir: Path = field(default_factory=lambda: Path(os.getenv("OUTPUT_DIR", "output")))
    yt_category_id: str = field(default_factory=lambda: os.getenv("YT_CATEGORY_ID", "28"))  # Science & Tech

    @property
    def history_file(self) -> Path:
        return self.output_dir / "history" / "processed.json"

    @property
    def runs_dir(self) -> Path:
        return self.output_dir / "runs"

    @property
    def cache_dir(self) -> Path:
        return self.output_dir / "cache"

    @property
    def llm_cache_file(self) -> Path:
        return self.cache_dir / "llm_cache.json"

    @property
    def quota_file(self) -> Path:
        return self.cache_dir / "groq_quota.json"

    @property
    def transcript_cache_dir(self) -> Path:
        return self.cache_dir / "transcripts"
