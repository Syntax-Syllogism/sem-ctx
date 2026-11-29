# Architecture

This file maps the as-built code: which module owns what, how a command flows
through them, and the conventions shared across modules. Public usage is in
[README.md](../README.md). Topic details live in the other files in this folder:

- [configuration.md](configuration.md): target directory resolution and config files.
- [indexing.md](indexing.md): scanning, chunking, the cache, and search scoring.
- [template-lookup.md](template-lookup.md): template ranking and target-folder inference.
- [agent-protocol.md](agent-protocol.md): the agent protocol text and `install-protocol`.

## Module Map

| Module | Owns |
| --- | --- |
| `sem_ctx/cli.py` | argparse definitions, command dispatch (`_run`), text and JSON rendering, the top-level error boundary (`main`). |
| `sem_ctx/config.py` | Target directory resolution (`resolve_target_dir`), the global config file, `set-default`. |
| `sem_ctx/core.py` | Markdown scanning, chunking, incremental index updates, search and template orchestration (`search_directory`, `template_hits`), snippets. |
| `sem_ctx/cache.py` | Cache file location, schema and model check, load and save. |
| `sem_ctx/embeddings.py` | `MODEL_NAME`, lazy fastembed model loading, batched embedding, cosine scoring (`semantic_search`). |
| `sem_ctx/creation.py` | Template ranking, candidate qualification, target-folder inference, nearby files, naming notes. |
| `sem_ctx/protocol.py` and `sem_ctx/protocol.md` | Packaged agent protocol text and the managed block installer. |
| `sem_ctx/atomic.py` | `atomic_write_bytes`: temp file in the same directory, fsync, `os.replace`. Keeps an existing file's mode. |
| `sem_ctx/__init__.py` | `__version__`, used by `--version`. |

`cli.py` parses arguments and renders output. Indexing and search logic belongs
in `core.py`, not in `cli.py`; keep it that way when adding a command.

## Command Flow

- `set-default` and `install-protocol` do not need a target directory. They run
  before `resolve_target_dir`.
- `search` and `template` call `core.search_directory` and `core.template_hits`.
  Both refresh the index first (`refresh_index`: load cache, incremental update,
  save only if something changed), then score it.
- `reindex` calls `core.rebuild_index`, which builds a new index in memory and
  replaces the cache only on success.
- Snippets are read from disk only for the results that are returned.

## Error and Exit Conventions

- `cli.main` is the single error boundary. Any exception from a command prints
  `Error: <message>` to stderr and exits 1. Tracebacks are not shown to users.
- `KeyboardInterrupt` prints `Operation cancelled by user.` and exits 130.
- argparse usage errors (including `--limit` below 1) exit 2.
- `search` with no matches exits 0 (text: a message; JSON: `[]`).
- `template` exits 1 when no candidate qualifies, in both text and JSON modes.
- Warnings about skipped files and malformed config go to stderr and do not change
  the exit status.
- Modules raise exceptions and `cli.py` decides how they are shown. One exception:
  `embeddings.get_model` prints an error and exits 1 when `fastembed` is missing.

## Conventions

- Use `pathlib.Path` for filesystem work. Relative document paths in the index
  are POSIX-style (`Path.as_posix()`).
- Every write of a user-visible or persisted file goes through
  `atomic.atomic_write_bytes`: the cache, the global config, and AGENTS.md.
- Modules import `fastembed` lazily, through `embeddings.get_model`, so commands
  such as `set-default` start without loading the model.

## Tests

- Single file: `tests/test_sem_ctx.py`, one class `TestSemCtx` (`unittest`).
- `setUp` points the global config at a temporary location and isolates the
  environment, so tests do not read the host's config.
- `keyword_embeddings` replaces the model. Use it for any test that indexes or
  searches; the real model is never downloaded in tests.
- `run_cli(*argv)` runs `cli.main` in-process and returns exit code, stdout, and
  stderr. Use it to test exit codes and JSON shapes.
- Run with `uv run python -m unittest discover -s tests`.
