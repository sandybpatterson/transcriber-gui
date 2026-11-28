"""Dark mode palette for Scribe Studio (added November 2026).

Applied once, globally, from main.py via app.setStyleSheet(DARK_STYLESHEET).
Palette (exact hex values from the redesign):
  canvas #0B0F17, panels #111827, hairline borders #1E293B,
  input wells #0B0F17 with #334155 borders, primary text #F1F5F9,
  muted metadata #94A3B8, primary blue accent #2563EB.
"""
from __future__ import annotations

DARK_STYLESHEET = """
QMainWindow, QDialog, QWidget {
    background-color: #0B0F17;
    color: #F1F5F9;
}
QTabWidget::pane {
    background-color: #0B0F17;
    border: 1px solid #1E293B;
}
QTabBar::tab {
    background-color: #111827;
    color: #94A3B8;
    border: 1px solid #1E293B;
    padding: 6px 14px;
}
QTabBar::tab:selected {
    background-color: #0B0F17;
    color: #F1F5F9;
    border-bottom: 2px solid #2563EB;
}
QLineEdit, QTextEdit, QComboBox, QListWidget, QTableWidget {
    background-color: #0B0F17;
    color: #F1F5F9;
    border: 1px solid #334155;
}
QComboBox::drop-down {
    border: none;
}
QHeaderView::section {
    background-color: #111827;
    color: #F1F5F9;
    border: 1px solid #1E293B;
    padding: 4px;
}
QPushButton {
    background-color: #111827;
    color: #F1F5F9;
    border: 1px solid #334155;
    padding: 5px 12px;
}
QPushButton:hover {
    border-color: #2563EB;
}
QPushButton:pressed {
    background-color: #2563EB;
}
QPushButton:disabled {
    color: #94A3B8;
}
QPushButton:checked {
    background-color: #2563EB;
    border-color: #2563EB;
}
QLabel {
    color: #F1F5F9;
}
QCheckBox {
    color: #F1F5F9;
}
QProgressBar {
    background-color: #111827;
    border: 1px solid #1E293B;
}
QProgressBar::chunk {
    background-color: #2563EB;
}
QSplitter::handle {
    background-color: #1E293B;
}
QTableWidget::item:selected {
    background-color: #2563EB;
}
"""
