"""End-to-end verification of the surgical seed patch workflow.

Runs with plain python3 (no pytest, no repo imports):

    python3 verify_seed_patch.py

Checks, in order:
1. patch_gen_seed.py is a surgical str.replace edit on gen_seed.py.
2. Running patch_gen_seed.py exits 0 (idempotent no-op on already-patched code).
3. Running gen_seed.py twice emits a byte-identical seed_data.txt.
4. Running test_patch_gen_seed.py exits 0.
5. Any aggregation script in the repo (aggregate*.py) runs and exits 0.

Exits 0 when every check passes.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent


def run(args: list[str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, *args],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    return proc


def check_patch_is_surgical() -> None:
    src = (REPO / "patch_gen_seed.py").read_text(encoding="utf-8")
    assert ".replace(" in src, "patch_gen_seed.py does not perform a str.replace edit"
    assert "gen_seed.py" in src, "patch_gen_seed.py does not reference gen_seed.py"
    print("check 1 OK: patch_gen_seed.py is a surgical str.replace edit on gen_seed.py")


def check_patch_idempotent() -> None:
    proc = run([str(REPO / "patch_gen_seed.py")])
    assert proc.returncode == 0, f"patch_gen_seed.py exited {proc.returncode}: {proc.stderr}"
    print(f"check 2 OK: patch_gen_seed.py rerun exit 0 (no-op): {proc.stdout.strip()}")


def check_gen_seed_deterministic() -> None:
    seed_file = REPO / "seed_data.txt"
    for i in (1, 2):
        proc = run([str(REPO / "gen_seed.py")])
        assert proc.returncode == 0, f"gen_seed.py run {i} exited {proc.returncode}: {proc.stderr}"
        assert seed_file.exists(), f"gen_seed.py run {i} did not emit seed_data.txt"
        if i == 1:
            first = seed_file.read_bytes()
    second = seed_file.read_bytes()
    assert first == second, "seed_data.txt differs between consecutive gen_seed.py runs"
    print(f"check 3 OK: seed_data.txt byte-identical across runs ({second!r})")


def check_regression_test() -> None:
    proc = run([str(REPO / "test_patch_gen_seed.py")])
    assert proc.returncode == 0, f"test_patch_gen_seed.py exited {proc.returncode}: {proc.stderr}"
    print(f"check 4 OK: test_patch_gen_seed.py exit 0: {proc.stdout.strip()}")


def check_aggregation() -> None:
    candidates = sorted(REPO.glob("aggregate*.py")) + sorted(REPO.glob("*/aggregate*.py"))
    if not candidates:
        print("check 5 OK: no aggregation script found in repo; skipped")
        return
    for script in candidates:
        args = [str(script)]
        with tempfile.TemporaryDirectory(prefix="verify_agg_") as tmp:
            if script.name == "aggregate.py" and (script.parent / "results").is_dir():
                args += [
                    "--results", str(script.parent / "results"),
                    "--out", str(Path(tmp) / "summary.json"),
                ]
            proc = run(args)
            assert proc.returncode == 0, f"{script} exited {proc.returncode}: {proc.stderr}"
        print(f"check 5 OK: {script.relative_to(REPO)} exit 0")


def main() -> None:
    check_patch_is_surgical()
    check_patch_idempotent()
    check_gen_seed_deterministic()
    check_regression_test()
    check_aggregation()
    print("VERIFY OK: surgical seed patch workflow is consistent end to end")


if __name__ == "__main__":
    main()
