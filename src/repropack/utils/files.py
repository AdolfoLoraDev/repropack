"""Shared file helpers: hashing, path containment and safe archive I/O."""

from __future__ import annotations

import hashlib
import re
import shutil
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

_CHUNK = 1024 * 1024


def sha256_file(path: Path) -> str:
    """Return the SHA256 hex digest of ``path``, reading it in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def safe_join(base: Path, rel: str) -> Path:
    """Join ``rel`` onto ``base``, refusing paths that escape ``base``.

    Packages are untrusted input: a manifest path such as ``../../.bashrc``
    must never be read, written or deleted.

    Args:
        base: Directory the result must stay inside.
        rel: Relative path taken from a package.

    Returns:
        The joined path.

    Raises:
        ValueError: If the path is absolute or resolves outside ``base``.
    """
    if (
        not rel
        or PurePosixPath(rel).is_absolute()
        or PureWindowsPath(rel).drive
        or not (base / rel).resolve().is_relative_to(base.resolve())
    ):
        raise ValueError(f"Unsafe path in package (outside the project): {rel!r}")
    return base / rel


def is_under(path: str, parent: str) -> bool:
    """Whether relative path ``path`` equals ``parent`` or lives beneath it."""
    norm = PurePosixPath(parent).as_posix()
    return norm == "." or path == norm or path.startswith(f"{norm}/")


def files_under(root: Path, rel: str) -> list[str]:
    """List files (relative to ``root``) at or beneath the path ``rel``."""
    target = safe_join(root, rel)
    if target.is_file():
        return [PurePosixPath(rel).as_posix()]
    if not target.is_dir():
        return []
    return sorted(
        p.relative_to(root).as_posix() for p in target.rglob("*") if p.is_file()
    )


def extract_archive(archive: Path, dest: Path) -> None:
    """Extract a ``.rpk`` into ``dest``, rejecting escapes and keeping exec bits.

    Args:
        archive: Path to the ZIP archive.
        dest: Destination directory (created if missing).

    Raises:
        ValueError: If an entry would be written outside ``dest``.
    """
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            target = safe_join(dest, info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out, _CHUNK)
            if (info.external_attr >> 16) & 0o111:
                target.chmod(0o755)


def slugify(name: str) -> str:
    """Turn an experiment name into a valid Docker repository/file name."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "experiment"
