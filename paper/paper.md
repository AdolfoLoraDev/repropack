---
title: 'ReproPack: one-command reproducible research packages with frozen environments and W3C PROV provenance'
tags:
  - Python
  - reproducibility
  - research software
  - provenance
  - containers
  - Docker
  - Apptainer
authors:
  - name: Adolfo Laviana
    orcid: 0000-0000-0000-0000  # TODO: add your ORCID (register free at https://orcid.org)
    affiliation: 1
affiliations:
  - name: "TODO: your institution / independent researcher, Country"
    index: 1
date: 9 June 2026
bibliography: paper.bib
---

# Summary

`ReproPack` is an open-source command-line tool that turns a research project
folder into a single, self-contained and verifiable reproducible package (an
`.rpk` archive). With one command, `repropack capture` records the project's
code, a frozen execution environment (a strict `Dockerfile` and, optionally, an
Apptainer/Singularity definition with a digest-pinned base image and a
dependency lockfile), the ordered reproduction steps as a dependency graph, a
W3C PROV [@moreau2013prov] provenance graph of agents, activities and entities,
and SHA256 hashes of every file. A second command, `repropack run`, rebuilds the
environment and re-executes the steps in a container (Docker or Apptainer) or
directly on the host, and `--strict` mode regenerates the declared outputs and
compares their hashes to verify that the results reproduce bit-for-bit. The package is built
deterministically (stable ordering and timestamps, honouring
`SOURCE_DATE_EPOCH`), can be cryptographically signed with sigstore `cosign` (or
accompanied by a SHA256 attestation that detects corruption), and includes helpers to publish a citable record (a
`CITATION.cff` and upload to a Zenodo draft or an OSF project).

# Statement of need

Computational results are frequently irreproducible: environments drift,
undocumented steps are lost, and data disappears. Containers, workflow engines
and packaging tools each address part of the problem — Docker
[@merkel2014docker; @boettiger2015docker] and Apptainer/Singularity
[@kurtzer2017singularity] freeze environments; Snakemake [@koster2012snakemake]
and Nextflow [@ditommaso2017nextflow] orchestrate steps; ReproZip
[@chirigati2016reprozip] traces system dependencies; and Binder/repo2docker
[@jupyter2018binder] turns repositories into executable images. However, a
researcher who simply wants to *guarantee that a paper's analysis reproduces*
must usually combine several of these tools and still hand-author provenance and
integrity metadata.

`ReproPack` targets that gap for the working researcher and Research Software
Engineer: it produces a **single artifact** that bundles the environment, the
ordered steps, a standards-based (W3C PROV) provenance graph and per-file
integrity hashes, and it can **verify** a reproduction rather than merely run it.
It detects Python (pip/conda/Poetry), R (`renv`), Julia, Octave/MATLAB and
compiled (Make/CMake) ecosystems, infers reproduction steps from common
conventions, and honours a hand-authored `repropack.yml` when present. By
combining capture, deterministic packaging, container-based reproduction,
output verification, signing and citation in one tool, `ReproPack` lowers the
activation energy of making — and checking — reproducible computational
research.

# Functionality

The command-line interface provides:

- `capture` — detect the environment, generate a lockfile, infer or read the
  reproduction steps, build a strict `Dockerfile`/`apptainer.def`, construct the
  PROV graph, hash files, scan for and exclude likely secrets, record Git
  provenance, and write a deterministic `.rpk`.
- `run` — unpack, validate, build (Docker/Apptainer) or run `--lite` on the host,
  execute steps in dependency order with optional `--strict` output
  verification, partial execution (`--only`/`--from`), profiling and a structured
  run report.
- `inspect`, `validate`, `diff`, `graph` (DOT/Mermaid/HTML/PNG/PROV-XML),
  `export` (citation, PROV-XML, Mermaid, repo2docker, reprozip; extensible via a
  plugin API), `publish` (CITATION.cff, Zenodo, OSF), `sign`/`verify`, `doctor`
  and `migrate`.

`ReproPack` is implemented in Python (>=3.10) with Pydantic-validated manifests
and the `prov` library, is distributed under the MIT license, and ships with a
test suite at 100% line coverage. Its design and end-to-end behaviour have been
validated by reproducing published ReScience C reproduction articles inside
containers.

# Acknowledgements

We thank the open-source reproducibility community, whose tools and standards
informed this work.

# References
