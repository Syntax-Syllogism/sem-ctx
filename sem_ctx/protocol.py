from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Optional

from sem_ctx.atomic import atomic_write_bytes


BEGIN_MARKER = "<!-- SEM-CTX-PROTOCOL:BEGIN -->"
END_MARKER = "<!-- SEM-CTX-PROTOCOL:END -->"

# Canonical agent protocol, packaged with sem_ctx so installed and editable copies match.
PROTOCOL_RESOURCE = "protocol.md"


@dataclass(frozen=True)
class PreparedProtocolUpdate:
    path: Path
    original_bytes: Optional[bytes]
    updated_bytes: bytes
    created: bool


def load_protocol_text() -> str:
    return (resources.files("sem_ctx") / PROTOCOL_RESOURCE).read_text(encoding="utf-8").strip()


def resolve_agents_path(path: Optional[str] = None) -> Path:
    if path:
        target = Path(path).expanduser()
        if target.exists() and target.is_dir():
            target = target / "AGENTS.md"
    else:
        target = Path.cwd() / "AGENTS.md"

    return target.resolve()


def render_agents_block(protocol_text: str) -> str:
    return f"{BEGIN_MARKER}\n{protocol_text.strip()}\n{END_MARKER}"


def prepare_protocol_update(
    agents_path: Path,
    protocol_text: Optional[str] = None,
) -> PreparedProtocolUpdate:
    """
    Reads AGENTS.md, validates UTF-8 and managed markers, and computes the
    replacement bytes without mutating disk.
    """
    protocol = protocol_text if protocol_text is not None else load_protocol_text()

    exists = agents_path.exists()
    if exists:
        original_bytes = agents_path.read_bytes()
        try:
            existing = original_bytes.decode("utf-8")
        except UnicodeDecodeError as e:
            raise ValueError(f"'{agents_path}' is not valid UTF-8; refusing to rewrite it ({e}).") from e
    else:
        original_bytes = None
        existing = ""

    newline = "\r\n" if "\r\n" in existing else "\n"
    block = render_agents_block(protocol).replace("\n", newline)

    begin_count = existing.count(BEGIN_MARKER)
    end_count = existing.count(END_MARKER)
    if begin_count != end_count or begin_count > 1:
        raise ValueError(
            f"'{agents_path}' has {begin_count} '{BEGIN_MARKER}' and {end_count} '{END_MARKER}' markers; "
            "expected none or exactly one matching pair. Fix or remove the markers and try again."
        )

    if begin_count == 1:
        start = existing.index(BEGIN_MARKER)
        end = existing.index(END_MARKER)
        if end < start:
            raise ValueError(f"In '{agents_path}' the END marker appears before the BEGIN marker.")
        end += len(END_MARKER)
        updated = existing[:start] + block + existing[end:]
        created = False
    elif existing:
        # Keep the existing text exactly as written. Only add the blank line
        # that separates it from the block.
        separator = newline if existing.endswith("\n") else newline * 2
        updated = existing + separator + block + newline
        created = False
    else:
        updated = block + newline
        created = not exists

    return PreparedProtocolUpdate(
        path=agents_path,
        original_bytes=original_bytes,
        updated_bytes=updated.encode("utf-8"),
        created=created,
    )


def commit_protocol_update(
    prepared: PreparedProtocolUpdate,
    protocol_text: Optional[str] = None,
) -> bool:
    """
    Writes a prepared protocol update atomically. If AGENTS.md changed since it
    was prepared, re-reads, re-validates, and merges against the new content so
    concurrent edits are preserved. Returns whether the file was newly created.
    """
    current_bytes = prepared.path.read_bytes() if prepared.path.exists() else None
    if current_bytes != prepared.original_bytes:
        prepared = prepare_protocol_update(prepared.path, protocol_text=protocol_text)

    atomic_write_bytes(prepared.path, prepared.updated_bytes)
    return prepared.created


def install_protocol(path: Optional[str] = None, protocol_text: Optional[str] = None) -> tuple[Path, bool]:
    """
    Inserts or replaces the managed protocol block in AGENTS.md.
    Raises ValueError without writing anything if the file cannot be safely
    updated: invalid UTF-8, or unmatched, duplicate or reversed markers.
    Text outside the markers, including line endings, is preserved.
    """
    agents_path = resolve_agents_path(path)
    prepared = prepare_protocol_update(agents_path, protocol_text=protocol_text)
    atomic_write_bytes(agents_path, prepared.updated_bytes)
    return agents_path, prepared.created
