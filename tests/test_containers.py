"""Real container runs: capture a project, build its image and reproduce it.

Skipped unless the runtime is installed. CI runs both:

    pytest -m docker --no-cov
    pytest -m apptainer --no-cov
"""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from repropack.core.capture import capture_project
from repropack.core.doctor import docker_running
from repropack.core.run import run_package

EXAMPLES = Path(__file__).parent.parent / "examples"

DOCKER = pytest.param(
    "docker",
    marks=[
        pytest.mark.docker,
        pytest.mark.skipif(not docker_running(), reason="Docker is not running"),
    ],
)
APPTAINER = pytest.param(
    "apptainer",
    marks=[
        pytest.mark.apptainer,
        pytest.mark.skipif(
            shutil.which("apptainer") is None, reason="Apptainer is not installed"
        ),
    ],
)
both = pytest.mark.parametrize("runtime", [DOCKER, APPTAINER])
docker_only = pytest.mark.parametrize("runtime", [DOCKER])

JULIA_PROJECT = '[deps]\nExample = "7876af07-990d-54b4-ab0e-23690620f79a"\n'
JULIA_MANIFEST = """julia_version = "1.10.4"
manifest_format = "2.0"

[[deps.Example]]
git-tree-sha1 = "e1f0e1a832ccd8e97d6d0348dec33ee139a5aeaf"
uuid = "7876af07-990d-54b4-ab0e-23690620f79a"
version = "0.5.5"
"""


def _renv_lock(**packages: str) -> str:
    """Return an ``renv.lock`` with the given CRAN packages."""
    cran = {"Name": "CRAN", "URL": "https://cloud.r-project.org"}
    entries = {
        name: {
            "Package": name,
            "Version": version,
            "Source": "Repository",
            "Repository": "CRAN",
        }
        for name, version in packages.items()
    }
    lock = {"R": {"Version": "4.3.0", "Repositories": [cran]}, "Packages": entries}
    return json.dumps(lock)


def _write(project: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return project


def _reproduce(
    project: Path, tmp_path: Path, runtime: str, record: bool = False, **options: Any
) -> Path:
    """Capture and reproduce ``project``; return the results directory."""
    rpk = tmp_path / "pkg.rpk"
    capture_project(project, rpk, record=record, container="both")
    out = tmp_path / "results"
    run_package(rpk, container=runtime, output_dir=out, **options)
    return out


@both
def test_strict_python(tmp_path: Path, runtime: str) -> None:
    """Hashed lock, >127 files, hostile names, results owned by the caller."""
    files = {f"data/file [{i}] $x.txt": str(i) for i in range(150)}
    files |= {
        # Must not hide the lockfile, nor anything else, from the build.
        ".dockerignore": "*\n",
        "requirements.txt": "six\n",
        "train.py": (
            "import pathlib, six\n"
            "total = sum(int(p.read_text()) for p in pathlib.Path('data').iterdir())\n"
            "pathlib.Path('out/total.txt').write_text(str(total))\n"
        ),
        "out/total.txt": str(sum(range(150))),
        "repropack.yml": yaml.safe_dump(
            {
                "steps": [
                    {
                        "id": "train",
                        "type": "automatic",
                        "command": "python train.py",
                        "inputs": ["data/"],
                        "outputs": ["out/"],
                    }
                ]
            }
        ),
    }
    project = _write(tmp_path / "My Experiment (v2)", files)
    out = _reproduce(
        project, tmp_path, runtime, strict=True, offline=runtime == "docker"
    )
    result = out / "out/total.txt"
    assert result.read_text() == "11175"
    assert result.stat().st_uid == os.getuid()


@both
def test_recorded_on_the_host_matches(tmp_path: Path, runtime: str) -> None:
    example = EXAMPLES / "python-ml"
    out = _reproduce(example, tmp_path, runtime, record=True, strict=True)
    assert (out / "results/model.json").exists()


@both
@pytest.mark.parametrize(
    ("example", "result"),
    [("r-analysis", "results/summary.txt"), ("julia-sim", "results/pi.txt")],
)
def test_examples(tmp_path: Path, runtime: str, example: str, result: str) -> None:
    out = _reproduce(EXAMPLES / example, tmp_path, runtime)
    assert (out / result).read_text().strip()


@both
def test_r_packages(tmp_path: Path, runtime: str) -> None:
    files = {
        "renv.lock": _renv_lock(R6="2.5.1"),
        "fit.R": "library(R6); writeLines(format(packageVersion('R6')), 'o.txt')\n",
    }
    out = _reproduce(_write(tmp_path / "r", files), tmp_path, runtime)
    assert (out / "o.txt").read_text() == "2.5.1\n"


@both
def test_julia_packages(tmp_path: Path, runtime: str) -> None:
    files = {
        "Project.toml": JULIA_PROJECT,
        "Manifest.toml": JULIA_MANIFEST,
        "sim.jl": 'using Example; write("o.txt", Example.hello("lab"))\n',
    }
    out = _reproduce(_write(tmp_path / "jl", files), tmp_path, runtime)
    assert (out / "o.txt").read_text() == "Hello, lab"


@both
def test_conda(tmp_path: Path, runtime: str) -> None:
    files = {
        "environment.yml": (
            "name: e2e\nchannels: [conda-forge]\n"
            "dependencies: [python=3.12, six, pip, {pip: [toolz]}]\n"
        ),
        "main.py": "import six, toolz; open('o.txt', 'w').write('ok')\n",
    }
    out = _reproduce(_write(tmp_path / "conda", files), tmp_path, runtime)
    assert (out / "o.txt").read_text() == "ok"
    if shutil.which("conda-lock"):
        with zipfile.ZipFile(tmp_path / "pkg.rpk") as zf:
            lock = yaml.safe_load(zf.read("environment.lock.yml"))
        *conda, pip = lock["dependencies"]
        assert all(dep.count("=") == 2 for dep in conda)  # name=version=build
        assert all("--hash=" in dep for dep in pip["pip"])


@docker_only
def test_notebook(tmp_path: Path, runtime: str) -> None:
    cell: dict[str, Any] = {
        "cell_type": "code",
        "execution_count": None,
        "id": "a",
        "metadata": {},
        "outputs": [],
        "source": ["open('o.txt', 'w').write('ok')"],
    }
    notebook = {"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    files = {"analysis.ipynb": json.dumps(notebook)}
    out = _reproduce(_write(tmp_path / "nb", files), tmp_path, runtime)
    assert (out / "o.txt").read_text() == "ok"


@docker_only
def test_mixed_languages(tmp_path: Path, runtime: str) -> None:
    """R and Julia installed on top of a Python image."""
    files = {
        "main.py": "open('py.txt', 'w').write('ok')\n",
        "renv.lock": _renv_lock(),
        "fit.R": "writeLines('ok', 'r.txt')\n",
        "Project.toml": JULIA_PROJECT,
        "Manifest.toml": JULIA_MANIFEST,
        "sim.jl": 'using Example; write("jl.txt", "ok")\n',
    }
    out = _reproduce(_write(tmp_path / "mix", files), tmp_path, runtime)
    assert {p.name for p in out.iterdir()} == {"py.txt", "r.txt", "jl.txt"}
