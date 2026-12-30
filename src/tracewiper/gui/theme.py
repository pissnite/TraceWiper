"""Windows Classic inspired theme for TraceWiper's Qt GUI (light and dark)."""

from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette
from PySide6.QtWidgets import QApplication

from .resources import resource_path

# Classic Windows 2000 / Classic theme, light.
LIGHT: dict[str, str] = {
    "bg": "#d4d0c8",
    "panel": "#ffffff",
    "field": "#ffffff",
    "text": "#000000",
    "title_text": "#000000",
    "subtitle_text": "#303030",
    "muted": "#303030",
    "raised": "#d4d0c8",
    "raised_hover": "#dedbd5",
    "pressed": "#c8c4bc",
    "menu_bg": "#d4d0c8",
    "bevel_light": "#ffffff",
    "bevel_dark": "#404040",
    "sunken_tl": "#808080",
    "etched_dark": "#808080",
    "etched_light": "#ffffff",
    "selected_bg": "#cce4ff",
    "selected_text": "#000000",
    "accent": "#000080",
    "accent_text": "#ffffff",
    "progress": "#000080",
    "tooltip_bg": "#ffffe1",
    "tooltip_text": "#000000",
    "menu_border": "#000000",
    "disabled_text": "#808080",
    "table_alt": "#f5f5f5",
    "gridline": "#c0c0c0",
    "scroll_track": "#f0f0f0",
    "scroll_border": "#a0a0a0",
    "drop_active": "#e8f0ff",
    "strong_border": "#000000",
    "summary_bg": "#ffffff",
    "summary_detail": "#202020",
    "summary_success": "#008000",
    "summary_warning": "#b8860b",
    "summary_error": "#c00000",
    "check_icon": "check.png",
    "status_ready": "#303030",
    "status_processing": "#000080",
    "status_done": "#006400",
    "status_skipped": "#8a6d00",
    "status_failed": "#b00000",
    "status_cancelled": "#606060",
    "kind_image": "#000080",
    "kind_video": "#404040",
    "detail_failed": "#b00000",
    "detail_processing": "#000080",
}

# Classic beveled controls in a dark, high-contrast palette.
DARK: dict[str, str] = {
    "bg": "#202020",
    "panel": "#2b2b2b",
    "field": "#151515",
    "text": "#ececec",
    "title_text": "#f5f5f5",
    "subtitle_text": "#b9b9b9",
    "muted": "#b9b9b9",
    "raised": "#343434",
    "raised_hover": "#404040",
    "pressed": "#2a2a2a",
    "menu_bg": "#2b2b2b",
    "bevel_light": "#6e6e6e",
    "bevel_dark": "#0b0b0b",
    "sunken_tl": "#0b0b0b",
    "etched_dark": "#0b0b0b",
    "etched_light": "#6e6e6e",
    "selected_bg": "#2f5fa8",
    "selected_text": "#ffffff",
    "accent": "#2f5fa8",
    "accent_text": "#ffffff",
    "progress": "#4f8cff",
    "tooltip_bg": "#2b2b2b",
    "tooltip_text": "#f0f0f0",
    "menu_border": "#6e6e6e",
    "disabled_text": "#7a7a7a",
    "table_alt": "#262626",
    "gridline": "#0b0b0b",
    "scroll_track": "#1a1a1a",
    "scroll_border": "#0b0b0b",
    "drop_active": "#1c2f4a",
    "strong_border": "#e0e0e0",
    "summary_bg": "#2b2b2b",
    "summary_detail": "#d0d0d0",
    "summary_success": "#5fd38d",
    "summary_warning": "#e5c07b",
    "summary_error": "#ff6b6b",
    "check_icon": "check-light.png",
    "status_ready": "#d0d0d0",
    "status_processing": "#8ab4ff",
    "status_done": "#5fd38d",
    "status_skipped": "#e5c07b",
    "status_failed": "#ff6b6b",
    "status_cancelled": "#b0b0b0",
    "kind_image": "#8ab4ff",
    "kind_video": "#d0d0d0",
    "detail_failed": "#ff6b6b",
    "detail_processing": "#8ab4ff",
}


def theme_tokens(dark: bool = False) -> dict[str, str]:
    """Return the palette tokens for the light or dark classic theme."""
    return dict(DARK if dark else LIGHT)


QSS_TEMPLATE = """
QWidget {
    font-family: "Tahoma", "Liberation Sans", "DejaVu Sans";
    font-size: 12px;
    color: @text@;
}
QMainWindow, QWidget#root {
    background-color: @bg@;
}
QToolTip {
    background-color: @tooltip_bg@;
    color: @tooltip_text@;
    border: 1px solid @menu_border@;
    padding: 3px 5px;
}

/* ---------- Menu bar ---------- */
QMenuBar {
    background-color: @bg@;
    color: @text@;
    border-bottom: 1px solid @etched_dark@;
    padding: 1px 2px;
}
QMenuBar::item {
    background: transparent;
    padding: 4px 9px;
    color: @text@;
}
QMenuBar::item:selected, QMenuBar::item:pressed {
    background-color: @accent@;
    color: @accent_text@;
}
QMenu {
    background-color: @menu_bg@;
    color: @text@;
    border: 1px solid @menu_border@;
    padding: 2px 0px;
}
QMenu::item {
    background: transparent;
    padding: 4px 26px 4px 22px;
    color: @text@;
}
QMenu::item:selected {
    background-color: @accent@;
    color: @accent_text@;
}
QMenu::item:disabled {
    color: @disabled_text@;
}
QMenu::separator {
    height: 2px;
    background-color: @etched_dark@;
    border-bottom: 1px solid @etched_light@;
    margin: 3px 4px;
}

/* ---------- Dialogs ---------- */
QDialog {
    background-color: @bg@;
}
QTextBrowser {
    background-color: @field@;
    color: @text@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
    padding: 8px;
    selection-background-color: @accent@;
    selection-color: @accent_text@;
    font-family: "DejaVu Sans Mono", "Liberation Mono", monospace;
    font-size: 11px;
}

/* ---------- Header ---------- */
QLabel#appTitle {
    font-size: 18px;
    font-weight: 700;
    color: @title_text@;
}
QLabel#appSubtitle {
    font-size: 11px;
    color: @subtitle_text@;
}
QFrame#etchedRule {
    background-color: @etched_dark@;
    border: none;
    border-bottom: 1px solid @etched_light@;
    min-height: 2px;
    max-height: 2px;
}
QLabel#sectionTitle {
    font-size: 12px;
    font-weight: 700;
    color: @title_text@;
}
QLabel#mutedLabel {
    color: @subtitle_text@;
    font-size: 11px;
}
QLabel#countLabel {
    color: @subtitle_text@;
    font-size: 11px;
}
QLabel#footerLabel {
    color: @subtitle_text@;
    font-size: 11px;
}

/* ---------- Panels / drop zone ---------- */
QFrame#panel {
    background-color: @field@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
}
QFrame#dropZone {
    background-color: @field@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
}
QFrame#dropZone[dragActive="true"] {
    background-color: @drop_active@;
    border-top-color: @progress@;
    border-left-color: @progress@;
}
QLabel#dropTitle {
    font-size: 12px;
    font-weight: 700;
    color: @title_text@;
}
QLabel#dropSubtitle {
    font-size: 11px;
    color: @subtitle_text@;
}

/* ---------- Classic 3D buttons ---------- */
QPushButton {
    background-color: @raised@;
    color: @text@;
    border-top: 1px solid @bevel_light@;
    border-left: 1px solid @bevel_light@;
    border-right: 1px solid @bevel_dark@;
    border-bottom: 1px solid @bevel_dark@;
    border-radius: 0px;
    padding: 4px 12px;
    min-height: 20px;
    font-weight: 400;
}
QPushButton:hover {
    background-color: @raised_hover@;
}
QPushButton:pressed {
    border-top: 1px solid @bevel_dark@;
    border-left: 1px solid @bevel_dark@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    padding-top: 5px;
    padding-left: 13px;
    padding-right: 11px;
    padding-bottom: 3px;
}
QPushButton:disabled {
    color: @disabled_text@;
}
QPushButton#primaryButton {
    background-color: @raised@;
    color: @text@;
    font-size: 12px;
    font-weight: 700;
    border: 2px solid @strong_border@;
    border-radius: 0px;
    padding: 4px 18px;
    min-height: 22px;
}
QPushButton#primaryButton:hover {
    background-color: @raised_hover@;
}
QPushButton#primaryButton:pressed {
    border: 2px solid @strong_border@;
    padding-top: 5px;
    padding-left: 19px;
    padding-right: 17px;
    padding-bottom: 3px;
}
QPushButton#primaryButton:disabled {
    color: @disabled_text@;
    border-color: @disabled_text@;
}
QPushButton#cancelButton {
    background-color: @raised@;
    color: @text@;
}

/* ---------- Mode selector panels ---------- */
QFrame#modeCard {
    background-color: @raised@;
    border-top: 1px solid @bevel_light@;
    border-left: 1px solid @bevel_light@;
    border-right: 1px solid @bevel_dark@;
    border-bottom: 1px solid @bevel_dark@;
    border-radius: 0px;
}
QFrame#modeCard:hover {
    background-color: @raised_hover@;
}
QFrame#modeCard[checked="true"] {
    background-color: @field@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
}
QFrame#modeCard:disabled {
    background-color: @bg@;
}
QLabel#modeTitle {
    font-size: 12px;
    font-weight: 700;
    color: @title_text@;
}
QLabel#modeDescription {
    font-size: 11px;
    color: @subtitle_text@;
}
QLabel#modeIndicator {
    font-size: 15px;
    color: @subtitle_text@;
}
QLabel#modeIndicator[checked="true"] {
    color: @progress@;
}

/* ---------- Inputs ---------- */
QLineEdit {
    background-color: @field@;
    color: @text@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
    padding: 4px 6px;
    selection-background-color: @accent@;
    selection-color: @accent_text@;
}
QLineEdit:disabled {
    background-color: @bg@;
    color: @disabled_text@;
}
QCheckBox {
    spacing: 6px;
    color: @text@;
    font-weight: 400;
}
QCheckBox:disabled {
    color: @disabled_text@;
}
QCheckBox::indicator {
    width: 13px;
    height: 13px;
    background-color: @field@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
}
QCheckBox::indicator:hover {
    border-top-color: @progress@;
    border-left-color: @progress@;
}
QCheckBox::indicator:checked {
    image: url("@check_icon_path@");
}
QCheckBox::indicator:disabled {
    background-color: @bg@;
}

/* ---------- List view / table ---------- */
QTableWidget, QTreeWidget {
    background-color: @field@;
    alternate-background-color: @table_alt@;
    color: @text@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
    gridline-color: @gridline@;
    selection-background-color: @selected_bg@;
    selection-color: @selected_text@;
    outline: none;
}
QTableWidget::item, QTreeWidget::item {
    padding: 3px 6px;
    border: none;
}
QHeaderView::section {
    background-color: @raised@;
    color: @text@;
    border-top: 1px solid @bevel_light@;
    border-left: 1px solid @bevel_light@;
    border-right: 1px solid @bevel_dark@;
    border-bottom: 1px solid @bevel_dark@;
    border-radius: 0px;
    padding: 4px 6px;
    font-size: 11px;
    font-weight: 700;
}
QTableCornerButton::section {
    background-color: @raised@;
    border-top: 1px solid @bevel_light@;
    border-left: 1px solid @bevel_light@;
    border-right: 1px solid @bevel_dark@;
    border-bottom: 1px solid @bevel_dark@;
}

/* ---------- Progress bar ---------- */
QProgressBar {
    background-color: @field@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
    min-height: 14px;
    max-height: 14px;
    text-align: center;
    color: transparent;
}
QProgressBar::chunk {
    background-color: @progress@;
    border-radius: 0px;
}

/* ---------- Summary message panel ---------- */
QFrame#summaryBanner {
    background-color: @summary_bg@;
    border-top: 1px solid @sunken_tl@;
    border-left: 1px solid @sunken_tl@;
    border-right: 1px solid @bevel_light@;
    border-bottom: 1px solid @bevel_light@;
    border-radius: 0px;
}
QLabel#summaryIcon {
    font-size: 20px;
    font-weight: 700;
    color: @progress@;
}
QLabel#summaryIcon[state="success"] {
    color: @summary_success@;
}
QLabel#summaryIcon[state="warning"] {
    color: @summary_warning@;
}
QLabel#summaryIcon[state="error"] {
    color: @summary_error@;
}
QLabel#summaryTitle {
    font-size: 12px;
    font-weight: 700;
    color: @title_text@;
}
QLabel#summaryDetail {
    font-size: 11px;
    color: @summary_detail@;
}

/* ---------- Scrollbars ---------- */
QScrollBar:vertical {
    background-color: @scroll_track@;
    width: 16px;
    margin: 0px;
    border-left: 1px solid @scroll_border@;
}
QScrollBar::handle:vertical {
    background-color: @raised@;
    border-top: 1px solid @bevel_light@;
    border-left: 1px solid @bevel_light@;
    border-right: 1px solid @bevel_dark@;
    border-bottom: 1px solid @bevel_dark@;
    min-height: 24px;
    margin: 1px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background-color: @scroll_track@;
}
QScrollBar:horizontal {
    background-color: @scroll_track@;
    height: 16px;
    margin: 0px;
    border-top: 1px solid @scroll_border@;
}
QScrollBar::handle:horizontal {
    background-color: @raised@;
    border-top: 1px solid @bevel_light@;
    border-left: 1px solid @bevel_light@;
    border-right: 1px solid @bevel_dark@;
    border-bottom: 1px solid @bevel_dark@;
    min-width: 24px;
    margin: 1px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background-color: @scroll_track@;
}
"""


def apply_theme(app: QApplication, dark: bool = False) -> None:
    """Apply the classic Windows look: gray (or dark) bevels, fields, navy/blue selection."""
    app.setStyle("Fusion")
    tokens = theme_tokens(dark)

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(tokens["bg"]))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(tokens["text"]))
    palette.setColor(QPalette.ColorRole.Base, QColor(tokens["field"]))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(tokens["table_alt"]))
    palette.setColor(QPalette.ColorRole.Text, QColor(tokens["text"]))
    palette.setColor(QPalette.ColorRole.Button, QColor(tokens["raised"]))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(tokens["text"]))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(tokens["accent"]))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(tokens["accent_text"]))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(tokens["tooltip_bg"]))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(tokens["tooltip_text"]))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(tokens["disabled_text"]))
    palette.setColor(QPalette.ColorRole.Mid, QColor(tokens["sunken_tl"]))
    palette.setColor(QPalette.ColorRole.Dark, QColor(tokens["bevel_dark"]))
    palette.setColor(QPalette.ColorRole.Light, QColor(tokens["bevel_light"]))
    palette.setColor(QPalette.ColorRole.Midlight, QColor(tokens["raised_hover"]))
    palette.setColor(QPalette.ColorRole.Shadow, QColor(tokens["bevel_dark"]))
    palette.setColor(QPalette.ColorRole.Link, QColor(tokens["progress"]))
    app.setPalette(palette)

    families = set(QFontDatabase.families())
    for family in ("Tahoma", "Liberation Sans", "DejaVu Sans"):
        if family in families:
            font = QFont(family)
            break
    else:
        font = QFont()
    font.setPointSize(9)
    app.setFont(font)

    values = dict(tokens)
    values["check_icon_path"] = str(resource_path(tokens["check_icon"])).replace("\\", "/")
    qss = QSS_TEMPLATE
    for key, value in values.items():
        qss = qss.replace(f"@{key}@", value)
    app.setStyleSheet(qss)
