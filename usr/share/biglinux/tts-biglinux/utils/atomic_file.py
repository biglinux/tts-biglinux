"""Program files replaced whole, so a crash never leaves one half written."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path


def write_text_atomically(path: Path, text: str) -> None:
    """Write *text* to a temporary file beside *path*, then rename it over.

    A symlink is followed, so the file it names is the one replaced, and an
    existing file keeps its permissions; a new one gets the umask's.
    """
    target = path.resolve()
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            if mode is not None:
                os.fchmod(file.fileno(), mode)
            file.write(text)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
