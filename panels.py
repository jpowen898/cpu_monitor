"""Monitoring panels shown in the CPU Monitor main window.

Each panel keeps MAX_SAMPLES of history in numpy ring buffers, plotted at the
real time each sample was taken. MainWindow calls tick() every INTERVAL to
record and replot, and scroll() every frame to shift the plotted items left so
the chart flows smoothly between samples. The view range itself stays fixed,
which lets the axes and grid be cached instead of repainted every frame.
"""
import time

import numpy as np
import pyqtgraph as pg
import psutil
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
                              QLabel, QSizePolicy, QToolButton, QGraphicsItem)
from PyQt6.QtCore import Qt, QSettings
from PyQt6.QtGui import QColor, QFont, QFontMetrics

from helpers import (
    DEFAULT_WINDOW_S,
    FAN_RANGE_RPM,
    FREQ_LEARN_SAMPLES,
    INTERVAL,
    MAX_SAMPLES,
    N_CORES,
    TEMP_RANGE_C,
    get_cpu_limits,
    get_cpu_temperature_c,
    get_fan_rpm,
    get_freqs,
    load_learned_max_freq,
    save_learned_max_freq,
)

INTERVAL_S = INTERVAL / 1000.0
AXIS_WIDTH = 60
# Fraction of headroom above a fixed y range so its top tick label is drawn.
Y_HEADROOM = 1.05
_T0 = time.monotonic()


def clock():
    """Seconds since startup; the x coordinate used by every plot."""
    return time.monotonic() - _T0
PLOT_BG = "#1e1e1e"


def _push(buf, value):
    """Shift a ring buffer left along its last axis and append value."""
    buf[..., :-1] = buf[..., 1:]
    buf[..., -1] = value


class TimeAxis(pg.AxisItem):
    """Bottom axis that labels ticks as seconds before now."""

    def tickStrings(self, values, scale, spacing):
        return ["now" if abs(v) < 1e-6 else f"{v:g}s" for v in values]


# =============================================================================
# FlowGrid — reflows children into columns that fit the available width
# =============================================================================
class FlowGrid(QWidget):
    """A container that arranges child widgets in a grid, reflowing the
    number of columns to fit the current width."""

    ROW_HEIGHT = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []
        self._grid = QGridLayout(self)
        self._grid.setSpacing(2)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._item_min_width = 200
        self._cols = 1
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

    def add_item(self, widget):
        self._items.append(widget)
        self._grid.addWidget(widget, len(self._items) - 1, 0)

    def set_item_min_width(self, w):
        self._item_min_width = w

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow()

    def _reflow(self):
        if not self._items:
            return
        cols = max(1, self.width() // self._item_min_width)
        if cols == self._cols:
            return
        self._cols = cols
        for i, widget in enumerate(self._items):
            r, c = divmod(i, cols)
            self._grid.removeWidget(widget)
            self._grid.addWidget(widget, r, c)
        self._update_fixed_height()

    def _update_fixed_height(self):
        rows = (len(self._items) + self._cols - 1) // self._cols
        self.setFixedHeight(rows * self.ROW_HEIGHT + 4)

    def showEvent(self, event):
        super().showEvent(event)
        self._reflow()
        self._update_fixed_height()


# =============================================================================
# BasePanel — subclass this to add new monitoring panels
# =============================================================================
class BasePanel(QWidget):
    """
    Base class for a monitoring panel: a header row (title + live readout),
    a time-series plot, and optional widgets below it. Subclasses implement
    sample() to record a reading and redraw() to push it to the screen.
    """

    def __init__(self, title="", parent=None):
        super().__init__(parent)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(4, 4, 4, 4)
        self._layout.setSpacing(4)
        self.window_s = DEFAULT_WINDOW_S
        self.scroll_items = []
        # Pre-filled with evenly spaced past times so fills are valid at start.
        self.times = (np.arange(MAX_SAMPLES) - MAX_SAMPLES) * INTERVAL_S

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        title_label = QLabel(title)
        title_label.setFont(QFont("sans-serif", 12, QFont.Weight.Bold))
        header.addWidget(title_label)
        header.addStretch(1)
        self.readout = QLabel()
        self.readout.setFont(QFont("monospace", 10, QFont.Weight.Bold))
        self.readout.setTextFormat(Qt.TextFormat.RichText)
        header.addWidget(self.readout)
        self._layout.addLayout(header)

    def _make_plot(self, left_label):
        """Create a plot with a shared look and fixed axis widths so the
        time axes of all panels line up vertically."""
        self.time_axis = TimeAxis("bottom")
        plot = pg.PlotWidget(axisItems={"bottom": self.time_axis})
        plot.setBackground(PLOT_BG)
        plot.showGrid(x=True, y=True, alpha=0.15)
        plot.setLabel("left", left_label)
        plot.setMouseEnabled(x=False, y=False)
        plot.disableAutoRange()
        plot.hideButtons()
        plot.setMenuEnabled(False)
        plot.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        plot.setMinimumHeight(100)
        item = plot.getPlotItem()
        item.showAxis("right")
        item.getAxis("left").setWidth(AXIS_WIDTH)
        item.getAxis("right").setWidth(AXIS_WIDTH)
        item.getAxis("right").setStyle(showValues=False)
        # Axes also draw the grid over the plot area, so without a cache their
        # labels would be re-rendered on every scroll frame.
        for name in ("left", "right", "bottom"):
            item.getAxis(name).setCacheMode(
                QGraphicsItem.CacheMode.DeviceCoordinateCache
            )
        self._layout.addWidget(plot, stretch=1)
        self.plot_widget = plot
        return plot

    def sizeHint(self):
        # PlotWidget's large default hint makes QBoxLayout ignore stretch
        # factors; hinting the minimum lets panels share height evenly.
        return self.minimumSizeHint()

    def set_window(self, seconds):
        self.window_s = seconds
        self.plot_widget.setXRange(-seconds, 0, padding=0)
        self.redraw()
        self.scroll()

    def tick(self):
        _push(self.times, clock())
        self.sample()

    def scroll(self):
        """Shift plotted items so x=0 is the current time. The right edge
        trails the clock by one interval so each new point slides in from the
        edge instead of popping into view."""
        offset = INTERVAL_S - clock()
        for item in self.scroll_items:
            item.setPos(offset, 0)

    def visible(self, buf):
        """Return (times, values) for the samples inside the current window,
        plus a couple beyond its left edge so the plot reaches the edge."""
        n = min(MAX_SAMPLES, int(self.window_s / INTERVAL_S) + 3)
        return self.times[-n:], buf[..., -n:]

    def sample(self):
        raise NotImplementedError

    def redraw(self):
        raise NotImplementedError


# =============================================================================
# CpuThroughputPanel — stacked effective‑GHz chart + per‑core key
# =============================================================================
class CpuThroughputPanel(BasePanel):

    def __init__(self, parent=None):
        super().__init__(
            "CPU Effective Throughput  (Utilization × Frequency)", parent
        )
        self.colors = [QColor.fromHsvF(i / N_CORES, 0.7, 0.85)
                       for i in range(N_CORES)]

        self.eff_history = np.zeros((N_CORES, MAX_SAMPLES))
        self.freq_total_history = np.full(MAX_SAMPLES, np.nan)
        self.ema_alpha = 0.9  # Smoothing factor (higher = more responsive)
        self.utils = [0.0] * N_CORES
        self.freqs = [0.0] * N_CORES
        self.limit_text = "No"

        # --- Learned max frequency (persisted high water mark) ---
        saved_max = load_learned_max_freq()
        if saved_max is not None:
            # Pre-fill so the percentile is stable from the first tick.
            self.freq_window = np.full(FREQ_LEARN_SAMPLES, saved_max)
            self.smoothed_max_freq = saved_max
            self.high_water_mark = saved_max
        else:
            self.freq_window = np.zeros(FREQ_LEARN_SAMPLES)
            self.smoothed_max_freq = 0.0
            self.high_water_mark = 0.0
        # The high water mark only moves once a full window of real samples
        # has been seen, so startup spikes can't inflate it.
        self._samples_seen = 0

        plot = self._make_plot("GHz (effective)")

        # Stacked area: N+1 boundary curves, N fill regions
        self.curves = [pg.PlotCurveItem(pen=pg.mkPen(None))
                       for _ in range(N_CORES + 1)]
        for curve in self.curves:
            plot.addItem(curve)
        for i, c in enumerate(self.colors):
            fill = pg.FillBetweenItem(
                self.curves[i], self.curves[i + 1],
                brush=pg.mkBrush(c.red(), c.green(), c.blue(), 160),
            )
            plot.addItem(fill)
            self.scroll_items.append(fill)

        self.freq_line = plot.plot(
            pen=pg.mkPen(color="w", width=2, style=Qt.PenStyle.DashLine),
            connect="finite",
        )
        self.scroll_items += [*self.curves, self.freq_line]

        # --- Totals + collapsible per-core key ---
        self.totals_label = QLabel()
        self.totals_label.setFont(QFont("monospace", 10, QFont.Weight.Bold))
        self.totals_label.setStyleSheet("color: #00ffaa;")
        # Clip rather than word-wrap: a height-for-width label makes the
        # main window's QVBoxLayout ignore panel stretch factors.
        self.totals_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        self._layout.addWidget(self.totals_label)

        self.key_toggle = QToolButton()
        self.key_toggle.setText(f"Per-core breakdown ({N_CORES} threads)")
        self.key_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.key_toggle.setCheckable(True)
        self.key_toggle.setAutoRaise(True)
        self.key_toggle.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.key_toggle.toggled.connect(self._set_key_visible)
        self._layout.addWidget(self.key_toggle)

        self.core_grid = FlowGrid()
        mono = QFont("monospace", 9)
        self.core_grid.set_item_min_width(
            QFontMetrics(mono).horizontalAdvance(
                "■ CPU00: 100.0% @ 5.80 GHz") + 30
        )
        self.core_labels = []
        for _ in range(N_CORES):
            label = QLabel()
            label.setFont(mono)
            label.setTextFormat(Qt.TextFormat.RichText)
            self.core_labels.append(label)
            self.core_grid.add_item(label)
        self._layout.addWidget(self.core_grid)

        expanded = QSettings().value("core_key_expanded", False, type=bool)
        self.key_toggle.setChecked(expanded)
        self._set_key_visible(expanded)

    def _set_key_visible(self, visible):
        self.core_grid.setVisible(visible)
        self.key_toggle.setArrowType(
            Qt.ArrowType.DownArrow if visible else Qt.ArrowType.RightArrow
        )
        QSettings().setValue("core_key_expanded", visible)

    @property
    def y_max(self):
        return max(self.smoothed_max_freq, self.high_water_mark, 1.0)

    def sample(self):
        self.utils = psutil.cpu_percent(percpu=True)
        self.freqs, _ = get_freqs()
        cap_freqs, hw_max_freqs = get_cpu_limits()
        total_freq = sum(self.freqs)

        _push(self.freq_window, total_freq)
        self._samples_seen += 1
        window_p95 = float(np.percentile(self.freq_window, 95))
        if (self._samples_seen >= FREQ_LEARN_SAMPLES
                and window_p95 > self.high_water_mark):
            self.high_water_mark = window_p95
            save_learned_max_freq(self.high_water_mark)

        if self.smoothed_max_freq == 0.0:
            self.smoothed_max_freq = window_p95
        else:
            self.smoothed_max_freq = (
                self.ema_alpha * window_p95
                + (1.0 - self.ema_alpha) * self.smoothed_max_freq
            )

        _push(self.eff_history,
              np.array(self.utils) / 100.0 * np.array(self.freqs))
        _push(self.freq_total_history, total_freq)

        capped = active_limited = 0
        for i in range(N_CORES):
            cap, hw_max = cap_freqs[i], hw_max_freqs[i]
            if hw_max > 0 and cap < 0.98 * hw_max:
                capped += 1
                if self.utils[i] > 85.0 and self.freqs[i] >= 0.97 * cap:
                    active_limited += 1
        if active_limited:
            self.limit_text = (f"Yes  |  Active capped cores: {active_limited}"
                               f"  |  Total capped cores: {capped}")
        elif capped:
            self.limit_text = f"Cap present  |  Total capped cores: {capped}"
        else:
            self.limit_text = "No"

    def redraw(self):
        t, eff = self.visible(self.eff_history)
        stacked = np.cumsum(eff, axis=0)
        self.curves[0].setData(t, np.zeros_like(t))
        for i in range(N_CORES):
            self.curves[i + 1].setData(t, stacked[i])
        self.freq_line.setData(*self.visible(self.freq_total_history))

        y_max = self.y_max
        self.plot_widget.setYRange(0, y_max, padding=0.02)

        total_util = sum(self.utils) / N_CORES
        total_eff = float(self.eff_history[:, -1].sum())
        total_freq = sum(self.freqs)
        self.readout.setText(
            f'<span style="color:#00ffaa">{total_eff:.1f} GHz eff</span>'
        )
        self.totals_label.setText(
            f"CPU Utilization: {total_util:.1f}%  |  "
            f"Effective Utilization: {total_eff / y_max * 100:.1f}%  |  "
            f"Freq: {total_freq:.1f} / {y_max:.1f} GHz  |  "
            f"CPU Limited: {self.limit_text}"
        )
        if self.core_grid.isVisible():
            for i, label in enumerate(self.core_labels):
                label.setText(
                    f'<span style="color:{self.colors[i].name()};'
                    f' font-size:14px;">&#9632;</span> '
                    f"CPU{i}: {self.utils[i]:5.1f}% @ {self.freqs[i]:.2f} GHz"
                )


# =============================================================================
# CpuTemperaturePanel — temperature (left axis) and fan speed (right axis)
# =============================================================================
class CpuTemperaturePanel(BasePanel):
    TEMP_COLOR = "#ff8c42"
    FAN_COLOR = "#4db5ff"

    def __init__(self, parent=None):
        super().__init__("CPU Temperature and Fan Speed", parent)
        self.temp_history = np.full(MAX_SAMPLES, np.nan)
        self.fan_history = np.full(MAX_SAMPLES, np.nan)

        plot = self._make_plot("Temp (°C)")
        plot.setYRange(TEMP_RANGE_C[0], TEMP_RANGE_C[1] * Y_HEADROOM,
                       padding=0)
        self.temp_line = plot.plot(
            pen=pg.mkPen(color=self.TEMP_COLOR, width=2), connect="finite"
        )

        self.plot_item = plot.getPlotItem()
        right = self.plot_item.getAxis("right")
        right.setStyle(showValues=True)
        right.setLabel("Fan (RPM)")
        right.setPen(pg.mkPen(self.FAN_COLOR))
        right.setTextPen(pg.mkPen(self.FAN_COLOR))

        # Fan curve lives in its own ViewBox so it can use the right axis.
        self.fan_view = pg.ViewBox()
        self.plot_item.scene().addItem(self.fan_view)
        right.linkToView(self.fan_view)
        self.fan_view.setXLink(self.plot_item)
        self.fan_view.setMouseEnabled(x=False, y=False)
        self.fan_line = pg.PlotCurveItem(
            pen=pg.mkPen(color=self.FAN_COLOR, width=2), connect="finite"
        )
        self.fan_view.addItem(self.fan_line)
        self.fan_view.disableAutoRange()
        self.scroll_items += [self.temp_line, self.fan_line]
        self.fan_view.setYRange(FAN_RANGE_RPM[0],
                                FAN_RANGE_RPM[1] * Y_HEADROOM, padding=0)
        self.plot_item.vb.sigResized.connect(self._sync_fan_view)
        self._sync_fan_view()

    def _sync_fan_view(self):
        self.fan_view.setGeometry(self.plot_item.vb.sceneBoundingRect())
        self.fan_view.linkedViewChanged(self.plot_item.vb, self.fan_view.XAxis)

    def sample(self):
        temp_c = get_cpu_temperature_c()
        fan_rpm = get_fan_rpm()
        _push(self.temp_history, np.nan if temp_c is None else temp_c)
        _push(self.fan_history, np.nan if fan_rpm is None else fan_rpm)

    def redraw(self):
        t, temps = self.visible(self.temp_history)
        _, fans = self.visible(self.fan_history)
        self.temp_line.setData(t, temps)
        self.fan_line.setData(t, fans)

        # Ranges are fixed, but grow if a reading exceeds them.
        fan_peak = np.nanmax(fans) if np.isfinite(fans).any() else 0.0
        self.fan_view.setYRange(
            FAN_RANGE_RPM[0], max(FAN_RANGE_RPM[1], fan_peak) * Y_HEADROOM,
            padding=0,
        )
        temp_peak = np.nanmax(temps) if np.isfinite(temps).any() else 0.0
        self.plot_widget.setYRange(
            TEMP_RANGE_C[0], max(TEMP_RANGE_C[1], temp_peak) * Y_HEADROOM,
            padding=0,
        )

        temp, fan = self.temp_history[-1], self.fan_history[-1]
        temp_text = "n/a" if np.isnan(temp) else (
            f"{temp:.1f} °C (peak {temp_peak:.0f})")
        fan_text = "n/a" if np.isnan(fan) else f"{fan:.0f} RPM"
        self.readout.setText(
            f'<span style="color:{self.TEMP_COLOR}">● {temp_text}</span>'
            f'&nbsp;&nbsp;<span style="color:{self.FAN_COLOR}">● {fan_text}</span>'
        )


# =============================================================================
# RamUtilizationPanel — RAM and swap usage
# =============================================================================
class RamUtilizationPanel(BasePanel):
    RAM_COLOR = "#47d16c"
    SWAP_COLOR = "#c77dff"

    def __init__(self, parent=None):
        super().__init__("Memory", parent)
        self.ram_history = np.full(MAX_SAMPLES, np.nan)
        self.swap_history = np.full(MAX_SAMPLES, np.nan)
        self.ram = self.swap = None

        plot = self._make_plot("Used (%)")
        plot.setYRange(0, 100 * Y_HEADROOM, padding=0)
        self.ram_line = plot.plot(
            pen=pg.mkPen(color=self.RAM_COLOR, width=2), connect="finite",
            fillLevel=0, brush=pg.mkBrush(71, 209, 108, 40),
        )
        self.swap_line = plot.plot(
            pen=pg.mkPen(color=self.SWAP_COLOR, width=1.5,
                         style=Qt.PenStyle.DashLine),
            connect="finite",
        )
        self.scroll_items += [self.ram_line, self.swap_line]

    def sample(self):
        self.ram = psutil.virtual_memory()
        self.swap = psutil.swap_memory()
        _push(self.ram_history, self.ram.percent)
        _push(self.swap_history, self.swap.percent)

    def redraw(self):
        t, ram = self.visible(self.ram_history)
        self.ram_line.setData(t, ram)
        self.swap_line.setData(*self.visible(self.swap_history))
        if self.ram is None:
            return
        gib = 1024 ** 3
        swap_text = (f"Swap {self.swap.used / gib:.1f} / "
                     f"{self.swap.total / gib:.1f} GiB"
                     if self.swap.total else "No swap")
        self.readout.setText(
            f'<span style="color:{self.RAM_COLOR}">● RAM {self.ram.percent:.1f}%'
            f" ({self.ram.used / gib:.1f} / {self.ram.total / gib:.1f} GiB)"
            f'</span>&nbsp;&nbsp;<span style="color:{self.SWAP_COLOR}">'
            f"┅ {swap_text}</span>"
        )
