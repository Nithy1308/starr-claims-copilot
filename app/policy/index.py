"""Policy wording corpus ingestion and lightweight BM25 clause retrieval."""
from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from ..config import get_settings
from ..schemas import PolicyCitation

log = logging.getLogger(__name__)

STOPWORDS = {
    "the", "a", "an", "of", "to", "and", "or", "in", "on", "for", "is", "are", "shall", "be",
    "by", "with", "as", "any", "this", "that", "under", "from", "at", "it", "not", "no", "all",
    "such", "which", "who", "will", "may", "if", "than", "then", "there", "their", "his", "her",
}

CLAUSE_START_RE = re.compile(r"^\s*(\d+\.\d+)\s+(.*)$")
SECTION_RE = re.compile(r"^\s*(\d+)\.\s+[A-Z][A-Z\s,/&-]{3,}$")


@dataclass
class PolicyChunk:
    policy_code: str
    policy_name: str
    document: str
    page: int
    clause: str
    text: str
    tokens: list[str] = field(default_factory=list)


def tokenize(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOPWORDS and len(t) > 1]


def _parse_clauses_from_page(text: str, policy_code: str, policy_name: str, document: str, page: int) -> list[PolicyChunk]:
    chunks: list[PolicyChunk] = []
    current_clause: str | None = None
    current_lines: list[str] = []
    preamble: list[str] = []

    def flush():
        nonlocal current_clause, current_lines
        if current_clause and current_lines:
            body = " ".join(line.strip() for line in current_lines if line.strip())
            chunks.append(
                PolicyChunk(
                    policy_code=policy_code,
                    policy_name=policy_name,
                    document=document,
                    page=page,
                    clause=current_clause,
                    text=f"{current_clause} {body}".strip(),
                    tokens=tokenize(body),
                )
            )
        current_clause = None
        current_lines = []

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        m = CLAUSE_START_RE.match(line)
        if m:
            flush()
            current_clause = m.group(1)
            current_lines = [m.group(2)]
            continue
        if SECTION_RE.match(line):
            flush()
            preamble.append(line)
            continue
        if current_clause:
            current_lines.append(line)
        else:
            preamble.append(line)
    flush()

    if not chunks and preamble:
        body = " ".join(preamble)
        chunks.append(
            PolicyChunk(
                policy_code=policy_code,
                policy_name=policy_name,
                document=document,
                page=page,
                clause=f"p.{page}",
                text=body,
                tokens=tokenize(body),
            )
        )
    return chunks


def _read_policy_document(path: Path) -> list[tuple[int, str]]:
    """Return list of (page_number, text)."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages: list[tuple[int, str]] = []
        for i, page in enumerate(reader.pages, start=1):
            try:
                pages.append((i, page.extract_text() or ""))
            except Exception as exc:  # pragma: no cover
                log.warning("Could not read policy page %s of %s: %s", i, path.name, exc)
        return pages
    text = path.read_text(encoding="utf-8", errors="replace")
    raw_pages = text.split("\f")
    return [(i, p) for i, p in enumerate(raw_pages, start=1) if p.strip()]


def _policy_identity(path: Path, first_page_text: str) -> tuple[str, str]:
    stem = path.stem.lower()
    code = stem.split("_")[0] if "_" in stem else stem
    first_line = next((ln.strip() for ln in first_page_text.splitlines() if ln.strip()), path.stem)
    name = re.sub(r"\bpolicy wording\b.*$", "", first_line, flags=re.I).strip() or path.stem
    name = name.title() if name.isupper() else name
    return code, name


class PolicyIndex:
    def __init__(self, policy_dir: Path, rules_dir: Path | None = None):
        self.policy_dir = Path(policy_dir)
        self.rules_dir = Path(rules_dir) if rules_dir else None
        self.chunks: list[PolicyChunk] = []
        self.documents: list[str] = []
        self._df: Counter[str] = Counter()
        self._avgdl: float = 1.0
        self.reload()

    def reload(self) -> None:
        self.chunks = []
        self.documents = []
        files = sorted(
            p for p in self.policy_dir.glob("*")
            if p.is_file() and p.suffix.lower() in (".txt", ".pdf") and "wording" in p.name.lower()
        )
        for path in files:
            try:
                pages = _read_policy_document(path)
            except Exception as exc:
                log.warning("Failed to load policy document %s: %s", path.name, exc)
                continue
            if not pages:
                continue
            code, name = _policy_identity(path, pages[0][1])
            self.documents.append(path.name)
            for page_no, page_text in pages:
                self.chunks.extend(_parse_clauses_from_page(page_text, code, name, path.name, page_no))
        self._df = Counter()
        for chunk in self.chunks:
            for token in set(chunk.tokens):
                self._df[token] += 1
        self._avgdl = (sum(len(c.tokens) for c in self.chunks) / len(self.chunks)) if self.chunks else 1.0
        log.info("Policy index loaded: %d chunks from %d documents", len(self.chunks), len(self.documents))

    def get_clause(self, policy_code: str, clause: str) -> PolicyChunk | None:
        code = policy_code.lower()
        for chunk in self.chunks:
            if chunk.policy_code.lower() == code and chunk.clause == clause:
                return chunk
        return None

    def citation(self, policy_code: str, clause: str, fallback_name: str | None = None) -> PolicyCitation | None:
        chunk = self.get_clause(policy_code, clause)
        if chunk:
            return PolicyCitation(
                policy_code=chunk.policy_code,
                policy_name=chunk.policy_name,
                clause=chunk.clause,
                page=chunk.page,
                quote=chunk.text[:1200],
                document=chunk.document,
            )
        # fall back to any clause number if policy file naming differs
        for c in self.chunks:
            if c.clause == clause and (policy_code.lower() in c.document.lower()):
                return PolicyCitation(
                    policy_code=policy_code,
                    policy_name=fallback_name or c.policy_name,
                    clause=c.clause,
                    page=c.page,
                    quote=c.text[:1200],
                    document=c.document,
                )
        return None

    def search(self, query: str, policy_code: str | None = None, k: int = 6) -> list[tuple[float, PolicyChunk]]:
        q_tokens = tokenize(query)
        if not q_tokens or not self.chunks:
            return []
        candidates = [c for c in self.chunks if not policy_code or c.policy_code.lower() == policy_code.lower()]
        if not candidates:
            candidates = self.chunks
        n = len(candidates)
        k1, b = 1.5, 0.75
        scored: list[tuple[float, PolicyChunk]] = []
        for chunk in candidates:
            tf = Counter(chunk.tokens)
            dl = max(len(chunk.tokens), 1)
            score = 0.0
            for token in set(q_tokens):
                f = tf.get(token, 0)
                if not f:
                    continue
                df = self._df.get(token, 0) or 1
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                score += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / self._avgdl))
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda x: (-x[0], x[1].clause))
        return scored[:k]

    def context_for(self, policy_code: str, clause: str | None, query: str, k: int = 5) -> list[PolicyCitation]:
        citations: list[PolicyCitation] = []
        seen: set[str] = set()
        if clause:
            cit = self.citation(policy_code, clause)
            if cit:
                citations.append(cit)
                seen.add(cit.clause)
        for _, chunk in self.search(query, policy_code=policy_code, k=k):
            if chunk.clause in seen:
                continue
            citations.append(
                PolicyCitation(
                    policy_code=chunk.policy_code,
                    policy_name=chunk.policy_name,
                    clause=chunk.clause,
                    page=chunk.page,
                    quote=chunk.text[:1200],
                    document=chunk.document,
                )
            )
            seen.add(chunk.clause)
        return citations

    def verify_citation(self, policy_code: str, clause: str, quote: str) -> bool:
        chunk = self.get_clause(policy_code, clause)
        if not chunk:
            return False
        normalized_quote = re.sub(r"\s+", " ", quote).strip().lower()
        normalized_text = re.sub(r"\s+", " ", chunk.text).strip().lower()
        return bool(normalized_quote) and normalized_quote in normalized_text


@lru_cache(maxsize=4)
def _load_index(policy_dir: str, rules_dir: str) -> PolicyIndex:
    return PolicyIndex(Path(policy_dir), Path(rules_dir) if rules_dir else None)


def get_policy_index() -> PolicyIndex:
    settings = get_settings()
    return _load_index(str(settings.policy_dir.resolve()), str(settings.rules_dir.resolve()))


def clear_policy_index_cache() -> None:
    _load_index.cache_clear()
