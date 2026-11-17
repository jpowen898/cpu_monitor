"""Processes tab: a GNOME System Monitor style process list plus charts of
CPU and memory use for processes the user chooses to plot.

ProcessList shows every process (flat or as a parent/child tree) and offers
the usual actions: end, kill, stop, continue, change priority, properties,
open files and memory maps. Plotted processes are kept by a ProcessTracker
and drawn by TrackedPanel charts that share the main window's time window.
"""
import os
import signal
import subprocess
from datetime import datetime

import numpy as np
import psutil
import pyqtgraph as pg
from PyQt6.QtCore import Qt, QSettings, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QKeySequence
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QMenu, QMessageBox, QPushButton, QSplitter, QTableWidget,
    QTableWidgetItem, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from panels import BasePanel
from processes import PROCESS_INTERVAL_S

MIB = 1024 ** 2


# =============================================================================
# Formatting
# =============================================================================
def fmt_bytes(n, blank_zero=False):
    if n is None:
        return "N/A"
    if blank_zero and n == 0:
        return ""
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_rate(n):
    return "" if not n else f"{fmt_bytes(n)}/s"


def fmt_duration(seconds):
    if seconds is None:
        return "N/A"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}"


def fmt_started(ts):
    dt = datetime.fromtimestamp(ts)
    if dt.date() == datetime.now().date():
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%b %d %H:%M")


def priority_name(nice):
    """Map a nice value to GNOME System Monitor's priority names."""
    if nice is None:
        return "N/A"
    if nice < -7:
        return "Very High"
    if nice < -2:
        return "High"
    if nice < 3:
        return "Normal"
    if nice < 7:
        return "Low"
    return "Very Low"


PRIORITIES = (("Very High", -20), ("High", -5), ("Normal", 0),
              ("Low", 5), ("Very Low", 19))


def _num(v):
    return -1 if v is None else v


# Column title, (text, sort key) getter, numeric, visible by default.
COLUMNS = (
    ("Process Name", lambda p: (p.name, p.name.lower()), False, True),
    ("User", lambda p: (p.user or "", p.user or ""), False, True),
    ("% CPU", lambda p: (f"{p.cpu:.1f}", p.cpu), True, True),
    ("ID", lambda p: (str(p.pid), p.pid), True, True),
    ("Memory", lambda p: (fmt_bytes(p.mem, True), p.mem), True, True),
    ("Disk Read Total",
     lambda p: (fmt_bytes(p.read_total, True), _num(p.read_total)), True, True),
    ("Disk Write Total",
     lambda p: (fmt_bytes(p.write_total, True), _num(p.write_total)), True, True),
    ("Disk Read", lambda p: (fmt_rate(p.read_rate), _num(p.read_rate)), True, True),
    ("Disk Write",
     lambda p: (fmt_rate(p.write_rate), _num(p.write_rate)), True, True),
    ("Priority", lambda p: (priority_name(p.nice), -_num(p.nice)), False, True),
    ("Nice", lambda p: (str(p.nice) if p.nice is not None else "N/A",
                        _num(p.nice)), True, False),
    ("Status", lambda p: (p.status or "", p.status or ""), False, False),
    ("Threads", lambda p: (str(p.threads or ""), _num(p.threads)), True, False),
    ("CPU Time", lambda p: (fmt_duration(p.cpu_time), _num(p.cpu_time)),
     True, False),
    ("Started", lambda p: (fmt_started(p.started), p.started), False, False),
    ("Virtual Memory", lambda p: (fmt_bytes(p.vms, True), p.vms), True, False),
    ("Resident Memory", lambda p: (fmt_bytes(p.rss, True), p.rss), True, False),
    ("Shared Memory", lambda p: (fmt_bytes(p.shared, True), p.shared),
     True, False),
    ("Command Line", lambda p: (p.cmdline, p.cmdline), False, False),
)
COL_CPU = 2
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


class ProcItem(QTreeWidgetItem):
    """One process row. Only changed cells are rewritten on update."""

    def __init__(self, proc):
        super().__init__()
        self.pid = proc.pid
        self.started = proc.started
        self.name = proc.name
        self.placed = False
        self.parent_pid = None
        self.hidden_flag = False
        self.texts = [None] * len(COLUMNS)
        self.keys = [None] * len(COLUMNS)
        for col, (_, _, numeric, _) in enumerate(COLUMNS):
            if numeric:
                self.setTextAlignment(col, RIGHT)
        if proc.cmdline:
            self.setToolTip(0, proc.cmdline)

    def update(self, proc):
        for col, (_, getter, _, _) in enumerate(COLUMNS):
            text, self.keys[col] = getter(proc)
            if text != self.texts[col]:
                self.texts[col] = text
                self.setText(col, text)

    def __lt__(self, other):
        col = self.treeWidget().sortColumn()
        return self.keys[col] < other.keys[col]


# =============================================================================
# Dialogs
# =============================================================================
class SortItem(QTableWidgetItem):
    def __init__(self, text, key):
        super().__init__(text)
        self.key = key

    def __lt__(self, other):
        return self.key < getattr(other, "key", other.text())


class TableDialog(QDialog):
    """A sortable read-only table, used for open files and memory maps."""

    def __init__(self, title, headers, rows, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(900, 500)
        table = QTableWidget(len(rows), len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.verticalHeader().hide()
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                text, key = cell if isinstance(cell, tuple) else (str(cell), cell)
                item = SortItem(text, key)
                if isinstance(key, (int, float)):
                    item.setTextAlignment(RIGHT)
                table.setItem(r, c, item)
        table.setSortingEnabled(True)
        table.resizeColumnsToContents()
        table.horizontalHeader().setStretchLastSection(True)
        layout = QVBoxLayout(self)
        layout.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


def _read_proc_file(pid, name):
    try:
        with open(f"/proc/{pid}/{name}") as f:
            return f.read().strip()
    except OSError:
        return "N/A"


class PropertiesDialog(QDialog):
    """Live details for one process, refreshed while open."""

    def __init__(self, pid, started, parent=None):
        super().__init__(parent)
        self.proc = psutil.Process(pid)
        self.started = started
        self.resize(560, 0)
        self.form = QFormLayout()
        self.form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.fields = {}
        layout = QVBoxLayout(self)
        layout.addLayout(self.form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(int(PROCESS_INTERVAL_S * 1000))

    def _values(self):
        p = self.proc

        def get(fn, fmt=str):
            try:
                return fmt(fn())
            except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
                return "N/A"

        with p.oneshot():
            mi = get(p.memory_info, lambda m: m)
            ct = get(p.cpu_times, lambda c: c)
            nice = get(p.nice, int)
            mem_ok = not isinstance(mi, str)
            return [
                ("Process Name", p.name()),
                ("User", get(p.username)),
                ("Status", get(p.status)),
                ("Memory", fmt_bytes(max(0, mi.rss - mi.shared)) if mem_ok else mi),
                ("Virtual Memory", fmt_bytes(mi.vms) if mem_ok else mi),
                ("Resident Memory", fmt_bytes(mi.rss) if mem_ok else mi),
                ("Shared Memory", fmt_bytes(mi.shared) if mem_ok else mi),
                ("CPU", f"{p.cpu_percent() / psutil.cpu_count():.1f}%"),
                ("CPU Time", fmt_duration(ct.user + ct.system)
                 if not isinstance(ct, str) else ct),
                ("Started", datetime.fromtimestamp(self.started)
                 .strftime("%Y-%m-%d %H:%M:%S")),
                ("Nice", str(nice)),
                ("Priority", priority_name(nice if nice != "N/A" else None)),
                ("ID", str(p.pid)),
                ("Parent ID", get(p.ppid)),
                ("Threads", get(p.num_threads)),
                ("Executable", get(p.exe)),
                ("Working Directory", get(p.cwd)),
                ("Command Line", get(p.cmdline, " ".join)),
                ("Control Group", _read_proc_file(p.pid, "cgroup")),
                ("Waiting Channel", _read_proc_file(p.pid, "wchan")),
            ]

    def _refresh(self):
        try:
            if self.proc.create_time() != self.started:
                raise psutil.NoSuchProcess(self.proc.pid)
            values = self._values()
        except psutil.NoSuchProcess:
            self.setWindowTitle(f"{self.windowTitle()} (exited)")
            self.timer.stop()
            return
        self.setWindowTitle(f"{values[0][1]} (PID {self.proc.pid}) Properties")
        for name, value in values:
            label = self.fields.get(name)
            if label is None:
                label = QLabel()
                label.setWordWrap(True)
                label.setTextInteractionFlags(
                    Qt.TextInteractionFlag.TextSelectableByMouse)
                self.fields[name] = label
                self.form.addRow(f"<b>{name}</b>", label)
            label.setText(value)


def open_file_rows(pid):
    rows = []
    fd_dir = f"/proc/{pid}/fd"
    for fd in sorted(os.listdir(fd_dir), key=int):
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        kind = target.split(":", 1)[0] if target.split(":", 1)[0] in (
            "socket", "pipe", "anon_inode") else "file"
        rows.append([(fd, int(fd)), kind, target])
    return rows


def memory_map_rows(pid):
    rows = []
    for m in psutil.Process(pid).memory_maps(grouped=False):
        start, _, end = m.addr.partition("-")
        rows.append([
            m.path or "[anon]", (f"{start}-{end}", int(start, 16)), m.perms,
            (fmt_bytes(m.size), m.size), (fmt_bytes(m.rss), m.rss),
            (fmt_bytes(m.pss), m.pss),
            (fmt_bytes(m.shared_clean), m.shared_clean),
            (fmt_bytes(m.shared_dirty), m.shared_dirty),
            (fmt_bytes(m.private_clean), m.private_clean),
            (fmt_bytes(m.private_dirty), m.private_dirty),
        ])
    return rows


# =============================================================================
# ProcessList — filterable, sortable list/tree of all processes
# =============================================================================
class ProcessList(QWidget):
    """The process table with its toolbar and context-menu actions.
    Emits plot_requested(proc, include_children) for "Plot Usage"."""

    plot_requested = pyqtSignal(object, bool)

    FILTERS = ("All Processes", "My Processes", "Active Processes")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.settings = QSettings()
        self.items = {}
        self._snap = None
        self.me = psutil.Process().username()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(self._build_toolbar())

        self.tree = QTreeWidget()
        self.tree.setColumnCount(len(COLUMNS))
        self.tree.setHeaderLabels([c[0] for c in COLUMNS])
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setRootIsDecorated(False)
        self.tree.setSortingEnabled(True)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.itemDoubleClicked.connect(
            lambda *_: self._properties())
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        header = self.tree.header()
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._show_header_menu)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(False)
        header.resizeSection(0, 220)
        header.sortIndicatorChanged.connect(self._save_sort)
        layout.addWidget(self.tree)

        hidden = self.settings.value(
            "proc_hidden_cols",
            [c[0] for c in COLUMNS if not c[3]], type=list)
        for col, (title, *_rest) in enumerate(COLUMNS):
            self.tree.setColumnHidden(col, title in hidden)
        self.tree.sortByColumn(
            self.settings.value("proc_sort_col", COL_CPU, type=int),
            Qt.SortOrder(self.settings.value(
                "proc_sort_order", Qt.SortOrder.DescendingOrder.value,
                type=int)))

        self._build_actions()
        self._update_buttons()

    # ----- construction -----------------------------------------------------

    def _build_toolbar(self):
        bar = QHBoxLayout()
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(self.FILTERS)
        self.filter_combo.setCurrentIndex(
            self.settings.value("proc_filter", 0, type=int))
        self.filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        bar.addWidget(self.filter_combo)

        self.tree_check = QCheckBox("Show dependencies")
        self.tree_check.setToolTip("Show processes as a parent/child tree")
        self.tree_check.setChecked(
            self.settings.value("proc_tree", False, type=bool))
        self.tree_check.toggled.connect(self._on_tree_toggled)
        bar.addWidget(self.tree_check)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search name, command, user or PID  (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _: self._apply_filter())
        bar.addWidget(self.search, stretch=1)

        self.count_label = QLabel()
        self.count_label.setStyleSheet("color: #8080a0;")
        self.count_label.setMinimumWidth(
            self.count_label.fontMetrics().horizontalAdvance("00000 of 00000"))
        self.count_label.setAlignment(RIGHT)
        bar.addWidget(self.count_label)

        self.plot_button = QPushButton("Plot Usage")
        self.plot_button.setToolTip(
            "Chart CPU and memory for the selected processes, "
            "including their children (Ctrl+P)")
        self.plot_button.clicked.connect(lambda: self._plot(True))
        bar.addWidget(self.plot_button)

        self.end_button = QPushButton("End Process")
        self.end_button.clicked.connect(
            lambda: self._signal(signal.SIGTERM, "End"))
        bar.addWidget(self.end_button)
        return bar

    def _build_actions(self):
        def action(text, shortcut, slot):
            a = QAction(text, self)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
                a.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
                self.tree.addAction(a)
            a.triggered.connect(slot)
            return a

        self.act_props = action("Properties", "Alt+Return", self._properties)
        self.act_maps = action("Memory Maps", "Ctrl+M", self._memory_maps)
        self.act_files = action("Open Files", "Ctrl+O", self._open_files)
        self.act_stop = action("Stop", "Ctrl+S",
                               lambda: self._signal(signal.SIGSTOP, "Stop"))
        self.act_cont = action("Continue", "Ctrl+C",
                               lambda: self._signal(signal.SIGCONT, "Continue"))
        self.act_end = action("End", "Ctrl+E",
                              lambda: self._signal(signal.SIGTERM, "End"))
        self.act_kill = action("Kill", "Ctrl+K",
                               lambda: self._signal(signal.SIGKILL, "Kill"))
        self.act_plot_tree = action("Plot Usage (with children)", "Ctrl+P",
                                    lambda: self._plot(True))
        self.act_plot_self = action("Plot Usage (process only)", "Ctrl+Shift+P",
                                    lambda: self._plot(False))
        action("", "Delete", lambda: self._signal(signal.SIGTERM, "End"))
        find = QAction(self)
        find.setShortcut(QKeySequence.StandardKey.Find)
        find.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find.triggered.connect(self.search.setFocus)
        self.addAction(find)

    # ----- data updates -----------------------------------------------------

    def update_snapshot(self, snap):
        self._snap = snap
        procs = snap.procs
        tree = self.tree
        tree.setUpdatesEnabled(False)
        tree.setSortingEnabled(False)

        for pid in [pid for pid, item in self.items.items()
                    if pid not in procs or procs[pid].started != item.started]:
            self._remove_item(pid)

        new_items = []
        for pid, proc in procs.items():
            if pid not in self.items:
                item = ProcItem(proc)
                self.items[pid] = item
                new_items.append(item)

        tree_mode = self.tree_check.isChecked()
        for pid, item in self.items.items():
            proc = procs[pid]
            want = (proc.ppid if tree_mode and proc.ppid in self.items
                    and proc.ppid != pid else None)
            if not item.placed or item.parent_pid != want:
                self._place(item, want)
            item.update(proc)

        for item in new_items:
            item.setExpanded(True)
        self._apply_filter()
        tree.setSortingEnabled(True)
        tree.setUpdatesEnabled(True)

    def _detach(self, item):
        parent = item.parent()
        if parent is not None:
            parent.removeChild(item)
        elif item.placed:
            index = self.tree.indexOfTopLevelItem(item)
            if index >= 0:
                self.tree.takeTopLevelItem(index)
        item.placed = False

    def _place(self, item, parent_pid):
        self._detach(item)
        if parent_pid is None:
            self.tree.addTopLevelItem(item)
        else:
            self.items[parent_pid].addChild(item)
        item.parent_pid = parent_pid
        item.placed = True

    def _remove_item(self, pid):
        item = self.items.pop(pid)
        for child in item.takeChildren():
            child.placed = False
        self._detach(item)

    def _rebuild(self):
        selected = {i.pid for i in self.tree.selectedItems()}
        self.tree.clear()
        self.items = {}
        self.tree.setRootIsDecorated(self.tree_check.isChecked())
        if self._snap is not None:
            self.update_snapshot(self._snap)
        for pid in selected & self.items.keys():
            self.items[pid].setSelected(True)

    # ----- filtering --------------------------------------------------------

    def _matches(self, proc, needle, mode):
        if mode == 1 and proc.user != self.me:
            return False
        if mode == 2 and proc.cpu <= 0 and proc.status != "running":
            return False
        if not needle:
            return True
        return (needle in proc.name.lower() or needle in proc.cmdline.lower()
                or needle == str(proc.pid) or needle in (proc.user or "").lower())

    def _apply_filter(self):
        if self._snap is None:
            return
        procs = self._snap.procs
        needle = self.search.text().strip().lower()
        mode = self.filter_combo.currentIndex()
        visible = {pid for pid in self.items
                   if self._matches(procs[pid], needle, mode)}
        if self.tree_check.isChecked():
            # Keep the ancestors of matches so the tree stays connected.
            for pid in list(visible):
                ppid = procs[pid].ppid
                while ppid in self.items and ppid not in visible:
                    visible.add(ppid)
                    ppid = procs[ppid].ppid
        for pid, item in self.items.items():
            hide = pid not in visible
            if hide != item.hidden_flag:
                item.hidden_flag = hide
                item.setHidden(hide)
        self.count_label.setText(f"{len(visible)} of {len(self.items)}")

    def _on_filter_changed(self, index):
        self.settings.setValue("proc_filter", index)
        self._apply_filter()

    def _on_tree_toggled(self, checked):
        self.settings.setValue("proc_tree", checked)
        self._rebuild()

    def _save_sort(self, col, order):
        self.settings.setValue("proc_sort_col", col)
        self.settings.setValue("proc_sort_order", order.value)

    def _show_header_menu(self, pos):
        menu = QMenu(self)
        for col, (title, *_rest) in enumerate(COLUMNS[1:], start=1):
            a = menu.addAction(title)
            a.setCheckable(True)
            a.setChecked(not self.tree.isColumnHidden(col))
            a.toggled.connect(
                lambda on, c=col: self._set_column_visible(c, on))
        menu.exec(self.tree.header().mapToGlobal(pos))

    def _set_column_visible(self, col, visible):
        self.tree.setColumnHidden(col, not visible)
        self.settings.setValue("proc_hidden_cols", [
            COLUMNS[c][0] for c in range(len(COLUMNS))
            if self.tree.isColumnHidden(c)])

    # ----- actions ----------------------------------------------------------

    def _selected(self):
        return [i for i in self.tree.selectedItems() if not i.isHidden()]

    def _update_buttons(self):
        has = bool(self.tree.selectedItems())
        self.end_button.setEnabled(has)
        self.plot_button.setEnabled(has)

    def _show_context_menu(self, pos):
        if not self._selected():
            return
        menu = QMenu(self)
        for a in (self.act_props, self.act_maps, self.act_files):
            menu.addAction(a)
        menu.addSeparator()
        prio = menu.addMenu("Change Priority")
        for name, nice in PRIORITIES:
            prio.addAction(f"{name}  ({nice})",
                           lambda n=nice: self._renice(n))
        prio.addSeparator()
        prio.addAction("Custom…", self._renice_custom)
        menu.addSeparator()
        for a in (self.act_stop, self.act_cont, self.act_end, self.act_kill):
            menu.addAction(a)
        menu.addSeparator()
        menu.addAction(self.act_plot_tree)
        menu.addAction(self.act_plot_self)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _live(self, items):
        """Yield (item, psutil.Process) for selected processes that still
        exist and haven't had their PID reused."""
        for item in items:
            try:
                p = psutil.Process(item.pid)
                if p.create_time() == item.started:
                    yield item, p
            except psutil.NoSuchProcess:
                pass

    def _describe(self, items):
        if len(items) == 1:
            return f"“{items[0].name}” (PID {items[0].pid})"
        return f"the {len(items)} selected processes"

    def _signal(self, sig, verb):
        items = self._selected()
        if not items:
            return
        if sig in (signal.SIGTERM, signal.SIGKILL):
            detail = ("Killing a process may destroy data, break the session "
                      "or introduce a security risk."
                      if sig == signal.SIGKILL else
                      "Unsaved data in the process may be lost.")
            if QMessageBox.question(
                    self, f"{verb} Process",
                    f"{verb} {self._describe(items)}?\n\n{detail}") \
                    != QMessageBox.StandardButton.Yes:
                return
        denied = []
        for item, p in self._live(items):
            try:
                p.send_signal(sig)
            except psutil.AccessDenied:
                denied.append(item.pid)
            except psutil.NoSuchProcess:
                pass
        if denied:
            self._escalate(["kill", f"-{sig.name[3:]}", *map(str, denied)],
                           f"{verb.lower()} {len(denied)} process(es)")

    def _renice(self, nice):
        denied = []
        for item, p in self._live(self._selected()):
            try:
                p.nice(nice)
            except psutil.AccessDenied:
                denied.append(item.pid)
            except psutil.NoSuchProcess:
                pass
        if denied:
            self._escalate(["renice", "-n", str(nice), "-p",
                            *map(str, denied)],
                           f"change the priority of {len(denied)} process(es)")

    def _renice_custom(self):
        items = self._selected()
        if not items:
            return
        current = self._snap.procs.get(items[0].pid)
        value, ok = QInputDialog.getInt(
            self, "Change Priority",
            f"Nice value for {self._describe(items)}\n"
            "(-20 = highest priority, 19 = lowest):",
            current.nice if current and current.nice is not None else 0,
            -20, 19)
        if ok:
            self._renice(value)

    def _escalate(self, cmd, what):
        if QMessageBox.question(
                self, "Permission Denied",
                f"You don't have permission to {what}.\n\n"
                "Try again as administrator?") \
                == QMessageBox.StandardButton.Yes:
            subprocess.Popen(["pkexec", *cmd])

    def _first_live(self):
        items = self._selected()
        live = next(self._live(items[:1]), None) if items else None
        return live[0] if live else None

    def _show_error(self, item, err):
        QMessageBox.warning(self, "Unavailable",
                            f"Can't read {self._describe([item])}: {err}")

    def _properties(self):
        item = self._first_live()
        if item:
            PropertiesDialog(item.pid, item.started, self).show()

    def _open_files(self):
        item = self._first_live()
        if not item:
            return
        try:
            rows = open_file_rows(item.pid)
        except OSError as err:
            return self._show_error(item, err)
        TableDialog(f"Open Files — {item.name} (PID {item.pid})",
                    ["FD", "Type", "Object"], rows, self).show()

    def _memory_maps(self):
        item = self._first_live()
        if not item:
            return
        try:
            rows = memory_map_rows(item.pid)
        except (psutil.Error, OSError) as err:
            return self._show_error(item, err)
        TableDialog(
            f"Memory Maps — {item.name} (PID {item.pid})",
            ["Filename", "VM Range", "Flags", "Size", "Resident", "PSS",
             "Shared Clean", "Shared Dirty", "Private Clean", "Private Dirty"],
            rows, self).show()

    def _plot(self, include_children):
        for item in self._selected():
            proc = self._snap.procs.get(item.pid) if self._snap else None
            if proc and proc.started == item.started:
                self.plot_requested.emit(proc, include_children)


# =============================================================================
# Plotted processes — legend list and charts
# =============================================================================
class TrackedList(QTreeWidget):
    """Legend and controls for plotted processes: color, name, an "include
    children" checkbox and current values."""

    COLS = ("Process", "Children", "% CPU", "Memory")

    def __init__(self, tracker, parent=None):
        super().__init__(parent)
        self.tracker = tracker
        self.setHeaderLabels(self.COLS)
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, len(self.COLS)):
            self.header().setSectionResizeMode(
                col, QHeaderView.ResizeMode.ResizeToContents)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.itemChanged.connect(self._on_item_changed)
        remove = QAction("Stop Plotting", self)
        remove.setShortcut(QKeySequence.StandardKey.Delete)
        remove.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        remove.triggered.connect(self.remove_selected)
        self.addAction(remove)
        tracker.changed.connect(self._rebuild)
        tracker.updated.connect(self._refresh)

    def _rebuild(self):
        self.blockSignals(True)
        self.clear()
        for track in self.tracker.tracks:
            item = QTreeWidgetItem([track.label, "", "", ""])
            item.track = track
            item.setToolTip(0, track.label)
            item.setData(0, Qt.ItemDataRole.DecorationRole, QColor(track.color))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(1, Qt.CheckState.Checked if track.include_children
                               else Qt.CheckState.Unchecked)
            item.setToolTip(1, "Include all child processes in the plot")
            for col in (2, 3):
                item.setTextAlignment(col, RIGHT)
            self.addTopLevelItem(item)
        self.blockSignals(False)
        self._refresh()

    def _refresh(self):
        self.blockSignals(True)
        for i in range(self.topLevelItemCount()):
            item = self.topLevelItem(i)
            t = item.track
            cpu, mem = t.cpu[-1], t.mem[-1]
            item.setText(1, str(t.n_children))
            item.setText(2, "" if np.isnan(cpu) else f"{cpu:.1f}")
            item.setText(3, "" if np.isnan(mem) else fmt_bytes(mem))
            if not t.alive:
                item.setText(0, f"{t.label}  — exited")
                item.setForeground(0, QColor("#8080a0"))
        self.blockSignals(False)

    def _on_item_changed(self, item, col):
        if col == 1:
            self.tracker.set_include_children(
                item.track, item.checkState(1) == Qt.CheckState.Checked)

    def remove_selected(self):
        for item in self.selectedItems():
            self.tracker.remove(item.track)

    def _show_menu(self, pos):
        menu = QMenu(self)
        if self.selectedItems():
            menu.addAction("Stop Plotting", self.remove_selected)
        menu.addAction("Clear All", self.clear_all)
        menu.exec(self.viewport().mapToGlobal(pos))

    def clear_all(self):
        for track in list(self.tracker.tracks):
            self.tracker.remove(track)


class TrackedPanel(BasePanel):
    """Chart of one metric ("cpu" or "mem") for every plotted process.
    Data comes from the ProcessTracker rather than its own sampling."""

    LAG_S = PROCESS_INTERVAL_S

    def __init__(self, title, left_label, tracker, metric, scale, floor,
                 parent=None):
        super().__init__(title, parent)
        self.tracker = tracker
        self.metric = metric
        self.scale = scale
        self.floor = floor
        self.curves = {}
        self._make_plot(left_label)
        self.plot_widget.setMinimumHeight(80)

    def tick(self):
        pass

    def redraw(self):
        tracks = self.tracker.tracks
        for track in [t for t in self.curves if t not in tracks]:
            curve = self.curves.pop(track)
            self.plot_widget.removeItem(curve)
            self.scroll_items.remove(curve)
        n = int(self.window_s / PROCESS_INTERVAL_S) + 3
        top = self.floor
        for track in tracks:
            curve = self.curves.get(track)
            if curve is None:
                curve = self.plot_widget.plot(
                    pen=pg.mkPen(track.color, width=2), connect="finite")
                self.curves[track] = curve
                self.scroll_items.append(curve)
            values = getattr(track, self.metric)[-n:] * self.scale
            curve.setData(track.times[-n:], values)
            finite = values[np.isfinite(values)]
            if finite.size:
                top = max(top, float(finite.max()))
        self.plot_widget.setYRange(0, top * 1.15, padding=0)


class ProcessTab(QWidget):
    """Process list on top, plotted-process legend and charts below."""

    def __init__(self, tracker, parent=None):
        super().__init__(parent)
        self.tracker = tracker
        self.process_list = ProcessList()
        self.process_list.plot_requested.connect(tracker.add)

        self.tracked_list = TrackedList(tracker)
        self.hint = QLabel(
            "Select processes and choose <b>Plot Usage</b> (Ctrl+P) to chart "
            "their CPU and memory here.")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #8080a0; padding: 8px;")
        clear = QPushButton("Clear All")
        clear.clicked.connect(self.tracked_list.clear_all)

        legend = QWidget()
        legend_layout = QVBoxLayout(legend)
        legend_layout.setContentsMargins(4, 4, 4, 4)
        title = QLabel("<b>Plotted Processes</b>")
        legend_layout.addWidget(title)
        legend_layout.addWidget(self.hint)
        legend_layout.addWidget(self.tracked_list, stretch=1)
        legend_layout.addWidget(clear, alignment=Qt.AlignmentFlag.AlignRight)
        legend.setMinimumWidth(320)

        self.cpu_panel = TrackedPanel(
            "Process CPU", "% of total CPU", tracker, "cpu", 1.0, 1.0)
        self.mem_panel = TrackedPanel(
            "Process Memory", "MiB", tracker, "mem", 1.0 / MIB, 16.0)

        charts = QSplitter(Qt.Orientation.Horizontal)
        charts.addWidget(legend)
        charts.addWidget(self.cpu_panel)
        charts.addWidget(self.mem_panel)
        charts.setSizes([360, 500, 500])

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(self.process_list)
        self.splitter.addWidget(charts)
        self.splitter.setSizes([500, 300])
        state = QSettings().value("proc_splitter")
        if state is not None:
            self.splitter.restoreState(state)
        self.splitter.splitterMoved.connect(
            lambda *_: QSettings().setValue("proc_splitter",
                                            self.splitter.saveState()))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.addWidget(self.splitter)

        tracker.changed.connect(self._on_tracks_changed)
        self._on_tracks_changed()

    @property
    def panels(self):
        return [self.cpu_panel, self.mem_panel]

    def _on_tracks_changed(self):
        has = bool(self.tracker.tracks)
        self.hint.setVisible(not has)
        self.tracked_list.setVisible(has)
        for panel in self.panels:
            panel.redraw()
