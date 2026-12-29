"""Tests for lockfile generation."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from repropack.utils import lockfiles as lf
from repropack.utils.environment import (
    EnvType,
    detect_env_type,
    get_python_version,
    julia_version,
    project_python,
    r_version,
)


def dist(name: str, version: str, *requires: str, url: Any = None) -> dict[str, Any]:
    return {
        "name": name,
        "version": version,
        "requires": list(requires),
        "direct_url": json.dumps(url) if url else None,
    }


DISTS = {
    "pandas": dist("pandas", "2.0", "numpy>=1", "tzdata; sys_platform=='win32'"),
    "numpy": dist("numpy", "1.26.4"),
    "black": dist("black", "24.1"),
    "torch": dist("torch", "2.1+cu121", "sympy; extra == 'opt'"),
    "sympy": dist("sympy", "1.12"),
    "lab": dist(
        "lab",
        "0.1",
        url={
            "url": "https://g/lab",
            "vcs_info": {"vcs": "git", "commit_id": "abc"},
        },
    ),
}


@pytest.fixture  # type: ignore[misc]
def installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lf, "installed_distributions", lambda *a: DISTS)


def lock(tmp_path: Path, **kwargs: Any) -> tuple[str, list[str]]:
    notes: list[str] = []
    out = tmp_path / "generated.lock"
    lf.generate_pip_lock(tmp_path, out, python_version="3.11", warnings=notes, **kwargs)
    return out.read_text(), notes


class TestInstalledClosure:
    def test_only_declared_dependencies(self, tmp_path: Path, installed: None) -> None:
        (tmp_path / "requirements.txt").write_text(
            "pandas>=1  # comment\ntorch[opt]\n-e .\n--index-url https://x\n"
        )
        text, notes = lock(tmp_path)
        pins = [x for x in text.splitlines() if not x.startswith("#")]
        assert pins == ["numpy==1.26.4", "pandas==2.0", "sympy==1.12", "torch==2.1"]
        assert any("no cryptographic hashes" in n for n in notes)

    def test_missing_vcs_and_invalid(self, tmp_path: Path, installed: None) -> None:
        (tmp_path / "base.txt").write_text("lab\n-r requirements.txt\n")
        (tmp_path / "requirements.txt").write_text(
            "-r base.txt\nabsent>=2; python_version>'3'\n???\n"
        )
        text, notes = lock(tmp_path)
        assert "lab @ git+https://g/lab@abc" in text
        assert "absent>=2\n" in text
        assert any("NOT pinned: absent" in n for n in notes)
        assert any("verbatim: ???" in n for n in notes)

    def test_pyproject_and_poetry_names(self, tmp_path: Path, installed: None) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname="x"\ndependencies=["numpy"]\n')
        assert "numpy==1.26.4" in lock(tmp_path)[0]
        pyproject.write_text('[tool.poetry.dependencies]\npython="^3"\nblack="*"\n')
        assert "black==24.1" in lock(tmp_path)[0]

    def test_probe_reads_the_real_environment(self, tmp_path: Path) -> None:
        dists = lf.installed_distributions(project_python(tmp_path), tmp_path)
        assert "pytest" in dists
        assert lf.installed_distributions("/no/python", tmp_path) == {}


class TestShippedLocks:
    def test_project_lock_is_respected(self, tmp_path: Path) -> None:
        (tmp_path / "requirements.lock").write_text(
            "-e .\n    # via me\nnumpy==1.0 \\\n    --hash=sha256:aa\n"
            "-e git+https://g/lab@abc#egg=lab\n"
        )
        text, notes = lock(tmp_path)
        # A VCS requirement cannot be hashed, and pip is all-or-nothing.
        assert text == "numpy==1.0\nlab @ git+https://g/lab@abc\n"
        assert len(notes) == 2

    def test_poetry_lock_conversion(self, tmp_path: Path) -> None:
        entry = '[[package]]\nname="{n}"\nversion="1"\nfiles=[{{hash="sha256:a"}}]\n'
        (tmp_path / "poetry.lock").write_text(
            entry.format(n="numpy")
            + 'groups=["main"]\nmarkers="sys_platform == \'linux\'"\n'
            + entry.format(n="six")
            + 'groups=["main"]\n[package.markers]\nmain="os_name == \'posix\'"\n'
            + entry.format(n="pytest")
            + 'groups=["dev"]\n'
            + entry.format(n="extra")
            + "optional=true\n"
        )
        text, _ = lock(tmp_path)
        assert "numpy==1 ; sys_platform == 'linux' \\\n    --hash=sha256:a" in text
        assert "six==1 ; os_name == 'posix'" in text
        assert "pytest" not in text
        assert "extra" not in text
        assert lf.lockfile_has_hashes(tmp_path / "generated.lock")

    @pytest.mark.parametrize("tail", ['[package.source]\ntype="git"\n', ""])
    def test_unconvertible_poetry_lock(
        self, tmp_path: Path, installed: None, tail: str
    ) -> None:
        (tmp_path / "poetry.lock").write_text(
            f'[[package]]\nname="numpy"\nversion="1"\n{tail}'
        )
        assert any("could not be converted" in n for n in lock(tmp_path)[1])

    def test_uv_lock(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "uv.lock").write_text("")
        monkeypatch.setattr(lf, "_run", lambda *a: "numpy==1 --hash=sha256:a\n")
        assert lock(tmp_path)[0] == "numpy==1 --hash=sha256:a\n"
        monkeypatch.setattr(lf, "_run", lambda *a: None)
        assert any("uv export" in n for n in lock(tmp_path)[1])


class TestConda:
    ENV = {
        "name": "bio",
        "prefix": "/home/me",
        "dependencies": ["python=3.11", "conda-forge::r-base", "zlib", {"pip": ["x"]}],
    }

    def _generate(self, tmp_path: Path) -> tuple[dict[str, Any], list[str]]:
        notes: list[str] = []
        out = tmp_path / "env.lock.yml"
        lf.generate_conda_lock(tmp_path, out, warnings=notes)
        return yaml.safe_load(out.read_text()), notes

    def test_unpinned_copy_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lf.shutil, "which", lambda cmd: None)
        monkeypatch.delenv("CONDA_DEFAULT_ENV", raising=False)
        (tmp_path / "environment.yml").write_text(yaml.safe_dump(self.ENV))
        spec, notes = self._generate(tmp_path)
        assert "prefix" not in spec
        assert any("may drift" in n for n in notes)

    def test_pins_from_the_active_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        versions = {"python": "3.11.9", "r-base": "4.3.1", "x": "0.5"}
        listed = json.dumps([{"name": k, "version": v} for k, v in versions.items()])
        monkeypatch.setattr(lf.shutil, "which", lambda cmd: None)
        monkeypatch.setattr(lf, "_run", lambda *a: listed)
        monkeypatch.setenv("CONDA_DEFAULT_ENV", "bio")
        (tmp_path / "environment.yml").write_text(yaml.safe_dump(self.ENV))
        spec, _ = self._generate(tmp_path)
        assert spec["dependencies"] == [
            "python==3.11.9",
            "conda-forge::r-base==4.3.1",
            "zlib",
            {"pip": ["x==0.5"]},
        ]

    def test_conda_lock_never_touches_the_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = tmp_path / "p"
        project.mkdir()
        (project / "environment.yml").write_text(yaml.safe_dump(self.ENV))

        def _tool(cmd: list[str], cwd: Path) -> str:
            assert cwd != project
            target = "conda-lock.yml" if cmd[1] == "lock" else "linux-64.lock.yml"
            (cwd / target).write_text("dependencies: [zlib=1.3=h1]")
            return ""

        monkeypatch.setattr(lf.shutil, "which", lambda cmd: cmd)
        monkeypatch.setattr(lf, "_run", _tool)
        out = lf.generate_conda_lock(project, tmp_path / "out.yml")
        assert "zlib=1.3=h1" in out.read_text()
        assert [p.name for p in project.iterdir()] == ["environment.yml"]

    def test_conda_lock_failure_is_not_silent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        monkeypatch.setattr(lf.shutil, "which", lambda cmd: cmd)
        monkeypatch.setattr(lf, "_run", lambda cmd, cwd: seen.extend(cmd))
        monkeypatch.chdir(tmp_path)
        Path("p").mkdir()
        Path("p/environment.yml").write_text(yaml.safe_dump(self.ENV))
        notes: list[str] = []
        lf.generate_conda_lock(Path("p"), tmp_path / "out.yml", warnings=notes)
        assert "conda-lock could not solve environment.yml" in notes[0]
        # The tool runs in a scratch directory, so its input must be absolute.
        assert Path(seen[seen.index("--file") + 1]).is_absolute()

    def test_unusable_descriptions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lf, "_run", lambda *a: None)
        (tmp_path / "conda-lock.yml").write_text("package: [{name: a}]")
        with pytest.raises(ValueError, match="without environment.yml"):
            self._generate(tmp_path)


class TestCompile:
    """The hashed strategies, with the external tool scripted."""

    COMPILE = staticmethod(lf._compile_lock)

    def _compile(self, tmp_path: Path, **kw: Any) -> tuple[str | None, list[str]]:
        notes: list[str] = []
        source = tmp_path / "requirements.txt"
        source.write_text("numpy\n")
        extras = kw.get("extras", [])
        args = (source, extras, DISTS, "3.11", kw.get("platform", "linux/arm64"))
        return self.COMPILE(tmp_path, *args, notes), notes

    @pytest.mark.parametrize("tool", ["uv", "pip-compile"])
    def test_constrained_to_installed_versions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
    ) -> None:
        seen: list[list[str]] = []

        def _tool(cmd: list[str], cwd: Path) -> str:
            seen.append(cmd)
            constraints = Path(cmd[cmd.index("--constraint") + 1]).read_text()
            assert "numpy==1.26.4" in constraints
            assert "lab" not in constraints
            Path(cmd[cmd.index("--output-file") + 1]).write_text("locked")
            return ""

        monkeypatch.setattr(lf.shutil, "which", lambda cmd: cmd == tool)
        monkeypatch.setattr(lf, "_run", _tool)
        assert self._compile(tmp_path, extras=["nbclient"]) == ("locked", [])
        assert seen[0][0] == tool
        assert ("aarch64-unknown-linux-gnu" in seen[0]) == (tool == "uv")

    def test_falls_back_without_constraints(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _tool(cmd: list[str], cwd: Path) -> str | None:
            if "--constraint" in cmd:
                return None
            Path(cmd[cmd.index("--output-file") + 1]).write_text("locked")
            return ""

        monkeypatch.setattr(lf.shutil, "which", lambda cmd: cmd == "uv")
        monkeypatch.setattr(lf, "_run", _tool)
        text, notes = self._compile(tmp_path, platform="linux/s390x")
        assert text == "locked"
        assert "Review requirements.lock" in notes[0]
        monkeypatch.setattr(lf, "_run", lambda *a: None)
        assert self._compile(tmp_path)[0] is None
        monkeypatch.setattr(lf.shutil, "which", lambda cmd: None)
        assert self._compile(tmp_path) == (None, [])

    def test_uninstalled_dependency_is_announced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: None
    ) -> None:
        monkeypatch.setattr(lf, "_compile_lock", lambda *a: "scipy==1\n")
        (tmp_path / "requirements.txt").write_text(
            "numpy\nscipy\n???\npywin32; sys_platform == 'win32'\n"
        )
        _, notes = lock(tmp_path)
        assert [n for n in notes if n.endswith("release: scipy")]

    @pytest.mark.network
    @pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
    def test_real_uv(self, tmp_path: Path) -> None:
        (tmp_path / "requirements.txt").write_text("six\n-e .\n")
        text, _ = lock(tmp_path)
        assert "six==" in text
        assert not any(line.startswith("-e") for line in text.splitlines())
        assert lf.lockfile_has_hashes(tmp_path / "generated.lock")


class TestDetection:
    @pytest.mark.parametrize(
        ("files", "expected"),
        [
            ({"pyproject.toml": '[project]\nname="x"\n'}, EnvType.PIP),
            ({"pyproject.toml": "[tool.ruff]\n"}, EnvType.UNKNOWN),
            ({"pyproject.toml": "broken ["}, EnvType.UNKNOWN),
            (
                {"pyproject.toml": "[tool.black]\n", "environment.yml": ""},
                EnvType.CONDA,
            ),
            ({"poetry.lock": ""}, EnvType.POETRY),
        ],
    )
    def test_pyproject_is_not_always_poetry(
        self, tmp_path: Path, files: dict[str, str], expected: EnvType
    ) -> None:
        for name, text in files.items():
            (tmp_path / name).write_text(text)
        assert detect_env_type(tmp_path) is expected

    def test_python_version_sources(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".python-version").write_text("3.10.4\n")
        assert get_python_version(tmp_path) == "3.10"
        (tmp_path / ".python-version").write_text("pypy\n")
        assert get_python_version(tmp_path).startswith("3.")
        monkeypatch.setattr(
            "repropack.utils.environment.project_python", lambda p: "/no/python"
        )
        assert get_python_version(tmp_path).startswith("3.")

    def test_active_environment_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for root in ("active", "proj/.venv"):
            (tmp_path / root / "bin").mkdir(parents=True)
            (tmp_path / root / "bin/python").touch()
        monkeypatch.delenv("CONDA_PREFIX", raising=False)
        monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "active"))
        project = tmp_path / "proj"
        assert project_python(project) == str(tmp_path / "active/bin/python")
        monkeypatch.delenv("VIRTUAL_ENV")
        assert project_python(project) == str(project / ".venv/bin/python")

    def test_language_versions(self, tmp_path: Path) -> None:
        (tmp_path / "Manifest.toml").write_text('julia_version = "1.10.4"\n')
        assert julia_version(tmp_path) == "1.10.4"
        renv = tmp_path / "renv.lock"
        renv.write_text('{"R": {"Version": "4.3.0"}}')
        assert r_version(renv) == "4.3.0"
        renv.write_text("{}")
        assert r_version(renv) is None
