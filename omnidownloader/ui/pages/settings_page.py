"""Settings page — wraps SettingsPanel and adds about section."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QVBoxLayout, QWidget

from omnidownloader.ui.widgets.settings_panel import SettingsPanel


class SettingsPage(QWidget):
    settings_changed = pyqtSignal(dict)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._panel = SettingsPanel()
        self._panel.settings_changed.connect(self.settings_changed.emit)
        layout.addWidget(self._panel)
        layout.addStretch()

    def set_defaults(self, settings: dict) -> None:
        if "download_dir" in settings:
            self._panel._dir_input.setText(settings["download_dir"])
        if "max_concurrent" in settings:
            self._panel._concurrent_spin.setValue(settings["max_concurrent"])
        if "speed_limit_kbs" in settings:
            self._panel._speed_limit.setText(settings["speed_limit_kbs"])
        if "per_task_limit_kbs" in settings:
            self._panel._per_task_limit.setText(settings["per_task_limit_kbs"])
        if "theme" in settings:
            idx = {"auto": 0, "dark": 1, "light": 2}.get(settings["theme"], 0)
            self._panel._theme_combo.setCurrentIndex(idx)
        if "auto_quality" in settings:
            combo = self._panel._quality_combo
            idx = combo.findData(str(settings["auto_quality"]))
            if idx >= 0:
                combo.setCurrentIndex(idx)
        if "concurrent_fragments" in settings:
            try:
                self._panel._fragments_spin.setValue(int(settings["concurrent_fragments"]))
            except (TypeError, ValueError):
                pass
        if "cookie_browser" in settings:
            combo = self._panel._cookie_combo
            idx = combo.findData(str(settings["cookie_browser"] or ""))
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        if "cookie_file" in settings:
            self._panel._cookie_file_input.setText(str(settings["cookie_file"] or ""))
