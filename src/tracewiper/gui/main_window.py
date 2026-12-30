"""TraceWiper main window: a simple drag-and-drop GUI for cleaning and converting media."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .. import APP_NAME, __version__
from ..core import (
    Action,
    MediaKind,
    ProcessResult,
    detect_kind,
    friendly_size,
    media_file_filter,
)
from ..core.metadata_policy import metadata_policy_text
from .inspector_dialog import MetadataInspectorDialog
from .resources import resource_path
from .theme import apply_theme, theme_tokens
from .widgets import DropZone, ModeCard, repolish
from .worker import InspectWorker, ProcessWorker

STATUS_TOKEN_KEYS = {
    "Ready": "status_ready",
    "Processing": "status_processing",
    "Done": "status_done",
    "Skipped": "status_skipped",
    "Failed": "status_failed",
    "Cancelled": "status_cancelled",
}


MAX_FOLDER_FILES = 5000
MAX_FOLDER_BYTES = 64 * 1024 * 1024 * 1024


@dataclass
class FileEntry:
    path: Path
    kind: MediaKind
    size: int
    status: str = "Ready"
    output: Path | None = None
    result: ProcessResult | None = None
    detail: str = ""
    tooltip: str = ""
    extra: dict = field(default_factory=dict)
    source_dev: int | None = None
    source_ino: int | None = None


class MainWindow(QMainWindow):
    def __init__(self, initial_paths: list[str] | None = None) -> None:
        super().__init__()
        self._entries: list[FileEntry] = []
        self._mode: Action = Action.CLEAN
        self._output_dir: Path | None = None
        self._worker: ProcessWorker | None = None
        self._worker_jobs: list[tuple] = []
        self._inspect_worker: InspectWorker | None = None
        self._inspect_workers: set[InspectWorker] = set()
        self._inspect_worker_dialog: MetadataInspectorDialog | None = None
        self._inspect_dialog: MetadataInspectorDialog | None = None
        self._running = False
        self._scanning = False
        self._dark_mode = False
        self._last_output_dir: Path | None = None
        self._last_dialog_dir: Path = Path.home()

        self.setObjectName("mainWindow")
        self.setWindowTitle(f"{APP_NAME} — EXIF & Video Metadata Cleaner")
        icon_path = resource_path("tracewiper-512.png")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))
        self.resize(1000, 830)
        self.setMinimumSize(900, 720)
        self.setAcceptDrops(True)

        self._build_menu()
        self._build_ui()
        self._connect_signals()
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._shutdown_worker)
        self.select_mode(Action.CLEAN, reset_statuses=False)
        self._refresh_action_state()
        self._update_remove_state()
        if initial_paths:
            self.add_paths(initial_paths)

    # ------------------------------------------------------------------ UI

    def _build_menu(self) -> None:
        menu_bar = self.menuBar()
        menu_bar.setObjectName("menuBar")

        file_menu = menu_bar.addMenu("&File")
        self._act_add_files = QAction("Add Files...", self)
        self._act_add_files.setShortcut(QKeySequence.StandardKey.Open)
        self._act_add_files.triggered.connect(self.add_files_dialog)
        file_menu.addAction(self._act_add_files)

        self._act_add_folder = QAction("Add Folder...", self)
        self._act_add_folder.setShortcut(QKeySequence("Ctrl+Shift+O"))
        self._act_add_folder.triggered.connect(self.add_folder_dialog)
        file_menu.addAction(self._act_add_folder)
        file_menu.addSeparator()

        self._act_inspect = QAction("Inspect Metadata...", self)
        self._act_inspect.setShortcut(QKeySequence("Ctrl+I"))
        self._act_inspect.triggered.connect(self.inspect_selected)
        file_menu.addAction(self._act_inspect)
        file_menu.addSeparator()

        self._act_remove = QAction("Remove Selected", self)
        self._act_remove.triggered.connect(self.remove_selected)
        file_menu.addAction(self._act_remove)

        self._act_clear = QAction("Clear List", self)
        self._act_clear.triggered.connect(self.clear_all)
        file_menu.addAction(self._act_clear)
        file_menu.addSeparator()

        exit_action = QAction("Exit", self)
        exit_action.setShortcut(QKeySequence("Ctrl+Q"))
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        view_menu = menu_bar.addMenu("&View")
        self._act_dark_mode = QAction("Dark Mode", self)
        self._act_dark_mode.setCheckable(True)
        self._act_dark_mode.setShortcut(QKeySequence("Ctrl+D"))
        self._act_dark_mode.toggled.connect(self.set_dark_mode)
        view_menu.addAction(self._act_dark_mode)

        help_menu = menu_bar.addMenu("&Help")
        self._act_metadata_policy = QAction("What gets scanned and removed...", self)
        self._act_metadata_policy.triggered.connect(self.show_metadata_policy)
        help_menu.addAction(self._act_metadata_policy)
        how_action = QAction("How it works...", self)
        how_action.triggered.connect(self.show_how_it_works)
        help_menu.addAction(how_action)
        help_menu.addSeparator()
        about_action = QAction(f"About {APP_NAME}...", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

    def _etched_rule(self) -> QFrame:
        rule = QFrame()
        rule.setObjectName("etchedRule")
        rule.setFixedHeight(2)
        return rule

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        main = QVBoxLayout(root)
        main.setContentsMargins(16, 10, 16, 8)
        main.setSpacing(8)

        # Header
        header = QHBoxLayout()
        header.setSpacing(10)
        icon_label = QLabel()
        icon_label.setFixedSize(40, 40)
        icon_path = resource_path("tracewiper-512.png")
        if icon_path.exists():
            pixmap = QPixmap(str(icon_path)).scaled(
                QSize(40, 40),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            icon_label.setPixmap(pixmap)
        header.addWidget(icon_label)

        title_layout = QVBoxLayout()
        title_layout.setSpacing(1)
        title_label = QLabel(APP_NAME)
        title_label.setObjectName("appTitle")
        subtitle_label = QLabel("EXIF and video metadata cleaner  |  MP4 converter")
        subtitle_label.setObjectName("appSubtitle")
        title_layout.addWidget(title_label)
        title_layout.addWidget(subtitle_label)
        header.addLayout(title_layout)
        header.addStretch(1)
        self._dark_check = QCheckBox("Dark mode")
        self._dark_check.setToolTip("Switch between the classic light theme and dark theme (Ctrl+D)")
        header.addWidget(self._dark_check)
        main.addLayout(header)
        main.addWidget(self._etched_rule())

        # Drop zone
        self._drop_zone = DropZone()
        main.addWidget(self._drop_zone)

        # Files header
        files_header = QHBoxLayout()
        files_header.setSpacing(6)
        files_title = QLabel("Files")
        files_title.setObjectName("sectionTitle")
        files_header.addWidget(files_title)
        self._count_label = QLabel("0 files")
        self._count_label.setObjectName("countLabel")
        files_header.addWidget(self._count_label)
        files_header.addStretch(1)
        self._add_files_btn = QPushButton("Add Files...")
        self._add_files_btn.setToolTip("Add photos and videos (Ctrl+O)")
        self._add_folder_btn = QPushButton("Add Folder...")
        self._add_folder_btn.setToolTip("Add every supported photo and video in a folder")
        self._inspect_btn = QPushButton("Inspect...")
        self._inspect_btn.setToolTip("View before/after metadata for the selected file (Ctrl+I)")
        self._remove_btn = QPushButton("Remove")
        self._remove_btn.setToolTip("Remove selected files from the list (Delete)")
        self._clear_btn = QPushButton("Clear")
        self._clear_btn.setToolTip("Remove every file from the list")
        for button in (
            self._add_files_btn,
            self._add_folder_btn,
            self._inspect_btn,
            self._remove_btn,
            self._clear_btn,
        ):
            files_header.addWidget(button)
        main.addLayout(files_header)

        # Empty state / table
        self._file_stack = QStackedWidget()
        self._file_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._file_stack.setMinimumHeight(160)

        empty_page = QFrame()
        empty_page.setObjectName("panel")
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.setContentsMargins(24, 24, 24, 24)
        empty_layout.setSpacing(4)
        empty_layout.addStretch(1)
        empty_title = QLabel("No files yet")
        empty_title.setObjectName("sectionTitle")
        empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_sub = QLabel(
            "Add photos or videos to begin. Originals are never modified."
        )
        empty_sub.setObjectName("mutedLabel")
        empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_sub.setWordWrap(True)
        empty_layout.addWidget(empty_title)
        empty_layout.addWidget(empty_sub)
        empty_layout.addStretch(1)
        self._file_stack.addWidget(empty_page)

        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels(["FILE", "TYPE", "SIZE", "STATUS", "RESULT"])
        for column, alignment in (
            (0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            (1, Qt.AlignmentFlag.AlignCenter),
            (2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            (3, Qt.AlignmentFlag.AlignCenter),
            (4, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
        ):
            header_item = self._table.horizontalHeaderItem(column)
            if header_item is not None:
                header_item.setTextAlignment(alignment)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(32)
        self._table.setShowGrid(False)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._table.setWordWrap(False)
        self._table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._table.setIconSize(QSize(18, 18))
        header_view = self._table.horizontalHeader()
        header_view.setHighlightSections(False)
        header_view.setSectionsClickable(False)
        header_view.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header_view.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        header_view.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header_view.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(1, 72)
        self._table.setColumnWidth(2, 78)
        self._table.setColumnWidth(3, 116)
        self._table.setMinimumHeight(170)
        self._table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._file_stack.addWidget(self._table)
        self._file_stack.setCurrentIndex(0)
        main.addWidget(self._file_stack, 1)

        # Mode cards
        modes = QHBoxLayout()
        modes.setSpacing(8)
        self._clean_card = ModeCard(
            "Clean Metadata",
            "Remove EXIF, GPS, camera, location, chapters, thumbnails and tags from photos and videos.",
        )
        self._convert_card = ModeCard(
            "Convert to MP4",
            "Convert WebM, MOV, MKV, AVI and more to MP4. Output is always metadata-cleaned.",
        )
        modes.addWidget(self._clean_card, 1)
        modes.addWidget(self._convert_card, 1)
        main.addLayout(modes)

        # Mode-specific options
        self._options_stack = QStackedWidget()
        self._options_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._options_stack.setFixedHeight(36)

        clean_options = QWidget()
        clean_layout = QHBoxLayout(clean_options)
        clean_layout.setContentsMargins(2, 0, 2, 0)
        clean_layout.setSpacing(6)
        self._deep_clean = QCheckBox("Deep clean videos")
        self._deep_clean.setChecked(True)  # privacy-first default
        self._deep_clean.setToolTip(
            "On by default: re-encodes videos to H.264/AAC MP4, removing codec-level encoder strings, "
            "SEI metadata and everything else. Slower, with a tiny quality loss. Uncheck for lossless video "
            "(MP4/MOV H.264/HEVC video copied; audio always re-encoded to fresh AAC; other containers auto-fallback)."
        )
        clean_layout.addWidget(self._deep_clean)
        deep_hint = QLabel("on by default: re-encode to remove codec-level strings (slower, slightly lossy)")
        deep_hint.setObjectName("mutedLabel")
        deep_hint.setWordWrap(True)
        clean_layout.addWidget(deep_hint, 1)
        self._options_stack.addWidget(clean_options)

        convert_options = QWidget()
        convert_layout = QHBoxLayout(convert_options)
        convert_layout.setContentsMargins(2, 0, 2, 0)
        convert_layout.setSpacing(6)
        self._force_transcode = QCheckBox("Always re-encode to H.264/AAC")
        self._force_transcode.setChecked(True)  # privacy-first default
        self._force_transcode.setToolTip(
            "On by default: fully re-encodes every video to H.264/AAC, removing codec-level encoder strings "
            "as well as container metadata. Slowest and slightly lossy. Uncheck for smart remux when codecs fit MP4."
        )
        convert_layout.addWidget(self._force_transcode)
        convert_hint = QLabel("on by default: full re-encode for the deepest clean (uncheck for smart remux)")
        convert_hint.setObjectName("mutedLabel")
        convert_hint.setWordWrap(True)
        convert_layout.addWidget(convert_hint, 1)
        self._options_stack.addWidget(convert_options)
        main.addWidget(self._options_stack)

        # Output folder
        output_row = QHBoxLayout()
        output_row.setSpacing(6)
        output_label = QLabel("Save to")
        output_label.setObjectName("sectionTitle")
        output_row.addWidget(output_label)
        self._output_edit = QLineEdit()
        self._output_edit.setReadOnly(True)
        self._output_edit.setPlaceholderText("Same folder as each source file")
        self._output_edit.setToolTip("New copies are saved next to their originals unless you choose a folder.")
        output_row.addWidget(self._output_edit, 1)
        self._browse_btn = QPushButton("Choose Folder...")
        self._reset_output_btn = QPushButton("Use Source Folder")
        self._reset_output_btn.setEnabled(False)
        output_row.addWidget(self._browse_btn)
        output_row.addWidget(self._reset_output_btn)
        main.addLayout(output_row)

        # Progress + actions
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setVisible(False)
        main.addWidget(self._progress_bar)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self._primary_btn = QPushButton("Clean files")
        self._primary_btn.setObjectName("primaryButton")
        self._primary_btn.setMinimumWidth(220)
        self._primary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        action_row.addWidget(self._primary_btn)
        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setObjectName("cancelButton")
        self._cancel_btn.setVisible(False)
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        action_row.addWidget(self._cancel_btn)
        self._progress_label = QLabel("Ready when you are.")
        self._progress_label.setObjectName("mutedLabel")
        self._progress_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        action_row.addWidget(self._progress_label, 1)
        main.addLayout(action_row)

        # Summary banner
        self._summary_banner = QFrame()
        self._summary_banner.setObjectName("summaryBanner")
        self._summary_banner.setProperty("state", "success")
        summary_layout = QHBoxLayout(self._summary_banner)
        summary_layout.setContentsMargins(12, 8, 10, 8)
        summary_layout.setSpacing(10)
        self._summary_icon = QLabel("")
        self._summary_icon.setObjectName("summaryIcon")
        self._summary_icon.setProperty("state", "success")
        self._summary_icon.setFixedSize(24, 24)
        self._summary_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        summary_layout.addWidget(self._summary_icon, 0, Qt.AlignmentFlag.AlignTop)
        summary_text = QVBoxLayout()
        summary_text.setSpacing(2)
        self._summary_title = QLabel("")
        self._summary_title.setObjectName("summaryTitle")
        self._summary_detail = QLabel("")
        self._summary_detail.setObjectName("summaryDetail")
        self._summary_detail.setWordWrap(True)
        summary_text.addWidget(self._summary_title)
        summary_text.addWidget(self._summary_detail)
        summary_layout.addLayout(summary_text, 1)
        self._open_folder_btn = QPushButton("Open Output Folder")
        self._open_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        summary_layout.addWidget(self._open_folder_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._summary_banner.setVisible(False)
        main.addWidget(self._summary_banner)

        # Footer
        main.addWidget(self._etched_rule())
        footer = QHBoxLayout()
        footer.setContentsMargins(2, 0, 2, 0)
        footer_label = QLabel("Originals are never modified.  Every output is verified against the documented metadata checks before saving.")
        footer_label.setObjectName("footerLabel")
        footer_label.setWordWrap(True)
        footer.addWidget(footer_label, 1)
        version_label = QLabel(f"v{__version__}")
        version_label.setObjectName("footerLabel")
        footer.addWidget(version_label)
        main.addLayout(footer)
        # Filenames and summaries are plain text, never Qt AutoText rich text.
        for label in self.findChildren(QLabel):
            label.setTextFormat(Qt.TextFormat.PlainText)

    def _connect_signals(self) -> None:
        self._drop_zone.pathsDropped.connect(self.add_paths)
        self._drop_zone.clicked.connect(self.add_files_dialog)
        self._add_files_btn.clicked.connect(self.add_files_dialog)
        self._add_folder_btn.clicked.connect(self.add_folder_dialog)
        self._inspect_btn.clicked.connect(self.inspect_selected)
        self._remove_btn.clicked.connect(self.remove_selected)
        self._clear_btn.clicked.connect(self.clear_all)
        self._clean_card.clicked.connect(lambda: self.select_mode(Action.CLEAN))
        self._convert_card.clicked.connect(lambda: self.select_mode(Action.CONVERT))
        self._browse_btn.clicked.connect(self.browse_output_dir)
        self._reset_output_btn.clicked.connect(lambda: self.set_output_dir(None))
        self._primary_btn.clicked.connect(self.start_processing)
        self._cancel_btn.clicked.connect(self.cancel_processing)
        self._open_folder_btn.clicked.connect(self.open_last_output_folder)
        self._dark_check.toggled.connect(self.set_dark_mode)
        self._table.itemSelectionChanged.connect(self._update_remove_state)
        self._table.cellDoubleClicked.connect(self._on_cell_double_clicked)

        delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self._table)
        delete_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        delete_shortcut.activated.connect(self.remove_selected)

    # ---------------------------------------------------------- drag & drop

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        mime = event.mimeData()
        if mime is not None and mime.hasUrls() and any(url.isLocalFile() for url in mime.urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # type: ignore[override]
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            paths = [url.toLocalFile() for url in mime.urls() if url.isLocalFile() and url.toLocalFile()]
            if paths:
                event.acceptProposedAction()
                self.add_paths(paths)

    # ------------------------------------------------------------- file list

    def add_files_dialog(self) -> None:
        if self._running:
            return
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Add photos and videos",
            str(self._last_dialog_dir),
            media_file_filter(),
        )
        if files:
            self._last_dialog_dir = Path(files[0]).parent
            self.add_paths(files)

    def add_folder_dialog(self) -> None:
        if self._running:
            return
        directory = QFileDialog.getExistingDirectory(self, "Add folder", str(self._last_dialog_dir))
        if directory:
            self._last_dialog_dir = Path(directory)
            self.add_paths([directory])

    def add_paths(self, paths) -> tuple[int, int]:
        """Add files/folders; returns (number_added, number_unsupported)."""
        if self._running or self._scanning:
            return 0, 0
        self._scanning = True
        try:
            return self._add_paths_impl(paths)
        finally:
            self._scanning = False

    def _add_paths_impl(self, paths) -> tuple[int, int]:
        existing = {entry.path.resolve() for entry in self._entries}
        new_entries: list[FileEntry] = []
        unsupported = 0
        duplicates = 0
        skipped_generated = 0
        scan_errors: list[str] = []
        candidates: list[Path] = []
        total_bytes = 0
        processed = 0
        scan_stopped = False

        def progress_tick() -> None:
            nonlocal processed
            processed += 1
            if processed % 100 == 0:
                QApplication.processEvents()

        for raw in paths:
            if scan_stopped:
                break
            path = Path(str(raw)).expanduser()
            if path.is_dir():
                found: list[Path] = []

                def on_walk_error(exc: OSError) -> None:
                    scan_errors.append(str(exc.filename or exc))

                for dirpath, dirnames, filenames in os.walk(
                    path, onerror=on_walk_error, followlinks=False
                ):
                    current = Path(dirpath)
                    dirnames[:] = sorted(
                        d for d in dirnames
                        if not d.startswith(".") and not (current / d).is_symlink()
                    )
                    for filename in sorted(filenames):
                        progress_tick()
                        if filename.startswith("."):
                            continue
                        candidate = current / filename
                        try:
                            st = candidate.lstat()
                        except OSError:
                            unsupported += 1
                            continue
                        if not stat.S_ISREG(st.st_mode):
                            unsupported += 1
                            continue
                        generated = re.match(
                            r"^(.*)_(?:clean|converted)(?:_\d+)?$",
                            candidate.stem,
                            re.IGNORECASE,
                        )
                        if generated:
                            source_sibling = current / f"{generated.group(1)}{candidate.suffix}"
                            if source_sibling.exists():
                                skipped_generated += 1
                                continue
                        if len(candidates) + len(found) >= MAX_FOLDER_FILES:
                            scan_errors.append(
                                f"folder scan capped at {MAX_FOLDER_FILES} files"
                            )
                            scan_stopped = True
                            break
                        if total_bytes + st.st_size > MAX_FOLDER_BYTES:
                            scan_errors.append("folder scan capped at 64 GB total")
                            scan_stopped = True
                            break
                        total_bytes += st.st_size
                        found.append(candidate)
                    if scan_stopped:
                        break
                candidates.extend(found)
            elif path.is_file():
                candidates.append(path)
            else:
                unsupported += 1

        for path in candidates:
            try:
                absolute = Path(os.path.abspath(path))
            except OSError:
                unsupported += 1
                continue
            kind = detect_kind(absolute)
            if kind is None:
                unsupported += 1
                continue
            try:
                real_key = absolute.resolve()
            except OSError:
                real_key = absolute
            if real_key in existing:
                duplicates += 1
                continue
            try:
                st = absolute.lstat()
            except OSError:
                unsupported += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                unsupported += 1
                continue
            existing.add(real_key)
            new_entries.append(
                FileEntry(
                    path=absolute,
                    kind=kind,
                    size=st.st_size,
                    source_dev=st.st_dev,
                    source_ino=st.st_ino,
                )
            )

        if new_entries:
            # A new run starts fresh; previous result badges are reset.
            self._reset_statuses(update_table=False)
            self._entries.extend(new_entries)
            self._hide_summary()
            self._progress_bar.setVisible(False)
            self._progress_bar.setValue(0)
            self._progress_label.setText("Ready when you are.")
            self._rebuild_table()
        self._notice = ""
        parts = [f"{len(self._entries)} file" + ("" if len(self._entries) == 1 else "s")]
        if self._entries:
            parts.append(friendly_size(sum(e.size for e in self._entries)))
        if unsupported:
            parts.append(f"{unsupported} unsupported skipped")
        if duplicates:
            parts.append(f"{duplicates} already added")
        if skipped_generated:
            parts.append(f"{skipped_generated} previous output(s) skipped")
        if scan_errors:
            parts.append(f"{len(scan_errors)} scan issue(s)")
        self._count_label.setText("  |  ".join(parts))
        self._file_stack.setCurrentIndex(1 if self._entries else 0)
        self._refresh_action_state()
        self._update_remove_state()
        return len(new_entries), unsupported

    def _rebuild_table(self) -> None:
        self._table.blockSignals(True)
        self._table.clearSelection()
        self._table.setRowCount(len(self._entries))
        for row, entry in enumerate(self._entries):
            self._populate_row(row, entry)
        self._table.blockSignals(False)
        self._update_remove_state()

    def _make_item(self, text: str, *, color: str | None = None, bold: bool = False, align=None) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        if color:
            item.setForeground(QBrush(QColor(color)))
        if bold:
            font = item.font()
            font.setBold(True)
            item.setFont(font)
        if align is not None:
            item.setTextAlignment(align)
        return item

    def _status_text(self, entry: FileEntry) -> str:
        if entry.status == "Done":
            action = entry.result.action if entry.result else Action.CLEAN
            return "Converted ✓" if action is Action.CONVERT else "Cleaned ✓"
        if entry.status == "Processing":
            return "Processing…"
        if entry.status == "Skipped":
            return "Skipped"
        if entry.status == "Failed":
            return "Failed"
        if entry.status == "Cancelled":
            return "Cancelled"
        return "Ready"

    def _populate_row(self, row: int, entry: FileEntry) -> None:
        tokens = theme_tokens(self._dark_mode)
        file_item = self._make_item(entry.path.name, color=tokens["text"])
        file_item.setToolTip(str(entry.path))
        kind_label = "Image" if entry.kind is MediaKind.IMAGE else "Video"
        kind_color = tokens["kind_image"] if entry.kind is MediaKind.IMAGE else tokens["kind_video"]
        kind_item = self._make_item(
            kind_label,
            color=kind_color,
            align=Qt.AlignmentFlag.AlignCenter,
        )
        size_item = self._make_item(
            friendly_size(entry.size),
            color=tokens["subtitle_text"],
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        status_color = tokens[STATUS_TOKEN_KEYS.get(entry.status, "status_ready")]
        status_item = self._make_item(
            self._status_text(entry),
            color=status_color,
            bold=True,
            align=Qt.AlignmentFlag.AlignCenter,
        )
        if entry.status == "Failed":
            detail_color = tokens["detail_failed"]
        elif entry.status == "Processing":
            detail_color = tokens["detail_processing"]
        else:
            detail_color = tokens["text"]
        detail_item = self._make_item(entry.detail, color=detail_color)
        detail_item.setToolTip(entry.tooltip or entry.detail)
        file_item.setToolTip(entry.tooltip if entry.status == "Failed" and entry.tooltip else str(entry.path))
        for column, item in enumerate((file_item, kind_item, size_item, status_item, detail_item)):
            self._table.setItem(row, column, item)
        self._table.setRowHeight(row, 32)

    def _update_row(self, row: int) -> None:
        if 0 <= row < len(self._entries) and row < self._table.rowCount():
            self._populate_row(row, self._entries[row])

    def _reset_statuses(self, *, update_table: bool = True) -> None:
        for entry in self._entries:
            entry.status = "Ready"
            entry.output = None
            entry.result = None
            entry.detail = ""
            entry.tooltip = ""
        if update_table and self._entries:
            for row in range(len(self._entries)):
                self._update_row(row)

    def remove_selected(self) -> None:
        if self._running:
            return
        rows = sorted({index.row() for index in self._table.selectionModel().selectedRows()}, reverse=True)
        if not rows:
            return
        for row in rows:
            if 0 <= row < len(self._entries):
                self._entries.pop(row)
        self._reset_statuses(update_table=False)
        self._hide_summary()
        self._progress_bar.setVisible(False)
        self._progress_label.setText("Ready when you are.")
        self._rebuild_table()
        self._refresh_count_label()
        self._file_stack.setCurrentIndex(1 if self._entries else 0)
        self._refresh_action_state()

    def clear_all(self) -> None:
        if self._running:
            return
        self._entries.clear()
        self._table.setRowCount(0)
        self._hide_summary()
        self._progress_bar.setVisible(False)
        self._file_stack.setCurrentIndex(0)
        self._refresh_count_label()
        self._refresh_action_state()
        self._update_remove_state()
        self._progress_label.setText("Ready when you are.")

    def _refresh_count_label(self) -> None:
        count = len(self._entries)
        if count == 0:
            self._count_label.setText("0 files")
            return
        total = sum(entry.size for entry in self._entries)
        self._count_label.setText(f"{count} file{'' if count == 1 else 's'}  |  {friendly_size(total)}")

    def _update_remove_state(self) -> None:
        selected_rows = self._table.selectionModel().selectedRows() if self._entries else []
        has_selection = bool(selected_rows)
        remove_enabled = has_selection and not self._running
        clear_enabled = bool(self._entries) and not self._running
        inspect_enabled = len(selected_rows) == 1 and not self._running
        self._remove_btn.setEnabled(remove_enabled)
        self._clear_btn.setEnabled(clear_enabled)
        self._act_remove.setEnabled(remove_enabled)
        self._act_clear.setEnabled(clear_enabled)
        self._inspect_btn.setEnabled(inspect_enabled)
        self._act_inspect.setEnabled(inspect_enabled)

    def set_dark_mode(self, enabled: bool) -> None:
        """Switch the classic theme between light and dark and refresh row colors."""
        enabled = bool(enabled)
        self._dark_mode = enabled
        for control in (self._act_dark_mode, self._dark_check):
            if control.isChecked() != enabled:
                control.blockSignals(True)
                control.setChecked(enabled)
                control.blockSignals(False)
        app = QApplication.instance()
        if app is not None:
            apply_theme(app, dark=enabled)
        for row in range(len(self._entries)):
            self._update_row(row)
        repolish(self._summary_icon)
        repolish(self._summary_banner)
        self.update()

    # ------------------------------------------------------------- mode state

    def select_mode(self, action: Action, *, reset_statuses: bool = True) -> None:
        if self._running:
            return
        action = Action(action)
        self._mode = action
        self._clean_card.set_checked(action is Action.CLEAN)
        self._convert_card.set_checked(action is Action.CONVERT)
        self._options_stack.setCurrentIndex(0 if action is Action.CLEAN else 1)
        if reset_statuses and self._entries:
            self._reset_statuses()
            self._hide_summary()
            self._progress_bar.setVisible(False)
            self._progress_label.setText("Ready when you are.")
        self._refresh_action_state()

    def _eligible_count(self) -> int:
        if self._mode is Action.CLEAN:
            return len(self._entries)
        return sum(1 for entry in self._entries if entry.kind is MediaKind.VIDEO)

    def _refresh_action_state(self) -> None:
        if self._running:
            self._primary_btn.setEnabled(False)
            return
        eligible = self._eligible_count()
        if self._mode is Action.CLEAN:
            if eligible == 0:
                self._primary_btn.setText("Clean files")
                self._primary_btn.setEnabled(False)
            else:
                self._primary_btn.setText(f"Clean {eligible} file{'' if eligible == 1 else 's'}")
                self._primary_btn.setEnabled(True)
        else:
            if eligible == 0:
                self._primary_btn.setText("No videos to convert")
                self._primary_btn.setEnabled(False)
            else:
                self._primary_btn.setText(f"Convert {eligible} video{'' if eligible == 1 else 's'} to MP4")
                self._primary_btn.setEnabled(True)

    def set_output_dir(self, path: str | Path | None) -> None:
        if path is None or str(path).strip() == "":
            self._output_dir = None
            self._output_edit.clear()
            self._reset_output_btn.setEnabled(False)
            return
        self._output_dir = Path(str(path)).expanduser()
        self._output_edit.setText(str(self._output_dir))
        self._reset_output_btn.setEnabled(True)

    def browse_output_dir(self) -> None:
        if self._running:
            return
        start = str(self._output_dir or self._last_dialog_dir or Path.home())
        directory = QFileDialog.getExistingDirectory(self, "Choose output folder", start)
        if directory:
            self.set_output_dir(directory)
            self._last_dialog_dir = Path(directory)

    # ------------------------------------------------------------- processing

    def _set_busy(self, busy: bool) -> None:
        self._running = busy
        for widget in (
            self._add_files_btn,
            self._add_folder_btn,
            self._inspect_btn,
            self._browse_btn,
            self._reset_output_btn,
            self._deep_clean,
            self._force_transcode,
        ):
            widget.setEnabled(not busy)
        self._clean_card.setEnabled(not busy)
        self._convert_card.setEnabled(not busy)
        for action in (self._act_add_files, self._act_add_folder):
            action.setEnabled(not busy)
        self._cancel_btn.setVisible(busy)
        self._cancel_btn.setEnabled(busy)
        if busy:
            self._primary_btn.setEnabled(False)
            self._remove_btn.setEnabled(False)
            self._clear_btn.setEnabled(False)
            self._act_remove.setEnabled(False)
            self._act_clear.setEnabled(False)
            self._inspect_btn.setEnabled(False)
            self._act_inspect.setEnabled(False)
        else:
            self._refresh_action_state()
            self._update_remove_state()
            self._reset_output_btn.setEnabled(self._output_dir is not None)

    def start_processing(self) -> None:
        if self._running or not self._entries:
            return
        eligible_rows = [
            index
            for index, entry in enumerate(self._entries)
            if self._mode is Action.CLEAN or entry.kind is MediaKind.VIDEO
        ]
        if not eligible_rows:
            return

        self._reset_statuses(update_table=False)
        self._hide_summary()
        jobs: list[tuple] = []
        for index, entry in enumerate(self._entries):
            if self._mode is Action.CONVERT and entry.kind is MediaKind.IMAGE:
                entry.status = "Skipped"
                entry.detail = "Images are not converted"
                entry.tooltip = "Images are skipped in Convert to MP4 mode. Switch to Clean Metadata to clean photos."
                self._update_row(index)
            else:
                expected = (
                    (entry.source_dev, entry.source_ino)
                    if entry.source_dev is not None and entry.source_ino is not None
                    else None
                )
                jobs.append((index, entry.path) if expected is None else (index, entry.path, expected))
        self._worker_jobs = list(jobs)

        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(True)
        self._progress_label.setText("Starting…")
        self._last_output_dir = None
        self._set_busy(True)

        self._worker = ProcessWorker(
            jobs,
            self._mode,
            self._output_dir,
            self._deep_clean.isChecked(),
            self._force_transcode.isChecked() if self._mode is Action.CONVERT else False,
            self,
        )
        self._worker.itemStarted.connect(self._on_item_started)
        self._worker.itemFinished.connect(self._on_item_finished)
        self._worker.progressChanged.connect(self._on_progress)
        self._worker.batchFinished.connect(self._on_batch_finished)
        self._worker.finished.connect(lambda w=self._worker: self._on_worker_finished(w))
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _on_worker_finished(self, worker: ProcessWorker) -> None:
        if self._worker is worker:
            self._worker = None

    def cancel_processing(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self._cancel_btn.setEnabled(False)
            self._progress_label.setText("Cancelling…")

    def _on_item_started(self, row: int) -> None:
        if not (0 <= row < len(self._entries)):
            return
        entry = self._entries[row]
        entry.status = "Processing"
        entry.detail = "Working…"
        entry.tooltip = "Processing this file…"
        self._update_row(row)
        total = len(self._worker_jobs)
        # Position within the snapshot job list for a friendly progress message.
        position = 1
        for index, job in enumerate(self._worker_jobs, start=1):
            if job[0] == row:
                position = index
                break
        self._progress_label.setText(f"Processing {position} of {total}: {entry.path.name}")
        item = self._table.item(row, 0)
        if item is not None:
            self._table.scrollToItem(item, QAbstractItemView.ScrollHint.EnsureVisible)

    def _format_result_tooltip(self, result: ProcessResult) -> str:
        lines = [f"Output: {result.output}", f"Method: {result.method_label}"]
        if result.removed:
            lines.append("Removed: " + ", ".join(result.removed))
        else:
            lines.append("Removed: no embedded metadata found")
        lines.append(result.message)
        if result.verification is not None:
            lines.append(result.verification.as_text())
        if result.fallback_reason:
            lines.append(f"Note: {result.fallback_reason}")
        return "\n".join(line for line in lines if line)

    def _on_item_finished(self, row: int, result: ProcessResult) -> None:
        if not (0 <= row < len(self._entries)):
            return
        entry = self._entries[row]
        entry.result = result
        entry.output = result.output
        if result.success:
            entry.status = "Done"
            entry.detail = f"{result.method_label} → {result.output.name if result.output else ''}".rstrip(" →")
            entry.tooltip = self._format_result_tooltip(result)
            if result.output is not None:
                self._last_output_dir = result.output.parent
        elif result.skipped:
            entry.status = "Skipped"
            entry.detail = result.message
            entry.tooltip = result.message
        elif result.canceled:
            entry.status = "Cancelled"
            entry.detail = "Cancelled."
            entry.tooltip = "Processing was cancelled before this file finished."
        else:
            entry.status = "Failed"
            entry.detail = result.error or "Processing failed."
            entry.tooltip = result.error or "Processing failed."
            if result.fallback_reason:
                entry.tooltip += f"\nNote: {result.fallback_reason}"
        self._update_row(row)

    def _on_progress(self, done: int, total: int) -> None:
        if total > 0:
            self._progress_bar.setValue(int(done * 100 / total))

    def _on_batch_finished(self, results: list) -> None:
        self._set_busy(False)
        self._cancel_btn.setVisible(False)

        done_entries = [e for e in self._entries if e.status == "Done"]
        failed = [e for e in self._entries if e.status == "Failed"]
        canceled = [e for e in self._entries if e.status == "Cancelled"]
        skipped = [e for e in self._entries if e.status == "Skipped"]
        succeeded = len(done_entries)

        if self._output_dir is not None:
            self._last_output_dir = self._output_dir

        state = "success"
        if canceled:
            state = "warning"
            if succeeded == 0 and not failed:
                title = "Processing cancelled"
            else:
                title = f"Cancelled - {succeeded} file{'' if succeeded == 1 else 's'} finished first"
            detail_parts = [f"{succeeded} succeeded", f"{len(canceled)} cancelled"]
            if failed:
                detail_parts.append(f"{len(failed)} failed")
            detail = "  |  ".join(detail_parts) + ". Files already finished are saved and verified."
            self._progress_label.setText("Cancelled")
            if succeeded == 0:
                self._progress_bar.setValue(0)
        elif failed:
            state = "error" if succeeded == 0 else "warning"
            if succeeded == 0:
                title = "Processing failed"
            else:
                title = f"Finished with {len(failed)} problem{'' if len(failed) == 1 else 's'}"
            detail = (
                f"{succeeded} verified clean  |  {len(failed)} failed"
                + (f"  |  {len(skipped)} skipped" if skipped else "")
                + ". Check the Result column or hover a failed row for details."
            )
            self._progress_label.setText("Finished with errors")
            self._progress_bar.setValue(100)
        else:
            verb = "converted and verified clean" if self._mode is Action.CONVERT else "cleaned and verified"
            if succeeded == 1:
                title = f"1 file {verb}"
            else:
                title = f"All {succeeded} files {verb}"
            detail_parts = []
            if self._mode is Action.CLEAN:
                methods = [e.result.method if e.result else "" for e in done_entries]
                lossless_count = sum(1 for m in methods if m in ("lossless", "lossless-rotate"))
                reencoded_count = sum(1 for m in methods if m == "reencoded")
                deep_count = sum(1 for m in methods if m in ("deep", "deep-fallback"))
                if reencoded_count == 0 and deep_count == 0:
                    detail_parts.append(f"{lossless_count} cleaned without re-encoding")
                else:
                    breakdown = []
                    if lossless_count:
                        breakdown.append(f"{lossless_count} lossless")
                    if reencoded_count:
                        breakdown.append(f"{reencoded_count} re-encoded")
                    if deep_count:
                        breakdown.append(f"{deep_count} deep-cleaned")
                    detail_parts.append(", ".join(breakdown))
            else:
                remux_count = sum(
                    1 for e in done_entries if e.result and e.result.method in ("remux", "remux-audio")
                )
                transcode_count = succeeded - remux_count
                if remux_count or transcode_count:
                    detail_parts.append(f"{remux_count} smart remux, {transcode_count} transcoded")
            if skipped:
                detail_parts.append(f"{len(skipped)} image{'' if len(skipped) == 1 else 's'} skipped")
            detail_parts.append("All outputs were verified against the documented checks. Originals were not modified.")
            detail = "  |  ".join(detail_parts)
            self._progress_label.setText("Completed")
            self._progress_bar.setValue(100)

        self._summary_banner.setProperty("state", state)
        self._summary_icon.setProperty("state", state)
        self._summary_icon.setText({"success": "✓", "warning": "!", "error": "×"}.get(state, "i"))
        repolish(self._summary_banner)
        repolish(self._summary_icon)
        self._summary_title.setText(title)
        self._summary_detail.setText(detail)
        self._open_folder_btn.setVisible(self._last_output_dir is not None and self._last_output_dir.exists())
        self._summary_banner.setVisible(True)

    def _hide_summary(self) -> None:
        self._summary_banner.setVisible(False)

    def open_last_output_folder(self) -> None:
        if self._last_output_dir is not None and self._last_output_dir.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._last_output_dir)))

    def inspect_selected(self) -> None:
        if self._running:
            return
        rows = sorted({index.row() for index in self._table.selectionModel().selectedRows()})
        if len(rows) != 1:
            return
        self.inspect_row(rows[0])

    def inspect_row(self, row: int) -> None:
        """Open the metadata inspector for one row (source + cleaned output if any)."""
        if not (0 <= row < len(self._entries)):
            return
        entry = self._entries[row]
        output: Path | None = None
        verification_text: str | None = None
        if entry.result is not None and entry.result.success and entry.output is not None:
            output = entry.output
            if entry.result.verification is not None:
                if entry.result.verification.verified:
                    verification_text = "TraceWiper verification passed."
                else:
                    verification_text = "TraceWiper verification failed: " + "; ".join(
                        entry.result.verification.issues
                    )
        if self._inspect_worker is not None:
            self._inspect_worker.cancel()
            self._inspect_worker.wait(2000)
        if self._inspect_dialog is not None:
            try:
                self._inspect_dialog.close()
                self._inspect_dialog.deleteLater()
            except RuntimeError:
                pass
            self._inspect_dialog = None
        dialog = MetadataInspectorDialog(
            entry.path,
            output=output,
            dark_mode=self._dark_mode,
            verification_text=verification_text,
            parent=self,
        )
        self._inspect_dialog = dialog
        worker = InspectWorker(entry.path, output, self)
        self._inspect_worker = worker
        self._inspect_workers.add(worker)
        self._inspect_worker_dialog = dialog
        worker.comparisonReady.connect(
            lambda comparison, w=worker, d=dialog: self._on_inspection_ready(w, d, comparison)
        )
        worker.finished.connect(lambda w=worker, d=dialog: self._on_inspection_worker_finished(w, d))
        dialog.finished.connect(lambda _result, d=dialog: self._on_inspect_dialog_closed(d))
        dialog.open()
        worker.start()

    def _on_inspection_ready(
        self,
        worker: InspectWorker,
        dialog: MetadataInspectorDialog,
        comparison,
    ) -> None:
        if worker is not self._inspect_worker or dialog is not self._inspect_dialog:
            return
        dialog.set_comparison(comparison)

    def _on_inspection_worker_finished(
        self,
        worker: InspectWorker,
        dialog: MetadataInspectorDialog,
    ) -> None:
        self._inspect_workers.discard(worker)
        if self._inspect_worker is worker:
            self._inspect_worker = None
            self._inspect_worker_dialog = None
        worker.deleteLater()
        if self._inspect_dialog is not dialog:
            try:
                dialog.deleteLater()
            except RuntimeError:
                pass

    def _on_inspect_dialog_closed(self, dialog: MetadataInspectorDialog) -> None:
        if self._inspect_dialog is not dialog:
            return
        self._inspect_dialog = None
        worker = self._inspect_worker
        if worker is not None and self._inspect_worker_dialog is dialog:
            worker.cancel()
        else:
            try:
                dialog.deleteLater()
            except RuntimeError:
                pass

    def _on_cell_double_clicked(self, row: int, _column: int) -> None:
        if 0 <= row < len(self._entries):
            entry = self._entries[row]
            if entry.output is not None and entry.output.exists():
                self._last_output_dir = entry.output.parent
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(entry.output)))

    def metadata_policy_text(self) -> str:
        """Return the exact scanned/removed field report shown in Help."""
        return metadata_policy_text()

    def create_metadata_policy_dialog(self) -> QDialog:
        dialog = QDialog(self)
        dialog.setWindowTitle("What gets scanned and removed")
        dialog.resize(800, 700)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        browser = QTextBrowser(dialog)
        browser.setObjectName("policyBrowser")
        browser.setReadOnly(True)
        browser.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        browser.setPlainText(self.metadata_policy_text())
        layout.addWidget(browser, 1)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        close_button = QPushButton("Close")
        close_button.setDefault(True)
        close_button.clicked.connect(dialog.accept)
        button_row.addWidget(close_button)
        layout.addLayout(button_row)
        return dialog

    def show_metadata_policy(self) -> None:
        dialog = self.create_metadata_policy_dialog()
        dialog.exec()

    def show_how_it_works(self) -> None:
        text = (
            "<b>Clean Metadata</b><br>"
            "Photos are rewritten without EXIF, GPS, camera/owner/serial/lens details, software, timestamps, XMP, "
            "IPTC, ICC profiles, comments, thumbnails or trailing data. JPEG, PNG and WebP are stripped losslessly; "
            "JPEG orientation is applied physically before its EXIF is removed. TIFF, GIF, BMP, AVIF and HEIC are "
            "re-encoded cleanly. DNG and camera RAW files are decoded with LibRaw and saved as clean JPEGs; MakerNotes, "
            "DNG previews/opcodes/digests and raw metadata are not written (raw sensor data is not preserved)."
            "<br><br>"
            "<b>Videos - Deep clean (default)</b><br>"
            "Re-encodes to H.264/AAC MP4, removing container tags, GPS/location, device and camera identifiers, "
            "chapters, cover art, data/timecode tracks, H.264/HEVC SEI, MP4 metadata boxes and codec-level "
            "encoder/device markers. HDR color tags (primaries/transfer/space) are copied, but SEI-based HDR10 "
            "mastering-display/CLL and HDR10+ metadata are removed; 10-bit H.264 playback compatibility varies. "
            "Slower and slightly lossy, but the strongest clean."
            "<br><br>"
            "<b>Videos - Lossless video (uncheck Deep clean)</b><br>"
            "Only available for MP4/MOV-family H.264/HEVC video files, where tags, raw MP4 boxes and SEI can be "
            "structurally audited. The audited video bitstream is copied, but audio is always re-encoded to fresh "
            "AAC because AAC/AC-3/E-AC-3 in-band metadata cannot be structurally audited. Other containers/codecs "
            "automatically fall back to Deep clean."
            "<br><br>"
            "<b>Convert to MP4</b><br>"
            "<i>Always re-encode to H.264/AAC</i> is on by default for a full codec-level scrub. Uncheck it for smart "
            "mode: copy audited H.264/HEVC video and re-encode audio to fresh AAC; other video codecs are transcoded."
            "<br><br>"
            "<b>Retained fields</b><br>"
            "The stream language tag (normalized to 'und'), generic handler names (VideoHandler/SoundHandler/DataHandler), "
            "empty MP4 metadata/padding shells and display width/height/rotation are retained; they contain no "
            "personal metadata."
            "<br><br>"
            "<b>Metadata Inspector</b><br>"
            "Select one file and click <i>Inspect...</i> (Ctrl+I) to see the metadata fields found in the source, "
            "including GPS coordinates, camera/device serials, owner names, software, timestamps, embedded "
            "thumbnails and XMP properties. After cleaning, the same dialog shows the cleaned output and a "
            "field-by-field removed/remaining diff. Inspection is read-only and bounded; values are shown as "
            "plain text. The map button opens OpenStreetMap in your browser only when you click it; TraceWiper "
            "itself makes no network calls."
            "<br><br>"
            "<b>Resolution and verification scope</b><br>"
            "Image/video width, height and rotation are part of the media content needed to display it, not hidden "
            "metadata; they are kept as-is. Verification covers the listed container/stream tags, raw MP4 boxes, "
            "H.264/HEVC SEI, the AAC audio re-encode pipeline and filesystem xattrs. It is not a universal anonymity "
            "guarantee, and invisible pixel watermarks are not removed."
            "<br><br>"
            "<b>Safety</b><br>"
            "Originals are never overwritten. Outputs get <i>_clean</i> or <i>_converted</i> suffixes (with _2, _3... "
            "on collisions) and are verified against the documented checks before they are reported as clean. If "
            "verification fails, the output is deleted. Default image limits are 256 MB input, 512 MB output and "
            "100 megapixels total; source builds can raise the byte limits with TRACEWIPER_MAX_IMAGE_INPUT_MB and "
            "TRACEWIPER_MAX_IMAGE_OUTPUT_MB. No logs, no telemetry, no network calls."
        )
        box = QMessageBox(self)
        box.setWindowTitle("How TraceWiper works")
        box.setIcon(QMessageBox.Icon.Information)
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.exec()

    def show_about(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle(f"About {APP_NAME}")
        box.setIcon(QMessageBox.Icon.Information)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f"{APP_NAME} {__version__}\n\n"
            "EXIF and video metadata cleaner with MP4 conversion.\n\n"
            "Originals are never modified. Outputs are verified against the documented metadata checks before saving."
        )
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.exec()

    def _shutdown_worker(self) -> None:
        for inspect_worker in list(self._inspect_workers):
            inspect_worker.cancel()
            inspect_worker.wait(8000)
        if self._worker is not None:
            self._worker.cancel()
            self._worker.wait(8000)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        for inspect_worker in list(self._inspect_workers):
            inspect_worker.cancel()
            inspect_worker.wait(8000)
        if self._worker is not None:
            self._worker.cancel()
            self._cancel_btn.setEnabled(False)
            self._progress_label.setText("Cancelling - waiting for the current file to stop...")
            # Never let Qt destroy a QThread that is still running. If a huge
            # image/verification is mid-flight, ignore this close and let the
            # user close again once the worker has stopped.
            if not self._worker.wait(8000):
                event.ignore()
                return
        super().closeEvent(event)
