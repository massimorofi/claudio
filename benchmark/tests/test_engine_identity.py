#!/usr/bin/env python3
"""Tests for the benchmark engine identity check (benchmark/engine_identity.py).

Two layers, both offline (localhost stub endpoints only):

1. Unit tests for the importable ``check_engine_identity`` /
   ``check_endpoints`` functions, using an injected HTTP opener (no network).

2. End-to-end tests that run ``benchmark/run_benchmarks.sh`` against a real
   ``benchmark/stub_engine.py --serve`` endpoint:

   * the endpoint reports a *different* engine than configured -> the entry
     point exits non-zero, prints a diagnostic naming both the configured and
     the serving engine, and records no results;
   * the endpoint reports the *configured* engine -> the entry point proceeds
     and records results.

Run: python3 benchmark/tests/test_engine_identity.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent
REPO = BENCH.parent
sys.path.insert(0, str(BENCH))

import engine_identity  # noqa: E402


def opener_returning(body: str):
    def opener(url: str, timeout: float) -> str:
        return body
    return opener


def opener_raising(url: str, timeout: float) -> str:
    raise OSError("connection refused")


# --------------------------------------------------------------------------- #
# 1. unit tests for the importable function
# --------------------------------------------------------------------------- #


class CheckEngineIdentityUnitTests(unittest.TestCase):
    def test_matching_engine_proceeds(self):
        res = engine_identity.check_engine_identity(
            "claude_code",
            "127.0.0.1",
            "9",
            opener=opener_returning(json.dumps({"engine": "claude_code", "status": "ok"})),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["serving"], "claude_code")
        self.assertEqual(res["configured"], "claude_code")

    def test_mismatch_fails_and_names_both_engines(self):
        res = engine_identity.check_engine_identity(
            "claude_code",
            "127.0.0.1",
            "9",
            opener=opener_returning(json.dumps({"engine": "opencode"})),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["serving"], "opencode")
        # the diagnostic must name both the configured and the serving engine
        self.assertIn("claude_code", res["detail"])
        self.assertIn("opencode", res["detail"])
        self.assertIn("MISMATCH", res["detail"])

    def test_unreachable_endpoint_is_not_a_match(self):
        res = engine_identity.check_engine_identity(
            "google_adk", "127.0.0.1", "9", opener=opener_raising
        )
        self.assertFalse(res["ok"])
        self.assertIsNone(res["serving"])
        self.assertIn("google_adk", res["detail"])

    def test_non_json_or_engineless_body_is_not_a_match(self):
        for body in ("not json", json.dumps({"status": "ok"}), json.dumps([])):
            res = engine_identity.check_engine_identity(
                "opencode", "127.0.0.1", "9", opener=opener_returning(body)
            )
            self.assertFalse(res["ok"], msg=body)
            self.assertIsNone(res["serving"])

    def test_parse_endpoints(self):
        self.assertEqual(
            engine_identity.parse_endpoints(
                "google_adk:127.0.0.1:8317, claude_code:10.0.0.2:8318,"
            ),
            [("google_adk", "127.0.0.1", "8317"), ("claude_code", "10.0.0.2", "8318")],
        )
        with self.assertRaises(ValueError):
            engine_identity.parse_endpoints("broken-entry")

    def test_check_endpoints_aggregates_results(self):
        results = engine_identity.check_endpoints(
            "claude_code:127.0.0.1:9,opencode:127.0.0.1:9",
            opener=opener_returning(json.dumps({"engine": "opencode"})),
        )
        self.assertEqual([r["configured"] for r in results], ["claude_code", "opencode"])
        self.assertEqual([r["ok"] for r in results], [False, True])

    def test_cli_exit_codes(self):
        def run_cli(engine_reported: str) -> tuple[int, str]:
            orig = engine_identity._default_opener
            engine_identity._default_opener = opener_returning(
                json.dumps({"engine": engine_reported})
            )
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    rc = engine_identity.main(["--endpoints", "claude_code:127.0.0.1:9"])
            finally:
                engine_identity._default_opener = orig
            return rc, buf.getvalue()

        rc, out = run_cli("opencode")
        self.assertEqual(rc, 1)
        self.assertIn("claude_code", out)
        self.assertIn("opencode", out)

        rc, out = run_cli("claude_code")
        self.assertEqual(rc, 0)


# --------------------------------------------------------------------------- #
# 2. end-to-end: benchmark/run_benchmarks.sh against stub endpoints
# --------------------------------------------------------------------------- #


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_stub_engine(engine: str) -> tuple[subprocess.Popen, int]:
    """Serve benchmark/stub_engine.py reporting *engine*; wait until it answers."""
    port = free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            str(BENCH / "stub_engine.py"),
            "--serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--engine",
            engine,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1) as resp:
                if json.loads(resp.read()).get("engine") == engine:
                    return proc, port
        except Exception:
            time.sleep(0.1)
    proc.terminate()
    proc.wait(timeout=5)
    raise RuntimeError(f"stub engine reporting {engine!r} never came up on port {port}")


def run_entry_point(port: int, results_dir: Path, report_out: Path) -> subprocess.CompletedProcess:
    """Run benchmark/run_benchmarks.sh with claude_code configured on *port*."""
    env = dict(os.environ)
    env["BENCHMARK_ENGINE_ENDPOINTS"] = f"claude_code:127.0.0.1:{port}"
    env["BENCHMARK_RESULTS_DIR"] = str(results_dir)
    env["BENCHMARK_REPORT_OUT"] = str(report_out)
    return subprocess.run(
        [
            "bash",
            str(BENCH / "run_benchmarks.sh"),
            "--engine-mode", "stub",
            "--only", "inventory-qa",
            "--backends", "claude_code",
            "--trials", "1",
            "--out", str(results_dir),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
        cwd=str(REPO),
    )


class RunBenchmarksEndToEndTests(unittest.TestCase):
    def _tmpdir(self) -> Path:
        d = Path(tempfile.mkdtemp(prefix="bench-identity-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(d)]))
        return d

    def _start_stub(self, engine: str) -> int:
        proc, port = start_stub_engine(engine)

        def stop() -> None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

        self.addCleanup(stop)
        return port

    def test_mismatched_serving_engine_aborts_without_recording(self):
        # configured engine: claude_code; the endpoint actually serves opencode
        port = self._start_stub("opencode")
        tmp = self._tmpdir()
        results_dir = tmp / "results"
        proc = run_entry_point(port, results_dir, tmp / "report.md")
        out = proc.stdout + proc.stderr

        self.assertNotEqual(proc.returncode, 0, msg=out)
        # diagnostic names both the configured and the actually-serving engine
        self.assertIn("claude_code", out)
        self.assertIn("opencode", out)
        self.assertIn("MISMATCH", out)
        # the recording step was never reached
        self.assertNotIn("running suite (benchmark/runner.py)", out)
        # and no results were recorded
        recorded = list(results_dir.rglob("*")) if results_dir.exists() else []
        self.assertEqual(recorded, [], f"unexpected recorded artifacts: {recorded}")

    def test_matching_serving_engine_proceeds_and_records(self):
        # the endpoint reports exactly the configured engine -> suite runs
        port = self._start_stub("claude_code")
        tmp = self._tmpdir()
        results_dir = tmp / "results"
        proc = run_entry_point(port, results_dir, tmp / "report.md")
        out = proc.stdout + proc.stderr

        self.assertEqual(proc.returncode, 0, msg=out)
        self.assertIn("running suite (benchmark/runner.py)", out)
        self.assertIn("SUMMARY", out)
        run_jsons = list(results_dir.rglob("run.json"))
        self.assertTrue(run_jsons, f"no run.json recorded under {results_dir}")

    def test_auto_stub_fallback_reports_configured_engine(self):
        # nobody listens on the configured port: run_benchmarks.sh starts the
        # bundled stub, which must report the configured engine so the identity
        # check passes and recording proceeds
        port = free_port()
        tmp = self._tmpdir()
        results_dir = tmp / "results"
        proc = run_entry_point(port, results_dir, tmp / "report.md")
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, msg=out)
        self.assertIn("stub engine up on 127.0.0.1", out)
        self.assertTrue(list(results_dir.rglob("run.json")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
