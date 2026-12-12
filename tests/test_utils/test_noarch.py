from alws import models
from alws.utils.noarch import _repoint_artifact


def _artifact(href: str, meta: dict) -> models.BuildTaskArtifact:
    return models.BuildTaskArtifact(
        name="test-package-1.0-1.noarch.rpm",
        type="rpm",
        href=href,
        meta=meta,
    )


def test_repointed_artifact_keeps_checksum_as_built():
    artifact = _artifact("href-x86_64", {"name": "test", "sha256": "a" * 64})

    _repoint_artifact(artifact, "href-aarch64", "cas")

    assert artifact.href == "href-aarch64"
    assert artifact.cas_hash == "cas"
    assert "sha256" not in artifact.meta
    assert artifact.meta == {"name": "test", "built_sha256": "a" * 64}


def test_artifact_repointed_again_keeps_first_checksum_as_built():
    artifact = _artifact("href-x86_64", {"sha256": "a" * 64})
    _repoint_artifact(artifact, "href-aarch64", "cas")

    _repoint_artifact(artifact, "href-ppc64le", "cas")

    assert artifact.meta == {"built_sha256": "a" * 64}


def test_artifact_pointed_to_its_own_package_is_unchanged():
    artifact = _artifact("href-x86_64", {"sha256": "a" * 64})

    _repoint_artifact(artifact, "href-x86_64", "cas")

    assert artifact.meta == {"sha256": "a" * 64}
