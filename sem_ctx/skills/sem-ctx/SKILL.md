---
name: sem-ctx
description: Search local markdown documents semantically and locate templates and target folders using the sem-ctx CLI. Use when answering questions from a markdown vault, finding existing notes before editing, or creating a new structured note from a template.
---
# Semantic Context (`sem-ctx`)

`sem-ctx` is a read-only discovery CLI for local markdown collections. Use it to find relevant notes, locate templates, and inspect naming conventions before reading or writing files with your normal filesystem tools.

Do not use `sem-ctx` to write files; create or edit markdown with your normal file tools after gathering context.

## Choosing Search vs. Template Lookup

- Use **`sem-ctx search`** when the user asks a question that may already be answered in their documents, wants existing knowledge updated, or refers to a note, project, decision, person, workflow, or work item.
- Use **`sem-ctx template`** when the user asks you to create a new structured item (such as a work item, decision note, meeting note, project note, or runbook) from an existing template.

## Target Directory Selection

Commands that index or search (`search`, `template`, `reindex`) resolve the markdown context directory in this order:

1. Global CLI flag: `sem-ctx --dir <path> <command>`
2. Environment variable: `SEM_CTX_DIR`
3. Local config in the current working directory only (parent directories are not searched): `.sem-ctx.json` first, then `.env` (only `SEM_CTX_DIR` is read; shell environment is not mutated)
4. Global config: `~/.config/sem-ctx/config.json`, set via `sem-ctx set-default <abs-path>`

If no target directory resolves, the command prints an error to stderr and exits `1`.

## Common Workflows

### Search Existing Notes

Prefer `--json` when acting as an automated agent:

```bash
sem-ctx search "authentication workflow" --json
```

Limit results with `-n` / `--limit` (default `5`, must be `>= 1`):

```bash
sem-ctx search "release checklist" -n 10 --json
```

Override the context directory for one call:

```bash
sem-ctx --dir path/to/notes search "onboarding steps" --json
```

Each JSON result has `path`, `score`, and `snippet`. Always read the full file at `path` before making claims or edits; snippets are not a substitute for the full document.

### Find a Template and Target Folder

```bash
sem-ctx template "work item" --json
```

Use `-n` / `--limit` to cap ranked candidates (default `5`):

```bash
sem-ctx template "decision note" -n 3 --json
```

Key fields in the JSON response:

- `template_path`: best matching template file (or `null` when none qualifies)
- `target_dir`: inferred folder where the new item likely belongs
- `target_dir_reason`: why `target_dir` was selected
- `template`: text of the selected template (may be `null` if unreadable)
- `nearby_files`: sibling markdown files showing local conventions
- `naming_notes`: inferred filename style for `target_dir`
- `candidates`: ranked alternate template matches with `reasons`

A file qualifies as a template candidate only if its path contains a template marker (`template`, `templates`, `boilerplate`, or `scaffold`) or its filename contains every word of the query. If candidates are ambiguous, inspect `candidates` and `nearby_files` before choosing.

### Expected Agent Workflow

1. Resolve context with `sem-ctx search` or `sem-ctx template` (using `--json`).
2. Read the returned markdown files in full with your normal file tools.
3. Choose the destination, filename, and content from the user's request, template, and nearby examples.
4. Create or edit the markdown file using normal filesystem tools.
5. Re-run `sem-ctx search` if you need to verify the new or updated note is discoverable.

## Initial Indexing and Reindexing

- The first `search`, `template`, or `reindex` against a directory scans non-hidden `.md` files, splits long files into chunks, loads the local `BAAI/bge-small-en-v1.5` embedding model via `fastembed` (which may download model weights on first use), and stores vectors in the local cache.
- Subsequent `search` and `template` calls update the cache incrementally for added, changed, or removed files.
- If the cache cannot be saved during `search` or `template`, results are still returned with a warning on stderr (exit code unchanged).
- Run `sem-ctx reindex` to force a full rebuild. It replaces the cache only on success and exits `1` if rebuilding or saving fails.

## Error Handling and Exit Codes

- `0`: success (note: `search` with no matches exits `0` and outputs `[]` with `--json`)
- `1`: expected failure (`ConfigError`, unresolved target directory, `OSError`, `ValueError`), or `template` when no candidate qualifies (in both text and JSON modes)
- `2`: invalid CLI usage (for example, `--limit` below `1` or unknown flags)
- `130`: operation cancelled by user (`KeyboardInterrupt`)

Common fixes:

- **Target directory not resolved:** pass `--dir <path>`, set `SEM_CTX_DIR`, add `.sem-ctx.json`/`.env` in the working directory, or run `sem-ctx set-default <abs-path>`.
- **No template candidates found (`exit 1`):** broaden the query or verify the template path includes a template marker or matching filename words; fall back to `sem-ctx search`.
- **Cache write warning on stderr:** check cache directory permissions; `search` and `template` still succeed, but `reindex` exits `1`.
- **`fastembed` missing or model load failure:** reinstall `sem-ctx` with its dependencies and verify network/cache access for the initial model download.
- **Malformed local config warning:** fix syntax in `.sem-ctx.json` or `.env`; `set-default` refuses to overwrite a malformed global config.

## Constraints

- Do not call removed or legacy write commands.
- Do not assume a template path or target folder when `sem-ctx template` can find it.
- Do not rely only on snippets for edits; read the full files you plan to use.
