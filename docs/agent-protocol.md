# Agent Protocol

`sem-ctx install-protocol` writes a short protocol for coding agents into a
project's `AGENTS.md`. It tells agents when to use `sem-ctx search` and
`sem-ctx template`, and what to do with the results. Public usage is in
[README.md](../README.md#3-installing-agent-instructions). Code: `sem_ctx/protocol.py`.

## Source of Truth

- The canonical text is **`sem_ctx/protocol.md`**. Edit that file and nothing else.
- It is shipped as package data (`[tool.setuptools.package-data]` in
  `pyproject.toml`) and loaded with `importlib.resources`, so installed and
  editable copies read the same text.
- Projects that already ran `install-protocol` keep their old copy until someone
  runs it again. `install-protocol` replaces the managed block in place, so
  re-running it is the way to update.
- This repository's own `AGENTS.md` has no managed block. It is maintained by
  hand and is not generated from `protocol.md`.

## Managed Block

Markers (constants in `protocol.py`):

```
<!-- SEM-CTX-PROTOCOL:BEGIN -->
...protocol.md text, stripped...
<!-- SEM-CTX-PROTOCOL:END -->
```

## install-protocol Behavior

`install_protocol(path)` resolves the file first:

- No argument: `./AGENTS.md`.
- An existing directory: `<dir>/AGENTS.md`.
- Anything else: treated as the file path. It is created if missing.

Then it reads the file as strict UTF-8 and checks the markers:

| Existing file | Result |
| --- | --- |
| Invalid UTF-8 | `ValueError`; nothing written. |
| Marker counts differ, or more than one pair | `ValueError`; nothing written. |
| END marker before BEGIN | `ValueError`; nothing written. |
| Exactly one matching pair | Replace the block. Text before and after it is kept byte-for-byte. |
| No markers, with content | Append the block after the file's trailing whitespace is trimmed, separated by a blank line. |
| Missing file, or empty file | Write the block. "created" is reported only when the file did not exist. |

Line endings: if the file contains any `\r\n`, the block uses CRLF; otherwise LF.

Writes go through `atomic_write_bytes`, so a crash cannot leave a partial file.
An existing AGENTS.md keeps its permission bits. A new file gets the umask
default. A symlinked AGENTS.md is resolved first: the write goes to the link's
target, and the link itself is not changed. Writing replaces the target's inode,
so hard links to that target no longer share its content.

The CLI prints `Success: created|updated Semantic Context agent protocol in: <path>`.

## Changing the Protocol

1. Edit `sem_ctx/protocol.md`.
2. If the change describes CLI behavior, update the matching section of
   `README.md` in the same commit. The protocol must not describe commands or
   flags that do not exist.
3. Keep the protocol short and in the agent's terms. Agents read it in every
   project that installed it, so every line costs context there.
4. Run the tests. `test_default_protocol_loads_from_package` checks the packaged
   load path, and the `test_install_protocol_*` tests check the marker rules.

## Tests

`tests/test_sem_ctx.py`: `test_install_protocol_creates_agents_file`,
`test_install_protocol_replaces_existing_block`,
`test_install_protocol_refuses_orphan_marker_without_writing`,
`test_install_protocol_is_idempotent_and_keeps_surrounding_text`,
`test_install_protocol_rejects_invalid_utf8_without_rewriting`,
`test_install_protocol_preserves_crlf_line_endings`, and
`test_default_protocol_loads_from_package`.
