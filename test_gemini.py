"""
test_gemini.py - Robust Gemini Video Understanding for YouTube Shorts

Analyses an MP4 video clip using Gemini's video understanding API to generate
YouTube Shorts metadata (title, description, hashtags, search tags) as structured JSON.

Features:
- Automatic retries on HTTP 503 (High Demand), 429 (Rate Limit), and network failures.
- Exponential backoff with random jitter, respecting Retry-After headers when provided.
- Configurable primary and fallback models (e.g. gemini-3.8-flash -> gemini-3.5-flash-lite).
- Reuses the single uploaded Gemini Files API reference during retries to avoid re-uploading.
- Cleans up uploaded video files on Gemini servers only after completion or exhaustion.
- Never prints, logs, or exposes the API key.
"""

import argparse
import json
import os
import random
import re
import socket
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import importlib
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError
from gemini_models import DEFAULT_FALLBACK_MODELS, DEFAULT_PRIMARY_MODEL


class _LazySDKModule:
    """Defer heavy google-genai imports until actual API use while supporting unittest.mock.patch.object."""
    def __init__(self, module_name: str):
        self._module_name = module_name
        self._loaded = None

    def _ensure(self):
        if self._loaded is None:
            self._loaded = importlib.import_module(self._module_name)
        return self._loaded

    def __getattr__(self, item: str):
        return getattr(self._ensure(), item)


genai = _LazySDKModule("google.genai")
errors = _LazySDKModule("google.genai.errors")
types = _LazySDKModule("google.genai.types")

# Default model preferences imported from gemini_models (zero SDK overhead)
MAX_ATTEMPTS_PER_MODEL = 3
PROMPT_VERSION = "2.0"

# Observed free-tier per-model rate limits (configurable; not permanent universal limits)
DEFAULT_MODEL_RATE_LIMITS: Dict[str, Dict[str, float]] = {
    "gemini-3.8-flash": {"rpm": 5.0, "min_spacing_sec": 13.0},
    "gemini-3.6-flash": {"rpm": 5.0, "min_spacing_sec": 13.0},
    "gemini-3.7-flash": {"rpm": 5.0, "min_spacing_sec": 13.0},
    "gemini-3.5-flash-lite": {"rpm": 15.0, "min_spacing_sec": 5.0},
    "gemini-3.1-flash-lite": {"rpm": 15.0, "min_spacing_sec": 5.0},
}
DEFAULT_FALLBACK_RATE_CONFIG: Dict[str, float] = {"rpm": 15.0, "min_spacing_sec": 5.0}

# Bounded Gemini API timeouts (google-genai HttpOptions.timeout is in milliseconds)
GEMINI_UPLOAD_TIMEOUT_MS = 90_000
GEMINI_POLL_REQUEST_TIMEOUT_MS = 15_000
GEMINI_GENERATE_TIMEOUT_MS = 45_000
GEMINI_DELETE_TIMEOUT_MS = 5_000
GEMINI_PROCESSING_MAX_WAIT_SEC = 120.0
GEMINI_OVERALL_DEADLINE_SEC = 180.0


class TaskCancelledException(Exception):
    """Raised when a Gemini operation is aborted via cooperative cancellation."""


class GeminiTimeoutException(TimeoutError):
    """Raised when a Gemini upload, processing poll, or analysis request times out."""


class YouTubeShortsMetadata(BaseModel):
    title: str = Field(
        ...,
        description="Punchy, engaging YouTube Shorts title (under 100 characters, no markdown formatting, max 1-2 tasteful emojis)",
    )
    description: str = Field(
        ...,
        description="Engaging YouTube Shorts description summarizing the clip with a call-to-action",
    )
    hashtags: List[str] = Field(
        default_factory=list,
        description="List of 5-8 relevant hashtags including #Shorts (e.g. ['#Shorts', '#Gaming'])",
    )
    search_tags: List[str] = Field(
        default_factory=list,
        description="List of 10-15 high-volume search tags / keywords for YouTube search SEO",
    )
    game: Optional[str] = Field(
        default=None,
        description="Video game name if clearly identifiable in the clip (e.g. 'Minecraft', 'Valorant', 'GTA V'). Null if uncertain or not a video game.",
    )
    creator_detected: Optional[str] = Field(
        default=None,
        description="Creator name if explicitly identified in prompt context or verified in video audio/HUD. Null if unknown.",
    )
    key_events: Optional[str] = Field(
        default=None,
        description="1-sentence description of the key highlight, reaction, or gameplay event.",
    )


def clean_title(raw_title: str, max_chars: int = 100) -> str:
    """Sanitizes generated title: removes markdown formatting, limits emojis, enforces length."""
    if not raw_title:
        return "YouTube Short"
    # Remove markdown bold/italics/strikethrough
    t = re.sub(r"[*_~`]", "", raw_title)
    # Remove surrounding quotes
    t = t.strip("\"' ")
    # Replace multiple spaces with a single space
    t = re.sub(r"\s+", " ", t).strip()
    # Restrain excessive emojis (allow max 2 emojis total in title)
    emoji_pattern = re.compile(
        r"[\U00010000-\U0010ffff\u2600-\u26ff\u2700-\u27bf]",
        flags=re.UNICODE,
    )
    emojis = emoji_pattern.findall(t)
    if len(emojis) > 2:
        kept = 0
        def emoji_sub(match):
            nonlocal kept
            if kept < 2:
                kept += 1
                return match.group(0)
            return ""
        t = emoji_pattern.sub(emoji_sub, t)
        t = re.sub(r"\s+", " ", t).strip()

    # Enforce YouTube title limit (100 chars)
    if len(t) > max_chars:
        truncated = t[: max_chars - 3].rstrip()
        t = f"{truncated}..."
    return t or "YouTube Short"


def build_gemini_shorts_prompt(
    creator: Optional[str] = None,
    game: Optional[str] = None,
    creator_source: Optional[str] = None,
    language: str = "en",
) -> str:
    """Constructs a context-aware prompt for YouTube Shorts metadata generation."""
    prompt_parts = [
        "You are an expert YouTube Shorts creator and video SEO specialist.",
        "Analyze this video clip and generate optimized metadata for a YouTube Short:",
    ]

    # Creator context
    if creator and creator.strip() and creator.strip().lower() != "unknown":
        if creator_source == "manual":
            prompt_parts.append(
                f"- CREATOR SPECIFIED BY USER: The creator/streamer in this video is '{creator.strip()}'. "
                f"Feature '{creator.strip()}' naturally in the title and description."
            )
        else:
            prompt_parts.append(
                f"- FILENAME HINT (supporting context only, NOT definitive proof): The filename suggests '{creator.strip()}'. "
                "Verify from video content, HUD, or spoken audio whether this is accurate. "
                "Leave 'creator_detected' null and avoid assigning an unrelated creator if uncertain."
            )
    else:
        prompt_parts.append(
            "- CREATOR UNKNOWN: The creator is unknown. Do NOT invent, assume, or hallucinate any creator name. "
            "Do NOT use fake streamer names in title, description, or tags. Focus on the clip's events, gameplay, and humor."
        )

    # Game context
    if game and game.strip() and game.strip().lower() != "unknown":
        prompt_parts.append(
            f"- GAME PLAYED: The video game being played is '{game.strip()}'. "
            f"Include '{game.strip()}' in relevant hashtags, tags, and description."
        )
    else:
        prompt_parts.append(
            "- GAME IDENTIFICATION: Identify the video game being played if clearly visible from the HUD, graphics, or audio. "
            "If uncertain or not a video game, leave game null. Do NOT fabricate game titles."
        )

    prompt_parts.extend([
        "- KEY HIGHLIGHTS: Identify the significant event, hilarious reaction, or clutch moment.",
        "- STYLE RULES:",
        "  1. Title: Punchy, viral, attention-grabbing, strictly under 100 characters. NO markdown formatting (**bold**, *italic*). Max 1-2 tasteful emojis.",
        "  2. Description: Engaging summary with context and a call to action.",
        "  3. Hashtags: 5-8 relevant hashtags, always starting with '#' and including #Shorts.",
        "  4. Search Tags: 10-15 high-volume search tags / keywords without commas.",
        "Return strictly a valid JSON object matching the requested schema."
    ])

    lang_norm = (language or "en").strip().lower()
    if lang_norm == "hi":
        prompt_parts.append("- LANGUAGE PREFERENCE: Write the Title and Description in natural Hindi (Devanagari script), keeping game/creator names recognizable.")
    elif lang_norm == "hinglish":
        prompt_parts.append("- LANGUAGE PREFERENCE: Write the Title and Description in natural conversational Hinglish (Hindi words in Latin script mixed with English gaming terms).")
    elif lang_norm == "auto":
        prompt_parts.append("- LANGUAGE PREFERENCE: Match the primary spoken or on-screen language of the video clip for the Title and Description.")

    return "\n".join(prompt_parts)


def extract_retry_after(err: Exception) -> Optional[float]:
    """Extracts Retry-After duration in seconds from exception headers or response details."""
    # 1. Check HTTP response headers
    if hasattr(err, "response") and err.response is not None:
        headers = getattr(err.response, "headers", None)
        if headers:
            for key, val in headers.items():
                if str(key).lower() == "retry-after":
                    try:
                        return float(val)
                    except (ValueError, TypeError):
                        pass

    # 2. Check details dictionary in APIError
    if hasattr(err, "details") and isinstance(err.details, dict):
        details_list = err.details.get("error", {}).get("details", [])
        if isinstance(details_list, list):
            for d in details_list:
                if isinstance(d, dict) and "retryDelay" in d:
                    delay_str = str(d["retryDelay"]).rstrip("s")
                    try:
                        return float(delay_str)
                    except (ValueError, TypeError):
                        pass
    return None


def is_transient_error(err: Exception) -> bool:
    """Returns True if the error is a temporary condition (503, rate-limit 429, network timeout)."""
    cat, is_sys, _ = classify_gemini_error(err)
    if is_sys or cat in ("cancelled", "invalid_media", "malformed_response"):
        return False
    if cat in ("rate_limited", "transient_network"):
        return True

    # Check status code
    code = getattr(err, "code", None)
    if code in (429, 500, 502, 503, 504):
        return True

    # Check error message keywords
    err_str = str(err).lower()
    transient_indicators = [
        "503",
        "429",
        "unavailable",
        "high demand",
        "overloaded",
        "rate limit",
        "too many requests",
        "timeout",
        "disconnected",
        "connection reset",
        "connection closed",
        "temporarily unavailable",
    ]
    if any(keyword in err_str for keyword in transient_indicators):
        return True

    # Check standard transport/network error types
    err_type = type(err).__name__
    if any(net_term in err_type for net_term in ["TransportError", "Timeout", "Connection", "RemoteProtocolError"]):
        return True

    return False


def compute_backoff_delay(
    attempt: int,
    base_delay: float = 2.0,
    max_delay: float = 30.0,
    retry_after: Optional[float] = None,
) -> float:
    """Calculates exponential backoff with random jitter, respecting Retry-After when provided."""
    jitter = random.uniform(0.5, 1.5)
    calc_delay = min(base_delay * (2 ** (attempt - 1)), max_delay) + jitter
    if retry_after is not None and retry_after > calc_delay:
        return retry_after + jitter
    return calc_delay


def classify_gemini_error(exc: Exception) -> Tuple[str, bool, str]:
    """
    Classify Gemini errors into (category, is_systemic, user_message).
    Inspects provider HTTP status/reason and Retry-After hints before deciding systemic vs temporary.
    Systemic errors (invalid credentials, permission/config, exhausted quota) halt batch preparation.
    """
    if isinstance(exc, TaskCancelledException):
        return ("cancelled", False, "Cancelled by user.")
    msg = str(exc or "").lower()
    code = getattr(exc, "code", None)
    retry_after = extract_retry_after(exc)

    if code == 401 or any(k in msg for k in ("api_key_invalid", "invalid api key", "401", "unauthenticated", "unauthorized", "revoked")):
        return ("auth_invalid", True, "Invalid or revoked Gemini API key. Check Settings.")

    # Inspect 403 / 429 nuance: 403 rateLimitExceeded or 429 RPM/Retry-After are temporary rate limits
    if ("ratelimitexceeded" in msg or "userratelimitexceeded" in msg or "rate limit" in msg or "too many requests" in msg or "per minute" in msg) and not any(
        k in msg for k in ("insufficient_quota", "quota exceeded", "quota_exceeded", "daily limit", "billing")
    ):
        return ("rate_limited", False, "Temporary Gemini rate limit reached.")

    if code == 403 or "403" in msg or any(k in msg for k in ("permission_denied", "billing", "api_key_service_blocked")):
        return ("permission_config", True, "Gemini API permission or billing configuration error.")

    if any(k in msg for k in ("insufficient_quota", "quota exceeded", "quota_exceeded", "daily limit")):
        return ("quota_exhausted", True, "Gemini API quota exhausted. Try again later.")

    if "resource_exhausted" in msg:
        if retry_after is not None and retry_after > 0:
            return ("rate_limited", False, "Temporary Gemini rate limit reached.")
        return ("quota_exhausted", True, "Gemini API quota exhausted. Try again later.")

    if code == 429 or "429" in msg:
        return ("rate_limited", False, "Temporary Gemini rate limit reached.")

    if code in (500, 502, 503, 504) or any(k in msg for k in ("503", "502", "504", "500", "timed out", "timeout", "unavailable", "connection")):
        return ("transient_network", False, "Temporary Gemini network or server error.")
    if any(k in msg for k in ("unsupported", "invalid argument", "corrupt", "400")):
        return ("invalid_media", False, "Unsupported or invalid media file.")
    if any(k in msg for k in ("json", "schema validation", "decode response")):
        return ("malformed_response", False, "Malformed Gemini metadata response.")
    return ("internal_error", False, "Unexpected preparation error.")


def get_model_rate_config(model_name: str) -> Dict[str, float]:
    """Returns configured RPM and minimum spacing (seconds) for a Gemini model."""
    cfg = dict(DEFAULT_MODEL_RATE_LIMITS.get(model_name, DEFAULT_FALLBACK_RATE_CONFIG))
    raw_override = os.environ.get("GEMINI_MODEL_RPM_OVERRIDES", "").strip()
    if raw_override:
        try:
            overrides = json.loads(raw_override)
            if isinstance(overrides, dict) and model_name in overrides and isinstance(overrides[model_name], dict):
                ov = overrides[model_name]
                if "rpm" in ov:
                    cfg["rpm"] = max(1.0, float(ov["rpm"]))
                if "min_spacing_sec" in ov:
                    cfg["min_spacing_sec"] = max(0.0, float(ov["min_spacing_sec"]))
        except Exception:
            pass
    return cfg


class ModelRateLimiter:
    """Thread-safe per-model rolling-window rate pacer and Retry-After cooldown tracker."""

    def __init__(self, window_sec: float = 60.0):
        self._lock = threading.RLock()
        self._window_sec = float(window_sec)
        self._history: Dict[str, deque] = {}
        self._cooldown_until: Dict[str, float] = {}

    def reset(self, model_name: Optional[str] = None) -> None:
        with self._lock:
            if model_name is None:
                self._history.clear()
                self._cooldown_until.clear()
            else:
                self._history.pop(model_name, None)
                self._cooldown_until.pop(model_name, None)

    def set_cooldown(self, model_name: str, delay_sec: float, now: Optional[float] = None) -> None:
        if delay_sec <= 0:
            return
        ts = time.monotonic() if now is None else float(now)
        until = ts + float(delay_sec)
        with self._lock:
            prev = self._cooldown_until.get(model_name, 0.0)
            if until > prev:
                self._cooldown_until[model_name] = until

    def compute_wait_seconds(
        self,
        model_name: str,
        now: Optional[float] = None,
        min_cooldown_sec: float = 0.0,
    ) -> Tuple[float, str]:
        ts = time.monotonic() if now is None else float(now)
        cfg = get_model_rate_config(model_name)
        rpm = max(1, int(cfg["rpm"]))
        provider_spacing = max(0.0, float(cfg["min_spacing_sec"]))
        user_cooldown = max(0.0, float(min_cooldown_sec or 0.0))
        min_spacing = max(provider_spacing, user_cooldown)

        with self._lock:
            hist = self._history.setdefault(model_name, deque())
            cutoff = ts - self._window_sec
            while hist and hist[0] <= cutoff:
                hist.popleft()

            wait = 0.0
            reason = ""

            cd_until = self._cooldown_until.get(model_name, 0.0)
            if cd_until > ts:
                wait = cd_until - ts
                reason = "retry_after"

            if hist and min_spacing > 0:
                since_last = ts - hist[-1]
                if since_last < min_spacing:
                    sp_wait = min_spacing - since_last
                    if sp_wait > wait:
                        wait = sp_wait
                        reason = "user_cooldown" if user_cooldown > provider_spacing else "spacing"

            if len(hist) >= rpm:
                win_wait = (hist[0] + self._window_sec) - ts
                if win_wait > wait:
                    wait = win_wait
                    reason = "rpm_window"

            return max(0.0, wait), reason

    def record_request(self, model_name: str, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            hist = self._history.setdefault(model_name, deque())
            cutoff = ts - self._window_sec
            while hist and hist[0] <= cutoff:
                hist.popleft()
            hist.append(ts)

    def acquire(
        self,
        model_name: str,
        cancel_checker: Optional[Callable[[], bool]] = None,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
        on_wait: Optional[Callable[[str, float, str], None]] = None,
        now_fn: Callable[[], float] = time.monotonic,
        min_cooldown_sec: float = 0.0,
    ) -> float:
        """Waits cancellably until the model is eligible for the next request, then records it."""
        total_waited = 0.0
        while True:
            _check_abort(cancel_checker, cancel_event, deadline, context=f"Gemini rate pacing ({model_name})")
            with self._lock:
                now = now_fn()
                wait, reason = self.compute_wait_seconds(model_name, now=now, min_cooldown_sec=min_cooldown_sec)
                if wait <= 0.0:
                    self.record_request(model_name, now=now)
                    return total_waited
            if deadline is not None and (now + wait) >= deadline:
                raise GeminiTimeoutException(
                    f"Gemini rate-limit wait ({wait:.1f}s) for '{model_name}' exceeds operation deadline."
                )
            if on_wait is not None:
                try:
                    on_wait(model_name, wait, reason)
                except Exception:
                    pass
            step = min(wait, 1.0)
            _interruptible_sleep(
                step,
                cancel_checker=cancel_checker,
                cancel_event=cancel_event,
                deadline=deadline,
                context=f"Gemini rate pacing ({model_name})",
            )
            total_waited += step


DEFAULT_RATE_LIMITER = ModelRateLimiter()


def clean_json_string(raw: str) -> str:
    """Strips markdown code fences and whitespace from a JSON response string."""
    cleaned = raw.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
    if match:
        cleaned = match.group(1).strip()
    return cleaned


def parse_and_validate_json(raw_text: str) -> Dict[str, Any]:
    """Parses raw text into validated YouTubeShortsMetadata dictionary."""
    cleaned = clean_json_string(raw_text)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as err:
        raise ValueError(
            f"Failed to decode response as JSON: {err}\nRaw text received:\n{cleaned[:300]}"
        ) from err

    try:
        validated = YouTubeShortsMetadata.model_validate(data)
        return validated.model_dump()
    except ValidationError as err:
        raise ValueError(
            f"Response JSON failed schema validation: {err}"
        ) from err


def _is_cancelled(
    cancel_checker: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> bool:
    """Returns True if cooperative cancellation has been requested."""
    if cancel_event is not None and cancel_event.is_set():
        return True
    if cancel_checker is not None:
        try:
            return bool(cancel_checker())
        except Exception:
            return False
    return False


def _check_abort(
    cancel_checker: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[threading.Event] = None,
    deadline: Optional[float] = None,
    context: str = "Gemini operation",
) -> None:
    """Checks cancellation and overall deadline, raising immediately if either is triggered."""
    if _is_cancelled(cancel_checker, cancel_event):
        raise TaskCancelledException(f"{context} cancelled by user.")
    if deadline is not None and time.monotonic() >= deadline:
        raise GeminiTimeoutException(f"{context} timed out: overall deadline exceeded.")


def _interruptible_sleep(
    duration: float,
    cancel_checker: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[threading.Event] = None,
    deadline: Optional[float] = None,
    slice_seconds: float = 0.2,
    context: str = "Gemini operation",
) -> None:
    """Sleeps up to duration seconds while waking promptly on cancellation or deadline."""
    if duration <= 0:
        _check_abort(cancel_checker, cancel_event, deadline, context=context)
        return

    end_time = time.monotonic() + duration
    if deadline is not None and deadline < end_time:
        end_time = deadline

    while True:
        _check_abort(cancel_checker, cancel_event, deadline, context=context)
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            break
        step = min(slice_seconds, remaining)
        if cancel_event is not None:
            if cancel_event.wait(timeout=step):
                raise TaskCancelledException(f"{context} cancelled by user.")
        else:
            time.sleep(step)
    _check_abort(cancel_checker, cancel_event, deadline, context=context)


def _safe_close_client(client: Any) -> None:
    """Safely closes a genai.Client instance to abort underlying sockets without raising."""
    if client is None:
        return
    try:
        # Proactively shutdown active pool sockets (SHUT_RDWR) so blocking recv() wakes immediately on Windows
        api_client = getattr(client, "_api_client", None)
        httpx_client = getattr(api_client, "_httpx_client", None)
        transport = getattr(httpx_client, "_transport", None)
        pool = getattr(transport, "_pool", None)
        conns = list(getattr(pool, "_connections", []) or [])
        for conn in conns:
            for target in (conn, getattr(conn, "_connection", None)):
                if target is None:
                    continue
                try:
                    stream = getattr(target, "_network_stream", None)
                    sock = getattr(stream, "_sock", None)
                    if sock is not None:
                        if hasattr(sock, "shutdown"):
                            sock.shutdown(socket.SHUT_RDWR)
                        sock.close()
                except Exception:
                    pass
    except Exception:
        pass
    try:
        if hasattr(client, "close") and callable(client.close):
            client.close()
    except Exception:
        pass


def _bounded_cleanup_file(
    client: Any,
    file_name: str,
    api_key: Optional[str] = None,
    timeout_ms: int = GEMINI_DELETE_TIMEOUT_MS,
    client_closed: bool = False,
) -> None:
    """Deletes temporary Gemini server file with strict bounded timeout; never raises."""
    if not file_name:
        return
    temp_client = None
    try:
        target_client = client
        if client_closed and api_key:
            temp_client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
            target_client = temp_client

        if target_client is not None:
            try:
                target_client.files.delete(
                    name=file_name,
                    config=types.DeleteFileConfig(
                        http_options=types.HttpOptions(timeout=timeout_ms)
                    ),
                )
            except TypeError:
                # Fallback if mocked client.files.delete does not accept config kwarg
                target_client.files.delete(name=file_name)
        print("[Cleanup] Gemini server cleanup complete.")
    except Exception as cleanup_err:
        print(f"[Cleanup] Note: Could not delete server file ({cleanup_err})")
    finally:
        if temp_client is not None:
            _safe_close_client(temp_client)


def upload_and_process_video(
    client: genai.Client,
    video_path: Path,
    cancel_checker: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[threading.Event] = None,
    deadline: Optional[float] = None,
    poll_interval: float = 4.0,
    max_wait: float = GEMINI_PROCESSING_MAX_WAIT_SEC,
    upload_timeout_ms: int = GEMINI_UPLOAD_TIMEOUT_MS,
    poll_timeout_ms: int = GEMINI_POLL_REQUEST_TIMEOUT_MS,
    on_file_uploaded: Optional[Callable[[types.File], None]] = None,
) -> types.File:
    """Uploads video to Gemini Files API once and polls status until active with cancellation and timeout support."""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file not found at: {video_path}")

    _check_abort(cancel_checker, cancel_event, deadline, context="Video upload")

    print(f"\n[Upload] Uploading '{video_path.name}' to Gemini Files API...")
    effective_upload_ms = upload_timeout_ms
    if deadline is not None:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise GeminiTimeoutException("Gemini video upload timed out: overall deadline exceeded.")
        effective_upload_ms = min(upload_timeout_ms, max(1000, remaining_ms))

    try:
        try:
            file_ref = client.files.upload(
                file=str(video_path),
                config=types.UploadFileConfig(
                    http_options=types.HttpOptions(timeout=effective_upload_ms)
                ),
            )
        except TypeError:
            file_ref = client.files.upload(file=str(video_path))
    except Exception as upload_err:
        if _is_cancelled(cancel_checker, cancel_event):
            raise TaskCancelledException("Video upload cancelled by user.") from upload_err
        if "timeout" in str(upload_err).lower() or isinstance(upload_err, TimeoutError):
            raise GeminiTimeoutException(f"Gemini video upload timed out: {upload_err}") from upload_err
        raise

    if on_file_uploaded is not None:
        on_file_uploaded(file_ref)

    print(f"[Upload] Upload complete. Server file name: {file_ref.name}")
    print("[Upload] Waiting for video processing on Gemini servers...")
    start = time.monotonic()

    try:
        while True:
            _check_abort(cancel_checker, cancel_event, deadline, context="Video processing poll")

            state = file_ref.state
            state_str = (state.name if hasattr(state, "name") else str(state)).upper()

            if state_str == "ACTIVE":
                print("[Upload] Video processing status: ACTIVE (Ready for analysis)")
                return file_ref
            elif state_str == "FAILED":
                err_details = getattr(file_ref, "error", "Processing failed")
                raise RuntimeError(f"Gemini server failed to process video: {err_details}")
            else:
                elapsed = time.monotonic() - start
                if elapsed > max_wait:
                    raise GeminiTimeoutException(f"Video processing timed out after {int(max_wait)} seconds.")
                print(f"         Status: {state_str}... ({int(elapsed)}s elapsed)")

                _interruptible_sleep(
                    poll_interval,
                    cancel_checker=cancel_checker,
                    cancel_event=cancel_event,
                    deadline=deadline,
                    context="Video processing poll",
                )

                effective_poll_ms = poll_timeout_ms
                if deadline is not None:
                    rem_ms = int((deadline - time.monotonic()) * 1000)
                    if rem_ms <= 0:
                        raise GeminiTimeoutException("Video processing poll timed out: overall deadline exceeded.")
                    effective_poll_ms = min(poll_timeout_ms, max(1000, rem_ms))

                try:
                    try:
                        file_ref = client.files.get(
                            name=file_ref.name,
                            config=types.GetFileConfig(
                                http_options=types.HttpOptions(timeout=effective_poll_ms)
                            ),
                        )
                    except TypeError:
                        file_ref = client.files.get(name=file_ref.name)
                except Exception as poll_err:
                    if _is_cancelled(cancel_checker, cancel_event):
                        raise TaskCancelledException("Video processing cancelled by user.") from poll_err
                    if "timeout" in str(poll_err).lower() or isinstance(poll_err, TimeoutError):
                        raise GeminiTimeoutException(f"Gemini file status check timed out: {poll_err}") from poll_err
                    raise
    except Exception:
        if on_file_uploaded is None and file_ref and hasattr(file_ref, "name") and file_ref.name:
            _bounded_cleanup_file(client, file_ref.name)
        raise


def call_gemini_analysis(
    client: genai.Client,
    model_name: str,
    file_ref: types.File,
    prompt: str,
    timeout_ms: int = GEMINI_GENERATE_TIMEOUT_MS,
) -> Dict[str, Any]:
    """Calls Gemini API with structured output schema and bounded request timeout."""
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=YouTubeShortsMetadata,
        http_options=types.HttpOptions(timeout=timeout_ms),
    )

    response = client.models.generate_content(
        model=model_name,
        contents=[file_ref, prompt],
        config=config,
    )

    raw_text = response.text
    if not raw_text:
        raise ValueError("Received empty response text from Gemini API.")

    return parse_and_validate_json(raw_text)


def analyze_video_with_fallbacks(
    video_path: Path,
    api_key: str,
    models_to_try: List[str],
    max_retries_per_model: int = MAX_ATTEMPTS_PER_MODEL,
    creator: Optional[str] = None,
    creator_source: Optional[str] = None,
    game: Optional[str] = None,
    cancel_checker: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[threading.Event] = None,
    register_abort_hook: Optional[Callable[[Optional[Callable[[], None]]], None]] = None,
    overall_timeout_seconds: float = GEMINI_OVERALL_DEADLINE_SEC,
    request_timeout_ms: int = GEMINI_GENERATE_TIMEOUT_MS,
    upload_timeout_ms: int = GEMINI_UPLOAD_TIMEOUT_MS,
    poll_timeout_ms: int = GEMINI_POLL_REQUEST_TIMEOUT_MS,
    delete_timeout_ms: int = GEMINI_DELETE_TIMEOUT_MS,
    rate_limiter: Optional[Any] = None,
    on_rate_limit_wait: Optional[Callable[[str, float, str], None]] = None,
    language: str = "en",
    min_cooldown_sec: float = 0.0,
    usage_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Uploads the MP4 once, reuses the reference across retries and model fallbacks,
    enforces strict cancellation and overall timeout bounds, and cleans up the
    uploaded file upon completion, cancellation, or exhaustion.
    Uses context-aware prompting for creator and game when supplied.
    """
    deadline = (time.monotonic() + overall_timeout_seconds) if overall_timeout_seconds and overall_timeout_seconds > 0 else None
    _check_abort(cancel_checker, cancel_event, deadline, context="Gemini analysis")

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=request_timeout_ms),
    )
    file_ref: Optional[types.File] = None
    abort_state = {"closed": False}

    def _on_file_uploaded(uploaded_ref: types.File) -> None:
        nonlocal file_ref
        file_ref = uploaded_ref

    def _abort_client() -> None:
        if not abort_state["closed"]:
            abort_state["closed"] = True
            _safe_close_client(client)

    if register_abort_hook is not None:
        register_abort_hook(_abort_client)

    prompt = build_gemini_shorts_prompt(
        creator=creator,
        game=game,
        creator_source=creator_source,
        language=language,
    )

    def _emit_usage(ev: Dict[str, Any]) -> None:
        if usage_callback is not None:
            try:
                usage_callback(ev)
            except Exception:
                pass

    try:
        # Step 1: Upload the video ONCE with cancellation & bounded timeouts
        try:
            file_ref = upload_and_process_video(
                client,
                video_path,
                cancel_checker=cancel_checker,
                cancel_event=cancel_event,
                deadline=deadline,
                upload_timeout_ms=upload_timeout_ms,
                poll_timeout_ms=poll_timeout_ms,
                on_file_uploaded=_on_file_uploaded,
            )
        except TaskCancelledException:
            raise
        except Exception as upload_err:
            try:
                u_cat, _, _ = classify_gemini_error(upload_err)
            except Exception:
                u_cat = "error"
            _emit_usage({"provider": "gemini", "operation": "files.upload", "model": None, "status": u_cat, "is_retry": False, "is_fallback": False})
            raise
        _emit_usage({"provider": "gemini", "operation": "files.upload", "model": None, "status": "ok", "is_retry": False, "is_fallback": False})

        # Step 2: Try models in priority order with per-model rate pacing & cancellation-aware backoff
        errors_collected: List[str] = []
        active_limiter = None if rate_limiter is False else (rate_limiter or DEFAULT_RATE_LIMITER)

        for model_idx, model_name in enumerate(models_to_try, start=1):
            _check_abort(cancel_checker, cancel_event, deadline, context="Gemini analysis")

            is_fallback = model_idx > 1
            role_label = f"Fallback Model #{model_idx - 1}" if is_fallback else "Primary Model"
            print(f"\n[{role_label}] Attempting analysis using '{model_name}'...")

            for attempt in range(1, max_retries_per_model + 1):
                _check_abort(cancel_checker, cancel_event, deadline, context="Gemini analysis")

                if active_limiter is not None and attempt == 1:
                    active_limiter.acquire(
                        model_name,
                        cancel_checker=cancel_checker,
                        cancel_event=cancel_event,
                        deadline=deadline,
                        on_wait=on_rate_limit_wait,
                        min_cooldown_sec=min_cooldown_sec,
                    )

                effective_req_ms = request_timeout_ms
                if deadline is not None:
                    rem_ms = int((deadline - time.monotonic()) * 1000)
                    if rem_ms <= 0:
                        raise GeminiTimeoutException("Gemini analysis timed out: overall deadline exceeded.")
                    effective_req_ms = min(request_timeout_ms, max(1000, rem_ms))

                try:
                    print(f"  -> Attempt {attempt}/{max_retries_per_model} on '{model_name}'...")
                    result = call_gemini_analysis(
                        client,
                        model_name,
                        file_ref,
                        prompt,
                        timeout_ms=effective_req_ms,
                    )
                    _emit_usage({
                        "provider": "gemini",
                        "operation": "generate_content",
                        "model": model_name,
                        "status": "ok",
                        "is_retry": attempt > 1,
                        "is_fallback": is_fallback,
                    })
                    # Check cancellation/abort immediately before returning response
                    _check_abort(cancel_checker, cancel_event, deadline=None, context="Gemini analysis")

                    # Sanitize title without fabricating one if empty
                    raw_t = result.get("title")
                    result["title"] = clean_title(raw_t) if isinstance(raw_t, str) and raw_t.strip() else ""
                    if creator and not result.get("creator_detected"):
                        result["creator_detected"] = creator
                    if game and not result.get("game"):
                        result["game"] = game
                    print(f"  [SUCCESS] Successfully generated metadata with '{model_name}'!")
                    return result

                except TaskCancelledException:
                    raise

                except Exception as err:
                    if abort_state["closed"] or _is_cancelled(cancel_checker, cancel_event):
                        raise TaskCancelledException("Gemini analysis cancelled by user.") from err

                    is_timeout_err = isinstance(err, TimeoutError) or "timeout" in str(err).lower() or "timed out" in str(err).lower()
                    if deadline is not None and time.monotonic() >= deadline:
                        raise GeminiTimeoutException(
                            "Gemini analysis timed out: overall operation deadline exceeded."
                        ) from err

                    err_cat, is_sys_err, _ = classify_gemini_error(err)
                    _emit_usage({
                        "provider": "gemini",
                        "operation": "generate_content",
                        "model": model_name,
                        "status": err_cat,
                        "is_retry": attempt > 1,
                        "is_fallback": is_fallback,
                    })
                    err_msg = str(err).split("\n")[0][:120]
                    if is_sys_err:
                        print(f"     [Systemic Error] ({err_cat}) {err_msg}")
                        raise err

                    transient = is_transient_error(err)
                    retry_after = extract_retry_after(err)

                    if transient and attempt < max_retries_per_model:
                        delay = compute_backoff_delay(attempt, base_delay=2.5, retry_after=retry_after)
                        if deadline is not None:
                            rem = deadline - time.monotonic()
                            if rem <= 1.0:
                                errors_collected.append(f"{model_name}: Timed out waiting for overall deadline ({err_msg})")
                                break
                            delay = min(delay, max(0.2, rem - 0.5))

                        if active_limiter is not None and retry_after and retry_after > 0:
                            active_limiter.set_cooldown(model_name, retry_after)

                        reason = "Request Timeout" if is_timeout_err else ("High Demand (503)" if "503" in err_msg or "UNAVAILABLE" in err_msg else "Rate Limit / Transient Error")
                        print(f"     [Warning] {reason}: {err_msg}")
                        if retry_after:
                            print(f"     (Server suggested Retry-After: {retry_after:.1f}s)")
                        print(f"     Backing off for {delay:.1f}s before attempt {attempt + 1}...")
                        if on_rate_limit_wait is not None and err_cat == "rate_limited" and delay > 0:
                            try:
                                on_rate_limit_wait(model_name, delay, "retry_after" if retry_after else "backoff")
                            except Exception:
                                pass
                        _interruptible_sleep(
                            delay,
                            cancel_checker=cancel_checker,
                            cancel_event=cancel_event,
                            deadline=deadline,
                            context="Gemini retry backoff",
                        )
                    else:
                        print(f"     [Failed] Attempt {attempt} failed: {err_msg}")
                        if not transient:
                            errors_collected.append(f"{model_name}: Non-transient error: {err_msg}")
                            break
                        if attempt == max_retries_per_model:
                            errors_collected.append(f"{model_name}: All {max_retries_per_model} attempts failed: {err_msg}")

            # Check abort before switching to next fallback model
            _check_abort(cancel_checker, cancel_event, deadline, context="Gemini model fallback")
            if model_idx < len(models_to_try):
                next_model = models_to_try[model_idx]
                print(f"  [Notice] Model '{model_name}' exhausted. Switching to fallback '{next_model}'...")

        # If all models exhausted
        error_summary = "\n".join(f"  - {e}" for e in errors_collected)
        if any("timeout" in e.lower() or "timed out" in e.lower() for e in errors_collected):
            raise GeminiTimeoutException(
                f"Gemini requests timed out across models. Please try again later.\nSummary:\n{error_summary}"
            )
        raise RuntimeError(
            f"All models and retries exhausted. Failed to analyze video.\nSummary of errors:\n{error_summary}"
        )

    finally:
        if register_abort_hook is not None:
            try:
                register_abort_hook(None)
            except Exception:
                pass

        # Step 3: Delete temporary uploaded file with strict bounded timeout
        if file_ref and hasattr(file_ref, "name") and file_ref.name:
            if abort_state.get("aborted"):
                # Avoid blocking cancellation on remote delete; run bounded cleanup asynchronously.
                threading.Thread(
                    target=_bounded_cleanup_file,
                    kwargs={
                        "client": None,
                        "file_name": file_ref.name,
                        "api_key": api_key,
                        "timeout_ms": delete_timeout_ms,
                        "client_closed": True,
                    },
                    daemon=True,
                    name="gemini-cancel-cleanup",
                ).start()
            else:
                print("\n[Cleanup] Deleting temporary uploaded file from Gemini server...")
                _bounded_cleanup_file(
                    client=client,
                    file_name=file_ref.name,
                    api_key=api_key,
                    timeout_ms=delete_timeout_ms,
                    client_closed=abort_state["closed"],
                )

        _safe_close_client(client)


def main() -> int:
    env_path = Path(__file__).resolve().parent / ".env"
    load_dotenv(dotenv_path=env_path)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("\n[ERROR] GEMINI_API_KEY is not set or is empty.")
        print(f"Please open '{env_path}' and set your key:\n")
        print("    GEMINI_API_KEY=your_actual_api_key_here\n")
        return 1

    parser = argparse.ArgumentParser(
        description="Robust Gemini video understanding for YouTube Shorts with retry & fallback support."
    )
    parser.add_argument(
        "--video",
        "-v",
        type=str,
        default=r"D:\YouTube\clip_01.mp4",
        help="Path to the MP4 video clip to analyze (default: D:\\YouTube\\clip_01.mp4)",
    )
    parser.add_argument(
        "--model",
        "-m",
        type=str,
        default=os.environ.get("GEMINI_MODEL", DEFAULT_PRIMARY_MODEL),
        help=f"Primary Gemini model to use (default: {DEFAULT_PRIMARY_MODEL} or GEMINI_MODEL env)",
    )
    parser.add_argument(
        "--fallback-models",
        type=str,
        default=os.environ.get("GEMINI_FALLBACK_MODELS", ",".join(DEFAULT_FALLBACK_MODELS)),
        help="Comma-separated fallback models in priority order",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=MAX_ATTEMPTS_PER_MODEL,
        help=f"Maximum retry attempts per model before falling back (default: {MAX_ATTEMPTS_PER_MODEL})",
    )
    args = parser.parse_args()

    video_path = Path(args.video).resolve()

    if not video_path.exists():
        print(f"\n[ERROR] Video file does not exist: {video_path}")
        return 1
    if not video_path.is_file():
        print(f"\n[ERROR] Target path is not a file: {video_path}")
        return 1

    # Build model chain (primary model followed by fallbacks, without duplicates)
    primary_model = args.model.strip()
    raw_fallbacks = [m.strip() for m in args.fallback_models.split(",") if m.strip()]
    model_chain: List[str] = [primary_model]
    for fb in raw_fallbacks:
        if fb not in model_chain:
            model_chain.append(fb)

    file_size_mb = video_path.stat().st_size / (1024 * 1024)
    print("=" * 65)
    print("  DexPort - Gemini Video Analysis Test")
    print("=" * 65)
    print(f"  Target video:    {video_path} ({file_size_mb:.2f} MB)")
    print(f"  Primary model:   {primary_model}")
    print(f"  Fallback models: {', '.join(model_chain[1:]) if len(model_chain) > 1 else 'None'}")
    print(f"  Max attempts:    {args.max_retries} per model (with exponential backoff + jitter)")
    print("=" * 65)

    try:
        metadata = analyze_video_with_fallbacks(
            video_path=video_path,
            api_key=api_key,
            models_to_try=model_chain,
            max_retries_per_model=args.max_retries,
        )

        print("\n" + "=" * 65)
        print("  ANALYSIS RESULTS (YouTube Shorts Metadata JSON)")
        print("=" * 65)
        print(json.dumps(metadata, indent=2, ensure_ascii=False))
        print("=" * 65)
        print("SUCCESS: Video analysis completed successfully.")
        return 0

    except Exception as err:
        print(f"\n[FINAL ERROR] {err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
