"""Detect the languages and dependency managers used by a project."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from enum import Enum
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):  # pragma: no cover - version dependent
    import tomllib
else:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib


class EnvType(str, Enum):
    """Detected environment type."""

    PIP = "pip"
    CONDA = "conda"
    POETRY = "poetry"
    UNKNOWN = "unknown"


def load_toml(path: Path) -> dict[str, Any]:
    """Parse a TOML file, returning an empty dict if absent or malformed."""
    try:
        data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}
    return data


def detect_env_type(project_path: Path) -> EnvType:
    """Detect the dependency manager used in the project.

    A ``pyproject.toml`` only means Poetry when it has a ``[tool.poetry]``
    table; it is otherwise a standard (pip-installable) project, or merely
    holds tool configuration.

    Args:
        project_path: Project root.

    Returns:
        Detected environment type.
    """
    pyproject = load_toml(project_path / "pyproject.toml")

    def has(*names: str) -> bool:
        return any((project_path / name).exists() for name in names)

    if has("poetry.lock") or "poetry" in pyproject.get("tool", {}):
        return EnvType.POETRY
    if has("environment.yml", "environment.yaml", "conda-lock.yml"):
        return EnvType.CONDA
    if "project" in pyproject or has(
        "requirements.txt", "requirements.in", "requirements.lock", "setup.py"
    ):
        return EnvType.PIP
    return EnvType.UNKNOWN


def project_python(project_path: Path) -> str:
    """Return the interpreter whose packages the project actually uses.

    Preference: the activated virtualenv or conda environment, then a virtual
    environment inside the project, then the interpreter running ReproPack.
    """
    roots = [os.environ.get("VIRTUAL_ENV"), os.environ.get("CONDA_PREFIX")]
    roots += [str(project_path / name) for name in (".venv", "venv")]
    for root in filter(None, roots):
        for rel in ("bin/python", "Scripts/python.exe", "python.exe"):
            candidate = Path(str(root)) / rel
            if candidate.exists():
                return str(candidate)
    return sys.executable


def get_python_version(project_path: Path | None = None) -> str:
    """Return the ``X.Y`` Python version the project runs on.

    A ``.python-version`` file wins; otherwise the project's interpreter is
    asked.

    Args:
        project_path: Project root (defaults to the current directory).
    """
    root = project_path or Path.cwd()
    pin = root / ".python-version"
    if pin.is_file():
        match = re.match(r"\s*(3\.\d+)", pin.read_text(encoding="utf-8"))
        if match:
            return match.group(1)
    code = "import sys; print('%d.%d' % sys.version_info[:2])"
    try:
        result = subprocess.run(
            [project_python(root), "-c", code],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return f"{sys.version_info.major}.{sys.version_info.minor}"


def detect_r_renv(project_path: Path) -> Path | None:
    """Locate an R ``renv.lock`` at the project root or inside ``renv/``."""
    for candidate in (project_path / "renv.lock", project_path / "renv/renv.lock"):
        if candidate.exists():
            return candidate
    return None


def r_version(renv_lock: Path) -> str | None:
    """Return the R version recorded in ``renv.lock``."""
    try:
        version = json.loads(renv_lock.read_text(encoding="utf-8"))["R"]["Version"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return version if re.fullmatch(r"\d+\.\d+\.\d+", str(version)) else None


def detect_julia_project(project_path: Path) -> Path | None:
    """Locate a Julia ``Project.toml`` in the project root."""
    project_toml = project_path / "Project.toml"
    return project_toml if project_toml.exists() else None


def julia_version(project_path: Path) -> str | None:
    """Return the Julia version recorded in ``Manifest.toml``."""
    version = load_toml(project_path / "Manifest.toml").get("julia_version")
    return version if re.fullmatch(r"\d+\.\d+\.\d+", str(version)) else None
