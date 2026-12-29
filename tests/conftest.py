"""Shared fixtures: the unit suite never touches the network."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)  # type: ignore[misc]
def _offline(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub image digests and lock resolution unless a test opts out."""
    if any(
        request.node.get_closest_marker(m) for m in ("network", "docker", "apptainer")
    ):
        return
    monkeypatch.setattr(
        "repropack.core.capture.get_base_image_digest",
        lambda image, platform="linux/amd64": f"{image}@sha256:{'0' * 64}",
    )
    monkeypatch.setattr(
        "repropack.utils.lockfiles._compile_lock", lambda *args, **kwargs: None
    )
