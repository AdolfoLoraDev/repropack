"""External / large-data handling for ReproPack packages.

Large datasets bloat ``.rpk`` archives and are often hosted externally (DOI,
Zenodo, S3, DVC). This module builds a ``data_manifest.json`` describing such
datasets with checksums and provenance so they can be fetched and verified
separately from the code package.
"""

from __future__ import annotations

import json
import re
import shutil
import urllib.request
from pathlib import Path
from typing import Any

from repropack.utils.files import safe_join, sha256_file

# Recognised external-reference URI schemes / prefixes.
_KNOWN_SOURCES = ("http://", "https://", "doi:", "s3://", "dvc://", "zenodo:")


def classify_source(source: str) -> str:
    """Return a coarse source type for an external dataset reference.

    Args:
        source: The reference string (URL, DOI, S3 URI, ...).

    Returns:
        One of ``doi``, ``zenodo``, ``s3``, ``dvc``, ``url`` or ``unknown``.
    """
    lowered = source.lower()
    if lowered.startswith("doi:") or "doi.org" in lowered:
        return "doi"
    if lowered.startswith("zenodo:") or "zenodo.org" in lowered:
        return "zenodo"
    if lowered.startswith("s3://"):
        return "s3"
    if lowered.startswith("dvc://"):
        return "dvc"
    if lowered.startswith(("http://", "https://")):
        return "url"
    return "unknown"


def is_external_reference(source: str) -> bool:
    """Whether a string looks like a supported external reference."""
    lowered = source.lower()
    return lowered.startswith(_KNOWN_SOURCES) or "doi.org" in lowered


def build_data_manifest(
    project_path: Path,
    excluded_files: list[str],
    data_refs: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a data manifest for excluded large files and external references.

    Args:
        project_path: Project root (to resolve relative paths and hash files).
        excluded_files: Relative paths excluded from the package (large files).
        data_refs: Optional mapping of relative path -> external source
            (DOI/Zenodo/S3/DVC/URL).

    Returns:
        A serialisable dict with a ``datasets`` list. Each entry records the
        path, size, SHA256 (when the file is available locally), the external
        ``source`` (if declared) and its classified ``source_type``.
    """
    data_refs = data_refs or {}
    datasets: list[dict[str, Any]] = []

    # Union of excluded files and any declared references.
    paths = sorted(set(excluded_files) | set(data_refs))
    for rel in paths:
        entry: dict[str, Any] = {"path": rel}
        local = project_path / rel
        if local.exists() and local.is_file():
            entry["size_bytes"] = local.stat().st_size
            entry["sha256"] = sha256_file(local)
        source = data_refs.get(rel)
        if source:
            entry["source"] = source
            entry["source_type"] = classify_source(source)
        else:
            entry["source"] = None
            entry["source_type"] = "missing"
        datasets.append(entry)

    return {"version": "1.0", "datasets": datasets}


def parse_data_refs(raw: list[str] | None) -> dict[str, str]:
    """Parse ``path=source`` reference strings from the CLI.

    Args:
        raw: List of ``"<relative-path>=<source>"`` strings.

    Returns:
        Mapping of relative path to source string.

    Raises:
        ValueError: If an entry is not in ``path=source`` form.
    """
    refs: dict[str, str] = {}
    for item in raw or []:
        if "=" not in item:
            raise ValueError(
                f"Invalid --data-ref '{item}'; expected format path=source"
            )
        path, source = item.split("=", 1)
        path, source = path.strip(), source.strip()
        if not path or not source:
            raise ValueError(
                f"Invalid --data-ref '{item}'; both path and source are required"
            )
        refs[path] = source
    return refs


def missing_datasets(manifest: dict[str, Any], project_dir: Path) -> list[str]:
    """List declared datasets that are not present in the unpacked project."""
    return [
        entry["path"]
        for entry in manifest.get("datasets", [])
        if not safe_join(project_dir, entry["path"]).exists()
    ]


def save_data_manifest(manifest: dict[str, Any], path: Path) -> None:
    """Write the data manifest to disk as JSON."""
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Fetching external datasets
# ---------------------------------------------------------------------------


class DataFetchError(RuntimeError):
    """Raised when an external dataset cannot be fetched or verified."""


# Zenodo DOIs and record URLs both end in the record number.
_ZENODO_RECORD_RE = re.compile(
    r"(?:zenodo\.org/(?:records?|deposit)/|zenodo\.)(\d+)/?$", re.IGNORECASE
)


def _zenodo_file_url(record: str, filename: str) -> str:
    """Look up the download URL of ``filename`` in a Zenodo record."""
    api = f"https://zenodo.org/api/records/{record}"
    try:
        with urllib.request.urlopen(api, timeout=30) as resp:  # noqa: S310
            files = json.loads(resp.read().decode("utf-8")).get("files", [])
    except (OSError, ValueError) as exc:
        raise DataFetchError(f"Cannot read Zenodo record {record}: {exc}") from exc
    names = [entry["key"] for entry in files]
    if filename in names:
        chosen = files[names.index(filename)]
    elif len(files) == 1:
        chosen = files[0]
    else:
        raise DataFetchError(
            f"Zenodo record {record} has no file '{filename}' "
            f"(available: {', '.join(names) or 'none'})"
        )
    return str(chosen["links"]["self"])


def _resolve_url(source: str, filename: str = "") -> str:
    """Resolve an HTTP(S)-downloadable URL from a source reference.

    Args:
        source: Source reference (URL, DOI, ``zenodo:<record>[/<file>]``).
        filename: Name of the wanted file, used to pick it inside a record.

    Returns:
        An HTTP(S) URL.

    Raises:
        DataFetchError: If no HTTP URL can be derived.
    """
    low = source.lower()
    if low.startswith("zenodo:"):
        record, _, name = source[len("zenodo:") :].partition("/")
        if not record.isdigit():
            raise DataFetchError(f"Malformed Zenodo reference: {source}")
        return _zenodo_file_url(record, name or filename)
    match = _ZENODO_RECORD_RE.search(source)
    if match:
        return _zenodo_file_url(match.group(1), filename)
    if low.startswith(("http://", "https://")):
        return source
    if low.startswith("doi:"):
        return "https://doi.org/" + source[4:]
    if "doi.org" in low:
        return source
    raise DataFetchError(f"Cannot resolve a download URL from source: {source}")


def _download_http(url: str, target: Path, timeout: int = 60) -> None:
    """Download ``url`` to ``target`` over HTTP(S)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            content_type = str(resp.headers.get("Content-Type", ""))
            wants_html = target.suffix.lower() in (".html", ".htm")
            if content_type.startswith("text/html") and not wants_html:
                raise DataFetchError(
                    f"{url} returned a web page instead of a data file; declare a "
                    "direct download link in --data-ref"
                )
            with target.open("wb") as out:
                shutil.copyfileobj(resp, out)
    except OSError as exc:
        raise DataFetchError(f"Download failed for {url}: {exc}") from exc


def _download_s3(source: str, target: Path) -> None:
    """Download an ``s3://bucket/key`` object to ``target`` (needs boto3)."""
    try:
        import boto3
    except ImportError as exc:
        raise DataFetchError(
            "S3 fetching requires 'boto3' (pip install boto3)."
        ) from exc

    rest = source[len("s3://") :]
    bucket, _, key = rest.partition("/")
    if not bucket or not key:
        raise DataFetchError(f"Malformed S3 URI: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    boto3.client("s3").download_file(bucket, key, str(target))


def fetch_datasets(
    manifest: dict[str, Any],
    dest_dir: Path,
    *,
    verify: bool = True,
) -> list[str]:
    """Fetch external datasets declared in a data manifest into ``dest_dir``.

    Entries without a ``source`` (locally excluded files with no external
    reference) are skipped. After download, each file's SHA256 is checked
    against the manifest when ``verify`` is ``True``.

    Args:
        manifest: Parsed ``data_manifest.json``.
        dest_dir: Directory to download datasets into (relative paths kept).
        verify: Whether to verify checksums after download.

    Returns:
        Relative paths of the datasets actually fetched.

    Raises:
        DataFetchError: On an unsupported source, download failure or
            checksum mismatch.
    """
    fetched: list[str] = []
    for entry in manifest.get("datasets", []):
        source = entry.get("source")
        if not source:
            continue
        rel = entry["path"]
        try:
            target = safe_join(dest_dir, rel)
        except ValueError as exc:
            raise DataFetchError(str(exc)) from exc
        source_type = entry.get("source_type", "unknown")

        if source_type in ("url", "zenodo", "doi"):
            _download_http(_resolve_url(source, Path(rel).name), target)
        elif source_type == "s3":
            _download_s3(source, target)
        elif source_type == "dvc":
            raise DataFetchError(
                "DVC datasets require the 'dvc' CLI; run 'dvc pull' manually."
            )
        else:
            raise DataFetchError(f"Unsupported data source: {source}")

        expected = entry.get("sha256")
        if verify and expected:
            actual = sha256_file(target)
            if actual != expected:
                target.unlink()
                raise DataFetchError(
                    f"Checksum mismatch for {rel}: expected {expected}, got {actual}"
                )
        fetched.append(rel)
    return fetched
