"""Process sampling and per-process usage tracking.

ProcessSampler takes psutil snapshots of every process on a worker thread and
delivers them to the GUI thread. ProcessTracker turns successive snapshots into
time series for the processes the user chose to plot, recorded both for the
process alone and summed with all of its descendants.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np
import psutil
from PyQt6.QtCore import QObject, pyqtSignal

from helpers import MAX_WINDOW_S, N_CORES, PROCESS_INTERVAL, clock

PROCESS_INTERVAL_S = PROCESS_INTERVAL / 1000.0
TRACK_SAMPLES = int(MAX_WINDOW_S / PROCESS_INTERVAL_S) + 4
TRACK_COLORS = ("#ff6b6b", "#4db5ff", "#ffd166", "#06d6a0", "#c77dff",
                "#ff9f1c", "#2ec4b6", "#f15bb5")

# Attributes needed for the process list vs. only for plotting tracked trees.
FULL_ATTRS = ["pid", "ppid", "name", "username", "cpu_percent", "memory_info",
              "io_counters", "nice", "status", "num_threads", "create_time",
              "cmdline", "cpu_times"]
LIGHT_ATTRS = ["pid", "ppid", "name", "cpu_percent", "memory_info",
               "create_time"]


@dataclass(slots=True)
class ProcInfo:
    pid: int
    ppid: int
    name: str
    started: float
    cpu: float                  # percent of total system CPU
    mem: int                    # resident minus shared, like GNOME's "Memory"
    rss: int = 0
    shared: int = 0
    vms: int = 0
    user: str | None = None
    status: str | None = None
    nice: int | None = None
    threads: int | None = None
    cmdline: str = ""
    cpu_time: float | None = None
    read_total: int | None = None
    write_total: int | None = None
    read_rate: float | None = None
    write_rate: float | None = None


@dataclass
class Snapshot:
    time: float
    full: bool
    procs: dict = field(default_factory=dict)


class ProcessSampler(QObject):
    """Collects process snapshots off the GUI thread. request() is ignored
    while a snapshot is still being collected."""

    sampled = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._busy = False
        self._prev_io = {}

    def request(self, full):
        if self._busy:
            return
        self._busy = True
        self._executor.submit(self._collect, full).add_done_callback(
            self._done)

    def _done(self, future):
        self._busy = False
        if future.exception() is None:
            # Emitted from the worker thread; Qt queues it to the GUI thread.
            self.sampled.emit(future.result())

    def _collect(self, full):
        snap = Snapshot(time=clock(), full=full)
        prev_io, next_io = self._prev_io, {}
        for p in psutil.process_iter(FULL_ATTRS if full else LIGHT_ATTRS,
                                     ad_value=None):
            i = p.info
            if i.get("create_time") is None:
                continue
            mi = i.get("memory_info")
            rss = mi.rss if mi else 0
            shared = getattr(mi, "shared", 0) if mi else 0
            proc = ProcInfo(
                pid=i["pid"], ppid=i.get("ppid") or 0, name=i.get("name") or "?",
                started=i["create_time"],
                cpu=(i.get("cpu_percent") or 0.0) / N_CORES,
                mem=max(0, rss - shared), rss=rss, shared=shared,
                vms=mi.vms if mi else 0,
            )
            if full:
                proc.user = i.get("username")
                proc.status = i.get("status")
                proc.nice = i.get("nice")
                proc.threads = i.get("num_threads")
                proc.cmdline = " ".join(i.get("cmdline") or [])
                ct = i.get("cpu_times")
                proc.cpu_time = (ct.user + ct.system) if ct else None
                io = i.get("io_counters")
                if io is not None:
                    key = (proc.pid, proc.started)
                    proc.read_total, proc.write_total = io.read_bytes, io.write_bytes
                    next_io[key] = (snap.time, io.read_bytes, io.write_bytes)
                    if key in prev_io:
                        t0, r0, w0 = prev_io[key]
                        dt = max(1e-3, snap.time - t0)
                        proc.read_rate = (io.read_bytes - r0) / dt
                        proc.write_rate = (io.write_bytes - w0) / dt
            snap.procs[proc.pid] = proc
        if full:
            self._prev_io = next_io
        return snap


def children_map(procs):
    """Map each pid to the pids of its direct children."""
    kids = {}
    for p in procs.values():
        if p.ppid != p.pid:
            kids.setdefault(p.ppid, []).append(p.pid)
    return kids


def descendants(pid, kids):
    """Return all descendant pids of pid."""
    out, stack = [], list(kids.get(pid, ()))
    while stack:
        child = stack.pop()
        out.append(child)
        stack.extend(kids.get(child, ()))
    return out


class Track:
    """Usage history for one plotted process."""

    def __init__(self, proc, color, include_children):
        self.pid = proc.pid
        self.started = proc.started
        self.name = proc.name
        self.color = color
        self.include_children = include_children
        self.alive = True
        self.n_children = 0
        # Evenly spaced past times keep x finite before real samples arrive.
        self.times = (np.arange(TRACK_SAMPLES) - TRACK_SAMPLES) \
            * PROCESS_INTERVAL_S + clock()
        self.cpu_self, self.cpu_tree, self.mem_self, self.mem_tree = (
            np.full(TRACK_SAMPLES, np.nan) for _ in range(4))

    @property
    def label(self):
        return f"{self.name} ({self.pid})"

    @property
    def cpu(self):
        return self.cpu_tree if self.include_children else self.cpu_self

    @property
    def mem(self):
        return self.mem_tree if self.include_children else self.mem_self


def _push(buf, value):
    buf[:-1] = buf[1:]
    buf[-1] = value


class ProcessTracker(QObject):
    """The set of plotted processes. `changed` fires when tracks are added,
    removed or toggled; `updated` after each new sample."""

    changed = pyqtSignal()
    updated = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tracks = []

    def add(self, proc, include_children=True):
        for track in self.tracks:
            if track.pid == proc.pid and track.started == proc.started:
                self.set_include_children(track, include_children)
                return
        used = {t.color for t in self.tracks}
        color = next((c for c in TRACK_COLORS if c not in used),
                     TRACK_COLORS[len(self.tracks) % len(TRACK_COLORS)])
        self.tracks.append(Track(proc, color, include_children))
        self.changed.emit()

    def remove(self, track):
        self.tracks.remove(track)
        self.changed.emit()

    def set_include_children(self, track, include):
        if track.include_children != include:
            track.include_children = include
            self.changed.emit()

    def update(self, snap):
        if not self.tracks:
            return
        kids = children_map(snap.procs)
        for track in self.tracks:
            proc = snap.procs.get(track.pid)
            track.alive = proc is not None and proc.started == track.started
            _push(track.times, snap.time)
            if not track.alive:
                for buf in (track.cpu_self, track.cpu_tree,
                            track.mem_self, track.mem_tree):
                    _push(buf, np.nan)
                continue
            tree = [snap.procs[p] for p in descendants(track.pid, kids)
                    if p in snap.procs]
            track.n_children = len(tree)
            _push(track.cpu_self, proc.cpu)
            _push(track.mem_self, proc.mem)
            _push(track.cpu_tree, proc.cpu + sum(p.cpu for p in tree))
            _push(track.mem_tree, proc.mem + sum(p.mem for p in tree))
        self.updated.emit()
