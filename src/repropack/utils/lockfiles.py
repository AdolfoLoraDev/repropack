"""Generate lockfiles that describe the project's *own* dependencies.

The lock must (a) contain what the project declares rather than whatever is
installed next to ReproPack, (b) pin the versions the researcher really used,
and (c) be installable on the container's platform. ``uv`` satisfies all three;
the other strategies are progressively weaker and say so through warnings.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from repropack.utils.environment import (
    get_python_version,
    load_toml,
    project_python,
)

# Lists the distributions visible to an interpreter, as JSON.
_PROBE = """
import json
from importlib import metadata
out = []
for d in metadata.distributions():
    name = d.metadata["Name"]
    if name:
        out.append({"name": name, "version": d.version,
                    "requires": d.requires or [],
                    "direct_url": d.read_text("direct_url.json")})
print(json.dumps(out))
"""

_UV_PLATFORMS = {
    "linux/amd64": "x86_64-unknown-linux-gnu",
    "linux/arm64": "aarch64-unknown-linux-gnu",
}
_CONDA_PLATFORMS = {
    "linux/amd64": "linux-64",
    "linux/arm64": "linux-aarch64",
    "linux/ppc64le": "linux-ppc64le",
}
_MACHINES = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}

# "-e .", "./pkg", "file:///..." - code that already travels in project/.
_LOCAL_RE = re.compile(
    r"^(?:(?:-e\s+|--editable[\s=]+)(?!\w+\+)|\.{1,2}(?:/|$|\s|\[)|/|file:|.+@\s*file:)"
)
# "-e git+https://host/repo@rev#egg=name"
_EDITABLE_VCS_RE = re.compile(
    r"^(?:-e\s+|--editable[\s=]+)(\w+\+[^#\s]+)#(?:.*&)?egg=([\w.\-]+).*$"
)


def _run(cmd: list[str], cwd: Path) -> str | None:
    """Run a tool; return stdout, or ``None`` if it is missing or fails."""
    try:
        return subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, check=True
        ).stdout
    except (subprocess.CalledProcessError, OSError):
        return None


def installed_distributions(python: str, cwd: Path) -> dict[str, dict[str, Any]]:
    """Map canonical name to metadata for every package ``python`` can import."""
    out = _run([python, "-c", _PROBE], cwd)
    if out is None:
        return {}
    dists: dict[str, dict[str, Any]] = {}
    for dist in json.loads(out):
        dists.setdefault(canonicalize_name(dist["name"]), dist)
    return dists


def read_requirements(path: Path, _seen: set[Path] | None = None) -> list[str]:
    """Return the requirement lines of a file, following ``-r`` includes."""
    seen = _seen if _seen is not None else set()
    path = path.resolve()
    if path in seen or not path.is_file():
        return []
    seen.add(path)
    text = re.sub(r"\\\r?\n", " ", path.read_text(encoding="utf-8-sig"))
    reqs: list[str] = []
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        line = _EDITABLE_VCS_RE.sub(r"\2 @ \1", line)
        include = re.match(r"^(?:-r|--requirement)[\s=]*(.+)$", line)
        if include:
            reqs += read_requirements(path.parent / include.group(1).strip(), seen)
        elif line and not line.startswith("-") and not _LOCAL_RE.match(line):
            reqs.append(re.sub(r"\s+--hash=\S+", "", line).strip())
    return reqs


def _requirement_name(raw: str) -> str | None:
    """Return the distribution name of a requirement that applies on Linux."""
    try:
        req = Requirement(raw)
    except InvalidRequirement:
        return None
    linux = {"sys_platform": "linux", "platform_system": "Linux", "extra": ""}
    return req.name if not req.marker or req.marker.evaluate(linux) else None


def declared_requirements(project_path: Path, source: Path | None) -> list[str]:
    """Return the project's direct dependencies as PEP 508 strings."""
    if source is not None and source.suffix != ".toml" and source.name != "setup.py":
        return read_requirements(source)
    pyproject = load_toml(project_path / "pyproject.toml")
    deps = pyproject.get("project", {}).get("dependencies")
    if deps:
        return list(deps)
    poetry = pyproject.get("tool", {}).get("poetry", {}).get("dependencies", {})
    return [name for name in poetry if name.lower() != "python"]


def _dependency_source(project_path: Path) -> Path | None:
    """Pick the file that declares the project's dependencies."""
    for name in ("requirements.in", "requirements.txt"):
        if (project_path / name).exists():
            return project_path / name
    pyproject = load_toml(project_path / "pyproject.toml")
    if "project" in pyproject or "poetry" in pyproject.get("tool", {}):
        return project_path / "pyproject.toml"
    setup = project_path / "setup.py"
    return setup if setup.exists() else None


def _strip_local(text: str) -> tuple[str, bool]:
    """Drop local/editable entries: the code itself ships in ``project/``."""
    kept: list[str] = []
    removed = skipping = False
    for raw in text.splitlines():
        line = _EDITABLE_VCS_RE.sub(r"\2 @ \1", raw)
        if _LOCAL_RE.match(line):
            removed = skipping = True
            continue
        if skipping and line[:1] in (" ", "\t"):
            continue
        skipping = False
        kept.append(line)
    return "\n".join(kept) + "\n", removed


def _write_lock(text: str, output_path: Path, notes: list[str]) -> Path:
    """Write a lock without local entries and with all-or-nothing hashes."""
    text, removed = _strip_local(text)
    if removed:
        notes.append(
            "Local/editable requirement not locked; the project code is "
            "available through PYTHONPATH instead"
        )
    output_path.write_text(text, encoding="utf-8")
    if "--hash=" in text and not lockfile_has_hashes(output_path):
        # pip enforces hashes on every line as soon as one line has them.
        text = re.sub(r"\s*\\?\s*--hash=\S+", "", text)
        output_path.write_text(text, encoding="utf-8")
        notes.append("Some requirements cannot be hashed, so hashes were dropped")
    return output_path


def _poetry_lock_requirements(lock: Path) -> list[str] | None:
    """Convert ``poetry.lock`` to hashed requirement lines (runtime deps)."""
    lines: list[str] = []
    for pkg in load_toml(lock).get("package", []):
        groups = pkg.get("groups")
        if pkg.get("optional") or pkg.get("category") == "dev":
            continue
        if groups is not None and "main" not in groups:
            continue
        source = pkg.get("source", {})
        if source.get("type") in ("git", "directory", "file", "url"):
            return None  # not expressible as a hashed pin
        marker = pkg.get("markers")
        if isinstance(marker, dict):
            marker = marker.get("main")
        line = f"{pkg['name']}=={pkg['version']}" + (f" ; {marker}" if marker else "")
        hashes = sorted({f["hash"] for f in pkg.get("files", [])})
        if not hashes:
            return None
        lines.append(" \\\n    ".join([line, *(f"--hash={h}" for h in hashes)]))
    return lines or None


def _pin_from_installed(
    requirements: list[str],
    dists: dict[str, dict[str, Any]],
    python_version: str,
    platform: str,
    warnings: list[str],
) -> list[str]:
    """Pin ``requirements`` and their transitive closure to installed versions."""
    marker_env = {
        "python_version": python_version,
        "python_full_version": f"{python_version}.0",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": _MACHINES.get(platform, "x86_64"),
        "os_name": "posix",
    }
    pins: dict[str, str] = {}
    visited: set[tuple[str, str]] = set()
    missing: list[str] = []
    queue = [(raw, "") for raw in requirements]
    while queue:
        raw, extra = queue.pop(0)
        try:
            req = Requirement(raw)
        except InvalidRequirement:
            warnings.append(f"Unsupported requirement copied verbatim: {raw}")
            pins[raw] = raw
            continue
        if req.marker and not req.marker.evaluate({**marker_env, "extra": extra}):
            continue
        name = canonicalize_name(req.name)
        dist = dists.get(name)
        if dist is None:
            if name not in pins:
                missing.append(req.name)
                req.marker = None
                pins[name] = str(req)
            continue
        url_info = json.loads(dist["direct_url"] or "{}")
        vcs = url_info.get("vcs_info")
        if vcs:
            pins[name] = (
                f"{dist['name']} @ {vcs['vcs']}+{url_info['url']}@{vcs['commit_id']}"
            )
        else:
            # A local label such as +cu121 is not published on PyPI.
            pins[name] = f"{dist['name']}=={dist['version'].split('+')[0]}"
        for wanted in ["", *sorted(req.extras)]:
            if (name, wanted) not in visited:
                visited.add((name, wanted))
                queue += [(child, wanted) for child in dist["requires"]]
    if missing:
        warnings.append(
            "Not installed in the project's environment, so NOT pinned: "
            + ", ".join(sorted(set(missing)))
        )
    return [pins[key] for key in sorted(pins)]


def generate_pip_lock(
    project_path: Path,
    output_path: Path,
    *,
    python_version: str | None = None,
    platform: str = "linux/amd64",
    source: Path | None = None,
    extra_requirements: list[str] | None = None,
    warnings: list[str] | None = None,
) -> Path:
    """Write a ``requirements.lock`` for the project's declared dependencies.

    Strategies, strongest first:

    1. A lock the project already ships (``requirements.lock``, ``uv.lock``,
       ``poetry.lock``).
    2. ``uv pip compile`` (hashes, resolved for the container platform and
       constrained to the locally installed versions).
    3. ``pip-compile`` (hashes, resolved for the current platform).
    4. The installed versions of the declared dependencies (no hashes).

    Args:
        project_path: Project root.
        output_path: Where to write the lockfile.
        python_version: Target ``X.Y`` version (detected when omitted).
        platform: Target container platform.
        source: Dependency file to use instead of auto-detection.
        extra_requirements: Tools the steps need (e.g. a notebook runner).
        warnings: List that receives human-readable caveats.

    Returns:
        ``output_path``.
    """
    notes = warnings if warnings is not None else []
    python_version = python_version or get_python_version(project_path)
    extras = extra_requirements or []

    if source is None and not extras:
        shipped = project_path / "requirements.lock"
        if read_requirements(shipped):
            return _write_lock(shipped.read_text(encoding="utf-8"), output_path, notes)
        if (project_path / "uv.lock").exists():
            exported = _run(
                ["uv", "export", "--frozen", "--no-dev", "--no-emit-project"],
                project_path,
            )
            if exported:
                return _write_lock(exported, output_path, notes)
            notes.append("uv.lock found but 'uv export' failed; resolving again")
        if (project_path / "poetry.lock").exists():
            locked = _poetry_lock_requirements(project_path / "poetry.lock")
            if locked:
                header = "# Converted from poetry.lock by ReproPack\n"
                output_path.write_text(
                    header + "\n".join(locked) + "\n", encoding="utf-8"
                )
                return output_path
            notes.append("poetry.lock could not be converted; resolving again")

    source = source or _dependency_source(project_path)
    declared = declared_requirements(project_path, source) + extras
    dists = installed_distributions(project_python(project_path), project_path)

    if source is not None or extras:
        compiled = _compile_lock(
            project_path, source, extras, dists, python_version, platform, notes
        )
        if compiled is not None:
            absent = [
                name
                for name in map(_requirement_name, declared)
                if name and canonicalize_name(name) not in dists
            ]
            if absent:
                notes.append(
                    "Not installed in the project's environment, so locked to the "
                    f"latest compatible release: {', '.join(absent)}"
                )
            return _write_lock(compiled, output_path, notes)

    notes.append(
        "Lockfile has no cryptographic hashes; install 'uv' and capture again "
        "for hash-verified installs"
    )
    pins = _pin_from_installed(declared, dists, python_version, platform, notes)
    header = "# Generated by ReproPack from the installed versions (no hashes)\n"
    output_path.write_text(header + "\n".join(pins) + "\n", encoding="utf-8")
    return output_path


def _compile_lock(
    project_path: Path,
    source: Path | None,
    extras: list[str],
    dists: dict[str, dict[str, Any]],
    python_version: str,
    platform: str,
    notes: list[str],
) -> str | None:
    """Resolve a hashed lock with ``uv`` or ``pip-compile``."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        out = work / "requirements.lock"
        sources = [str(source)] if source is not None else []
        if extras:
            (work / "extra.in").write_text("\n".join(extras) + "\n", encoding="utf-8")
            sources.append(str(work / "extra.in"))
        constraints = work / "installed.txt"
        constraints.write_text(
            "".join(
                f"{d['name']}=={d['version']}\n"
                for d in dists.values()
                if not d["direct_url"] and "+" not in d["version"]
            ),
            encoding="utf-8",
        )
        if shutil.which("uv"):
            base = ["uv", "pip", "compile", "--quiet", "--generate-hashes"]
            base += ["--no-header", "--emit-index-url", "--emit-find-links"]
            base += ["--python-version", python_version]
            if platform in _UV_PLATFORMS:
                base += ["--python-platform", _UV_PLATFORMS[platform]]
        elif shutil.which("pip-compile"):
            base = ["pip-compile", "--quiet", "--generate-hashes", "--no-header"]
        else:
            return None

        cmd = [*base, "--output-file", str(out)]
        pinned = ["--constraint", str(constraints)]
        attempts: list[tuple[list[str], str | None]] = [([*sources, *pinned], None)]
        if source is not None and source.suffix in (".txt", ".in"):
            # "-e ." fails to resolve when the project itself cannot be built.
            (work / "declared.in").write_text(
                "\n".join(read_requirements(source) + extras) + "\n", encoding="utf-8"
            )
            attempts.append(([str(work / "declared.in"), *pinned], None))
        attempts.append(
            (
                sources,
                "Installed versions cannot be resolved for the container "
                f"(Python {python_version}, {platform}); other releases were "
                "locked. Review requirements.lock",
            )
        )
        for args, caveat in attempts:
            if _run([*cmd, *args], project_path) is not None:
                if caveat:
                    notes.append(caveat)
                return out.read_text(encoding="utf-8")
    notes.append(f"{base[0]} could not resolve the declared dependencies")
    return None


def generate_conda_lock(
    project_path: Path,
    output_path: Path,
    *,
    platform: str = "linux/amd64",
    warnings: list[str] | None = None,
) -> Path:
    """Write a conda environment file as frozen as the tooling allows.

    1. ``conda-lock`` (existing ``conda-lock.yml`` or a fresh solve), rendered
       for the container platform.
    2. ``environment.yml`` with its direct dependencies pinned to the versions
       in the matching *activated* environment.
    3. ``environment.yml`` as written, with a warning.

    Nothing is ever written to the project directory.

    Args:
        project_path: Project root.
        output_path: Where to write the environment file.
        platform: Target container platform.
        warnings: List that receives human-readable caveats.

    Returns:
        ``output_path``.

    Raises:
        ValueError: If no usable environment description exists.
    """
    notes = warnings if warnings is not None else []
    project_path = project_path.resolve()  # the tools run in another directory
    names = ("environment.yml", "environment.yaml")
    found = [project_path / n for n in names if (project_path / n).exists()]
    env_file = found[0] if found else None
    shipped = project_path / "conda-lock.yml"
    subdir = _CONDA_PLATFORMS.get(platform, "linux-64")

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        lock = work / "conda-lock.yml"
        if load_yaml(shipped).get("package"):
            shutil.copyfile(shipped, lock)
        elif env_file is not None and shutil.which("conda-lock"):
            solve = ["conda-lock", "lock", "--platform", subdir]
            _run([*solve, "--file", str(env_file), "--lockfile", str(lock)], work)
            if not lock.exists():
                notes.append(
                    f"conda-lock could not solve {env_file.name}; run "
                    f"'{' '.join(solve)}' in the project to see why"
                )
        if lock.exists():
            render = ["conda-lock", "render", "--kind", "env", "--platform", subdir]
            _run([*render, "--filename-template", "{platform}.lock", str(lock)], work)
            rendered = work / f"{subdir}.lock.yml"
            if rendered.exists():
                shutil.copyfile(rendered, output_path)
                return output_path
            notes.append("conda-lock.yml not rendered; is conda-lock installed?")

    if env_file is None:
        raise ValueError("Conda project without environment.yml or conda-lock.yml")

    spec = load_yaml(env_file)
    spec.pop("prefix", None)
    if spec.get("name") and os.environ.get("CONDA_DEFAULT_ENV") == spec["name"]:
        listed = _run(["conda", "list", "--json"], project_path)
        versions = {p["name"]: p["version"] for p in json.loads(listed or "[]")}
        spec["dependencies"] = [
            _pin_conda(dep, versions) for dep in spec.get("dependencies") or []
        ]
        notes.append(
            "Only direct conda dependencies are pinned; install 'conda-lock' for a "
            "complete lock"
        )
    else:
        notes.append(
            "environment.yml packaged as written, so versions may drift; lock it "
            "with 'conda-lock' (or activate the environment) and capture again"
        )
    output_path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    return output_path


def _pin_conda(dep: Any, versions: dict[str, str]) -> Any:
    """Pin a conda (or nested pip) dependency to its installed version."""
    if isinstance(dep, dict):
        return {k: [_pin_conda(d, versions) for d in v] for k, v in dep.items()}
    match = re.match(r"^((?:[\w.\-]+::)?([\w.\-]+))\s*(?:[=<>!~].*)?$", str(dep))
    if not match or match.group(2) not in versions:
        return dep
    return f"{match.group(1)}=={versions[match.group(2)]}"


def load_yaml(path: Path) -> dict[str, Any]:
    """Parse a YAML mapping, returning an empty dict if absent or malformed."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def lockfile_has_hashes(lockfile_path: Path) -> bool:
    """Whether *every* requirement in a pip lockfile carries a hash.

    ``pip install --require-hashes`` refuses the whole file otherwise.
    """
    if not lockfile_path.exists():
        return False
    text = re.sub(r"\\\r?\n", " ", lockfile_path.read_text(encoding="utf-8"))
    reqs = [
        line
        for line in (raw.strip() for raw in text.splitlines())
        if line and not line.startswith(("#", "--"))
    ]
    return bool(reqs) and all("--hash=" in line for line in reqs)


def has_editable_installs(lockfile_path: Path) -> bool:
    """Whether a lockfile contains ``-e``/``--editable`` entries."""
    if not lockfile_path.exists():
        return False
    text = lockfile_path.read_text(encoding="utf-8")
    return re.search(r"^\s*(-e\s|--editable)", text, re.MULTILINE) is not None
