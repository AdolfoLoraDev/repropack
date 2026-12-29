"""Publishing helpers: CITATION.cff generation and Zenodo/OSF deposition.

Generates a Citation File Format (CFF 1.2.0) file from manifest metadata and
provides a thin client for depositing a ``.rpk`` to Zenodo or the OSF. Network
uploads require an API token (passed explicitly or via environment variable).
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import yaml

from repropack.core.manifest import Metadata, ReproPackManifest

# "Name Surname <email> (0000-0000-0000-0000)" — email and ORCID optional.
_AUTHOR_RE = re.compile(
    r"^\s*(?P<name>[^<(]+?)\s*"
    r"(?:<(?P<email>[^>]+)>)?\s*"
    r"(?:\((?P<orcid>\d{4}-\d{4}-\d{4}-\d{3}[\dX])\))?\s*$"
)


def parse_author(author: str) -> dict[str, str]:
    """Parse an author string into CFF fields.

    Args:
        author: e.g. ``"Ana Garcia <ana@x.org> (0000-0002-1825-0097)"``.

    Returns:
        Dict with ``name`` and optionally ``email`` / ``orcid``.
    """
    match = _AUTHOR_RE.match(author)
    if not match:
        return {"name": author.strip()}
    out: dict[str, str] = {"name": match.group("name").strip()}
    if match.group("email"):
        out["email"] = match.group("email").strip()
    if match.group("orcid"):
        out["orcid"] = f"https://orcid.org/{match.group('orcid')}"
    return out


def generate_citation_cff(manifest: ReproPackManifest) -> str:
    """Build a CITATION.cff (CFF 1.2.0) document from manifest metadata.

    Args:
        manifest: The package manifest.

    Returns:
        YAML string in Citation File Format.
    """
    meta: Metadata = manifest.metadata
    authors: list[dict[str, str]] = [parse_author(a) for a in meta.authors]
    if not authors:
        authors = [{"name": "Anonymous"}]

    cff: dict[str, Any] = {
        "cff-version": "1.2.0",
        "message": "If you use this research package, please cite it as below.",
        "title": meta.name,
        "date-released": meta.created_at.date().isoformat(),
        "authors": authors,
    }
    if meta.description:
        cff["abstract"] = meta.description
    if meta.git:
        cff["commit"] = meta.git.commit
        if meta.git.remote and meta.git.remote.startswith("http"):
            cff["repository-code"] = meta.git.remote

    return str(yaml.safe_dump(cff, sort_keys=False, allow_unicode=True))


def _load_manifest_from_rpk(rpk_path: Path) -> ReproPackManifest:
    """Read and parse the manifest from inside a ``.rpk`` archive."""
    with zipfile.ZipFile(rpk_path, "r") as zf:
        return ReproPackManifest.from_yaml(zf.read("repropack.yml").decode("utf-8"))


def write_citation(rpk_path: Path, output: Path | None = None) -> Path:
    """Generate a ``CITATION.cff`` next to the package (or at ``output``).

    Args:
        rpk_path: Path to the ``.rpk`` package.
        output: Optional explicit output path.

    Returns:
        Path to the written CITATION.cff.
    """
    manifest = _load_manifest_from_rpk(rpk_path)
    cff = generate_citation_cff(manifest)
    target = output or rpk_path.parent / "CITATION.cff"
    if output is None and target.exists() and target.read_text("utf-8") != cff:
        # Never clobber a citation file somebody wrote by hand.
        target = rpk_path.parent / f"{rpk_path.stem}.CITATION.cff"
    target.write_text(cff, encoding="utf-8")
    return target


def _api(
    method: str,
    url: str,
    token: str,
    *,
    payload: dict[str, Any] | None = None,
    upload: Path | None = None,
) -> dict[str, Any]:
    """Call a JSON API with a bearer token, optionally streaming a file body.

    The token travels in a header, never in the URL (URLs end up in logs).
    """
    headers = {"Authorization": f"Bearer {token}"}
    if upload is not None:
        headers["Content-Type"] = "application/octet-stream"
        headers["Content-Length"] = str(upload.stat().st_size)
        with upload.open("rb") as body:
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=3600) as resp:  # noqa: S310
                raw = resp.read()
    else:
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            raw = resp.read()
    result = json.loads(raw.decode("utf-8")) if raw else {}
    return result if isinstance(result, dict) else {}


def _zenodo_deposit(rpk_path: Path, token: str, sandbox: bool = False) -> str:
    """Create a **draft** Zenodo deposition containing the package.

    The draft is left unpublished on purpose: publishing mints a permanent DOI
    and is a decision for the author.

    Args:
        rpk_path: Path to the ``.rpk`` file.
        token: Zenodo API token.
        sandbox: Use the sandbox instance when ``True``.

    Returns:
        URL of the draft deposition.

    Raises:
        RuntimeError: On any API error.
    """
    host = "sandbox.zenodo.org" if sandbox else "zenodo.org"
    manifest = _load_manifest_from_rpk(rpk_path)
    creators = []
    for author in map(parse_author, manifest.metadata.authors):
        creator = {"name": author["name"]}
        if "orcid" in author:
            creator["orcid"] = author["orcid"].rsplit("/", 1)[1]
        creators.append(creator)
    metadata = {
        "metadata": {
            "title": manifest.metadata.name,
            "upload_type": "software",
            "description": manifest.metadata.description or manifest.metadata.name,
            "creators": creators or [{"name": "Anonymous"}],
        }
    }
    try:
        deposition = _api(
            "POST",
            f"https://{host}/api/deposit/depositions",
            token,
            payload=metadata,
        )
        filename = urllib.parse.quote(rpk_path.name)
        _api(
            "PUT",
            f"{deposition['links']['bucket']}/{filename}",
            token,
            upload=rpk_path,
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Zenodo deposition failed: {exc}") from exc
    return str(deposition["links"].get("html", f"https://{host}"))


def _osf_deposit(rpk_path: Path, token: str, sandbox: bool = False) -> str:
    """Create a private OSF project and upload the package to its storage.

    Args:
        rpk_path: Path to the ``.rpk`` file.
        token: OSF personal access token.
        sandbox: Use the OSF test instance when ``True``.

    Returns:
        URL of the created OSF project.

    Raises:
        RuntimeError: On any API error.
    """
    host = "api.test.osf.io" if sandbox else "api.osf.io"
    manifest = _load_manifest_from_rpk(rpk_path)
    payload = {
        "data": {
            "type": "nodes",
            "attributes": {
                "title": manifest.metadata.name,
                "category": "software",
                "description": manifest.metadata.description or manifest.metadata.name,
            },
        }
    }
    nodes = f"https://{host}/v2/nodes/"
    try:
        node = _api("POST", nodes, token, payload=payload)["data"]
        providers = _api("GET", f"{nodes}{node['id']}/files/", token)["data"]
        upload_url = providers[0]["links"]["upload"]
        query = urllib.parse.urlencode({"kind": "file", "name": rpk_path.name})
        joiner = "&" if "?" in upload_url else "?"
        _api("PUT", f"{upload_url}{joiner}{query}", token, upload=rpk_path)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"OSF deposition failed: {exc}") from exc
    return str(node.get("links", {}).get("html", f"https://{host}"))


def publish_package(
    rpk_path: Path,
    to: str = "citation",
    token: str | None = None,
    sandbox: bool = False,
) -> dict[str, str]:
    """Publish a package: always write CITATION.cff, optionally deposit.

    Args:
        rpk_path: Path to the ``.rpk`` package.
        to: ``citation`` (default), ``zenodo`` or ``osf``.
        token: API token (falls back to ``REPROPACK_<TARGET>_TOKEN`` env var).
        sandbox: Use the provider sandbox where supported.

    Returns:
        Dict describing the result (``citation`` path and optional ``url``).

    Raises:
        RuntimeError: If a remote target lacks a token, or on API errors.
        ValueError: If ``to`` is not a recognised target.
    """
    if to not in ("citation", "zenodo", "osf"):
        raise ValueError(f"Unknown publish target: {to}")

    result: dict[str, str] = {"citation": str(write_citation(rpk_path))}

    if to == "citation":
        return result

    resolved_token = token or os.environ.get(f"REPROPACK_{to.upper()}_TOKEN")
    if not resolved_token:
        raise RuntimeError(
            f"Publishing to {to} requires an API token. Pass --token or set "
            f"REPROPACK_{to.upper()}_TOKEN."
        )

    if to == "zenodo":
        result["url"] = _zenodo_deposit(rpk_path, resolved_token, sandbox=sandbox)
    else:  # osf
        result["url"] = _osf_deposit(rpk_path, resolved_token, sandbox=sandbox)

    return result
