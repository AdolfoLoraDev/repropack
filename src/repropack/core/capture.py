"""Logic for capturing a project into a reproducible .rpk package.

This module provides the :class:`CaptureOrchestrator` which coordinates the
entire capture pipeline: environment detection, lockfile generation, step
inference, Dockerfile generation, PROV graph construction, file hashing and
final ZIP packaging.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path

import yaml
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.text import Text

from repropack.core.apptainer_generator import generate_apptainer_def
from repropack.core.data import build_data_manifest, save_data_manifest
from repropack.core.docker_generator import generate_dockerfile, get_base_image_digest
from repropack.core.gitinfo import get_git_info
from repropack.core.manifest import (
    FORMAT_VERSION,
    EnvironmentSpec,
    GitInfo,
    Metadata,
    ReproPackManifest,
    Step,
    StepType,
    topological_order,
)
from repropack.core.provenance import ProvenanceGraph
from repropack.core.secrets import scan_secrets
from repropack.utils.environment import (
    EnvType,
    detect_env_type,
    detect_julia_project,
    detect_r_renv,
    get_python_version,
    julia_version,
    load_toml,
    project_python,
    r_version,
)
from repropack.utils.files import files_under, is_under, safe_join, sha256_file
from repropack.utils.ignore import list_project_files
from repropack.utils.lockfiles import (
    generate_conda_lock,
    generate_pip_lock,
    lockfile_has_hashes,
)

console = Console()

RPK_EXTENSION = ".rpk"
DEFAULT_PLATFORM = "linux/amd64"
CONDA_IMAGE = "condaforge/miniforge3:24.11.3-0"

# Script suffix -> (interpreter, language tag)
_RUNNERS = {
    ".py": ("python", "python"),
    ".R": ("Rscript", "r"),
    ".jl": ("julia --project=.", "julia"),
    ".sh": ("bash", "shell"),
}

# base_image placeholder meaning "let ReproPack choose".
_AUTO = "auto"

# Minimum date ZIP supports; used when SOURCE_DATE_EPOCH is unset so archives
# are still byte-stable across captures.
_DEFAULT_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


def _source_date_epoch() -> int | None:
    """Return the ``SOURCE_DATE_EPOCH`` value if set and valid, else ``None``."""
    raw = os.environ.get("SOURCE_DATE_EPOCH")
    if raw is None:
        return None
    try:
        # ZIP cannot represent dates before 1980.
        return max(int(raw), 315532800)
    except ValueError:
        return None


def _resolve_created_at() -> datetime:
    """Resolve the manifest timestamp, honouring ``SOURCE_DATE_EPOCH``."""
    epoch = _source_date_epoch()
    if epoch is not None:
        return datetime.fromtimestamp(epoch, tz=timezone.utc)
    return datetime.now(timezone.utc)


def _zip_date_time() -> tuple[int, int, int, int, int, int]:
    """Resolve the fixed ZIP entry timestamp for deterministic packaging."""
    epoch = _source_date_epoch()
    if epoch is None:
        return _DEFAULT_ZIP_DATE
    t = time.gmtime(epoch)
    return (t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)


def write_deterministic_zip(staging: Path, output: Path) -> None:
    """Write all files under ``staging`` into a byte-reproducible ZIP.

    Entries are emitted in a stable (sorted) order with a fixed timestamp and
    normalised permissions, so the same staging tree always yields identical
    archive bytes.

    Args:
        staging: Directory whose files become the archive contents.
        output: Destination ``.rpk``/zip path.
    """
    entries = sorted(
        (p for p in staging.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(staging).as_posix(),
    )
    date_time = _zip_date_time()
    output.parent.mkdir(parents=True, exist_ok=True)
    # Write aside and rename, so an interrupted run never leaves half a package.
    partial = output.with_name(f".{output.name}.partial")
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
            for fpath in entries:
                arcname = fpath.relative_to(staging).as_posix()
                stat = fpath.stat()
                info = zipfile.ZipInfo(arcname, date_time=date_time)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3  # POSIX, whatever the host is
                info.file_size = stat.st_size
                mode = 0o755 if stat.st_mode & 0o100 else 0o644
                info.external_attr = mode << 16
                with fpath.open("rb") as src, zf.open(info, "w") as dst:
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
        partial.replace(output)
    finally:
        partial.unlink(missing_ok=True)


class CaptureOrchestrator:
    """Orchestrates the capture of a project into a ``.rpk`` package.

    The orchestrator follows a strict pipeline:

    1. Validate the project path.
    2. Detect the environment type and generate a lockfile.
    3. Infer automatic steps from common script names (including Jupyter).
    4. Build the ``repropack.yml`` manifest (Pydantic validated).
    5. Generate a strict Dockerfile with a pinned base image.
    6. Build the W3C PROV provenance graph.
    7. Compute SHA256 hashes for every project file.
    8. Package everything into a ``.rpk`` ZIP archive.
    """

    def __init__(
        self,
        project_path: Path,
        output_path: Path,
        extra_steps: list[Step] | None = None,
        base_image: str | None = None,
        container: str = "docker",
        exclude_data: bool = False,
        data_threshold_mb: float = 50.0,
        data_refs: dict[str, str] | None = None,
        allow_secrets: bool = False,
        platform: str | None = None,
        record: bool = False,
    ) -> None:
        """Initialize the orchestrator.

        Args:
            project_path: Path to the project folder to capture.
            output_path: Desired output path for the ``.rpk`` file.
            extra_steps: Optional additional manual/automatic steps to append.
            base_image: Optional Docker base image override (e.g. ``python:3.11-slim``).
            container: Container backend to target: ``docker`` (default),
                ``apptainer`` (also emit ``apptainer.def``), or ``both``.
            exclude_data: If ``True``, files larger than ``data_threshold_mb``
                are excluded from the archive and recorded in
                ``data_manifest.json`` instead.
            data_threshold_mb: Size threshold (in MB) for ``exclude_data``.
            data_refs: Mapping of relative path to an external data source
                (DOI/Zenodo/S3/DVC/URL) recorded in ``data_manifest.json``.
            allow_secrets: If ``True``, do not exclude files flagged as secrets.
            platform: Target container platform (default: the project's
                ``repropack.yml``, then ``linux/amd64``).
            record: Execute the steps on this machine, in a scratch copy, and
                store the files they produce as the expected outputs.
        """
        self.project_path = project_path.resolve()
        self.output_path = output_path.resolve()
        self.extra_steps = extra_steps or []
        self.base_image_override = base_image
        self.container = container
        self.exclude_data = exclude_data
        self.data_threshold_bytes = int(data_threshold_mb * 1024 * 1024)
        self.data_refs = data_refs or {}
        self.allow_secrets = allow_secrets
        self.platform = platform
        self.record = record
        self._warnings: list[str] = []
        self._custom_dockerfile: str | None = None
        self._env_type: EnvType | None = None
        self._lockfile_path: Path | None = None
        self._r_renv_path: Path | None = None
        self._julia_project_path: Path | None = None
        self._workdir: Path | None = None
        self._included_files: list[str] = []
        self._excluded_files: list[str] = []
        self._secret_files: list[str] = []
        self._git_info: GitInfo | None = None
        self._user_manifest: ReproPackManifest | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(self) -> Path:
        """Execute the full capture pipeline.

        Returns:
            Path to the generated ``.rpk`` file.
        """
        self._validate_project()

        with tempfile.TemporaryDirectory() as workdir:
            self._workdir = Path(workdir)
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                console=console,
            ) as progress:
                self._user_manifest = self._load_user_manifest()
                self.platform = self._resolve_platform()
                self._git_info = get_git_info(self.project_path)
                self._env_type = self._detect_environment(progress)
                self._lockfile_path = self._generate_lockfile(progress)
                self._detect_extra_languages()
                self._select_files()
                manifest = self._build_manifest()
            if self.record:
                self._record_outputs(manifest)
            else:
                manifest.output_hashes = self._hash_existing_outputs(manifest)
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                console=console,
            ) as progress:
                dockerfile_content = self._generate_dockerfile(progress, manifest)
                file_hashes = self._compute_hashes(progress)
                provenance = self._build_provenance(
                    progress, manifest, file_hashes=file_hashes
                )
                # Inject hashes into the manifest before packaging
                manifest.file_hashes = file_hashes
                self._package(
                    progress,
                    manifest=manifest,
                    dockerfile_content=dockerfile_content,
                    provenance=provenance,
                )

        self._collect_final_warnings(manifest)
        for warning in self._warnings:
            console.print("[yellow]⚠[/yellow]", Text(warning))
        console.print(
            "[bold green]Package generated:[/bold green]",
            Text(str(self.output_path)),
            soft_wrap=True,
        )
        return self.output_path

    # ------------------------------------------------------------------
    # Pipeline steps
    # ------------------------------------------------------------------

    def _validate_project(self) -> None:
        """Ensure the project path exists and is not a ``.rpk`` file."""
        if not self.project_path.exists():
            raise FileNotFoundError(f"Project path does not exist: {self.project_path}")
        if self.project_path.suffix == RPK_EXTENSION:
            raise ValueError(
                f"Project path cannot be a {RPK_EXTENSION} file: {self.project_path}"
            )
        if not self.project_path.is_dir():
            raise NotADirectoryError(
                f"Project path must be a directory: {self.project_path}"
            )
        # Enforce .rpk extension on output
        if not self.output_path.name.endswith(RPK_EXTENSION):
            self.output_path = self.output_path.with_suffix(RPK_EXTENSION)

    def _detect_environment(self, progress: Progress) -> EnvType:
        """Detect the project's dependency manager."""
        task = progress.add_task("Detecting environment...", total=None)
        env_type = detect_env_type(self.project_path)
        progress.update(task, completed=True)
        console.print(f"[green]Environment detected:[/green] {env_type.value}")
        return env_type

    def _generate_lockfile(self, progress: Progress) -> Path | None:
        """Generate a lockfile based on the detected environment."""
        task = progress.add_task("Generating lockfile...", total=None)
        lockfile_path: Path | None = None
        # Generate lockfiles into the orchestrator's temp dir so we never
        # write artifacts back into the user's project directory.
        assert self._workdir is not None
        platform = self.platform or DEFAULT_PLATFORM
        # `jupyter execute` needs a runner the project rarely declares.
        extras = ["nbclient", "ipykernel"] if self._uses_notebooks() else []
        declared = (
            self._user_manifest.environment.python_requirements
            if self._user_manifest
            else None
        )
        if self._env_type is EnvType.CONDA:
            lockfile_path = generate_conda_lock(
                self.project_path,
                self._workdir / "environment.lock.yml",
                platform=platform,
                warnings=self._warnings,
            )
            if extras:
                self._warnings.append(
                    "Notebook steps need 'nbclient' and 'ipykernel' in environment.yml"
                )
        elif self._env_type in (EnvType.PIP, EnvType.POETRY) or extras or declared:
            source = self.project_path / declared if declared else None
            if source is not None and not source.is_file():
                raise FileNotFoundError(
                    f"python_requirements not found in the project: {declared}"
                )
            lockfile_path = generate_pip_lock(
                self.project_path,
                self._workdir / "requirements.lock",
                python_version=self._python_version(),
                platform=platform,
                source=source,
                extra_requirements=extras,
                warnings=self._warnings,
            )
        progress.update(task, completed=True)
        if lockfile_path:
            console.print(f"[green]Lockfile:[/green] {lockfile_path.name}")
        return lockfile_path

    def _uses_notebooks(self) -> bool:
        """Whether any step will execute a Jupyter notebook."""
        if self._user_manifest is not None and self._user_manifest.steps:
            return any(
                "jupyter execute" in (step.command or "")
                for step in self._user_manifest.steps
            )
        return any(self.project_path.glob("*.ipynb"))

    def _python_version(self) -> str:
        """Python version of the container: the base image's, else the host's."""
        image = self.base_image_override
        if image is None and self._user_manifest is not None:
            image = self._user_manifest.environment.base_image
        match = re.match(r"(?:docker\.io/)?(?:library/)?python:(3\.\d+)", image or "")
        return match.group(1) if match else get_python_version(self.project_path)

    def _resolve_platform(self) -> str:
        """Resolve the target platform: CLI, then user manifest, then default."""
        if self.platform:
            return self.platform
        if self._user_manifest is not None:
            return self._user_manifest.environment.platform
        return DEFAULT_PLATFORM

    def _default_base_image(self) -> str:
        """Pick an official image that matches the detected languages.

        A pure R or Julia project gets the image of the exact version in its
        lockfile; everything else starts from the project's Python version.
        """
        if self._env_type is EnvType.CONDA:
            return CONDA_IMAGE
        needs_python = self._lockfile_path is not None or any(
            self.project_path.glob("*.py")
        )
        if not needs_python and not (self._r_renv_path and self._julia_project_path):
            if self._r_renv_path:
                version = r_version(self._r_renv_path)
                if version:
                    return f"rocker/r-ver:{version}"
            if self._julia_project_path:
                version = julia_version(self.project_path)
                if version:
                    return f"julia:{version}"
        if self._r_renv_path:
            self._warnings.append(
                "R is installed from the distribution, so its version may differ "
                "from renv.lock; use --base-image rocker/r-ver:<version> to pin it"
            )
        return f"python:{self._python_version()}-slim"

    def _detect_extra_languages(self) -> None:
        """Detect non-Python language ecosystems (R, Julia) in the project."""
        self._r_renv_path = detect_r_renv(self.project_path)
        self._julia_project_path = detect_julia_project(self.project_path)
        if self._r_renv_path:
            console.print(f"[green]R renv detected:[/green] {self._r_renv_path.name}")
        if self._julia_project_path:
            console.print(
                "[green]Julia project detected:[/green] "
                f"{self._julia_project_path.name}"
            )

    def _load_user_manifest(self) -> ReproPackManifest | None:
        """Load a user-authored ``repropack.yml`` from the project, if present.

        When a project ships its own manifest, its steps, authors, description
        and environment hints take precedence over auto-inference.

        ``metadata`` and ``environment`` may be omitted; ReproPack fills them in.

        Returns:
            The parsed manifest, or ``None`` if absent.

        Raises:
            ValueError: If the file is invalid. Silently ignoring it would
                package something other than what the author asked for.
        """
        manifest_path = self.project_path / "repropack.yml"
        if not manifest_path.exists():
            return None
        try:
            data = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise ValueError("expected a mapping at the top level")
            data["metadata"] = data.get("metadata") or {}
            data["metadata"].setdefault("name", self.project_path.name)
            data["environment"] = data.get("environment") or {}
            data["environment"].setdefault("base_image", _AUTO)
            manifest = ReproPackManifest.model_validate(data)
        except (ValueError, AttributeError, yaml.YAMLError) as exc:
            raise ValueError(f"Invalid repropack.yml: {exc}") from exc
        console.print(
            "[green]Using project repropack.yml[/green] "
            f"({len(manifest.steps)} declared step(s))"
        )
        return manifest

    def _relative_output(self) -> str:
        """The output path relative to the project (empty when outside)."""
        if self.output_path.is_relative_to(self.project_path):
            return self.output_path.relative_to(self.project_path).as_posix()
        return ""

    def _hash_existing_outputs(self, manifest: ReproPackManifest) -> dict[str, str]:
        """Hash the declared outputs present in the project, ignored or not."""
        return {
            rel: sha256_file(self.project_path / rel)
            for step in manifest.steps
            if step.type == StepType.AUTOMATIC
            for out in step.outputs
            if out.strip("./")
            for rel in files_under(self.project_path, out)
        }

    def _record_outputs(self, manifest: ReproPackManifest) -> None:
        """Run the automatic steps in a scratch copy and record what they write."""
        from repropack.core.run import record_steps

        assert self._workdir is not None
        scratch = self._workdir / "record"
        for rel in [*self._included_files, *self._excluded_files]:
            src = self.project_path / rel
            if src.exists():
                dst = scratch / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        scratch.mkdir(exist_ok=True)
        console.print("[bold]Recording outputs[/bold] (running steps on this machine)")
        manifest.output_hashes = record_steps(
            manifest, scratch, python=project_python(self.project_path)
        )
        if not manifest.output_hashes:
            self._warnings.append("--record: the steps did not write any file")

    def _collect_final_warnings(self, manifest: ReproPackManifest) -> None:
        """Surface anything that will hurt the reproduction later."""
        automatic = [s for s in manifest.steps if s.type == StepType.AUTOMATIC]
        if not automatic:
            self._warnings.append(
                "No reproduction steps found; declare them in repropack.yml"
            )
        elif not manifest.output_hashes:
            self._warnings.append(
                "No expected outputs stored, so 'run --strict' cannot verify this "
                "package; declare step outputs in repropack.yml or use --record"
            )
        if "@sha256:" not in manifest.environment.base_image:
            self._warnings.append(
                f"Base image digest could not be resolved for "
                f"{manifest.environment.base_image}; the image is not frozen"
            )
        if self._env_type is EnvType.UNKNOWN and any(self.project_path.glob("*.py")):
            self._warnings.append(
                "No dependency file found (requirements.txt, pyproject.toml, ...); "
                "only the Python standard library will be available"
            )
        if (
            self._julia_project_path
            and not manifest.environment.julia_manifest
            and load_toml(self._julia_project_path).get("deps")
        ):
            self._warnings.append(
                "Julia project without Manifest.toml: package versions are not "
                "frozen. Run Pkg.instantiate() and capture again"
            )
        packaged = {*self._included_files, *self._excluded_files}
        produced = [out for step in manifest.steps for out in step.outputs]
        for step in manifest.steps:
            for inp in step.inputs:
                available = any(is_under(f, inp) for f in packaged)
                generated = any(is_under(inp, o) or is_under(o, inp) for o in produced)
                if not available and not generated:
                    self._warnings.append(
                        f"Input of step '{step.id}' is not in the package: {inp}"
                    )
        for rel in self._excluded_files:
            if rel not in self.data_refs:
                self._warnings.append(
                    f"{rel} was excluded and has no --data-ref, so nobody else can "
                    "obtain it"
                )

    def _ignored_inputs(self, selected: set[str]) -> set[str]:
        """Find declared inputs that the project's ignore files would drop.

        Datasets are routinely git-ignored; a package without them cannot run.
        Inputs produced by a previous step are left out: they are regenerated.
        """
        if self._user_manifest is None:
            return set()
        steps = topological_order(self._user_manifest.steps)
        candidates = (
            set(list_project_files(self.project_path, use_ignore_files=False))
            - selected
        )
        rescued: set[str] = set()
        produced: list[str] = []
        for step in steps:
            rescued |= {
                rel
                for rel in candidates
                if any(is_under(rel, inp) for inp in step.inputs)
                and not any(is_under(rel, out) for out in produced)
            }
            produced += step.outputs
        if rescued:
            console.print(
                f"[green]Including {len(rescued)} git-ignored file(s)[/green] "
                "declared as step inputs"
            )
        return rescued

    def _select_files(self) -> None:
        """Partition project files into included, excluded data and secrets.

        When ``exclude_data`` is enabled, files larger than the configured
        threshold are excluded and recorded in ``data_manifest.json``. Files
        declared as external ``data_refs`` are always excluded. Files flagged
        as secrets are dropped from the package unless ``allow_secrets`` is set.
        """
        files = set(list_project_files(self.project_path))
        generated = set()
        if self._lockfile_path is not None:
            generated.add(self._lockfile_path.name)  # replaced by the fresh lock
        files |= self._ignored_inputs(files)
        files.discard(self._relative_output())
        all_files = sorted(files - generated)

        self._secret_files = (
            [] if self.allow_secrets else scan_secrets(self.project_path, all_files)
        )
        secret_set = set(self._secret_files)
        if self._secret_files:
            console.print(
                f"[bold red]Excluding {len(self._secret_files)} likely "
                "secret file(s)[/bold red] (use --allow-secrets to keep them): "
                + ", ".join(self._secret_files)
            )

        included: list[str] = []
        excluded: list[str] = []
        for rel in all_files:
            if rel in secret_set:
                continue
            src = self.project_path / rel
            too_big = (
                self.exclude_data and src.stat().st_size > self.data_threshold_bytes
            )
            is_ref = rel in self.data_refs
            if too_big or is_ref:
                excluded.append(rel)
            else:
                included.append(rel)
        self._included_files = included
        self._excluded_files = excluded
        if excluded:
            console.print(
                f"[yellow]Excluding {len(excluded)} data file(s) "
                "→ data_manifest.json[/yellow]"
            )

    def _build_manifest(self) -> ReproPackManifest:
        """Build the Pydantic-validated manifest.

        Honours a user-authored ``repropack.yml`` (steps, authors, description,
        base image and system packages) when present, falling back to
        auto-inference otherwise. Always records the resolved base-image digest,
        generated lockfile, Git provenance and a reproducible timestamp.
        """
        user = self._user_manifest
        name = self.project_path.name or "experiment"
        if user is not None:
            metadata = Metadata(
                name=user.metadata.name or name,
                created_at=_resolve_created_at(),
                authors=user.metadata.authors,
                description=user.metadata.description
                or f"Reproducible package for {name}",
                git=self._git_info,
            )
        else:
            metadata = Metadata(
                name=name,
                created_at=_resolve_created_at(),
                authors=[],
                description=f"Reproducible package for {name}",
                git=self._git_info,
            )

        python_req: str | None = None
        conda_env: str | None = None

        if self._lockfile_path:
            if self._env_type is EnvType.CONDA:
                conda_env = self._lockfile_path.name
                if (self.project_path / "requirements.txt").exists():
                    python_req = "requirements.txt"  # pip extras on top of conda
            else:
                python_req = self._lockfile_path.name

        # Resolve base image with digest. Precedence: --base-image override,
        # then a user manifest's base image, then the default.
        if self.base_image_override:
            base_image = self.base_image_override
        elif user is not None and user.environment.base_image != _AUTO:
            base_image = user.environment.base_image
        else:
            base_image = self._default_base_image()
        platform = self.platform or DEFAULT_PLATFORM
        resolved_image = get_base_image_digest(base_image, platform)

        if user is not None and user.environment.system_packages:
            system_packages = user.environment.system_packages
        else:
            system_packages = self._infer_system_packages()
        if (
            self._lockfile_path is not None
            and "git+" in self._lockfile_path.read_text(encoding="utf-8")
            and "git" not in system_packages
        ):
            system_packages = sorted([*system_packages, "git"])

        custom_dockerfile = user.environment.custom_dockerfile if user else None
        if custom_dockerfile:
            path = safe_join(self.project_path, custom_dockerfile)
            self._custom_dockerfile = path.read_text(encoding="utf-8")

        environment = EnvironmentSpec(
            base_image=resolved_image,
            python_requirements=python_req,
            conda_environment=conda_env,
            r_renv="renv.lock" if self._r_renv_path else None,
            julia_project="Project.toml" if self._julia_project_path else None,
            julia_manifest=(self.project_path / "Manifest.toml").exists(),
            julia_version=julia_version(self.project_path),
            system_packages=system_packages,
            platform=platform,
            custom_dockerfile=custom_dockerfile,
        )

        steps = list(user.steps) if user and user.steps else self._infer_steps()
        if self.extra_steps:
            steps.extend(self.extra_steps)

        return ReproPackManifest(
            repropack_version=FORMAT_VERSION,
            extra=user.extra if user is not None else {},
            metadata=metadata,
            environment=environment,
            steps=steps,
        )

    def _generate_dockerfile(
        self, progress: Progress, manifest: ReproPackManifest
    ) -> str:
        """Generate the strict Dockerfile content."""
        task = progress.add_task("Generating Dockerfile...", total=None)
        content = self._custom_dockerfile or generate_dockerfile(
            env=manifest.environment,
            project_files=self._included_files,
            pip_require_hashes=self._pip_require_hashes(manifest),
        )
        progress.update(task, completed=True)
        return content

    def _pip_require_hashes(self, manifest: ReproPackManifest) -> bool:
        """Whether the Python lockfile carries hashes (enables --require-hashes).

        ``--require-hashes`` only works when every requirement is hashed; a
        ``pip freeze`` fallback or a plain ``requirements.txt`` has none, in
        which case pip would refuse to install.
        """
        req = manifest.environment.python_requirements
        if not req:
            return False
        return self._lockfile_path is not None and lockfile_has_hashes(
            self._lockfile_path
        )

    def _build_provenance(
        self,
        progress: Progress,
        manifest: ReproPackManifest,
        file_hashes: dict[str, str],
    ) -> ProvenanceGraph:
        """Construct the W3C PROV graph."""
        task = progress.add_task("Building PROV graph...", total=None)
        prov = ProvenanceGraph()
        prov.build_from_manifest(manifest, file_hashes=file_hashes)
        progress.update(task, completed=True)
        return prov

    def _compute_hashes(self, progress: Progress) -> dict[str, str]:
        """Calculate SHA256 for every project file."""
        task = progress.add_task("Computing file hashes...", total=None)
        hashes: dict[str, str] = {}
        for rel_path in self._included_files:
            src = self.project_path / rel_path
            hashes[rel_path] = sha256_file(src)
        progress.update(task, completed=True)
        console.print(f"[green]Hashed {len(hashes)} files[/green]")
        return hashes

    def _package(
        self,
        progress: Progress,
        manifest: ReproPackManifest,
        dockerfile_content: str,
        provenance: ProvenanceGraph,
    ) -> None:
        """Create the ``.rpk`` ZIP archive with the documented internal layout."""
        task = progress.add_task("Packaging .rpk...", total=None)
        with tempfile.TemporaryDirectory() as tmpdir:
            staging = Path(tmpdir) / "repropack_staging"
            staging.mkdir()

            # 1. Copy project files
            project_files = self._included_files
            for rel in project_files:
                src = self.project_path / rel
                dst = staging / "project" / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

            # 3. Save Dockerfile
            (staging / "Dockerfile").write_text(dockerfile_content, encoding="utf-8")

            # 3b. Optionally emit an Apptainer/Singularity definition file
            if self.container in ("apptainer", "both"):
                def_content = generate_apptainer_def(
                    env=manifest.environment,
                    project_files=self._included_files,
                    pip_require_hashes=self._pip_require_hashes(manifest),
                )
                (staging / "apptainer.def").write_text(def_content, encoding="utf-8")

            # 4c. Emit data_manifest.json for excluded/external datasets
            if self._excluded_files or self.data_refs:
                data_manifest = build_data_manifest(
                    self.project_path,
                    self._excluded_files,
                    self.data_refs,
                )
                save_data_manifest(data_manifest, staging / "data_manifest.json")

            # 4. Save provenance
            provenance.save(staging / "provenance.json")

            # 5. Stage dependency artifacts (lockfiles, renv.lock, Julia files)
            self._stage_dependency_files(staging)

            # 5b. Save the manifest last: it seals every generated artifact.
            manifest.artifact_hashes = {
                path.relative_to(staging).as_posix(): sha256_file(path)
                for path in sorted(staging.rglob("*"))
                if path.is_file()
                and not (
                    path.relative_to(staging).parts[0] == "project"
                    and path.relative_to(staging / "project").as_posix()
                    in manifest.file_hashes
                )
            }
            manifest.to_file(staging / "repropack.yml")

            # 6. Create the .rpk as a byte-reproducible archive.
            write_deterministic_zip(staging, self.output_path)

        progress.update(task, completed=True)

    def _stage_dependency_files(self, staging: Path) -> None:
        """Copy dependency artifacts into the package.

        Lockfiles and language manifests are placed inside ``project/`` so the
        Dockerfile ``COPY`` instructions resolve against the build context. The
        Python/Conda lockfile is additionally copied to the archive root for
        quick inspection without unpacking ``project/``.

        Args:
            staging: Root of the staging directory.
        """
        project_root = staging / "project"
        project_root.mkdir(exist_ok=True)

        # Python / Conda lockfile
        if self._lockfile_path and self._lockfile_path.exists():
            shutil.copy2(self._lockfile_path, staging / self._lockfile_path.name)
            shutil.copy2(self._lockfile_path, project_root / self._lockfile_path.name)

        # R renv.lock (flattened to project/renv.lock)
        if self._r_renv_path and self._r_renv_path.exists():
            shutil.copy2(self._r_renv_path, project_root / "renv.lock")

        # Julia Project.toml (+ Manifest.toml when present)
        if self._julia_project_path and self._julia_project_path.exists():
            shutil.copy2(self._julia_project_path, project_root / "Project.toml")
            manifest_toml = self.project_path / "Manifest.toml"
            if manifest_toml.exists():
                shutil.copy2(manifest_toml, project_root / "Manifest.toml")

    def _infer_steps(self) -> list[Step]:
        """Infer automatic steps from common script names.

        Detects:
        - Python scripts: ``prepare.py``, ``train.py``, ``evaluate.py``, etc.
        - Jupyter notebooks: ``*.ipynb``
        - R scripts: ``*.R``
        - Julia scripts: ``*.jl``
        - MATLAB/Octave scripts: ``*.m``
        - Shell scripts: ``*.sh``
        - CMake projects: ``CMakeLists.txt``
        - The default Makefile target
        - Numbered scripts, and a single ``main.py``-style entry point

        Every inferred step is tagged with its :attr:`Step.language`.
        """
        steps: list[Step] = []
        candidates: list[tuple[str, list[str]]] = [
            ("prepare", ["prepare.py", "preparar.py", "01_prepare.py"]),
            ("train", ["train.py", "entrenar.py", "02_train.py"]),
            ("evaluate", ["evaluate.py", "evaluar.py", "03_evaluate.py"]),
        ]
        entry_points = ["main.py", "run.py", "analysis.py", "analisis.py"]

        # Numbered scripts ("01_clean.py", "02-fit.R") spell out their own order.
        numbered = sorted(
            (
                path
                for path in self.project_path.iterdir()
                if path.is_file()
                and path.suffix in _RUNNERS
                and re.match(r"\d+[_\-. ]", path.name)
            ),
            key=lambda p: (int(re.match(r"\d+", p.name).group()), p.name),  # type: ignore[union-attr]
        )
        for path in numbered:
            runner, language = _RUNNERS[path.suffix]
            steps.append(
                Step(
                    id=f"{language}_{path.stem}",
                    type=StepType.AUTOMATIC,
                    command=f"{runner} {shlex.quote(path.name)}",
                    description=f"Detected numbered script: {path.name}",
                    language=language,
                )
            )
        taken = {path.name for path in numbered}

        for step_id, filenames in candidates:
            for fname in filenames:
                if fname in taken:
                    continue
                if (self.project_path / fname).exists():
                    steps.append(
                        Step(
                            id=step_id,
                            type=StepType.AUTOMATIC,
                            command=f"python {fname}",
                            description=f"Detected step: {step_id}",
                            language="python",
                        )
                    )
                    break

        if not steps:
            # No conventional pipeline: fall back to a single entry point.
            for fname in entry_points:
                if (self.project_path / fname).exists():
                    steps.append(
                        Step(
                            id=Path(fname).stem,
                            type=StepType.AUTOMATIC,
                            command=f"python {fname}",
                            description=f"Detected entry point: {fname}",
                            language="python",
                        )
                    )
                    break

        # Jupyter notebooks
        for notebook in sorted(self.project_path.glob("*.ipynb")):
            steps.append(
                Step(
                    id=f"jupyter_{notebook.stem}",
                    type=StepType.AUTOMATIC,
                    command=f"jupyter execute {shlex.quote(notebook.name)}",
                    description=f"Detected Jupyter notebook: {notebook.name}",
                    language="python",
                )
            )

        # R scripts
        for r_script in sorted(self.project_path.glob("*.R")):
            if r_script.name in taken:
                continue
            steps.append(
                Step(
                    id=f"r_{r_script.stem}",
                    type=StepType.AUTOMATIC,
                    command=f"Rscript {shlex.quote(r_script.name)}",
                    description=f"Detected R script: {r_script.name}",
                    language="r",
                )
            )

        # Julia scripts
        for jl_script in sorted(self.project_path.glob("*.jl")):
            if jl_script.name in taken:
                continue
            steps.append(
                Step(
                    id=f"julia_{jl_script.stem}",
                    type=StepType.AUTOMATIC,
                    command=f"julia --project=. {shlex.quote(jl_script.name)}",
                    description=f"Detected Julia script: {jl_script.name}",
                    language="julia",
                )
            )

        # MATLAB / Octave scripts (executed with Octave for an open runtime)
        for m_script in sorted(self.project_path.glob("*.m")):
            steps.append(
                Step(
                    id=f"octave_{m_script.stem}",
                    type=StepType.AUTOMATIC,
                    command=f"octave --no-gui {shlex.quote(m_script.name)}",
                    description=f"Detected MATLAB/Octave script: {m_script.name}",
                    language="octave",
                )
            )

        # Shell scripts
        for sh_script in sorted(self.project_path.glob("*.sh")):
            if sh_script.name in taken:
                continue
            steps.append(
                Step(
                    id=f"shell_{sh_script.stem}",
                    type=StepType.AUTOMATIC,
                    command=f"bash {shlex.quote(sh_script.name)}",
                    description=f"Detected shell script: {sh_script.name}",
                    language="shell",
                )
            )

        # CMake projects: configure + build
        if (self.project_path / "CMakeLists.txt").exists():
            steps.append(
                Step(
                    id="cmake_configure",
                    type=StepType.AUTOMATIC,
                    command="cmake -S . -B build",
                    description="Detected CMake project: configure",
                    language="cmake",
                )
            )
            steps.append(
                Step(
                    id="cmake_build",
                    type=StepType.AUTOMATIC,
                    command="cmake --build build",
                    description="Detected CMake project: build",
                    language="cmake",
                    depends_on=["cmake_configure"],
                )
            )

        # Makefile targets
        makefile = self.project_path / "Makefile"
        if makefile.exists():
            # Only the default goal: running every target would also run
            # "clean", "install" and the like.
            targets = _parse_makefile_targets(makefile)
            goals = ["all"] if "all" in targets else targets[:1]
            if "all" not in targets:
                # A default goal that only compiles still needs running.
                goals += [
                    t for t in ("run", "reproduce") if t in targets and t not in goals
                ]
            for goal in goals:
                steps.append(
                    Step(
                        id=f"make_{goal}",
                        type=StepType.AUTOMATIC,
                        command=f"make {goal}",
                        description=f"Detected Makefile target: {goal}",
                        language="make",
                    )
                )

        return steps

    def _infer_system_packages(self) -> list[str]:
        """Infer apt system packages required by the detected languages.

        Scans the project for source files that need a compiler toolchain or
        a non-Python runtime and returns the matching Debian package names.

        Returns:
            Sorted list of system package names (possibly empty).
        """
        packages: set[str] = set()
        # Only packaged files count (not, say, headers inside a virtualenv).
        names = [Path(rel).name for rel in self._included_files]

        def _has(*patterns: str) -> bool:
            return any(fnmatch(name, pat) for name in names for pat in patterns)

        # C / C++ sources or a build system that drives a compiler
        if (
            _has("*.c", "*.cpp", "*.cc", "*.cxx", "*.h", "*.hpp")
            or (self.project_path / "Makefile").exists()
        ):
            packages.add("build-essential")

        # Fortran sources
        if _has("*.f", "*.f90", "*.f95", "*.for"):
            packages.add("gfortran")

        # CMake build system
        if (self.project_path / "CMakeLists.txt").exists():
            packages.update({"build-essential", "cmake"})

        # MATLAB/Octave scripts
        if _has("*.m"):
            packages.add("octave")

        return sorted(packages)


# ------------------------------------------------------------------
# Convenience wrapper (kept for backward compatibility with CLI)
# ------------------------------------------------------------------


def capture_project(
    project_path: Path,
    output_path: Path,
    extra_steps: list[Step] | None = None,
    base_image: str | None = None,
    container: str = "docker",
    exclude_data: bool = False,
    data_threshold_mb: float = 50.0,
    data_refs: dict[str, str] | None = None,
    allow_secrets: bool = False,
    platform: str | None = None,
    record: bool = False,
) -> Path:
    """Capture a complete project into a ``.rpk`` package.

    This is a thin wrapper around :class:`CaptureOrchestrator`.

    Args:
        project_path: Path to the project folder.
        output_path: Output path for the ``.rpk`` file.
        extra_steps: Additional steps to include in the manifest.
        base_image: Optional Docker base image override.
        container: Container backend (``docker``, ``apptainer`` or ``both``).
        exclude_data: Exclude large files into ``data_manifest.json``.
        data_threshold_mb: Size threshold (MB) for ``exclude_data``.
        data_refs: Mapping of path to external data source.
        allow_secrets: Keep files flagged as secrets instead of excluding them.
        platform: Target container platform recorded for reproducible builds.
        record: Run the steps now and store what they produce as expected outputs.

    Returns:
        Path to the generated ``.rpk`` file.
    """
    orchestrator = CaptureOrchestrator(
        project_path=project_path,
        output_path=output_path,
        extra_steps=extra_steps,
        base_image=base_image,
        container=container,
        exclude_data=exclude_data,
        data_threshold_mb=data_threshold_mb,
        data_refs=data_refs,
        allow_secrets=allow_secrets,
        platform=platform,
        record=record,
    )
    return orchestrator.run()


# ------------------------------------------------------------------
# Utilities
# ------------------------------------------------------------------


def _parse_makefile_targets(path: Path) -> list[str]:
    """Extract target names from a Makefile.

    Parses lines that look like ``target: dependencies`` while ignoring
    common non-target patterns (e.g. ``.PHONY``, variable assignments,
    conditional directives).

    Args:
        path: Path to the Makefile.

    Returns:
        Ordered list of target names.
    """
    targets: list[str] = []
    target_pattern = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_\-]*)\s*:")
    ignore_pattern = re.compile(r"^\s*[.#]|:=|\+=|\?=|!=|^\s*if|^\s*else|^\s*endif")

    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if line.startswith((" ", "\t")):
            continue
        if stripped.startswith(("#", ".")):
            continue
        if ignore_pattern.search(stripped):
            continue
        match = target_pattern.match(stripped)
        if match:
            targets.append(match.group(1))

    return targets
