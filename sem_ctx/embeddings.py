import sys
import numpy as np

# Pinned so that cached vectors and query vectors always come from the same model.
# Changing this value invalidates existing caches (see cache.CACHE_SCHEMA_VERSION / model check).
MODEL_NAME = "BAAI/bge-small-en-v1.5"

# We lazy-import fastembed inside the functions to ensure that CLI commands
# like "set-default" that do not need embeddings load instantly.
_MODEL_INSTANCE = None


def get_model():
    """
    Lazy-loads and returns the singleton FastEmbed TextEmbedding model.
    Downloads the model (~130MB) on the first execution.
    """
    global _MODEL_INSTANCE
    if _MODEL_INSTANCE is None:
        try:
            from fastembed import TextEmbedding
        except ImportError:
            print("Error: 'fastembed' is not installed. Please install dependencies.", file=sys.stderr)
            sys.exit(1)

        # Notify the user since the first loading/downloading might take a few seconds
        print(f"Loading local semantic model ({MODEL_NAME})...", end="", flush=True, file=sys.stderr)
        _MODEL_INSTANCE = TextEmbedding(model_name=MODEL_NAME)
        print(" Done.", flush=True, file=sys.stderr)
    return _MODEL_INSTANCE


def get_tokenizer():
    """
    Returns the tokenizer of the embedding model. fastembed loads it together
    with the model, so chunk sizes are measured the way the model measures them.
    """
    tokenizer = getattr(get_model().model, "tokenizer", None)
    if tokenizer is None:
        raise RuntimeError("The embedding model did not expose a tokenizer.")
    return tokenizer


def count_tokens(text: str) -> int:
    """
    Counts the tokens the model would use for text, excluding the [CLS] and
    [SEP] markers. fastembed truncates input at 512 tokens, so counts saturate
    there. Every count above the chunk budget is still reported as too long.
    """
    return len(get_tokenizer().encode(text, add_special_tokens=False).ids)


def generate_embeddings(texts: list[str]) -> list[list[float]]:
    """
    Generates semantic vector embeddings for a list of string contents.
    Returns a list of list of floats (ready for JSON serialization).
    """
    if not texts:
        return []

    model = get_model()
    # model.embed returns a generator of numpy arrays
    embeddings_gen = model.embed(texts)
    return [arr.tolist() for arr in embeddings_gen]


def semantic_search(
    query: str,
    doc_embeddings: dict[str, list[list[float]]],
    top_k: int | None = 5,
) -> list[tuple[str, float, int]]:
    """
    Scores a query against every chunk vector of every document.
    doc_embeddings maps document path -> list of chunk vectors.

    Each document is scored by its best-matching chunk. Returns
    (document path, score, chunk index) tuples sorted by score, descending.
    top_k=None returns every scored document.
    """
    if not doc_embeddings or (top_k is not None and top_k < 1):
        return []

    query_vector = generate_embeddings([query])[0]
    query_arr = np.array(query_vector, dtype=np.float32)
    query_norm = np.linalg.norm(query_arr)
    if query_norm == 0.0:
        return []

    doc_paths = list(doc_embeddings.keys())
    owners = []  # (document index, chunk index) for each row of the matrix
    rows = []
    for doc_idx, path in enumerate(doc_paths):
        for chunk_idx, vector in enumerate(doc_embeddings[path]):
            owners.append((doc_idx, chunk_idx))
            rows.append(vector)
    if not rows:
        return []

    chunk_matrix = np.array(rows, dtype=np.float32)
    chunk_norms = np.linalg.norm(chunk_matrix, axis=1)

    # Avoid division by zero for malformed/empty vectors.
    safe_norms = np.where(chunk_norms == 0.0, 1.0, chunk_norms)
    scores = (chunk_matrix @ query_arr) / (safe_norms * query_norm)
    scores = np.where(chunk_norms == 0.0, 0.0, scores).astype(float).tolist()

    best: dict[int, tuple[float, int]] = {}
    for (doc_idx, chunk_idx), score in zip(owners, scores):
        if doc_idx not in best or score > best[doc_idx][0]:
            best[doc_idx] = (score, chunk_idx)

    results = [(doc_paths[doc_idx], score, chunk_idx) for doc_idx, (score, chunk_idx) in best.items()]
    results.sort(key=lambda item: item[1], reverse=True)
    return results if top_k is None else results[:top_k]
