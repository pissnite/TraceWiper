"""GUI integration tests using pytest-qt in offscreen mode."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QApplication, QLabel, QTextBrowser

from media_factory import (
    canaries_present,
    make_video,
    save_jpeg,
    save_png,
    save_tiff,
)
from tracewiper.core import Action, verify_image, verify_video
from tracewiper.core.metadata_policy import ITEM_DESCRIPTIONS, POLICY_ITEMS
from tracewiper.gui.main_window import MainWindow
from tracewiper.gui.theme import apply_theme
from tracewiper.gui.worker import ProcessWorker


@pytest.fixture
def window(qtbot, qapp: QApplication):
    apply_theme(qapp)
    win = MainWindow()
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()
    yield win
    if win._worker is not None:
        win._worker.cancel()
        win._worker.wait(5000)
    win.close()


def _wait_done(qtbot, window: MainWindow, timeout: int = 60000) -> None:
    qtbot.waitUntil(lambda: not window._running and window._worker is None, timeout=timeout)
    qtbot.waitUntil(lambda: window._summary_banner.isVisible(), timeout=5000)


def test_window_starts_empty_and_switches_modes(qtbot, window: MainWindow, tmp_path: Path) -> None:
    assert window._entries == []
    assert window._file_stack.currentIndex() == 0
    assert window._primary_btn.text() == "Clean files"
    assert not window._primary_btn.isEnabled()
    assert window._mode is Action.CLEAN
    assert window._clean_card.property("checked") is True
    assert window._convert_card.property("checked") is False

    qtbot.mouseClick(window._convert_card, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    assert window._mode is Action.CONVERT
    assert window._convert_card.property("checked") is True
    assert window._clean_card.property("checked") is False
    assert window._options_stack.currentIndex() == 1
    assert window._primary_btn.text() == "No videos to convert"
    assert not window._primary_btn.isEnabled()

    image = save_png(tmp_path / "photo.png")
    video = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac")
    added, unsupported = window.add_paths([str(image), str(video)])
    assert (added, unsupported) == (2, 0)
    assert window._primary_btn.text() == "Convert 1 video to MP4"
    assert window._primary_btn.isEnabled()
    assert window._file_stack.currentIndex() == 1
    assert window._table.rowCount() == 2

    qtbot.mouseClick(window._clean_card, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    assert window._mode is Action.CLEAN
    assert window._options_stack.currentIndex() == 0
    assert window._primary_btn.text() == "Clean 2 files"
    assert window._primary_btn.isEnabled()


def test_window_uses_classic_menu_and_no_offline_badge(qtbot, window: MainWindow) -> None:
    menus = [action.text().replace("&", "") for action in window.menuBar().actions()]
    assert menus == ["File", "View", "Help"]
    assert window._act_add_files.text() == "Add Files..."
    assert window._act_add_folder.text() == "Add Folder..."
    assert window._act_dark_mode.text() == "Dark Mode"
    assert window._act_dark_mode.isCheckable()
    assert window._act_metadata_policy.text() == "What gets scanned and removed..."
    label_texts = [label.text().upper() for label in window.findChildren(QLabel)]
    assert not any("OFFLINE" in text or "PRIVATE" in text for text in label_texts)
    assert "Originals are never modified" in " ".join(label.text() for label in window.findChildren(QLabel))


def test_help_metadata_policy_lists_every_field_with_description(qtbot, window: MainWindow) -> None:
    text = window.metadata_policy_text()
    assert text.startswith("WHAT TRACEWIPER LOOKS FOR AND REMOVES")
    assert "[REMOVED]" in text and "[PARTIAL]" in text and "[NOT COVERED]" in text
    assert "Every field and pattern below is listed individually." in text
    lines = text.splitlines()
    for category, items in POLICY_ITEMS.items():
        assert f"] {category} (" in text, category
        for item in dict.fromkeys(items):
            expected = f"  - {item} - {ITEM_DESCRIPTIONS[category][item]}"
            assert expected in lines, expected
    # Explicit limits must be visible, not hidden behind a generic claim.
    assert "not supported as input yet" in text
    assert "Invisible pixel watermarks" in text
    assert "Thumbs.db" in text

    dialog = window.create_metadata_policy_dialog()
    qtbot.addWidget(dialog)
    dialog.show()
    browser = dialog.findChild(QTextBrowser)
    assert browser is not None
    assert browser.toPlainText() == text
    assert dialog.windowTitle() == "What gets scanned and removed"
    dialog.close()


def test_gui_dark_mode_toggle(qtbot, window: MainWindow, tmp_path: Path) -> None:
    image = save_png(tmp_path / "photo.png")
    window.add_paths([str(image)])
    app = QApplication.instance()
    assert window._dark_mode is False
    assert not window._dark_check.isChecked()
    assert not window._act_dark_mode.isChecked()
    assert app.palette().window().color().name().lower() == "#d4d0c8"
    assert window._table.item(0, 0).foreground().color().name().lower() == "#000000"

    qtbot.mouseClick(window._dark_check, Qt.MouseButton.LeftButton)
    qtbot.wait(20)
    assert window._dark_mode is True
    assert window._dark_check.isChecked()
    assert window._act_dark_mode.isChecked()
    assert app.palette().window().color().name().lower() == "#202020"
    assert window._table.item(0, 0).foreground().color().name().lower() == "#ececec"

    # The View menu action toggles back and keeps the header checkbox in sync.
    window._act_dark_mode.trigger()
    qtbot.wait(20)
    assert window._dark_mode is False
    assert not window._dark_check.isChecked()
    assert not window._act_dark_mode.isChecked()
    assert app.palette().window().color().name().lower() == "#d4d0c8"
    assert window._table.item(0, 0).foreground().color().name().lower() == "#000000"


def test_gui_clean_batch_end_to_end(qtbot, window: MainWindow, tmp_path: Path) -> None:
    jpeg = save_jpeg(tmp_path / "photo.jpg")
    png = save_png(tmp_path / "image.png")
    video = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=True)
    originals = {p: p.read_bytes() for p in (jpeg, png, video)}
    outdir = tmp_path / "out"

    added, _ = window.add_paths([str(jpeg), str(png), str(video)])
    assert added == 3
    window.set_output_dir(outdir)
    assert window._output_edit.text() == str(outdir)
    assert window._reset_output_btn.isEnabled()
    window._deep_clean.setChecked(False)  # this test exercises the optional lossless video path

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)

    assert [e.status for e in window._entries] == ["Done", "Done", "Done"]
    for entry in window._entries:
        assert entry.output is not None and entry.output.exists()
        assert entry.output.parent == outdir
        assert entry.result is not None and entry.result.success
        assert entry.result.verification is not None and entry.result.verification.verified
        assert canaries_present(entry.output.read_bytes()) == []
        assert "Verified clean" in entry.tooltip
    assert [e.result.method for e in window._entries] == ["lossless", "lossless", "lossless"]
    # Originals untouched
    for path, data in originals.items():
        assert path.read_bytes() == data
    # Outputs independently verified
    assert verify_image(outdir / "photo_clean.jpg").verified
    assert verify_image(outdir / "image_clean.png").verified
    assert verify_video(outdir / "clip_clean.mp4").verified
    # UI state
    assert window._summary_banner.isVisible()
    assert window._summary_banner.property("state") == "success"
    assert window._summary_title.text() == "All 3 files cleaned and verified"
    assert "verified" in window._summary_detail.text().lower()
    assert window._open_folder_btn.isVisible()
    assert window._progress_bar.value() == 100
    assert window._cancel_btn.isVisible() is False
    assert window._add_files_btn.isEnabled()
    assert window._primary_btn.isEnabled()
    for row in range(3):
        assert window._table.item(row, 3).text() == "Cleaned ✓"
        assert window._table.item(row, 4).text()
    # Count label still shows 3 files
    assert "3 files" in window._count_label.text()


def test_gui_privacy_defaults_are_full_reencode(qtbot, window: MainWindow, tmp_path: Path) -> None:
    assert window._deep_clean.isChecked() is True
    assert window._force_transcode.isChecked() is True

    video = make_video(tmp_path / "clip.mov", vcodec="h264", acodec="aac", metadata=True)
    window.add_paths([str(video)])
    outdir = tmp_path / "clean"
    window.set_output_dir(outdir)

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)
    clean_entry = window._entries[0]
    assert clean_entry.status == "Done"
    assert clean_entry.result is not None and clean_entry.result.method == "deep"
    assert clean_entry.output == outdir / "clip_clean.mp4"
    assert clean_entry.result.verification is not None
    assert clean_entry.result.verification.checks["mp4_metadata_boxes_clean"] is True

    qtbot.mouseClick(window._convert_card, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    convdir = tmp_path / "convert"
    window.set_output_dir(convdir)
    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)
    convert_entry = window._entries[0]
    assert convert_entry.status == "Done"
    assert convert_entry.result is not None
    assert convert_entry.result.method == "transcode"
    assert convert_entry.result.fallback_reason is None
    assert convert_entry.output == convdir / "clip_converted.mp4"
    assert convert_entry.result.verification is not None and convert_entry.result.verification.verified
    assert canaries_present(convert_entry.output.read_bytes(), include=[b"Lavc", b"Lavf", b"x264", b"FFmpeg"]) == []


def test_gui_convert_mode_skips_images_and_converts_videos(qtbot, window: MainWindow, tmp_path: Path) -> None:
    image = save_png(tmp_path / "photo.png")
    video = make_video(tmp_path / "clip.webm", vcodec="vp9", acodec="opus", metadata=True)
    outdir = tmp_path / "out"
    window.add_paths([str(image), str(video)])
    qtbot.mouseClick(window._convert_card, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    window.set_output_dir(outdir)
    assert window._primary_btn.text() == "Convert 1 video to MP4"

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)

    image_entry, video_entry = window._entries
    assert image_entry.status == "Skipped"
    assert image_entry.output is None
    assert "not converted" in image_entry.detail.lower()
    assert video_entry.status == "Done"
    assert video_entry.result is not None and video_entry.result.method == "transcode"
    assert video_entry.output == outdir / "clip_converted.mp4"
    assert video_entry.output.exists()
    assert verify_video(video_entry.output).verified
    assert canaries_present(video_entry.output.read_bytes()) == []
    assert window._table.item(0, 3).text() == "Skipped"
    assert window._table.item(1, 3).text() == "Converted ✓"
    assert window._summary_banner.property("state") == "success"
    assert window._summary_title.text() == "1 file converted and verified clean"
    assert "1 image skipped" in window._summary_detail.text()
    assert "transcoded" in window._summary_detail.text()
    assert window._open_folder_btn.isVisible()
    # The image was never modified
    assert Image.open(image).size == (160, 120)


def test_gui_deep_clean_checkbox_is_used(qtbot, window: MainWindow, tmp_path: Path) -> None:
    video = make_video(tmp_path / "clip.mp4", vcodec="h264", acodec="aac", metadata=True)
    outdir = tmp_path / "out"
    window.add_paths([str(video)])
    window.set_output_dir(outdir)
    window._deep_clean.setChecked(True)

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)

    entry = window._entries[0]
    assert entry.status == "Done"
    assert entry.result is not None and entry.result.method == "deep"
    assert entry.output == outdir / "clip_clean.mp4"
    assert entry.result.verification is not None and entry.result.verification.verified
    assert canaries_present(entry.output.read_bytes(), include=[b"Lavc", b"Lavf", b"x264"]) == []
    assert "deep-cleaned" in window._summary_detail.text()
    assert window._deep_clean.isEnabled()


def test_gui_force_transcode_option_for_convert(qtbot, window: MainWindow, tmp_path: Path) -> None:
    video = make_video(tmp_path / "clip.mov", vcodec="h264", acodec="aac", metadata=True)
    outdir = tmp_path / "out"
    window.add_paths([str(video)])
    qtbot.mouseClick(window._convert_card, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    window.set_output_dir(outdir)
    window._force_transcode.setChecked(True)

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)

    entry = window._entries[0]
    assert entry.status == "Done"
    assert entry.result is not None and entry.result.method == "transcode"
    assert entry.output == outdir / "clip_converted.mp4"
    assert entry.result.verification is not None and entry.result.verification.verified
    assert canaries_present(entry.output.read_bytes(), include=[b"Lavc", b"Lavf", b"x264"]) == []
    assert "transcoded" in window._summary_detail.text()
    assert "1 smart remux" not in window._summary_detail.text()
    assert window._summary_title.text() == "1 file converted and verified clean"


def test_gui_shows_failure_but_finishes_valid_files(qtbot, window: MainWindow, tmp_path: Path) -> None:
    good = save_png(tmp_path / "good.png")
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"this is not a video")
    outdir = tmp_path / "out"
    window.add_paths([str(good), str(bad)])
    window.set_output_dir(outdir)

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)

    good_entry, bad_entry = window._entries
    assert good_entry.status == "Done"
    assert bad_entry.status == "Failed"
    assert bad_entry.output is None
    assert bad_entry.detail
    assert "Could not read" in bad_entry.detail or "Could not read" in bad_entry.tooltip
    assert window._table.item(0, 3).text() == "Cleaned ✓"
    assert window._table.item(1, 3).text() == "Failed"
    assert window._summary_banner.property("state") == "warning"
    assert "1 problem" in window._summary_title.text()
    assert "1 verified clean" in window._summary_detail.text()
    assert "1 failed" in window._summary_detail.text()
    assert (outdir / "good_clean.png").exists()
    assert not list(outdir.glob("bad*"))


def test_gui_summary_distinguishes_reencoded_images_from_lossless(qtbot, window: MainWindow, tmp_path: Path) -> None:
    tiff = save_tiff(tmp_path / "scan.tif")
    png = save_png(tmp_path / "plain.png")
    outdir = tmp_path / "out"
    window.add_paths([str(tiff), str(png)])
    window.set_output_dir(outdir)

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)

    methods = sorted(entry.result.method for entry in window._entries)
    assert methods == ["lossless", "reencoded"]
    detail = window._summary_detail.text()
    assert "1 lossless" in detail
    assert "1 re-encoded" in detail
    assert "without re-encoding" not in detail
    assert window._summary_title.text() == "All 2 files cleaned and verified"


def test_gui_default_output_is_next_to_source(qtbot, window: MainWindow, tmp_path: Path) -> None:
    source = save_png(tmp_path / "photo.png")
    window.add_paths([str(source)])
    assert window._output_edit.placeholderText() == "Same folder as each source file"

    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)

    entry = window._entries[0]
    assert entry.status == "Done"
    assert entry.output == tmp_path / "photo_clean.png"
    assert entry.output.exists()
    assert window._last_output_dir == tmp_path
    assert window._open_folder_btn.isVisible()


def test_gui_add_folder_remove_clear_and_notices(qtbot, window: MainWindow, tmp_path: Path) -> None:
    folder = tmp_path / "album"
    nested = folder / "nested"
    nested.mkdir(parents=True)
    image = save_png(folder / "a.png")
    make_video(folder / "b.mp4", vcodec="h264", acodec="aac", metadata=False)
    save_jpeg(nested / "c.jpg")
    save_png(folder / ".hidden.png")  # hidden files are skipped in folder scans
    save_png(folder / "a_clean.png")  # generated output with a source sibling is skipped
    save_png(folder / "legit_clean.png")  # legitimate file with no source sibling is kept
    (folder / "notes.txt").write_text("not media")

    added, unsupported = window.add_paths([str(folder)])
    assert (added, unsupported) == (4, 1)
    assert len(window._entries) == 4
    assert window._table.rowCount() == 4
    assert "4 files" in window._count_label.text()
    assert "1 unsupported skipped" in window._count_label.text()
    assert "1 previous output(s) skipped" in window._count_label.text()

    window._table.selectRow(0)
    QApplication.processEvents()
    assert window._remove_btn.isEnabled()
    qtbot.mouseClick(window._remove_btn, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    assert len(window._entries) == 3
    assert window._table.rowCount() == 3
    assert window._count_label.text().startswith("3 files")

    existing = window._entries[0].path
    added, unsupported = window.add_paths([str(existing)])
    assert (added, unsupported) == (0, 0)
    assert "1 already added" in window._count_label.text()

    added, unsupported = window.add_paths([str(tmp_path / "missing.png")])
    assert (added, unsupported) == (0, 1)
    assert "1 unsupported skipped" in window._count_label.text()
    assert len(window._entries) == 3

    qtbot.mouseClick(window._clear_btn, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    assert window._entries == []
    assert window._table.rowCount() == 0
    assert window._file_stack.currentIndex() == 0
    assert window._count_label.text() == "0 files"
    assert window._primary_btn.text() == "Clean files"
    assert not window._primary_btn.isEnabled()
    assert not window._clear_btn.isEnabled()
    assert not window._summary_banner.isVisible()


def test_gui_output_folder_reset(qtbot, window: MainWindow, tmp_path: Path) -> None:
    window.set_output_dir(tmp_path / "out")
    assert window._output_dir == tmp_path / "out"
    assert window._output_edit.text() == str(tmp_path / "out")
    assert window._reset_output_btn.isEnabled()
    qtbot.mouseClick(window._reset_output_btn, Qt.MouseButton.LeftButton)
    qtbot.wait(10)
    assert window._output_dir is None
    assert window._output_edit.text() == ""
    assert not window._reset_output_btn.isEnabled()


def test_gui_drag_and_drop_handlers(qtbot, window: MainWindow, tmp_path: Path) -> None:
    first = save_png(tmp_path / "drop1.png")
    second = save_jpeg(tmp_path / "drop2.jpg")

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(first))])
    event = QDropEvent(
        QPointF(20, 20),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.dropEvent(event)
    assert len(window._entries) == 1
    assert window._entries[0].path == first

    mime2 = QMimeData()
    mime2.setUrls([QUrl.fromLocalFile(str(second))])
    event2 = QDropEvent(
        QPointF(20, 20),
        Qt.DropAction.CopyAction,
        mime2,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window._drop_zone.dropEvent(event2)
    assert len(window._entries) == 2
    assert window._entries[1].path == second


def test_worker_cancel_marks_all_remaining_canceled(qtbot, tmp_path: Path) -> None:
    first = save_png(tmp_path / "one.png")
    second = make_video(tmp_path / "two.mp4", vcodec="h264", acodec="aac", metadata=False)
    outdir = tmp_path / "out"
    worker = ProcessWorker([(0, first), (1, second)], Action.CLEAN, outdir, False)
    worker.cancel_event.set()
    with qtbot.waitSignal(worker.batchFinished, timeout=10000) as blocker:
        worker.start()
    results = blocker.args[0]
    assert len(results) == 2
    assert all(result.canceled for result in results)
    assert all(result.output is None for result in results)
    worker.wait(5000)
    assert not outdir.exists() or list(outdir.iterdir()) == []


def test_gui_double_click_opens_output_file(qtbot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tracewiper.gui import main_window as mw

    opened: list[str] = []

    class FakeDesktopServices:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(url.toLocalFile())
            return True

    monkeypatch.setattr(mw, "QDesktopServices", FakeDesktopServices)
    source = save_png(tmp_path / "photo.png")
    window.add_paths([str(source)])
    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)
    entry = window._entries[0]
    assert entry.output is not None
    window._on_cell_double_clicked(0, 0)
    assert opened == [str(entry.output)]


def test_gui_folder_scan_ignores_symlinks_and_reports_scan_errors(
    qtbot, window: MainWindow, tmp_path: Path
) -> None:
    folder = tmp_path / "album"
    folder.mkdir()
    real = save_png(folder / "real.png")
    (folder / "link.png").symlink_to(real)
    added, unsupported = window.add_paths([str(folder)])
    assert added == 1
    assert unsupported == 1
    assert [entry.path.name for entry in window._entries] == ["real.png"]


def test_gui_folder_scan_cap_reports_issue(qtbot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tracewiper.gui import main_window as mw

    monkeypatch.setattr(mw, "MAX_FOLDER_FILES", 1)
    folder = tmp_path / "many"
    folder.mkdir()
    save_png(folder / "a.png")
    save_png(folder / "b.png")
    added, unsupported = window.add_paths([str(folder)])
    assert added == 1
    assert "scan issue" in window._count_label.text()


def _inspector_dialog(qtbot, window: MainWindow):
    qtbot.waitUntil(
        lambda: window._inspect_dialog is not None and window._inspect_dialog.comparison is not None,
        timeout=20000,
    )
    dialog = window._inspect_dialog
    qtbot.waitUntil(lambda: window._inspect_worker is None, timeout=10000)
    return dialog


def _close_inspector(qtbot, window: MainWindow, dialog) -> None:
    dialog.close()
    qtbot.waitUntil(lambda: window._inspect_worker is None, timeout=10000)
    QApplication.processEvents()


def test_gui_inspect_button_state_and_before_clean_dialog(qtbot, window: MainWindow, tmp_path: Path) -> None:
    assert not window._inspect_btn.isEnabled()
    assert not window._act_inspect.isEnabled()
    jpeg = save_jpeg(tmp_path / "photo.jpg")
    png = save_png(tmp_path / "image.png")
    window.add_paths([str(jpeg), str(png)])
    window._table.selectRow(0)
    QApplication.processEvents()
    assert window._inspect_btn.isEnabled()
    assert window._act_inspect.isEnabled()

    window._table.selectAll()
    QApplication.processEvents()
    assert not window._inspect_btn.isEnabled()
    assert not window._act_inspect.isEnabled()

    window._table.selectRow(0)
    QApplication.processEvents()
    qtbot.mouseClick(window._inspect_btn, Qt.MouseButton.LeftButton)
    dialog = _inspector_dialog(qtbot, window)
    assert dialog.isVisible()
    comparison = dialog.comparison
    assert comparison.error is None
    assert comparison.output_requested is False
    assert comparison.after is None
    assert comparison.before_count > 0
    assert comparison.removed_count == 0
    assert comparison.rows and all(row.status == "Present" for row in comparison.rows)
    assert "metadata field(s) found" in dialog._summary_title.text()
    assert "not been cleaned yet" in dialog._summary_detail.text()
    assert dialog._gps_frame.isVisible()
    assert "12.582222" in dialog._gps_label.text()
    assert dialog._copy_btn.isEnabled()
    assert dialog._tree.topLevelItemCount() >= 1
    assert "GPS location" in dialog._tree.topLevelItem(0).text(0)
    _close_inspector(qtbot, window, dialog)


def test_gui_inspector_after_clean_shows_removed_diff_map_and_copy(
    qtbot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracewiper.gui import inspector_dialog as inspector_mod

    opened: list[str] = []

    class FakeDesktopServices:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(url.toString())
            return True

    monkeypatch.setattr(inspector_mod, "QDesktopServices", FakeDesktopServices)
    source = save_jpeg(tmp_path / "photo.jpg")
    outdir = tmp_path / "out"
    window.add_paths([str(source)])
    window.set_output_dir(outdir)
    qtbot.mouseClick(window._primary_btn, Qt.MouseButton.LeftButton)
    _wait_done(qtbot, window)
    assert window._entries[0].status == "Done"

    window._table.selectRow(0)
    QApplication.processEvents()
    qtbot.mouseClick(window._inspect_btn, Qt.MouseButton.LeftButton)
    dialog = _inspector_dialog(qtbot, window)
    comparison = dialog.comparison
    assert comparison.error is None
    assert comparison.output_requested is True
    assert comparison.after_count == 0
    assert comparison.remaining_count == 0
    assert comparison.removed_count == comparison.before_count
    assert "removed" in dialog._summary_title.text().lower()
    assert "TraceWiper verification passed" in dialog._summary_detail.text()
    assert "GPS in source" in dialog._gps_label.text()
    assert "still present" not in dialog._gps_label.text()
    statuses = []
    for i in range(dialog._tree.topLevelItemCount()):
        category_item = dialog._tree.topLevelItem(i)
        for j in range(category_item.childCount()):
            statuses.append(category_item.child(j).text(3))
    assert statuses and set(statuses) == {"Removed"}

    dialog._copy_gps_btn.click()
    assert QApplication.clipboard().text() == "12.582222, 45.101944"
    assert "copied" in dialog._status_label.text().lower()

    dialog._map_btn.click()
    assert len(opened) == 1
    assert opened[0].startswith("https://www.openstreetmap.org/?mlat=12.582222&mlon=45.101944")
    assert "#map=15/12.582222/45.101944" in opened[0]

    dialog._copy_btn.click()
    report_text = QApplication.clipboard().text()
    assert "TraceWiper metadata report" in report_text
    assert "Removed:" in report_text
    assert "CanaryMake" in report_text
    _close_inspector(qtbot, window, dialog)


def test_gui_inspector_plain_text_values_and_error_state(
    qtbot, window: MainWindow, tmp_path: Path
) -> None:
    from PIL import PngImagePlugin

    source = tmp_path / "markup.png"
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "<b>not html</b>")
    Image.new("RGB", (32, 24), (1, 2, 3)).save(source, format="PNG", pnginfo=info)
    window.add_paths([str(source)])
    window._table.selectRow(0)
    QApplication.processEvents()
    window.inspect_selected()
    dialog = _inspector_dialog(qtbot, window)
    assert dialog._summary_title.textFormat() == Qt.TextFormat.PlainText
    assert dialog._summary_detail.textFormat() == Qt.TextFormat.PlainText
    assert dialog._path_label.textFormat() == Qt.TextFormat.PlainText
    values = []
    for i in range(dialog._tree.topLevelItemCount()):
        category_item = dialog._tree.topLevelItem(i)
        for j in range(category_item.childCount()):
            values.append(category_item.child(j).text(1))
    assert "<b>not html</b>" in values
    tooltips = []
    for i in range(dialog._tree.topLevelItemCount()):
        category_item = dialog._tree.topLevelItem(i)
        for j in range(category_item.childCount()):
            tooltips.append(category_item.child(j).toolTip(1))
    assert any("&lt;b&gt;not html&lt;/b&gt;" in tooltip for tooltip in tooltips)
    _close_inspector(qtbot, window, dialog)

    source.unlink()
    window._table.selectRow(0)
    QApplication.processEvents()
    window.inspect_selected()
    error_dialog = _inspector_dialog(qtbot, window)
    assert error_dialog.comparison.error is not None
    assert "Could not inspect" in error_dialog._summary_title.text()
    assert error_dialog._copy_btn.isEnabled()
    _close_inspector(qtbot, window, error_dialog)


def test_gui_inspector_closed_while_loading_cleans_up_worker(
    qtbot, window: MainWindow, tmp_path: Path
) -> None:
    source = save_png(tmp_path / "photo.png")
    window.add_paths([str(source)])
    window._table.selectRow(0)
    QApplication.processEvents()
    window.inspect_selected()
    dialog = window._inspect_dialog
    assert dialog is not None
    dialog.close()
    QApplication.processEvents()
    qtbot.waitUntil(lambda: window._inspect_worker is None, timeout=10000)
    assert window._inspect_dialog is None
