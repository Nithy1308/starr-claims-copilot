"""Encrypted document and page storage on local disk (or mounted encrypted volume)."""
from __future__ import annotations

import logging
from pathlib import Path

from .config import get_settings
from .security import read_encrypted, sha256_bytes, write_encrypted

log = logging.getLogger(__name__)


def _safe_name(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)
    return keep[:180] or "document"


def save_document(claim_id: str, filename: str, content: bytes) -> tuple[str, str]:
    """Persist encrypted document. Returns (relative_path, sha256)."""
    settings = get_settings()
    digest = sha256_bytes(content)
    safe_claim = _safe_name(claim_id)
    safe_file = _safe_name(filename)
    path = settings.documents_dir / safe_claim / f"{digest[:16]}_{safe_file}.enc"
    if not path.exists():
        write_encrypted(path, content)
    return str(path), digest


def read_document(path: str) -> bytes:
    return read_encrypted(Path(path))


def save_page_image(claim_id: str, doc_id: int, page_number: int, png_bytes: bytes) -> str:
    settings = get_settings()
    safe_claim = _safe_name(claim_id)
    path = settings.pages_dir / safe_claim / f"doc{doc_id}_p{page_number}.png.enc"
    if not path.exists():
        write_encrypted(path, png_bytes)
    return str(path)


def read_page_image(path: str) -> bytes:
    return read_encrypted(Path(path))
