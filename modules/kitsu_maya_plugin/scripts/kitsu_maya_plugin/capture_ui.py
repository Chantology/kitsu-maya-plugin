"""The Publish Capture dialog for the Qt-based plugins (Nuke, Maya, Houdini).

Host-agnostic and meant to be copied unchanged into every Qt plugin: the
DCC-specific part (what the scene's defaults are, how a frame is
rendered) lives in that plugin's publish_capture.py and its host adapter.
It mirrors the Blender pilot's dialog:

    Status / Comment
    Frames [start] [end] [reset to scene range]
    info box: camera, resolution + fps, color, audio, encoder
    [ ] Create burn-ins
    Output file name, and a warning when this version already exists

"Capture & Publish" asks before overwriting an existing local file or
Kitsu preview, then the same dialog switches to a progress page (current
step, progress bar, Cancel) that drives a capture_job.CaptureJob from a
QTimer, so the DCC's UI keeps redrawing between frames. It ends on a
result page (published / failed, plus any warnings).

`info` is a plain dict the plugin fills in before showing the dialog:

    filename           capture file name without extension
    output_path        full path of the .mp4
    revision           int or None
    first_frame        scene range start (also the "reset" value)
    last_frame         scene range end
    camera             camera name, or "" for the viewport/viewer
    source             optional: replaces the whole camera line, for a
                       DCC without cameras (Nuke: "Viewer: Grade1")
    width, height, fps the capture's resolution and frame rate
    color              color management description, or ""
    audio              audio description (e.g. "1 source"), or "" for none
    encoder            e.g. "ffmpeg", "Houdini ffmpeg (hffmpeg)",
                       "Nuke Write node"
    encoder_note       optional extra line about the encoder, or ""
    existing_previews  Kitsu preview dicts already on this revision
    existing_error     str when Kitsu could not be checked, else None

`start_job(options)` is called with {"status", "comment", "first_frame",
"last_frame", "burnins", "replace"} ("replace" is the preview list to
delete, empty unless the artist confirmed overwriting) and must return a
started-but-not-ticked capture_job.CaptureJob. After the dialog closes,
`dialog.job` is that job (or None if it never started).
"""

import os
import subprocess
import sys

from .qt import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTextEdit,
    QTimer,
    QVBoxLayout,
    QWidget,
)

_FRAME_LIMIT = 10_000_000
_PROGRESS_STEPS = 1000


def _open_folder(folder):
    if sys.platform == "win32":
        os.startfile(folder)  # noqa: S606 - a local folder the plugin wrote
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder])
    else:
        subprocess.Popen(["xdg-open", folder])


class CaptureDialog(QDialog):
    def __init__(self, info, statuses, start_job, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Publish Capture")
        self.setMinimumWidth(460)
        self.info = info
        self.job = None
        self._start_job = start_job
        self._timer = QTimer(self)
        self._timer.setInterval(10)
        self._timer.timeout.connect(self._tick)

        self._pages = QStackedWidget()
        self._pages.addWidget(self._build_options(statuses))
        self._pages.addWidget(self._build_progress())
        self._pages.addWidget(self._build_result())
        layout = QVBoxLayout(self)
        layout.addWidget(self._pages)

    # -- pages ---------------------------------------------------------------

    def _build_options(self, statuses):
        info = self.info
        page = QWidget()
        layout = QVBoxLayout(page)

        form = QFormLayout()
        self.status_combo = QComboBox()
        for status in statuses:
            self.status_combo.addItem(status.get("name") or status.get("short_name") or "?", status)
        form.addRow("Status", self.status_combo)
        self.comment_edit = QTextEdit()
        self.comment_edit.setPlaceholderText("Comment")
        self.comment_edit.setFixedHeight(70)
        form.addRow("Comment", self.comment_edit)

        frames = QHBoxLayout()
        self.start_spin = QSpinBox()
        self.end_spin = QSpinBox()
        for spin in (self.start_spin, self.end_spin):
            spin.setRange(-_FRAME_LIMIT, _FRAME_LIMIT)
        frames.addWidget(QLabel("Start"))
        frames.addWidget(self.start_spin)
        frames.addWidget(QLabel("End"))
        frames.addWidget(self.end_spin)
        reset = QPushButton("Scene Range")
        reset.setToolTip("Use the scene's own frame range again")
        reset.clicked.connect(self._reset_range)
        frames.addWidget(reset)
        form.addRow("Frames", frames)
        layout.addLayout(form)
        self._reset_range()

        box = QGroupBox("Capture")
        box_layout = QVBoxLayout(box)
        camera = info.get("camera")
        if info.get("source"):
            source = info["source"]
        else:
            source = f"Camera: {camera}" if camera else "Viewport (no scene camera)"
        lines = [
            source,
            f"{info.get('width')} x {info.get('height')} · {float(info.get('fps') or 0):g} fps",
        ]
        if info.get("color"):
            lines.append(f"Color: {info['color']}")
        lines.append(f"Audio: {info['audio']}" if info.get("audio") else "No audio")
        lines.append(f"Encoder: {info.get('encoder', '')}")
        if info.get("encoder_note"):
            lines.append(info["encoder_note"])
        for line in lines:
            label = QLabel(line)
            label.setWordWrap(True)
            box_layout.addWidget(label)
        layout.addWidget(box)

        self.burnins_check = QCheckBox("Create burn-ins")
        self.burnins_check.setToolTip("Burn a bar with the capture's name and frame counter into the video")
        layout.addWidget(self.burnins_check)

        output = QLabel(f"Output: {info.get('filename', '')}.mp4")
        output.setWordWrap(True)
        layout.addWidget(output)
        warning = None
        if info.get("existing_previews"):
            warning = (
                f"{self._version_label()} is already published on Kitsu — "
                "you'll be asked before it's replaced."
            )
        elif info.get("existing_error"):
            warning = "Could not check Kitsu for an existing version."
        if warning:
            label = QLabel(warning)
            label.setWordWrap(True)
            label.setStyleSheet("color: #e0a040;")
            layout.addWidget(label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        run = QPushButton("Capture && Publish")
        run.setDefault(True)
        run.clicked.connect(self._on_run)
        buttons.addWidget(cancel)
        buttons.addWidget(run)
        layout.addLayout(buttons)
        return page

    def _build_progress(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.stage_label = QLabel("Starting…")
        self.stage_label.setWordWrap(True)
        layout.addWidget(self.stage_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, _PROGRESS_STEPS)
        layout.addWidget(self.progress_bar)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self._on_cancel)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)
        layout.addStretch(1)
        return page

    def _build_result(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.result_label = QLabel()
        self.result_label.setWordWrap(True)
        layout.addWidget(self.result_label)
        self.result_details = QTextEdit()
        self.result_details.setReadOnly(True)
        self.result_details.setFixedHeight(110)
        layout.addWidget(self.result_details)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.open_folder_button = QPushButton("Open Folder")
        self.open_folder_button.clicked.connect(self._on_open_folder)
        buttons.addWidget(self.open_folder_button)
        close = QPushButton("Close")
        close.clicked.connect(self._close_finished)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        return page

    # -- options page --------------------------------------------------------

    def _version_label(self):
        revision = self.info.get("revision")
        return f"v{revision:03d}" if revision is not None else "This capture"

    def _reset_range(self):
        self.start_spin.setValue(int(self.info.get("first_frame") or 0))
        self.end_spin.setValue(int(self.info.get("last_frame") or 0))

    def _on_run(self):
        status = self.status_combo.currentData()
        if status is None:
            QMessageBox.warning(self, "Publish Capture", "Choose a status first.")
            return
        first, last = self.start_spin.value(), self.end_spin.value()
        if last < first:
            QMessageBox.warning(self, "Publish Capture", "The end frame is before the start frame.")
            return

        existing = list(self.info.get("existing_previews") or [])
        where = []
        if os.path.exists(self.info.get("output_path") or ""):
            where.append("the local file")
        if existing:
            where.append("the Kitsu preview and its drawovers")
        if where:
            answer = QMessageBox.question(
                self,
                f"{self._version_label()} already exists",
                f"Overwrite it? This replaces {' and '.join(where)}.",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if answer != QMessageBox.Yes:
                return

        options = {
            "status": status,
            "comment": self.comment_edit.toPlainText().strip(),
            "first_frame": first,
            "last_frame": last,
            "burnins": self.burnins_check.isChecked(),
            "replace": existing,
        }
        try:
            self.job = self._start_job(options)
        except Exception as exc:  # noqa: BLE001 - shown to the artist
            QMessageBox.critical(self, "Publish Capture", str(exc) or exc.__class__.__name__)
            return
        self._pages.setCurrentIndex(1)
        self._show_progress()
        self._timer.start()

    # -- progress page -------------------------------------------------------

    def _show_progress(self):
        job = self.job
        self.stage_label.setText(job.stage_text)
        self.progress_bar.setValue(int(job.progress * _PROGRESS_STEPS))
        self.cancel_button.setEnabled(job.stage != "kitsu")

    def _tick(self):
        job = self.job
        try:
            job.tick()
        except Exception as exc:  # noqa: BLE001 - never leave a half-run capture
            job.abort(f"Capture stopped by an unexpected error: {exc}")
        self._show_progress()
        if job.finished:
            self._timer.stop()
            self._show_result()

    def _on_cancel(self):
        if self.job is not None:
            self.job.cancel()

    # -- result page ---------------------------------------------------------

    def _show_result(self):
        job = self.job
        if job.stage == "cancelled":
            self.reject_finished()
            return
        details = []
        if job.stage == "failed":
            self.result_label.setText("The capture failed.")
            details.append(job.error or "")
        else:
            self.result_label.setText(job.stage_text)
            details.append(job.spec.output_path)
        details.extend(job.warnings)
        self.result_details.setPlainText("\n\n".join(d for d in details if d))
        self.open_folder_button.setVisible(os.path.isfile(job.spec.output_path))
        self._pages.setCurrentIndex(2)

    def _on_open_folder(self):
        folder = os.path.dirname(self.job.spec.output_path)
        if os.path.isdir(folder):
            _open_folder(folder)

    def _close_finished(self):
        if self.job is not None and self.job.stage == "done":
            self.accept()
        else:
            self.reject_finished()

    def reject_finished(self):
        super().reject()

    def reject(self):
        """Esc / window close. While a capture runs this cancels it (an
        upload already in flight finishes); the dialog closes once the
        job has actually stopped."""
        if self.job is not None and not self.job.finished:
            self.job.cancel()
            return
        super().reject()

    def closeEvent(self, event):  # noqa: N802 - Qt override
        if self.job is not None and not self.job.finished:
            self.job.cancel()
            event.ignore()
            return
        super().closeEvent(event)
