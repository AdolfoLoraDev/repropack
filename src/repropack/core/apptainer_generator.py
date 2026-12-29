"""Apptainer/Singularity definition-file generation for HPC reproducibility.

Apptainer (formerly Singularity) is the de-facto container runtime on HPC
clusters where Docker is unavailable. The ``.def`` file renders the same
install plan as the Dockerfile.
"""

from __future__ import annotations

import json

from repropack.core.install_plan import (
    image_repository,
    install_plan,
    runtime_environment,
)
from repropack.core.manifest import EnvironmentSpec


def _from_reference(image: str) -> str:
    """Drop the tag of a pinned image: Apptainer rejects tag plus digest."""
    _, _, digest = image.partition("@")
    return f"{image_repository(image)}@{digest}" if digest else image


def generate_apptainer_def(
    env: EnvironmentSpec,
    workdir: str = "/workspace",
    project_files: list[str] | None = None,
    pip_require_hashes: bool = False,
) -> str:
    """Generate an Apptainer ``.def`` file from an environment specification.

    Args:
        env: Environment specification.
        workdir: Working directory inside the container.
        project_files: Relative paths shipped in the build context. If any, the
            whole context is copied: ``%files`` can neither quote spaces nor
            escape glob characters in individual names.
        pip_require_hashes: Pass ``--require-hashes`` to pip.

    Returns:
        Apptainer definition file content.
    """
    blocks = install_plan(env, workdir, pip_require_hashes)
    exports = [
        f"    export {key}={json.dumps(value)}"
        for key, value in runtime_environment(env, workdir, project_files).items()
    ]

    files = [f"{src} {dest}" for block in blocks for src, dest in block.files]
    if project_files:
        files.append(f". {workdir}")

    lines = [f"# Base image: {env.base_image}"]
    lines += ["Bootstrap: docker", f"From: {_from_reference(env.base_image)}", ""]
    lines += ["%files", *(f"    {entry}" for entry in files), ""]
    lines += ["%post", "    set -e", *exports, f"    mkdir -p {workdir}"]
    for block in blocks:
        lines.append(f"    # {block.comment}")
        lines += [f"    {command}" for command in block.commands]
    lines += ["", "%environment", *exports, ""]
    lines += ["%runscript", '    echo "Use repropack run to execute the defined steps"']
    return "\n".join(lines) + "\n"
