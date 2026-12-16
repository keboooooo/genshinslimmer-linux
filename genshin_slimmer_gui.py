#!/usr/bin/env python3
"""
genshin_slimmer_gui.py — PySide6 desktop GUI for Genshin Slimmer (Linux).

Provides a beginner-friendly interface around genshin_slimmer.py to preview,
slim opposite-Traveler (.usm) cutscenes, and restore clean manifest backups.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

# Ensure sibling genshin_slimmer.py is importable regardless of working directory.
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import genshin_slimmer as core


class NumericTableItem(QTableWidgetItem):
    """Table item that sorts numerically by UserRole value instead of display text."""

    def __lt__(self, other: QTableWidgetItem) -> bool:
        left = self.data(Qt.ItemDataRole.UserRole)
        right = other.data(Qt.ItemDataRole.UserRole)
        if left is not None and right is not None:
            return left < right
        return super().__lt__(other)


class TaskWorker(QThread):
    """Background worker to keep the Qt event loop responsive during file I/O."""

    log_line = Signal(str)
    finished_ok = Signal(dict)
    failed = Signal(str)

    def __init__(self, fn: Callable[[Callable[[str], None]], dict], parent: QWidget | None = None):
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn(self.log_line.emit)
            self.finished_ok.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))


class HelpDialog(QDialog):
    """Explains how slimming, small updates, major patches, and AAGL Repair interact."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("How Genshin Slimmer Works")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        body = QLabel(
            "<h3>What this tool does</h3>"
            "<p>It replaces opposite-Traveler cutscene videos (<code>*_Girl.usm</code> or "
            "<code>*_Boy.usm</code>) with empty <b>0-byte stub files</b>, updates Genshin's "
            "persistent manifests (<code>res_versions_persist</code>), aligns "
            "<code>res_revision</code> &amp; <code>res_revision_eternal</code>, and clears "
            "partial download queues so the login door treats stubs as valid.</p>"
            "<h3>How updates behave</h3>"
            "<ul>"
            "<li><b>Small in-game updates / hotfixes:</b> Your stubs stay intact. If a silent "
            "hotfix triggers a 20 GB download loop at the login door, close Genshin and click "
            "<b>Sync Revision / Stop Redownload</b>.</li>"
            "<li><b>Major version updates (e.g. 7.3 &rarr; 7.4):</b> Click "
            "<b>Restore Backup</b> first, update via AAGL, launch Genshin once so it writes a "
            "fresh manifest, close Genshin, then click <b>Slim Cutscenes</b> again.</li>"
            "<li><b>Do NOT click 'Repair Game' in AAGL while slimmed:</b> Sophon compares "
            "against HoYoverse's remote server manifest and will redownload all 21 GB.</li>"
            "</ul>"
            "<h3>Safety</h3>"
            "<p>Only paired opposite-gender cutscenes are touched, clean manifest backups are "
            "saved automatically in <code>~/.local/share/genshin-slimmer-linux/backups</code>, "
            "and actions are blocked while <code>GenshinImpact.exe</code> is running.</p>"
        )
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(body)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class SyncRevisionDialog(QDialog):
    """Dialog to confirm or override the R-revision when stopping a redownload loop."""

    def __init__(self, rev_info: core.RevisionInfo, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sync Revision / Stop Redownload")
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        msg = QLabel(
            "Aligns <code>res_revision</code> and <code>res_revision_eternal</code> with the "
            "latest server R-revision, deletes partial download queues in "
            "<code>Persistent/VideoAssets</code> (and <code>*versions_remote*</code>), and "
            "re-syncs <code>res_versions_persist</code>.<br><br>"
            f"<b>Current res_revision:</b> {rev_info.res_revision or 'missing'}<br>"
            f"<b>Current res_revision_eternal:</b> {rev_info.res_revision_eternal or 'missing'}<br>"
            f"<b>Queued video files:</b> {core.format_bytes(rev_info.queued_video_bytes)}"
        )
        msg.setWordWrap(True)
        msg.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(msg)

        rev_row = QHBoxLayout()
        rev_row.addWidget(QLabel("<b>Target R-Revision:</b>"))
        self.txt_revision = QLineEdit(rev_info.detected_target or "")
        self.txt_revision.setPlaceholderText("Numeric R-revision (e.g. 50044743)")
        rev_row.addWidget(self.txt_revision, 1)
        layout.addLayout(rev_row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Sync & Clean Queue")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def target_revision(self) -> str | None:
        val = self.txt_revision.text().strip()
        return val if val else None


class RestoreDialog(QDialog):
    """Confirmation dialog for restoring clean manifests with optional stub removal."""

    def __init__(self, backup_version: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Restore Manifest Backup")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        msg = QLabel(
            f"Restore the original unmodified manifests saved for version "
            f"<b>{backup_version}</b>?\n\n"
            "Do this before installing a major version update (e.g. 7.3 → 7.4) "
            "or running Repair Game in AAGL."
        )
        msg.setWordWrap(True)
        layout.addWidget(msg)

        self.chk_remove_stubs = QCheckBox(
            "Also delete 0-byte .usm stub files (recommended if you are about to run a full Repair)"
        )
        self.chk_remove_stubs.setChecked(False)
        layout.addWidget(self.chk_remove_stubs)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Restore Backup")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def remove_stubs(self) -> bool:
        return self.chk_remove_stubs.isChecked()


class MainWindow(QMainWindow):
    """Main desktop window for Genshin Slimmer."""

    def __init__(
        self,
        initial_game_dir: Path | None = None,
        backup_dir: Path = core.DEFAULT_BACKUP_ROOT,
    ) -> None:
        super().__init__()
        self.backup_dir = backup_dir
        self._report: core.StatusReport | None = None
        self._worker: TaskWorker | None = None

        self.setWindowTitle("Genshin Slimmer (Linux)")
        self.resize(900, 700)
        self.setMinimumSize(760, 580)

        detected = initial_game_dir or core.detect_default_game_dir()
        self._build_ui(str(detected) if detected else "")
        self._apply_palette_styles()

        # Poll running game state gently every 4 seconds so banner stays accurate.
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(4000)
        self._poll_timer.timeout.connect(self._check_running_state)
        self._poll_timer.start()

        self.refresh_status()

    def _is_dark_theme(self) -> bool:
        bg = self.palette().color(QPalette.ColorRole.Window)
        return bg.lightness() < 128

    def _apply_palette_styles(self) -> None:
        dark = self._is_dark_theme()
        card_bg = "rgba(255, 255, 255, 0.04)" if dark else "rgba(0, 0, 0, 0.03)"
        card_border = "rgba(255, 255, 255, 0.12)" if dark else "rgba(0, 0, 0, 0.12)"
        pill_bg = "rgba(100, 160, 255, 0.18)" if dark else "rgba(30, 100, 210, 0.12)"
        pill_fg = "#9cc4ff" if dark else "#1b56b3"

        self.setStyleSheet(
            f"""
            QFrame#Card {{
                background-color: {card_bg};
                border: 1px solid {card_border};
                border-radius: 10px;
            }}
            QLabel#VersionPill {{
                background-color: {pill_bg};
                color: {pill_fg};
                border-radius: 10px;
                padding: 3px 10px;
                font-weight: 600;
            }}
            QLabel#CardTitle {{
                font-size: 12px;
                font-weight: 600;
                opacity: 0.8;
            }}
            QLabel#BigMetric {{
                font-size: 20px;
                font-weight: 700;
            }}
            QPushButton#PrimaryBtn {{
                background-color: #2d6cdf;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 8px 18px;
                font-weight: 600;
            }}
            QPushButton#PrimaryBtn:hover {{
                background-color: #3a7af0;
            }}
            QPushButton#PrimaryBtn:disabled {{
                background-color: rgba(128, 128, 128, 0.3);
                color: rgba(255, 255, 255, 0.5);
            }}
            """
        )

    def _build_ui(self, initial_dir_text: str) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # --- Top Header ---
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)

        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        lbl_title = QLabel("Genshin Slimmer")
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        lbl_title.setFont(title_font)
        title_row.addWidget(lbl_title)

        self.lbl_version = QLabel("v—")
        self.lbl_version.setObjectName("VersionPill")
        title_row.addWidget(self.lbl_version)
        title_row.addStretch()
        title_col.addLayout(title_row)

        lbl_sub = QLabel(
            "Reclaim ~20 GB by replacing unused opposite-Traveler cutscenes with 0-byte stubs."
        )
        lbl_sub.setEnabled(False)
        title_col.addWidget(lbl_sub)
        header.addLayout(title_col, 1)

        self.btn_help = QPushButton("How Updates Work")
        self.btn_help.clicked.connect(self._show_help)
        header.addWidget(self.btn_help)
        root.addLayout(header)

        # --- Status Banner ---
        self.banner = QFrame()
        self.banner.setFrameShape(QFrame.Shape.StyledPanel)
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        self.lbl_banner = QLabel("Checking game directory...")
        self.lbl_banner.setWordWrap(True)
        banner_layout.addWidget(self.lbl_banner, 1)
        root.addWidget(self.banner)

        # --- Configuration Card ---
        cfg_card = QFrame()
        cfg_card.setObjectName("Card")
        cfg_layout = QGridLayout(cfg_card)
        cfg_layout.setContentsMargins(14, 12, 14, 12)
        cfg_layout.setHorizontalSpacing(10)
        cfg_layout.setVerticalSpacing(10)

        cfg_layout.addWidget(QLabel("<b>Game Folder:</b>"), 0, 0)
        self.txt_game_dir = QLineEdit(initial_dir_text)
        self.txt_game_dir.setPlaceholderText("/path/to/Genshin Impact")
        self.txt_game_dir.returnPressed.connect(self.refresh_status)
        cfg_layout.addWidget(self.txt_game_dir, 0, 1)

        self.btn_browse = QPushButton("Browse...")
        self.btn_browse.clicked.connect(self._browse_game_dir)
        cfg_layout.addWidget(self.btn_browse, 0, 2)

        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.clicked.connect(self.refresh_status)
        cfg_layout.addWidget(self.btn_refresh, 0, 3)

        cfg_layout.addWidget(QLabel("<b>Your Traveler:</b>"), 1, 0)
        mc_row = QHBoxLayout()
        mc_row.setSpacing(18)
        self.rb_male = QRadioButton("Male (Aether) — removes Female (*_Girl.usm)")
        self.rb_female = QRadioButton("Female (Lumine) — removes Male (*_Boy.usm)")
        self.rb_male.setChecked(True)
        self.mc_group = QButtonGroup(self)
        self.mc_group.addButton(self.rb_male)
        self.mc_group.addButton(self.rb_female)
        self.mc_group.buttonClicked.connect(lambda _: self.refresh_status())
        mc_row.addWidget(self.rb_male)
        mc_row.addWidget(self.rb_female)
        mc_row.addStretch()
        cfg_layout.addLayout(mc_row, 1, 1, 1, 3)

        cfg_layout.addWidget(QLabel("<b>Options:</b>"), 2, 0)
        opt_row = QHBoxLayout()
        opt_row.setSpacing(18)
        self.chk_clean_tmp = QCheckBox("Sync R-revision && clear partial redownload queues")
        self.chk_clean_tmp.setChecked(True)
        self.chk_clean_tmp.setToolTip(
            "Aligns res_revision / res_revision_eternal and clears Persistent/VideoAssets & *versions_remote* so the login door won't redownload 20 GB."
        )
        self.chk_sync_pkg = QCheckBox("Also sync pkg_version (optional)")
        self.chk_sync_pkg.setChecked(False)
        self.chk_sync_pkg.setToolTip(
            "Updates pkg_version entries too. Note: AAGL Repair Game still checks HoYoverse's remote manifest."
        )
        opt_row.addWidget(self.chk_clean_tmp)
        opt_row.addWidget(self.chk_sync_pkg)
        opt_row.addStretch()
        cfg_layout.addLayout(opt_row, 2, 1, 1, 3)

        root.addWidget(cfg_card)

        # --- Summary Cards ---
        cards_row = QHBoxLayout()
        cards_row.setSpacing(12)

        # Card 1: Drive Space
        c_drive = QFrame()
        c_drive.setObjectName("Card")
        l_drive = QVBoxLayout(c_drive)
        l_drive.setContentsMargins(14, 12, 14, 12)
        t1 = QLabel("DRIVE SPACE")
        t1.setObjectName("CardTitle")
        self.lbl_drive_metric = QLabel("—")
        self.lbl_drive_metric.setObjectName("BigMetric")
        self.lbl_drive_sub = QLabel("—")
        self.prog_drive = QProgressBar()
        self.prog_drive.setRange(0, 100)
        self.prog_drive.setTextVisible(True)
        l_drive.addWidget(t1)
        l_drive.addWidget(self.lbl_drive_metric)
        l_drive.addWidget(self.lbl_drive_sub)
        l_drive.addWidget(self.prog_drive)
        cards_row.addWidget(c_drive, 1)

        # Card 2: Cutscenes
        c_vid = QFrame()
        c_vid.setObjectName("Card")
        l_vid = QVBoxLayout(c_vid)
        l_vid.setContentsMargins(14, 12, 14, 12)
        t2 = QLabel("RECLAIMABLE SPACE")
        t2.setObjectName("CardTitle")
        self.lbl_reclaim_metric = QLabel("—")
        self.lbl_reclaim_metric.setObjectName("BigMetric")
        self.lbl_vid_sub = QLabel("—")
        self.lbl_vid_sub.setWordWrap(True)
        l_vid.addWidget(t2)
        l_vid.addWidget(self.lbl_reclaim_metric)
        l_vid.addWidget(self.lbl_vid_sub)
        l_vid.addStretch()
        cards_row.addWidget(c_vid, 1)

        # Card 3: Manifests & Backup
        c_man = QFrame()
        c_man.setObjectName("Card")
        l_man = QVBoxLayout(c_man)
        l_man.setContentsMargins(14, 12, 14, 12)
        t3 = QLabel("MANIFESTS & REVISION")
        t3.setObjectName("CardTitle")
        self.lbl_manifest_info = QLabel("—")
        self.lbl_manifest_info.setWordWrap(True)
        self.lbl_revision_info = QLabel("—")
        self.lbl_revision_info.setWordWrap(True)
        self.lbl_backup_info = QLabel("—")
        self.lbl_backup_info.setWordWrap(True)
        l_man.addWidget(t3)
        l_man.addWidget(self.lbl_manifest_info)
        l_man.addWidget(self.lbl_revision_info)
        l_man.addWidget(self.lbl_backup_info)
        l_man.addStretch()
        cards_row.addWidget(c_man, 1)

        root.addLayout(cards_row)

        # --- Primary Actions ---
        act_row = QHBoxLayout()
        act_row.setSpacing(10)

        self.btn_preview = QPushButton("Preview (Dry Run)")
        self.btn_preview.clicked.connect(self.on_preview_clicked)
        act_row.addWidget(self.btn_preview)

        self.btn_slim = QPushButton("Slim Cutscenes")
        self.btn_slim.setObjectName("PrimaryBtn")
        self.btn_slim.clicked.connect(self.on_slim_clicked)
        act_row.addWidget(self.btn_slim)

        self.btn_sync_rev = QPushButton("Sync Revision / Stop Redownload")
        self.btn_sync_rev.setToolTip(
            "Aligns res_revision + res_revision_eternal, clears Persistent/VideoAssets queues, and re-syncs manifests."
        )
        self.btn_sync_rev.clicked.connect(self.on_sync_revision_clicked)
        act_row.addWidget(self.btn_sync_rev)

        self.btn_restore = QPushButton("Restore Backup")
        self.btn_restore.clicked.connect(self.on_restore_clicked)
        act_row.addWidget(self.btn_restore)

        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setMaximumWidth(140)
        self.busy_bar.setVisible(False)
        act_row.addWidget(self.busy_bar)

        act_row.addStretch()
        root.addLayout(act_row)

        # --- Bottom Tabs ---
        self.tabs = QTabWidget()

        # Tab 1: Cutscenes Table
        tab_files = QWidget()
        l_files = QVBoxLayout(tab_files)
        l_files.setContentsMargins(8, 8, 8, 8)
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Filter:"))
        self.txt_filter = QLineEdit()
        self.txt_filter.setPlaceholderText("Type cutscene name (e.g. Fontaine, AQ70, Shougun)...")
        self.txt_filter.textChanged.connect(self._apply_table_filter)
        filter_row.addWidget(self.txt_filter)
        l_files.addLayout(filter_row)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Cutscene File", "Current Size", "Status"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        l_files.addWidget(self.table)
        self.tabs.addTab(tab_files, "Cutscene Files")

        # Tab 2: Activity Log
        tab_log = QWidget()
        l_log = QVBoxLayout(tab_log)
        l_log.setContentsMargins(8, 8, 8, 8)
        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        mono = QFont("Monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.txt_log.setFont(mono)
        l_log.addWidget(self.txt_log)

        log_btn_row = QHBoxLayout()
        log_btn_row.addStretch()
        btn_clear_log = QPushButton("Clear Log")
        btn_clear_log.clicked.connect(self.txt_log.clear)
        log_btn_row.addWidget(btn_clear_log)
        l_log.addLayout(log_btn_row)
        self.tabs.addTab(tab_log, "Activity Log")

        root.addWidget(self.tabs, 1)

    def current_mc(self) -> str:
        return "male" if self.rb_male.isChecked() else "female"

    def current_game_dir(self) -> Path:
        return Path(self.txt_game_dir.text().strip()).expanduser()

    def append_log(self, text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        for line in text.splitlines() or [""]:
            self.txt_log.appendPlainText(f"[{stamp}] {line}")

    def _set_banner(self, kind: str, message: str) -> None:
        dark = self._is_dark_theme()
        styles = {
            "ok": (
                "rgba(46, 160, 67, 0.18)" if dark else "rgba(46, 160, 67, 0.12)",
                "rgba(46, 160, 67, 0.5)",
                "#7ee787" if dark else "#1a7f37",
            ),
            "warn": (
                "rgba(210, 153, 34, 0.22)" if dark else "rgba(210, 153, 34, 0.16)",
                "rgba(210, 153, 34, 0.6)",
                "#f2cc60" if dark else "#9a6700",
            ),
            "error": (
                "rgba(248, 81, 73, 0.22)" if dark else "rgba(207, 34, 46, 0.12)",
                "rgba(248, 81, 73, 0.6)",
                "#ffa198" if dark else "#cf222e",
            ),
        }
        bg, border, fg = styles[kind]
        self.banner.setStyleSheet(
            f"QFrame {{ background-color: {bg}; border: 1px solid {border}; border-radius: 8px; }}"
        )
        self.lbl_banner.setStyleSheet(f"color: {fg}; font-weight: 600;")
        self.lbl_banner.setText(message)

    def _browse_game_dir(self) -> None:
        start = self.txt_game_dir.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select Genshin Impact Folder", start)
        if chosen:
            self.txt_game_dir.setText(chosen)
            self.refresh_status()

    def _show_help(self) -> None:
        HelpDialog(self).exec()

    def _check_running_state(self) -> None:
        if self._worker is not None or self._report is None:
            return
        pids = core.is_genshin_running()
        if pids != self._report.running_pids:
            self.refresh_status()

    def refresh_status(self) -> None:
        game_dir = self.current_game_dir()
        if not str(game_dir) or not game_dir.is_dir():
            self._report = None
            self.lbl_version.setText("Not found")
            self.lbl_drive_metric.setText("—")
            self.lbl_drive_sub.setText("Select a valid Genshin Impact folder")
            self.prog_drive.setValue(0)
            self.lbl_reclaim_metric.setText("—")
            self.lbl_vid_sub.setText("—")
            self.lbl_manifest_info.setText("—")
            self.lbl_revision_info.setText("—")
            self.lbl_backup_info.setText("—")
            self.table.setRowCount(0)
            self._set_banner(
                "error",
                "Game folder not found or drive is not mounted. Click Browse... to select your Genshin Impact directory.",
            )
            self._update_button_states()
            return

        try:
            report = core.collect_status(game_dir, self.backup_dir, self.current_mc())
        except Exception as exc:
            self._report = None
            self.table.setRowCount(0)
            self._set_banner("error", f"Could not inspect game folder: {exc}")
            self._update_button_states()
            return

        self._report = report
        self.lbl_version.setText(f"v{report.game_version}")

        # Drive card
        used = max(0, report.disk_total - report.disk_free)
        pct = int(round((used / report.disk_total) * 100)) if report.disk_total else 0
        self.lbl_drive_metric.setText(f"{core.format_bytes(report.disk_free)} free")
        self.lbl_drive_sub.setText(f"of {core.format_bytes(report.disk_total)} total")
        self.prog_drive.setValue(pct)

        # Cutscenes card
        total_targets = len(report.targets)
        self.lbl_reclaim_metric.setText(core.format_bytes(report.reclaimable_bytes))
        self.lbl_vid_sub.setText(
            f"{report.stubbed_count} / {total_targets} target cutscenes stubbed"
        )

        # Manifests, revision & backup card
        p_cnt = report.manifest_counts.get("res_versions_persist")
        p_txt = f"{p_cnt[0]}/{p_cnt[1]}" if p_cnt else "missing"
        self.lbl_manifest_info.setText(f"<b>persist:</b> {p_txt} synced")

        rev = report.revision_info
        rev_cur = rev.res_revision or "missing"
        rev_tgt = rev.detected_target or "—"
        if rev.needs_sync:
            amber = "#f2cc60" if self._is_dark_theme() else "#9a6700"
            self.lbl_revision_info.setText(
                f"<span style='color:{amber}; font-weight:600;'>"
                f"R-rev: {rev_cur} (target {rev_tgt})</span>"
            )
        else:
            self.lbl_revision_info.setText(f"<b>R-rev:</b> {rev_cur}")

        if report.backup_meta:
            b_ver = report.backup_meta.get("game_version", "?")
            self.lbl_backup_info.setText(f"<b>Backup:</b> Ready (v{b_ver})")
        else:
            self.lbl_backup_info.setText("<b>Backup:</b> None yet (auto-saved on Slim)")

        # Banner
        if report.running_pids:
            pid_str = ", ".join(str(p) for p, _ in report.running_pids)
            self._set_banner(
                "warn",
                f"GenshinImpact.exe is currently running (PID {pid_str}). "
                "Wait for any in-game download to finish and close Genshin before slimming or restoring.",
            )
        elif rev.needs_sync:
            extra = (
                f" and {core.format_bytes(rev.queued_video_bytes)} is queued in Persistent/VideoAssets"
                if rev.queued_video_bytes > 0
                else ""
            )
            self._set_banner(
                "warn",
                f"Revision mismatch detected (res_revision={rev_cur}, target={rev_tgt}){extra}. "
                "Click 'Sync Revision / Stop Redownload' (or 'Slim Cutscenes') to stop the login-door redownload.",
            )
        elif report.reclaimable_bytes == 0 and total_targets > 0:
            self._set_banner(
                "ok",
                f"All {total_targets} opposite-Traveler cutscenes are slimmed & synced! "
                "Remember to Restore Backup before major version updates.",
            )
        else:
            self._set_banner(
                "ok",
                f"Ready! {core.format_bytes(report.reclaimable_bytes)} can be freed across "
                f"{total_targets - report.stubbed_count} cutscenes.",
            )

        self._populate_table(report.targets)
        self._update_button_states()

    def _populate_table(self, targets: list[core.TargetVideo]) -> None:
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(targets))
        for row, t in enumerate(targets):
            name_item = QTableWidgetItem(t.filename)
            size_item = NumericTableItem(core.format_bytes(t.total_size))
            size_item.setData(Qt.ItemDataRole.UserRole, t.total_size)
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )

            status_text = "Stubbed (0 B)" if t.is_stubbed else "Full video"
            status_item = QTableWidgetItem(status_text)
            if t.is_stubbed:
                status_item.setForeground(QColor("#2da44e"))

            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, size_item)
            self.table.setItem(row, 2, status_item)
        self.table.setSortingEnabled(True)
        self._apply_table_filter(self.txt_filter.text())

    def _apply_table_filter(self, needle: str) -> None:
        q = needle.strip().lower()
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            match = (not q) or (item is not None and q in item.text().lower())
            self.table.setRowHidden(row, not match)

    def _update_button_states(self) -> None:
        busy = self._worker is not None
        valid = self._report is not None
        running = bool(self._report and self._report.running_pids)
        has_backup = bool(self._report and self._report.backup_meta)

        self.busy_bar.setVisible(busy)
        self.btn_browse.setEnabled(not busy)
        self.btn_refresh.setEnabled(not busy)
        self.rb_male.setEnabled(not busy)
        self.rb_female.setEnabled(not busy)

        self.btn_preview.setEnabled(valid and not busy)
        self.btn_slim.setEnabled(valid and not busy and not running)
        self.btn_sync_rev.setEnabled(valid and not busy and not running)
        self.btn_restore.setEnabled(valid and not busy and not running and has_backup)

    def _start_worker(
        self,
        fn: Callable[[Callable[[str], None]], dict],
        title: str,
        on_done_msg: Callable[[dict], str],
    ) -> None:
        if self._worker is not None:
            return
        self.tabs.setCurrentIndex(1)  # Switch to Activity Log
        self.append_log(f"--- {title} ---")

        worker = TaskWorker(fn, self)
        self._worker = worker
        self._update_button_states()

        def handle_ok(res: dict) -> None:
            self._worker = None
            self.refresh_status()
            msg = on_done_msg(res)
            if msg:
                QMessageBox.information(self, title, msg)

        def handle_fail(err: str) -> None:
            self._worker = None
            self.append_log(f"[error] {err}")
            self.refresh_status()
            QMessageBox.critical(self, f"{title} Failed", err)

        worker.log_line.connect(self.append_log)
        worker.finished_ok.connect(handle_ok)
        worker.failed.connect(handle_fail)
        worker.start()

    def on_preview_clicked(self) -> None:
        if self._report is None:
            return
        game_dir = self._report.game_dir
        mc = self.current_mc()
        sync_pkg = self.chk_sync_pkg.isChecked()
        clean_tmp = self.chk_clean_tmp.isChecked()

        def run(log: Callable[[str], None]) -> dict:
            return core.execute_slim(
                game_dir,
                self.backup_dir,
                mc,
                dry_run=True,
                sync_pkg_version=sync_pkg,
                clean_tmp=clean_tmp,
                sync_revision=clean_tmp,
                log=log,
            )

        self._start_worker(run, "Preview (Dry Run)", lambda _: "")

    def on_slim_clicked(self) -> None:
        if self._report is None:
            return
        r = self._report
        pending = len(r.targets) - r.stubbed_count
        reply = QMessageBox.question(
            self,
            "Confirm Slim Cutscenes",
            f"Replace <b>{pending}</b> opposite-Traveler cutscene files with 0-byte stubs "
            f"to free <b>{core.format_bytes(r.reclaimable_bytes)}</b>?\n\n"
            "• Clean manifest backups will be saved automatically first.\n"
            "• res_revision & partial download queues will also be synced/cleaned.\n"
            "• Do NOT click 'Repair Game' in AAGL while slimmed.\n"
            "• Use 'Restore Backup' before major updates (e.g. 7.3 → 7.4).",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        game_dir = r.game_dir
        mc = self.current_mc()
        sync_pkg = self.chk_sync_pkg.isChecked()
        clean_tmp = self.chk_clean_tmp.isChecked()

        def run(log: Callable[[str], None]) -> dict:
            return core.execute_slim(
                game_dir,
                self.backup_dir,
                mc,
                dry_run=False,
                sync_pkg_version=sync_pkg,
                clean_tmp=clean_tmp,
                sync_revision=clean_tmp,
                log=log,
            )

        self._start_worker(
            run,
            "Slim Cutscenes",
            lambda res: (
                f"Stubbed {res['stubbed_count']} files ({core.format_bytes(res['bytes_freed'])}), "
                f"cleaned {core.format_bytes(res.get('cleaned_video_bytes', 0))} queued video(s)"
                + (
                    f", and synced R-revision {res['target_revision']}."
                    if res.get("target_revision")
                    else "."
                )
            ),
        )

    def on_sync_revision_clicked(self) -> None:
        if self._report is None:
            return
        dlg = SyncRevisionDialog(self._report.revision_info, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        game_dir = self._report.game_dir
        mc = self.current_mc()
        target_rev = dlg.target_revision

        def run(log: Callable[[str], None]) -> dict:
            return core.execute_sync_revision(
                game_dir,
                self.backup_dir,
                mc,
                revision=target_rev,
                dry_run=False,
                log=log,
            )

        self._start_worker(
            run,
            "Sync Revision / Stop Redownload",
            lambda res: (
                f"Synced R-revision to {res.get('target_revision') or 'unchanged'}, "
                f"cleaned {core.format_bytes(res.get('cleaned_video_bytes', 0))} queued video(s), "
                f"and updated {res.get('manifest_updates', 0)} manifest entries."
            ),
        )

    def on_restore_clicked(self) -> None:
        if self._report is None or not self._report.backup_meta:
            return
        b_ver = str(self._report.backup_meta.get("game_version", "unknown"))
        dlg = RestoreDialog(b_ver, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        game_dir = self._report.game_dir
        mc = self.current_mc()
        remove_stubs = dlg.remove_stubs

        def run(log: Callable[[str], None]) -> dict:
            return core.execute_restore(
                game_dir,
                self.backup_dir,
                mc,
                remove_stubs=remove_stubs,
                dry_run=False,
                log=log,
            )

        self._start_worker(
            run,
            "Restore Backup",
            lambda res: (
                f"Restored {res['restored_files']} manifest file(s)"
                + (
                    f" and removed {res['removed_stubs']} 0-byte stub(s)."
                    if res["removed_stubs"]
                    else "."
                )
            ),
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="PySide6 GUI for Genshin Slimmer (Linux).")
    p.add_argument(
        "--game-dir",
        type=Path,
        default=None,
        help="Path to Genshin Impact folder (auto-detected from AAGL config.json if omitted).",
    )
    p.add_argument(
        "--backup-dir",
        type=Path,
        default=core.DEFAULT_BACKUP_ROOT,
        help=f"Directory to store clean manifest backups (default: {core.DEFAULT_BACKUP_ROOT}).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Genshin Slimmer")
    win = MainWindow(initial_game_dir=args.game_dir, backup_dir=args.backup_dir)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
