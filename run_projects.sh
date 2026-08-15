#!/usr/bin/env bash
#
# Run notion_claude.py for every board listed in a JSON config, one at a time.
# Creates the venv and installs requirements on first use.
#
#   ./run_projects.sh projects.json
#
# See projects.example.json for the config format.

set -euo pipefail

INTERRUPTED=0
trap 'INTERRUPTED=1' INT TERM

usage() {
    sed -n '3,8p' "${BASH_SOURCE[0]}" | sed 's/^#\s\?//'
}

case "${1:-}" in
    -h | --help)
        usage
        exit 0
        ;;
    "")
        echo "error: no config file given" >&2
        usage >&2
        exit 1
        ;;
esac

if [[ $# -gt 1 ]]; then
    echo "error: expected exactly one argument, got $#" >&2
    exit 1
fi

if [[ ! -r $1 ]]; then
    echo "error: cannot read config file '$1'" >&2
    exit 1
fi

# Absolute, because we are about to leave this directory.
CONFIG=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd "$SCRIPT_DIR"   # so .env, .venv and notion_claude.py all resolve

VENV=$SCRIPT_DIR/.venv
PY=$VENV/bin/python

# ----------------------------------------------------------------- environment

if [[ ! -x $PY ]]; then
    echo "Creating virtualenv in $VENV"
    if ! command -v python3 >/dev/null; then
        echo "error: python3 is not installed" >&2
        exit 1
    fi
    python3 -m venv "$VENV"
    echo "Installing requirements"
    "$VENV/bin/pip" install --quiet --upgrade pip
    "$VENV/bin/pip" install --quiet -r "$SCRIPT_DIR/requirements.txt"
elif ! "$PY" -c 'import requests, dotenv' 2>/dev/null; then
    echo "Installing missing requirements"
    "$VENV/bin/pip" install --quiet -r "$SCRIPT_DIR/requirements.txt"
fi

# --------------------------------------------------------------------- config

# A bad config must stop us before any board is touched.
if ! PROJECTS=$("$PY" "$SCRIPT_DIR/read_projects.py" "$CONFIG"); then
    exit 1
fi
mapfile -t LINES <<<"$PROJECTS"

echo "Running ${#LINES[@]} project(s) from $CONFIG"

# ------------------------------------------------------------------ run loop

names=()
statuses=()
failed=0
stopped=0

# US (0x1f), not a tab: bash collapses runs of whitespace separators, which
# would shift an omitted directory's limit into the wrong variable.
FS=$'\x1f'

for line in "${LINES[@]}"; do
    IFS=$FS read -r board directory limit <<<"$line"

    args=(-b "$board")
    [[ -n $directory ]] && args+=(-d "$directory")
    [[ -n $limit ]] && args+=(-l "$limit")

    echo
    echo "=============================================================="
    echo "  $board${directory:+  ($directory)}${limit:+  limit ${limit}%}"
    echo "=============================================================="

    set +e
    "$PY" "$SCRIPT_DIR/notion_claude.py" "${args[@]}"
    code=$?
    set -e

    names+=("$board")
    case $code in
        0) statuses+=("done") ;;
        2)
            # notion_claude.py exits 2 both when a usage window hits the limit and
            # when it is signalled, so the trap flag tells the two apart. A limit
            # is per project, so it does not stop the boards that follow.
            if [[ $INTERRUPTED -eq 1 ]]; then
                statuses+=("interrupted")
            else
                statuses+=("stopped at limit")
                stopped=1
            fi
            ;;
        *)
            statuses+=("failed (exit $code)")
            failed=1
            ;;
    esac

    if [[ $INTERRUPTED -eq 1 ]]; then
        echo
        echo "Interrupted - not starting the remaining projects."
        break
    fi
done

# --------------------------------------------------------------------- report

echo
echo "Summary"
echo "-------"
for i in "${!names[@]}"; do
    printf '  %-30s %s\n' "${names[$i]}" "${statuses[$i]}"
done
for ((i = ${#names[@]}; i < ${#LINES[@]}; i++)); do
    IFS=$FS read -r board _ _ <<<"${LINES[$i]}"
    printf '  %-30s %s\n' "$board" "skipped"
done

if [[ $INTERRUPTED -eq 1 ]]; then
    exit 130
fi
if [[ $failed -eq 1 ]]; then
    exit 1
fi
if [[ $stopped -eq 1 ]]; then
    exit 2
fi
exit 0
