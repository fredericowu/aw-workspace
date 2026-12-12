"""Guard: docs/design must stay untracked (designs live in presentations)."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _git(*args):
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_docs_design_is_not_tracked():
    if _git("rev-parse", "--is-inside-work-tree").returncode != 0:
        pytest.skip("not a git checkout")
    res = _git("ls-files", "docs/design")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "", (
        "docs/design must not be tracked; put designs in a presentation "
        "(see 'Where docs and designs go' in AGENTS.md):\n" + res.stdout
    )
