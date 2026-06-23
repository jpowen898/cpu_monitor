#!/usr/bin/env bash

set -euo pipefail

APP_NAME="CPU Monitor"
APP_ID="cpu-monitor"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_FILE="${HOME}/.local/share/applications/${APP_ID}.desktop"
ICON_DIR="${HOME}/.local/share/icons/hicolor/256x256/apps"
ICON_TARGET="${ICON_DIR}/${APP_ID}.png"
BIN_DIR="${HOME}/.local/bin"
LAUNCHER="${BIN_DIR}/${APP_ID}"
VENV_DIR="${SCRIPT_DIR}/.venv"

WITH_SYSTEM_DEPS=0
SKIP_VENV=0

usage() {
    cat <<EOF
Usage: ./install.sh [options]

Options:
  --with-system-deps   Attempt to install OS-level dependencies (uses sudo)
  --skip-venv          Do not create/update .venv or install Python deps
  -h, --help           Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --with-system-deps)
            WITH_SYSTEM_DEPS=1
            ;;
        --skip-venv)
            SKIP_VENV=1
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
    shift
done

# Minor version of the active python3, e.g. "3.14". Used to request the
# correctly-versioned venv package on Debian/Ubuntu (python3.14-venv etc.).
PY_MINOR="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "3")"

# Distro family detected from /etc/os-release (debian|fedora|arch|unknown).
distro_family() {
    [[ -f /etc/os-release ]] || { echo "unknown"; return; }
    # shellcheck disable=SC1091
    source /etc/os-release
    case "${ID:-}:${ID_LIKE:-}" in
        ubuntu*|debian*|linuxmint*|pop*|*:*debian*|*:*ubuntu*) echo "debian" ;;
        fedora*|rhel*|centos*|*:*fedora*|*:*rhel*)             echo "fedora" ;;
        arch*|*:*arch*)                                        echo "arch" ;;
        *)                                                     echo "unknown" ;;
    esac
}

install_system_deps() {
    case "$(distro_family)" in
        debian)
            sudo apt-get update
            # python3.X-venv provides ensurepip; the unversioned python3-venv
            # metapackage may lag behind a freshly-bumped default python3.
            sudo apt-get install -y \
                python3 python3-venv "python${PY_MINOR}-venv" python3-pip \
                libxcb-cursor0 libxkbcommon-x11-0 libgl1 libegl1 \
                libdbus-1-3 libfontconfig1 \
                || sudo apt-get install -y \
                    python3 python3-venv python3-pip \
                    libxcb-cursor0 libxkbcommon-x11-0 libgl1 libegl1 \
                    libdbus-1-3 libfontconfig1
            ;;
        fedora)
            sudo dnf install -y \
                python3 python3-pip python3-virtualenv \
                xcb-util-cursor xkbcommon-x11 mesa-libGL mesa-libEGL \
                dbus-libs fontconfig
            ;;
        arch)
            sudo pacman -Sy --needed --noconfirm \
                python python-pip libxcb xcb-util-cursor libxkbcommon-x11 \
                mesa dbus fontconfig
            ;;
        *)
            echo "Unsupported/unknown distro. Install Python 3.10+ (with venv/ensurepip) and Qt/xcb libs manually."
            ;;
    esac
}

# Verify python3 can actually build a working venv (the venv module AND
# ensurepip). On fresh installs (notably Ubuntu 26.04 / Python 3.14) the
# python3.X-venv package is often missing, which yields a pip-less venv and a
# cryptic "No module named pip" later. Catch it here with actionable guidance.
ensure_venv_capable() {
    if python3 -c 'import ensurepip' >/dev/null 2>&1; then
        return 0
    fi

    echo "ERROR: this python3 (${PY_MINOR}) cannot create a usable virtual environment" >&2
    echo "       because the 'ensurepip'/venv support package is not installed." >&2
    echo >&2
    case "$(distro_family)" in
        debian)
            echo "Fix it with either:" >&2
            echo "  ./install.sh --with-system-deps" >&2
            echo "  sudo apt-get install -y python3-venv python${PY_MINOR}-venv python3-pip" >&2
            ;;
        fedora)
            echo "Fix it with:  sudo dnf install -y python3 python3-pip" >&2
            ;;
        arch)
            echo "Fix it with:  sudo pacman -S --needed python python-pip" >&2
            ;;
        *)
            echo "Install the venv/ensurepip package for your python3, then re-run." >&2
            ;;
    esac
    exit 1
}

mkdir -p "${ICON_DIR}" "${BIN_DIR}" "$(dirname "${DESKTOP_FILE}")"

if [[ ! -f "${SCRIPT_DIR}/cpu_monitor.py" ]]; then
    echo "cpu_monitor.py not found in ${SCRIPT_DIR}" >&2
    exit 1
fi

if [[ ! -f "${SCRIPT_DIR}/icon.png" ]]; then
    echo "icon.png not found in ${SCRIPT_DIR}" >&2
    exit 1
fi

if [[ "${WITH_SYSTEM_DEPS}" -eq 1 ]]; then
    install_system_deps
fi

if [[ "${SKIP_VENV}" -eq 0 ]]; then
    ensure_venv_capable
    python3 -m venv "${VENV_DIR}"

    # Belt-and-suspenders: if the venv somehow lacks pip, bootstrap it.
    if ! "${VENV_DIR}/bin/python" -m pip --version >/dev/null 2>&1; then
        "${VENV_DIR}/bin/python" -m ensurepip --upgrade
    fi

    "${VENV_DIR}/bin/python" -m pip install --upgrade pip
    "${VENV_DIR}/bin/python" -m pip install -r "${SCRIPT_DIR}/requirements.txt"
fi

cp "${SCRIPT_DIR}/icon.png" "${ICON_TARGET}"

cat > "${LAUNCHER}" <<EOF
#!/usr/bin/env bash
set -euo pipefail

cd "${SCRIPT_DIR}"

if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
    exec "${SCRIPT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/cpu_monitor.py"
fi

exec python3 "${SCRIPT_DIR}/cpu_monitor.py"
EOF

chmod +x "${LAUNCHER}"

cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=${APP_NAME}
Comment=Real-time CPU monitoring dashboard
Exec=${LAUNCHER}
Icon=${ICON_TARGET}
StartupWMClass=${APP_ID}
Terminal=false
Categories=System;Monitor;
StartupNotify=true
EOF

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$(dirname "${DESKTOP_FILE}")" >/dev/null 2>&1 || true
fi

if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache "${HOME}/.local/share/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "Installed ${APP_NAME}."
echo "Launcher: ${DESKTOP_FILE}"
echo "Command: ${LAUNCHER}"
echo "Run with: ${LAUNCHER}"
echo "Tip: use './install.sh --with-system-deps' on a new Linux install."