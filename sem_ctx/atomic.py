import os
import secrets
import stat
from pathlib import Path


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """
    Writes data to path through a temporary file in the same directory, so
    readers see either the old file or the complete new one.

    An existing file keeps its permission bits. A new file gets the usual
    umask-based mode. tempfile.mkstemp is not used because it always creates
    0600 files. Symlinks are not special here: callers that need to write
    through a link pass the resolved target.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None

    tmp_path = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    # O_EXCL never reuses an existing name. 0o666 lets the umask decide the mode.
    # O_BINARY stops the Windows CRT from translating LF to CRLF in the temp file.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp_path, flags, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
