"""Settings panel widget — download directory, concurrent connections, etc."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)


class SettingsPanel(QWidget):
    """Global settings form with save/reset signals."""

    settings_changed = pyqtSignal(dict)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 24, 24, 24)
        root.setSpacing(16)

        title = QLabel("Settings")
        title.setObjectName("pageTitle")
        subtitle = QLabel("Where files go, how many connections to use, and how the app behaves.")
        subtitle.setObjectName("pageSubtitle")
        root.addWidget(title)
        root.addWidget(subtitle)

        # ── Downloads group ──────────────────────────────────
        dl_group = QGroupBox("Downloads")
        dl_form = QFormLayout()

        self._dir_layout = QHBoxLayout()
        self._dir_input = QLineEdit()
        self._dir_input.setPlaceholderText("~/Downloads/OmniDownloader")
        self._browse_btn = QPushButton("Browse…")
        self._browse_btn.clicked.connect(self._browse_dir)
        self._dir_layout.addWidget(self._dir_input, 1)
        self._dir_layout.addWidget(self._browse_btn)
        dl_form.addRow("Download Directory:", self._dir_layout)

        self._concurrent_spin = QSpinBox()
        self._concurrent_spin.setRange(1, 32)
        self._concurrent_spin.setValue(4)
        dl_form.addRow("Max Concurrent Downloads:", self._concurrent_spin)

        # "Auto quality" answers the quality dialog in advance, so a user who
        # always wants 1080p never has to click through it.
        self._quality_combo = QComboBox()
        for label, value in (("Ask every time", "ask"),
                             ("Best available", "best"),
                             ("1080p", "1080"), ("720p", "720"),
                             ("480p", "480")):
            self._quality_combo.addItem(label, value)
        self._quality_combo.setToolTip(
            "Skip the quality dialog and use this setting for every download "
            "(a link without that resolution falls back to the closest lower one)")
        dl_form.addRow("Auto Quality:", self._quality_combo)

        # HLS/DASH videos are split into fragments; downloading several at once
        # is what makes long videos use the whole connection.
        self._fragments_spin = QSpinBox()
        self._fragments_spin.setRange(1, 16)
        self._fragments_spin.setValue(4)
        self._fragments_spin.setToolTip(
            "Fragments downloaded in parallel for streaming formats "
            "(1 = one at a time, slower but gentler on the server)")
        dl_form.addRow("Parallel Fragments:", self._fragments_spin)

        self._speed_limit = QLineEdit()
        self._speed_limit.setPlaceholderText("0 = unlimited")
        dl_form.addRow("Global Speed Limit (KB/s):", self._speed_limit)

        self._per_task_limit = QLineEdit()
        self._per_task_limit.setPlaceholderText("0 = unlimited")
        dl_form.addRow("Per-Task Speed Limit (KB/s):", self._per_task_limit)

        dl_group.setLayout(dl_form)
        root.addWidget(dl_group)

        # ── Cookies group ────────────────────────────────────
        # Age-gated, members-only and "confirm you're not a bot" videos have no
        # anonymous route: yt-dlp has to borrow a signed-in browser session.
        cookie_group = QGroupBox("Cookies (sign-in-gated sites)")
        cookie_form = QFormLayout()

        self._cookie_combo = QComboBox()
        self._cookie_combo.addItem("Off", "")
        for label, value in (("Chrome", "chrome"), ("Chromium", "chromium"),
                             ("Firefox", "firefox"), ("Edge", "edge"),
                             ("Brave", "brave"), ("Opera", "opera"),
                             ("Vivaldi", "vivaldi"), ("Safari", "safari")):
            self._cookie_combo.addItem(label, value)
        self._cookie_combo.setToolTip(
            "Read cookies from this browser so YouTube treats the download as "
            "signed in. Close the browser first if reading fails.")
        cookie_form.addRow("Use cookies from:", self._cookie_combo)

        cookie_file_row = QHBoxLayout()
        self._cookie_file_input = QLineEdit()
        self._cookie_file_input.setPlaceholderText("cookies.txt (optional)")
        self._cookie_file_input.setToolTip(
            "A Netscape-format cookies.txt exported from a signed-in browser. "
            "Used together with — or instead of — the browser above.")
        self._cookie_file_btn = QPushButton("Browse…")
        self._cookie_file_btn.clicked.connect(self._browse_cookie_file)
        cookie_file_row.addWidget(self._cookie_file_input, 1)
        cookie_file_row.addWidget(self._cookie_file_btn)
        cookie_form.addRow("Cookie file:", cookie_file_row)

        cookie_note = QLabel(
            "Needed for age-gated, members-only and \"confirm you're not a bot\" "
            "videos. Nothing is uploaded: yt-dlp reads the cookies locally."
        )
        cookie_note.setObjectName("muted")
        cookie_note.setWordWrap(True)
        cookie_form.addRow(cookie_note)

        cookie_group.setLayout(cookie_form)
        root.addWidget(cookie_group)

        # ── Media extras group ───────────────────────────────
        # Defaults for the per-download choices the quality dialog offers; the
        # dialog opens pre-ticked from here and "Auto quality" applies them
        # without asking.
        extras_group = QGroupBox("Media extras (yt-dlp sites)")
        extras_form = QFormLayout()

        self._subs_langs_input = QLineEdit()
        self._subs_langs_input.setPlaceholderText("en,sk — empty = no subtitles")
        self._subs_langs_input.setToolTip(
            "Subtitle languages to save, comma-separated (yt-dlp codes: en, sk, "
            "en.* …). Leave empty for no subtitle files.")
        extras_form.addRow("Subtitles:", self._subs_langs_input)

        self._auto_subs_check = QCheckBox("Also fetch auto-generated subtitles")
        self._embed_subs_check = QCheckBox("Embed subtitles in the file")
        self._sponsor_check = QCheckBox("Skip sponsor segments (SponsorBlock)")
        self._sponsor_check.setToolTip(
            "Remove SponsorBlock segments with ffmpeg (sponsor, self-promo, "
            "intro/outro …; the aggressive \"filler\" category is left in)")
        self._embed_extras_check = QCheckBox("Embed thumbnail, metadata and chapters")
        for box in (self._auto_subs_check, self._embed_subs_check,
                    self._sponsor_check, self._embed_extras_check):
            extras_form.addRow(box)

        extras_group.setLayout(extras_form)
        root.addWidget(extras_group)

        # ── Theme group ──────────────────────────────────────
        theme_group = QGroupBox("Appearance")
        theme_form = QFormLayout()
        self._theme_combo = QComboBox()
        self._theme_combo.addItems(["Auto", "Dark", "Light"])
        theme_form.addRow("Theme:", self._theme_combo)
        theme_group.setLayout(theme_form)
        root.addWidget(theme_group)

        # ── Updates group ──────────────────────────────────────
        update_group = QGroupBox("Updates")
        update_layout = QHBoxLayout()

        from omnidownloader import __version__
        self._version_label = QLabel(f"OmniDownloader v{__version__}")
        self._version_label.setStyleSheet("font-weight: bold;")
        update_layout.addWidget(self._version_label)
        update_layout.addStretch()

        self._check_update_btn = QPushButton("Check for Updates")
        self._check_update_btn.setObjectName("primaryButton")
        update_layout.addWidget(self._check_update_btn)

        # yt-dlp's extractors break whenever a platform changes its API, so
        # updating it is a first-class action rather than an afterthought.
        self._update_ytdlp_btn = QPushButton("Update yt-dlp")
        self._update_ytdlp_btn.setObjectName("iconButton")
        self._update_ytdlp_btn.setToolTip(
            "Fetch the latest yt-dlp release (extractors change often)"
        )
        update_layout.addWidget(self._update_ytdlp_btn)

        self._ytdlp_label = QLabel("")
        self._ytdlp_label.setObjectName("muted")
        update_layout.addWidget(self._ytdlp_label)

        update_form = QFormLayout()
        # Silent startup update: a git checkout is fast-forwarded, a packaged
        # build installs the release asset, then the app restarts itself.
        self._auto_update_check = QCheckBox("Update automatically on start")
        self._auto_update_check.setToolTip(
            "Check GitHub when the app starts and install a newer version "
            "without asking"
        )
        update_form.addRow(self._auto_update_check)
        update_box = QVBoxLayout(update_group)
        update_box.addLayout(update_layout)
        update_box.addLayout(update_form)
        root.addWidget(update_group)

        # ── Buttons ──────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._save_btn = QPushButton("Save Settings")
        self._save_btn.setObjectName("primaryButton")
        self._save_btn.clicked.connect(self._on_save)
        self._reset_btn = QPushButton("Reset Defaults")
        self._reset_btn.setObjectName("iconButton")
        self._reset_btn.clicked.connect(self._on_reset)
        btn_row.addWidget(self._reset_btn)
        btn_row.addWidget(self._save_btn)
        root.addLayout(btn_row)

        root.addStretch()

    def _browse_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Download Directory")
        if d:
            self._dir_input.setText(d)

    def _browse_cookie_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select cookies.txt", "", "Cookie files (*.txt);;All files (*)")
        if path:
            self._cookie_file_input.setText(path)

    def get_settings(self) -> dict:
        return {
            "download_dir": self._dir_input.text(),
            "max_concurrent": self._concurrent_spin.value(),
            "speed_limit_kbs": self._speed_limit.text(),
            "per_task_limit_kbs": self._per_task_limit.text(),
            "theme": self._theme_combo.currentText().lower(),
            "auto_quality": self._quality_combo.currentData() or "ask",
            "concurrent_fragments": self._fragments_spin.value(),
            "cookie_browser": self._cookie_combo.currentData() or "",
            "cookie_file": self._cookie_file_input.text().strip(),
            "subtitle_langs": self._subs_langs_input.text().strip(),
            "auto_subs": self._auto_subs_check.isChecked(),
            "embed_subs": self._embed_subs_check.isChecked(),
            "sponsorblock": self._sponsor_check.isChecked(),
            "embed_extras": self._embed_extras_check.isChecked(),
        }

    def _on_save(self) -> None:
        self.settings_changed.emit(self.get_settings())

    def _on_reset(self) -> None:
        self._dir_input.clear()
        self._concurrent_spin.setValue(4)
        self._speed_limit.clear()
        self._per_task_limit.clear()
        self._theme_combo.setCurrentIndex(0)
        self._quality_combo.setCurrentIndex(0)
        self._fragments_spin.setValue(4)
        self._cookie_combo.setCurrentIndex(0)
        self._cookie_file_input.clear()
        self._subs_langs_input.clear()
        for box in (self._auto_subs_check, self._embed_subs_check,
                    self._sponsor_check, self._embed_extras_check):
            box.setChecked(False)
