#!/usr/bin/env bash
# upgrade.sh — install or upgrade the mimir installation in its own directory
#
# Usage:
#   bash /path/to/mimir/upgrade.sh          install or upgrade
#   bash /path/to/mimir/upgrade.sh --init   only create the default categories in write_dir
#
# 1. Checks prerequisites (bash 4+, git, uv, curl; systemctl optional) and stops if any is missing.
# 2. Brings the code up to date (git pull --ff-only).
# 3. Fresh install (no config yet): asks for index_dir / write_dir / port, writes
#    ~/.config/mimir/config.yaml, syncs dependencies, creates the default categories, runs mimir.sh --start.
#    Existing install: stop → uv self update → uv sync → mimir.sh --reindex.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
DEFAULT_PORT=65501

case "${1:-}" in
    "")     mode=install ;;
    --init) mode=init ;;
    --help) echo "Usage: upgrade.sh [--init|--help]"; exit 0 ;;
    *)      echo "Usage: upgrade.sh [--init|--help]" >&2; exit 1 ;;
esac

# Create the default category structure (<category>/.mimir.yaml) in write_dir; skips existing ones.
init_write_dir() {
    local write_dir="$1" dir usage yaml created=0 skipped=0
    echo "==> Initializing write_dir: $write_dir"
    while IFS='|' read -r dir usage; do
        yaml="$write_dir/$dir/.mimir.yaml"
        mkdir -p "$write_dir/$dir"
        if [[ -f "$yaml" ]]; then
            echo "  skip  $dir/.mimir.yaml (already exists)"
            skipped=$((skipped + 1))
        else
            printf 'usage: "%s"\n' "$usage" > "$yaml"
            echo "  wrote $dir/.mimir.yaml"
            created=$((created + 1))
        fi
    done <<'CATEGORIES'
projects|Per-project documents: stack overview, module map, architecture, data sources, design decisions. Specific to one named project or tool. Use this when the note describes how a particular system is built, not a reusable pattern.
reference|Facts, specs, credentials, API endpoints, IP plans, hardware profiles, inventories. No problem/solution framing — just 'here is the data'.
solutions|A specific problem encountered and its concrete resolution (bug fixes, troubleshooting guides, non-obvious procedures, one-time decisions), as well as generic, project-agnostic patterns and reusable snippets. Framing: 'I had problem X, here is how I solved it' or 'here is a reusable approach for Y'.
CATEGORIES
    echo "  done: $created created, $skipped skipped"
}

# --- 1. Prerequisites --------------------------------------------------------
# Checked before sourcing mimir_config.sh, which needs bash 4 (associative arrays).
echo "==> Checking prerequisites..."
missing=0

if (( BASH_VERSINFO[0] < 4 )); then
    echo "  MISSING  bash 4+ (found $BASH_VERSION) — install a newer bash" >&2
    missing=1
else
    echo "  ok       bash $BASH_VERSION"
fi

_require() {
    local cmd="$1" hint="$2"
    if command -v "$cmd" >/dev/null 2>&1; then
        echo "  ok       $cmd ($(command -v "$cmd"))"
    else
        echo "  MISSING  $cmd — $hint" >&2
        missing=1
    fi
}
_require git  "install with your package manager, e.g. 'sudo apt install git'"
_require uv   "install with 'curl -LsSf https://astral.sh/uv/install.sh | sh', then open a new shell"
_require curl "install with your package manager, e.g. 'sudo apt install curl'"

if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    echo "  ok       systemctl --user (autostart available)"
else
    echo "  warning  systemctl --user not available — autostart via mimir.service will not work" >&2
fi

if [[ "$missing" -ne 0 ]]; then
    echo "ERROR: Missing prerequisites — install them and run upgrade.sh again." >&2
    exit 1
fi

if ! git -C "$APP_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "ERROR: $APP_DIR is not a git clone — install with:" >&2
    echo "       git clone https://github.com/seesa-cz/mimir-mcp ~/.mimir" >&2
    exit 1
fi

source "$APP_DIR/src/mimir_config.sh"
mimir_resolve_config

echo "==> Deploy dir: $APP_DIR"

if [[ "$mode" == init ]]; then
    mimir_validate
    if [[ ! -d "$MIMIR_WRITE_DIR" ]]; then
        echo "ERROR: MIMIR_WRITE_DIR does not exist: $MIMIR_WRITE_DIR" >&2
        echo "       Create the directory first, then run upgrade.sh --init." >&2
        exit 1
    fi
    echo "This will create the default category structure in write_dir: $MIMIR_WRITE_DIR"
    read -r -p "Continue? [y/N] " _confirm
    case "$_confirm" in
        [yY]|[yY][eE][sS]) init_write_dir "$MIMIR_WRITE_DIR" ;;
        *) echo "Aborted." ;;
    esac
    exit 0
fi

config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
user_config="$config_home/mimir/config.yaml"
if [[ -n "${MIMIR_INDEX_DIR:-}" && -n "${MIMIR_WRITE_DIR:-}" && -n "${MIMIR_PORT:-}" ]]; then
    fresh=0
elif [[ ! -f "$user_config" && ! -f "$APP_DIR/config.yaml" ]]; then
    fresh=1
else
    echo "ERROR: Configuration is incomplete — add the missing values to $user_config" >&2
    mimir_validate
fi

# --- 2. Fresh install ---------------------------------------------------------
if [[ "$fresh" -eq 1 ]]; then
    echo "==> No configuration found — fresh install."
    if [[ ! -t 0 ]]; then
        echo "ERROR: Not running in a terminal — create $user_config yourself (see README.md) and run upgrade.sh again." >&2
        exit 1
    fi

    echo "==> Pulling latest code..."
    git -C "$APP_DIR" pull --ff-only

    read -r -p "index_dir (read-only notes vault): " index_dir
    index_dir="${index_dir/#\~/$HOME}"
    if [[ ! -d "$index_dir" ]]; then
        echo "ERROR: index_dir does not exist: $index_dir" >&2
        exit 1
    fi
    read -r -p "write_dir (AI writes only here) [$index_dir/mimir-kb]: " write_dir
    write_dir="${write_dir:-$index_dir/mimir-kb}"
    write_dir="${write_dir/#\~/$HOME}"
    read -r -p "port [$DEFAULT_PORT]: " port
    port="${port:-$DEFAULT_PORT}"
    if [[ ! "$port" =~ ^[0-9]+$ ]] || (( port < 1 || port > 65535 )); then
        echo "ERROR: port must be a number from 1 to 65535: $port" >&2
        exit 1
    fi

    mkdir -p "$write_dir" "$(dirname "$user_config")"
    printf 'index_dir: %s\nwrite_dir: %s\nport: %s\n' "$index_dir" "$write_dir" "$port" > "$user_config"
    echo "==> Wrote $user_config"

    echo "==> Syncing dependencies..."
    uv --directory "$APP_DIR" sync

    init_write_dir "$write_dir"
    echo "==> Starting server (first start downloads the embedding model, ~120 MB)..."
    bash "$APP_DIR/mimir.sh" --start
    exit 0
fi

# --- 3. Upgrade an existing install -------------------------------------------
# Stop server (ignore if not running)
echo "==> Stopping server..."
bash "$APP_DIR/mimir.sh" --stop || true

# Pull latest code
echo "==> Pulling latest code..."
git -C "$APP_DIR" pull --ff-only

# Update uv itself (fails when uv was not installed by its standalone installer), then sync dependencies
echo "==> Updating uv..."
uv self update || echo "  warning  'uv self update' failed — update uv with the tool you installed it with" >&2
echo "==> Syncing dependencies..."
uv --directory "$APP_DIR" sync

# Restart server with full reindex (clears DB + waits for sync);
# --reindex starts it through mimir.service when that unit is enabled for this directory
echo "==> Reindexing..."
bash "$APP_DIR/mimir.sh" --reindex
