#!/usr/bin/env bash
# Single entry point for the Claudio benchmark suite.
#
# For every configured engine endpoint (name:host:port) this script probes
# reachability; an unreachable endpoint is stood in for by the bundled
# benchmark/stub_engine.py started on the *same* port, with a trap-based
# cleanup that kills every stub it started when this script exits. The suite
# (benchmark/runner.py) then runs and the report (benchmark/report.py) is
# rendered, so one command works end-to-end with no manual endpoint setup.
#
#   bash benchmark/run_benchmarks.sh [extra runner.py args...]
#   bash benchmark/run_benchmarks.sh --skip-suite        # endpoints only
#
# Configuration (environment):
#   BENCHMARK_ENGINE_ENDPOINTS  comma-separated name:host:port list
#                               (default: one localhost port per backend)
#   BENCHMARK_RESULTS_DIR       runner output dir passed to report.py
#   BENCHMARK_REPORT_OUT        report.py --out target
#   PYTHON                      python interpreter (default: python3)
#
# Any unrecognised argument is forwarded verbatim to benchmark/runner.py,
# e.g. --engine-mode stub --only inventory-qa --out /tmp/results.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
PYTHON="${PYTHON:-python3}"

ENDPOINTS="${BENCHMARK_ENGINE_ENDPOINTS:-google_adk:127.0.0.1:8317,claude_code:127.0.0.1:8318,opencode:127.0.0.1:8319}"

SKIP_SUITE=0
RUNNER_ARGS=()
for arg in "$@"; do
  case "$arg" in
    --skip-suite) SKIP_SUITE=1 ;;
    *) RUNNER_ARGS+=("$arg") ;;
  esac
done

# --------------------------------------------------------------------------- #
# endpoint probing + stub fallback
# --------------------------------------------------------------------------- #

probe_endpoint() { # probe_endpoint <host> <port> -> 0 when reachable
  "$PYTHON" - "$1" "$2" <<'PY'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.settimeout(1.0)
    sys.exit(0 if sock.connect_ex((host, port)) == 0 else 1)
PY
}

STUB_PIDS=()
cleanup() {
  local pid
  for pid in ${STUB_PIDS[@]+"${STUB_PIDS[@]}"}; do
    if kill -0 "$pid" 2>/dev/null; then
      echo "claudio-benchmark: stopping stub engine pid $pid (EXIT trap)"
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "claudio-benchmark: probing engine endpoints"
IFS=',' read -ra ENTRIES <<< "$ENDPOINTS"
for entry in "${ENTRIES[@]}"; do
  [ -n "$entry" ] || continue
  name="${entry%%:*}"
  rest="${entry#*:}"
  host="${rest%:*}"
  port="${rest##*:}"
  if probe_endpoint "$host" "$port"; then
    echo "claudio-benchmark: $name $host:$port reachable (real engine endpoint)"
  else
    echo "claudio-benchmark: $name $host:$port unreachable -> starting benchmark/stub_engine.py on port $port"
    "$PYTHON" "$HERE/stub_engine.py" --serve --host "$host" --port "$port" --engine "$name" &
    pid=$!
    STUB_PIDS+=("$pid")
    for _ in $(seq 1 50); do
      if probe_endpoint "$host" "$port"; then
        break
      fi
      sleep 0.1
    done
    if ! probe_endpoint "$host" "$port"; then
      echo "claudio-benchmark: stub engine for $name failed to bind $host:$port" >&2
      exit 1
    fi
    echo "claudio-benchmark: $name stub engine up on $host:$port (pid $pid)"
  fi
done

if [ "$SKIP_SUITE" -eq 1 ]; then
  echo "claudio-benchmark: --skip-suite given; endpoints ready, not running the suite"
  exit 0
fi

# --------------------------------------------------------------------------- #
# engine identity verification (must pass before anything is recorded)
# --------------------------------------------------------------------------- #
# Query each serving endpoint's engine identity API and compare it against the
# configured engine (google_adk/claude_code/opencode). A mismatch means the
# port is held by a different engine than the one being benchmarked, so we
# abort here — before benchmark/runner.py records a single result — with a
# diagnostic naming both engines. See benchmark/engine_identity.py.

echo "claudio-benchmark: verifying serving engine identity against configured engines"
if ! "$PYTHON" "$HERE/engine_identity.py" --endpoints "$ENDPOINTS"; then
  echo "claudio-benchmark: engine identity check failed; refusing to record results" >&2
  exit 1
fi

# --------------------------------------------------------------------------- #
# suite + report
# --------------------------------------------------------------------------- #

cd "$REPO"
# Guard against runner.py delegating back into this script (infinite recursion).
export BENCHMARK_RUN_BENCHMARKS=1

echo "claudio-benchmark: running suite (benchmark/runner.py)"
"$PYTHON" benchmark/runner.py ${RUNNER_ARGS[@]+"${RUNNER_ARGS[@]}"}

echo "claudio-benchmark: rendering report (benchmark/report.py)"
"$PYTHON" benchmark/report.py \
  --results "${BENCHMARK_RESULTS_DIR:-benchmark/results}" \
  --out "${BENCHMARK_REPORT_OUT:-BENCHMARK_REPORT.md}"

echo "claudio-benchmark: done"
