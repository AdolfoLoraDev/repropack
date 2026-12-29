# For reviewers — try ReproPack in 5 minutes

This page lets a reviewer (e.g. for JOSS or pyOpenSci) install ReproPack and
verify it end-to-end quickly. It assumes Python ≥ 3.10. Docker is optional
(use `--lite` without it).

## 1. Install

From a clean virtual environment:

```bash
git clone https://github.com/AdolfoLoraDev/repropack.git
cd repropack
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

Check what optional tooling is available on your machine:

```bash
repropack doctor
```

## 2. Run the test suite (100% line coverage)

```bash
pytest                      # or: make test
pytest -m "not network"     # without internet access
pytest -m docker --no-cov   # real container runs (or: -m apptainer)
```

## 3. Reproduce a shipped example end-to-end

The repository ships runnable examples under `examples/`.

```bash
# Capture the example into a self-contained .rpk
repropack capture --project examples/python-ml --output python-ml.rpk --record

# Inspect what was captured (metadata, environment, steps, file hashes, tree)
repropack inspect python-ml.rpk

# Validate structure, schema, hashes and the step dependency graph
repropack validate python-ml.rpk

# Reproduce without a container (runs steps on the host)
repropack run python-ml.rpk --lite

# Reproduce in Docker and verify outputs reproduce bit-for-bit
repropack run python-ml.rpk --strict          # requires Docker running
```

`--strict` deletes the packaged outputs, regenerates them and fails if any
differs from the values recorded at capture time or cannot be verified.

## 4. Explore the other commands

```bash
repropack graph python-ml.rpk -f html -o graph.html   # provenance graph
repropack diff python-ml.rpk python-ml.rpk             # compare two packages
repropack export python-ml.rpk -e citation -o CITATION.cff
repropack sign python-ml.rpk                           # SHA256 attestation (integrity only)
repropack verify python-ml.rpk
```

## 5. Reproducing a real published paper

ReproPack has been validated by reproducing ReScience C articles inside Docker.
The recommended workflow captures **from the project's own virtual environment**
so the lockfile reflects the real dependencies (see the note in
[Commands → capture](commands.md)):

```bash
git clone <paper-repo> && cd <paper-repo>
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
repropack capture -p . -o paper.rpk --record
repropack run paper.rpk --strict
```

## Where to look in the code

| Area | Module |
|------|--------|
| CLI (Typer) | `src/repropack/cli.py` |
| Capture pipeline | `src/repropack/core/capture.py` |
| Reproduction | `src/repropack/core/run.py` |
| Manifest model | `src/repropack/core/manifest.py` |
| Provenance (W3C PROV) | `src/repropack/core/provenance.py` |
| Dockerfile / Apptainer | `src/repropack/core/{docker_generator,apptainer_generator}.py` |
| Signing / publish / diff / plugins | `src/repropack/core/{sign,publish,diff,plugins}.py` |
| Tests | `tests/` |

Questions or problems: please open an issue at
<https://github.com/AdolfoLoraDev/repropack/issues>.
