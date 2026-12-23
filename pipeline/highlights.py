"""AI-powered highlight & metadata selection for Facts, Science & History Shorts."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from pipeline.config import PipelineConfig
from pipeline.fetcher import SourceVideo, TranscriptSegment
from pipeline.llm_client import QuotaExhaustedError, call_llm_json, make_cache_key

HOOK_KEYWORDS = (
    "did you know",
    "scientists",
    "discovered",
    "actually",
    "million years",
    "billion",
    "ancient",
    "secret",
    "never",
    "impossible",
    "strange",
    "weird",
    "history",
    "universe",
    "quantum",
)


@dataclass
class ClipPlan:
    """Selected highlight window and complete YouTube Shorts metadata."""

    start_sec: float
    end_sec: float
    hook: str
    yt_title: str
    yt_description: str
    tags: list[str]
    hashtags: list[str] | None = None
    source: str = "fallback"  # "llm" or "fallback"


def _format_transcript_for_llm(segments: list[TranscriptSegment], max_chars: int = 12000) -> str:
    lines: list[str] = []
    total = 0
    for seg in segments:
        line = f"[{seg.start:.1f}-{seg.end:.1f}] {seg.text}"
        if total + len(line) > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


def _normalize_hashtags(raw: object) -> list[str]:
    defaults = ["#shorts", "#facts", "#science", "#history", "#didyouknow"]
    if not isinstance(raw, list):
        return defaults
    tags: list[str] = []
    for item in raw:
        t = re.sub(r"[^a-zA-Z0-9_]", "", str(item).lstrip("#")).lower()
        if t:
            h = f"#{t}"
            if h not in tags:
                tags.append(h)
    if "#shorts" not in tags:
        tags.insert(0, "#shorts")
    return tags[:8] or defaults


def _fallback_highlight(source: SourceVideo, config: PipelineConfig) -> ClipPlan:
    """Score transcript windows by fact/science hook keywords, or pick a clean mid-video slice."""
    max_len = min(float(config.clip_max_sec), float(config.max_short_sec))
    target_len = min(45.0, max_len)
    if source.duration > 0:
        max_start = max(0.0, source.duration - target_len)
    else:
        max_start = 0.0

    best_start = min(max_start, max(10.0, source.duration * 0.2))
    best_score = -1

    if source.segments:
        for i, seg in enumerate(source.segments):
            if seg.start > max_start and max_start > 0:
                break
            window_text = " ".join(
                s.text.lower()
                for s in source.segments[i : i + 12]
                if s.end - seg.start <= target_len
            )
            score = sum(2 for kw in HOOK_KEYWORDS if kw in window_text) + min(len(window_text) // 80, 3)
            if score > best_score:
                best_score = score
                best_start = seg.start

    end_sec = best_start + target_len
    if source.duration > 0:
        end_sec = min(end_sec, source.duration)

    clean_title = re.sub(r"\s+", " ", source.title).strip()[:75]
    hashtags = ["#shorts", "#facts", "#science", "#history", "#didyouknow"]
    return ClipPlan(
        start_sec=round(best_start, 2),
        end_sec=round(end_sec, 2),
        hook="WAIT UNTIL THE END",
        yt_title=f"{clean_title} #shorts",
        yt_description=(
            f"Clipped from: {source.title} ({source.channel})\n"
            f"Original video: {source.url}\n\n"
            f"{' '.join(hashtags)}"
        ),
        tags=["shorts", "facts", "science", "history", "education"],
        hashtags=hashtags,
        source="fallback",
    )


def select_highlight(source: SourceVideo, config: PipelineConfig) -> ClipPlan:
    """Use ONE cached, rate-limited LLM request to pick highlight + all Shorts metadata."""
    if not config.llm_api_key or not source.segments:
        return _fallback_highlight(source, config)

    max_len = min(int(config.clip_max_sec), int(config.max_short_sec))
    transcript_text = _format_transcript_for_llm(source.segments)
    transcript_hash = hashlib.sha256(transcript_text.encode("utf-8", errors="ignore")).hexdigest()[:16]
    cache_key = make_cache_key(
        config.llm_model,
        "highlight_v2",
        f"{source.video_id}|{config.clip_min_sec}|{max_len}|{transcript_hash}",
    )

    prompt = (
        f'You are a viral YouTube Shorts editor specializing in Facts, Science, and History.\n'
        f'From "{source.title}" by {source.channel} (duration: {source.duration:.0f}s), select ONE '
        f'self-contained segment between {config.clip_min_sec} and {max_len} seconds that starts on a '
        f'curiosity hook and ends cleanly on a complete thought.\n'
        f'Return ONLY valid JSON with these exact keys:\n'
        f'{{\n'
        f'  "start_sec": <number>,\n'
        f'  "end_sec": <number>,\n'
        f'  "hook": "<3-6 word uppercase visual hook>",\n'
        f'  "yt_title": "<catchy title under 85 chars ending with #shorts>",\n'
        f'  "yt_description": "<2 concise engaging sentences>",\n'
        f'  "hashtags": ["#shorts", "#facts", "#science", "#history", "<1-2 topic hashtags>"],\n'
        f'  "tags": ["shorts", "facts", "science", "history", "<3-6 topic tags>"]\n'
        f'}}\n\n'
        f'Transcript:\n{transcript_text}'
    )

    try:
        data = call_llm_json(prompt, config=config, cache_key=cache_key, temperature=0.4, timeout=45.0)
    except QuotaExhaustedError as exc:
        print(f"      [warn] Groq quota exhausted ({exc}); using local keyword highlight fallback.")
        return _fallback_highlight(source, config)

    if not data:
        return _fallback_highlight(source, config)

    try:
        start = float(data["start_sec"])
        end = float(data["end_sec"])
        dur = end - start
        if dur < config.clip_min_sec or dur > max_len:
            end = start + min(45.0, float(max_len))
        if source.duration > 0:
            end = min(end, source.duration)
            start = max(0.0, min(start, max(0.0, end - config.clip_min_sec)))
        if end - start > config.max_short_sec:
            end = start + float(config.max_short_sec)

        yt_title = str(data.get("yt_title", source.title)).strip()[:95]
        if "#shorts" not in yt_title.lower():
            yt_title = f"{yt_title[:85]} #shorts"

        hashtags = _normalize_hashtags(data.get("hashtags"))
        raw_desc = str(data.get("yt_description", "")).strip()
        full_desc = (
            f"{raw_desc}\n\n"
            f"Clipped from: {source.title} ({source.channel})\n"
            f"Original video: {source.url}\n\n"
            f"{' '.join(hashtags)}"
        ).strip()

        raw_tags = data.get("tags", ["facts", "science", "history", "shorts"])
        tags = [str(t).strip()[:30] for t in raw_tags if str(t).strip()][:12]
        if "shorts" not in {t.lower() for t in tags}:
            tags.insert(0, "shorts")

        return ClipPlan(
            start_sec=round(start, 2),
            end_sec=round(end, 2),
            hook=str(data.get("hook", "MIND-BLOWING FACT")).upper()[:40],
            yt_title=yt_title,
            yt_description=full_desc,
            tags=tags,
            hashtags=hashtags,
            source="llm",
        )
    except (KeyError, TypeError, ValueError) as exc:
        print(f"      [warn] Invalid LLM highlight payload ({exc}); using local fallback.")
        return _fallback_highlight(source, config)
