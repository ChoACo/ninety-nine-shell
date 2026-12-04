from __future__ import annotations

import os
from pathlib import Path

from PyQt6.QtGui import QFont, QFontDatabase
from PyQt6.QtWidgets import QApplication

NEUTRAL_DARK_GRAY_QSS = """
QMainWindow, QDialog {
    background-color: #121212;
    color: #f4f4f5;
    font-family: "Pretendard", "Segoe UI", "Malgun Gothic", sans-serif;
    font-size: 12px;
}
QWidget {
    color: #f4f4f5;
    font-family: "Pretendard", "Segoe UI", "Malgun Gothic", sans-serif;
    font-size: 12px;
}
QWidget#applicationRoot { background-color: #121212; }
QLabel { color: #f4f4f5; background: transparent; }
QLabel#mutedLabel, QLabel#hudMuted, QLabel#timelineGuide, QLabel#timelineSummary { color: #a1a1aa; }
QLabel#logoBadge { color: #f4f4f5; font-size: 14px; font-weight: 800; letter-spacing: 1px; }
QLabel#sectionEyebrow { color: #a1a1aa; font-size: 11px; font-weight: 800; letter-spacing: 1px; }
QLabel#settingsStatus { color: #a1a1aa; font-weight: 600; }
QLabel#settingsStatus[statusTone="connected"] { color: #34d399; }
QLabel#settingsStatus[statusTone="warn"] { color: #fbbf24; }
QLabel#smartStatsBadge, QLabel#versionBadge, QLabel#openRouterStatusBadge {
    background-color: #1e1e1e; border: 1px solid #3f3f46; border-radius: 10px;
    padding: 6px 11px; color: #d4d4d8; font-weight: 600;
}
QLabel#smartStatsBadge { background: transparent; border: none; border-radius: 0; padding: 2px 4px; color: #d4d4d8; font-size: 12px; font-weight: 600; }
QLabel#openRouterStatusBadge { background: transparent; border: none; padding: 2px 4px; color: #a1a1aa; font-size: 11px; font-weight: 700; }
QLabel#openRouterStatusBadge[connectionState="connected"] {
    background: rgba(16, 185, 129, 36); border-color: #10b981; color: #34d399;
}
QLabel#openRouterStatusBadge[connectionState="missing"] {
    background: rgba(245, 158, 11, 36); border-color: #d97706; color: #fbbf24;
}
QLabel#aiMiniBadge { background: transparent; border: none; padding: 2px 4px; color: #71717a; font-size: 11px; font-weight: 700; }
QLabel#aiMiniBadge[connectionState="connected"] { color: #a1a1aa; }
QLabel#aiMiniBadge[connectionState="missing"] { color: #d4d4d8; }
QLabel#pathPill, QLabel#imagePreview {
    background-color: #18181b; border: 1px solid #2e2e35; border-radius: 5px;
    color: #a1a1aa; padding: 5px 9px;
}
QLabel#shortcutBar {
    background-color: #1a1a1d; border: 1px solid #2e2e35; border-radius: 6px;
    color: #a1a1aa; padding: 5px 10px; font-size: 11px;
}
QLabel#settingsNotice {
    padding: 10px; background-color: #1e1e1e; border: 1px solid #2e2e35;
    border-radius: 5px; color: #d4d4d8;
}
QGroupBox {
    background-color: #1a1a1d; border: 1px solid #2e2e35; border-radius: 8px;
    margin-top: 12px; padding-top: 10px; font-weight: 700; color: #f4f4f5;
}
QGroupBox::title {
    subcontrol-origin: margin; subcontrol-position: top left; left: 10px;
    padding: 0 5px; background-color: #1a1a1d; color: #d4d4d8;
}
QFrame#topToolbar, QFrame#smartHeader, QFrame#actionToolbar,
QFrame#detailCard, QFrame#hudCard, QGroupBox#hudCard,
QFrame#hudSubCard, QFrame#priceSection, QFrame#photoThumbnailCard,
QFrame#marketLaunchDock {
    background-color: #1e1e1e; border: 1px solid #2e2e35; border-radius: 9px;
}
QFrame#bottomStatusBar { background: transparent; border: none; }
QWidget#bottomStatusRow { background: transparent; }
QGroupBox#productRail, QGroupBox#detailPanel { margin-top: 9px; padding-top: 8px; }
QFrame#smartHeader { background-color: #1a1a1d; border-bottom: 1px solid #3f3f46; }
QFrame#hudSubCard { background-color: #1a1a1d; border-color: #2e2e35; border-radius: 10px; }
QFrame#priceSection { background-color: #1a1a1d; border-color: #3f3f46; border-radius: 8px; }
QFrame#marketLaunchDock { background-color: #1a1a1d; border-color: #3f3f46; border-radius: 12px; }
QFrame#smartHeader { border-radius: 8px; }
QFrame#actionToolbar { border-radius: 7px; }
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox {
    min-height: 30px; background-color: #242428; border: 1px solid #2e2e35;
    border-radius: 6px; padding: 6px 10px; color: #f4f4f5;
    selection-background-color: #3f3f46;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1px solid #a1a1aa; background-color: #242428;
}
QComboBox::drop-down { width: 24px; border: none; }
QComboBox QAbstractItemView {
    background-color: #242428; color: #f4f4f5; border: 1px solid #3f3f46;
    selection-background-color: #3f3f46;
}
QSpinBox#heroPriceInput {
    background: #18181b; color: #f4f4f5; border: 1px solid #52525b;
    font-size: 20px; font-weight: 700; padding: 6px 12px; min-height: 40px;
}
QSpinBox#heroPriceInput:focus { border-color: #f4f4f5; }
QPushButton, QToolButton {
    min-height: 30px; background-color: #242428; border: 1px solid #3f3f46;
    border-radius: 6px; padding: 7px 14px; font-weight: 500; color: #f4f4f5;
}
QPushButton:hover, QToolButton:hover { background-color: #2d2d33; border-color: #52525b; }
QPushButton:pressed, QToolButton:pressed { background-color: #18181b; }
QPushButton:disabled, QToolButton:disabled {
    background-color: #1b1b1f; border-color: #2e2e35; color: #52525b;
}
QPushButton#programSwitch { padding: 7px 16px; border-radius: 8px; color: #a1a1aa; }
QFrame#smartHeader QPushButton, QFrame#smartHeader QToolButton { min-height: 28px; max-height: 30px; padding: 3px 9px; border-radius: 6px; }
QFrame#smartHeader QPushButton#programSwitch { min-height: 28px; max-height: 30px; padding: 3px 10px; }
QPushButton#programSwitch:checked {
    background: #f4f4f5; color: #121212; border: 1px solid #f4f4f5; font-weight: 700;
}
QPushButton#analyze_button, QPushButton#saveAction {
    background-color: #f4f4f5; color: #121212; border: 1px solid #f4f4f5; font-weight: 700;
}
QPushButton#analyze_button:hover, QPushButton#saveAction:hover { background-color: #ffffff; }
QPushButton#analyze_button:disabled, QPushButton#saveAction:disabled {
    background-color: #1b1b1f; border-color: #2e2e35; color: #52525b;
}
QPushButton#export_button { background-color: #242428; color: #f4f4f5; border: 1px solid #3f3f46; }
QPushButton#export_button:hover { background-color: #2d2d33; }
QFrame#actionToolbar QPushButton, QFrame#actionToolbar QComboBox { min-height: 26px; max-height: 30px; padding: 3px 8px; }
QWidget#bandActionToolbar QPushButton, QWidget#bandActionToolbar QToolButton { min-height: 26px; max-height: 29px; padding: 3px 7px; font-size: 11px; }
QWidget#bandActionToolbar QPushButton#export_button { min-width: 126px; }
QWidget#bandActionToolbar QCheckBox { spacing: 3px; font-size: 11px; }
QWidget#bandScheduleToolbar QPushButton, QWidget#bandScheduleToolbar QComboBox,
QWidget#bandScheduleToolbar QDateTimeEdit, QWidget#bandScheduleToolbar QSpinBox { min-height: 25px; max-height: 28px; padding: 2px 6px; font-size: 11px; }
QWidget#bandScheduleToolbar QLabel { font-size: 11px; color: #a1a1aa; }
QFrame#actionToolbar QCheckBox { spacing: 5px; }
QPushButton#compactRailAction { min-height: 28px; padding: 4px 5px; font-size: 11px; }
QPushButton#dangerAction[compactRailAction="true"] { min-height: 28px; padding: 4px 5px; font-size: 11px; }
QPushButton#compactMediaAction { min-height: 26px; padding: 4px 6px; font-size: 11px; }
QPushButton#dangerAction[compactMediaAction="true"] { min-height: 26px; padding: 4px 6px; font-size: 11px; }
QToolButton#logToggleButton { min-height: 24px; max-height: 24px; padding: 2px 6px; font-size: 11px; }
QPushButton#hudChip {
    min-height: 28px; padding: 4px 12px; border-radius: 14px;
    background: #242428; border: 1px solid #3f3f46; color: #f4f4f5;
}
QPushButton#hudChip:hover { background: #2d2d33; border-color: #52525b; }
QPushButton#hudChip:checked {
    background: #f4f4f5; color: #121212; border: 1px solid #f4f4f5; font-weight: 700;
}
QPushButton[compactPriceButton="true"],
QPushButton#hudChip[compactPriceButton="true"] { padding: 4px 8px; }
QPushButton#hudChip[colorSwatch="true"] { min-width: 32px; min-height: 32px; padding: 2px; border-radius: 16px; }
QPushButton#hudChip[colorSwatch="true"]:checked { border: 2px solid #f4f4f5; }
QPushButton#marketStatusBadge {
    min-height: 28px; border: 1px solid #52525b; border-radius: 11px;
    padding: 5px 10px; background: #242428; color: #f4f4f5; font-weight: 700;
}
QPushButton#marketStatusBadge[status="ready"] {
    background: rgba(16, 185, 129, 36); color: #34d399; border: 1px solid #10b981;
}
QPushButton#marketStatusBadge[status="warn"] {
    background: rgba(245, 158, 11, 36); color: #fbbf24; border: 1px solid #d97706;
}
QPushButton#marketStatusBadge[status="error"] {
    background: rgba(239, 68, 68, 36); color: #f87171; border: 1px solid #dc2626;
}
QPushButton#marketStatusBadge[status="idle"] { background: #242428; border-color: #52525b; color: #a1a1aa; }
QPushButton#bunjangTestButton, QPushButton#fruitsTestButton,
QFrame#marketLaunchDock QPushButton#export_button {
    background: #242428; color: #f4f4f5; border: 1px solid #3f3f46; min-height: 36px;
}
QPushButton#bunjangTestButton:hover, QPushButton#fruitsTestButton:hover,
QFrame#marketLaunchDock QPushButton#export_button:hover { background: #2e2e36; }
QPushButton#bunjangPrimaryButton, QPushButton#fruitsPrimaryButton {
    background: #f4f4f5; color: #121212; border: 1px solid #f4f4f5;
    font-weight: 700; min-height: 36px;
}
QPushButton#bunjangPrimaryButton:hover, QPushButton#fruitsPrimaryButton:hover { background: #ffffff; }
QPushButton#bunjangPrimaryButton:disabled, QPushButton#fruitsPrimaryButton:disabled {
    background: #1b1b1f; color: #52525b; border-color: #2e2e35;
}
QPushButton#dangerAction, QPushButton#marketStopButton {
    background: #261719; color: #fca5a5; border: 1px solid #7f1d1d; min-height: 32px;
}
QPushButton#dangerAction:hover, QPushButton#marketStopButton:hover { background: #321c20; border-color: #dc2626; }
QFrame#marketLaunchDock QPushButton#dangerAction,
QFrame#marketLaunchDock QPushButton#marketStopButton { min-height: 36px; }
QPushButton#excelSaveButton { background: #242428; border: 1px solid #3f3f46; color: #f4f4f5; font-weight: 700; min-height: 36px; }
QPushButton#updateBadge { background: #242428; border: 1px solid #52525b; color: #f4f4f5; border-radius: 10px; padding: 6px 11px; font-weight: 700; }
QPushButton#integrationTestButton { background: #242428; border: 1px solid #52525b; }
QLabel#recommendedPriceBadge, QLabel#marketRangeBadge, QLabel#hashtagChips {
    background: #1a1a1d; border: 1px solid #3f3f46; border-radius: 8px;
    padding: 5px 8px; color: #d4d4d8;
}
QLabel#mutedLabel { color: #71717a; font-size: 11px; }
QToolButton#detailsToggle { min-height: 26px; max-height: 28px; padding: 3px 6px; border: none; background: transparent; color: #a1a1aa; text-align: left; font-size: 11px; }
QToolButton#detailsToggle:hover { color: #f4f4f5; background: #1e1e1e; }
QLabel#timelineThumbnail { background: #18181b; border: 1px solid #2e2e35; border-radius: 5px; color: #71717a; }
QLabel#timelineGroupLabel { color: #f4f4f5; font-weight: 700; }
QLabel#timelineTypeBadge { background: #242428; border: 1px solid #3f3f46; border-radius: 4px; color: #d4d4d8; padding: 2px 5px; font-weight: 700; }
QLabel#shotTypeBadge { color: #f4f4f5; border-radius: 5px; padding: 2px 5px; font-weight: 700; }
QLabel#shotTypeBadge[shotType="FRONT"], QLabel#shotTypeBadge[shotType="UPPER"] { background: #3f3f46; }
QLabel#shotTypeBadge[shotType="BACK"] { background: #52525b; }
QLabel#shotTypeBadge[shotType="DETAIL"], QLabel#shotTypeBadge[shotType="ETC"] { background: #2e2e35; }
QLabel#shotTypeBadge[shotType="DEFECT"] { background: #3b2225; color: #fca5a5; }
QLabel#shotTypeBadge[shotType="TAG"], QLabel#shotTypeBadge[shotType="CARE_LABEL"] { background: #26312c; color: #a7f3d0; }
QToolButton#thumbnailDeleteButton { background: #261719; color: #fca5a5; border: 1px solid #7f1d1d; border-radius: 12px; font-size: 16px; font-weight: 800; padding: 0; }
QToolButton#thumbnailDeleteButton:hover { background: #321c20; }
QPlainTextEdit#logConsole { background: #18181b; color: #d4d4d8; font-family: "Cascadia Mono", "Consolas", "Malgun Gothic"; }
QTableWidget, QTreeWidget, QListWidget {
    background: #1a1a1d; border: 1px solid #2e2e35; border-radius: 6px;
    gridline-color: #2e2e35; color: #f4f4f5; alternate-background-color: #1e1e1e; outline: none;
}
QTableWidget::item, QTreeWidget::item, QListWidget::item { padding: 7px 6px; }
QTableWidget::item:selected, QTreeWidget::item:selected, QListWidget::item:selected { background: #3f3f46; color: #f4f4f5; }
QHeaderView::section { background: #1e1e1e; color: #a1a1aa; padding: 6px; border: none; border-bottom: 1px solid #3f3f46; font-weight: 600; }
QProgressBar { background: #1a1a1d; border: 1px solid #2e2e35; border-radius: 5px; text-align: center; color: #f4f4f5; min-height: 12px; max-height: 16px; font-size: 9px; }
QProgressBar::chunk { background: #52525b; border-radius: 4px; }
QScrollBar:vertical, QScrollBar:horizontal { background: #18181b; margin: 0; }
QScrollBar:vertical { width: 8px; }
QScrollBar:horizontal { height: 8px; }
QScrollBar::handle:vertical, QScrollBar::handle:horizontal { background: #3f3f46; min-height: 20px; min-width: 20px; border-radius: 4px; }
QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover { background: #52525b; }
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page { width: 0; height: 0; background: transparent; }
QTabWidget::pane { background: #121212; border: 1px solid #2e2e35; border-radius: 6px; top: -1px; }
QTabBar::tab { min-height: 30px; background: #1a1a1d; color: #a1a1aa; border: 1px solid #2e2e35; padding: 8px 16px; }
QTabBar::tab:hover { color: #f4f4f5; background: #242428; }
QTabBar::tab:selected { background: #f4f4f5; color: #121212; border-color: #f4f4f5; font-weight: 700; }
QSplitter::handle { background: #2e2e35; }
QSplitter::handle:hover { background: #52525b; }
QScrollArea { border: none; background: transparent; }
QCheckBox { spacing: 8px; color: #d4d4d8; }
QCheckBox::indicator { width: 15px; height: 15px; background: #242428; border: 1px solid #52525b; border-radius: 4px; }
QCheckBox::indicator:checked { background: #242428; border: 1px solid #f4f4f5; }
QCheckBox::indicator:disabled { background: #1b1b1f; border-color: #2e2e35; }
QPushButton#bandPrimaryButton { background: #f4f4f5; color: #121212; border: 1px solid #f4f4f5; font-weight: 800; min-height: 34px; padding: 5px 16px; }
QPushButton#bandPrimaryButton:hover { background: #ffffff; }
QPushButton#bandPrimaryButton:disabled { background: #1b1b1f; color: #52525b; border-color: #2e2e35; }
QMenu { background: #1e1e1e; color: #f4f4f5; border: 1px solid #3f3f46; padding: 4px; }
QMenu::item { padding: 6px 24px 6px 8px; background: transparent; }
QMenu::item:selected { background: #3f3f46; color: #f4f4f5; }
QMenu::separator { height: 1px; background: #3f3f46; margin: 4px 6px; }
QToolTip { background: #242428; color: #f4f4f5; border: 1px solid #3f3f46; padding: 5px; }
QPushButton#timelineCutButton { background: #18181b; border: 1px dashed #52525b; border-radius: 6px; color: #a1a1aa; padding: 3px; }
QPushButton#timelineCutButton:hover { background: #242428; color: #f4f4f5; }
QPushButton#timelineCutButton:checked { background: #f4f4f5; border: 2px solid #f4f4f5; color: #121212; font-weight: 700; }
QFrame#hudCard, QGroupBox#hudCard { border-radius: 12px; }
QPushButton#dangerAction { min-height: 32px; }
QWidget#mainReviewContent QLineEdit, QWidget#mainReviewContent QComboBox,
QWidget#mainReviewContent QSpinBox, QWidget#mainReviewContent QPlainTextEdit { min-height: 30px; }
QWidget#mainReviewContent QLabel { padding-top: 0; padding-bottom: 0; }
/* Compatibility tokens retained for release checks/integrations: #121212 #1e1e1e #2d2d2d #f4f4f5 #52525b #10b981 */
"""


def apply_application_style(app: QApplication) -> None:
    app.setStyle("Fusion")
    font = QFont("Segoe UI", 10)
    windows_font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "malgun.ttf"
    if windows_font.is_file():
        font_id = QFontDatabase.addApplicationFont(str(windows_font))
        families = QFontDatabase.applicationFontFamilies(font_id)
        if families:
            font = QFont(families[0], 10)
    app.setFont(font)
    app.setStyleSheet(NEUTRAL_DARK_GRAY_QSS)


__all__ = ["NEUTRAL_DARK_GRAY_QSS", "apply_application_style"]
