#!/usr/bin/env bash
set -euo pipefail

# systemd does not inherit an interactive shell's API credentials.
source "${HOME}/.ssh/openrouter-yorrick.sh"  # his own key, not AURA's (Yorrick, 2026-12-13)

cd "$(dirname "$0")/.."
exec "${HOME}/.local/bin/uv" run --frozen python -m yt_digest "$@"
