# Agent Protocol and Skill Setup

`sem-ctx agents install` installs both the short agent protocol block in a
project's `AGENTS.md` and the matching `sem-ctx` skill through `npx skills`.
`sem-ctx install-protocol` remains as the instructions-only compatibility
command. Public usage is in
[README.md](../README.md#3-installing-agent-instructions-and-skills).
Code: `sem_ctx/protocol.py` and `sem_ctx/agents.py`.

## Source of Truth

- The canonical short protocol text is **`sem_ctx/protocol.md`**. Edit that
  file and nothing else for the `AGENTS.md` block.
- The canonical skill is **`sem_ctx/skills/sem-ctx/SKILL.md`**. Its YAML
  frontmatter uses `name: sem-ctx` and a task-oriented `description`. It expands
  on search versus template lookup, target directory resolution, initial
  indexing, workflows, and error handling / exit codes.
- Both files are shipped as package data (`[tool.setuptools.package-data]` in
  `pyproject.toml`) and loaded with `importlib.resources`, so installed wheels
  and editable copies match.
- `sem_ctx/agents.py` keeps the skill directory materialized with
  `importlib.resources.as_file` for the full duration of the `npx` child
  process.
- Projects that already ran `install-protocol` or `agents install` keep their
  old copy until re-run. Both commands replace the same managed block in place.
- This repository's own `AGENTS.md` has no managed block. It is maintained by
  hand and is not generated from `protocol.md`.

## Managed Block

Markers (constants in `protocol.py`):

```
<!-- SEM-CTX-PROTOCOL:BEGIN -->
...protocol.md text, stripped...
<!-- SEM-CTX-PROTOCOL:END -->
```

## `agents install` Flow

`sem_ctx/agents.py` (`install_agents`) performs setup in this order:

1. Resolve the target project directory once (`resolve_project_dir`):
   - Defaults to `Path.cwd().resolve()`. It ignores `SEM_CTX_DIR`,
     `.sem-ctx.json`, `.env`, and global config.
   - Accepts either the global `--dir` flag or the optional positional `path`
     argument; rejects conflicting values, empty strings, missing paths, and
     non-directories with `ValueError`.
2. Validate `--agent` values (`validate_agents`): reject empty/whitespace-only
   IDs and IDs starting with `-`, preserve order, and deduplicate.
3. Resolve `AGENTS.md` inside the target project with `resolve_agents_path`
   (follows symlinks to the target file while keeping the link untouched).
4. Preflight `AGENTS.md` via `prepare_protocol_update` before calling `npx`.
   Invalid UTF-8 or malformed/duplicate/reversed markers fail before any child
   process starts.
5. Locate `npx` on `PATH` with `shutil.which("npx")` (finds `npx.cmd`/`npx.exe`
   on Windows via `PATHEXT`). Missing `npx` raises `AgentSetupError` with
   Node.js installation guidance.
   - `resolve_npx_command` resolves Windows batch shims (`.cmd`/`.bat`) and
     extensionless Windows shims to `[node, npx-cli.js]` (checking sibling
     `node.exe`/`node`, `shutil.which("node")`, `node_modules/npm/bin/npx-cli.js`
     beside `npx` or `node`, and `npm-prefix.js`) so `CreateProcess` passes
     arguments directly without `cmd.exe` parsing. If `node` or `npx-cli.js`
     cannot be located, it refuses to fall back to a command shell and raises
     `AgentSetupError`.
6. Snapshot existing project-local skill copies matching
   `<project_dir>/*/skills/sem-ctx/SKILL.md` or
   `<project_dir>/agent/subagents/*/skills/sem-ctx/SKILL.md`
   (`snapshot_installed_skills`; covers all agent `skillsDir` layouts and Eve
   subagent directories in pinned `skills@1.13.0`), then run the
   resolved command with `shell=False`, `cwd=str(project_dir)`, and an isolated
   `XDG_STATE_HOME` (`isolated_skills_state_env`) containing
   `skills/.skill-lock.json` with `dismissed.findSkillsPrompt: true` so the
   pinned CLI never offers a global `find-skills` install or mutates the user's
   global skills lock file:
   `npx --yes skills@1.13.0 add <abs-skill-dir> --skill sem-ctx --project --copy --no-lockfile --no-gitignore [--agent <id> ...] [--yes]`.
   - `SKILLS_CLI_VERSION` in `sem_ctx/agents.py` is pinned to `"1.13.0"`.
   - To bump the pin, verify those flags, the Node.js `engines` minimum
     (currently `>=22.20.0`), the `UNIVERSAL_AGENTS` /
     `NON_UNIVERSAL_AGENT_SKILLS_DIRS` mappings, the
     `*/skills/<name>/SKILL.md` and `agent/subagents/*/skills/<name>/SKILL.md`
     layouts, and the `XDG_STATE_HOME` lock schema (`version: 3`, `skills`,
     `dismissed.findSkillsPrompt`) remain valid in the new `skills` release,
     update `SKILLS_CLI_VERSION`, `README.md`, and this file, and run unit
     tests plus a packaged wheel smoke test.
   - Child return codes `130` / `-2` or `KeyboardInterrupt` raise
     `AgentSetupError(exit_code=130)` reporting that `AGENTS.md` was not
     updated. Other positive return codes propagate as the exit code; other
     nonzero codes (for example, a negative signal number) exit 1.
   - After a `0` exit code, re-snapshot the same project-local skill paths
     (`_verify_skill_install`). Require at least one newly created or replaced
     file (since the pinned `skills` CLI exits `0` when an interactive user
     declines or cancels). When explicit `--agent` IDs are provided, require
     every known selected agent's expected destination (or `agent/skills` /
     `agent/subagents/*/skills` for `eve`) to be newly created or replaced.
     When `--agent` is omitted and a `skills` config source exists
     (`skills.config.yaml`/`.yml`, global `config.yaml`/`.yml`, or
     `SKILLS_CONFIG`, unless `SKILLS_NO_CONFIG` is truthy), query
     `skills@1.13.0 config list --json` in the target project first and apply
     the same destination check to the allowed `agents.default` entries
     (filtered by `agents.include` / `agents.exclude`). If any selected or
     default destination is missing or skipped (for example, due to a category
     directory conflict), raise `AgentSetupError(exit_code=1)` listing which
     destinations were installed and which were missing or skipped, without
     updating `AGENTS.md`.
7. Write the block via `commit_protocol_update`. Before calling
   `atomic_write_bytes`, it re-reads `AGENTS.md`; if the file changed while the
   child ran, it re-runs `prepare_protocol_update` against the fresh content so
   concurrent edits are preserved (and fails safely without overwriting if the
   concurrent edit broke UTF-8 or markers).
8. If step 7 fails after the skill succeeded, `AgentSetupError` reports that
   the skill was installed and `AGENTS.md` failed, telling the user to re-run
   `sem-ctx agents install`.

## install-protocol Behavior

`install_protocol(path)` resolves the file first:

- No argument: `./AGENTS.md`.
- An existing directory: `<dir>/AGENTS.md`.
- Anything else: treated as the file path. It is created if missing.

Then it calls `prepare_protocol_update`, reading the file as strict UTF-8 and
checking the markers:

| Existing file | Result |
| --- | --- |
| Invalid UTF-8 | `ValueError`; nothing written. |
| Marker counts differ, or more than one pair | `ValueError`; nothing written. |
| END marker before BEGIN | `ValueError`; nothing written. |
| Exactly one matching pair | Replace the block. Text before and after it is kept byte-for-byte. |
| No markers, with content | Append the block after the existing text, which is kept as written. A newline is added first if needed, so a blank line separates them. Trailing whitespace in the existing text is not trimmed. |
| Missing file, or empty file | Write the block. "created" is reported only when the file did not exist. |

Line endings: if the file contains any `\r\n`, the block uses CRLF; otherwise LF.

Writes go through `atomic_write_bytes`, so a crash cannot leave a partial file.
An existing AGENTS.md keeps its permission bits. A new file gets the umask
default. A symlinked AGENTS.md is resolved first: the write goes to the link's
target, and the link itself is not changed. Writing replaces the target's inode,
so hard links to that target no longer share its content.

The CLI prints `Success: created|updated Semantic Context agent protocol in: <path>`.

## Changing the Protocol or Skill

1. Edit `sem_ctx/protocol.md` (short `AGENTS.md` block) and/or
   `sem_ctx/skills/sem-ctx/SKILL.md` (detailed skill).
2. If the change describes CLI behavior, update the matching section of
   `README.md` in the same commit. Do not describe commands or flags that do
   not exist.
3. Keep `protocol.md` short and in the agent's terms. Agents read it in every
   project that installed it, so every line costs context there.
4. Run the tests. `test_default_protocol_loads_from_package` and
   `test_packaged_skill_loads_with_frontmatter` check the packaged load paths;
   the `test_install_protocol_*` and `test_*agents*` tests check marker,
   concurrency, and `npx` orchestration rules.

## Tests

`tests/test_sem_ctx.py`: `test_install_protocol_creates_agents_file`,
`test_install_protocol_replaces_existing_block`,
`test_install_protocol_refuses_orphan_marker_without_writing`,
`test_install_protocol_is_idempotent_and_keeps_surrounding_text`,
`test_install_protocol_rejects_invalid_utf8_without_rewriting`,
`test_install_protocol_preserves_crlf_line_endings`,
`test_default_protocol_loads_from_package`, and the `test_agents_install_*` /
`test_packaged_skill_loads_with_frontmatter` / `test_commit_protocol_update_*`
tests.
