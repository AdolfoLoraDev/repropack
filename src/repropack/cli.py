"""ReproPack CLI interface with Typer and Rich."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import typer
from rich.console import Console
from rich.text import Text

from repropack import __version__
from repropack.core.capture import capture_project
from repropack.core.inspect import inspect_package
from repropack.core.manifest import Step, StepType
from repropack.core.provenance import ProvenanceGraph
from repropack.core.run import run_package
from repropack.core.validate import validate_package

app = typer.Typer(
    name="repropack",
    help="ReproPack: reproducible research packages (.rpk)",
    no_args_is_help=True,
)
console = Console()


@contextmanager
def _report_errors() -> Iterator[None]:
    """Turn any exception into a one-line error and exit code 1."""
    try:
        yield
    except typer.Exit:
        raise
    except Exception as exc:
        # Text, not markup: messages may contain brackets from user files.
        console.print("[bold red]Error:[/bold red]", Text(str(exc)))
        raise typer.Exit(code=1) from exc


@app.command()
def capture(
    project: Path = typer.Option(
        ".",
        "--project",
        "-p",
        help="Path to the project to capture",
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
    ),
    output: Path = typer.Option(
        ...,
        "--output",
        "-o",
        help="Output path for the .rpk package",
        resolve_path=True,
    ),
    manual_step: list[str] | None = typer.Option(
        None,
        "--manual-step",
        "-m",
        help="Add a manual step to the manifest (can be repeated).",
    ),
    base_image: str | None = typer.Option(
        None,
        "--base-image",
        "-b",
        help="Override the Docker base image (e.g. python:3.11-slim).",
    ),
    container: str = typer.Option(
        "docker",
        "--container",
        "-c",
        help="Container backend: docker, apptainer, or both.",
    ),
    exclude_data: bool = typer.Option(
        False,
        "--exclude-data",
        help="Exclude large data files into data_manifest.json instead.",
    ),
    data_threshold_mb: float = typer.Option(
        50.0,
        "--data-threshold-mb",
        help="Size threshold (MB) above which files are excluded as data.",
    ),
    data_ref: list[str] | None = typer.Option(
        None,
        "--data-ref",
        help="Declare an external dataset as 'path=source' (DOI/Zenodo/S3/URL).",
    ),
    allow_secrets: bool = typer.Option(
        False,
        "--allow-secrets",
        help="Keep files flagged as secrets instead of excluding them.",
    ),
    platform: str | None = typer.Option(
        None,
        "--platform",
        help="Target container platform (default: linux/amd64).",
    ),
    record: bool = typer.Option(
        False,
        "--record",
        help="Run the steps now, on this machine, and store the files they "
        "produce as the expected outputs for 'run --strict'.",
    ),
) -> None:
    """Capture a project into a reproducible .rpk package."""
    extra_steps: list[Step] = []
    if manual_step:
        for idx, desc in enumerate(manual_step):
            extra_steps.append(
                Step(
                    id=f"manual_{idx}",
                    type=StepType.MANUAL,
                    description=desc,
                    instructions=desc,
                )
            )

    with _report_errors():
        if container not in ("docker", "apptainer", "both"):
            console.print(
                f"[bold red]Error:[/bold red] invalid --container '{container}' "
                "(choose docker, apptainer, or both)"
            )
            raise typer.Exit(code=1)
        from repropack.core.data import parse_data_refs

        refs = parse_data_refs(data_ref)
        capture_project(
            project,
            output,
            extra_steps=extra_steps or None,
            base_image=base_image,
            container=container,
            exclude_data=exclude_data,
            data_threshold_mb=data_threshold_mb,
            data_refs=refs or None,
            allow_secrets=allow_secrets,
            platform=platform,
            record=record,
        )


@app.command()
def run(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    tag: str | None = typer.Option(
        None,
        "--tag",
        "-t",
        help="Docker image tag (default: repropack/<name>:latest)",
    ),
    skip_manual: bool = typer.Option(
        False,
        "--skip-manual",
        help="Skip manual steps during reproduction",
    ),
    lite: bool = typer.Option(
        False,
        "--lite",
        help="Run steps directly in the host environment without Docker",
    ),
    no_cache: bool = typer.Option(
        False,
        "--no-cache",
        help="Disable Docker build cache",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Verify reproduced outputs against capture-time hashes and fail on drift",
    ),
    container: str = typer.Option(
        "auto",
        "--container",
        "-c",
        help="Container backend: auto (Docker, fallback Apptainer), docker, apptainer.",
    ),
    profile: bool = typer.Option(
        False,
        "--profile",
        help="Record per-step timing to reproduction-profile.json.",
    ),
    fetch_data: bool = typer.Option(
        False,
        "--fetch-data",
        help="Download external datasets from data_manifest.json before running.",
    ),
    report: Path | None = typer.Option(
        None,
        "--report",
        help="Write a structured run-report.json to this path.",
        resolve_path=True,
    ),
    only: list[str] | None = typer.Option(
        None,
        "--only",
        help="Run only this step id (repeatable).",
    ),
    from_step: str | None = typer.Option(
        None,
        "--from",
        help="Run from this step id onwards (dependency order).",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Save every file produced by the steps to this (empty) directory.",
        resolve_path=True,
    ),
    offline: bool = typer.Option(
        False,
        "--offline",
        help="Run the steps without network access (Docker only).",
    ),
) -> None:
    """Reproduce a .rpk package."""
    with _report_errors():
        run_package(
            rpk,
            tag=tag,
            skip_manual=skip_manual,
            lite=lite,
            no_cache=no_cache,
            strict=strict,
            container=container,
            profile=profile,
            fetch_data=fetch_data,
            report=report,
            only=only or None,
            from_step=from_step,
            output_dir=output,
            offline=offline,
        )


@app.command()
def graph(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    format: str = typer.Option(
        "mermaid",
        "--format",
        "-f",
        help="Output format: dot, mermaid, html, png, provxml",
    ),
    output: Path = typer.Option(
        ...,
        "--output",
        "-o",
        help="Output file",
        resolve_path=True,
    ),
) -> None:
    """Generate a provenance graph visualization from a .rpk package."""
    import json
    import zipfile

    with _report_errors():
        if format not in ("dot", "mermaid", "html", "png", "provxml", "xml"):
            raise ValueError(f"Unsupported format: {format}")
        with zipfile.ZipFile(rpk, "r") as zf:
            prov_data = json.loads(zf.read("provenance.json"))

        # Rebuild PROV document (avoids the serializer registry / rdflib).
        prov = ProvenanceGraph.from_prov_json(prov_data)
        if format == "png":
            output = output.with_suffix(".png")
            prov.to_png(output)
        else:
            text = {
                "dot": prov.to_dot,
                "mermaid": prov.to_mermaid,
                "html": lambda: prov.to_html(title=f"Provenance: {rpk.name}"),
                "provxml": prov.to_provxml,
                "xml": prov.to_provxml,
            }[format]()
            output.write_text(text, encoding="utf-8")

    console.print(f"[bold green]Graph saved:[/bold green] {output}")


@app.command()
def inspect(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
) -> None:
    """Pretty-print the contents of a .rpk package."""
    with _report_errors():
        inspect_package(rpk)


@app.command()
def validate(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
) -> None:
    """Validate the structure and integrity of a .rpk package."""
    with _report_errors():
        result = validate_package(rpk)
        if result.valid:
            console.print("[bold green]✔ Package is valid[/bold green]")
        else:
            console.print("[bold red]✘ Package validation failed[/bold red]")
        for err in result.errors:
            console.print(f"  [red]ERROR:[/red] {err}")
        for warn in result.warnings:
            console.print(f"  [yellow]WARN:[/yellow] {warn}")
        if not result.valid:
            raise typer.Exit(code=1)


@app.command()
def publish(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    to: str = typer.Option(
        "citation",
        "--to",
        help="Publish target: citation (CITATION.cff only), zenodo, osf.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="API token (or set REPROPACK_<TARGET>_TOKEN).",
    ),
    sandbox: bool = typer.Option(
        False,
        "--sandbox",
        help="Use the provider sandbox instance (Zenodo).",
    ),
) -> None:
    """Publish a package: generate CITATION.cff and optionally deposit it."""
    from repropack.core.publish import publish_package

    with _report_errors():
        result = publish_package(rpk, to=to, token=token, sandbox=sandbox)
        console.print(f"[bold green]CITATION.cff:[/bold green] {result['citation']}")
        if "url" in result:
            label = "Deposited (draft)" if to == "zenodo" else "Deposited"
            console.print(f"[bold green]{label}:[/bold green] {result['url']}")
            if to == "zenodo":
                console.print("Review it there and press Publish to mint the DOI.")


@app.command()
def diff(
    rpk_a: Path = typer.Argument(
        ...,
        help="Baseline .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    rpk_b: Path = typer.Argument(
        ...,
        help="Package to compare against the baseline",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
) -> None:
    """Show step, environment, package and file differences between two .rpk."""
    from rich.table import Table

    from repropack.core.diff import diff_packages

    with _report_errors():
        result = diff_packages(rpk_a, rpk_b)

    if result.identical:
        console.print("[bold green]✔ Packages are equivalent[/bold green]")
        return

    if result.base_image_changed:
        old, new = result.base_image_changed
        console.print(f"[bold]Base image:[/bold] {old} [red]→[/red] {new}")

    for change in result.environment_changed:
        console.print("[bold]Environment:[/bold]", Text(change))

    table = Table(title="Differences")
    table.add_column("Category", style="bold")
    table.add_column("Added", style="green")
    table.add_column("Removed", style="red")
    table.add_column("Changed", style="yellow")
    table.add_row(
        "Steps",
        "\n".join(result.steps_added) or "-",
        "\n".join(result.steps_removed) or "-",
        "\n".join(result.steps_changed) or "-",
    )
    table.add_row(
        "Packages",
        "\n".join(result.packages_added) or "-",
        "\n".join(result.packages_removed) or "-",
        "\n".join(result.packages_changed) or "-",
    )
    table.add_row(
        "Files",
        "\n".join(result.files_added) or "-",
        "\n".join(result.files_removed) or "-",
        "\n".join(result.files_changed) or "-",
    )
    console.print(table)


@app.command()
def export(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    exporter: str | None = typer.Option(
        None,
        "--exporter",
        "-e",
        help="Exporter name (omit to list available exporters).",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Output file path.",
        resolve_path=True,
    ),
) -> None:
    """Export a .rpk via a (possibly third-party) exporter plugin."""
    from repropack.core.plugins import get_exporter, list_exporters

    if exporter is None:
        console.print("[bold]Available exporters:[/bold]")
        for name in list_exporters():
            console.print(f"  - {name}")
        return

    if output is None:
        console.print("[bold red]Error:[/bold red] --output is required")
        raise typer.Exit(code=1)

    with _report_errors():
        func = get_exporter(exporter)
        result = func(rpk, output)
        console.print(f"[bold green]Exported:[/bold green] {result}")


@app.command()
def sign(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    cosign: bool = typer.Option(
        False,
        "--cosign",
        help="Sign with sigstore cosign instead of a SHA256 attestation.",
    ),
    key: str | None = typer.Option(
        None,
        "--key",
        help="cosign private key path (keyless/OIDC if omitted).",
    ),
) -> None:
    """Sign a .rpk package (SHA256 attestation, or cosign with --cosign)."""
    from repropack.core import sign as sign_mod

    with _report_errors():
        if cosign:
            out = sign_mod.sign_with_cosign(rpk, key=key)
            console.print(f"[bold green]Signature:[/bold green] {out}")
        else:
            out = sign_mod.attest_package(rpk)
            console.print(f"[bold green]Attestation:[/bold green] {out}")


@app.command()
def verify(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    attestation: Path | None = typer.Option(
        None,
        "--attestation",
        help="Attestation JSON path (defaults to <rpk>.attestation.json).",
    ),
    cosign: bool = typer.Option(
        False,
        "--cosign",
        help="Verify a cosign signature instead of a SHA256 attestation.",
    ),
    bundle: Path | None = typer.Option(
        None,
        "--bundle",
        help="cosign signature bundle path (with --cosign).",
    ),
    key: str | None = typer.Option(
        None,
        "--key",
        help="cosign public key path (with --cosign).",
    ),
    identity: str | None = typer.Option(
        None,
        "--identity",
        help="Expected signer identity for keyless cosign signatures.",
    ),
    issuer: str | None = typer.Option(
        None,
        "--issuer",
        help="Expected OIDC issuer for keyless cosign signatures.",
    ),
) -> None:
    """Verify a .rpk package's signature or attestation."""
    from repropack.core import sign as sign_mod

    with _report_errors():
        if cosign:
            sign_mod.verify_with_cosign(
                rpk,
                bundle or rpk.with_name(rpk.name + ".bundle"),
                key,
                identity=identity,
                issuer=issuer,
            )
        else:
            sign_mod.verify_attestation(rpk, attestation)
        console.print("[bold green]✔ Verification succeeded[/bold green]")


@app.command()
def doctor() -> None:
    """Report which optional tooling is available on this machine."""
    from rich.table import Table

    from repropack.core.doctor import diagnose

    table = Table(title="ReproPack environment")
    table.add_column("Tool", style="bold")
    table.add_column("Status")
    table.add_column("Detail", style="dim")
    for check in diagnose():
        mark = "[green]✔[/green]" if check.ok else "[red]✘[/red]"
        table.add_row(check.name, mark, check.detail)
    console.print(table)


@app.command()
def migrate(
    rpk: Path = typer.Argument(
        ...,
        help="Path to the .rpk package",
        exists=True,
        dir_okay=False,
        resolve_path=True,
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Output path (defaults to migrating in place).",
        resolve_path=True,
    ),
) -> None:
    """Upgrade a .rpk to the current manifest format version."""
    from repropack.core.migrate import migrate_package

    with _report_errors():
        result = migrate_package(rpk, output)
        if result["from"] == result["to"]:
            console.print(
                f"[bold green]Already current[/bold green] " f"(format {result['to']})"
            )
        else:
            console.print(
                f"[bold green]Migrated[/bold green] {result['from']} "
                f"→ {result['to']}"
            )


@app.command()
def version() -> None:
    """Show ReproPack version."""
    console.print(f"ReproPack [bold]{__version__}[/bold]")


def main() -> None:
    """Main entry point."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
