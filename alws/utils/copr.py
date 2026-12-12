import re
import typing

from alws.config import settings
from alws.errors import ProductError
from alws.models import Product, Repository
from alws.utils.pulp_client import PulpClient

__all__ = [
    'create_product_repo',
    'get_product_repo_name',
    'create_product_sign_key_repo',
    'generate_repo_config',
    'get_clean_copr_chroot',
    'get_copr_chroot_repo_key',
    'make_copr_plugin_response',
]


def generate_repo_config(
    repo: Repository,
    product_name: str,
    ownername: str,
) -> str:
    # we should clean "http" protocol from host url
    clean_host_name = re.sub(r'^(http|https)://', '', settings.pulp_host)
    if 'debug-dr' in repo.url:
        repo_url = re.sub(
            '(x86_64|aarch64|ppc64le|i386|i686|s390x)-debug-dr',
            '$basearch-debug-dr',
            repo.url,
        )
    else:
        repo_url = re.sub(
            '(x86_64|aarch64|ppc64le|i386|i686|s390x)-dr',
            '$basearch-dr',
            repo.url,
        )
    repo_url = re.sub('almalinux-(8|9|10)', 'almalinux-$releasever', repo_url)
    config_template = (
        f"[copr:{clean_host_name}:{ownername}:{product_name}]\n"
        f"name=Copr repo for {product_name} {repo.arch} owned by {ownername}\n"
        f"baseurl={repo_url}\n"
        "type=rpm-md\n"
        "skip_if_unavailable=True\n"
        "gpgcheck=0\n"
        "enabled=1\n"
        "enabled_metadata=1\n"
    )
    return config_template


def get_copr_chroot_repo_key(repo_name: str) -> str:
    # we should return repositories by "distr_name-distr_ver-arch" key
    # e.g.: test_user-test_product-AlmaLinux-8-i686-dr -> "epel-8-i686"
    repo_name = repo_name.lower().replace('-almalinux-', '-epel-')
    start_index = -4
    if repo_name.endswith('debug-dr'):
        start_index = -5
    chroot_repo_key = '-'.join(repo_name.split('-')[start_index:-1])
    return chroot_repo_key


def make_copr_plugin_response(
    db_products: typing.List[Product],
) -> typing.List[dict]:
    result = []
    for db_product in db_products:
        product_dict = {
            'name': db_product.name,
            'full_name': db_product.full_name,
            'description': db_product.description,
            'ownername': db_product.owner.username,
            'chroot_repos': {
                get_copr_chroot_repo_key(repo.name): repo.url
                for repo in db_product.repositories
            },
        }
        result.append(product_dict)
    return result


def get_clean_copr_chroot(copr_chroot: str) -> str:
    # for "AlmaLinux" distribution dnf COPR plugin use "EPEL" distribution
    if 'epel' in copr_chroot:
        copr_chroot = copr_chroot.replace('epel', 'almalinux')
    return f"{copr_chroot}-dr"


def get_product_repo_name(
    product_name: str,
    ownername: str,
    platform_name: str,
    arch: str,
    is_debug: bool,
    product_id: typing.Optional[int] = None,
) -> str:
    """
    Returns the name of a product repository. Owner and product names may
    contain hyphens, so names made of them alone can be the same for two
    products; the product ID in front of them makes the name unique.
    Without a product ID the legacy name is returned, which repositories
    of existing products keep.
    """
    debug_suffix = '-debug' if is_debug else ''
    repo_name = (
        f'{ownername}-{product_name}-{platform_name}-{arch}{debug_suffix}-dr'
    )
    if product_id is not None:
        repo_name = f'{product_id}-{repo_name}'
    return repo_name


async def create_product_repo(
    pulp_client: PulpClient,
    product_name: str,
    ownername: str,
    platform_name: str,
    arch: str,
    is_debug: bool,
    product_id: typing.Optional[int] = None,
    product_repo_hrefs: typing.Collection[str] = (),
    taken_repo_names: typing.Collection[str] = (),
) -> typing.Tuple[str, str, str, str, str, bool]:
    """
    Creates a product repository in Pulp. A repository with the same name
    that already exists in Pulp is used if it is one of the product's own
    repositories, given by their Pulp hrefs. A repository whose name
    starts with the product ID is used as well, unless the name is in
    taken_repo_names, the names of repositories of others: such a name
    belongs to the product only, so the repository is left over from an
    earlier attempt to create it that failed. A legacy name of another
    product can look like it, e.g. of owner "42-alice", which is why
    the names of others are checked.
    """
    repo_name = get_product_repo_name(
        product_name,
        ownername,
        platform_name,
        arch,
        is_debug,
        product_id=product_id,
    )
    export_path = (
        f"{product_name}/{platform_name}/{'debug/' if is_debug else ''}{arch}/"
    )
    pulp_repo = await pulp_client.get_rpm_repository(repo_name)
    if pulp_repo:
        repo_href = pulp_repo['pulp_href']
        is_left_over = (
            product_id is not None and repo_name not in taken_repo_names
        )
        if repo_href not in product_repo_hrefs and not is_left_over:
            raise ProductError(
                f'Repository {repo_name} already exists and does not '
                f'belong to product {product_name}'
            )
        distro = await pulp_client.get_rpm_distro(f'{repo_name}-distro')
        distro_url = distro['base_url'] if distro else ''
        if not distro_url:
            distro_url = await pulp_client.create_rpm_distro(
                name=repo_name,
                repository=repo_href,
                base_path_start='copr',
            )
        return repo_name, distro_url, arch, repo_href, export_path, is_debug
    repo_url, repo_href = await pulp_client.create_rpm_repository(
        repo_name,
        auto_publish=False,
        create_publication=True,
        base_path_start='copr',
        layout=settings.pulp_production_repo_layout.value,
    )
    return repo_name, repo_url, arch, repo_href, export_path, is_debug


async def create_product_sign_key_repo(
    pulp_client: PulpClient,
    owner_name: str,
    product_name: str,
    product_id: typing.Optional[int] = None,
) -> typing.Tuple[str, str, str]:
    sign_key_repo_name = f'{owner_name}-{product_name}-sign-key-repo'
    if product_id is not None:
        # see get_product_repo_name()
        sign_key_repo_name = f'{product_id}-{sign_key_repo_name}'
    repo_url, repo_href = await pulp_client.create_sign_key_repo(
        sign_key_repo_name
    )
    return sign_key_repo_name, repo_url, repo_href
