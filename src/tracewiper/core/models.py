"""Shared data models for TraceWiper's processing core."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class MediaKind(str, Enum):
    IMAGE = "image"
    VIDEO = "video"


class Action(str, Enum):
    CLEAN = "clean"
    CONVERT = "convert"


@dataclass
class VerificationReport:
    """Result of an independent post-processing metadata audit."""

    verified: bool = False
    issues: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)
    stream_check: str = "not_checked"  # sei_free | sei_present | not_applicable | not_checked | error

    def as_text(self) -> str:
        if self.verified:
            base = "Verified clean: no identifying metadata found in the audited structures."
            if self.stream_check == "sei_free":
                base += " Stream-level SEI metadata is absent."
            return base
        if self.issues:
            return "Verification failed: " + "; ".join(self.issues)
        return "Verification failed."


@dataclass
class ProcessResult:
    source: Path
    kind: MediaKind | None
    action: Action
    success: bool
    output: Path | None = None
    method: str = ""
    message: str = ""
    removed: list[str] = field(default_factory=list)
    verification: VerificationReport | None = None
    error: str | None = None
    canceled: bool = False
    skipped: bool = False
    fallback_reason: str | None = None

    @property
    def method_label(self) -> str:
        labels = {
            "lossless": "Lossless clean",
            "lossless-rotate": "Lossless clean + rotate",
            "reencoded": "Re-encoded clean",
            "raw-reencoded": "RAW decoded to clean JPEG",
            "deep": "Deep clean (re-encoded)",
            "deep-fallback": "Deep clean (fallback)",
            "remux": "Smart remux",
            "remux-audio": "Video copied + AAC audio",
            "transcode": "Transcoded H.264/AAC",
            "transcode-fallback": "Transcoded H.264/AAC (fallback)",
        }
        return labels.get(self.method, self.method or "—")


@dataclass
class BatchSummary:
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    canceled: int = 0

    @property
    def all_ok(self) -> bool:
        return self.failed == 0 and self.canceled == 0
