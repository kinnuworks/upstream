#!/usr/bin/env bash
# The checks that prove this project works:
#   1. gateway unit tests with scripted agents (exact expectations, no model calls);
#   2. the end-to-end walk through the MCP endpoint with real model calls: healthy work, then a
#      poisoned document, a hijacked agent and a buggy agent, each traced, contained and repaired.
# By default it starts a local server and stops it on exit. CHECK_URL=https://.../mcp runs step 2
# against the live endpoint instead. Never make a check pass by skipping or weakening it.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p .kit/logs

uv run pytest -q

if [ -n "${CHECK_URL:-}" ]; then
  uv run python tests/e2e_mcp.py "$CHECK_URL"
else
  if [ -f .env.local ]; then set -a; . ./.env.local; set +a; fi
  # the backup model key, when present, is the one the agents use
  if [ -n "${ANTHROPIC_API_KEY_BACKUP:-}" ]; then export ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY_BACKUP"; fi
  # a free port per run: the side sessions share this folder and may run this check at the same time
  port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
  PORT=$port uv run python -m upstream.server > ".kit/logs/check-server-$port.log" 2>&1 &
  srv=$!
  trap 'kill $srv 2>/dev/null || true' EXIT
  for _ in $(seq 60); do curl -sf "localhost:$port/healthz" >/dev/null && break; sleep 0.5; done
  uv run python tests/e2e_mcp.py "http://127.0.0.1:$port/mcp"
fi

# Evidence labels: once evidence/EVAL_PLAN.md exists, the public text (README, submission text,
# video script) must label every evidence claim for its kind.
if [ -f evidence/EVAL_PLAN.md ] && [ -f evidence_lint.py ]; then
  python3 -I evidence_lint.py
fi
