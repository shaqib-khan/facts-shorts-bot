"""Cached, rate-limited, quota-aware client for Groq / OpenAI-compatible LLMs."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from pipeline.config import PipelineConfig


class QuotaExhaustedError(RuntimeError):
    """Raised when local or remote Groq rate/daily quota is exhausted."""


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except (json.JSONDecodeError, OSError):
        return dict(default)


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def make_cache_key(model: str, namespace: str, payload: str) -> str:
    """Compute a deterministic SHA-256 cache key for an LLM request."""
    raw = f"{model}|{namespace}|{payload}".encode("utf-8", errors="ignore")
    return hashlib.sha256(raw).hexdigest()


def _get_cached_response(cache_file: Path, key: str, ttl_days: int) -> dict | None:
    cache = _load_json(cache_file, {"entries": {}})
    entries = cache.get("entries", {})
    entry = entries.get(key)
    if not isinstance(entry, dict):
        return None
    ts = float(entry.get("timestamp", 0.0))
    if ttl_days > 0 and (time.time() - ts) > ttl_days * 86400:
        return None
    data = entry.get("data")
    return data if isinstance(data, dict) else None


def _store_cached_response(cache_file: Path, key: str, data: dict) -> None:
    cache = _load_json(cache_file, {"entries": {}})
    entries = cache.setdefault("entries", {})
    entries[key] = {"timestamp": time.time(), "data": data}
    # Keep cache bounded to most recent 500 entries
    if len(entries) > 500:
        oldest = sorted(entries.items(), key=lambda kv: float(kv[1].get("timestamp", 0.0)))
        for k, _ in oldest[:-500]:
            entries.pop(k, None)
    _save_json(cache_file, cache)


def _get_model_quota(quota_file: Path, model: str) -> tuple[dict, dict]:
    state = _load_json(quota_file, {"models": {}, "totals": {"api_calls": 0, "cache_hits": 0, "errors_429": 0}})
    models = state.setdefault("models", {})
    today = _utc_today()
    entry = models.get(model)
    if not isinstance(entry, dict) or entry.get("day") != today:
        entry = {
            "day": today,
            "requests_today": 0,
            "recent_timestamps": [],
            "remote_remaining_rpd": None,
            "last_status": None,
        }
        models[model] = entry
    # Prune timestamps older than 60s
    now = time.time()
    entry["recent_timestamps"] = [
        float(t) for t in entry.get("recent_timestamps", []) if now - float(t) < 60.0
    ]
    return state, entry


def _record_cache_hit(quota_file: Path) -> None:
    state = _load_json(quota_file, {"models": {}, "totals": {"api_calls": 0, "cache_hits": 0, "errors_429": 0}})
    totals = state.setdefault("totals", {"api_calls": 0, "cache_hits": 0, "errors_429": 0})
    totals["cache_hits"] = int(totals.get("cache_hits", 0)) + 1
    _save_json(quota_file, state)


def _parse_int_header(headers: httpx.Headers, name: str) -> int | None:
    val = headers.get(name)
    if val is None:
        return None
    try:
        return int(float(val))
    except ValueError:
        return None


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    val = headers.get("retry-after")
    if not val:
        return None
    try:
        return max(0.0, float(val))
    except ValueError:
        return None


def _extract_json_object(content: str) -> dict | None:
    content = content.strip()
    try:
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def get_quota_summary(config: PipelineConfig) -> str:
    """Return a concise human-readable summary of Groq usage and cache hits."""
    state, entry = _get_model_quota(config.quota_file, config.llm_model)
    totals = state.get("totals", {})
    rpm_used = len(entry["recent_timestamps"])
    rpd_used = int(entry.get("requests_today", 0))
    rem = entry.get("remote_remaining_rpd")
    rem_str = f", remote_remaining={rem}" if rem is not None else ""
    return (
        f"model={config.llm_model} | day={entry['day']} | "
        f"rpm={rpm_used}/{config.llm_max_rpm} | rpd={rpd_used}/{config.llm_max_rpd}{rem_str} | "
        f"cache_hits={totals.get('cache_hits', 0)} | 429s={totals.get('errors_429', 0)}"
    )


def call_llm_json(
    prompt: str,
    config: PipelineConfig,
    cache_key: str,
    temperature: float = 0.4,
    timeout: float = 45.0,
) -> dict | None:
    """
    Execute a single cached, rate-limited, quota-checked LLM JSON request.

    Returns parsed dict on success, or None if no API key is configured or response isn't valid JSON.
    Raises QuotaExhaustedError if local or remote daily quota is exhausted.
    """
    if not config.llm_api_key:
        return None

    cached = _get_cached_response(config.llm_cache_file, cache_key, config.llm_cache_ttl_days)
    if cached is not None:
        _record_cache_hit(config.quota_file)
        print(f"      [LLM] Cache HIT ({cache_key[:10]}) — 0 API calls used.")
        return cached

    max_attempts = max(1, config.llm_max_retries + 1)
    for attempt in range(1, max_attempts + 1):
        state, entry = _get_model_quota(config.quota_file, config.llm_model)
        totals = state.setdefault("totals", {"api_calls": 0, "cache_hits": 0, "errors_429": 0})

        if int(entry["requests_today"]) >= config.llm_max_rpd:
            raise QuotaExhaustedError(
                f"Daily quota reached for {config.llm_model} ({entry['requests_today']}/{config.llm_max_rpd})."
            )
        if entry.get("remote_remaining_rpd") == 0:
            raise QuotaExhaustedError(f"Groq reported 0 remaining daily requests for {config.llm_model}.")

        # Enforce sliding-window RPM limit (e.g. 10 requests/minute)
        recent = entry["recent_timestamps"]
        if len(recent) >= config.llm_max_rpm:
            wait_sec = max(1.0, 60.5 - (time.time() - min(recent)))
            if wait_sec > 65.0:
                wait_sec = 65.0
            print(f"      [LLM] RPM limit ({len(recent)}/{config.llm_max_rpm}); sleeping {wait_sec:.1f}s...")
            time.sleep(wait_sec)
            state, entry = _get_model_quota(config.quota_file, config.llm_model)
            totals = state.setdefault("totals", {"api_calls": 0, "cache_hits": 0, "errors_429": 0})

        entry["requests_today"] = int(entry.get("requests_today", 0)) + 1
        entry["recent_timestamps"].append(time.time())
        totals["api_calls"] = int(totals.get("api_calls", 0)) + 1
        _save_json(config.quota_file, state)

        try:
            resp = httpx.post(
                f"{config.llm_base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {config.llm_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": config.llm_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": temperature,
                    "response_format": {"type": "json_object"},
                },
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            if attempt < max_attempts:
                backoff = min(15.0, 2.0 ** attempt)
                print(f"      [LLM] Network error ({exc}); retrying in {backoff:.1f}s ({attempt}/{max_attempts})...")
                time.sleep(backoff)
                continue
            print(f"      [LLM] Network error after {max_attempts} attempts: {exc}")
            return None

        # Update quota state from Groq response headers when available
        state, entry = _get_model_quota(config.quota_file, config.llm_model)
        totals = state.setdefault("totals", {"api_calls": 0, "cache_hits": 0, "errors_429": 0})
        rem_rpd = _parse_int_header(resp.headers, "x-ratelimit-remaining-requests")
        if rem_rpd is not None:
            entry["remote_remaining_rpd"] = rem_rpd
        entry["last_status"] = resp.status_code

        if resp.status_code == 429:
            totals["errors_429"] = int(totals.get("errors_429", 0)) + 1
            _save_json(config.quota_file, state)
            body_text = resp.text.lower()
            is_daily = "per day" in body_text or "rpd" in body_text or rem_rpd == 0
            if is_daily:
                raise QuotaExhaustedError(f"Groq daily limit hit (HTTP 429): {resp.text[:200]}")
            if attempt < max_attempts:
                retry_after = _parse_retry_after(resp.headers)
                wait_sec = retry_after if retry_after is not None else min(20.0, 3.0 * (2 ** (attempt - 1)))
                print(f"      [LLM] HTTP 429 rate limit; retrying in {wait_sec:.1f}s ({attempt}/{max_attempts})...")
                time.sleep(min(wait_sec, 30.0))
                continue
            raise QuotaExhaustedError(f"Groq rate limit persisted after {max_attempts} attempts (HTTP 429).")

        # Some OpenAI-compatible endpoints reject response_format; retry once without it
        if resp.status_code == 400 and "response_format" in resp.text.lower() and attempt < max_attempts:
            _save_json(config.quota_file, state)
            resp = httpx.post(
                f"{config.llm_base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {config.llm_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": config.llm_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": temperature,
                },
                timeout=timeout,
            )
            entry["last_status"] = resp.status_code

        _save_json(config.quota_file, state)

        if resp.status_code >= 500 and attempt < max_attempts:
            backoff = min(15.0, 2.0 ** attempt)
            print(f"      [LLM] Server error HTTP {resp.status_code}; retrying in {backoff:.1f}s...")
            time.sleep(backoff)
            continue

        if resp.status_code != 200:
            print(f"      [LLM] HTTP {resp.status_code}: {resp.text[:200]}")
            return None

        try:
            content = resp.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            print(f"      [LLM] Unexpected response payload: {exc}")
            return None

        parsed = _extract_json_object(content)
        if parsed is None:
            print("      [LLM] Could not parse JSON from model response.")
            return None

        _store_cached_response(config.llm_cache_file, cache_key, parsed)
        print(f"      [LLM] Ok | {get_quota_summary(config)}")
        return parsed

    return None

