from __future__ import annotations

import subprocess
from typing import Any, Dict

from .database import StateStore


class LocalSpeechOutput:
    """Local-only TTS for reviewed MailOps briefs.

    Commander-1 remains the dictation-cleanup stage. Spoken output is a separate
    local TTS step and never receives CRM credentials or executes an action.
    """

    def __init__(self, state: StateStore, company_id: str = "gestion-velora", executable: str = "/usr/bin/say") -> None:
        self.state = state
        self.company_id = company_id
        self.executable = executable

    def speak(self, text: str, voice: str = "") -> Dict[str, Any]:
        clean = text.strip()
        if not clean:
            raise ValueError("Speech text is required")
        if len(clean) > 4000:
            raise ValueError("Speech text is limited to 4000 characters")
        arguments = [self.executable]
        if voice:
            arguments.extend(["-v", voice])
        # Read from stdin so client context is not exposed in the process list.
        arguments.extend(["-f", "-"])
        process = subprocess.run(arguments, input=clean, text=True, capture_output=True, check=False)
        if process.returncode:
            raise RuntimeError("Local speech playback failed: {}".format(process.stderr.strip() or process.returncode))
        self.state.record_audit(
            "speech.local.play", "company", self.company_id, {},
            {"characters": len(clean), "voice": voice or "system-default"},
            actor="voice-commander", company_id=self.company_id,
        )
        return {"spoken": True, "characters": len(clean), "voice": voice or "system-default", "local_only": True}
