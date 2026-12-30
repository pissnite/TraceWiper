"""Background worker thread for batch processing."""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from ..core import Action, MetadataComparison, ProcessResult, detect_kind, process_file
from ..core.inspection import compare_metadata


class ProcessWorker(QThread):
    """Runs process_file sequentially off the UI thread, with cancellation."""

    itemStarted = Signal(int)
    itemFinished = Signal(int, object)
    progressChanged = Signal(int, int)
    batchFinished = Signal(list)

    def __init__(
        self,
        jobs: list[tuple[int, Path]],
        action: Action,
        output_dir: Path | None,
        deep_clean: bool,
        force_transcode: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._jobs = jobs
        self._action = action
        self._output_dir = output_dir
        self._deep_clean = deep_clean
        self._force_transcode = force_transcode
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:  # noqa: D401 - QThread entry point
        results: list[ProcessResult] = []
        for position, job in enumerate(self._jobs):
            row, path = job[0], job[1]
            expected = job[2] if len(job) > 2 else None
            if self.cancel_event.is_set():
                for rest_job in self._jobs[position:]:
                    rest_row, rest_path = rest_job[0], rest_job[1]
                    canceled = ProcessResult(
                        source=rest_path,
                        kind=detect_kind(rest_path),
                        action=self._action,
                        success=False,
                        canceled=True,
                        error="Cancelled.",
                    )
                    results.append(canceled)
                    self.itemFinished.emit(rest_row, canceled)
                break
            self.itemStarted.emit(row)
            try:
                result = process_file(
                    path,
                    self._action,
                    output_dir=self._output_dir,
                    deep_clean=self._deep_clean,
                    force_transcode=self._force_transcode,
                    cancel_event=self.cancel_event,
                    expected_stat=expected,
                )
            except Exception as exc:  # keep the worker alive and report the failure
                result = ProcessResult(
                    source=path,
                    kind=detect_kind(path),
                    action=self._action,
                    success=False,
                    error=f"Unexpected error: {exc}",
                )
            results.append(result)
            self.itemFinished.emit(row, result)
            self.progressChanged.emit(position + 1, len(self._jobs))
        self.batchFinished.emit(results)


class InspectWorker(QThread):
    """Runs the read-only metadata inspector off the UI thread."""

    comparisonReady = Signal(object)

    def __init__(self, source: Path, output: Path | None, parent=None) -> None:
        super().__init__(parent)
        self._source = source
        self._output = output
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:  # noqa: D401 - QThread entry point
        try:
            comparison = compare_metadata(
                self._source,
                self._output,
                cancel_event=self.cancel_event,
            )
        except Exception as exc:
            comparison = MetadataComparison(
                source=self._source,
                output=self._output,
                before=None,
                after=None,
                rows=[],
                error=f"Could not inspect metadata: {exc}",
                output_requested=self._output is not None,
            )
        self.comparisonReady.emit(comparison)
