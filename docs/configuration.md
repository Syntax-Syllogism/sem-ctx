# Configuration and Target Directory

Every command except `set-default` and `install-protocol` needs a target
directory: the folder of markdown files to index. User-facing rules are in
[README.md](../README.md#configuration--target-directory-resolution). This file
records the as-built behavior that the README does not spell out.

Code: `sem_ctx/config.py`, `resolve_target_dir` and `set_default_target_dir`.

## Resolution Order

The first source that yields a value wins. Empty values count as unset.

1. `--dir <path>` on the command line.
2. The `SEM_CTX_DIR` environment variable.
3. `.sem-ctx.json` in the current working directory, key `SEM_CTX_DIR`.
4. `.env` in the current working directory, key `SEM_CTX_DIR`.
5. The global config `~/.config/sem-ctx/config.json` (same path on every
   platform), key `default_dir`.

If none resolves, `ContextDirectoryNotResolvedError` is raised with the list of
ways to provide a directory.

## Rules Beyond the README

- **A value that names a missing path is an error, not a fallthrough.** If the
  value from any source does not name an existing directory, the command exits 1
  with `Error: ...`, and later sources are not tried.
- **A malformed `.sem-ctx.json` or global config is ignored with a warning** on
  stderr, and resolution continues. "Malformed" means invalid JSON or a top-level
  value that is not an object.
- **Only the working directory is searched.** Parent directories and the install
  location are not searched for `.env` or `.sem-ctx.json`.
- **`.env` is read with `dotenv_values`.** It never modifies `os.environ`, so the
  file cannot change the environment of other code in the process.
- **The result is always absolute**: `Path(value).resolve()`.

## Global Config Writes

`set-default <path>` resolves the path, requires that it exists and is a
directory, then writes `default_dir` into the global config:

- Other keys in an existing config are kept.
- An existing file that cannot be read or parsed, or whose top level is not a
  JSON object, raises `ConfigError` and is left unchanged. The message asks the
  user to fix or remove the file.
- The write goes through `atomic_write_bytes`, so the file is never half-written.
- If the config path is a symlink, the write goes to the resolved target. The
  link stays a link and its target is updated.
- The config directory is created if missing.

## Tests

`tests/test_sem_ctx.py` covers the precedence chain (`test_resolve_target_dir_*`,
`test_*dotenv*`, `test_sem_ctx_json_*`), malformed-config handling, `set-default`
refusal and key preservation, and the CLI error exit for a bad path. Add a test
here when changing the order or the rules above.
