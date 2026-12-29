import os
import re
import unicodedata
from pathlib import Path

from sem_ctx.core import get_snippet


def _stem(token: str) -> str:
    # Minimal plural handling so "templates" matches "template" and "scaffolds" matches "scaffold".
    return token[:-1] if len(token) > 3 and token.endswith("s") else token


def _tokens(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFC", text).lower()
    return {_stem(token) for token in re.split(r"[\W_]+", normalized) if token}


TEMPLATE_MARKERS = frozenset(_stem(word) for word in ("template", "templates", "boilerplate", "scaffold"))
ARCHIVE_MARKERS = frozenset(_stem(word) for word in ("archive", "archived", "done", "completed", "old"))

TEMPLATE_PATH_REASON = "path looks like a template"
TEMPLATE_FOLDER_REASON = "file is inside a template folder"


def _rerank_score(query: str, rel_path: str, semantic_score: float) -> tuple[float, list[str]]:
    path_obj = Path(rel_path)
    path_tokens = _tokens(rel_path)
    name_tokens = _tokens(path_obj.name)
    parent_tokens = _tokens(path_obj.parent.name)
    query_tokens = _tokens(query)
    reasons = []
    score = semantic_score

    if path_tokens & TEMPLATE_MARKERS:
        score += 0.35
        reasons.append(TEMPLATE_PATH_REASON)

    if parent_tokens & TEMPLATE_MARKERS:
        score += 0.15
        reasons.append(TEMPLATE_FOLDER_REASON)

    matched_tokens = query_tokens & path_tokens
    if matched_tokens:
        token_bonus = min(0.2, 0.05 * len(matched_tokens))
        score += token_bonus
        reasons.append("path matches requested kind")

    if query_tokens & name_tokens:
        score += 0.05
        reasons.append("filename matches requested kind")

    if path_tokens & ARCHIVE_MARKERS:
        score -= 0.25
        reasons.append("path looks archived or completed")

    if not reasons:
        reasons.append("semantic match")

    return score, reasons


def _is_template_candidate(query: str, rel_path: str, reasons: list[str]) -> bool:
    """
    A file counts as a template only if its path carries a template marker,
    or its filename contains every word of the requested kind (for example
    'decision-note.md' for 'decision note').
    """
    if TEMPLATE_PATH_REASON in reasons or TEMPLATE_FOLDER_REASON in reasons:
        return True
    query_tokens = _tokens(query)
    return bool(query_tokens) and query_tokens <= _tokens(Path(rel_path).name)


def infer_target_dir(target_dir: Path, template_rel_path: str) -> tuple[Path, str]:
    root = target_dir.resolve()
    # Do not resolve the template file itself so a symlink cannot escape root.
    parent = (root / template_rel_path).parent
    if ".." in parent.parts:
        parent = Path(os.path.normpath(parent))
    try:
        parent.relative_to(root)
    except ValueError:
        return root, "using the template file's folder"

    if parent != root and _tokens(parent.name) & TEMPLATE_MARKERS:
        candidate = parent.parent
        reason = "template is inside a template folder, so using its parent folder"
    else:
        candidate = parent
        reason = "using the template file's folder"

    resolved_candidate = candidate.resolve()
    try:
        resolved_candidate.relative_to(root)
    except ValueError:
        return root, "using the template file's folder"

    return resolved_candidate, reason


def list_sibling_markdown_files(target_dir: Path, template_path: Path, limit: int = 8) -> list[dict]:
    if not target_dir.exists() or not target_dir.is_dir():
        return []

    siblings = []
    try:
        children = list(target_dir.iterdir())
    except OSError:
        # An unlistable folder only loses the naming hints. The template still counts.
        return []
    for child in children:
        if child.name.startswith(".") or child.suffix.lower() != ".md":
            continue
        if child.resolve() == template_path.resolve():
            continue
        try:
            stat = child.stat()
        except OSError:
            continue
        siblings.append((stat.st_mtime, child))

    siblings.sort(key=lambda item: item[0], reverse=True)
    return [
        {
            "path": str(path.resolve()),
            "name": path.name,
        }
        for _, path in siblings[:limit]
    ]


def infer_naming_notes(nearby_files: list[dict]) -> str:
    names = [item["name"] for item in nearby_files]
    if not names:
        return "No nearby markdown files found to infer naming conventions."

    stems = [Path(name).stem for name in names]
    date_prefixed = sum(1 for stem in stems if re.match(r"^\d{4}-\d{2}-\d{2}-", stem))
    kebab_case = sum(1 for stem in stems if re.match(r"^[a-z0-9]+(-[a-z0-9]+)*$", stem))
    snake_case = sum(1 for stem in stems if re.match(r"^[a-z0-9]+(_[a-z0-9]+)*$", stem))
    spaced = sum(1 for stem in stems if " " in stem)

    majority = max(1, len(stems) // 2 + 1)
    if date_prefixed >= majority:
        return "Nearby files mostly use date-prefixed kebab-case markdown filenames."
    if kebab_case >= majority:
        return "Nearby files mostly use lowercase kebab-case markdown filenames."
    if snake_case >= majority:
        return "Nearby files mostly use lowercase snake_case markdown filenames."
    if spaced >= majority:
        return "Nearby files mostly use spaces in markdown filenames."
    return "Nearby files use mixed naming conventions."


def build_template_context(
    target_dir: Path,
    query: str,
    hits: list[dict],
    limit: int = 5,
    sibling_limit: int = 8,
) -> dict:
    """
    Builds the template lookup result from search hits (see core.search_index).
    Every hit is reranked, only qualifying templates are kept, and snippets are
    read only for the candidates that survive the limit.
    """
    reranked = []
    for hit in hits:
        rel_path = hit["rel_path"]
        abs_path = (target_dir / rel_path).resolve()
        if not abs_path.exists():
            continue

        reranked_score, reasons = _rerank_score(query, rel_path, hit["score"])
        if not _is_template_candidate(query, rel_path, reasons):
            continue
        reranked.append((reranked_score, rel_path, abs_path, hit, reasons))

    reranked.sort(key=lambda item: item[0], reverse=True)
    candidates = []
    for reranked_score, rel_path, abs_path, hit, reasons in reranked[:limit]:
        candidates.append({
            "path": str(abs_path),
            "relative_path": rel_path,
            "semantic_score": round(hit["score"], 4),
            "score": round(reranked_score, 4),
            "snippet": get_snippet(abs_path, query, start=hit["start"], end=hit["end"]),
            "reasons": reasons,
        })

    context = {
        "target_dir": str(target_dir.resolve()),
        "query": query,
        "template_path": None,
        "template_relative_path": None,
        "target_dir_reason": None,
        "template": None,
        "nearby_files": [],
        "naming_notes": "No nearby markdown files found to infer naming conventions.",
        "candidates": candidates,
    }

    if not candidates:
        return context

    best = candidates[0]
    template_path = Path(best["path"])
    target_folder, target_folder_reason = infer_target_dir(target_dir, best["relative_path"])

    try:
        template = template_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        template = None

    context.update({
        "template_path": str(template_path),
        "template_relative_path": best["relative_path"],
        "target_dir": str(target_folder),
        "target_dir_reason": target_folder_reason,
        "template": template,
    })
    context["nearby_files"] = list_sibling_markdown_files(target_folder, template_path, sibling_limit)
    context["naming_notes"] = infer_naming_notes(context["nearby_files"])

    return context
