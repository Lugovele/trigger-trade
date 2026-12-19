"""Fresh per-test directories under the repository workspace."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat


def fresh_workspace_dir(path: Path) -> Path:
    """Recreate a test-owned directory, including Windows read-only leftovers."""

    if path.exists():
        shutil.rmtree(path, onerror=_clear_readonly_and_retry)
    path.mkdir(parents=True)
    return path


def _clear_readonly_and_retry(function, target, exc_info) -> None:
    if not isinstance(exc_info[1], PermissionError):
        raise exc_info[1]
    os.chmod(target, stat.S_IRWXU)
    function(target)
