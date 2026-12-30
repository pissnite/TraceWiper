"""Before/after metadata inspector dialog.

Displays structured metadata found in the source file, the cleaned output (if
any), and a field-by-field removed/remaining diff. All values are displayed as
untrusted plain text. Opening the map link is an explicit user action; the
dialog itself never performs network requests.
"""

from __future__ import annotations

import html
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.inspection import GeoPoint, MetadataComparison
from .theme import theme_tokens

MAP_BASE_URL = "https://www.openstreetmap.org/"


def _tooltip_text(text: str) -> str:
    """Escape untrusted metadata before putting it in a Qt rich-text tooltip."""
    return "<span>" + html.escape(text).replace("\n", "<br>") + "</span>"


class MetadataInspectorDialog(QDialog):
    """Modal, non-blocking dialog showing metadata before/after a clean."""

    def __init__(
        self,
        source: Path,
        *,
        output: Path | None = None,
        dark_mode: bool = False,
        verification_text: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._source = Path(source)
        self._output = Path(output) if output is not None else None
        self._dark_mode = dark_mode
        self._verification_text = verification_text
        self._comparison: MetadataComparison | None = None
        self._gps_points: list[GeoPoint] = []
        self._copy_text = ""

        self.setWindowTitle(f"Metadata Inspector — {self._source.name}")
        self.setModal(True)
        self.resize(960, 700)
        self.setMinimumSize(780, 540)
        self._build_ui()
        self._show_loading()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        title = QLabel("Metadata Inspector")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)

        self._path_label = QLabel(str(self._source))
        self._path_label.setObjectName("mutedLabel")
        self._path_label.setWordWrap(True)
        self._path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self._path_label)

        summary_frame = QFrame()
        summary_frame.setObjectName("panel")
        summary_layout = QVBoxLayout(summary_frame)
        summary_layout.setContentsMargins(10, 8, 10, 8)
        summary_layout.setSpacing(3)
        self._summary_title = QLabel("Inspecting metadata…")
        self._summary_title.setObjectName("sectionTitle")
        self._summary_title.setWordWrap(True)
        self._summary_detail = QLabel("Reading metadata headers only. Originals are not modified.")
        self._summary_detail.setObjectName("mutedLabel")
        self._summary_detail.setWordWrap(True)
        summary_layout.addWidget(self._summary_title)
        summary_layout.addWidget(self._summary_detail)
        layout.addWidget(summary_frame)

        self._gps_frame = QFrame()
        self._gps_frame.setObjectName("panel")
        gps_layout = QHBoxLayout(self._gps_frame)
        gps_layout.setContentsMargins(10, 8, 8, 8)
        gps_layout.setSpacing(8)
        self._gps_label = QLabel("")
        self._gps_label.setTextFormat(Qt.TextFormat.PlainText)
        self._gps_label.setWordWrap(True)
        gps_layout.addWidget(self._gps_label, 1)
        self._copy_gps_btn = QPushButton("Copy Coordinates")
        self._copy_gps_btn.setToolTip("Copy the source GPS coordinates to the clipboard")
        self._copy_gps_btn.clicked.connect(self._copy_gps)
        gps_layout.addWidget(self._copy_gps_btn)
        self._map_btn = QPushButton("Open in OpenStreetMap")
        self._map_btn.setToolTip(
            "Open the coordinates in your web browser. TraceWiper itself makes no network calls."
        )
        self._map_btn.clicked.connect(self._open_map)
        gps_layout.addWidget(self._map_btn)
        self._gps_frame.setVisible(False)
        layout.addWidget(self._gps_frame)

        self._tree = QTreeWidget()
        self._tree.setColumnCount(4)
        self._tree.setHeaderLabels(["Category / field", "Before", "After", "Status"])
        self._tree.setRootIsDecorated(True)
        self._tree.setAlternatingRowColors(True)
        self._tree.setUniformRowHeights(True)
        self._tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tree.setWordWrap(False)
        self._tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._tree.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        header = self._tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self._tree.setColumnWidth(0, 310)
        layout.addWidget(self._tree, 1)

        self._status_label = QLabel("")
        self._status_label.setObjectName("mutedLabel")
        self._status_label.setWordWrap(True)
        layout.addWidget(self._status_label)

        note = QLabel(
            "Metadata text is displayed as plain text and truncated to 300 characters. "
            "Inspection is read-only. The map button only opens your browser when clicked; "
            "TraceWiper makes no network calls."
        )
        note.setObjectName("mutedLabel")
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self._copy_btn = QPushButton("Copy Report")
        self._copy_btn.setToolTip("Copy the metadata report as plain text")
        self._copy_btn.clicked.connect(self._copy_report)
        buttons.addWidget(self._copy_btn)
        self._close_btn = QPushButton("Close")
        self._close_btn.setDefault(True)
        self._close_btn.clicked.connect(self.accept)
        buttons.addWidget(self._close_btn)
        layout.addLayout(buttons)

        for label in self.findChildren(QLabel):
            label.setTextFormat(Qt.TextFormat.PlainText)

    # ------------------------------------------------------------- state

    @property
    def comparison(self) -> MetadataComparison | None:
        return self._comparison

    def _set_summary(self, title: str, detail: str, state: str = "info") -> None:
        tokens = theme_tokens(self._dark_mode)
        colors = {
            "success": tokens["summary_success"],
            "warning": tokens["summary_warning"],
            "error": tokens["summary_error"],
            "info": tokens["title_text"],
        }
        self._summary_title.setText(title)
        self._summary_detail.setText(detail)
        self._summary_title.setStyleSheet(f"color: {colors.get(state, tokens['title_text'])};")

    def _show_loading(self) -> None:
        self._comparison = None
        self._copy_text = ""
        self._tree.clear()
        self._gps_frame.setVisible(False)
        self._copy_btn.setEnabled(False)
        self._status_label.setText("")
        self._set_summary(
            "Inspecting metadata…",
            "Reading metadata headers only. Originals are not modified.",
            "info",
        )

    def set_error(self, message: str) -> None:
        self._copy_text = f"TraceWiper metadata report\nSource: {self._source}\nError: {message}\n"
        self._copy_btn.setEnabled(True)
        self._set_summary("Could not inspect metadata", message, "error")
        self._tree.clear()

    def set_comparison(self, comparison: MetadataComparison) -> None:
        self._comparison = comparison
        self._copy_text = comparison.as_text()
        self._copy_btn.setEnabled(True)
        self._status_label.setText("")
        self._populate_tree(comparison)
        self._update_summary(comparison)
        self._update_gps(comparison)

    def _populate_tree(self, comparison: MetadataComparison) -> None:
        self._tree.clear()
        tokens = theme_tokens(self._dark_mode)
        status_colors = {
            "Removed": tokens["status_done"],
            "Remaining": tokens["status_failed"],
            "Changed": tokens["status_skipped"],
            "Added": tokens["status_skipped"],
            "Unchanged": tokens["status_ready"],
            "Present": tokens["status_ready"],
            "Not verified": tokens["status_skipped"],
        }
        if comparison.error and not comparison.rows:
            error_item = QTreeWidgetItem(["Could not inspect metadata", "", "", "Error"])
            error_item.setToolTip(0, _tooltip_text(comparison.error))
            error_item.setForeground(0, QBrush(QColor(tokens["status_failed"])))
            self._tree.addTopLevelItem(error_item)
            return
        if not comparison.rows:
            if comparison.before is not None and not comparison.before.error and not comparison.before.fields:
                message = "No embedded metadata fields found"
            else:
                message = "No metadata fields to compare"
            self._tree.addTopLevelItem(QTreeWidgetItem([message, "—", "—", ""]))
            return

        groups: dict[str, list] = {}
        order: list[str] = []
        for row in comparison.rows:
            if row.category not in groups:
                groups[row.category] = []
                order.append(row.category)
            groups[row.category].append(row)

        for category in order:
            rows = groups[category]
            parent_item = QTreeWidgetItem([f"{category} ({len(rows)})", "", "", ""])
            font = QFont(parent_item.font(0))
            font.setBold(True)
            parent_item.setFont(0, font)
            for row in rows:
                before = row.before if row.before is not None else "—"
                after = row.after if row.after is not None else "—"
                item = QTreeWidgetItem([row.label, before, after, row.status])
                item.setToolTip(0, _tooltip_text(f"{row.category} / {row.label}\nField key: {row.key}"))
                item.setToolTip(1, _tooltip_text(row.before if row.before is not None else "Not present in source"))
                item.setToolTip(2, _tooltip_text(row.after if row.after is not None else "Not present in cleaned output"))
                item.setToolTip(3, _tooltip_text(row.status))
                color = status_colors.get(row.status, tokens["text"])
                item.setForeground(3, QBrush(QColor(color)))
                parent_item.addChild(item)
            self._tree.addTopLevelItem(parent_item)
            parent_item.setExpanded(True)

    def _update_summary(self, comparison: MetadataComparison) -> None:
        before = comparison.before
        after = comparison.after
        verification_note = ""
        if self._verification_text and comparison.output_requested:
            verification_note = " " + self._verification_text.strip()

        if comparison.error:
            if before is not None and before.error and after is None:
                title = "Could not inspect metadata"
            elif before is not None and before.error:
                title = "Could not inspect metadata"
            else:
                title = "Could not inspect cleaned output"
            self._set_summary(title, (comparison.error or "Inspection failed.") + verification_note, "error")
            return

        if not comparison.output_requested:
            if before is not None and before.fields:
                self._set_summary(
                    f"{len(before.fields)} metadata field(s) found",
                    "This file has not been cleaned yet. Run Clean to see the after view and removed-metadata diff.",
                    "warning",
                )
            else:
                self._set_summary(
                    "No embedded metadata found",
                    "No metadata fields were detected in this file.",
                    "success",
                )
            return

        if comparison.after_count == 0:
            if comparison.before_count == 0:
                title = "No embedded metadata found"
                detail = "Source and cleaned output both contain no detectable metadata fields."
            else:
                title = f"All {comparison.removed_count} metadata field(s) removed"
                detail = "Cleaned output was inspected: no metadata fields remain. Originals were not modified."
            self._set_summary(title, detail + verification_note, "success")
            return

        state = "error" if (after is not None and after.gps) else "warning"
        detail = (
            f"Before: {comparison.before_count}  |  Removed: {comparison.removed_count}  |  "
            f"Remaining: {comparison.remaining_count}."
        )
        if comparison.added_count:
            detail += f"  |  Added: {comparison.added_count}."
        self._set_summary(
            f"{comparison.remaining_count} metadata field(s) remain in cleaned output",
            detail + verification_note,
            state,
        )

    @staticmethod
    def _gps_text(point: GeoPoint) -> str:
        text = point.coordinates()
        if point.altitude is not None:
            text += f", altitude {point.altitude:.1f} m"
        if point.source:
            text += f" [{point.source}]"
        return text

    def _update_gps(self, comparison: MetadataComparison) -> None:
        before_points = (
            comparison.before.gps
            if comparison.before is not None and not comparison.before.error
            else []
        )
        after_points = (
            comparison.after.gps
            if comparison.after is not None and not comparison.after.error
            else []
        )
        points = list(before_points) or list(after_points)
        if not points:
            self._gps_points = []
            self._gps_frame.setVisible(False)
            return
        self._gps_points = points
        lines = []
        if before_points:
            lines.append("GPS in source: " + "; ".join(self._gps_text(p) for p in before_points))
        if after_points and comparison.output_requested:
            lines.append(
                "GPS still present after cleaning: " + "; ".join(self._gps_text(p) for p in after_points)
            )
        if not lines:
            lines.append("GPS: " + "; ".join(self._gps_text(p) for p in points))
        self._gps_label.setText("\n".join(lines))
        self._gps_frame.setVisible(True)

    # ----------------------------------------------------------- actions

    def _copy_gps(self) -> None:
        if not self._gps_points:
            return
        point = self._gps_points[0]
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(point.coordinates())
        self._status_label.setText("GPS coordinates copied to clipboard.")

    def _open_map(self) -> None:
        if not self._gps_points:
            return
        point = self._gps_points[0]
        url = QUrl(
            f"{MAP_BASE_URL}?mlat={point.latitude:.6f}&mlon={point.longitude:.6f}"
            f"#map=15/{point.latitude:.6f}/{point.longitude:.6f}"
        )
        QDesktopServices.openUrl(url)

    def _copy_report(self) -> None:
        if not self._copy_text:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._copy_text)
        self._status_label.setText("Metadata report copied to clipboard.")
