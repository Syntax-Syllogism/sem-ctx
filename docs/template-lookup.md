# Template Lookup

How `sem-ctx template <query>` picks a template, a target folder, and nearby
examples. Public usage is in [README.md](../README.md), the agent-facing summary
is in [agent-protocol.md](agent-protocol.md), and the JSON keys are listed under
Output Contract below. Code:
`sem_ctx/creation.py` (ranking and context) and `sem_ctx/core.py`
(`template_hits`, which supplies the scored candidates).

The command never writes files. It returns context, and the agent creates the file.

## Pipeline

1. `core.template_hits` refreshes the index, then scores **every** indexed file
   against `"<query> template"` (`top_k=None`). A template outside the semantic
   top results can still win on its path.
2. `creation.build_template_context` reranks each hit, keeps only qualifying
   candidates, sorts them, keeps `limit` (CLI `-n`, default 5), and reads snippets
   for those only.
3. The best candidate sets `template_path`, `target_dir`, `nearby_files`, and
   `naming_notes`. If nothing qualifies, `template_path` is `null`.

## Tokens

`_tokens(text)` normalizes text to NFC, lowercases it, splits on Unicode
non-word characters and underscores (`r"[\W_]+"`), and drops a trailing `s` from
tokens longer than three characters. So `templates`, `template`, and
`scaffolds` compare equal to `template` and `scaffold`, and non-ASCII names such
as `café` stay a single token.

Markers (after stemming):

- Template markers: `template`, `boilerplate`, `scaffold`.
- Archive markers: `archive`, `archived`, `done`, `completed`, `old`.

## Qualification

A file is a candidate only if one of these holds:

- Its path has a template marker in any folder or in the filename (reason
  `path looks like a template`), or
- its **parent** folder has a template marker (reason `file is inside a template
  folder`), or
- its filename contains every query token (for example `decision-note.md` for
  `decision note`).

Everything else is excluded, so a result with no candidates means "no template
found". A candidate that qualifies by marker alone may be unrelated to the query;
the score decides between candidates.

## Score

Starting from the semantic score of the file's best chunk:

| Condition | Change | Reason text |
| --- | --- | --- |
| Template marker anywhere in the path | +0.35 | path looks like a template |
| Template marker in the parent folder name | +0.15 | file is inside a template folder |
| Query tokens also in the path, `min(0.2, 0.05 × matches)` | up to +0.20 | path matches requested kind |
| Query tokens also in the filename | +0.05 | filename matches requested kind |
| Archive marker in the path | −0.25 | path looks archived or completed |

If no reason applies, the reason list is `semantic match`. Ties keep the
semantic order.

## Target Folder

`infer_target_dir` computes the candidate folder from the unresolved relative
path under the resolved target root (so a symlinked template file cannot move
the target outside the root), applies the marker rule below, checks that the
resolved destination stays inside that root, and returns that resolved path
(otherwise returning the root with reason `using the template file's folder`):

- If the template's **parent** folder is strictly inside the target root and its
  name has a template marker, the target is the parent's parent (reason:
  `template is inside a template folder, so using its parent folder`).
- Otherwise the target is the template's own folder, which is the target root
  for a root-level template (reason: `using the template file's folder`).

## Nearby Files and Naming Notes

- `nearby_files`: up to 8 direct children of the target folder (not recursive)
  whose suffix is `.md` (case-insensitive), skipping hidden names and the template
  itself. Sorted by modification time, newest first. Each entry has `path` and `name`.
- `naming_notes` is inferred from the nearby filename stems, checked in this order
  with a majority threshold of `len // 2 + 1`:
  1. date-prefixed (`YYYY-MM-DD-`): "mostly use date-prefixed kebab-case";
  2. lowercase kebab-case;
  3. lowercase snake_case;
  4. spaces in names.
  Otherwise, or when there are no nearby files, the note says so.

## Output Contract

JSON (`--json`) keys: `target_dir`, `query`, `template_path`,
`template_relative_path`, `target_dir_reason`, `template`, `nearby_files`,
`naming_notes`, `candidates`. Each candidate has `path`, `relative_path`,
`semantic_score`, `score`, `snippet`, `reasons`.

- No qualifying candidate: `template_path` and `template_relative_path` are
  `null`, `target_dir` is the search root, and the command exits 1. Text mode
  behaves the same way.
- If the best template file cannot be read, `template_path` is still set but
  `template` is `null`.

## Tests

`tests/test_sem_ctx.py`: `test_template_ranking_uses_whole_path_tokens`,
`test_ordinary_notes_are_not_returned_as_templates`,
`test_template_outside_semantic_top_results_can_win`,
`test_cli_template_text_and_json_share_exit_status`,
`test_infer_target_dir_uses_parent_of_templates_folder`, and
`test_build_template_context_*`.
