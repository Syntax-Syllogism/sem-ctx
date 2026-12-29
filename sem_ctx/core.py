import os
import re
import hashlib
import sys
from collections.abc import Callable
from pathlib import Path

from sem_ctx.cache import empty_cache, load_cache, save_cache
from sem_ctx.embeddings import count_tokens, generate_embeddings, semantic_search

# Token budget for one embedded text. bge-small takes 512 tokens including the
# [CLS] and [SEP] markers, so 510 tokens of content fit without truncation.
CHUNK_MAX_TOKENS = 510

# Hard character cap per chunk. It bounds the search cost for a chunk. Prose
# reaches the token budget well before this, so the token budget decides.
CHUNK_MAX_CHARS = 8 * CHUNK_MAX_TOKENS

_HEADING_RE = re.compile(r"^#{1,6}\s", re.MULTILINE)


def compute_file_hash(file_path: Path) -> str:
    """
    Computes the SHA-256 content hash of a file.
    Raises OSError if the file cannot be read.
    """
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(8192):
            sha256.update(chunk)
    return sha256.hexdigest()


def scan_markdown_files(target_dir: Path) -> list[Path]:
    """
    Recursively scans the target directory for markdown files (.md).
    Ignores hidden directories (like .git, .github).
    """
    md_files = []
    resolved_target_dir = target_dir.resolve()

    for root, dirs, files in os.walk(resolved_target_dir):
        # In-place modify dirs to skip hidden folders (like .git)
        dirs[:] = [d for d in dirs if not d.startswith(".")]

        for file in files:
            if file.endswith(".md"):
                md_files.append(Path(root) / file)

    return md_files


def split_into_chunks(
    content: str,
    count_tokens: Callable[[str], int],
    max_tokens: int = CHUNK_MAX_TOKENS,
    prefix: str = "",
) -> list[tuple[int, int]]:
    """
    Splits markdown into (start, end) character spans.
    Splits first at headings, so a section starts a new chunk. Each section is
    then cut into the longest spans whose embedded text fits max_tokens. The
    embedded text is prefix + content[start:end], so the prefix counts against
    the budget. A cut prefers whitespace in the second half of the span.
    Always returns at least one span.
    """
    bounds = sorted({0, len(content), *(m.start() for m in _HEADING_RE.finditer(content))})
    spans = []
    for section_start, section_end in zip(bounds, bounds[1:]):
        start = section_start
        while start < section_end:
            end = _longest_fitting_end(content, start, section_end, prefix, count_tokens, max_tokens)
            if end < section_end:
                # Prefer breaking at whitespace in the second half of the span.
                floor = start + (end - start) // 2
                cut = max(content.rfind("\n", floor, end), content.rfind(" ", floor, end))
                if cut > start:
                    end = cut
            if content[start:end].strip():
                spans.append((start, end))
            start = end
    return spans or [(0, len(content))]


def _longest_fitting_end(
    content: str,
    start: int,
    section_end: int,
    prefix: str,
    count_tokens: Callable[[str], int],
    max_tokens: int,
) -> int:
    """
    Returns the largest end in (start, min(section_end, start + CHUNK_MAX_CHARS)]
    for which prefix + content[start:end] fits max_tokens. Uses binary search,
    which needs about log2(CHUNK_MAX_CHARS) token counts per chunk. A single
    character is always accepted, so the caller makes progress.
    """
    def fits(end: int) -> bool:
        return count_tokens(prefix + content[start:end]) <= max_tokens

    limit = min(section_end, start + CHUNK_MAX_CHARS)
    if fits(limit):
        return limit
    lo, hi = start + 1, limit  # lo is accepted, hi is rejected
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid
    return lo


def incremental_update_index(target_dir: Path, cache_data: dict) -> tuple[dict, bool]:
    """
    Updates the cache data incrementally by scanning the target directory.
    - Removes deleted or unreadable files from cache.
    - Identifies new or modified files.
    - Batches embedding generation for new/modified files for max CPU performance.
    Returns (cache_data, changed).
    """
    resolved_target_dir = target_dir.resolve()
    files = cache_data.setdefault("files", {})

    # Relative paths of files that are present and readable on disk
    current_rel_paths = set()

    files_to_index = []  # List of tuples (relative_path, absolute_path, mtime, size, hash)
    changed = False

    for abs_path in scan_markdown_files(resolved_target_dir):
        rel_path = str(abs_path.relative_to(resolved_target_dir).as_posix())

        # A file that vanished or cannot be read is skipped. It stays out of
        # current_rel_paths, so any stale entry is removed below.
        try:
            stat = abs_path.stat()
            mtime = stat.st_mtime
            size = stat.st_size

            cached_info = files.get(rel_path)

            # Fast path: unchanged mtime + size means we skip file reads/hashing.
            if cached_info and cached_info.get("mtime") == mtime and cached_info.get("size") == size:
                current_rel_paths.add(rel_path)
                continue

            file_hash = compute_file_hash(abs_path)
        except OSError as e:
            print(f"Warning: Skipping unreadable file {rel_path}: {e}", flush=True, file=sys.stderr)
            continue

        current_rel_paths.add(rel_path)

        # Check if the file is new or modified.
        if not cached_info or cached_info.get("hash") != file_hash:
            files_to_index.append((rel_path, abs_path, mtime, size, file_hash))
        elif cached_info.get("mtime") != mtime or cached_info.get("size") != size:
            # Keep metadata fresh even when content hash is unchanged.
            files[rel_path]["mtime"] = mtime
            files[rel_path]["size"] = size
            changed = True

    # 1. Clean up deleted or unreadable files from the cache
    deleted_count = 0
    for rel_path in list(files.keys()):
        if rel_path not in current_rel_paths:
            del files[rel_path]
            deleted_count += 1
            changed = True

    if deleted_count > 0:
        print(f"Removed {deleted_count} deleted file(s) from index.", flush=True, file=sys.stderr)

    # 2. Batch-index new/modified files, one embedding per chunk
    if files_to_index:
        print(f"Indexing {len(files_to_index)} new/modified file(s)...", flush=True, file=sys.stderr)

        texts = []
        pending = []  # (rel_path, mtime, size, file_hash, spans)
        for rel_path, abs_path, mtime, size, file_hash in files_to_index:
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except OSError as e:
                print(f"Warning: Failed to read {rel_path}: {e}", flush=True, file=sys.stderr)
                files.pop(rel_path, None)
                changed = True
                continue

            # Keep the filename in every chunk so path terms still count for each one.
            prefix = f"File: {rel_path}\n\n"
            spans = split_into_chunks(content, count_tokens, prefix=prefix)
            pending.append((rel_path, mtime, size, file_hash, spans))
            texts.extend(prefix + content[start:end] for start, end in spans)

        if texts:
            vectors = generate_embeddings(texts)

            position = 0
            for rel_path, mtime, size, file_hash, spans in pending:
                chunks = []
                for start, end in spans:
                    chunks.append({"start": start, "end": end, "embedding": vectors[position]})
                    position += 1
                files[rel_path] = {
                    "mtime": mtime,
                    "size": size,
                    "hash": file_hash,
                    "chunks": chunks,
                }
            print("Indexing completed successfully.", flush=True, file=sys.stderr)
            changed = True

    return cache_data, changed


def refresh_index(target_dir: Path) -> dict:
    """
    Loads the cache, brings it up to date with the directory, and saves it if it changed.
    A failed cache save warns on stderr and still returns the in-memory index.
    """
    cache_data = load_cache(target_dir)
    cache_data, changed = incremental_update_index(target_dir, cache_data)
    if changed:
        try:
            save_cache(target_dir, cache_data)
        except OSError as e:
            print(
                f"Warning: Could not save the index cache ({e}). Files will be indexed again on the next run.",
                flush=True,
                file=sys.stderr,
            )
    return cache_data


def rebuild_index(target_dir: Path) -> dict:
    """
    Builds a full index from scratch in memory and replaces the cache only after
    indexing succeeds. A failure leaves the previous cache untouched.
    """
    cache_data, _ = incremental_update_index(target_dir, empty_cache(target_dir))
    save_cache(target_dir, cache_data)
    return cache_data


def search_index(cache_data: dict, query: str, top_k: int | None = 5) -> list[dict]:
    """
    Ranks indexed documents against the query. Each hit is scored by its best
    chunk and carries that chunk's character span for snippet extraction.
    top_k=None returns every indexed document.
    """
    files = cache_data.get("files", {})
    doc_embeddings = {
        rel_path: [chunk["embedding"] for chunk in info["chunks"]]
        for rel_path, info in files.items()
        if info.get("chunks")
    }
    hits = []
    for rel_path, score, chunk_idx in semantic_search(query, doc_embeddings, top_k=top_k):
        chunk = files[rel_path]["chunks"][chunk_idx]
        hits.append({
            "rel_path": rel_path,
            "score": score,
            "start": chunk["start"],
            "end": chunk["end"],
        })
    return hits


def search_directory(target_dir: Path, query: str, top_k: int | None = 5) -> list[dict]:
    """
    Refreshes the index and returns the best-matching documents as
    {"path", "score", "snippet"} dicts ready for display or JSON output.
    Returns [] when the directory has no indexed markdown files.
    """
    cache_data = refresh_index(target_dir)
    if not cache_data.get("files"):
        return []

    results = []
    for hit in search_index(cache_data, query, top_k=top_k):
        abs_path = (target_dir / hit["rel_path"]).resolve()
        results.append({
            "path": str(abs_path),
            "score": round(hit["score"], 4),
            "snippet": get_snippet(abs_path, query, start=hit["start"], end=hit["end"]),
        })
    return results


def template_hits(target_dir: Path, query: str) -> list[dict]:
    """
    Refreshes the index and scores every indexed document against the query
    for template lookup (see creation.build_template_context). All files are
    ranked so a template outside the semantic top results can still win on path.
    """
    cache_data = refresh_index(target_dir)
    if not cache_data.get("files"):
        return []
    return search_index(cache_data, f"{query} template", top_k=None)


def get_snippet(file_path: Path, query: str, max_len: int = 160, start: int = None, end: int = None) -> str:
    """
    Extracts a concise, query-relevant snippet from a markdown file.
    If start/end are given, only that character span of the file is considered.
    An unreadable file gives an empty snippet and a warning on stderr.
    """
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError as e:
        print(f"Warning: could not read '{file_path}' for a snippet: {e}", file=sys.stderr)
        return ""

    if start is not None or end is not None:
        content = content[start:end]

    # Standardize whitespace
    content_clean = " ".join(content.split())

    # Try finding query terms to build a relevant window
    query_terms = [term.lower() for term in query.split() if len(term) > 2]
    match_idx = -1

    for term in query_terms:
        idx = content_clean.lower().find(term)
        if idx != -1:
            match_idx = idx
            break

    if match_idx == -1:
        # Return beginning of file if no query terms found
        snippet = content_clean[:max_len]
        if len(content_clean) > max_len:
            snippet += "..."
        return snippet

    # Center window around query match
    start_idx = max(0, match_idx - (max_len // 2))
    end_idx = min(len(content_clean), start_idx + max_len)

    # Adjust window if it got pushed
    if end_idx - start_idx < max_len:
        start_idx = max(0, end_idx - max_len)

    snippet = content_clean[start_idx:end_idx]

    prefix = "..." if start_idx > 0 else ""
    suffix = "..." if end_idx < len(content_clean) else ""

    return prefix + snippet.strip() + suffix
