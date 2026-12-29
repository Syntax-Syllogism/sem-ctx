import os
import secrets
import stat
from pathlib import Path


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    default_mode: int | None = None,
    preserve_mode: bool = True,
) -> None:
    """
    Writes data to path through a temporary file in the same directory, so
    readers see either the old file or the complete new one.

    The target mode is the existing file's mode when preserve_mode is true and
    the file exists, else default_mode, else the usual umask-based mode. When
    default_mode is set, the temp file is opened with it (never briefly
    world-readable) and a missing direct parent directory is created with 0700.
    tempfile.mkstemp is not used because it always creates 0600 files. Symlinks
    are not special here: callers that need to write through a link pass the
    resolved target.
    """
    if default_mode is not None:
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        created_parent = False
        try:
            path.parent.mkdir(mode=0o700)
            created_parent = True
        except FileExistsError:
            if not path.parent.is_dir():
                raise
        if created_parent:
            os.chmod(path.parent, 0o700)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)

    existing_mode = stat.S_IMODE(path.stat().st_mode) if preserve_mode and path.exists() else None
    mode = existing_mode if existing_mode is not None else default_mode
    open_mode = 0o666 if default_mode is None else default_mode

    tmp_path = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    # O_EXCL never reuses an existing name. 0o666 lets the umask decide the mode.
    # O_BINARY stops the Windows CRT from translating LF to CRLF in the temp file.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp_path, flags, open_mode)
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
