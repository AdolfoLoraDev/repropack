"""Logic for reproducing a .rpk package.

Provides the :class:`Reproducer` which handles the full reproduction
pipeline: unpack → validate → build → execute → report.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import parse as parse_version
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm
from rich.text import Text

from repropack.core.data import missing_datasets
from repropack.core.doctor import docker_running
from repropack.core.manifest import (
    FORMAT_VERSION,
    ReproPackManifest,
    Step,
    StepType,
    topological_order,
)
from repropack.utils.files import (
    extract_archive,
    files_under,
    is_under,
    safe_join,
    sha256_file,
    slugify,
)
from repropack.utils.ignore import list_project_files
from repropack.utils.lockfiles import installed_distributions, read_requirements

console = Console()

_ERROR_TAIL_LINES = 40


def stream_command(
    cmd: list[str] | str,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run a command echoing its output live.

    Args:
        cmd: Argument list, or a string to run through the shell.
        cwd: Working directory.
        env: Full environment for the child process.

    Returns:
        The exit code and the last lines of combined stdout/stderr.
    """
    tail: deque[str] = deque(maxlen=_ERROR_TAIL_LINES)
    with subprocess.Popen(
        cmd,
        shell=isinstance(cmd, str),
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            tail.append(line)
            console.out(line, end="", highlight=False)
    return proc.returncode, "".join(tail)


def host_environment(project_dir: Path, python: str | None = None) -> dict[str, str]:
    """Build the environment for steps executed on the host.

    Args:
        project_dir: Directory the steps run in.
        python: Interpreter whose directory should come first in ``PATH``.
    """
    env = dict(os.environ)
    paths = [env.get("PATH", "")]
    if python is not None:
        paths.insert(0, str(Path(python).parent))
    elif shutil.which("python") is None:
        paths.append(str(Path(sys.executable).parent))
    pythonpath = [str(project_dir)]
    if (project_dir / "src").is_dir():
        pythonpath.append(str(project_dir / "src"))
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env.update(
        PATH=os.pathsep.join(filter(None, paths)),
        PYTHONPATH=os.pathsep.join(pythonpath),
        PYTHONHASHSEED="0",
        PYTHONDONTWRITEBYTECODE="1",
        TZ="UTC",
    )
    return env


def clear_outputs(steps: list[Step], project_dir: Path) -> None:
    """Delete packaged copies of the files that ``steps`` must regenerate.

    Without this, a step that silently writes nothing would "reproduce" the
    result shipped inside the package. Files a step also declares as input are
    modified in place, so they are kept unless an earlier step creates them.
    Parent directories are created so scripts can write straight away.
    """
    produced: list[str] = []
    for step in steps:
        if step.type != StepType.AUTOMATIC:
            continue
        for out in step.outputs:
            target = safe_join(project_dir, out)
            if target.resolve() == project_dir.resolve():
                continue
            in_place = any(is_under(out, i) and is_under(i, out) for i in step.inputs)
            if not in_place or any(is_under(out, prev) for prev in produced):
                for rel in files_under(project_dir, out):
                    (project_dir / rel).unlink()
            directory = target if out.endswith("/") else target.parent
            if not directory.exists():
                directory.mkdir(parents=True)
        produced += step.outputs


def _snapshot(project_dir: Path) -> dict[str, tuple[int, int]]:
    """Map each project file to (mtime, size) to detect what a step writes."""
    snapshot = {}
    for rel in list_project_files(project_dir, use_ignore_files=False):
        stat = (project_dir / rel).stat()
        snapshot[rel] = (stat.st_mtime_ns, stat.st_size)
    return snapshot


def _changed(
    before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]
) -> list[str]:
    return sorted(rel for rel, stat in after.items() if before.get(rel) != stat)


def record_steps(
    manifest: ReproPackManifest, project_dir: Path, python: str | None = None
) -> dict[str, str]:
    """Run the automatic steps on the host and hash the files they produce.

    Steps without declared ``outputs`` get them filled in from what they wrote.

    Args:
        manifest: Manifest whose steps are executed (updated in place).
        project_dir: Scratch copy of the project.
        python: Interpreter to expose as ``python``.

    Returns:
        Mapping of output path to SHA256.

    Raises:
        RuntimeError: If a step fails or does not write a declared output.
    """
    steps = [
        s for s in topological_order(manifest.steps) if s.type == StepType.AUTOMATIC
    ]
    clear_outputs(steps, project_dir)
    env = host_environment(project_dir, python)
    for step in steps:
        assert step.command is not None  # guaranteed by the Step model
        console.print("[bold]▶[/bold]", step.id)
        before = _snapshot(project_dir)
        code, tail = stream_command(step.command, cwd=project_dir, env=env)
        if code != 0:
            raise RuntimeError(
                f"Step {step.id} failed with code {code} while recording:\n{tail}"
            )
        if not step.outputs:
            step.outputs = _changed(before, _snapshot(project_dir))
        absent = [o for o in step.outputs if not (project_dir / o).exists()]
        if absent:
            raise RuntimeError(
                f"Step {step.id} did not write its declared outputs: "
                + ", ".join(absent)
            )
    return {
        rel: sha256_file(project_dir / rel)
        for step in steps
        for out in step.outputs
        for rel in files_under(project_dir, out)
    }


class Reproducer:
    """Reproduces a ReproPack ``.rpk`` package.

    The pipeline is:

    1. **Unpack** the ``.rpk`` into a temporary directory.
    2. **Validate** manifest schema and file hashes.
    3. **Build** the Docker image (or skip in ``--lite`` mode).
    4. **Execute** steps in order (automatic in container/host, manual with
       interactive prompts).
    5. **Report** a summary of the reproduction.
    """

    def __init__(
        self,
        rpk_path: Path,
        tag: str | None = None,
        skip_manual: bool = False,
        lite: bool = False,
        no_cache: bool = False,
        strict: bool = False,
        container: str = "auto",
        profile: bool = False,
        fetch_data: bool = False,
        report: Path | None = None,
        only: list[str] | None = None,
        from_step: str | None = None,
        output_dir: Path | None = None,
        offline: bool = False,
    ) -> None:
        """Initialize the reproducer.

        Args:
            rpk_path: Path to the ``.rpk`` package.
            tag: Docker image tag (default: ``repropack/<name>:latest``).
            skip_manual: If ``True``, skip manual steps without prompting.
            lite: If ``True``, execute steps directly in the host environment
                without Docker.
            no_cache: If ``True``, pass ``--no-cache`` to ``docker build``.
            strict: If ``True``, re-hash declared step outputs after
                reproduction and fail if any differ from the capture-time
                hashes stored in the manifest.
            container: Container backend: ``auto`` (prefer Docker, fall back to
                Apptainer), ``docker`` or ``apptainer``.
            profile: If ``True``, record per-step duration and write a
                ``reproduction-profile.json`` next to the package.
            fetch_data: If ``True``, download external datasets declared in
                ``data_manifest.json`` before running steps.
            report: If set, write a structured ``run-report.json`` here.
            only: Run only these step ids (mutually exclusive with ``from_step``).
            from_step: Run from this step id onwards in dependency order.
            output_dir: Copy every file written by the steps here (must be
                empty or absent). Without it, results are discarded.
            offline: Run the steps without network access (Docker only).
        """
        if only and from_step:
            raise ValueError("Use only one of 'only' or 'from_step', not both")
        self.rpk_path = rpk_path.resolve()
        self.tag = tag
        self.skip_manual = skip_manual
        self.lite = lite
        self.no_cache = no_cache
        self.strict = strict
        self.container = container
        self.profile = profile
        self.fetch_data = fetch_data
        self.report = report
        self.only = only
        self.from_step = from_step
        self.output_dir = output_dir
        self.offline = offline
        self._backend = "lite" if lite else container
        self._platform = "linux/amd64"
        self._sif_path: Path | None = None
        self._report_lines: list[str] = []
        self._profile: list[dict[str, float | str]] = []
        self._step_records: list[dict[str, Any]] = []
        self._strict_result: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Execute the full reproduction pipeline.

        Raises:
            RuntimeError: If building, a step, or the strict check fails, or
                the user aborts. Reports and results produced so far are still
                written.
        """
        if not self.rpk_path.exists():
            raise FileNotFoundError(f"Package not found: {self.rpk_path}")
        if self.offline and (self.lite or self.container == "apptainer"):
            raise RuntimeError("--offline is only supported with Docker")
        target = self.output_dir
        if target and target.exists() and (target.is_file() or any(target.iterdir())):
            raise RuntimeError(f"Results directory is not empty: {target}")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            extract_dir = Path(tmpdir) / "extracted"
            self._unpack(extract_dir)
            manifest = self._validate_package(extract_dir)
            slug = slugify(manifest.metadata.name)
            image_tag = self.tag or f"repropack/{slug}:latest"
            self._platform = manifest.environment.platform
            project_dir = extract_dir / "project"
            project_dir.mkdir(exist_ok=True)
            steps = self._select_steps(topological_order(manifest.steps))

            self._prepare_data(extract_dir, project_dir)
            self._prepare_backend(manifest, extract_dir, project_dir, image_tag, slug)

            clear_outputs(steps, project_dir)
            before = _snapshot(project_dir)
            error: BaseException | None = None
            try:
                self._run_steps(manifest, project_dir, image_tag)
                if self.strict:
                    self._verify_outputs(manifest, project_dir)
            except BaseException as exc:
                error = exc
                raise
            finally:
                self._export_results(
                    project_dir, _changed(before, _snapshot(project_dir))
                )
                if self.profile:
                    self._write_profile()
                self._write_run_report(error)
            console.print("[bold green]✔ Reproduction completed.[/bold green]")
            self._generate_report(manifest)

    # ------------------------------------------------------------------
    # Pipeline steps
    # ------------------------------------------------------------------

    def _prepare_data(self, extract_dir: Path, project_dir: Path) -> None:
        """Fetch external datasets, or warn about the ones that are absent."""
        if self.fetch_data:
            self._fetch_external_data(extract_dir, project_dir)
        data_manifest = extract_dir / "data_manifest.json"
        if not data_manifest.exists():
            return
        absent = missing_datasets(
            json.loads(data_manifest.read_text(encoding="utf-8")), project_dir
        )
        if absent:
            hint = (
                "they have no public source; ask the author"
                if self.fetch_data
                else "use --fetch-data"
            )
            self._warn(f"External datasets missing ({hint}): {', '.join(absent)}")

    def _prepare_backend(
        self,
        manifest: ReproPackManifest,
        extract_dir: Path,
        project_dir: Path,
        image_tag: str,
        slug: str,
    ) -> None:
        """Build the container image, or check the host in lite mode."""
        if self.lite:
            console.print(
                "[bold yellow]Lite mode:[/bold yellow] "
                "Skipping Docker, executing directly in host environment"
            )
            self._report_lines.append("Mode: lite (no container)")
            self._check_lite_environment(manifest, extract_dir)
            return
        self._backend = self._select_backend(extract_dir)
        if self._backend == "docker":
            self._build_docker(extract_dir / "Dockerfile", project_dir, image_tag)
        elif self.offline:
            raise RuntimeError("--offline is only supported with Docker")
        else:
            self._sif_path = self._build_apptainer(
                extract_dir / "apptainer.def", project_dir, slug
            )

    def _warn(self, message: str) -> None:
        """Print a warning and keep it for the reports."""
        console.print("[yellow]⚠[/yellow]", Text(message))
        self._report_lines.append(f"Warning: {message}")

    def _export_results(self, project_dir: Path, changed: list[str]) -> None:
        """Copy every file the steps wrote to ``output_dir``."""
        if self.output_dir is None:
            if changed:
                console.print(
                    f"[dim]{len(changed)} result file(s) discarded; "
                    "use --output DIR to keep them[/dim]"
                )
            return
        self.output_dir.mkdir(parents=True, exist_ok=True)
        for rel in changed:
            target = self.output_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project_dir / rel, target)
        console.print(
            f"[green]✔ {len(changed)} result file(s) saved to[/green]",
            Text(str(self.output_dir)),
        )
        self._report_lines.append(f"Results: {len(changed)} file(s)")

    def _unpack(self, extract_dir: Path) -> None:
        """Extract the ``.rpk`` ZIP archive safely."""
        console.print(f"[bold]Unpacking[/bold] {self.rpk_path.name}...")
        extract_archive(self.rpk_path, extract_dir)
        console.print("[green]✔ Unpacked[/green]")

    def _validate_package(self, extract_dir: Path) -> ReproPackManifest:
        """Validate the package structure, manifest schema and file hashes.

        Args:
            extract_dir: Root of the extracted package.

        Returns:
            The validated manifest.

        Raises:
            ValueError: If the package is malformed, was written by a newer
                ReproPack, or hashes do not match.
        """
        manifest_path = extract_dir / "repropack.yml"
        if not manifest_path.exists():
            raise ValueError("Package does not contain repropack.yml")

        manifest = ReproPackManifest.from_file(manifest_path)
        if parse_version(manifest.repropack_version) > parse_version(FORMAT_VERSION):
            raise ValueError(
                f"Package format {manifest.repropack_version} is newer than "
                f"supported {FORMAT_VERSION}; upgrade ReproPack."
            )

        expected = {f"project/{k}": v for k, v in manifest.file_hashes.items()}
        expected.update(manifest.artifact_hashes)
        for rel_path, expected_hash in expected.items():
            file_path = safe_join(extract_dir, rel_path)
            if not file_path.exists():
                raise ValueError(f"Hash validation failed: missing file {rel_path}")
            actual_hash = sha256_file(file_path)
            if actual_hash != expected_hash:
                raise ValueError(
                    f"Hash mismatch for {rel_path}: "
                    f"expected {expected_hash}, got {actual_hash}"
                )
        if expected:
            console.print(f"[green]✔ Hashes validated:[/green] {len(expected)} files")
        return manifest

    def _fetch_external_data(self, extract_dir: Path, project_dir: Path) -> None:
        """Download external datasets declared in ``data_manifest.json``.

        Args:
            extract_dir: Root of the extracted package.
            project_dir: ``project/`` directory datasets are downloaded into.
        """
        dm_path = extract_dir / "data_manifest.json"
        if not dm_path.exists():
            console.print(
                "[yellow]--fetch-data:[/yellow] no data_manifest.json; "
                "nothing to fetch."
            )
            return

        from repropack.core.data import fetch_datasets

        manifest = json.loads(dm_path.read_text(encoding="utf-8"))
        console.print("[bold]Fetching external datasets...[/bold]")
        fetched = fetch_datasets(manifest, project_dir)
        console.print(f"[green]✔ Fetched {len(fetched)} dataset(s)[/green]")
        self._report_lines.append(f"Fetched {len(fetched)} external dataset(s)")

    def _select_backend(self, extract_dir: Path) -> str:
        """Choose the container backend based on availability and the package.

        Args:
            extract_dir: Root of the extracted package.

        Returns:
            ``"docker"`` or ``"apptainer"``.

        Raises:
            RuntimeError: If the requested (or any) backend is unavailable.
        """
        docker_ok = shutil.which("docker") is not None
        apptainer_ok = (
            shutil.which("apptainer") is not None
            or shutil.which("singularity") is not None
        )
        has_def = (extract_dir / "apptainer.def").exists()

        if self.container == "docker":
            if not docker_ok:
                raise RuntimeError(
                    "Docker is not installed or not in PATH. "
                    "Use --lite to run without containers."
                )
            return "docker"

        if self.container == "apptainer":
            if not apptainer_ok:
                raise RuntimeError(
                    "Apptainer/Singularity is not installed or not in PATH. "
                    "Use --lite to run without containers."
                )
            if not has_def:
                raise RuntimeError(
                    "Package has no apptainer.def; recapture with "
                    "--container apptainer."
                )
            return "apptainer"

        # auto: prefer Docker, fall back to Apptainer on HPC clusters
        if docker_ok:
            return "docker"
        if apptainer_ok and has_def:
            console.print(
                "[bold cyan]Docker unavailable;[/bold cyan] "
                "using Apptainer/Singularity."
            )
            return "apptainer"
        raise RuntimeError(
            "Docker is not installed or not in PATH, and no Apptainer fallback "
            "is available. Use --lite to run without containers."
        )

    def _build_apptainer(
        self,
        def_path: Path,
        build_context: Path,
        name: str,
    ) -> Path:
        """Build an Apptainer ``.sif`` image from the package definition.

        Args:
            def_path: Path to ``apptainer.def``.
            build_context: Project directory; ``%files`` paths resolve here.
            name: Experiment name (used for the ``.sif`` filename).

        Returns:
            Path to the built ``.sif`` image.

        Raises:
            RuntimeError: If the build fails.
        """
        binary = "apptainer" if shutil.which("apptainer") else "singularity"
        sif_path = build_context.parent / f"{slugify(name)}.sif"
        console.print(f"[bold]Building Apptainer image[/bold] {sif_path.name}...")
        cmd = [
            binary,
            "build",
            "--fakeroot",
            str(sif_path),
            str(def_path),
        ]
        try:
            subprocess.run(cmd, check=True, cwd=str(build_context))
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"Error building Apptainer image: {exc}") from exc

        self._report_lines.append(f"Apptainer image: {sif_path.name}")
        console.print(f"[green]✔ Image built:[/green] {sif_path.name}")
        return sif_path

    def _build_docker(
        self,
        dockerfile_path: Path,
        build_context: Path,
        tag: str,
    ) -> None:
        """Build the Docker image from the package Dockerfile.

        Args:
            dockerfile_path: Path to the Dockerfile inside the extracted pkg.
            build_context: Path to the project directory (build context).
            tag: Image tag.

        Raises:
            RuntimeError: If Docker is unavailable or the build fails.
        """
        if not shutil.which("docker"):
            raise RuntimeError(
                "Docker is not installed or not in PATH. "
                "Use --lite to run without containers."
            )

        console.print(f"[bold]Building Docker image[/bold] {tag}...")
        # A .dockerignore shipped by the project could hide the lockfile. One
        # named after the Dockerfile takes precedence over it, unless empty.
        ignore = dockerfile_path.with_name(f"{dockerfile_path.name}.dockerignore")
        ignore.write_text("# The whole package is the build context\n")
        cmd: list[str] = [
            "docker",
            "build",
            f"--platform={self._platform}",
            "-t",
            tag,
            "-f",
            str(dockerfile_path),
            str(build_context),
        ]
        if self.no_cache:
            cmd.append("--no-cache")

        try:
            subprocess.run(cmd, check=True, capture_output=False)
        except subprocess.CalledProcessError as exc:
            hint = ""
            if not docker_running():
                hint = " (the Docker daemon is not running; start it or use --lite)"
            raise RuntimeError(f"Error building Docker image: {exc}{hint}") from exc

        self._report_lines.append(f"Docker image: {tag}")
        console.print(f"[green]✔ Image built:[/green] {tag}")

    def _run_steps(
        self,
        manifest: ReproPackManifest,
        project_dir: Path,
        image_tag: str,
    ) -> None:
        """Execute all reproduction steps in dependency order.

        Steps are topologically sorted by ``depends_on`` before execution and
        each step's declared inputs/outputs are checked against the working
        tree (missing ones are surfaced as warnings).

        Args:
            manifest: Validated manifest.
            project_dir: Path to the ``project/`` folder.
            image_tag: Docker image tag (ignored in lite mode).
        """
        for step in self._select_steps(topological_order(manifest.steps)):
            if step.type == StepType.AUTOMATIC:
                self._run_automatic_step(step, project_dir, image_tag)
            else:
                self._run_manual_step(step)

    def _run_automatic_step(
        self, step: Step, project_dir: Path, image_tag: str
    ) -> None:
        """Execute one automatic step and record how it went."""
        console.print("[bold]▶[/bold]", Text(step.id, style="cyan"))
        record: dict[str, Any] = {
            "id": step.id,
            "type": "automatic",
            "status": "failed",
            "missing_inputs": self._check_inputs(step, project_dir),
        }
        self._step_records.append(record)
        started = time.perf_counter()
        try:
            if self._backend == "lite":
                self._run_step_lite(step, project_dir)
            elif self._backend == "apptainer":
                self._run_step_in_apptainer(step, project_dir)
            else:
                self._run_step_in_docker(step, image_tag, project_dir)
        finally:
            record["seconds"] = round(time.perf_counter() - started, 4)
            if self.profile:
                self._profile.append({"step": step.id, "seconds": record["seconds"]})
        record["missing_outputs"] = self._check_outputs(step, project_dir)
        record["status"] = "completed"
        console.print(f"[green]✔[/green] {step.id} completed")
        self._report_lines.append(f"Step {step.id}: success")

    def _run_manual_step(self, step: Step) -> None:
        """Show a manual step and wait for confirmation (unless skipped)."""
        body = Text.assemble(
            ("Manual step: ", "bold yellow"),
            f"{step.id}\n{step.description or ''}\n",
            ("Instructions: ", "bold"),
            step.instructions or "N/A",
        )
        console.print(Panel(body, title="⚠️ Action required", border_style="yellow"))
        if step.outputs:
            console.print(
                "[dim]Declared affected files:[/dim]", ", ".join(step.outputs)
            )
        record: dict[str, Any] = {"id": step.id, "type": "manual"}
        self._step_records.append(record)
        if self.skip_manual:
            console.print("[yellow]Skipping manual step (--skip-manual)[/yellow]")
            self._report_lines.append(f"Step {step.id}: skipped (--skip-manual)")
            record["status"] = "skipped"
            return
        try:
            confirmed = Confirm.ask("Have you completed this manual step?")
        except EOFError as exc:
            record["status"] = "aborted"
            raise RuntimeError(
                f"Manual step '{step.id}' needs an interactive terminal; "
                "use --skip-manual to skip it"
            ) from exc
        if not confirmed:
            record["status"] = "aborted"
            raise RuntimeError(f"Reproduction stopped at manual step '{step.id}'")
        record["status"] = "completed"
        record["completed_at"] = datetime.now(timezone.utc).isoformat()
        self._report_lines.append(
            f"Step {step.id}: completed manually at {record['completed_at']}"
        )

    def _execute(
        self,
        step: Step,
        cmd: list[str] | str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        """Run a step's command, raising with the end of its log on failure."""
        code, tail = stream_command(cmd, cwd=cwd, env=env)
        if code != 0:
            raise RuntimeError(f"Step {step.id} failed with code {code}:\n{tail}")
        return tail

    def _run_step_in_docker(
        self,
        step: Step,
        image_tag: str,
        project_dir: Path,
    ) -> str:
        """Run an automatic step inside a Docker container.

        Args:
            step: Manifest step.
            image_tag: Docker image tag.
            project_dir: Project directory mounted as ``/workspace``.

        Returns:
            The end of the container's output.

        Raises:
            ValueError: If the step has no command.
            RuntimeError: If the container exits with non-zero code.
        """
        if not step.command:
            raise ValueError(f"Step {step.id} has no command defined")

        cmd: list[str] = ["docker", "run", "--rm", f"--platform={self._platform}"]
        if hasattr(os, "getuid"):
            # The bind mount belongs to the caller: any other user could not
            # write results into it, and root would leave root-owned files.
            cmd += ["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
        if self.offline:
            cmd += ["--network", "none"]
        cmd += ["-v", f"{project_dir.resolve()}:/workspace", "-w", "/workspace"]
        cmd += [image_tag, "sh", "-c", step.command]
        return self._execute(step, cmd)

    def _check_inputs(self, step: Step, project_dir: Path) -> list[str]:
        """Warn about declared step inputs missing before execution.

        Returns:
            The list of missing input paths.
        """
        missing: list[str] = []
        for inp in step.inputs:
            if not (project_dir / inp).exists():
                missing.append(inp)
                self._warn(f"Step {step.id}: missing input {inp}")
        return missing

    def _check_outputs(self, step: Step, project_dir: Path) -> list[str]:
        """Warn about declared step outputs not produced after execution.

        Returns:
            The list of missing output paths.
        """
        missing: list[str] = []
        for out in step.outputs:
            if not (project_dir / out).exists():
                missing.append(out)
                self._warn(f"Step {step.id}: output not produced {out}")
        return missing

    def _select_steps(self, ordered: list[Step]) -> list[Step]:
        """Apply ``--only`` / ``--from`` filtering to the ordered steps.

        Args:
            ordered: Steps in dependency order.

        Returns:
            The filtered subset to execute.

        Raises:
            RuntimeError: If a referenced step id does not exist.
        """
        ids = {s.id for s in ordered}
        if self.only:
            unknown = [sid for sid in self.only if sid not in ids]
            if unknown:
                raise RuntimeError(f"--only references unknown step(s): {unknown}")
            return [s for s in ordered if s.id in set(self.only)]
        if self.from_step:
            if self.from_step not in ids:
                raise RuntimeError(f"--from references unknown step '{self.from_step}'")
            start = next(i for i, s in enumerate(ordered) if s.id == self.from_step)
            return ordered[start:]
        return ordered

    def _write_run_report(self, error: BaseException | None = None) -> None:
        """Write a structured ``run-report.json`` describing the reproduction."""
        if self.report is None:
            return
        payload = {
            "package": self.rpk_path.name,
            "backend": self._backend,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "status": "failed" if error else "success",
            "error": str(error) if error else None,
            "steps": self._step_records,
            "strict": self._strict_result,
            "warnings": [
                line.removeprefix("Warning: ")
                for line in self._report_lines
                if line.startswith("Warning: ")
            ],
        }
        self.report.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        console.print(f"[green]✔ Run report written:[/green] {self.report}")

    def _run_step_in_apptainer(self, step: Step, project_dir: Path) -> str:
        """Run an automatic step inside an Apptainer container.

        Args:
            step: Manifest step.
            project_dir: Project directory bound to ``/workspace``.

        Returns:
            Captured stdout.

        Raises:
            ValueError: If the step has no command.
            RuntimeError: If the container exits with a non-zero code.
        """
        if not step.command:
            raise ValueError(f"Step {step.id} has no command defined")
        if self._sif_path is None:
            raise RuntimeError("Apptainer image was not built")

        binary = "apptainer" if shutil.which("apptainer") else "singularity"
        # By default the host's variables and home are visible inside, so
        # packages in ~/.local or settings in ~/.Rprofile would leak in.
        home = project_dir.resolve().parent / "home"
        home.mkdir(exist_ok=True)
        cmd = [
            binary,
            "exec",
            "--cleanenv",
            "--home",
            f"{home}:/home/repro",
            "--bind",
            f"{project_dir.resolve()}:/workspace",
            "--pwd",
            "/workspace",
            str(self._sif_path),
            "sh",
            "-c",
            step.command,
        ]
        return self._execute(step, cmd)

    def _run_step_lite(self, step: Step, project_dir: Path) -> str:
        """Run an automatic step directly in the host environment.

        Args:
            step: Manifest step.
            project_dir: Working directory for the subprocess.

        Returns:
            Captured stdout.

        Raises:
            ValueError: If the step has no command.
            RuntimeError: If the command exits with non-zero code.
        """
        if not step.command:
            raise ValueError(f"Step {step.id} has no command defined")

        return self._execute(
            step, step.command, cwd=project_dir, env=host_environment(project_dir)
        )

    def _verify_outputs(
        self,
        manifest: ReproPackManifest,
        project_dir: Path,
    ) -> None:
        """Compare what the steps just wrote with the expected hashes.

        Only steps that ran are checked. Strict mode never passes vacuously:
        an output that was not produced, or for which the package stores no
        expected hash, is a failure.

        Args:
            manifest: Validated manifest.
            project_dir: Path to the reproduced ``project/`` folder.

        Raises:
            RuntimeError: If anything differs or cannot be verified.
        """
        # Packages older than format 0.2 only have the captured file hashes.
        expected = manifest.output_hashes or manifest.file_hashes
        declared = [
            out
            for step in self._select_steps(topological_order(manifest.steps))
            if step.type == StepType.AUTOMATIC
            for out in step.outputs
        ]
        if not declared:
            self._strict_result = {"verified": 0, "problems": ["no declared outputs"]}
            raise RuntimeError(
                "Strict check failed: the package declares no step outputs, so "
                "nothing can be verified. Capture it again with --record, or "
                "declare outputs in repropack.yml"
            )

        problems: list[str] = []
        verified: set[str] = set()
        for out in declared:
            wanted = {rel: h for rel, h in expected.items() if is_under(rel, out)}
            if not wanted:
                problems.append(f"{out}: no expected hash stored in the package")
            for rel, digest in wanted.items():
                path = safe_join(project_dir, rel)
                if not path.exists():
                    problems.append(f"{rel}: missing after reproduction")
                    continue
                actual = sha256_file(path)
                if actual != digest:
                    problems.append(
                        f"{rel}: expected {digest[:12]}…, got {actual[:12]}…"
                    )
                else:
                    verified.add(rel)
            extra = set(files_under(project_dir, out)) - set(expected)
            if wanted and extra:
                self._warn(f"Files not present at capture: {', '.join(sorted(extra))}")

        self._strict_result = {"verified": len(verified), "problems": problems}
        if problems:
            self._report_lines.append("Strict: FAILED")
            raise RuntimeError(
                "Strict reproducibility check failed:\n  " + "\n  ".join(problems)
            )
        console.print(
            f"[bold green]✔ Strict check passed:[/bold green] "
            f"{len(verified)} output file(s) match capture-time hashes"
        )
        self._report_lines.append(f"Strict: {len(verified)} output(s) verified")

    def _check_lite_environment(
        self,
        manifest: ReproPackManifest,
        extract_dir: Path,
    ) -> None:
        """Warn when the host environment diverges from the captured lockfile.

        The interpreter inspected is the ``python`` the steps will run, which
        is not necessarily the one running ReproPack.

        Args:
            manifest: The package manifest.
            extract_dir: Root of the extracted package.
        """
        python = shutil.which("python") or sys.executable
        match = re.search(r"python:(\d+\.\d+)", manifest.environment.base_image)
        if match:
            code = "import sys; print('%d.%d' % sys.version_info[:2])"
            probe = subprocess.run([python, "-c", code], capture_output=True, text=True)
            have = probe.stdout.strip()
            if have != match.group(1):
                self._warn(
                    f"Python mismatch: package expects {match.group(1)}, "
                    f"host has {have or 'none'}"
                )

        if not manifest.environment.python_requirements:
            return
        lock = safe_join(extract_dir, manifest.environment.python_requirements)
        installed = installed_distributions(python, extract_dir)
        mismatches: list[str] = []
        marker_env = {k: str(v) for k, v in default_environment().items()}
        marker_env["extra"] = ""
        for line in read_requirements(lock):
            try:
                req = Requirement(line)
            except InvalidRequirement:
                continue
            pins = [s.version for s in req.specifier if s.operator == "=="]
            if not pins or (req.marker and not req.marker.evaluate(marker_env)):
                continue
            dist = installed.get(canonicalize_name(req.name))
            if dist is None:
                mismatches.append(f"{req.name}: expected {pins[0]}, not installed")
            elif not req.specifier.contains(dist["version"], prereleases=True):
                mismatches.append(
                    f"{req.name}: expected {pins[0]}, host has {dist['version']}"
                )
        if mismatches:
            shown = "; ".join(mismatches[:10])
            more = f"; ... and {len(mismatches) - 10} more" * (len(mismatches) > 10)
            self._warn(
                f"{len(mismatches)} package mismatch(es) vs lockfile: {shown}{more}"
            )

    def _write_profile(self) -> None:
        """Write per-step timing data next to the package as JSON."""
        total = round(sum(float(e["seconds"]) for e in self._profile), 4)
        payload = {
            "package": self.rpk_path.name,
            "backend": self._backend,
            "total_seconds": total,
            "steps": self._profile,
        }
        out = self.rpk_path.parent / "reproduction-profile.json"
        out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        console.print(f"[green]✔ Profile written:[/green] {out.name} ({total}s total)")
        self._report_lines.append(f"Profile: {total}s total → {out.name}")

    def _generate_report(self, manifest: ReproPackManifest) -> None:
        """Print a final reproduction report."""
        executed = sum(r["status"] == "completed" for r in self._step_records)
        console.print("")
        console.print(
            Panel(
                Text(
                    "\n".join(
                        [
                            f"Experiment: {manifest.metadata.name}",
                            f"Steps executed: {executed} of {len(manifest.steps)}",
                        ]
                        + self._report_lines
                    )
                ),
                title="Reproduction Report",
                border_style="green",
            )
        )


# ------------------------------------------------------------------
# Convenience wrapper (kept for backward compatibility with CLI)
# ------------------------------------------------------------------


def run_package(
    rpk_path: Path,
    tag: str | None = None,
    skip_manual: bool = False,
    lite: bool = False,
    no_cache: bool = False,
    strict: bool = False,
    container: str = "auto",
    profile: bool = False,
    fetch_data: bool = False,
    report: Path | None = None,
    only: list[str] | None = None,
    from_step: str | None = None,
    output_dir: Path | None = None,
    offline: bool = False,
) -> None:
    """Execute a reproducible ``.rpk`` package.

    Thin wrapper around :class:`Reproducer`.

    Args:
        rpk_path: Path to the ``.rpk`` file.
        tag: Docker image tag.
        skip_manual: Skip manual steps.
        lite: Run without Docker.
        no_cache: Disable Docker build cache.
        strict: Verify reproduced outputs against capture-time hashes.
        container: Container backend (``auto``, ``docker`` or ``apptainer``).
        profile: Record per-step timing to ``reproduction-profile.json``.
        fetch_data: Download external datasets before running.
        report: Write a structured ``run-report.json`` to this path.
        only: Run only these step ids.
        from_step: Run from this step id onwards.
        output_dir: Copy every file written by the steps to this directory.
        offline: Run the steps without network access (Docker only).
    """
    reproducer = Reproducer(
        rpk_path=rpk_path,
        tag=tag,
        skip_manual=skip_manual,
        lite=lite,
        no_cache=no_cache,
        strict=strict,
        container=container,
        profile=profile,
        fetch_data=fetch_data,
        report=report,
        only=only,
        from_step=from_step,
        output_dir=output_dir,
        offline=offline,
    )
    reproducer.run()
