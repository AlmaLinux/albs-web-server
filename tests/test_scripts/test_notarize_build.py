import pytest

from scripts.notarize_build import validate_git_source

pytestmark = pytest.mark.anyio

COMMIT = '0123456789abcdef0123456789abcdef01234567'


@pytest.mark.parametrize(
    'url',
    [
        'https://git.almalinux.org/rpms/bash.git',
        'ssh://git@github.com/AlmaLinux/pkg.git',
        'git://example.com/pkg.git',
    ],
)
async def test_valid_sources(url: str):
    validate_git_source(url, COMMIT)


@pytest.mark.parametrize(
    'url, commit',
    [
        ('file:///etc', COMMIT),
        ('ext::sh -c id', COMMIT),
        ('/srv/repo', COMMIT),
        ('--upload-pack=id', COMMIT),
        ('https:///no-host', COMMIT),
        ('https://git.almalinux.org/rpms/bash.git', '--orphan=x'),
        ('https://git.almalinux.org/rpms/bash.git', 'main'),
        ('https://git.almalinux.org/rpms/bash.git', COMMIT + '\n'),
    ],
)
async def test_invalid_sources(url: str, commit: str):
    with pytest.raises(ValueError):
        validate_git_source(url, commit)
