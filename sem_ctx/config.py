import os
import json
import sys
from pathlib import Path

from dotenv import dotenv_values

from sem_ctx.atomic import atomic_write_bytes


class ContextDirectoryNotResolvedError(Exception):
    """Raised when the active target directory cannot be determined."""
    pass


class ConfigError(Exception):
    """Raised when an existing configuration file cannot be safely updated."""
    pass


def get_global_config_path() -> Path:
    """Returns the path to the global sem-ctx configuration file."""
    return Path.home() / ".config" / "sem-ctx" / "config.json"


def set_default_target_dir(path: str) -> Path:
    """Sets the default target directory in the global configuration file."""
    resolved_path = Path(path).resolve()
    if not resolved_path.exists():
        raise FileNotFoundError(f"The path '{path}' does not exist.")
    if not resolved_path.is_dir():
        raise NotADirectoryError(f"The path '{path}' is not a directory.")

    config_path = get_global_config_path()

    config_data = {}
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config_data = json.load(f)
        except (OSError, ValueError) as e:
            # Never replace a file we cannot read: it may hold other settings.
            raise ConfigError(
                f"Refusing to overwrite unreadable global config '{config_path}': {e}. "
                "Fix or remove the file and try again."
            ) from e
        if not isinstance(config_data, dict):
            raise ConfigError(
                f"Refusing to overwrite global config '{config_path}' because it is not a JSON object."
            )

    config_data["default_dir"] = str(resolved_path)

    payload = json.dumps(config_data, indent=2, ensure_ascii=False).encode("utf-8")
    # Write through a symlinked config to its target. os.replace on the link
    # itself would swap the link for a regular file and leave the target stale.
    atomic_write_bytes(config_path.resolve(), payload, default_mode=0o600)

    return resolved_path


def _validated_dir(value: str, source: str) -> Path:
    if not isinstance(value, str):
        raise ValueError(f"{source} must be a string path, got {type(value).__name__}.")
    try:
        expanded = Path(value).expanduser()
    except RuntimeError as e:
        raise ValueError(f"{source} path '{value}' could not be expanded: {e}") from e
    resolved = expanded.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"{source} path '{value}' does not exist.")
    if not resolved.is_dir():
        raise NotADirectoryError(f"{source} path '{value}' is not a directory.")
    return resolved


def resolve_target_dir(cli_dir: str = None) -> Path:
    """
    Resolves the active target directory based on the hierarchy:
    1. CLI Argument
    2. SEM_CTX_DIR environment variable
    3. Local .sem-ctx.json in current directory
    4. Local .env in current directory
    5. Global config (~/.config/sem-ctx/config.json)
    """
    # 1. CLI Argument
    if cli_dir:
        return _validated_dir(cli_dir, "CLI specified target directory")

    # 2. Environment Variable
    env_dir = os.environ.get("SEM_CTX_DIR")
    if env_dir:
        return _validated_dir(env_dir, "Environment variable SEM_CTX_DIR")

    # 3. Local Workspace JSON Config
    local_json = Path.cwd() / ".sem-ctx.json"
    if local_json.exists():
        try:
            with open(local_json, "r", encoding="utf-8") as f:
                data = json.load(f)
                val = data.get("SEM_CTX_DIR")
        except Exception as e:
            print(f"Warning: Ignoring malformed local config '{local_json}': {e}", file=sys.stderr)
        else:
            if val is not None and val != "":
                return _validated_dir(val, "Local config '.sem-ctx.json' specified")

    # 4. Local Workspace .env Config. The explicit path stops python-dotenv from
    # searching parent directories, and dotenv_values does not touch os.environ.
    local_env = Path.cwd() / ".env"
    if local_env.exists():
        val = dotenv_values(local_env).get("SEM_CTX_DIR")
        if val:
            return _validated_dir(val, "Local '.env' specified")

    # 5. Global Config
    global_config = get_global_config_path()
    if global_config.exists():
        try:
            with open(global_config, "r", encoding="utf-8") as f:
                data = json.load(f)
                val = data.get("default_dir")
        except Exception as e:
            print(f"Warning: Ignoring malformed global config '{global_config}': {e}", file=sys.stderr)
        else:
            if val is not None and val != "":
                return _validated_dir(val, "Global config 'default_dir'")

    raise ContextDirectoryNotResolvedError(
        "Could not resolve the target directory.\n"
        "Please provide it using one of the following methods:\n"
        "1. Pass the path explicitly: sem-ctx --dir <path> <command>\n"
        "2. Set the global default:  sem-ctx set-default <path>\n"
        "3. Set the environment variable: export SEM_CTX_DIR=<path>\n"
        "4. Place a '.env' or '.sem-ctx.json' file containing SEM_CTX_DIR in your active workspace."
    )
