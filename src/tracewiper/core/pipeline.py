"""High-level processing pipeline used by the GUI and tests."""

from __future__ import annotations

import threading
from pathlib import Path

from .constants import detect_kind
from .image_ops import clean_image
from .models import Action, BatchSummary, MediaKind, ProcessResult
from .video_ops import clean_video, convert_video


def process_file(
    source: str | Path,
    action: Action | str,
    *,
    output_dir: str | Path | None = None,
    deep_clean: bool = True,
    force_transcode: bool = True,
    cancel_event: threading.Event | None = None,
    expected_stat: tuple[int, int] | None = None,
) -> ProcessResult:
    """Clean or convert one file, never modifying the original."""
    path = Path(source)
    action = Action(action) if not isinstance(action, Action) else action
    kind = detect_kind(path)
    if expected_stat is not None:
        try:
            current = path.lstat()
        except OSError:
            current = None
        if current is None or (current.st_dev, current.st_ino) != expected_stat:
            return ProcessResult(
                source=path,
                kind=kind,
                action=action,
                success=False,
                error="Source file changed since it was added; re-add it and try again.",
            )
    if kind is None:
        return ProcessResult(
            source=path,
            kind=None,
            action=action,
            success=False,
            error=f"Unsupported file type: {path.suffix or '(no extension)'}",
        )
    if not path.is_file():
        return ProcessResult(
            source=path,
            kind=kind,
            action=action,
            success=False,
            error="Source file does not exist.",
        )
    if cancel_event is not None and cancel_event.is_set():
        return ProcessResult(
            source=path,
            kind=kind,
            action=action,
            success=False,
            canceled=True,
            error="Cancelled.",
        )

    if action is Action.CONVERT:
        if kind is MediaKind.IMAGE:
            return ProcessResult(
                source=path,
                kind=kind,
                action=action,
                success=False,
                skipped=True,
                message="Skipped: images are not converted. Use Clean Metadata for photos.",
            )
        return convert_video(
            path,
            output_dir,
            cancel_event=cancel_event,
            force_transcode=force_transcode,
        )

    if kind is MediaKind.IMAGE:
        return clean_image(path, output_dir, cancel_event=cancel_event)
    return clean_video(path, output_dir, deep_clean=deep_clean, cancel_event=cancel_event)


def summarize_results(results: list[ProcessResult]) -> BatchSummary:
    summary = BatchSummary(total=len(results))
    for result in results:
        if result.canceled:
            summary.canceled += 1
        elif result.skipped:
            summary.skipped += 1
        elif result.success:
            summary.succeeded += 1
        else:
            summary.failed += 1
    return summary
