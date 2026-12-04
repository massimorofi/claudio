import os
import shutil
import subprocess
import sys
import tempfile
import unittest


def _resolve_python3():
    """Return the real python3 interpreter path, or None."""
    candidates = []
    if sys.executable:
        candidates.append(os.path.realpath(sys.executable))
    found = shutil.which("python3")
    if found:
        candidates.append(os.path.realpath(found))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class MinimalEnvProbeTest(unittest.TestCase):
    def test_clean_env_probe(self):
        python3 = _resolve_python3()
        if python3 is None:
            self.skipTest("no usable python3 interpreter found")

        tmp_dir = tempfile.mkdtemp(prefix="minimal-env-")
        self.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)
        link_path = os.path.join(tmp_dir, "python3")
        os.symlink(python3, link_path)

        try:
            result = subprocess.run(
                [
                    "env",
                    "-i",
                    "PATH=" + tmp_dir,
                    "HOME=/tmp",
                    "python3",
                    "-c",
                    "print('ok')",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        self.assertEqual(
            result.returncode,
            0,
            "probe failed: rc=%s stderr=%s" % (result.returncode, result.stderr),
        )
        self.assertEqual(result.stdout.strip(), "ok")
        self.assertFalse(
            os.path.exists(tmp_dir),
            "temporary PATH directory %s still exists after cleanup" % tmp_dir,
        )


if __name__ == "__main__":
    unittest.main()
