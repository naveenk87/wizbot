#!/usr/bin/env bash
# Starts the acceptance stack, waits for health checks, runs the scenarios and
# always tears the stack down. Called by `make test-acceptance`; any arguments
# are passed to pytest, e.g. ./run.sh -m WIZ-9
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

# COMPOSE_FILE is docker compose's own variable; set it (colon separated, relative to
# this folder) to layer an override file on top, e.g. docker-compose.yml:local.yml
export COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}"
COMPOSE=(docker compose)
API_CONTEXT="${API_BUILD_CONTEXT:-../../services/api}"
VENV="${ACCEPTANCE_VENV:-$HERE/.venv}"
PYTHON="${PYTHON:-python3}"
KEEP_STACK="${KEEP_STACK:-0}"

export ACCEPTANCE_API_URL="${ACCEPTANCE_API_URL:-http://localhost:${ACCEPTANCE_API_PORT:-18000}}"
export ACCEPTANCE_GRAPH_MOCK_URL="${ACCEPTANCE_GRAPH_MOCK_URL:-http://localhost:${ACCEPTANCE_GRAPH_MOCK_PORT:-18080}}"

if [[ ! -f "$API_CONTEXT/Dockerfile" ]]; then
  echo "error: no Dockerfile in $API_CONTEXT. The API image arrives with WIZ-8 (FastAPI skeleton)." >&2
  exit 2
fi

# Test runner: a local virtualenv with pinned dependencies, reused between runs.
if [[ ! -x "$VENV/bin/pytest" ]] || [[ requirements.txt -nt "$VENV/.installed" ]]; then
  echo "==> Installing acceptance test dependencies into $VENV"
  "$PYTHON" -m venv "$VENV"
  "$VENV/bin/pip" install --quiet --upgrade pip
  "$VENV/bin/pip" install --quiet -r requirements.txt
  touch "$VENV/.installed"
fi
if [[ -z "${PLAYWRIGHT_CHROMIUM_EXECUTABLE:-}" ]]; then
  "$VENV/bin/python" -m playwright install chromium >/dev/null
fi

teardown() {
  local status=$?
  if [[ $status -ne 0 ]]; then
    echo "==> Stack logs (last 100 lines per service)"
    "${COMPOSE[@]}" logs --no-color --tail 100 || true
  fi
  if [[ "$KEEP_STACK" == "1" ]]; then
    echo "==> KEEP_STACK=1, leaving the stack running. Stop it with: make test-acceptance-down"
  else
    echo "==> Stopping the acceptance stack"
    "${COMPOSE[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
  exit $status
}
trap teardown EXIT

echo "==> Starting the acceptance stack and waiting for health checks"
"${COMPOSE[@]}" up --build --detach --wait --wait-timeout "${ACCEPTANCE_WAIT_TIMEOUT:-120}"

echo "==> Running scenarios"
rm -rf artifacts
"$VENV/bin/pytest" "$@"
