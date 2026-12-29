"""Select project files using gitignore semantics."""

from __future__ import annotations

import os
from pathlib import Path

from pathspec import GitIgnoreSpec

DEFAULT_IGNORE_PATTERNS = [
    ".git",
    "__pycache__",
    "*.pyc",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".hypothesis",
    ".tox",
    ".nox",
    "*.egg-info",
    ".venv",
    "venv",
    ".env",
    "node_modules",
    ".idea",
    ".vscode",
    ".DS_Store",
    # Previous captures must never be nested inside a new one
    "*.rpk",
    "*.rpk.attestation.json",
    "*.rpk.bundle",
    # Language-specific noise
    ".Rhistory",
    ".RData",
    ".ipynb_checkpoints",
    "renv/library",
    "renv/staging",
]

# Later files take precedence, so .repropackignore can re-include ("!data/")
# something that .gitignore excludes.
_IGNORE_FILENAMES = (".gitignore", ".repropackignore")


def _read_ignore_lines(project_path: Path) -> list[str]:
    """Concatenate the project's ignore files in precedence order."""
    lines: list[str] = []
    for fname in _IGNORE_FILENAMES:
        path = project_path / fname
        if path.is_file():
            lines += path.read_text(encoding="utf-8", errors="replace").splitlines()
    return lines


def list_project_files(
    project_path: Path,
    ignore_patterns: list[str] | None = None,
    use_ignore_files: bool = True,
) -> list[str]:
    """List relevant project files excluding noise.

    On top of the supplied (or default) patterns, ``.gitignore`` and
    ``.repropackignore`` at the project root are honoured with full gitignore
    semantics (anchoring, ``**``, last match wins, ``!`` negation). Virtual
    environments are skipped whatever their name.

    Args:
        project_path: Project root.
        ignore_patterns: Base patterns (defaults to
            :data:`DEFAULT_IGNORE_PATTERNS`).
        use_ignore_files: Whether to honour the project's own ignore files.

    Returns:
        Sorted list of relative POSIX file paths.
    """
    base = DEFAULT_IGNORE_PATTERNS if ignore_patterns is None else ignore_patterns
    base_spec = GitIgnoreSpec.from_lines(base)
    extra = _read_ignore_lines(project_path) if use_ignore_files else []
    spec = GitIgnoreSpec.from_lines([*base, *extra])

    files: list[str] = []
    for root, dirs, names in os.walk(project_path):
        rel_root = Path(root).relative_to(project_path)
        # Prune well-known noise early; user patterns are evaluated per file
        # because a later "!" rule may re-include something underneath.
        dirs[:] = [
            d
            for d in dirs
            if not base_spec.match_file(f"{(rel_root / d).as_posix()}/")
            and not (Path(root) / d / "pyvenv.cfg").exists()
        ]
        for name in names:
            rel = (rel_root / name).as_posix()
            if (Path(root) / name).is_file() and not spec.match_file(rel):
                files.append(rel)
    return sorted(files)
