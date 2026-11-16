"""CPU Monitor entry point: builds the main window, toolbar and panels.

One QTimer samples every panel each INTERVAL and a faster frame timer scrolls
the plots between samples. While paused, sampling continues but plots freeze.
"""
import sys
from pathlib import Path
from PyQt6.QtWidgets import (QApplication, QMainWindow, QVBoxLayout,
                              QHBoxLayout, QWidget, QLabel, QComboBox,
                              QPushButton)
from PyQt6.QtCore import Qt, QTimer, QSettings
from PyQt6.QtGui import QIcon, QKeySequence, QShortcut

from helpers import (DEFAULT_WINDOW_S, INTERVAL, WINDOW_CHOICES_S,
                     get_power_settings)
from panels import CpuThroughputPanel, CpuTemperaturePanel, RamUtilizationPanel

APP_NAME = "CPU Monitor"
APP_ID = "cpu-monitor"
# Fastest scroll rate; slower windows scroll at about one pixel per frame.
MIN_FRAME_INTERVAL_MS = 33
PROFILE_COLORS = {"performance": "#ff8c42", "balanced": "#e0e0e0",
                  "low-power": "#47d16c", "quiet": "#47d16c"}

DARK_STYLE = """
QMainWindow, QWidget {
    background-color: #1a1a2e;
    color: #e0e0e0;
}
QComboBox, QPushButton {
    background-color: #26264a;
    border: 1px solid #3a3a66;
    border-radius: 4px;
    padding: 3px 10px;
}
QPushButton:checked {
    background-color: #a8662a;
    border-color: #ff8c42;
}
QComboBox QAbstractItemView {
    background-color: #26264a;
    selection-background-color: #3a3a66;
}
QToolButton {
    border: none;
    color: #a0a0c0;
}
QToolButton:hover {
    color: #ffffff;
}
"""


def _window_label(seconds):
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min"


class MainWindow(QMainWindow):
    """
    Top-level window that holds monitoring panels.
    To add a new panel, create a BasePanel subclass and call add_panel().
    """

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.settings = QSettings()
        self.resize(1100, 800)
        geometry = self.settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)

        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(6)
        outer.addLayout(self._build_toolbar())

        self.panel_layout = QVBoxLayout()
        self.panel_layout.setContentsMargins(0, 0, 0, 0)
        self.panel_layout.setSpacing(8)
        outer.addLayout(self.panel_layout, stretch=1)

        self.panels = []
        self.add_panel(CpuThroughputPanel(), stretch=2)
        self.add_panel(CpuTemperaturePanel())
        self.add_panel(RamUtilizationPanel())

        self._on_window_changed(self.window_combo.currentIndex())

        self.timer = QTimer()
        self.timer.timeout.connect(self._tick)
        self.frame_timer = QTimer()
        self.frame_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.frame_timer.timeout.connect(self._scroll)
        self.frame_timer.start(MIN_FRAME_INTERVAL_MS)

        self.timer.start(INTERVAL)
        self._tick()

    def _build_toolbar(self):
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 0, 4, 0)
        bar.addWidget(QLabel("Window:"))

        self.window_combo = QComboBox()
        self.window_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for s in WINDOW_CHOICES_S:
            self.window_combo.addItem(_window_label(s), s)
        saved = self.settings.value("window_s", DEFAULT_WINDOW_S, type=int)
        index = self.window_combo.findData(saved)
        self.window_combo.setCurrentIndex(
            index if index >= 0 else self.window_combo.findData(DEFAULT_WINDOW_S)
        )
        self.window_combo.currentIndexChanged.connect(self._on_window_changed)
        bar.addWidget(self.window_combo)
        bar.addStretch(1)

        self.power_label = QLabel()
        self.power_label.setTextFormat(Qt.TextFormat.RichText)
        self.power_label.setToolTip(f"Sampling every {INTERVAL} ms")
        bar.addWidget(self.power_label)
        bar.addSpacing(12)

        self.pause_button = QPushButton("Pause  (Space)")
        self.pause_button.setCheckable(True)
        self.pause_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.pause_button.toggled.connect(self._on_pause_toggled)
        bar.addWidget(self.pause_button)
        QShortcut(QKeySequence(Qt.Key.Key_Space), self,
                  activated=self.pause_button.toggle)
        return bar

    def add_panel(self, panel, stretch=1):
        self.panels.append(panel)
        self.panel_layout.addWidget(panel, stretch=stretch)

    def _on_window_changed(self, index):
        seconds = self.window_combo.itemData(index)
        self.settings.setValue("window_s", seconds)
        for panel in self.panels:
            panel.set_window(seconds)

    def _on_pause_toggled(self, paused):
        self.pause_button.setText("Resume  (Space)" if paused else "Pause  (Space)")
        self.setWindowTitle(f"{APP_NAME} — paused" if paused else APP_NAME)
        if not paused:
            self._redraw()

    def _update_power_label(self):
        parts = []
        for name, value in get_power_settings():
            color = PROFILE_COLORS.get(value, "#e0e0e0") \
                if name == "Profile" else "#e0e0e0"
            parts.append(f'<span style="color:#8080a0">{name}:</span> '
                         f'<b style="color:{color}">{value}</b>')
        self.power_label.setText("&nbsp;&nbsp;&nbsp;".join(parts))

    def _update_frame_interval(self):
        """Scroll about one pixel per frame: smooth, without repainting more
        often than the eye can see movement."""
        width = max(1.0, self.panels[0].plot_widget.getPlotItem().vb.width())
        ms_per_px = self.window_combo.currentData() * 1000 / width
        interval = int(min(INTERVAL, max(MIN_FRAME_INTERVAL_MS, ms_per_px)))
        if interval != self.frame_timer.interval():
            self.frame_timer.setInterval(interval)

    def _tick(self):
        self._update_power_label()
        self._update_frame_interval()
        for panel in self.panels:
            panel.tick()
        if not self.pause_button.isChecked():
            self._redraw()

    def _scroll(self):
        if not self.pause_button.isChecked():
            for panel in self.panels:
                panel.scroll()

    def _redraw(self):
        for panel in self.panels:
            panel.redraw()

    def closeEvent(self, event):
        self.settings.setValue("geometry", self.saveGeometry())
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setOrganizationName(APP_ID)
    app.setApplicationName(APP_ID)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    icon_path = Path(__file__).with_name("icon.png")
    icon = QIcon(str(icon_path)) if icon_path.exists() else QIcon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    app.setStyleSheet(DARK_STYLE)
    window = MainWindow()
    if not icon.isNull():
        window.setWindowIcon(icon)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
