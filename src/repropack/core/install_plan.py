"""Backend-neutral description of how to install a captured environment.

The Docker and Apptainer generators render the same plan, so both backends
always install exactly the same things.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from repropack.core.manifest import EnvironmentSpec

DEFAULT_JULIA_VERSION = "1.10.4"

_R_LIBRARY = "/opt/repropack/r-library"
_JULIA_DEPOT = "/opt/repropack/julia"
_CONDA_ENV = "/opt/repropack/conda"


@dataclass
class InstallBlock:
    """One group of dependencies: files to copy, then commands to run."""

    comment: str
    commands: list[str]
    files: list[tuple[str, str]] = field(default_factory=list)


def _apt(*packages: str) -> str:
    """Build a single-layer apt install command."""
    return (
        "apt-get update && DEBIAN_FRONTEND=noninteractive "
        f"apt-get install -y --no-install-recommends {' '.join(packages)} && "
        "rm -rf /var/lib/apt/lists/*"
    )


def image_repository(image: str) -> str:
    """Return an image reference without its tag and digest."""
    name = image.split("@", 1)[0]
    head, _, tail = name.rpartition(":")
    return head if head and "/" not in tail else name  # the colon may be a port


def _provides_r(image: str) -> bool:
    return image_repository(image).startswith(("rocker/", "r-base"))


def _provides_julia(image: str) -> bool:
    return image_repository(image).rsplit("/", 1)[-1] == "julia"


def runtime_environment(
    env: EnvironmentSpec,
    workdir: str,
    project_files: list[str] | None = None,
) -> dict[str, str]:
    """Return the environment variables steps run with."""
    pythonpath = workdir
    if any(f.startswith("src/") for f in project_files or []):
        pythonpath += f":{workdir}/src"
    variables = {
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TZ": "UTC",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "PYTHONPATH": pythonpath,
    }
    if env.conda_environment:
        variables["PATH"] = f"{_CONDA_ENV}/bin:$PATH"
    if env.r_renv:
        # The project's own renv library is not shipped; use the restored one.
        variables["RENV_CONFIG_AUTOLOADER_ENABLED"] = "FALSE"
        # The shared cache lives in root's home, unreadable for other users.
        variables["RENV_CONFIG_CACHE_ENABLED"] = "FALSE"
        variables["R_LIBS"] = _R_LIBRARY
    if env.julia_project:
        # The trailing colon keeps Julia's own depots, which hold the
        # precompiled standard library.
        variables["JULIA_DEPOT_PATH"] = f"{_JULIA_DEPOT}:"
    return variables


def install_plan(
    env: EnvironmentSpec, workdir: str, pip_require_hashes: bool
) -> list[InstallBlock]:
    """Describe every installation needed by ``env``, in order.

    Args:
        env: Environment specification.
        workdir: Directory dependency files are copied into.
        pip_require_hashes: Whether pip can enforce hashes.

    Returns:
        Ordered install blocks.
    """
    blocks: list[InstallBlock] = []

    def dest(path: str) -> str:
        return f"{workdir}/{Path(path).name}"

    if env.system_packages:
        blocks.append(
            InstallBlock("Install system packages", [_apt(*env.system_packages)])
        )

    if env.conda_environment:
        target = dest(env.conda_environment)
        blocks.append(
            InstallBlock(
                "Install the Conda environment",
                [f"conda env create -p {_CONDA_ENV} -f {target} && conda clean -afy"],
                [(env.conda_environment, target)],
            )
        )

    if env.python_requirements:
        target = dest(env.python_requirements)
        flag = " --require-hashes" if pip_require_hashes else ""
        suffix = " with mandatory hashes" if pip_require_hashes else ""
        blocks.append(
            InstallBlock(
                f"Install Python dependencies{suffix}",
                [f"pip install --no-cache-dir{flag} -r {target}"],
                [(env.python_requirements, target)],
            )
        )

    if env.r_renv:
        target = dest(env.r_renv)
        commands = []
        if not _provides_r(env.base_image):
            commands.append(_apt("r-base", "r-base-dev"))
        repos = "https://cloud.r-project.org"
        commands += [
            f"mkdir -p {_R_LIBRARY} && "
            f"Rscript -e \"install.packages('renv', repos='{repos}')\"",
            f"Rscript -e \"renv::restore(lockfile='{target}', "
            f"library='{_R_LIBRARY}', prompt=FALSE)\"",
        ]
        blocks.append(
            InstallBlock(
                "Install R and restore the renv library",
                commands,
                [(env.r_renv, target)],
            )
        )

    if env.julia_project:
        blocks.append(_julia_block(env, dest))
    return blocks


def _julia_block(env: EnvironmentSpec, dest: Callable[[str], str]) -> InstallBlock:
    """Install Julia (unless the base image has it) and its packages."""
    assert env.julia_project is not None
    commands = []
    if not _provides_julia(env.base_image):
        version = env.julia_version or DEFAULT_JULIA_VERSION
        minor = version.rsplit(".", 1)[0]
        # glibc >= 2.41 (Debian 13) refuses to load a library shipped with Julia
        # before 1.10.9 and 1.11.4. A patchelf too old to know the option comes
        # with a glibc that does not need the fix, hence the "|| true".
        openlibm = f"/opt/julia-{version}/lib/julia/libopenlibm.so"
        commands += [
            _apt("curl", "ca-certificates", "patchelf"),
            'case "$(uname -m)" in aarch64) d=aarch64;; *) d=x64;; esac; '
            'curl -fsSL "https://julialang-s3.julialang.org/bin/linux/$d/'
            f'{minor}/julia-{version}-linux-$(uname -m).tar.gz" '
            "-o /tmp/julia.tar.gz && tar -xzf /tmp/julia.tar.gz -C /opt && "
            "rm /tmp/julia.tar.gz && "
            f"(patchelf --clear-execstack {openlibm} || true) && "
            f"ln -s /opt/julia-{version}/bin/julia /usr/local/bin/julia",
        ]
    project = dest(env.julia_project)
    files = [(env.julia_project, project)]
    if env.julia_manifest:
        files.append(("Manifest.toml", dest("Manifest.toml")))
    commands.append(
        f"mkdir -p {_JULIA_DEPOT} && "
        f"julia --project={Path(project).parent.as_posix()} "
        "-e 'using Pkg; Pkg.instantiate()' && "
        f"chmod -R a+rwX {_JULIA_DEPOT}"
    )
    return InstallBlock("Install Julia and instantiate the project", commands, files)
