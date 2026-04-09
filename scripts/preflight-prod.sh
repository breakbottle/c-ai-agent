#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

require_command() {
  local name="$1"
  local install_hint="$2"
  if ! command -v "$name" >/dev/null 2>&1; then
    printf 'Missing required command: %s\n%s\n' "$name" "$install_hint" >&2
    exit 1
  fi
}

require_command "python3" "Install Python 3, then rerun build:prod."
require_command "npm" "Install npm/Node.js, then rerun build:prod."

MODEL_PROVIDER="$(python3 -c "import json; print(json.load(open('$ROOT_DIR/config.json', encoding='utf-8'))['model']['provider'])")"
MODEL_SELECTION="$(python3 -c "import json; print(json.load(open('$ROOT_DIR/config.json', encoding='utf-8'))['model']['selection'])")"
MODEL_ENDPOINT="$(python3 -c "import json; print(json.load(open('$ROOT_DIR/config.json', encoding='utf-8'))['model'].get('endpoint', ''))")"
MODEL_HOST="$(python3 -c "import json; from urllib.parse import urlparse; endpoint=json.load(open('$ROOT_DIR/config.json', encoding='utf-8'))['model'].get('endpoint', ''); print((urlparse(endpoint).hostname or '').strip())")"

if [[ "$MODEL_PROVIDER" != "ollama" ]]; then
  printf 'Unsupported configured model provider for production preflight: %s\n' "$MODEL_PROVIDER" >&2
  exit 1
fi

if [[ -z "$MODEL_ENDPOINT" ]]; then
  printf 'Configured model endpoint is empty. Update config.json, then rerun build:prod.\n' >&2
  exit 1
fi

if [[ "$MODEL_HOST" != "127.0.0.1" && "$MODEL_HOST" != "localhost" ]]; then
  printf 'Production preflight passed for model %s using remote Ollama endpoint %s.\n' "$MODEL_SELECTION" "$MODEL_ENDPOINT"
  exit 0
fi

require_command "ollama" "Install Ollama, then rerun build:prod."

if ! ollama list >/dev/null 2>&1; then
  printf 'Ollama is installed but not responding at %s. Attempting to start the local service...\n' "$MODEL_ENDPOINT"
  ollama serve >/dev/null 2>&1 &
  sleep 3
fi

if ! ollama list >/dev/null 2>&1; then
  printf 'Ollama is not reachable at %s after start attempt. Start Ollama locally, then rerun build:prod.\n' "$MODEL_ENDPOINT" >&2
  exit 1
fi

if ! ollama show "$MODEL_SELECTION" >/dev/null 2>&1; then
  printf 'Selected model %s is not available on the local Ollama endpoint. Attempting pull...\n' "$MODEL_SELECTION"
  if ! ollama pull "$MODEL_SELECTION"; then
    printf 'Failed to pull model %s to the local Ollama endpoint. Resolve the model install, then rerun build:prod.\n' "$MODEL_SELECTION" >&2
    exit 1
  fi
fi

printf 'Production preflight passed for model %s using local Ollama endpoint %s.\n' "$MODEL_SELECTION" "$MODEL_ENDPOINT"
