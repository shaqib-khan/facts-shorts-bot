"""Track processed source videos and prevent duplicate YouTube Shorts uploads."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path


def load_history(path: Path) -> dict:
    """Load processed video history from JSON."""
    if not path.exists():
        return {"processed_ids": [], "clips": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"processed_ids": [], "clips": []}


def save_history(path: Path, data: dict) -> None:
    """Persist processed video history to JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def compute_file_hash(video_path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 hash of a rendered MP4 to prevent duplicate uploads."""
    h = hashlib.sha256()
    with video_path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_processed(path: Path, video_id: str) -> bool:
    """Return True if a source video ID has already been clipped."""
    data = load_history(path)
    return video_id in set(data.get("processed_ids", []))


def is_duplicate_upload(
    path: Path,
    source_id: str,
    title: str = "",
    file_hash: str | None = None,
) -> tuple[bool, str]:
    """Check whether this Short was already uploaded by source ID, title, or file hash."""
    data = load_history(path)
    norm_title = _normalize_title(title) if title else ""
    for clip in data.get("clips", []):
        if not clip.get("uploaded_id"):
            continue
        if source_id and clip.get("source_id") == source_id:
            return True, f"source_id={source_id} already uploaded as {clip['uploaded_id']}"
        if file_hash and clip.get("file_hash") == file_hash:
            return True, f"identical MP4 already uploaded as {clip['uploaded_id']}"
        existing_title = _normalize_title(str(clip.get("uploaded_title") or ""))
        if norm_title and existing_title and norm_title == existing_title:
            return True, f"duplicate title already uploaded as {clip['uploaded_id']}"
    return False, ""


def mark_processed(
    path: Path,
    video_id: str,
    title: str,
    yt_video_id: str | None = None,
    file_hash: str | None = None,
    uploaded_title: str | None = None,
) -> None:
    """Record a processed source video and optional uploaded YouTube Short metadata."""
    data = load_history(path)
    ids = data.setdefault("processed_ids", [])
    if video_id not in ids:
        ids.append(video_id)
    record: dict = {
        "source_id": video_id,
        "source_title": title,
        "uploaded_id": yt_video_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if file_hash:
        record["file_hash"] = file_hash
    if uploaded_title:
        record["uploaded_title"] = uploaded_title
    data.setdefault("clips", []).append(record)
    save_history(path, data)
