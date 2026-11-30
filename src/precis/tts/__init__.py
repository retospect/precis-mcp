"""Text-to-speech engines behind the :class:`precis.export.audio.Synthesizer`
seam. Local-first (Kokoro); gated by the ``[tts]`` extra + model env paths, so
non-TTS builds never import it.

Daily casts on Docker hosts detach through the daemon so the worker can
restart while the render continues. The payload identity lets a retry
adopt matching output even when the news lead-in has changed.

Operator recipes (CLI narration, the daily-cast pipeline): ``docs/runbooks/audio-ops.md``.
"""

from __future__ import annotations
