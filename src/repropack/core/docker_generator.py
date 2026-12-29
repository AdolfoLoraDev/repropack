"""Strict Dockerfile generation for reproducible environments."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from repropack.core.install_plan import install_plan, runtime_environment
from repropack.core.manifest import EnvironmentSpec

# Default base image. The digest is resolved at capture time via
# ``get_base_image_digest`` (docker inspect or registry API); we avoid
# hard-coding a fake/stale digest here.
DEFAULT_PYTHON_IMAGE = "python:3.11-slim"


def _command_exists(cmd: str) -> bool:
    """Check whether a command is available on PATH."""
    import shutil

    return shutil.which(cmd) is not None


def _copy(src: str, dest: str) -> str:
    """Emit a ``COPY`` in exec (JSON) form so paths with spaces are handled.

    The shell form ``COPY a b c`` is split on whitespace by Docker, which
    breaks for filenames containing spaces; the JSON array form does not.
    """
    return f"COPY {json.dumps([src, dest])}"


def _inspect_with_docker(image: str) -> str | None:
    """Try to resolve a digest via ``docker inspect``."""
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format={{index .RepoDigests 0}}", image],
            capture_output=True,
            text=True,
            check=True,
        )
        digest = result.stdout.strip()
        if "@sha256:" in digest:
            # Keep the tag: it documents the version next to the digest.
            return f"{image}@{digest.split('@', 1)[1]}"
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return None


def _inspect_via_registry_api(image: str, platform: str = "linux/amd64") -> str | None:
    """Query Docker Hub API for the digest of a public image.

    Supports ``library/<image>:<tag>`` and ``<user>/<image>:<tag>``.
    Returns ``None`` for private repos or network errors.
    """
    # Parse image string:  name:tag or name@sha256:...
    if "@sha256:" in image:
        return image  # Already pinned

    name, sep, tag = image.rpartition(":")
    if not sep or "/" in tag:  # no tag (the colon, if any, is a registry port)
        name, tag = image, "latest"
    host = name.split("/", 1)[0]
    if "/" in name and ("." in host or ":" in host or host == "localhost"):
        return None  # not hosted on Docker Hub

    # Normalize namespace
    repo = f"library/{name}" if "/" not in name else name

    try:
        import urllib.request

        url = f"https://hub.docker.com/v2/repositories/{repo}/tags/{tag}/"
        with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))

        # Prefer the multi-arch index digest (valid for any --platform); fall
        # back to the entry for the requested architecture.
        arch = platform.split("/")[1] if "/" in platform else platform
        candidates = [data.get("digest")]
        candidates += [
            entry.get("digest")
            for entry in data.get("images", [])
            if entry.get("architecture") == arch
        ]
        for digest in candidates:
            if digest and digest.startswith("sha256:"):
                return f"{name}:{tag}@{digest}"
    except Exception:  # noqa: BLE001,S110
        pass

    return None


def get_base_image_digest(image: str, platform: str = "linux/amd64") -> str:
    """Resolve the SHA256 digest for a Docker base image.

    Tries, in order:
    1. ``docker inspect`` if the Docker CLI is available.
    2. Docker Hub public API for official/community images.
    3. Return the original string unchanged (may already contain a digest).

    Args:
        image: Docker image reference, e.g. ``python:3.11-slim``.
        platform: Target platform, e.g. ``linux/arm64``.

    Returns:
        Image string with digest when available.
    """
    if "@sha256:" in image:
        return image

    # 1. Local docker daemon
    digest = _inspect_with_docker(image)
    if digest:
        return digest

    # 2. Registry API fallback
    digest = _inspect_via_registry_api(image, platform)
    if digest:
        return digest

    return image


def resolve_base_image(spec: EnvironmentSpec | None = None) -> str:
    """Resolve the base image, preferably with SHA256 digest.

    Args:
        spec: Environment specification from the manifest.

    Returns:
        Docker image string with digest.
    """
    if spec and spec.base_image:
        return spec.base_image
    return DEFAULT_PYTHON_IMAGE


def generate_dockerfile(
    env: EnvironmentSpec,
    workdir: str = "/workspace",
    project_files: list[str] | None = None,
    pip_require_hashes: bool = False,
) -> str:
    """Generate a strict Dockerfile from a specification.

    Dependencies are installed outside ``workdir`` because ``repropack run``
    bind-mounts the project over it. The project is copied with a single
    ``COPY`` (one per file would hit Docker's layer limit).

    Args:
        env: Environment specification.
        workdir: Working directory inside the container.
        project_files: Relative paths shipped in the build context.
        pip_require_hashes: Pass ``--require-hashes`` to pip (only valid when
            every requirement in the lockfile is hashed).

    Returns:
        Dockerfile content as a string.
    """
    lines = [f"FROM {env.base_image}", ""]
    variables = runtime_environment(env, workdir, project_files)
    lines.append("# Determinism: pin hash seed, timezone and locale")
    lines += [f"ENV {key}={json.dumps(value)}" for key, value in variables.items()]
    lines += ["", f"WORKDIR {workdir}", ""]

    for block in install_plan(env, workdir, pip_require_hashes):
        lines.append(f"# {block.comment}")
        lines += [_copy(src, dest) for src, dest in block.files]
        lines += [f"RUN {command}" for command in block.commands]
        lines.append("")

    if project_files:
        lines += ["# Copy project files", _copy("./", f"{workdir}/"), ""]

    lines += [
        "# Run unprivileged (repropack run maps this to the calling user)",
        "RUN groupadd -r repro && useradd -r -g repro repro && "
        f"chown -R repro:repro {workdir}",
        "USER repro",
        "",
        'CMD ["echo", "Use repropack run to execute the defined steps"]',
    ]
    return "\n".join(lines) + "\n"


def write_dockerfile(content: str, path: Path) -> None:
    """Write the Dockerfile to disk."""
    path.write_text(content, encoding="utf-8")
