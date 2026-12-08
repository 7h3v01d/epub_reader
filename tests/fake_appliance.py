# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""A stand-in Voice Appliance gateway for tests (stdlib http.server).

Speaks the same contract as the real gateway: ``/health``, ``/voices``,
``/tts`` (WAV) and, optionally, ``/tts/timed`` (JSON with word timings). The
"speech" is a quiet tone whose length scales with the word count, so
durations and timings behave like the real thing.
"""

from __future__ import annotations

import base64
import io
import json
import math
import struct
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

RATE = 24000
WORD_SECONDS = 0.05


def tone_wav(seconds: float, rate: int = RATE) -> bytes:
    n = max(1, int(seconds * rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = b"".join(
            struct.pack("<h", int(1200 * math.sin(2 * math.pi * 220 * i / rate))) for i in range(n)
        )
        wf.writeframes(frames)
    return buf.getvalue()


class FakeAppliance:
    def __init__(self, *, timed: bool = True, api_key: str = "", fail_texts: tuple[str, ...] = ()) -> None:
        self.timed = timed
        self.api_key = api_key
        self.fail_texts = fail_texts
        self.requests: list[dict] = []
        self.voices = ["af_heart", "am_liam", "bf_emma"]
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: ANN002
                pass

            def _json(self, code: int, doc) -> None:  # noqa: ANN001
                body = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authed(self) -> bool:
                if outer.api_key and self.headers.get("X-API-Key") != outer.api_key:
                    self._json(401, {"error": {"code": "unauthorized", "message": "bad key", "retryable": False}})
                    return False
                return True

            def do_GET(self):  # noqa: N802
                u = urlparse(self.path)
                if not self._authed():
                    return
                if u.path == "/health":
                    self._json(200, {"status": "ok", "engines": {"kokoro": {"ready": True}, "piper": {"ready": False}}})
                elif u.path == "/voices":
                    self._json(200, {"engine": "kokoro", "voices": outer.voices})
                else:
                    self._json(404, {"detail": "not found"})

            def do_POST(self):  # noqa: N802
                u = urlparse(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                q = parse_qs(u.query)
                outer.requests.append({"path": u.path, "query": q, "body": body})
                if not self._authed():
                    return
                text = body.get("text", "")
                if any(t in text for t in outer.fail_texts):
                    self._json(422, {"error": {"code": "bad_text", "message": "can't say that", "retryable": False}})
                    return
                words = text.split()
                secs = 0.1 + WORD_SECONDS * len(words) / float(body.get("speed") or 1.0)
                wav = tone_wav(secs)
                if u.path == "/tts/timed":
                    if not outer.timed:
                        self._json(404, {"detail": "Not Found"})
                        return
                    t, timings = 0.05, []
                    for w in words:
                        timings.append({"word": w, "start": round(t, 3), "end": round(t + WORD_SECONDS, 3)})
                        t += WORD_SECONDS
                    self._json(200, {"words": timings, "audio_wav_base64": base64.b64encode(wav).decode()})
                elif u.path == "/tts":
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(wav)))
                    self.end_headers()
                    self.wfile.write(wav)
                else:
                    self._json(404, {"detail": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "FakeAppliance":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:  # noqa: ANN002
        self.server.shutdown()
        self.server.server_close()
