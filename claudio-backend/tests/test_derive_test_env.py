"""Tests for scripts/derive_test_env.py."""

import importlib.util
import re
from pathlib import Path


def _load_script():
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "scripts" / "derive_test_env.py"
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("derive_test_env", candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise FileNotFoundError("scripts/derive_test_env.py not found")


dte = _load_script()


def test_pytest_ini_pythonpath(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = benchmark\n")
    result = dte.derive(tmp_path)
    assert "benchmark" in result["pythonpath"]


def test_pyproject_pythonpath(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src", "benchmark"]\n'
    )
    result = dte.derive(tmp_path)
    assert "src" in result["pythonpath"]
    assert "benchmark" in result["pythonpath"]


def test_pyproject_install_step_with_dev_extras(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\n\n'
        '[project.optional-dependencies]\ndev = ["pytest"]\n'
    )
    result = dte.derive(tmp_path)
    assert any("pip install -e .[dev]" in step for step in result["install_steps"])


def test_tox_ini_pythonpath_and_deps(tmp_path):
    (tmp_path / "tox.ini").write_text(
        "[pytest]\npythonpath = benchmark\n\n"
        "[testenv]\ndeps =\n    pytest\n    httpx\n"
    )
    result = dte.derive(tmp_path)
    assert "benchmark" in result["pythonpath"]
    assert "python3 -m pip install pytest" in result["install_steps"]
    assert "python3 -m pip install httpx" in result["install_steps"]


def test_setup_cfg_pythonpath(tmp_path):
    (tmp_path / "setup.cfg").write_text("[tool:pytest]\npythonpath = benchmark\n")
    result = dte.derive(tmp_path)
    assert "benchmark" in result["pythonpath"]


def test_makefile_pythonpath(tmp_path):
    (tmp_path / "Makefile").write_text(
        "export PYTHONPATH := benchmark:src\n\n"
        "test:\n\tPYTHONPATH=benchmark python3 -m pytest\n"
    )
    result = dte.derive(tmp_path)
    assert "benchmark" in result["pythonpath"]
    assert "src" in result["pythonpath"]


def test_workflow_yml_pythonpath_and_install(tmp_path):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "jobs:\n"
        "  test:\n"
        "    env:\n"
        "      PYTHONPATH: benchmark\n"
        "    steps:\n"
        "      - run: pip install -e .[dev]\n"
        "      - run: python3 -m pytest -q\n"
    )
    result = dte.derive(tmp_path)
    assert "benchmark" in result["pythonpath"]
    assert any("pip install -e .[dev]" in step for step in result["install_steps"])


def test_no_config_fallback(tmp_path):
    result = dte.derive(tmp_path)
    assert result["pythonpath"] == []
    assert result["install_steps"] == []
    export = dte.format_export(result, tmp_path)
    assert f'export PYTHONPATH="{dte.DEFAULT_PYTHONPATH}"' in export


def test_export_always_emits_pythonpath_line(tmp_path):
    result = dte.derive(tmp_path)
    export = dte.format_export(result, tmp_path)
    assert re.search(r'^export PYTHONPATH="[^"]+"$', export, re.MULTILINE)


def test_export_includes_detected_entries(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = benchmark\n")
    result = dte.derive(tmp_path)
    export = dte.format_export(result, tmp_path)
    assert 'export PYTHONPATH="benchmark"' in export


def test_export_includes_recommended_pytest_command(tmp_path):
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\npythonpath = benchmark\ntestpaths = tests\n"
    )
    result = dte.derive(tmp_path)
    export = dte.format_export(result, tmp_path)
    assert "python3 -m pytest tests -q" in export


def test_entries_deduplicated_across_sources(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = benchmark\n")
    (tmp_path / "setup.cfg").write_text("[tool:pytest]\npythonpath = benchmark src\n")
    result = dte.derive(tmp_path)
    assert result["pythonpath"].count("benchmark") == 1
    assert "src" in result["pythonpath"]


def test_main_export_mode(tmp_path, capsys):
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = benchmark\n")
    exit_code = dte.main(["--root", str(tmp_path), "--export"])
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "export PYTHONPATH=" in out
    assert "benchmark" in out
    assert "pytest" in out


def test_main_summary_mode(tmp_path, capsys):
    exit_code = dte.main(["--root", str(tmp_path)])
    out = capsys.readouterr().out
    assert exit_code == 0
    assert "PYTHONPATH" in out
