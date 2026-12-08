# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Read-aloud through the Voice Appliance — engine side, no toolkit.

* :mod:`.text`     — plan a section into sentences with literal locators.
* :mod:`.client`   — talk to the Voice Appliance gateway (Kokoro by default).
* :mod:`.narrator` — read-aloud state, prefetch and auto-advance.
* :mod:`.export`   — render sections to WAV / MP3 / M4B audiobook files.

Frontends only play audio and draw the highlight.
"""

from __future__ import annotations

from .client import (
    ApplianceError,
    ApplianceUnavailable,
    Audio,
    VoiceApplianceClient,
    VoiceSettings,
)
from .narrator import Clip, NarrationOptions, Narrator
from .text import Utterance, plan_section, plan_text, word_marks

__all__ = [
    "ApplianceError",
    "ApplianceUnavailable",
    "Audio",
    "Clip",
    "NarrationOptions",
    "Narrator",
    "Utterance",
    "VoiceApplianceClient",
    "VoiceSettings",
    "plan_section",
    "plan_text",
    "word_marks",
]
