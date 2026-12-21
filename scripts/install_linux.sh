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

safe_rm_rf() {
    local target="$1"
    if [[ -z "$target" || ( ! -e "$target" && ! -L "$target" ) ]]; then
        return 0
    fi
    if [[ ! -L "$target" && -d "$target" ]]; then
        chmod -R u+w "$target" 2>/dev/null || true
    fi
    rm -rf "$target"
}

write_wrapper() {
    local dest="$1"
    local target="$2"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] write wrapper ${dest} -> ${target}"
        return
    fi
    local dest_dir
    dest_dir="$(dirname "$dest")"
    mkdir -p "$dest_dir"
    local tmp_wrapper
    tmp_wrapper="$(mktemp "${dest_dir}/.$(basename "$dest").tmp.XXXXXXXX")"
    cat >"$tmp_wrapper" <<EOF
#!/usr/bin/env sh
set -eu
exec "${target}" "\$@"
EOF
    chmod 0755 "$tmp_wrapper"
    mv -f "$tmp_wrapper" "$dest"
}

if [[ "$UNINSTALL" -eq 1 ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
        run_cmd rm -rf "$INSTALL_ROOT"
    else
        safe_rm_rf "$INSTALL_ROOT"
    fi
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
    STAGE_DIR=""
    WRAPPER_BAK_DIR=""
    cleanup_tmp() {
        if [[ -n "$TMP_ARCHIVE" && -f "$TMP_ARCHIVE" ]]; then
            rm -f "$TMP_ARCHIVE"
        fi
        if [[ -n "$STAGE_DIR" && ( -e "$STAGE_DIR" || -L "$STAGE_DIR" ) ]]; then
            safe_rm_rf "$STAGE_DIR"
        fi
        if [[ -n "$WRAPPER_BAK_DIR" && ( -e "$WRAPPER_BAK_DIR" || -L "$WRAPPER_BAK_DIR" ) ]]; then
            safe_rm_rf "$WRAPPER_BAK_DIR"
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

    LAUNCHER_TARGET="${INSTALL_ROOT}/modport-tui"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] stage and atomically replace ${INSTALL_ROOT} from ${ARCHIVE_PATH}"
        echo "[dry-run] tar -xzf ${ARCHIVE_PATH} -C <staging> --strip-components=1"
        write_wrapper "${BIN_DIR}/modport-tui" "$LAUNCHER_TARGET"
        write_wrapper "${BIN_DIR}/modport" "$LAUNCHER_TARGET"
    else
        SHARE_PARENT="$(dirname "$INSTALL_ROOT")"
        mkdir -p "$SHARE_PARENT" "$BIN_DIR"
        STAGE_DIR="$(mktemp -d "${SHARE_PARENT}/.modport-tui-stage.XXXXXXXX")"
        TAR_EXTRA=()
        if tar --help 2>&1 | grep -q -- '--delay-directory-restore'; then
            TAR_EXTRA+=(--delay-directory-restore)
        fi
        tar -xzf "$ARCHIVE_PATH" -C "$STAGE_DIR" --strip-components=1 "${TAR_EXTRA[@]}"

        STAGE_LAUNCHER="${STAGE_DIR}/modport-tui"
        if [[ ! -x "$STAGE_LAUNCHER" ]]; then
            if [[ ! -x "${STAGE_DIR}/python/bin/python3" ]]; then
                echo "Error: archive '${ARCHIVE_PATH}' does not contain a valid ModPort TUI bundle." >&2
                exit 1
            fi
            chmod u+w "$STAGE_DIR" 2>/dev/null || true
            cat >"$STAGE_LAUNCHER" <<'EOF'
#!/usr/bin/env sh
set -eu
HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec "$HERE/python/bin/python3" -I -m modport.tui "$@"
EOF
            chmod 0755 "$STAGE_LAUNCHER"
        fi

        WRAPPER_BAK_DIR="$(mktemp -d "${SHARE_PARENT}/.modport-tui-wbak.XXXXXXXX")"
        for wname in modport-tui modport; do
            if [[ -e "${BIN_DIR}/${wname}" || -L "${BIN_DIR}/${wname}" ]]; then
                cp -P "${BIN_DIR}/${wname}" "${WRAPPER_BAK_DIR}/${wname}" 2>/dev/null || cp "${BIN_DIR}/${wname}" "${WRAPPER_BAK_DIR}/${wname}"
            fi
        done

        BACKUP_DIR=""
        if [[ -e "$INSTALL_ROOT" || -L "$INSTALL_ROOT" ]]; then
            BACKUP_DIR="$(mktemp -u "${SHARE_PARENT}/.modport-tui-backup.XXXXXXXX")"
            mv "$INSTALL_ROOT" "$BACKUP_DIR"
        fi
        if ! mv "$STAGE_DIR" "$INSTALL_ROOT"; then
            if [[ -n "$BACKUP_DIR" && ( -e "$BACKUP_DIR" || -L "$BACKUP_DIR" ) ]]; then
                mv "$BACKUP_DIR" "$INSTALL_ROOT" || true
            fi
            exit 1
        fi
        STAGE_DIR=""

        if ! ( write_wrapper "${BIN_DIR}/modport-tui" "$LAUNCHER_TARGET" && write_wrapper "${BIN_DIR}/modport" "$LAUNCHER_TARGET" ); then
            safe_rm_rf "$INSTALL_ROOT"
            if [[ -n "$BACKUP_DIR" && ( -e "$BACKUP_DIR" || -L "$BACKUP_DIR" ) ]]; then
                mv "$BACKUP_DIR" "$INSTALL_ROOT" || true
            fi
            for wname in modport-tui modport; do
                if [[ -e "${WRAPPER_BAK_DIR}/${wname}" || -L "${WRAPPER_BAK_DIR}/${wname}" ]]; then
                    mv -f "${WRAPPER_BAK_DIR}/${wname}" "${BIN_DIR}/${wname}" || true
                else
                    rm -f "${BIN_DIR}/${wname}" || true
                fi
            done
            exit 1
        fi
        if [[ -n "$BACKUP_DIR" ]]; then
            safe_rm_rf "$BACKUP_DIR"
        fi
        safe_rm_rf "$WRAPPER_BAK_DIR"
        WRAPPER_BAK_DIR=""
    fi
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
