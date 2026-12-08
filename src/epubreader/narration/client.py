# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Client for the Voice Appliance gateway (default ``http://192.168.0.163:8050``).

Gateway contract used here (the same one DollyAI, InkHeart and Reelwright use):

* ``POST /tts?engine=<engine>`` with JSON ``{"text", "voice", "speed",
  "locale", "mode"}`` → ``audio/wav``, or a JSON error
  ``{"error": {"code", "message", "retryable"}}``.
* ``POST /tts/timed?engine=<engine>`` (Kokoro) → ``{"words": [{"word",
  "start", "end"}], "audio_wav_base64": ...}`` — word timings for the
  follow-along highlight. If the gateway doesn't offer it (404/405/422), the
  client remembers that and uses plain ``/tts``; the narrator then estimates
  word times from the audio length.
* ``GET /health`` and ``GET /voices?engine=`` (falling back to
  ``/v1/audio/voices?model=``).

``X-API-Key`` is sent when a key is configured. The appliance does its own
spoken-form normalisation and pronunciation dictionary (``locale`` en-AU), so
text is sent as written.

A small circuit breaker stops every sentence from waiting on a connect timeout
when the rig is asleep. Standard library only.
"""

from __future__ import annotations

import base64
import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field
from typing import Any, Optional

DEFAULT_URL = "http://192.168.0.163:8050"
DEFAULT_ENGINE = "kokoro"
DEFAULT_VOICE = "af_heart"
#: Largest audio response accepted for one utterance (bounds memory).
MAX_AUDIO_BYTES = 32 * 1024 * 1024
#: Longest text sent in one request.
MAX_TEXT_CHARS = 4000


class ApplianceError(Exception):
    """The appliance refused or failed a request."""

    def __init__(self, message: str, *, code: str = "error", retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class ApplianceUnavailable(ApplianceError):
    """The appliance can't be reached (rig off, asleep or wrong address)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="unavailable", retryable=True)


@dataclass(frozen=True)
class VoiceSettings:
    url: str = DEFAULT_URL
    api_key: str = ""
    engine: str = DEFAULT_ENGINE
    voice: str = DEFAULT_VOICE
    speed: float = 1.0
    locale: str = "en-AU"
    mode: str = "narration"
    timeout: float = 60.0
    connect_timeout: float = 3.0

    @classmethod
    def from_dict(cls, data: Any) -> "VoiceSettings":
        d = data if isinstance(data, dict) else {}
        base = cls()

        def s(key: str, default: str) -> str:
            v = d.get(key, default)
            return v.strip() if isinstance(v, str) else default

        def f(key: str, default: float, lo: float, hi: float) -> float:
            v = d.get(key, default)
            try:
                v = float(v)
            except (TypeError, ValueError):
                return default
            if v != v:
                return default
            return min(hi, max(lo, v))

        url = s("url", base.url).rstrip("/") or base.url
        if not url.lower().startswith(("http://", "https://")):
            url = "http://" + url
        return cls(
            url=url,
            api_key=s("api_key", ""),
            engine=s("engine", base.engine) or base.engine,
            voice=s("voice", base.voice) or base.voice,
            speed=f("speed", 1.0, 0.5, 2.0),
            locale=s("locale", base.locale) or base.locale,
            mode=s("mode", base.mode) or base.mode,
            timeout=f("timeout", base.timeout, 5.0, 600.0),
            connect_timeout=f("connect_timeout", base.connect_timeout, 0.5, 30.0),
        )

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "api_key": self.api_key,
            "engine": self.engine,
            "voice": self.voice,
            "speed": self.speed,
            "locale": self.locale,
            "mode": self.mode,
            "timeout": self.timeout,
            "connect_timeout": self.connect_timeout,
        }


@dataclass(frozen=True)
class Audio:
    """One synthesised clip."""

    wav: bytes
    duration: float
    sample_rate: int
    #: Word timings from the voice, when the gateway provided them.
    words: Optional[list[dict]] = None
    engine: str = ""
    elapsed: float = 0.0
    extra: dict = field(default_factory=dict)


def wav_info(data: bytes) -> tuple[float, int, int, int]:
    """(duration seconds, sample rate, channels, sample width) of WAV bytes."""
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            frames, rate = wf.getnframes(), wf.getframerate()
            return (frames / float(rate) if rate else 0.0, rate, wf.getnchannels(), wf.getsampwidth())
    except (wave.Error, EOFError) as exc:
        raise ApplianceError(f"the appliance returned audio that isn't WAV: {exc}", code="bad_audio")


class VoiceApplianceClient:
    """Thread-safe client; one instance can be shared by prefetch workers."""

    def __init__(self, settings: VoiceSettings | None = None, *, cooldown: float = 20.0) -> None:
        self._settings = settings or VoiceSettings()
        self._lock = threading.Lock()
        self._down_until = 0.0
        self._last_error = ""
        self._cooldown = cooldown
        self._timed_supported: Optional[bool] = None

    # ---- settings -------------------------------------------------------- #
    @property
    def settings(self) -> VoiceSettings:
        return self._settings

    def configure(self, settings: VoiceSettings) -> None:
        with self._lock:
            if (settings.url, settings.engine) != (self._settings.url, self._settings.engine):
                self._timed_supported = None
                self._down_until = 0.0
            self._settings = settings

    @property
    def last_error(self) -> str:
        return self._last_error

    def is_tripped(self) -> bool:
        return time.monotonic() < self._down_until

    def reset_breaker(self) -> None:
        self._down_until = 0.0

    # ---- transport ------------------------------------------------------- #
    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict | None = None,
        body: dict | None = None,
        timeout: float | None = None,
        limit: int = MAX_AUDIO_BYTES,
    ) -> tuple[int, str, bytes]:
        st = self._settings
        if self.is_tripped():
            raise ApplianceUnavailable(
                f"Voice Appliance at {st.url} was unreachable a moment ago ({self._last_error}); "
                "retrying shortly"
            )
        url = st.url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if st.api_key:
            req.add_header("X-API-Key", st.api_key)
            req.add_header("Authorization", f"Bearer {st.api_key}")
        try:
            with urllib.request.urlopen(req, timeout=timeout or st.timeout) as resp:
                payload = resp.read(limit + 1)
                if len(payload) > limit:
                    raise ApplianceError("response from the appliance is too large", code="too_large")
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, ctype, payload
        except urllib.error.HTTPError as exc:
            payload = exc.read(64 * 1024) if exc.fp else b""
            return exc.code, exc.headers.get("Content-Type", "") if exc.headers else "", payload
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            self._last_error = str(reason)
            self._down_until = time.monotonic() + self._cooldown
            raise ApplianceUnavailable(f"can't reach the Voice Appliance at {st.url}: {reason}") from exc

    @staticmethod
    def _error_from(status: int, payload: bytes) -> ApplianceError:
        code, message, retryable = f"http_{status}", f"HTTP {status}", status >= 500
        try:
            doc = json.loads(payload.decode("utf-8", errors="replace"))
            err = doc.get("error") if isinstance(doc, dict) else None
            if isinstance(err, dict):
                code = str(err.get("code") or code)
                message = str(err.get("message") or message)
                retryable = bool(err.get("retryable", retryable))
            elif isinstance(doc, dict) and doc.get("detail"):
                message = str(doc["detail"])
        except (ValueError, AttributeError):
            pass
        return ApplianceError(f"Voice Appliance: {message}", code=code, retryable=retryable)

    def _body(self, text: str, voice: str | None, speed: float | None) -> dict:
        st = self._settings
        text = " ".join((text or "").split())
        if not text:
            raise ApplianceError("nothing to say", code="empty")
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS]
        return {
            "text": text,
            "voice": voice or st.voice,
            "speed": float(speed if speed is not None else st.speed),
            "locale": st.locale,
            "mode": st.mode,
        }

    # ---- API ------------------------------------------------------------- #
    def health(self, timeout: float | None = None) -> dict:
        status, _ctype, payload = self._request(
            "GET", "/health", timeout=timeout or self._settings.connect_timeout + 2, limit=1024 * 1024
        )
        if status != 200:
            raise self._error_from(status, payload)
        try:
            doc = json.loads(payload)
        except ValueError:
            raise ApplianceError("the appliance's /health isn't JSON", code="bad_health")
        self._down_until = 0.0
        return doc if isinstance(doc, dict) else {"raw": doc}

    def engine_ready(self, health: dict | None = None) -> Optional[bool]:
        """Whether the configured engine reports ready (None when unknown)."""
        doc = health if health is not None else self.health()
        engines = doc.get("engines") if isinstance(doc, dict) else None
        if not isinstance(engines, dict):
            return None
        e = engines.get(self._settings.engine)
        if isinstance(e, dict):
            return bool(e.get("ready", e.get("ok", True)))
        return None if e is None else bool(e)

    def voices(self) -> list[str]:
        st = self._settings
        for path, query in (
            ("/voices", {"engine": st.engine}),
            ("/v1/audio/voices", {"model": st.engine}),
        ):
            status, _c, payload = self._request(
                "GET", path, query=query, timeout=st.connect_timeout + 5, limit=4 * 1024 * 1024
            )
            if status == 404:
                continue
            if status != 200:
                raise self._error_from(status, payload)
            return _parse_voices(payload)
        return []

    def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float | None = None,
        want_timings: bool = True,
    ) -> Audio:
        st = self._settings
        body = self._body(text, voice, speed)
        t0 = time.monotonic()
        if want_timings and self._timed_supported is not False:
            status, ctype, payload = self._request(
                "POST", "/tts/timed", query={"engine": st.engine}, body=body
            )
            if status == 200 and "json" in ctype.lower():
                return self._from_timed(payload, time.monotonic() - t0)
            if status in (404, 405, 422, 501) or (status == 200 and "json" not in ctype.lower()):
                # Not offered for this engine/gateway: remember, use plain /tts.
                self._timed_supported = False
            else:
                raise self._error_from(status, payload)
        status, ctype, payload = self._request("POST", "/tts", query={"engine": st.engine}, body=body)
        if status != 200:
            raise self._error_from(status, payload)
        if "json" in ctype.lower():
            raise self._error_from(status, payload)
        duration, rate, _ch, _sw = wav_info(payload)
        self._down_until = 0.0
        return Audio(
            wav=payload,
            duration=duration,
            sample_rate=rate,
            words=None,
            engine=st.engine,
            elapsed=time.monotonic() - t0,
        )

    def _from_timed(self, payload: bytes, elapsed: float) -> Audio:
        try:
            doc = json.loads(payload)
            wav = base64.b64decode(doc.get("audio_wav_base64") or doc.get("audio") or "", validate=False)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ApplianceError(f"bad /tts/timed response: {exc}", code="bad_audio")
        if not wav:
            raise ApplianceError("the appliance's /tts/timed returned no audio", code="bad_audio")
        if len(wav) > MAX_AUDIO_BYTES:
            raise ApplianceError("response from the appliance is too large", code="too_large")
        duration, rate, _ch, _sw = wav_info(wav)
        words = doc.get("words")
        self._timed_supported = True
        self._down_until = 0.0
        return Audio(
            wav=wav,
            duration=duration,
            sample_rate=rate,
            words=words if isinstance(words, list) else None,
            engine=self._settings.engine,
            elapsed=elapsed,
        )

    @property
    def timed_supported(self) -> Optional[bool]:
        return self._timed_supported


def _parse_voices(payload: bytes) -> list[str]:
    try:
        doc = json.loads(payload)
    except ValueError:
        return []
    items: Any = doc
    if isinstance(doc, dict):
        for k in ("voices", "data", "items"):
            if k in doc:
                items = doc[k]
                break
        else:
            # {"kokoro": [...]} or {"engines": {"kokoro": {"voices": [...]}}}
            for v in doc.values():
                if isinstance(v, list):
                    items = v
                    break
    out: list[str] = []
    if isinstance(items, dict):
        items = list(items.keys())
    if isinstance(items, list):
        for v in items:
            if isinstance(v, str):
                out.append(v)
            elif isinstance(v, dict):
                name = v.get("id") or v.get("name") or v.get("voice")
                if isinstance(name, str):
                    out.append(name)
    return sorted(dict.fromkeys(out))
