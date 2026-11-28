"""Dark / light themes: flat neutral surfaces, 1px borders, one restrained accent.

No gradients, glow, glassmorphism or decorative chrome - this is a dense utility UI.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication


@dataclass(frozen=True, slots=True)
class Theme:
    name: str
    bg: str  # window background
    surface: str  # panels, inputs, table body
    surface_alt: str  # headers, toolbar, hover
    border: str
    text: str
    text_muted: str
    accent: str
    accent_text: str
    success: str
    danger: str
    warning: str
    selection: str  # selected row
    track: str  # empty progress track


DARK = Theme(
    "dark", bg="#18181B", surface="#1C1C1F", surface_alt="#202023", border="#2E2E33",
    text="#E4E4E7", text_muted="#8B8B94", accent="#3B82C4", accent_text="#FFFFFF",
    success="#3FA66B", danger="#D9534F", warning="#C99A2E", selection="#2A3A4A", track="#2A2A2E",
)
LIGHT = Theme(
    "light", bg="#F4F4F5", surface="#FFFFFF", surface_alt="#F4F4F5", border="#D9D9DE",
    text="#18181B", text_muted="#6B6B74", accent="#1F6FB5", accent_text="#FFFFFF",
    success="#2E8B57", danger="#C23B37", warning="#A87A12", selection="#DCE9F5", track="#E4E4E7",
)

_current: Theme = DARK


def current() -> Theme:
    return _current


def resolve(mode: str) -> Theme:
    """``mode`` is "dark", "light" or "system"."""
    if mode == "dark":
        return DARK
    if mode == "light":
        return LIGHT
    try:
        scheme = QGuiApplication.styleHints().colorScheme()
        return LIGHT if scheme == Qt.ColorScheme.Light else DARK
    except Exception:
        return DARK


def ui_font() -> QFont:
    font = QFont()
    families = (
        ["Segoe UI Variable Text", "Segoe UI", "Inter"] if sys.platform == "win32"
        else ["Inter", "Segoe UI", "Noto Sans", "DejaVu Sans"]
    )
    font.setFamilies(families)
    font.setPointSizeF(9.0)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


def tabular(font: QFont) -> QFont:
    """Equal-width digits (``font-variant-numeric: tabular-nums``) for sizes, speeds and ETAs."""
    f = QFont(font)
    try:
        f.setFeature("tnum", 1)  # Qt >= 6.7
    except Exception:
        pass
    return f


def apply_theme(app: QApplication, mode: str = "system") -> Theme:
    global _current
    theme = resolve(mode)
    _current = theme
    app.setStyle("Fusion")
    app.setFont(ui_font())
    pal = QPalette()
    role = QPalette.ColorRole
    for r, c in {
        role.Window: theme.bg, role.WindowText: theme.text, role.Base: theme.surface,
        role.AlternateBase: theme.surface_alt, role.Text: theme.text, role.Button: theme.surface_alt,
        role.ButtonText: theme.text, role.ToolTipBase: theme.surface, role.ToolTipText: theme.text,
        role.Highlight: theme.accent, role.HighlightedText: theme.accent_text,
        role.PlaceholderText: theme.text_muted, role.Link: theme.accent,
    }.items():
        pal.setColor(r, QColor(c))
    for r in (role.Text, role.ButtonText, role.WindowText):
        pal.setColor(QPalette.ColorGroup.Disabled, r, QColor(theme.text_muted))
    app.setPalette(pal)
    app.setStyleSheet(stylesheet(theme))
    return theme


def stylesheet(t: Theme) -> str:
    return f"""
* {{ outline: 0; }}
QMainWindow, QDialog, QWidget#root {{ background: {t.bg}; color: {t.text}; }}
QWidget {{ color: {t.text}; }}
QToolTip {{ background: {t.surface}; color: {t.text}; border: 1px solid {t.border}; padding: 3px 6px; }}

QToolBar {{ background: {t.surface_alt}; border: 0; border-bottom: 1px solid {t.border}; padding: 3px 6px; spacing: 2px; }}
QToolBar::separator {{ background: {t.border}; width: 1px; margin: 4px 6px; }}
QToolButton {{ background: transparent; border: 1px solid transparent; border-radius: 3px; padding: 4px 8px; }}
QToolButton:hover {{ background: {t.selection}; border-color: {t.border}; }}
QToolButton:pressed {{ background: {t.track}; }}
QToolButton:disabled {{ color: {t.text_muted}; }}

QStatusBar {{ background: {t.surface_alt}; border-top: 1px solid {t.border}; color: {t.text_muted}; }}
QStatusBar::item {{ border: 0; }}
QStatusBar QLabel {{ color: {t.text_muted}; padding: 0 6px; }}

QSplitter::handle {{ background: {t.border}; }}
QSplitter::handle:horizontal {{ width: 1px; }}
QSplitter::handle:vertical {{ height: 1px; }}

QTreeView, QTableView, QListView, QTreeWidget, QListWidget {{
    background: {t.surface}; alternate-background-color: {t.surface}; border: 0;
    selection-background-color: {t.selection}; selection-color: {t.text};
}}
QTreeView#sidebar {{ background: {t.surface_alt}; padding: 4px 0; }}
QTreeView#sidebar::item {{ padding: 4px 6px; border-radius: 0; }}
QTreeView#sidebar::item:hover {{ background: {t.track}; }}
QTreeView#sidebar::item:selected {{ background: {t.selection}; color: {t.text}; }}
QTableView {{ gridline-color: {t.border}; }}
QTableView::item {{ padding: 0 6px; border: 0; border-bottom: 1px solid {t.border}; }}
QHeaderView {{ background: {t.surface_alt}; }}
QHeaderView::section {{
    background: {t.surface_alt}; color: {t.text_muted}; border: 0; border-right: 1px solid {t.border};
    border-bottom: 1px solid {t.border}; padding: 4px 8px; font-weight: 600;
}}

QPushButton {{
    background: {t.surface_alt}; border: 1px solid {t.border}; border-radius: 3px; padding: 4px 14px; min-height: 20px;
}}
QPushButton:hover {{ border-color: {t.accent}; }}
QPushButton:pressed {{ background: {t.track}; }}
QPushButton:disabled {{ color: {t.text_muted}; }}
QPushButton:default, QPushButton#primary {{ background: {t.accent}; color: {t.accent_text}; border-color: {t.accent}; }}
QPushButton#primary:disabled {{ background: {t.track}; color: {t.text_muted}; border-color: {t.border}; }}
QPushButton#link {{ background: transparent; border: 0; color: {t.accent}; padding: 2px 4px; text-align: left; }}

QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTimeEdit {{
    background: {t.surface}; border: 1px solid {t.border}; border-radius: 3px; padding: 3px 6px;
    selection-background-color: {t.accent}; selection-color: {t.accent_text};
}}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTimeEdit:focus {{ border-color: {t.accent}; }}
QLineEdit:read-only {{ background: {t.surface_alt}; }}
QComboBox::drop-down {{ border: 0; width: 18px; }}
QComboBox QAbstractItemView {{ background: {t.surface}; border: 1px solid {t.border}; selection-background-color: {t.selection}; selection-color: {t.text}; }}

QCheckBox, QRadioButton {{ spacing: 6px; }}
QGroupBox {{ border: 1px solid {t.border}; border-radius: 3px; margin-top: 10px; padding: 10px 8px 6px 8px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 4px; color: {t.text_muted}; }}

QTabWidget::pane {{ border: 1px solid {t.border}; top: -1px; background: {t.bg}; }}
QTabBar::tab {{ background: transparent; border: 1px solid transparent; padding: 5px 14px; color: {t.text_muted}; }}
QTabBar::tab:selected {{ color: {t.text}; border: 1px solid {t.border}; border-bottom-color: {t.bg}; background: {t.bg}; }}
QTabBar::tab:hover:!selected {{ color: {t.text}; }}

QMenu {{ background: {t.surface}; border: 1px solid {t.border}; padding: 3px 0; }}
QMenu::item {{ padding: 5px 24px 5px 20px; }}
QMenu::item:selected {{ background: {t.selection}; }}
QMenu::item:disabled {{ color: {t.text_muted}; }}
QMenu::separator {{ height: 1px; background: {t.border}; margin: 3px 0; }}

QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}
QScrollBar::handle {{ background: {t.border}; border-radius: 0; min-height: 24px; min-width: 24px; }}
QScrollBar::handle:hover {{ background: {t.text_muted}; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; border: 0; width: 0; height: 0; }}

QFrame#banner {{ background: {t.surface_alt}; border: 0; border-bottom: 1px solid {t.border}; }}
QLabel#muted {{ color: {t.text_muted}; }}
QLabel#heading {{ font-weight: 600; }}
QLabel#error {{ color: {t.danger}; }}
QWidget#details {{ background: {t.surface_alt}; border-top: 1px solid {t.border}; }}
"""
