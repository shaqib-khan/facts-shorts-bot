"""Fetch source videos and transcripts using yt-dlp."""

from __future__ import annotations

import html
import os
import random
import re
from dataclasses import dataclass
from pathlib import Path

import yt_dlp

from pipeline.config import DEFAULT_QUERIES, PipelineConfig
from pipeline.history import is_processed


@dataclass
class TranscriptSegment:
    """A single timestamped caption line."""

    start: float
    end: float
    text: str


@dataclass
class SourceVideo:
    """Metadata and local paths for a fetched source video."""

    video_id: str
    title: str
    url: str
    channel: str
    duration: float
    video_path: Path | None
    segments: list[TranscriptSegment]


def _parse_vtt_timestamp(ts: str) -> float:
    """Convert HH:MM:SS.mmm or MM:SS.mmm to seconds."""
    parts = ts.strip().replace(",", ".").split(":")
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    if len(parts) == 2:
        m, s = parts
        return int(m) * 60 + float(s)
    return float(parts[0])


def parse_vtt(vtt_path: Path) -> list[TranscriptSegment]:
    """Parse a WebVTT subtitle file into clean, deduplicated segments."""
    if not vtt_path.exists():
        return []

    raw_lines = vtt_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    time_re = re.compile(r"(\d{1,2}:?\d{2}:\d{2}[.,]\d{3})\s*-->\s*(\d{1,2}:?\d{2}:\d{2}[.,]\d{3})")
    tag_re = re.compile(r"<[^>]+>")

    segments: list[TranscriptSegment] = []
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i].strip()
        match = time_re.search(line)
        if not match:
            i += 1
            continue

        start = _parse_vtt_timestamp(match.group(1))
        end = _parse_vtt_timestamp(match.group(2))
        i += 1
        text_parts: list[str] = []
        while i < len(raw_lines) and raw_lines[i].strip():
            cleaned = tag_re.sub("", raw_lines[i]).strip()
            cleaned = html.unescape(cleaned)
            if cleaned:
                text_parts.append(cleaned)
            i += 1

        text = " ".join(text_parts).strip()
        text = re.sub(r"\s+", " ", text)
        if not text or end <= start:
            continue

        # YouTube auto-captions often repeat the previous line as a rolling window
        if segments and text == segments[-1].text:
            segments[-1].end = max(segments[-1].end, end)
            continue
        if segments and text.startswith(segments[-1].text) and len(text) > len(segments[-1].text):
            text = text[len(segments[-1].text):].strip()
            if not text:
                continue

        segments.append(TranscriptSegment(start=start, end=end, text=text))
    return segments


def _ytdlp_base_opts(run_dir: Path | None = None) -> dict:
    """Build shared yt-dlp options, writing YT_COOKIES to disk if provided."""
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "js_runtimes": {"node": {}},
    }
    yt_cookies_env = os.getenv("YT_COOKIES", "").strip()
    if yt_cookies_env:
        target_dir = run_dir or Path("output")
        target_dir.mkdir(parents=True, exist_ok=True)
        cookie_file = target_dir / "cookies.txt"
        cookie_file.write_text(yt_cookies_env, encoding="utf-8")
        opts["cookiefile"] = str(cookie_file)
    else:
        opts["extractor_args"] = {"youtube": {"player_client": ["tv_embedded", "android", "web"]}}
    return opts


def pick_candidate_urls(
    config: PipelineConfig,
    url: str | None = None,
    query: str | None = None,
    run_dir: Path | None = None,
    max_candidates: int = 5,
) -> list[dict]:
    """Resolve a direct URL or return several unprocessed Facts/Science/History candidates."""
    ydl_opts = {
        **_ytdlp_base_opts(run_dir),
        "extract_flat": True,
        "skip_download": True,
    }

    if url:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if "entries" in info:
            entries = [e for e in info["entries"] if e and not is_processed(config.history_file, e.get("id", ""))]
            if not entries:
                raise RuntimeError("No unprocessed videos found in the provided playlist/channel.")
            return [
                {"id": e["id"], "url": e.get("url") or f"https://www.youtube.com/watch?v={e['id']}"}
                for e in entries[:max_candidates]
            ]
        return [{"id": info["id"], "url": info.get("webpage_url") or url}]

    search_query = query or random.choice(DEFAULT_QUERIES)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        results = ydl.extract_info(f"ytsearch12:{search_query}", download=False)

    candidates: list[dict] = []
    entries = results.get("entries", []) if results else []
    for entry in entries:
        if not entry:
            continue
        vid = entry.get("id", "")
        dur = entry.get("duration") or 0
        if not vid or is_processed(config.history_file, vid):
            continue
        if dur and (dur < config.min_source_sec or dur > config.max_source_sec):
            continue
        candidates.append(
            {
                "id": vid,
                "url": entry.get("url") or f"https://www.youtube.com/watch?v={vid}",
            }
        )
        if len(candidates) >= max_candidates:
            break

    if not candidates:
        raise RuntimeError(f"No suitable unprocessed videos found for query: {search_query!r}")
    return candidates


def pick_candidate_url(
    config: PipelineConfig,
    url: str | None = None,
    query: str | None = None,
    run_dir: Path | None = None,
) -> dict:
    """Backward-compatible helper returning the top unprocessed candidate video."""
    return pick_candidate_urls(config, url=url, query=query, run_dir=run_dir, max_candidates=1)[0]


def _download_with_format_fallbacks(base_opts: dict, target_url: str) -> None:
    """Try progressively broader yt-dlp format selectors to avoid format-unavailable crashes."""
    format_selectors = [
        "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
        "bestvideo+bestaudio/best",
        "b",
    ]
    last_exc: Exception | None = None
    for fmt in format_selectors:
        dl_opts = {
            **base_opts,
            "format": fmt,
            "merge_output_format": "mp4",
        }
        try:
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                ydl.download([target_url])
            return
        except yt_dlp.utils.DownloadError as exc:
            last_exc = exc
            if "Requested format is not available" in str(exc):
                continue
            raise
    if last_exc is not None:
        raise last_exc


def fetch_source_video(
    run_dir: Path,
    config: PipelineConfig,
    url: str | None = None,
    query: str | None = None,
    download_video: bool = True,
    use_whisper: bool = False,
) -> SourceVideo:
    """Download a source video (trying fallbacks) and fetch subtitles or transcribe via Faster-Whisper."""
    run_dir.mkdir(parents=True, exist_ok=True)
    candidates = pick_candidate_urls(config, url=url, query=query, run_dir=run_dir, max_candidates=5)

    base_opts = {
        **_ytdlp_base_opts(run_dir),
        "outtmpl": str(run_dir / "source.%(ext)s"),
    }

    last_error: Exception | None = None
    for candidate in candidates:
        target_url = candidate["url"]
        try:
            with yt_dlp.YoutubeDL({**base_opts, "skip_download": True, "ignore_no_formats_error": True}) as ydl:
                info = ydl.extract_info(target_url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            print(f"      [warn] Skipping candidate {candidate['id']} metadata error ({exc}).")
            last_error = exc
            continue

        # Clean any stale files from previous failed candidate attempts
        for stale in run_dir.glob("source.*"):
            try:
                stale.unlink()
            except OSError:
                pass

        if download_video:
            try:
                _download_with_format_fallbacks(base_opts, target_url)
            except yt_dlp.utils.DownloadError as exc:
                print(f"      [warn] Skipping candidate {candidate['id']} ({exc}).")
                last_error = exc
                continue

        video_id = info["id"]
        video_path = run_dir / "source.mp4"
        if download_video and not video_path.exists():
            media = [p for p in run_dir.glob("source.*") if p.suffix.lower() in {".mp4", ".mkv", ".webm"}]
            video_path = media[0] if media else None

        segments: list[TranscriptSegment] = []
        if not use_whisper:
            # Fetch English subtitles best-effort (YouTube may rate-limit with HTTP 429)
            sub_opts = {
                **base_opts,
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": ["en", "en-US", "en-GB"],
                "subtitlesformat": "vtt",
                "skip_download": True,
            }
            try:
                with yt_dlp.YoutubeDL(sub_opts) as ydl:
                    ydl.download([target_url])
            except yt_dlp.utils.DownloadError as exc:
                print(f"      [warn] Subtitle download skipped ({exc}).")

            vtt_files = sorted(run_dir.glob("source*.vtt"))
            segments = parse_vtt(vtt_files[0]) if vtt_files else []

        # Local Faster-Whisper fallback when explicitly requested or when YouTube captions failed
        if (use_whisper or not segments) and download_video and video_path and video_path.exists():
            from pipeline.transcriber import transcribe_media

            segments = transcribe_media(video_path, video_id=video_id, config=config)

        return SourceVideo(
            video_id=video_id,
            title=info.get("title", "Untitled"),
            url=info.get("webpage_url", target_url),
            channel=info.get("uploader", "Unknown Creator"),
            duration=float(info.get("duration") or 0),
            video_path=video_path if download_video else None,
            segments=segments,
        )

    raise RuntimeError(f"All candidate videos failed to download. Last error: {last_error}")

