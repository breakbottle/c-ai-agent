#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

mkdir -p \
  "$ROOT_DIR/controller" \
  "$ROOT_DIR/identity" \
  "$ROOT_DIR/memory/archive"

: > "$ROOT_DIR/controller/runtime.jsonl"
: > "$ROOT_DIR/identity/current-tasks.md"
: > "$ROOT_DIR/memory/memory.jsonl"
: > "$ROOT_DIR/memory/extended_memory.jsonl"

find "$ROOT_DIR" -type d -name "__pycache__" -prune -exec rm -rf {} +
find "$ROOT_DIR/memory/archive" -mindepth 1 ! -name ".gitkeep" -delete

touch "$ROOT_DIR/memory/archive/.gitkeep"

printf 'Reset complete.\n'
