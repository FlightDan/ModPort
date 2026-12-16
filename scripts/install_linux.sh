#!/usr/bin/env bash
# Headless Linux installer for ModPort TUI (`modport` / `modport-tui`).
# Supports installing from an official portable Linux bundle archive (GitHub Releases
# or local `--archive PATH`) as well as `--from-source` inside a source checkout.

set -euo pipefail

REPO_SLUG="FlightDan/ModPort"
PREFIX="${MODPORT_INSTALL_PREFIX:-$HOME/.local}"
VERSION="latest"
ARCHIVE_PATH=""
FROM_SOURCE=0
SDK_ROOT=""
PYTHON_BIN="${PYTHON_BIN:-python3}"
UNINSTALL=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: install_linux.sh [OPTIONS]

Install ModPort TUI (`modport` and `modport-tui`) for Linux / SSH headless environments.

Options:
  --prefix DIR         Install prefix (default: ~/.local; binaries go into <DIR>/bin)
  --version TAG        GitHub Release tag to download (default: latest)
  --archive FILE       Install from an already-downloaded ModPort-linux-x64.tar.gz
  --from-source        Install into a private virtualenv from the local ModPort checkout
  --sdk-root DIR       Dispatcher SDK source directory (for --from-source; default: ./dispatcher-sdk)
  --python BIN         Python 3.10+ interpreter for --from-source (default: python3)
  --uninstall          Remove installed ModPort TUI files and bin wrappers
  --dry-run            Print planned actions without modifying the filesystem
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix)
            PREFIX="$2"
            shift 2
            ;;
        --version)
            VERSION="$2"
            shift 2
            ;;
        --archive)
            ARCHIVE_PATH="$2"
            shift 2
            ;;
        --from-source)
            FROM_SOURCE=1
            shift
            ;;
        --sdk-root)
            SDK_ROOT="$2"
            shift 2
            ;;
        --python)
            PYTHON_BIN="$2"
            shift 2
            ;;
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Error: unknown argument '$1'" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "Error: install_linux.sh targets Linux hosts." >&2
    exit 1
fi

BIN_DIR="${PREFIX}/bin"
INSTALL_ROOT="${PREFIX}/share/modport-tui"

run_cmd() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] $*"
    else
        "$@"
    fi
}

write_wrapper() {
    local dest="$1"
    local target="$2"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] write wrapper ${dest} -> ${target}"
        return
    fi
    mkdir -p "$(dirname "$dest")"
    cat >"$dest" <<EOF
#!/usr/bin/env sh
set -eu
exec "${target}" "\$@"
EOF
    chmod 0755 "$dest"
}

if [[ "$UNINSTALL" -eq 1 ]]; then
    run_cmd rm -rf "$INSTALL_ROOT"
    run_cmd rm -f "${BIN_DIR}/modport" "${BIN_DIR}/modport-tui"
    echo "ModPort TUI removed from ${INSTALL_ROOT} and ${BIN_DIR}."
    exit 0
fi

if [[ "$FROM_SOURCE" -eq 1 ]]; then
    SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
    SOURCE_ROOT="$(CDPATH= cd -- "${SCRIPT_DIR}/.." && pwd)"
    if [[ ! -f "${SOURCE_ROOT}/pyproject.toml" ]]; then
        echo "Error: --from-source must be run from a ModPort source checkout." >&2
        exit 1
    fi
    if [[ -z "$SDK_ROOT" ]]; then
        SDK_ROOT="${SOURCE_ROOT}/dispatcher-sdk"
    fi
    if [[ ! -d "${SDK_ROOT}/src/dispatcher_sdk" ]]; then
        echo "Error: Dispatcher SDK checkout not found at '${SDK_ROOT}' (pass --sdk-root DIR)." >&2
        exit 1
    fi
    VENV_DIR="${INSTALL_ROOT}/venv"
    run_cmd mkdir -p "$INSTALL_ROOT" "$BIN_DIR"
    run_cmd "$PYTHON_BIN" -m venv "$VENV_DIR"
    run_cmd "${VENV_DIR}/bin/python" -m pip install --upgrade pip setuptools wheel
    run_cmd "${VENV_DIR}/bin/python" -m pip install "$SDK_ROOT" PyYAML
    run_cmd "${VENV_DIR}/bin/python" -m pip install "$SOURCE_ROOT"
    write_wrapper "${BIN_DIR}/modport-tui" "${VENV_DIR}/bin/modport-tui"
    write_wrapper "${BIN_DIR}/modport" "${VENV_DIR}/bin/modport-tui"
else
    TMP_ARCHIVE=""
    cleanup_tmp() {
        if [[ -n "$TMP_ARCHIVE" && -f "$TMP_ARCHIVE" ]]; then
            rm -f "$TMP_ARCHIVE"
        fi
    }
    trap cleanup_tmp EXIT

    if [[ -z "$ARCHIVE_PATH" ]]; then
        if [[ "$VERSION" == "latest" ]]; then
            DOWNLOAD_URL="https://github.com/${REPO_SLUG}/releases/latest/download/ModPort-linux-x64.tar.gz"
        else
            DOWNLOAD_URL="https://github.com/${REPO_SLUG}/releases/download/${VERSION}/ModPort-linux-x64.tar.gz"
        fi
        if [[ "$DRY_RUN" -eq 1 ]]; then
            echo "[dry-run] download ${DOWNLOAD_URL}"
            ARCHIVE_PATH="/tmp/ModPort-linux-x64.tar.gz"
        else
            TMP_ARCHIVE="$(mktemp --suffix=-ModPort-linux-x64.tar.gz)"
            echo "Downloading ${DOWNLOAD_URL} ..."
            if command -v curl >/dev/null 2>&1; then
                curl -fL --retry 3 -o "$TMP_ARCHIVE" "$DOWNLOAD_URL"
            elif command -v wget >/dev/null 2>&1; then
                wget -O "$TMP_ARCHIVE" "$DOWNLOAD_URL"
            else
                echo "Error: curl or wget is required to download ModPort." >&2
                exit 1
            fi
            ARCHIVE_PATH="$TMP_ARCHIVE"
        fi
    fi

    if [[ "$DRY_RUN" -eq 0 && ! -f "$ARCHIVE_PATH" ]]; then
        echo "Error: archive '${ARCHIVE_PATH}' does not exist." >&2
        exit 1
    fi

    run_cmd rm -rf "$INSTALL_ROOT"
    run_cmd mkdir -p "$INSTALL_ROOT" "$BIN_DIR"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] tar -xzf ${ARCHIVE_PATH} -C ${INSTALL_ROOT} --strip-components=1"
    else
        tar -xzf "$ARCHIVE_PATH" -C "$INSTALL_ROOT" --strip-components=1
    fi

    LAUNCHER_TARGET="${INSTALL_ROOT}/modport-tui"
    if [[ "$DRY_RUN" -eq 0 && ! -x "$LAUNCHER_TARGET" ]]; then
        cat >"$LAUNCHER_TARGET" <<'EOF'
#!/usr/bin/env sh
set -eu
HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec "$HERE/python/bin/python3" -I -m modport.tui "$@"
EOF
        chmod 0755 "$LAUNCHER_TARGET"
    fi

    write_wrapper "${BIN_DIR}/modport-tui" "$LAUNCHER_TARGET"
    write_wrapper "${BIN_DIR}/modport" "$LAUNCHER_TARGET"
fi

echo ""
echo "ModPort TUI installed to: ${BIN_DIR}/modport-tui (alias: ${BIN_DIR}/modport)"
case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *)
        echo "Note: add '${BIN_DIR}' to your PATH, e.g.:"
        echo "  export PATH=\"${BIN_DIR}:\$PATH\""
        ;;
esac

for dep in git bwrap; do
    if ! command -v "$dep" >/dev/null 2>&1; then
        echo "Hint: '${dep}' was not found on PATH (required when running sandboxed builds)."
    fi
done
echo "Run 'modport-tui' (or 'modport') to launch the terminal interface."
