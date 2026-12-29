"""Detect likely secrets so they are not packaged into a shareable ``.rpk``.

A ``.rpk`` is meant to be published (Zenodo/OSF), so sweeping a project folder
risks leaking credentials. This module flags files that look like secrets by
name or content. Detection is intentionally conservative but covers the common
offenders.
"""

from __future__ import annotations

import re
from pathlib import Path

# Exact basenames that are almost always sensitive.
_SECRET_FILENAMES = {
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "credentials",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
}

# Sensitive file extensions (private keys, keystores).
_SECRET_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".keystore")

# Content signatures scanned in small text files.
_CONTENT_PATTERNS = [
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    # AWS secret with a literal value (merely naming the variable is fine).
    re.compile(
        rb"aws_secret_access_key[\"']?\s*[=:]\s*[\"']?[A-Za-z0-9/+]{16,}",
        re.IGNORECASE,
    ),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),  # GitHub tokens
    re.compile(rb"\bgithub_pat_[A-Za-z0-9_]{50,}\b"),
    re.compile(rb"\bglpat-[A-Za-z0-9_\-]{20,}"),  # GitLab
    re.compile(rb"\bhf_[A-Za-z0-9]{30,}\b"),  # Hugging Face
    re.compile(rb"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{32,}"),  # LLM providers
    re.compile(rb"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),  # Slack
    re.compile(rb"\bAIza[0-9A-Za-z_\-]{35}\b"),  # Google API key
]

# Larger files are scanned up to this many bytes.
_MAX_CONTENT_SCAN_BYTES = 20_000_000


def is_secret_file(project_path: Path, rel: str) -> bool:
    """Whether ``rel`` (relative to ``project_path``) looks like a secret.

    Args:
        project_path: Project root.
        rel: Relative path of the file.

    Returns:
        ``True`` if the file matches a secret heuristic.
    """
    name = Path(rel).name
    if name in _SECRET_FILENAMES:
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    if Path(rel).suffix in _SECRET_SUFFIXES:
        return True

    path = project_path / rel
    try:
        with path.open("rb") as fh:
            data = fh.read(_MAX_CONTENT_SCAN_BYTES)
    except OSError:
        return False
    return any(pattern.search(data) for pattern in _CONTENT_PATTERNS)


def scan_secrets(project_path: Path, files: list[str]) -> list[str]:
    """Return the subset of ``files`` that look like secrets.

    Args:
        project_path: Project root.
        files: Relative paths to scan.

    Returns:
        Sorted list of flagged relative paths.
    """
    return sorted(f for f in files if is_secret_file(project_path, f))
