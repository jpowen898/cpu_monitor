# CPU Monitor

![alt text](screenshot.png)

A real-time CPU monitoring desktop application built with PyQt6 and pyqtgraph. It displays a stacked area chart of **effective CPU throughput** (utilization × frequency) for every logical core, along with per-core stats and system totals.

![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue) ![Platform: Linux](https://img.shields.io/badge/platform-Linux-lightgrey)

## Features

- **Stacked area chart** — each logical core is a distinct color band showing its effective GHz contribution over time.
- **Total frequency line** — white dashed line overlaying the chart shows aggregate clock speed.
- **Per-core legend** — collapsible list of live utilization and frequency for every core, reflowed into columns to fit the window width.
- **Selectable time window** — 30 s to 10 min, with a time axis in seconds and a pause toggle (Space). Charts scroll smoothly between samples at about one pixel per frame.
- **CPU performance settings** — the toolbar shows the platform power profile, cpufreq governor, energy-performance preference and turbo state.
- **Temperature, fan and memory panels** — fixed-range temperature/fan chart and RAM + swap usage.
- **System totals** — overall CPU utilization, effective utilization, and aggregate frequency vs. maximum.
- **Dark theme** — comfortable for extended monitoring sessions.
- **Extensible panel architecture** — subclass `BasePanel` to add new monitoring panels (temperature, fan speed, etc.).
- **Learned Y-axis scaling** — the chart automatically learns your CPU's real-world max frequency over time. Once it has observed a full window of samples, it saves a high water mark to `~/.local/share/cpu_monitor/` and uses it on every subsequent launch so the Y-axis is correctly scaled from the first tick.

## Requirements

- Python 3.10+
- Linux desktop session (X11 or Wayland)
- Linux (reads per-core frequencies from `/sys/devices/system/cpu/`)
- Qt runtime libraries for Linux GUI apps (installer can bootstrap these)

## Installation

### Recommended (fresh Linux install)

```bash
git clone <repo-url>
cd cpu_monitor
./install.sh --with-system-deps
```

This installs the OS-level packages that are commonly missing on a fresh
system — most importantly the `python3.X-venv`/`ensurepip` package and the
Qt/xcb runtime libraries — then creates `.venv`, installs the Python
dependencies, and registers an app launcher. The versioned venv package is
resolved automatically from the active `python3`, so this keeps working as the
distro's default Python moves forward (e.g. Python 3.14 on Ubuntu 26.04).

### Already have the OS packages

```bash
./install.sh
```

If your Python can't build a working virtual environment (no `ensurepip`), the
script stops with the exact command to fix it instead of failing later with a
cryptic `No module named pip`.

### Manual setup (no script)

```bash
# Debian/Ubuntu: the venv package must match your python3 version.
sudo apt-get install -y python3-venv "python$(python3 -c 'import sys;print(f"{sys.version_info.major}.{sys.version_info.minor}")')-venv" python3-pip
sudo apt-get install -y libxcb-cursor0 libxkbcommon-x11-0 libgl1 libegl1 libdbus-1-3 libfontconfig1

python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python cpu_monitor.py
```

## Usage

```bash
python cpu_monitor.py
```

The window opens at 1100×800 and updates every 500 ms by default. Tunable constants live in [helpers.py](helpers.py):

| Constant             | Default                 | Description                                   |
| -------------------- | ----------------------- | --------------------------------------------- |
| `INTERVAL`           | 500                     | Milliseconds between updates                  |
| `WINDOW_CHOICES_S`   | 30, 60, 120, 300, 600   | Chart window lengths offered in the toolbar   |
| `DEFAULT_WINDOW_S`   | 60                      | Window length used on first launch            |
| `FREQ_LEARN_SAMPLES` | 100                     | Samples in the p95 window for max-freq learning |
| `TEMP_RANGE_C`       | 0–100                   | Fixed temperature axis range                  |
| `FAN_RANGE_RPM`      | 0–4000                  | Fixed fan axis range (grows if exceeded)      |

The selected window length, window size and per-core key state (collapsed by
default) are remembered
between launches. Press **Space** (or the toolbar button) to pause redrawing;
sampling continues in the background so no data is lost.

### Teaching the Y-axis scaling

The effective throughput chart scales its Y-axis to the highest aggregate CPU frequency it has observed. On a fresh install it learns this value over time, but you can teach it immediately by maxing out all cores for a short burst:

```bash
# Install stress if needed
sudo apt install stress      # Debian/Ubuntu
sudo dnf install stress      # Fedora/RHEL

# Run with the app open — 60 seconds is enough to fill the sample window
stress -c $(nproc) -t 60
```

After the stress run completes the learned maximum is saved to `~/.local/share/cpu_monitor/learned_max_freq.json` and will be used on every future launch.

## Project Structure

```
cpu_monitor.py   — Application entry point and main window
helpers.py    — Configuration constants and system data collection
panels.py     — BasePanel class and CpuThroughputPanel implementation
```

## Linux Compatibility Notes

- `requirements.txt` uses lower-bound version ranges (not pins) so pip can pick
  wheels built for your interpreter. This is what lets the same file work on
  Python 3.12 (Ubuntu 24.04) through Python 3.14 (Ubuntu 26.04).
- **`No module named pip` / venv has no pip:** your `python3` is missing the
  `ensurepip`/venv support package. On Debian/Ubuntu the package is versioned
  (`python3.14-venv` for Python 3.14, etc.) and is *not* installed by default on
  fresh systems. Run `./install.sh --with-system-deps`, or install
  `python3-venv` plus the versioned `python3.X-venv`.
- If you see a Qt startup error mentioning `xcb`, install Linux Qt runtime packages (or rerun `./install.sh --with-system-deps`).
- The app is tested as a Linux desktop GUI app; running over SSH/headless without display forwarding will fail.

## License

MIT
