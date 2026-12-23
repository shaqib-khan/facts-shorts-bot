"""Local Faster-Whisper subtitle generator (100% free, zero API usage)."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from pipeline.config import PipelineConfig
from pipeline.fetcher import TranscriptSegment


def _load_cached_transcript(cache_file: Path) -> list[TranscriptSegment] | None:
    if not cache_file.exists():
        return None
    try:
        items = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(items, list) or not items:
            return None
        return [TranscriptSegment(start=float(x["start"]), end=float(x["end"]), text=str(x["text"])) for x in items]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, OSError):
        return None


def _save_cached_transcript(cache_file: Path, segments: list[TranscriptSegment]) -> None:
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps([asdict(s) for s in segments], indent=2), encoding="utf-8")


def transcribe_media(
    media_path: Path,
    video_id: str,
    config: PipelineConfig,
    language: str = "en",
) -> list[TranscriptSegment]:
    """Transcribe a local audio/video file using Faster-Whisper with disk caching."""
    cache_file = config.transcript_cache_dir / f"{video_id}_{config.whisper_model}.json"
    cached = _load_cached_transcript(cache_file)
    if cached is not None:
        print(f"      [Whisper] Cache HIT ({len(cached)} segments) for {video_id}.")
        return cached

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("      [warn] faster-whisper not installed; skipping local transcription.")
        return []

    print(
        f"      [Whisper] Transcribing {media_path.name} locally "
        f"(model={config.whisper_model}, compute={config.whisper_compute_type})..."
    )
    model = WhisperModel(
        config.whisper_model,
        device=config.whisper_device,
        compute_type=config.whisper_compute_type,
    )
    raw_segments, _ = model.transcribe(
        str(media_path),
        language=language,
        vad_filter=True,
        beam_size=1,
    )

    segments: list[TranscriptSegment] = []
    for seg in raw_segments:
        text = (seg.text or "").strip()
        if text and seg.end > seg.start:
            segments.append(TranscriptSegment(start=round(seg.start, 2), end=round(seg.end, 2), text=text))

    if segments:
        _save_cached_transcript(cache_file, segments)
    print(f"      [Whisper] Done ({len(segments)} segments).")
    return segments

