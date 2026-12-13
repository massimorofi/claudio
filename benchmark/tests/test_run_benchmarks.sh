#!/usr/bin/env bash
# Functional test for benchmark/run_benchmarks.sh (the single benchmark entry
# point). Exercises, end-to-end and offline:
#
#   1. the script exists, is executable and syntactically valid;
#   2. the unreachable-endpoint fallback: a configured endpoint nobody listens
#      on makes the script start benchmark/stub_engine.py on that very port;
#   3. the trap-based cleanup: once the script exits, the stub is gone and the
#      port is closed again;
#   4. the suite + report actually run through the entry point;
#   5. the delegation contract: benchmark/runner.py must delegate to
#      benchmark/run_benchmarks.sh -- and this check FAILS when it does not
#      (verified with a delegation-stripped copy of the runner as control).
#
# Run: bash benchmark/tests/test_run_benchmarks.sh
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH="$(cd "$HERE/.." && pwd)"
RUNNER="$BENCH/runner.py"
ENTRY="$BENCH/run_benchmarks.sh"
PYTHON="${PYTHON:-python3}"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

FAILURES=0
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; FAILURES=$((FAILURES + 1)); }

probe() { # probe <host> <port> -> 0 when reachable
  "$PYTHON" - "$1" "$2" <<'PY'
import socket, sys
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.settimeout(1.0)
    sys.exit(0 if s.connect_ex((sys.argv[1], int(sys.argv[2]))) == 0 else 1)
PY
}

free_port() {
  "$PYTHON" - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
}

# --------------------------------------------------------------------------- #
# 1. the entry point exists, is executable and parses
# --------------------------------------------------------------------------- #
if [ -f "$ENTRY" ]; then pass "benchmark/run_benchmarks.sh exists"
else fail "benchmark/run_benchmarks.sh missing"; fi

if [ -x "$ENTRY" ]; then pass "benchmark/run_benchmarks.sh is executable"
else fail "benchmark/run_benchmarks.sh is not executable"; fi

if bash -n "$ENTRY" 2>"$TMP/syntax.err"; then pass "bash -n reports no syntax errors"
else fail "bash -n: $(cat "$TMP/syntax.err")"; fi

# --------------------------------------------------------------------------- #
# 2. delegation: benchmark/runner.py must delegate to run_benchmarks.sh
# --------------------------------------------------------------------------- #
# Functional check: --skip-suite is a run_benchmarks.sh flag that runner.py's
# own argparse does NOT know. `python3 runner.py --skip-suite` therefore only
# exits 0 when the runner execs the entry point.
if python3 "$RUNNER" --skip-suite >"$TMP/delegate.log" 2>&1; then
  pass "runner.py delegates to run_benchmarks.sh (--skip-suite accepted via entry point)"
else
  fail "runner.py did not delegate to run_benchmarks.sh (--skip-suite rejected): $(tail -2 "$TMP/delegate.log" | tr '\n' ' ')"
fi

# Negative control: a copy of the runner whose delegation is disabled must
# fail the same check -- i.e. this test genuinely fails when the runner does
# not invoke benchmark/run_benchmarks.sh.
cp "$RUNNER" "$TMP/runner_no_delegate.py"
cp "$ENTRY" "$TMP/run_benchmarks.sh"   # entry point present next to the copy
sed -i 's/_entry_point\.is_file()/False/' "$TMP/runner_no_delegate.py"
if python3 "$TMP/runner_no_delegate.py" --skip-suite >"$TMP/nodelegate.log" 2>&1; then
  fail "delegation check is not discriminating: non-delegating runner passed"
else
  pass "non-delegating runner copy correctly rejected (check would fail without delegation)"
fi

# --------------------------------------------------------------------------- #
# 3+4. unreachable endpoint -> stub on the configured port -> EXIT trap kills it
# --------------------------------------------------------------------------- #
PORT="$(free_port)"
if probe 127.0.0.1 "$PORT"; then fail "precondition: free port $PORT already reachable"; PORT=""
else pass "precondition: endpoint 127.0.0.1:$PORT unreachable"; fi

if [ -n "$PORT" ]; then
  OUT="$TMP/results"
  : >"$TMP/entry.log"
  BENCHMARK_ENGINE_ENDPOINTS="benchtest:127.0.0.1:$PORT" \
  BENCHMARK_RESULTS_DIR="$OUT" \
  BENCHMARK_REPORT_OUT="$TMP/report.md" \
    bash "$ENTRY" --engine-mode stub --only inventory-qa \
      --backends google_adk,claude_code,opencode --trials 2 \
      --out "$OUT" >"$TMP/entry.log" 2>&1 &
  ENTRY_PID=$!

  # Wait for the fallback announcement, then poll the port for the whole
  # remaining lifetime of the script: at least one successful probe proves the
  # stub was started *on the configured port* while the suite ran.
  REACHABLE=0
  DEADLINE=$((SECONDS + 30))
  while [ "$SECONDS" -lt "$DEADLINE" ]; do
    if grep -q "stub engine up on 127.0.0.1:$PORT" "$TMP/entry.log"; then
      while kill -0 "$ENTRY_PID" 2>/dev/null; do
        if probe 127.0.0.1 "$PORT"; then REACHABLE=1; fi
        sleep 0.05
      done
      break
    fi
    if ! kill -0 "$ENTRY_PID" 2>/dev/null; then break; fi
    sleep 0.1
  done
  wait "$ENTRY_PID"
  ENTRY_STATUS=$?
  sleep 0.2

  if [ "$REACHABLE" -eq 1 ]; then
    pass "unreachable endpoint caused stub_engine.py to be started on port $PORT"
  else
    fail "stub engine never became reachable on configured port $PORT"
  fi

  if probe 127.0.0.1 "$PORT"; then
    fail "port $PORT still reachable after exit: EXIT trap did not kill the stub"
  else
    pass "port $PORT closed after exit: EXIT trap terminated the stub"
  fi

  if pgrep -f "stub_engine.py --serve.*--port $PORT" >/dev/null 2>&1; then
    fail "stray stub_engine.py --serve process left for port $PORT"
  else
    pass "no stray stub process after cleanup"
  fi

  # The suite ran through the entry point and the report was rendered.
  if [ "$ENTRY_STATUS" -eq 0 ] && grep -q "SUMMARY" "$TMP/entry.log"; then
    pass "benchmark suite ran via the entry point (exit 0, SUMMARY printed)"
  else
    fail "suite run via entry point failed (exit=$ENTRY_STATUS): $(tail -3 "$TMP/entry.log" | tr '\n' ' ')"
  fi
  if [ -s "$TMP/report.md" ]; then
    pass "report rendered to BENCHMARK_REPORT_OUT"
  else
    fail "report file missing or empty"
  fi
fi

# --------------------------------------------------------------------------- #
echo
if [ "$FAILURES" -eq 0 ]; then
  echo "test_run_benchmarks: all checks passed"
  exit 0
fi
echo "test_run_benchmarks: $FAILURES check(s) failed"
exit 1
