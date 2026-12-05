"""Standalone regression test for the surgical patch in patch_gen_seed.py.

Runs with plain python3 (no pytest, no repo imports):

    python3 test_patch_gen_seed.py

Exits 0 when every assertion passes.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OLD_LINE = "seed = (2024, 1, 1)"
NEW_LINE = "seed = (2026, 12, 4)"
NEW_TUPLE = "(2026, 12, 4)"


def run_patch(work: Path) -> str:
    proc = subprocess.run(
        [sys.executable, str(work / "patch_gen_seed.py")],
        cwd=work,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"patch script failed: {proc.stderr}"
    return proc.stdout


def main() -> None:
    repo_gen = HERE / "gen_seed.py"
    repo_src = repo_gen.read_text(encoding="utf-8")
    assert NEW_LINE in repo_src, "committed gen_seed.py is missing the patched seed line"

    with tempfile.TemporaryDirectory(prefix="patch_gen_seed_test_") as tmp:
        work = Path(tmp)
        shutil.copy2(repo_gen, work / "gen_seed.py")
        shutil.copy2(HERE / "patch_gen_seed.py", work / "patch_gen_seed.py")

        gen = work / "gen_seed.py"
        src = gen.read_text(encoding="utf-8")
        if NEW_LINE in src:
            gen.write_text(src.replace(NEW_LINE, OLD_LINE, 1), encoding="utf-8")
        assert OLD_LINE in gen.read_text(encoding="utf-8"), "could not stage unpatched copy"

        before = gen.read_bytes()

        out = run_patch(work)
        assert "patched" in out and "already" not in out, f"unexpected first-run output: {out}"

        after = gen.read_bytes()
        before_lines = before.split(b"\n")
        after_lines = after.split(b"\n")
        assert len(before_lines) == len(after_lines), "patch changed the line count"
        target = OLD_LINE.encode()
        target_idx = before_lines.index(target)
        assert after_lines[target_idx] == NEW_LINE.encode(), "target line was not replaced"
        for idx, (b, a) in enumerate(zip(before_lines, after_lines)):
            if idx != target_idx:
                assert a == b, f"line {idx + 1} is not byte-identical after patch"

        proc = subprocess.run(
            [sys.executable, str(gen)],
            cwd=work,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"patched gen_seed.py failed: {proc.stderr}"
        assert NEW_TUPLE in proc.stdout, f"unexpected seed output: {proc.stdout}"
        seed_file = work / "seed_data.txt"
        assert seed_file.exists(), "patched copy did not emit seed_data.txt"
        assert NEW_TUPLE in seed_file.read_text(encoding="utf-8")

        out = run_patch(work)
        assert "already patched" in out, f"second run was not a no-op: {out}"
        assert gen.read_bytes() == after, "second patch application changed the file"

    print("OK: patch replaces only the seed line and is idempotent")


if __name__ == "__main__":
    main()
