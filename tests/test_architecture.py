import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).parents[1]


def test_layers_import_only_what_they_may() -> None:
    lint_imports = Path(sys.executable).parent / "lint-imports"

    result = subprocess.run(
        [lint_imports, "--config", PROJECT / "pyproject.toml"],
        capture_output=True,
        text=True,
        check=False,
        cwd=PROJECT,
    )

    assert result.returncode == 0, result.stdout[-1500:]
