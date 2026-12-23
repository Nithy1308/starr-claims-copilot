"""Security helpers: encryption at rest, RBAC and secure remote downloads."""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import os
import socket
import urllib.parse
from pathlib import Path

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Header, HTTPException, status

from .config import get_settings

log = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
MAX_REMOTE_BYTES = 50 * 1024 * 1024
MAX_REDIRECTS = 3


# ---------------------------------------------------------------------------
# Encryption at rest
# ---------------------------------------------------------------------------
_fernet_cache: dict[str, Fernet] = {}


def _load_or_create_key() -> bytes:
    settings = get_settings()
    if settings.encryption_key:
        raw = settings.encryption_key.encode()
        try:
            Fernet(raw)
            return raw
        except Exception:
            digest = hashlib.sha256(raw).digest()
            return base64.urlsafe_b64encode(digest)
    key_file = settings.data_dir / ".encryption_key"
    if key_file.exists():
        return key_file.read_bytes().strip()
    settings.ensure_dirs()
    key = Fernet.generate_key()
    key_file.write_bytes(key)
    try:
        os.chmod(key_file, 0o600)
    except OSError:  # pragma: no cover
        pass
    return key


def get_fernet() -> Fernet:
    key = _load_or_create_key()
    cache_key = hashlib.sha256(key).hexdigest()
    if cache_key not in _fernet_cache:
        _fernet_cache[cache_key] = Fernet(key)
    return _fernet_cache[cache_key]


def encrypt_bytes(data: bytes) -> bytes:
    return get_fernet().encrypt(data)


def decrypt_bytes(data: bytes) -> bytes:
    try:
        return get_fernet().decrypt(data)
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt stored document") from exc


def write_encrypted(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encrypt_bytes(data))


def read_encrypted(path: Path) -> bytes:
    if not path.exists():
        raise FileNotFoundError(path)
    return decrypt_bytes(path.read_bytes())


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# RBAC
# ---------------------------------------------------------------------------
ROLE_ORDER = {"viewer": 1, "officer": 2, "admin": 3}


def _key_roles() -> dict[str, str]:
    settings = get_settings()
    roles: dict[str, str] = {}
    if settings.viewer_api_key:
        roles[settings.viewer_api_key] = "viewer"
    if settings.officer_api_key:
        roles[settings.officer_api_key] = "officer"
    if settings.admin_api_key:
        roles[settings.admin_api_key] = "admin"
    return roles


def resolve_actor(x_api_key: str | None, x_officer: str | None = None) -> tuple[str, str]:
    """Return (actor_name, role). When auth is disabled, default to officer role."""
    settings = get_settings()
    if not settings.auth_enabled:
        return (x_officer or "officer@local"), "officer"
    if not x_api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing X-API-Key")
    role = _key_roles().get(x_api_key)
    if not role:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    actor = x_officer or f"{role}@api"
    return actor, role


def require_role(minimum: str):
    async def dependency(
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        x_officer: str | None = Header(default=None, alias="X-Officer"),
    ) -> tuple[str, str]:
        actor, role = resolve_actor(x_api_key, x_officer)
        if ROLE_ORDER[role] < ROLE_ORDER[minimum]:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Requires role '{minimum}'")
        return actor, role

    return dependency


# ---------------------------------------------------------------------------
# Secure remote download (SSRF protection)
# ---------------------------------------------------------------------------
def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str, allow_private: bool = False) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http/https URLs are allowed")
    if not parsed.hostname:
        raise ValueError("URL has no hostname")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in URLs are not allowed")
    ext = Path(parsed.path).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file extension: {ext or 'none'}")
    if allow_private:
        return url
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError("Unable to resolve hostname") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not _is_public_ip(addr):
            raise ValueError("URL resolves to a non-public address")
    return url


def download_remote_file(
    url: str,
    *,
    allow_private: bool = False,
    max_bytes: int = MAX_REMOTE_BYTES,
    timeout: float = 20.0,
) -> tuple[bytes, str, str]:
    """Securely download a claim file. Returns (content, filename, content_type)."""
    validate_public_url(url, allow_private=allow_private)
    headers = {"User-Agent": "StarrClaimsCopilot/1.0"}
    total = 0
    chunks: list[bytes] = []
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False, headers=headers) as client:
            current = url
            for _ in range(MAX_REDIRECTS + 1):
                with client.stream("GET", current) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("Redirect without location")
                        current = urllib.parse.urljoin(current, location)
                        validate_public_url(current, allow_private=allow_private)
                        continue
                    response.raise_for_status()
                    ctype = response.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError("Remote file exceeds size limit")
                        chunks.append(chunk)
                    break
    except httpx.HTTPError as exc:
        raise ValueError(f"Download failed: {exc}") from exc
    content = b"".join(chunks)
    if not content:
        raise ValueError("Downloaded file is empty")
    filename = os.path.basename(urllib.parse.urlparse(url).path) or "document"
    return content, filename, ctype


def validate_upload(filename: str, content: bytes) -> str:
    settings = get_settings()
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file type '{ext or 'none'}'. Allowed: PDF, JPG, JPEG, PNG")
    if len(content) == 0:
        raise ValueError("Empty file")
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise ValueError(f"File exceeds {settings.max_upload_mb} MB limit")
    if ext == ".pdf" and not content.lstrip().startswith(b"%PDF"):
        raise ValueError("File has .pdf extension but is not a valid PDF")
    if ext in (".jpg", ".jpeg", ".png"):
        if not (content.startswith(b"\xff\xd8\xff") or content.startswith(b"\x89PNG\r\n\x1a\n")):
            raise ValueError("Image content does not match its extension")
    return ext
