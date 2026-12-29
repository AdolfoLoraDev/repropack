# ReproPack

[![CI](https://github.com/AdolfoLoraDev/repropack/actions/workflows/ci.yml/badge.svg)](https://github.com/AdolfoLoraDev/repropack/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

**ReproPack** is an open-source CLI tool for researchers that turns chaotic project folders into self-contained reproducible packages (`.rpk`).

## Key Features

- **Frozen environment**: Dockerfiles with base image digests and hash-verified lockfiles of the dependencies your project declares.
- **W3C PROV provenance graph**: Tracks every step, file, and agent involved in the experiment.
- **Declarative manifest**: Defines automatic and manual steps in `repropack.yml`.
- **Single command**: Capture and reproduce complex experiments effortlessly.
- **Multi-language**: Detects Python, Conda, R (`renv`), Julia, shell, and Makefile targets.
- **Strict reproduction**: `repropack run --strict` regenerates the outputs from scratch, compares their hashes and fails on any drift or on anything it cannot verify.
- **Real base-image digests**: Resolves SHA256 digests via `docker inspect` or Docker Hub API; override with `--base-image`.

## Installation

```bash
pip install repropack uv
```

`uv` is optional but recommended: it produces hashed lockfiles resolved for the
container. Docker (or Apptainer) is needed to reproduce in a container.

Or in development mode:

```bash
git clone https://github.com/AdolfoLoraDev/repropack.git
cd repropack
pip install -e ".[dev]"
pre-commit install
```

## Quick Start

### 1. Capture an experiment

```bash
repropack capture --project ./my_experiment --output my_experiment.rpk --record
```

`--record` runs the steps once, in a scratch copy, and stores the files they
produce as the expected results.

This generates:
- `repropack.yml`: Manifest with metadata and reproduction steps.
- `Dockerfile`: Frozen environment with base image hash.
- `provenance.json`: Complete W3C PROV graph.
- Packaged into a single `.rpk` archive.

### 2. Reproduce an experiment

```bash
repropack run my_experiment.rpk --output results
```

Unpacks, builds the Docker image (or reuses cache), runs the steps in order and
saves the files they produce to `results/`.

> A package contains commands chosen by its author. Containers limit what they
> can reach; `--lite` runs them directly on your machine, so use it only with
> packages you trust.

To verify that the experiment reproduces bit-for-bit, add `--strict`:

```bash
repropack run my_experiment.rpk --strict
```

This deletes the packaged copies of every declared output, regenerates them and
fails if any digest differs from the one recorded at capture time.

### 3. Visualize the provenance graph

```bash
repropack graph my_experiment.rpk --format html --output graph.html
```

Supported formats: `dot`, `mermaid`, `html`, `provxml` and `png` (requires Graphviz).

## Tutorial

For a hands-on walkthrough from zero to a working `.rpk`, see the **[Quick-Start Tutorial](docs/tutorial.md)**.

## Example Manifest (repropack.yml)

```yaml
metadata:
  name: "my_experiment"
  authors:
    - "Ana Garcia <ana@example.com>"
  description: "Genomic sequence analysis"
environment:                          # optional: detected when omitted
  base_image: "python:3.11-slim"      # the digest is resolved for you
  system_packages:
    - "build-essential"
steps:
  - id: "prepare_data"
    type: "automatic"
    command: "python scripts/prepare.py"
    inputs: ["data/raw/"]
    outputs: ["data/processed/"]
  - id: "fit_model"
    type: "automatic"
    command: "python scripts/train.py"
    inputs: ["data/processed/", "configs/model.yml"]
    outputs: ["results/model.pkl", "results/metrics.json"]
  - id: "manual_validation"
    type: "manual"
    description: "Review metrics and approve model before publishing"
    instructions: "Open results/metrics.json and verify AUC > 0.85"
```

## Architecture

```
repropack/
├── cli.py                    # Typer interface (capture, run, graph, inspect,
│                             #   validate, diff, export, publish, version)
├── core/
│   ├── capture.py            # Project capture orchestrator
│   ├── run.py                # Reproduction (Docker/Apptainer/lite, --strict, --profile)
│   ├── manifest.py           # Pydantic YAML manifest
│   ├── provenance.py         # W3C PROV graph (JSON, PROV-XML, Mermaid, HTML)
│   ├── install_plan.py       # What to install, shared by both backends
│   ├── docker_generator.py   # Strict Dockerfile generation
│   ├── apptainer_generator.py# Apptainer/Singularity .def generation
│   ├── data.py               # Large-data exclusion & data_manifest.json
│   ├── diff.py               # Package diffing
│   ├── publish.py            # CITATION.cff & Zenodo deposition
│   └── plugins.py            # Exporter plugin API (entry points)
└── utils/
    ├── environment.py        # Environment detection (pip, conda, poetry, renv, julia)
    ├── lockfiles.py          # Lockfile generation (uv, pip-compile, conda-lock)
    ├── ignore.py             # File selection with gitignore semantics
    └── files.py              # Hashing, path containment, archive extraction
```

## Documentation

Full docs are built with MkDocs (`mkdocs serve`). See [`docs/`](docs/) for the
[command reference](docs/commands.md) and the [plugin API](docs/plugins.md), and
[`examples/`](examples/) for runnable sample projects.

## Known limitations

- System packages (`apt`) are not pinned to a snapshot, so they can change
  between builds of the same package.
- `--record` hashes come from your machine. Floating-point results can differ
  in the last digits inside the container; round what you write to disk.
- Without `uv`, `pip-tools` or `conda-lock`, environments are pinned less
  strictly. `capture` prints a warning saying exactly what is not frozen.

## Development

Common tasks are automated via the `Makefile`:

| Command | Description |
|---------|-------------|
| `make install` | Install package and pre-commit hooks |
| `make test` | Run pytest with coverage |
| `make test-containers` | Reproduce real packages in Docker and Apptainer |
| `make lint` | Run ruff and mypy |
| `make format` | Run black and ruff --fix |
| `make clean` | Remove build artifacts |
| `make build` | Build wheel and sdist |
| `make publish` | Upload to PyPI |

## Contributing

Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

## License

MIT © ReproPack Team
