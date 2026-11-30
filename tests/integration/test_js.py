"""Run the stage page's pure JavaScript tests (tests/js, Node's own test runner) with the Python suite.

They need no browser and no npm packages, only Node. Without Node the test is skipped.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def test_the_pure_javascript_tests_pass() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed.")
    files = sorted(str(path) for path in (REPO / "tests" / "js").glob("*.test.mjs"))
    assert files, "tests/js holds no *.test.mjs files"
    result = subprocess.run([node, "--test", *files], cwd=REPO, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
