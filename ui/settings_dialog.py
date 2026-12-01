"""Settings dialog (added November 2026).

The Transcribe tab used to carry the log-sending token row in the middle
of its working area, between the transcription options and the queue --
setup, not transcription, so it moved here. For now this dialog holds
just the log-sending setup; future app settings belong here too, not
scattered across the working tabs.
"""
from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from core import log_sender


class SettingsDialog(QDialog):
    def __init__(self, settings: QSettings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(560, 160)
        self._settings = settings
        self._build_ui()
        self._refresh_logs_status()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        logs_row = QHBoxLayout()
        logs_row.addWidget(QLabel("Send logs to GitHub"))
        self.logs_token_input = QLineEdit()
        self.logs_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.logs_token_input.setPlaceholderText("Paste a GitHub token to send logs...")
        self.logs_token_input.editingFinished.connect(self._on_logs_token_edited)
        logs_row.addWidget(self.logs_token_input, stretch=1)
        self.logs_send_button = QPushButton("Send logs now")
        self.logs_send_button.clicked.connect(self._on_send_logs_clicked)
        logs_row.addWidget(self.logs_send_button)
        layout.addLayout(logs_row)

        self.logs_status_label = QLabel("")
        self.logs_status_label.setWordWrap(True)
        layout.addWidget(self.logs_status_label)

        layout.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # --- send logs: token + manual send (auto-send runs on close/crash) ---
    def _on_logs_token_edited(self) -> None:
        # The field is cleared after saving: the token is never shown
        # back, and the status line says whether one is saved.
        log_sender.save_token(self._settings, self.logs_token_input.text())
        self.logs_token_input.clear()
        self._refresh_logs_status()

    def _on_send_logs_clicked(self) -> None:
        ok, message = log_sender.send_logs_if_configured(self._settings)
        self.logs_status_label.setText(message if ok else f"Could not send logs: {message}")

    def _refresh_logs_status(self) -> None:
        if log_sender.has_token(self._settings):
            self.logs_status_label.setText(
                "Token saved. Logs send automatically when the app closes or crashes."
            )
        else:
            self.logs_status_label.setText(
                "Paste a GitHub token above to send logs when the app closes or crashes."
            )
