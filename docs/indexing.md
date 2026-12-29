# Indexing, Cache, and Search

How `search` and `reindex` build and use the index. Public usage is in
[README.md](../README.md). Code: `sem_ctx/core.py` (scan, chunk, update, search
orchestration), `sem_ctx/cache.py` (persistence), and `sem_ctx/embeddings.py`
(model and scoring).

## Model

- `embeddings.MODEL_NAME` is `BAAI/bge-small-en-v1.5`, loaded through fastembed
  (`TextEmbedding`) on first use. The first run downloads the model (about 130 MB).
- Every embedding in the cache and every query vector come from this one model.
  Changing `MODEL_NAME` invalidates all caches (see below).
- `pyproject.toml` bounds `fastembed>=0.9.1,<0.11`. Token counting reads
  `.model.tokenizer` (`embeddings.get_tokenizer`), which is not public fastembed
  API. The real-tokenizer test (see Tests) is the check for a fastembed upgrade.

## Scanning

`scan_markdown_files` walks the resolved target directory with `os.walk`:

- Directories whose names start with `.` are skipped, so `.git` and `.github`
  are never indexed.
- Files are included when their name ends with `.md` (case-sensitive). Hidden
  files such as `.draft.md` are included.
- Symlinked directories are not followed.
- Document keys in the cache are POSIX paths relative to the target directory.

## Change Detection

`incremental_update_index` compares each scanned file with the cache entry:

1. Stat the file. If `mtime` and `size` match the cache entry, the file is
   unchanged. Its content is not read.
2. Otherwise hash it (SHA-256). A new file, or a file whose hash changed, is
   re-embedded. A file whose hash is unchanged only has its `mtime` and `size`
   refreshed.
3. A file that is missing from disk, cannot be stat'ed or hashed, or cannot be
   read is dropped from the cache. An `OSError` prints a warning to stderr and
   the scan continues (for example, a broken symlink).

Known limitation: a file whose content changes while its `mtime` and `size` stay
the same is not re-indexed until something else changes it. `reindex` forces a
full rebuild.

## Chunking

`split_into_chunks(content, count_tokens, max_tokens=CHUNK_MAX_TOKENS, prefix="")`
with `CHUNK_MAX_TOKENS = 510` and `CHUNK_MAX_CHARS = 4080`:

- Section starts are the offset `0`, the end, and each line that starts with
  `#` to `######` followed by whitespace (`^#{1,6}\s`, multiline).
- Each section is cut into the longest spans whose embedded text fits the token
  budget. The budget is 510 tokens, because bge-small takes 512 tokens including
  its `[CLS]` and `[SEP]` markers. The search is a binary search over the span end,
  capped at `CHUNK_MAX_CHARS` characters.
- Token counts come from the model's own tokenizer (`embeddings.count_tokens`,
  which excludes the special tokens). The counted text is exactly what is embedded,
  so the `File:` header counts against the budget.
- Known limitation: if the `File:` header alone exceeds the budget (a relative
  path of hundreds of tokens), no span fits. The search then returns the
  smallest span, one character, so the file gets one chunk per character. Each
  chunk is over budget, so the model truncates it. This is not handled. Paths
  this long are not expected in practice.
- A cut prefers the last newline or space in the second half of the span. If there
  is none, the span ends at the token limit.
- Whitespace-only spans are dropped. A file with no non-blank text still gets one
  span, so every indexed file has at least one chunk.
- Tokens per character vary by script. Measured with the real tokenizer, a
  1000-character chunk is about 220 tokens of English prose, about 1000 tokens of
  code or CJK, and about 1900 tokens of Hangul. The old character cap therefore
  overflowed the model's window for dense text.

Each text sent to the model is `File: <relative path>\n\n<chunk>`, so path terms
count for every chunk. Snippets are taken from the raw file content at the chunk's
offsets, without that header.

## Cache

- Location: `%LOCALAPPDATA%\sem-ctx\Cache\<sha256 of the resolved target path>.json`
  when `LOCALAPPDATA` is set (always on Windows). Otherwise it is
  `~/.cache/sem-ctx/<same hash>.json`.
- Layout (written as compact JSON; indented here for readability):

  ```json
  {
    "schema_version": 3,
    "model": "BAAI/bge-small-en-v1.5",
    "target_dir": "/abs/path",
    "last_updated": null,
    "files": {
      "notes/a.md": {
        "mtime": 1.0, "size": 120, "hash": "<sha256>",
        "chunks": [{"start": 0, "end": 480, "embedding": [0.1, "..."]}]
      }
    }
  }
  ```

  `last_updated` is written as `null` and never read.
- `CACHE_SCHEMA_VERSION` (in `cache.py`) must be bumped whenever the entry layout
  changes. Currently `3`: per-chunk layout, with chunks bounded by model tokens.
  Schema `2` caches were built with character-bounded chunks, so they are rebuilt.
- On load, a cache with a different `schema_version` or `model` is ignored and
  an empty cache is used, so the next save that changes the index replaces it. A missing, unreadable,
  or corrupt cache file (including an `OSError` when checking whether it exists)
  is also treated as empty.
- Search and template lookup save the cache only when the refresh changed
  something. If saving raises `OSError`, they print a warning to stderr and still
  return the in-memory results. `reindex` saves after every successful rebuild
  and fails on `OSError`. Writes go through
  `atomic_write_bytes` with `default_mode=0o600, preserve_mode=False`, so every
  save sets mode `0600` (tightening existing caches too), and a missing `sem-ctx`
  cache directory is created with mode `0700` (a missing `~/.cache` above it uses
  the umask default).

## Reindex

`reindex` calls `rebuild_index`, which indexes into an empty in-memory cache and
saves only if indexing succeeds. If the model fails to load or the scan raises,
the previous cache stays in place. `cache.clear_cache` still exists, but the
reindex path does not call it.

## Search

`search_index` and `semantic_search`:

- The query is embedded with the same model and compared with every chunk vector
  by cosine similarity.
- Each document is scored by its best chunk. Results are sorted by score,
  descending.
- `top_k` defaults to 5 in the library and to `-n/--limit` (default 5) on the CLI.
  `top_k=None` returns every indexed document (used by template lookup).
- There is no score threshold. Results are returned up to the limit even when they
  are weakly related.
- A zero-norm query vector returns no results.

`search_directory` then adds, for each hit:

- `path`: the absolute resolved file path.
- `score`: the cosine score rounded to 4 decimals.
- `snippet`: from `get_snippet`. The chunk text is whitespace-collapsed. A window
  of 160 characters is centered on the first query word longer than two characters
  that appears in the chunk, with `...` marking truncation. If no such word
  appears, the chunk's first 160 characters are used.

## Tests

- Chunking: `test_split_into_chunks_*`. Retrieval of text near the end of a long
  file: `test_relevant_text_near_end_of_long_file_is_found`.
- Real tokenizer: `test_chunks_fit_model_window_with_real_tokenizer` loads the
  model, so it runs only with `SEM_CTX_REAL_MODEL_TESTS=1`. Everything else stubs
  the counter (`word_count`) and never loads the model.
- Cache invalidation: `test_cache_from_other_model_or_schema_is_discarded`.
- Failure handling: `test_reindex_failure_keeps_previous_cache`,
  `test_broken_symlink_is_skipped_during_indexing`,
  `test_unreadable_file_drops_stale_cache_entry`,
  `test_search_and_template_warn_when_cache_save_fails` (failed save: `search` and
  `template` succeed with a warning, `reindex` exits 1), and
  `test_load_cache_returns_empty_when_exists_raises_permission_error`.
- Stub embeddings (`keyword_embeddings`) replace the real model in all of these.
