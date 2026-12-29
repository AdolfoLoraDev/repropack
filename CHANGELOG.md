# Changelog

## 0.2.0 (unreleased)

A correctness release: a full review found that several documented guarantees
did not hold outside the mocked test suite.

### Changed behaviour

- `run --strict` no longer passes vacuously. It fails when a step does not
  regenerate its outputs (stale packaged copies are deleted first), when no
  outputs are declared, and when an output has no expected hash.
- An invalid `repropack.yml` is an error; it used to be ignored.
- Declining a manual step makes `run` exit with an error.
- Only the default Makefile goal is inferred (plus `run`/`reproduce` when the
  default only builds). Every target, `clean` included, used to be executed.
- The base image follows the project's Python version instead of always being
  3.11. Pure R and Julia projects use `rocker/r-ver` and `julia` images of the
  locked version; Conda projects use Miniforge.
- Package format 0.2.0. Older packages still run; older ReproPack versions
  should not be used on new packages.

### Added

- `capture --record`: runs the steps and stores what they produce as the
  expected outputs, so `--strict` works without writing a manifest.
- `run --output DIR` keeps the results (they were always discarded).
- `run --offline` (Docker) runs the steps without network access.
- Lockfiles through `uv`: hashed, resolved for the container platform and
  constrained to the locally installed versions. `poetry.lock`, `uv.lock` and
  `requirements.lock` are honoured.
- Live step output, reports for failed runs, warnings for missing inputs and
  unfrozen environments, numbered-script inference, `custom_dockerfile`.
- Provenance links step inputs to the outputs and files they come from.
- Keyless `verify --cosign` with `--identity` and `--issuer`.

### Fixed

- Without `pip-compile`, the lock listed the active environment (ReproPack's
  own development tools included) rather than the project's dependencies.
- `publish --to zenodo|osf` created an empty record; the package is uploaded
  now. Zenodo depositions stay as drafts for you to review.
- An existing `CITATION.cff` is never overwritten.
- Docker builds failed for projects with more than about 127 files, for names
  with capitals or spaces, and for Julia projects without `Manifest.toml`.
- Containers could not write results on Linux; R libraries were hidden by the
  project mount; Conda environments had no `conda`.
- Julia releases before 1.10.9 and 1.11.4 did not start when installed on
  current Python images.
- A `.dockerignore` in the project could hide the lockfile from the build.
- Apptainer rejected the pinned base image (tag plus digest) and file names with
  spaces or brackets, and exposed the host's home and variables to the steps.
- `conda-lock` wrote into the project and its result was lost.
- Digests could belong to another CPU architecture.
- Git-ignored inputs are packaged when a step declares them; previous `.rpk`
  files and virtual environments are not; executable bits are preserved.
- A clean `pip install` was missing `pydot`, so with recent `prov` releases the
  command line failed to start.
- The source distribution contains only project files; it used to pick up local
  virtual environments.
- DOI and `zenodo:` references download the file, not the landing page.

### Security

- Paths in a package can no longer read or write outside its directory
  (`--fetch-data` could be made to overwrite arbitrary files).
- Tampered or smuggled Dockerfiles, lockfiles and project files are detected.
- Credentials in Git remotes are stripped; more token formats are recognised.
- API tokens are sent in headers, never in URLs. Names from packages are
  escaped in HTML graphs, and system package names are validated.
