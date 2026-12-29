import os
import json
import hashlib
from pathlib import Path

from sem_ctx.atomic import atomic_write_bytes
from sem_ctx.embeddings import MODEL_NAME

# Bump when the layout of a cached file entry changes (for example, chunked vectors).
# Caches written with a different version or model are discarded and rebuilt.
CACHE_SCHEMA_VERSION = 3


def get_cache_dir() -> Path:
    """
    Returns the platform-appropriate global cache directory.
    Uses LOCALAPPDATA on Windows and ~/.cache/ on other platforms.
    """
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "sem-ctx" / "Cache"
    return Path.home() / ".cache" / "sem-ctx"


def get_cache_file_path(target_dir: Path) -> Path:
    """
    Computes a SHA-256 hash of the resolved absolute path of the target directory
    and returns the corresponding cache file path.
    """
    abs_path_str = str(target_dir.resolve())
    path_hash = hashlib.sha256(abs_path_str.encode("utf-8")).hexdigest()
    return get_cache_dir() / f"{path_hash}.json"


def empty_cache(target_dir: Path) -> dict:
    """Returns an empty in-memory cache for the target directory."""
    return {
        "schema_version": CACHE_SCHEMA_VERSION,
        "model": MODEL_NAME,
        "target_dir": str(target_dir.resolve()),
        "last_updated": None,
        "files": {}
    }


def load_cache(target_dir: Path) -> dict:
    """
    Loads and returns the cache dictionary for a given target directory.
    Returns an empty cache if the file is missing, unreadable, or was written
    with a different schema version or embedding model.
    """
    cache_file = get_cache_file_path(target_dir)
    default_schema = empty_cache(target_dir)

    try:
        if not cache_file.exists():
            return default_schema
    except OSError:
        # If stat fails (e.g. permission denied), return the default empty schema.
        return default_schema

    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        # If read/parse fails (e.g. permission denied or corruption),
        # return the default empty schema.
        return default_schema

    if not isinstance(data, dict) or "files" not in data or "target_dir" not in data:
        return default_schema
    if data.get("schema_version") != CACHE_SCHEMA_VERSION or data.get("model") != MODEL_NAME:
        return default_schema
    return data


def save_cache(target_dir: Path, cache_data: dict) -> None:
    """
    Saves the cache dictionary to the appropriate global cache file.
    The write is atomic, so a failed save leaves the previous cache intact.
    """
    data_to_write = dict(cache_data)
    data_to_write["schema_version"] = CACHE_SCHEMA_VERSION
    data_to_write["model"] = MODEL_NAME
    data_to_write["target_dir"] = str(target_dir.resolve())

    payload = json.dumps(data_to_write, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    atomic_write_bytes(get_cache_file_path(target_dir), payload, default_mode=0o600, preserve_mode=False)


def clear_cache(target_dir: Path) -> bool:
    """
    Deletes the cache file for the specified target directory if it exists.
    Returns True if the file was deleted. Returns False if there was no file or
    the OS refused the delete, so callers can check the result.
    """
    cache_file = get_cache_file_path(target_dir)
    if cache_file.exists():
        try:
            cache_file.unlink()
            return True
        except OSError:
            return False
    return False
