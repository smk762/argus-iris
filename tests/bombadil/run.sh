#!/usr/bin/env bash
# Bombadil property tests for the dashboard (#110): one run per broker mode, each against its own seeded broker.
#
#   tests/bombadil/run.sh              # 60 s per mode
#   TIME_LIMIT=5m tests/bombadil/run.sh
#   MODES=locked tests/bombadil/run.sh # one mode
#   BOMBADIL_ARGS=--no-sandbox ...     # CI runners where Chrome's sandbox can't start
#
# Needs: npm ci (in this folder), the project installed (make install), and Chrome or Chromium on PATH (or
# CHROME=/path/to/chrome). Results land in tests/bombadil/out/<mode>; step through one with
#   npx bombadil browser inspect tests/bombadil/out/<mode>
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
cd "$here"
time_limit="${TIME_LIMIT:-60s}"
python="${PYTHON:-$(cd "$here/../.." && pwd)/.venv/bin/python}"
[[ -x "$python" ]] || python=python3
bombadil="$here/node_modules/.bin/bombadil"
[[ -x "$bombadil" ]] || { echo "Run npm ci in $here first" >&2; exit 2; }

if [[ -n "${CHROME:-}" ]]; then
  shim="$(mktemp -d)"
  ln -s "$CHROME" "$shim/chromium"
  export PATH="$shim:$PATH"
fi

server=""
cleanup() { [[ -n "$server" ]] && kill "$server" 2>/dev/null || true; }
trap cleanup EXIT

run() {
  local mode="$1" ready url status=0
  ready="$(mktemp)"
  rm -f "$ready"
  "$python" serve.py --mode "$mode" --ready-file "$ready" >"$here/out/$mode.server.log" 2>&1 &
  server=$!
  for _ in $(seq 1 150); do [[ -s "$ready" ]] && break; sleep 0.1; done
  [[ -s "$ready" ]] || { echo "serve.py did not start; see out/$mode.server.log" >&2; exit 2; }
  url="$(cat "$ready")"
  echo "== $mode: $url ($time_limit)"
  # shellcheck disable=SC2086 # BOMBADIL_ARGS is a list of flags
  "$bombadil" browser test --headless --exit-on-violation --time-limit "$time_limit" \
    --output-path "$here/out/$mode" --output-path-overwrite --cookie "vramstoker-fixture=$mode" ${BOMBADIL_ARGS:-} \
    "$url" dashboard.spec.ts || status=$?
  kill "$server" 2>/dev/null || true
  wait "$server" 2>/dev/null || true
  server=""
  rm -f "$ready"
  return "$status"
}

mkdir -p "$here/out"
failed=0
for mode in ${MODES:-full locked report-only}; do
  run "$mode" || failed=1
done
exit "$failed"
