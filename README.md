# Semantic Context CLI

`sem-ctx` is a lightweight, local, location-agnostic semantic search utility written in Python. It provides fast semantic search using a local vector embedding engine and template lookup for agent workflows.

## Installation

`sem-ctx` can be installed in editable mode, which keeps the command pointed at
this checkout while you work on the code.

### Windows

On Windows, install from the project directory:

```powershell
cd C:\Users\USER\syntax-syllogism\sem-ctx
py -m pip install -e .
```

This registers the `sem-ctx` command in the active Python environment.

### Ubuntu Linux

On recent Ubuntu/Python installations, running `pip install -e .` against the
system Python may fail with an "externally managed environment" warning. That is
Python protecting packages managed by Ubuntu's package manager.

If you use `uv`, install the CLI as an isolated editable tool:

```bash
cd sem-ctx
uv tool install --editable .
```

If you prefer a local virtual environment:

```bash
cd sem-ctx
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Avoid `pip install -e . --break-system-packages` unless you intentionally want to
modify the OS-managed Python environment.

## Configuration & Target Directory Resolution

You don't need to specify the `--dir` argument on every invocation. The tool resolves the active target directory by checking the following hierarchy:

1. **Explicit argument:** `sem-ctx --dir ~/notes/my-docs search "login issues"`
2. **Environment variable:** The `SEM_CTX_DIR` env var.
3. **Local configuration:** `SEM_CTX_DIR` in `.sem-ctx.json` or `.env` in the current working directory. `.sem-ctx.json` is checked first. Parent directories are not searched. A `.env` file is read only for this lookup and never changes your shell environment. A malformed config file is skipped with a warning.
4. **Global configuration:** A path set in your user config file (`~/.config/sem-ctx/config.json`). `set-default` refuses to overwrite a config file it cannot parse.

### Setting the Global Default

To set a global default target folder, run:

```bash
sem-ctx set-default path/to/your/directory
```

---

## Core Commands

Print the installed package version:

```bash
sem-ctx --version
```

### 1. Semantic Search

Perform semantic vector search using a highly optimized, local embedding model (`BAAI/bge-small-en-v1.5` running via `fastembed`). Long documents are split into chunks, and each document is scored by its best-matching chunk:

```bash
sem-ctx search "authentication workflow"
```

To output raw structured JSON for scripts or automation:

```bash
sem-ctx search "authentication workflow" --json
```

Use `-n` (or `--limit`) to change how many results are returned. The default is 5, and the value must be at least 1:

```bash
sem-ctx search "authentication workflow" -n 10
```

### 2. Template Lookup

Find the best template and target folder for a new item:

```bash
sem-ctx template "work item"
```

For agent workflows, use JSON output. The command does not write files; it returns the template, target folder, nearby markdown files, and ranked candidates so the agent can create the final note with its own filesystem tools.

```bash
sem-ctx template "work item" --json
```

`-n` (or `--limit`) caps the number of ranked candidates returned (default 5).

A file is a template candidate only if its path contains a template marker (`template`, `templates`, `boilerplate`, or `scaffold`) or its filename contains every word of the query. The command exits with status 1 and reports no template when no candidate qualifies, in both text and JSON modes.

### 3. Installing Agent Instructions and Skills

Install both the concise Semantic Context usage block in `AGENTS.md` and the matching `sem-ctx` agent skill (through Vercel's `npx skills` CLI):

```bash
sem-ctx agents install
```

By default, this targets the current working directory (`./AGENTS.md` and project-local agent skill directories). It does **not** use `SEM_CTX_DIR`, `.sem-ctx.json`, `.env`, or the global default directory. To target another project directory, pass it as a positional argument or with `--dir`:

```bash
sem-ctx agents install path/to/project
```

```bash
sem-ctx --dir path/to/project agents install
```

Select one or more agents for the skills CLI with `--agent` (repeatable) and skip interactive prompts with `--yes`:

```bash
sem-ctx agents install --agent claude-code --yes
```

Expected artifacts in the target project:

- `AGENTS.md`: contains the managed block delimited by `<!-- SEM-CTX-PROTOCOL:BEGIN -->` and `<!-- SEM-CTX-PROTOCOL:END -->`. Existing text outside the markers (including other tools' blocks, trailing whitespace, CRLF line endings, and file mode) is preserved.
- Agent skill copy: installed into the project's agent skill directory (for example, `.agents/skills/sem-ctx/SKILL.md` or `.claude/skills/sem-ctx/SKILL.md`) via `--project --copy --no-lockfile --no-gitignore`. Copy mode keeps the skill working if `sem-ctx` moves or is uninstalled, and no machine-specific package path is written to a lockfile or `.gitignore`.

Prerequisite: Node.js >=22.20.0 (which includes `npm` and `npx`) must be on `PATH` (required by the pinned `skills@1.13.0` package). If `npx` is missing or your Node.js version is older, install Node.js >=22.20.0 from <https://nodejs.org/> and re-run `sem-ctx agents install`.

`sem-ctx` pins the skills CLI to `skills@1.13.0` (`SKILLS_CLI_VERSION` in `sem_ctx/agents.py`). To update the pin, verify that the new version still supports `add <dir> --skill <name> --project --copy --no-lockfile --no-gitignore --agent <id> --yes`, update `SKILLS_CLI_VERSION`, update this README and `docs/agent-protocol.md`, and run the test suite plus a packaged smoke test.

`AGENTS.md` is checked before the skill installs and is written only after `sem-ctx` confirms every selected project-local `sem-ctx` skill destination was created or replaced (or at least one copy when no `--agent` is specified). On Windows, `npx.cmd` shims are resolved to `node.exe` and `npx-cli.js` directly rather than running through `cmd.exe`. If the skill installer is declined, cancelled, or skips a selected destination (for example, due to a category directory conflict), even if it exits 0, `sem-ctx` reports any partial install, leaves `AGENTS.md` unchanged, and exits nonzero. If the skill installs but writing `AGENTS.md` then fails, the command reports that the skill is installed and exits nonzero. Re-running `sem-ctx agents install` finishes setup without duplicating the managed block or skill.

#### Instructions-Only Compatibility Command

To write or update only `AGENTS.md` without invoking `npx skills`, use the existing `install-protocol` command:

```bash
sem-ctx install-protocol
```

You can also pass a specific `AGENTS.md` path or a directory containing one:

```bash
sem-ctx install-protocol path/to/project/AGENTS.md
```

The command creates or updates the same marked Semantic Context protocol block, so it is safe to run again when the protocol changes or interchangeably with `sem-ctx agents install`. Both commands refuse to write and exit with an error if `AGENTS.md` is not valid UTF-8 or its BEGIN/END markers are unmatched or duplicated.

### 4. Reindexing Cache

Re-scan the directory and force-rebuild the embedding index from scratch:

```bash
sem-ctx reindex
```

The new index is built in memory and replaces the old cache only after it succeeds. If the rebuild fails, the previous cache is kept. The cache is discarded automatically when the embedding model or cache format changes.

If `search` or `template` cannot save the cache, they still print their results and exit normally, with a warning on stderr. The next run indexes the files again. `reindex` still exits 1 in that case.
