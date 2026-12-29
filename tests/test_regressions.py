"""One test per defect found in the 0.2 review, exercised end to end.

These run the real pipeline (lite mode) instead of mocking it: the previous
suite had full line coverage and still missed every bug below.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml
from typer.testing import CliRunner

from repropack.cli import app
from repropack.core import data as data_mod
from repropack.core import publish
from repropack.core.capture import capture_project
from repropack.core.data import DataFetchError, fetch_datasets
from repropack.core.docker_generator import (
    _inspect_via_registry_api,
    generate_dockerfile,
)
from repropack.core.gitinfo import strip_credentials
from repropack.core.install_plan import install_plan
from repropack.core.manifest import EnvironmentSpec, ReproPackManifest, Step
from repropack.core.provenance import ProvenanceGraph
from repropack.core.run import Reproducer, run_package
from repropack.core.secrets import scan_secrets
from repropack.core.validate import validate_package
from repropack.utils.files import extract_archive, safe_join, slugify
from repropack.utils.ignore import list_project_files

IMAGE = "python:3.11-slim@sha256:" + "0" * 64


def make_project(tmp_path: Path, files: dict[str, str], steps: Any = None) -> Path:
    """Create a project directory, optionally with declared steps."""
    project = tmp_path / "proj"
    for rel, text in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    if steps is not None:
        (project / "repropack.yml").write_text(yaml.safe_dump({"steps": steps}))
    return project


def auto(step_id: str, command: str, **extra: Any) -> dict[str, Any]:
    return {"id": step_id, "type": "automatic", "command": command, **extra}


def manifest_of(rpk: Path) -> ReproPackManifest:
    with zipfile.ZipFile(rpk) as zf:
        return ReproPackManifest.from_yaml(zf.read("repropack.yml").decode())


def record_commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Replace step execution; return the commands that would have run."""
    calls: list[list[str]] = []

    def _stream(cmd: list[str], **kwargs: Any) -> tuple[int, str]:
        calls.append(cmd)
        return 0, ""

    monkeypatch.setattr("repropack.core.run.stream_command", _stream)
    return calls


def rewrite(rpk: Path, name: str, data: bytes) -> None:
    """Replace or add one member of a package."""
    with zipfile.ZipFile(rpk) as zf:
        members = {n: zf.read(n) for n in zf.namelist()}
    members[name] = data
    with zipfile.ZipFile(rpk, "w") as zf:
        for key, value in members.items():
            zf.writestr(key, value)


class TestStrictIsHonest:
    def test_step_that_writes_nothing_fails(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path,
            {"results/r.txt": "old"},
            [auto("s", "true", outputs=["results/"])],
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        with pytest.raises(RuntimeError, match="missing after reproduction"):
            run_package(rpk, lite=True, strict=True)

    def test_no_declared_outputs_fails(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"a.txt": "x"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk")
        with pytest.raises(RuntimeError, match="nothing can be verified"):
            run_package(rpk, lite=True, strict=True)

    def test_only_executed_steps_are_checked(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path,
            {"a.txt": "a", "b.txt": "b"},
            [
                auto("a", "printf a > a.txt", outputs=["a.txt"]),
                auto("b", "printf WRONG > b.txt", outputs=["b.txt"]),
            ],
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        run_package(rpk, lite=True, strict=True, only=["a"])
        with pytest.raises(RuntimeError, match="b.txt: expected"):
            run_package(rpk, lite=True, strict=True)

    def test_in_place_input_is_kept(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path,
            {"log.txt": "x"},
            [auto("s", "cat log.txt", inputs=["log.txt"], outputs=["log.txt"])],
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        run_package(rpk, lite=True, strict=True)

    def test_unexpected_extra_output_warns(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path,
            {"out/a": "a"},
            [auto("s", "printf a > out/a; printf b > out/b", outputs=["out/"])],
        )
        rep = Reproducer(
            capture_project(project, tmp_path / "a.rpk"), lite=True, strict=True
        )
        rep.run()
        assert any("not present at capture: out/b" in x for x in rep._report_lines)

    def test_gitignored_outputs_still_have_a_baseline(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path,
            {"out/a": "a", ".gitignore": "out/\n"},
            [auto("s", "printf a > out/a", outputs=["out/"])],
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        assert list(manifest_of(rpk).output_hashes) == ["out/a"]
        run_package(rpk, lite=True, strict=True)


class TestRecord:
    def test_outputs_inferred_and_reproduced(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path,
            {"train.py": "open('model.txt', 'w').write('42')\n"},
        )
        rpk = capture_project(project, tmp_path / "a.rpk", record=True)
        manifest = manifest_of(rpk)
        assert manifest.steps[0].outputs == ["model.txt"]
        assert "model.txt" in manifest.output_hashes
        assert not (project / "model.txt").exists()  # the project is untouched
        run_package(rpk, lite=True, strict=True)

    @pytest.mark.parametrize(
        ("command", "error"),
        [("exit 3", "failed with code 3"), ("true", "did not write its declared")],
    )
    def test_failures_abort_capture(
        self, tmp_path: Path, command: str, error: str
    ) -> None:
        project = make_project(tmp_path, {}, None)
        project.mkdir()
        (project / "repropack.yml").write_text(
            yaml.safe_dump({"steps": [auto("s", command, outputs=["o"])]})
        )
        with pytest.raises(RuntimeError, match=error):
            capture_project(project, tmp_path / "a.rpk", record=True)
        assert not (tmp_path / "a.rpk").exists()

    def test_nothing_written_warns(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        capture_project(project, tmp_path / "a.rpk", record=True)
        assert "did not write any file" in capsys.readouterr().out


class TestResults:
    def _rpk(self, tmp_path: Path, command: str) -> Path:
        project = make_project(tmp_path, {"in.txt": "x"}, [auto("s", command)])
        return capture_project(project, tmp_path / "a.rpk")

    def test_output_dir_receives_new_files(self, tmp_path: Path) -> None:
        rpk = self._rpk(tmp_path, "mkdir -p r && printf hi > r/o.txt")
        run_package(rpk, lite=True, output_dir=tmp_path / "out")
        files = [p for p in (tmp_path / "out").rglob("*") if p.is_file()]
        assert [p.name for p in files] == ["o.txt"]

    def test_results_and_report_survive_a_failure(self, tmp_path: Path) -> None:
        rpk = self._rpk(tmp_path, "printf hi > o.txt; echo oops >&2; exit 4")
        with pytest.raises(RuntimeError, match="oops"):
            run_package(
                rpk, lite=True, output_dir=tmp_path / "o", report=tmp_path / "r.json"
            )
        assert (tmp_path / "o/o.txt").read_text() == "hi"
        report = json.loads((tmp_path / "r.json").read_text())
        assert report["status"] == "failed"
        assert report["steps"][0]["status"] == "failed"

    def test_refuses_non_empty_directory(self, tmp_path: Path) -> None:
        rpk = self._rpk(tmp_path, "true")
        with pytest.raises(RuntimeError, match="not empty"):
            run_package(rpk, lite=True, output_dir=tmp_path)

    def test_manual_step_without_terminal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = make_project(
            tmp_path, {"a": "a"}, [{"id": "m", "type": "manual", "instructions": "do"}]
        )
        rpk = capture_project(project, tmp_path / "a.rpk")

        def _eof(_: str) -> bool:
            raise EOFError

        monkeypatch.setattr("repropack.core.run.Confirm.ask", _eof)
        with pytest.raises(RuntimeError, match="interactive terminal"):
            run_package(rpk, lite=True)


class TestUntrustedPackages:
    @pytest.mark.parametrize("path", ["../../evil", "/etc/evil", "a/../../evil", ""])
    def test_safe_join_rejects_escapes(self, tmp_path: Path, path: str) -> None:
        with pytest.raises(ValueError, match="Unsafe path"):
            safe_join(tmp_path, path)

    def test_fetch_cannot_escape(self, tmp_path: Path) -> None:
        entry = {"path": "../evil", "source": "https://x/f", "source_type": "url"}
        with pytest.raises(DataFetchError, match="Unsafe path"):
            fetch_datasets({"datasets": [entry]}, tmp_path / "project")

    def test_zip_slip(self, tmp_path: Path) -> None:
        rpk = tmp_path / "evil.rpk"
        with zipfile.ZipFile(rpk, "w") as zf:
            zf.writestr("../evil", "x")
        with pytest.raises(ValueError, match="Unsafe path"):
            extract_archive(rpk, tmp_path / "out")

    def test_outputs_cannot_point_outside(self) -> None:
        with pytest.raises(ValueError, match="inside the project"):
            Step(**auto("s", "true", outputs=["../../home"]))

    @pytest.mark.parametrize("name", ["curl; rm -rf /", "$(id)", "-o=x"])
    def test_system_packages_are_validated(self, name: str) -> None:
        with pytest.raises(ValueError, match="Invalid system package"):
            EnvironmentSpec(base_image="x", system_packages=[name])

    def test_base_image_cannot_inject_instructions(self) -> None:
        with pytest.raises(ValueError, match="single image"):
            EnvironmentSpec(base_image="python\nRUN evil")

    @pytest.mark.parametrize("member", ["Dockerfile", "provenance.json"])
    def test_tampered_artifacts_detected(self, tmp_path: Path, member: str) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk")
        assert validate_package(rpk).valid
        rewrite(rpk, member, b"tampered")
        assert any("Hash mismatch" in e for e in validate_package(rpk).errors)
        with pytest.raises(ValueError, match="Hash mismatch"):
            run_package(rpk, lite=True)

    def test_smuggled_file_detected(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk")
        rewrite(rpk, "project/sitecustomize.py", b"evil")
        errors = validate_package(rpk).errors
        assert errors == ["File not listed in the manifest: project/sitecustomize.py"]

    def test_newer_format_refused(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk")
        manifest = manifest_of(rpk)
        manifest.repropack_version = "99.0"
        rewrite(rpk, "repropack.yml", manifest.to_yaml().encode())
        with pytest.raises(ValueError, match="newer than"):
            run_package(rpk, lite=True)

    def test_html_graph_escapes_names(self) -> None:
        graph = ProvenanceGraph()
        graph.add_entity("e", "</div><script>alert(1)</script>")
        assert "<script>alert(1)" not in graph.to_html(title="<script>alert(1)")


class TestNoLeaks:
    def test_git_remote_token_is_stripped(self) -> None:
        url = "https://user:ghp_secret@github.com/a/b.git"
        assert strip_credentials(url) == "https://github.com/a/b.git"
        assert strip_credentials("git@github.com:a/b") == "git@github.com:a/b"

    def test_token_formats(self, tmp_path: Path) -> None:
        (tmp_path / "hf.py").write_text("T = 'hf_" + "a" * 34 + "'")
        (tmp_path / "gh.py").write_text("T = 'ghp_" + "a" * 36 + "'")
        (tmp_path / "ok.py").write_text("os.environ['aws_secret_access_key']")
        found = scan_secrets(tmp_path, ["gh.py", "hf.py", "ok.py"])
        assert found == ["gh.py", "hf.py"]

    def test_api_token_never_in_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        requests = _publish(tmp_path, monkeypatch, "zenodo")
        assert all("tok" not in r.full_url for r in requests)
        assert all(r.headers["Authorization"] == "Bearer tok" for r in requests)


def _publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str) -> list[Any]:
    """Publish a package against a scripted API; return the requests made."""
    scripted: dict[str, list[dict[str, Any]]] = {
        "zenodo": [
            {"links": {"bucket": "https://z/bucket", "html": "https://z/1"}},
            {},
        ],
        "osf": [
            {"data": {"id": "abc", "links": {"html": "https://osf.io/abc"}}},
            {"data": [{"links": {"upload": "https://files/up"}}]},
            {},
        ],
    }
    replies = scripted[target]
    project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
    rpk = capture_project(project, tmp_path / "my pkg.rpk")
    requests: list[Any] = []

    def _urlopen(req: Any, timeout: int = 0) -> io.BytesIO:
        if hasattr(req.data, "read"):
            req.body = req.data.read()
        requests.append(req)
        return io.BytesIO(json.dumps(replies[len(requests) - 1]).encode())

    monkeypatch.setattr(publish.urllib.request, "urlopen", _urlopen)
    publish.publish_package(rpk, to=target, token="tok")
    assert requests[-1].body == rpk.read_bytes()
    return requests


class TestPublishUploads:
    def test_zenodo_uploads_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        last = _publish(tmp_path, monkeypatch, "zenodo")[-1]
        assert (last.method, last.full_url) == ("PUT", "https://z/bucket/my%20pkg.rpk")

    def test_osf_uploads_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        last = _publish(tmp_path, monkeypatch, "osf")[-1]
        assert last.method == "PUT"
        assert last.full_url == "https://files/up?kind=file&name=my+pkg.rpk"

    def test_existing_citation_is_not_overwritten(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk")
        (tmp_path / "CITATION.cff").write_text("mine")
        written = publish.write_citation(rpk)
        assert written.name == "a.CITATION.cff"
        assert (tmp_path / "CITATION.cff").read_text() == "mine"


class _Page(io.BytesIO):
    def __init__(self, body: bytes, content_type: str = "text/csv") -> None:
        super().__init__(body)
        self.headers = {"Content-Type": content_type}


class TestDataSources:
    RECORD: ClassVar[dict[str, Any]] = {
        "files": [
            {"key": "a.csv", "links": {"self": "https://z/a"}},
            {"key": "b.csv", "links": {"self": "https://z/b"}},
        ]
    }

    def _serve(self, monkeypatch: pytest.MonkeyPatch, page: _Page) -> list[str]:
        urls: list[str] = []

        def _urlopen(url: str, timeout: int = 0) -> _Page:
            urls.append(url)
            page.seek(0)
            return page

        monkeypatch.setattr(data_mod.urllib.request, "urlopen", _urlopen)
        return urls

    @pytest.mark.parametrize(
        "source",
        [
            "doi:10.5281/zenodo.123",
            "https://doi.org/10.5281/zenodo.123",
            "https://zenodo.org/records/123",
            "zenodo:123",
            "zenodo:123/b.csv",
        ],
    )
    def test_zenodo_reference_resolves_to_the_file(
        self, monkeypatch: pytest.MonkeyPatch, source: str
    ) -> None:
        urls = self._serve(monkeypatch, _Page(json.dumps(self.RECORD).encode()))
        assert data_mod._resolve_url(source, "b.csv") == "https://z/b"
        assert urls == ["https://zenodo.org/api/records/123"]

    def test_zenodo_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._serve(monkeypatch, _Page(json.dumps(self.RECORD).encode()))
        with pytest.raises(DataFetchError, match="has no file 'c.csv'"):
            data_mod._resolve_url("zenodo:123", "c.csv")
        with pytest.raises(DataFetchError, match="Malformed"):
            data_mod._resolve_url("zenodo:x")
        self._serve(monkeypatch, _Page(b"not json"))
        with pytest.raises(DataFetchError, match="Cannot read"):
            data_mod._resolve_url("zenodo:123", "c.csv")

    def test_single_file_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        only = {"files": self.RECORD["files"][:1]}
        self._serve(monkeypatch, _Page(json.dumps(only).encode()))
        assert data_mod._resolve_url("zenodo:1", "renamed.csv") == "https://z/a"

    def test_landing_page_is_not_data(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._serve(monkeypatch, _Page(b"<html>", "text/html; charset=utf-8"))
        with pytest.raises(DataFetchError, match="web page"):
            data_mod._download_http("https://doi.org/10.1/x", tmp_path / "d.csv")

    def test_download_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*args: Any, **kwargs: Any) -> None:
            raise OSError("offline")

        monkeypatch.setattr(data_mod.urllib.request, "urlopen", _boom)
        with pytest.raises(DataFetchError, match="offline"):
            data_mod._download_http("https://x", tmp_path / "d.csv")

    @pytest.mark.parametrize("fetch", [False, True])
    def test_missing_dataset_is_announced(self, tmp_path: Path, fetch: bool) -> None:
        project = make_project(tmp_path, {"big.bin": "x" * 100}, [auto("s", "true")])
        rpk = capture_project(
            project, tmp_path / "a.rpk", exclude_data=True, data_threshold_mb=0.00005
        )
        rep = Reproducer(rpk, lite=True, fetch_data=fetch)
        rep.run()
        assert any("big.bin" in line for line in rep._report_lines)


class TestCaptureContents:
    def test_previous_package_is_not_nested(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        for name in ("out.rpk", "out.rpk"):
            rpk = capture_project(project, project / name)
        assert "project/out.rpk" not in zipfile.ZipFile(rpk).namelist()

    def test_ignored_inputs_are_included(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path,
            {"data/in.csv": "1", "tmp/x": "x", ".gitignore": "data/\ntmp/\n"},
            [
                auto("a", "true", inputs=["data/"], outputs=["tmp/"]),
                auto("b", "true", inputs=["tmp/"]),
            ],
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        names = zipfile.ZipFile(rpk).namelist()
        assert "project/data/in.csv" in names
        assert "project/tmp/x" not in names  # intermediate: regenerated

    def test_missing_input_warns(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        steps = [auto("a", "true", inputs=["nope.csv"])]
        project = make_project(tmp_path, {"a": "a"}, steps)
        capture_project(project, tmp_path / "a.rpk")
        assert "not in the package: nope.csv" in " ".join(
            capsys.readouterr().out.split()
        )

    def test_executable_bit_survives(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path, {"go.sh": "#!/bin/sh\necho ok > o\n"}, [auto("s", "./go.sh")]
        )
        (project / "go.sh").chmod(0o755)
        rpk = capture_project(project, tmp_path / "a.rpk")
        run_package(rpk, lite=True)

    def test_generated_lock_replaces_stale_one(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path, {"requirements.txt": "pytest\n", "requirements.lock": "# failed"}
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        assert validate_package(rpk).valid

    def test_duplicate_step_ids_rejected(self, tmp_path: Path) -> None:
        steps = [auto("s", "true"), auto("s", "false")]
        project = make_project(tmp_path, {"a": "a"}, steps)
        with pytest.raises(ValueError, match="Duplicate step id"):
            capture_project(project, tmp_path / "a.rpk")

    def test_manifest_must_be_a_mapping(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"repropack.yml": "- a\n- b\n"})
        with pytest.raises(ValueError, match="expected a mapping"):
            capture_project(project, tmp_path / "a.rpk")

    def test_custom_dockerfile_and_platform(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"docker/D": "FROM mine\n"})
        environment = {"custom_dockerfile": "docker/D", "platform": "linux/arm64"}
        (project / "repropack.yml").write_text(
            yaml.safe_dump({"environment": environment, "steps": [auto("s", "true")]})
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        assert zipfile.ZipFile(rpk).read("Dockerfile") == b"FROM mine\n"
        assert manifest_of(rpk).environment.platform == "linux/arm64"

    def test_custom_requirements(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"deps/paper.txt": "pytest\n"})
        spec = {"environment": {"python_requirements": "deps/paper.txt"}}
        (project / "repropack.yml").write_text(yaml.safe_dump(spec))
        rpk = capture_project(project, tmp_path / "a.rpk")
        assert b"pytest==" in zipfile.ZipFile(rpk).read("requirements.lock")
        (project / "deps/paper.txt").unlink()
        with pytest.raises(FileNotFoundError, match="python_requirements"):
            capture_project(project, tmp_path / "a.rpk")

    def test_numbered_scripts_run_in_numeric_order(self, tmp_path: Path) -> None:
        files = {"10_c.py": "", "2_b.sh": "", "01_prepare.py": "", "run_all.sh": ""}
        project = make_project(tmp_path, files)
        steps = manifest_of(capture_project(project, tmp_path / "a.rpk")).steps
        assert [s.command for s in steps] == [
            "python 01_prepare.py",
            "bash 2_b.sh",
            "python 10_c.py",
            "bash run_all.sh",
        ]

    def test_entry_point_fallback_and_quoting(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"main.py": "", "my fig.R": ""})
        steps = manifest_of(capture_project(project, tmp_path / "a.rpk")).steps
        assert [s.command for s in steps] == ["python main.py", "Rscript 'my fig.R'"]

    def test_only_default_make_goal(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"Makefile": "all: x\nx:\n\ttrue\nclean:\n"})
        steps = manifest_of(capture_project(project, tmp_path / "a.rpk")).steps
        assert [s.command for s in steps] == ["make all"]

    def test_pre_1980_epoch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SOURCE_DATE_EPOCH", "0")
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        assert capture_project(project, tmp_path / "a.rpk").exists()

    def test_gitignore_semantics(self, tmp_path: Path) -> None:
        make_project(
            tmp_path,
            {
                "build/x": "",
                "src/build/y": "",
                "env39/pyvenv.cfg": "",
                "env39/lib/z.py": "",
                ".gitignore": "/build/\n",
            },
        )
        files = list_project_files(tmp_path / "proj")
        assert files == [".gitignore", "src/build/y"]


class TestContainers:
    def test_single_copy_layer(self) -> None:
        files = [f"f{i}.txt" for i in range(500)]
        text = generate_dockerfile(EnvironmentSpec(base_image=IMAGE), "/w", files)
        assert text.count("COPY") == 1

    def test_dependencies_live_outside_the_mount(self) -> None:
        env = EnvironmentSpec(
            base_image=IMAGE,
            conda_environment="e.yml",
            r_renv="renv.lock",
            julia_project="Project.toml",
        )
        text = generate_dockerfile(env)
        assert "library='/opt/repropack/r-library'" in text
        assert 'JULIA_DEPOT_PATH="/opt/repropack/julia:"' in text
        assert "conda env create -p /opt/repropack/conda" in text
        assert "Manifest.toml" not in text  # optional: only copied when present

    def test_official_images_skip_language_install(self) -> None:
        julia = EnvironmentSpec(base_image="julia:1.10.4", julia_project="P.toml")
        rlang = EnvironmentSpec(base_image="rocker/r-ver:4.3.0", r_renv="renv.lock")
        for env in (julia, rlang):
            commands = [c for b in install_plan(env, "/w", False) for c in b.commands]
            assert not any("apt-get" in c for c in commands)

    def test_docker_run_maps_user_and_network(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = record_commands(monkeypatch)
        rep = Reproducer(tmp_path / "x.rpk", offline=True)
        rep._run_step_in_docker(Step(**auto("s", "true")), "img", tmp_path)
        command = " ".join(calls[0])
        assert f"--user {os.getuid()}:{os.getgid()}" in command
        assert "--network none" in command

    def test_offline_needs_docker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk", container="both")
        with pytest.raises(RuntimeError, match="only supported with Docker"):
            run_package(rpk, lite=True, offline=True)
        monkeypatch.setattr(
            "repropack.core.run.shutil.which",
            lambda cmd: None if cmd == "docker" else f"/bin/{cmd}",
        )
        with pytest.raises(RuntimeError, match="only supported with Docker"):
            run_package(rpk, offline=True)

    def test_image_tag_is_always_valid(self) -> None:
        assert slugify("My Experiment (v2)") == "my-experiment-v2"
        assert slugify("¡¡!!") == "experiment"

    def test_digest_prefers_index_and_skips_other_registries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = {"digest": "sha256:index", "images": [{"digest": "sha256:s390x"}]}
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda *a, **k: io.BytesIO(json.dumps(body).encode()),
        )
        assert _inspect_via_registry_api("python:3.12") == "python:3.12@sha256:index"
        assert _inspect_via_registry_api("ghcr.io/a/b:1") is None
        assert _inspect_via_registry_api("localhost:5000/b") is None


class TestProvenanceLinks:
    def _graph(self, tmp_path: Path) -> ProvenanceGraph:
        project = make_project(
            tmp_path,
            {"raw-1.csv": "", "raw_1.csv": ""},
            [
                auto("a", "true", inputs=["raw-1.csv"], outputs=["clean/"]),
                auto("b", "true", inputs=["clean/x.csv"]),
            ],
        )
        manifest = manifest_of(capture_project(project, tmp_path / "a.rpk"))
        manifest.metadata.authors = ["Ana"]
        graph = ProvenanceGraph()
        graph.build_from_manifest(manifest, manifest.file_hashes)
        return graph

    def test_lineage_is_connected(self, tmp_path: Path) -> None:
        nx_graph = self._graph(tmp_path).build_nx_graph()
        derived = {
            (u, v)
            for u, v, d in nx_graph.edges(data=True)
            if d["relation"] == "wasDerivedFrom"
        }
        assert ("input_b_clean_x_csv", "output_a_clean_") in derived
        assert ("input_a_raw_1_csv", "file_raw_1_csv") in derived
        assert ("manifest", "author_0") in nx_graph.edges

    def test_similar_paths_do_not_collapse(self, tmp_path: Path) -> None:
        mermaid = self._graph(tmp_path).to_mermaid()
        assert "📄 raw-1.csv" in mermaid
        assert "📄 raw_1.csv" in mermaid
        assert "output_a_clean_" in mermaid


class TestCli:
    def test_run_output_option(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"train.py": "open('m','w').write('1')"})
        rpk, out = tmp_path / "a.rpk", tmp_path / "res"
        runner = CliRunner()
        args = ["capture", "-p", str(project), "-o", str(rpk), "--record"]
        assert runner.invoke(app, args).exit_code == 0
        args = ["run", str(rpk), "--lite", "--strict", "-o", str(out)]
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert (out / "m").read_text() == "1"

    def test_errors_keep_brackets(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path, {"a": "a"}, [auto("s", "echo '[red]x'; exit 1")]
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        result = CliRunner().invoke(app, ["run", str(rpk), "--lite"])
        assert result.exit_code == 1
        assert "[red]x" in result.output

    def test_interrupted_step_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk")

        def _interrupt(*args: Any, **kwargs: Any) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr("repropack.core.run.stream_command", _interrupt)
        with pytest.raises(KeyboardInterrupt):
            run_package(rpk, lite=True, report=tmp_path / "r.json")
        assert json.loads((tmp_path / "r.json").read_text())["status"] == "failed"


def test_module_runs_from_a_clean_interpreter() -> None:
    """Every runtime import must be a declared dependency, not a dev leftover."""
    code = "import repropack.cli, sys; sys.exit('docker' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


class TestSmallPromises:
    """Behaviours users rely on that no pipeline test above exercises."""

    def test_doctor_notices_a_stopped_daemon(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from repropack.core import doctor

        monkeypatch.setattr(doctor.shutil, "which", lambda cmd: f"/bin/{cmd}")
        monkeypatch.setattr(doctor, "docker_running", lambda: False)
        docker = doctor.diagnose()[0]
        assert not docker.ok
        assert "daemon is not running" in docker.detail

    def test_cosign_keyless_verification(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from repropack.core import sign

        calls: list[list[str]] = []
        monkeypatch.setattr(sign, "cosign_available", lambda: True)
        monkeypatch.setattr(sign.subprocess, "run", lambda cmd, **k: calls.append(cmd))
        rpk = tmp_path / "a.rpk"
        assert sign.verify_with_cosign(
            rpk, rpk, identity="me@x.org", issuer="https://i"
        )
        assert "--certificate-identity" in calls[0]

    def test_editable_lock_warns(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        rpk = capture_project(project, tmp_path / "a.rpk")
        manifest = manifest_of(rpk)
        manifest.environment.python_requirements = "requirements.lock"
        rewrite(rpk, "repropack.yml", manifest.to_yaml().encode())
        rewrite(rpk, "requirements.lock", b"-e .\n")
        assert any("editable" in w for w in validate_package(rpk).warnings)

    def test_apptainer_copies_hostile_names(self) -> None:
        """%files would split names on spaces and expand brackets as globs."""
        from repropack.core.apptainer_generator import generate_apptainer_def

        text = generate_apptainer_def(
            EnvironmentSpec(base_image=IMAGE), project_files=["a b.txt", "c[1].txt"]
        )
        assert text.split("%files\n")[1].split("\n\n")[0] == "    . /workspace"

    def test_apptainer_hides_the_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = record_commands(monkeypatch)
        rep = Reproducer(tmp_path / "x.rpk")
        rep._sif_path = tmp_path / "x.sif"
        project = tmp_path / "pkg/project"
        project.mkdir(parents=True)
        rep._run_step_in_apptainer(Step(**auto("s", "true")), project)
        assert "--cleanenv" in calls[0]
        home = calls[0][calls[0].index("--home") + 1]
        assert home == f"{(tmp_path / 'pkg/home').resolve()}:/home/repro"

    def test_dockerignore_cannot_break_the_build(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("repropack.core.run.shutil.which", lambda cmd: cmd)
        monkeypatch.setattr("repropack.core.run.subprocess.run", lambda *a, **k: None)
        (tmp_path / "Dockerfile").write_text("FROM x\n")
        Reproducer(tmp_path / "x.rpk")._build_docker(
            tmp_path / "Dockerfile", tmp_path, "img"
        )
        # BuildKit prefers <Dockerfile>.dockerignore, but only if it has content.
        assert (tmp_path / "Dockerfile.dockerignore").read_text().startswith("#")

    @pytest.mark.parametrize(
        ("image", "repository"),
        [
            ("python:3.12@sha256:a", "python"),
            ("ghcr.io/a/b@sha256:a", "ghcr.io/a/b"),
            ("localhost:5000/julia:1", "localhost:5000/julia"),
            ("localhost:5000/julia", "localhost:5000/julia"),
            ("r-base", "r-base"),
        ],
    )
    def test_image_repository(self, image: str, repository: str) -> None:
        from repropack.core.install_plan import image_repository

        assert image_repository(image) == repository

    def test_src_layout_is_importable(self, tmp_path: Path) -> None:
        text = generate_dockerfile(
            EnvironmentSpec(base_image=IMAGE), "/w", ["src/a.py"]
        )
        assert 'PYTHONPATH="/w:/w/src"' in text
        project = make_project(
            tmp_path,
            {"src/mypkg.py": "X = 1\n"},
            [auto("s", "python -c 'import mypkg'")],
        )
        run_package(capture_project(project, tmp_path / "a.rpk"), lite=True)

    def test_host_environment_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from repropack.core.run import host_environment

        monkeypatch.setenv("PYTHONPATH", "/mine")
        monkeypatch.setattr("repropack.core.run.shutil.which", lambda cmd: None)
        env = host_environment(tmp_path)
        assert env["PYTHONPATH"].endswith("/mine")
        assert env["PATH"].endswith(str(Path(sys.executable).parent))

    def test_whole_project_as_output_is_never_cleared(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path, {"keep.txt": "k"}, [auto("s", "cat keep.txt", outputs=["./"])]
        )
        run_package(capture_project(project, tmp_path / "a.rpk"), lite=True)

    def test_directories_inside_archives(self, tmp_path: Path) -> None:
        rpk = tmp_path / "a.zip"
        with zipfile.ZipFile(rpk, "w") as zf:
            zf.writestr("empty/", "")
        extract_archive(rpk, tmp_path / "o")
        assert (tmp_path / "o/empty").is_dir()

    def test_vcs_dependency_brings_git(self, tmp_path: Path) -> None:
        project = make_project(
            tmp_path, {"requirements.lock": "lab @ git+https://g/lab@abc\n"}
        )
        rpk = capture_project(project, tmp_path / "a.rpk")
        assert manifest_of(rpk).environment.system_packages == ["git"]

    def test_mixed_and_unfrozen_languages_warn(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        files = {
            "main.py": "",
            "renv.lock": '{"R": {"Version": "4.3.0"}}',
            "Project.toml": '[deps]\nCSV = "x"\n',
        }
        capture_project(make_project(tmp_path, files), tmp_path / "a.rpk")
        out = " ".join(capsys.readouterr().out.split())
        assert "R is installed from the distribution" in out
        assert "without Manifest.toml" in out

    def test_unresolved_digest_warns(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(
            "repropack.core.capture.get_base_image_digest",
            lambda image, platform: image,
        )
        environment = tmp_path / "proj/environment.yml"
        make_project(tmp_path, {"n.ipynb": "{}", "environment.yml": "name: x"})
        assert environment.exists()
        capture_project(tmp_path / "proj", tmp_path / "a.rpk")
        out = " ".join(capsys.readouterr().out.split())
        assert "the image is not frozen" in out
        assert "need 'nbclient'" in out

    def test_numbered_scripts_are_not_inferred_twice(self, tmp_path: Path) -> None:
        files = {"01_a.R": "", "02_b.jl": "", "03_c.sh": "", "01_prepare.py": ""}
        project = make_project(tmp_path, files)
        steps = manifest_of(capture_project(project, tmp_path / "a.rpk")).steps
        assert len(steps) == 4

    def test_declared_notebook_step_gets_a_runner(self, tmp_path: Path) -> None:
        steps = [auto("s", "jupyter execute n.ipynb")]
        project = make_project(tmp_path, {"n.ipynb": "{}"}, steps)
        lock = zipfile.ZipFile(capture_project(project, tmp_path / "a.rpk"))
        assert b"nbclient" in lock.read("requirements.lock")

    def test_lite_ignores_foreign_requirements(self, tmp_path: Path) -> None:
        lock = "x==1; sys_platform == 'nope'\nnot a req\nlab @ git+https://g/lab\n"
        project = make_project(tmp_path, {"requirements.lock": lock, "main.py": ""})
        rep = Reproducer(capture_project(project, tmp_path / "a.rpk"), lite=True)
        rep.run()
        assert not any("mismatch(es)" in line for line in rep._report_lines)

    def test_citation_records_the_repository(self) -> None:
        manifest = ReproPackManifest.model_validate(
            {
                "metadata": {
                    "name": "n",
                    "authors": ["Ana (0000-0002-1825-0097)"],
                    "git": {"commit": "abc", "remote": "https://github.com/a/b"},
                },
                "environment": {"base_image": IMAGE},
            }
        )
        cff = yaml.safe_load(publish.generate_citation_cff(manifest))
        assert cff["repository-code"] == "https://github.com/a/b"
        assert "version" not in cff  # the format version is not the work's version

    @pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
    def test_docker_running(
        self, monkeypatch: pytest.MonkeyPatch, code: int, expected: bool
    ) -> None:
        from repropack.core import doctor

        def _run(*args: Any, **kwargs: Any) -> Any:
            return subprocess.CompletedProcess([], code)

        def _missing(*args: Any, **kwargs: Any) -> Any:
            raise FileNotFoundError

        monkeypatch.setattr(doctor.subprocess, "run", _run)
        assert doctor.docker_running() is expected
        monkeypatch.setattr(doctor.subprocess, "run", _missing)
        assert doctor.docker_running() is False

    def test_diff_shows_environment_changes(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, {"a": "a"}, [auto("s", "true")])
        for name, platform in (("a", "linux/amd64"), ("b", "linux/arm64")):
            capture_project(project, tmp_path / f"{name}.rpk", platform=platform)
        args = ["diff", str(tmp_path / "a.rpk"), str(tmp_path / "b.rpk")]
        output = CliRunner().invoke(app, args).output
        assert "platform: linux/amd64 → linux/arm64" in output

    def test_zenodo_credits_orcid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent: list[Any] = []

        def _api(method: str, url: str, token: str, **body: Any) -> dict[str, Any]:
            sent.append(body)
            return {"links": {"bucket": "https://b"}}

        monkeypatch.setattr(publish, "_api", _api)
        project = make_project(tmp_path, {"a": "a"})
        spec = {
            "metadata": {"authors": ["Ana (0000-0002-1825-0097)"]},
            "steps": [auto("s", "true")],
        }
        (project / "repropack.yml").write_text(yaml.safe_dump(spec))
        publish._zenodo_deposit(capture_project(project, tmp_path / "a.rpk"), "tok")
        creators = sent[0]["payload"]["metadata"]["creators"]
        assert creators == [{"name": "Ana", "orcid": "0000-0002-1825-0097"}]

    def test_lite_reports_version_drift(self, tmp_path: Path) -> None:
        lock = {"requirements.lock": "pytest==0.0.1\n", "main.py": ""}
        rpk = capture_project(make_project(tmp_path, lock), tmp_path / "a.rpk")
        rep = Reproducer(rpk, lite=True)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("repropack.core.run.shutil.which", lambda cmd: None)
            rep.run()
        assert any("expected 0.0.1, host has" in x for x in rep._report_lines)

    def test_conda_runtimes_satisfy_validation(self, tmp_path: Path) -> None:
        environment = "name: x\ndependencies: [r-base=4.3]\n"
        files = {"environment.yml": environment, "fit.R": ""}
        rpk = capture_project(make_project(tmp_path, files), tmp_path / "a.rpk")
        assert not any("Steps require R" in w for w in validate_package(rpk).warnings)
