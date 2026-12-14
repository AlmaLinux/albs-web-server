import uuid

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alws.crud import products as products_crud
from alws.dramatiq.products import _perform_product_modification
from alws.models import Build, Product, ProductBuilds
from alws.utils.pulp_client import PulpClient
from tests.mock_classes import BaseAsyncTestCase


@pytest.mark.usefixtures(
    "base_platform",
    "create_repo",
)
class TestProductsEndpoints(BaseAsyncTestCase):
    async def test_product_create(
        self,
        product_create_payload,
        create_file_repository,
        get_rpm_repository,
    ):
        response = await self.make_request(
            "post",
            "/api/v1/products/",
            json=product_create_payload,
        )
        message = self.get_assertion_message(
            response.text,
            "Cannot create product:",
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, message

    async def test_add_platfroms_to_product(
        self,
        user_product: Product,
        add_platfroms_to_product_payload,
        get_rpm_repository,
    ):
        endpoint = f"/api/v1/products/{user_product.id}/add-platforms/"
        response = await self.make_request(
            "post",
            endpoint,
            json=add_platfroms_to_product_payload,
        )

        assert response.status_code == self.status_codes.HTTP_201_CREATED

    async def test_add_to_product(
        self,
        regular_build: Build,
        user_product: Product,
        async_session: AsyncSession,
    ):
        product_id = user_product.id
        product_name = user_product.name
        build_id = regular_build.id
        endpoint = f"/api/v1/products/add/{build_id}/{product_name}/"
        response = await self.make_request("post", endpoint)

        message = self.get_assertion_message(
            response.text,
            "Cannot add build to product:",
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, message

        # dramatic.Actor.send is monkeypatched to return None.
        # That's why we manually call _perform_product_modification here.
        # In case there's an error in add_to_product, it will be raised and
        # the test will be reported as failed.
        await _perform_product_modification(build_id, product_id, "add")
        await async_session.commit()
        await async_session.refresh(user_product, attribute_names=['builds'])
        assert user_product.builds[0].id == build_id, message

    async def test_remove_from_product(
        self,
        user_product: Product,
        async_session: AsyncSession,
    ):
        product_id = user_product.id
        product_name = user_product.name
        # We remove the build created in the previous test
        build_id = 1
        endpoint = f"/api/v1/products/remove/{build_id}/{product_name}/"
        response = await self.make_request("post", endpoint)

        message = self.get_assertion_message(
            response.text,
            "Cannot remove build from product:",
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        await _perform_product_modification(build_id, product_id, "remove")
        db_product = (
            (
                await async_session.execute(
                    select(Product)
                    .where(Product.id == product_id)
                    .options(selectinload(Product.builds))
                )
            )
            .scalars()
            .first()
        )

        # At this point, db_product shouldn't have any build
        assert not db_product.builds, message

    async def test_user_product_remove_when_build_is_running(
        self,
        async_session: AsyncSession,
        user_product: Product,
        regular_build_with_user_product: Build,
    ):
        endpoint = f"/api/v1/products/{user_product.id}/remove/"
        response = await self.make_request("delete", endpoint)
        assert (
            response.status_code == self.status_codes.HTTP_400_BAD_REQUEST
        ), response.text
        # we need to delete active build for further product deletion
        for task in regular_build_with_user_product.tasks:
            await async_session.delete(task)
        await async_session.delete(regular_build_with_user_product)
        await async_session.commit()

    async def test_user_product_remove(
        self,
        user_product: Product,
        get_rpm_repositories,
        get_file_repositories,
        get_rpm_distros,
        get_file_distros,
        delete_by_href,
    ):
        endpoint = f"/api/v1/products/{user_product.id}/remove/"
        response = await self.make_request("delete", endpoint)
        message = self.get_assertion_message(
            response.text,
            "Cannot remove product:",
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, message

    async def test_user_product_remove_keeps_other_products_entities(
        self,
        async_session: AsyncSession,
        user_product: Product,
        monkeypatch,
    ):
        db_product = (
            (
                await async_session.execute(
                    select(Product)
                    .where(Product.id == user_product.id)
                    .options(selectinload(Product.repositories))
                )
            )
            .scalars()
            .first()
        )
        # RPM repositories have an RPM distribution, the sign key repository
        # is a file repository and has a file distribution
        rpm_repos = [
            repo for repo in db_product.repositories if repo.type != "sign_key"
        ]
        sign_key_repos = [
            repo for repo in db_product.repositories if repo.type == "sign_key"
        ]
        src_repos = [repo for repo in rpm_repos if repo.arch == "src"]
        assert rpm_repos, "The product has no RPM repositories"
        assert sign_key_repos, "The product has no sign key repository"
        assert src_repos, "The product has no src repository"

        def make_distros(endpoint: str, repos):
            distros = []
            for index, repo in enumerate(repos):
                # a distribution that does not follow the naming convention
                # still has to be recognized by the repository it serves
                name = repo.name if repo in src_repos else f"{repo.name}-distro"
                distros.append({
                    "pulp_href": f"{endpoint}{index}/",
                    "name": name,
                    "repository": repo.pulp_href,
                })
            return distros

        def make_pulp_repos(repos):
            return [
                {"pulp_href": repo.pulp_href, "name": repo.name}
                for repo in repos
            ]

        rpm_distro_endpoint = "/pulp/api/v3/distributions/rpm/rpm/"
        file_distro_endpoint = "/pulp/api/v3/distributions/file/file/"
        rpm_distros = make_distros(rpm_distro_endpoint, rpm_repos)
        file_distros = make_distros(file_distro_endpoint, sign_key_repos)

        expected_hrefs = {repo.pulp_href for repo in db_product.repositories}
        expected_hrefs.update(
            distro["pulp_href"] for distro in rpm_distros + file_distros
        )

        # entities of a different product whose name starts with the same
        # string, they must be left untouched
        foreign_prefix = f"{db_product.pulp_base_distro_name}-extra"
        foreign_rpm_repo = {
            "pulp_href": "/pulp/api/v3/repositories/rpm/rpm/foreign/",
            "name": f"{foreign_prefix}-almalinux-8-x86_64-dr",
        }
        foreign_rpm_distro = {
            "pulp_href": f"{rpm_distro_endpoint}foreign/",
            "name": f"{foreign_rpm_repo['name']}-distro",
            "repository": foreign_rpm_repo["pulp_href"],
        }
        foreign_file_repo = {
            "pulp_href": "/pulp/api/v3/repositories/file/file/foreign/",
            "name": f"{foreign_prefix}-sign-key-repo",
        }
        foreign_file_distro = {
            "pulp_href": f"{file_distro_endpoint}foreign/",
            "name": f"{foreign_file_repo['name']}-distro",
            "repository": foreign_file_repo["pulp_href"],
        }

        def make_search(entities):
            async def func(*_, **kwargs):
                prefix = kwargs["name__startswith"]
                return [
                    entity
                    for entity in entities
                    if entity["name"].startswith(prefix)
                ]

            return func

        deleted_hrefs = []

        async def delete_by_href(*args, **_):
            deleted_hrefs.append(args[1])
            return {"pulp_href": f"/pulp/api/v3/tasks/{uuid.uuid4()}/"}

        patched_entities = {
            "get_rpm_repositories": make_pulp_repos(rpm_repos)
            + [foreign_rpm_repo],
            "get_file_repositories": make_pulp_repos(sign_key_repos)
            + [foreign_file_repo],
            "get_rpm_distros": rpm_distros + [foreign_rpm_distro],
            "get_file_distros": file_distros + [foreign_file_distro],
        }
        for method, entities in patched_entities.items():
            monkeypatch.setattr(PulpClient, method, make_search(entities))
        monkeypatch.setattr(PulpClient, "delete_by_href", delete_by_href)

        endpoint = f"/api/v1/products/{user_product.id}/remove/"
        response = await self.make_request("delete", endpoint)
        message = self.get_assertion_message(
            response.text,
            "Cannot remove product:",
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        foreign_hrefs = {
            foreign_rpm_repo["pulp_href"],
            foreign_rpm_distro["pulp_href"],
            foreign_file_repo["pulp_href"],
            foreign_file_distro["pulp_href"],
        }
        assert not foreign_hrefs & set(deleted_hrefs)
        assert set(deleted_hrefs) == expected_hrefs


@pytest.mark.usefixtures(
    "base_platform",
    "create_repo",
)
class TestProductBuildsProjection(BaseAsyncTestCase):
    """`builds` must stay serializable while it is loaded id-only.

    get_products() narrows Product.builds to the id column, which is all
    product_schema.ProductBuild exposes. Touching any other Build attribute
    on those instances would now emit a lazy load and blow up under asyncio,
    so this pins the contract the frontend reads.
    """

    async def test_product_listing_still_reports_build_ids(
        self,
        regular_build: Build,
        user_product: Product,
        async_session: AsyncSession,
    ):
        build_id = regular_build.id
        await self.make_request(
            "post",
            f"/api/v1/products/add/{build_id}/{user_product.name}/",
        )
        await _perform_product_modification(build_id, user_product.id, "add")
        await async_session.commit()

        for endpoint in (
            f"/api/v1/products/{user_product.id}/",
            "/api/v1/products/?pageNumber=1",
        ):
            response = await self.make_request("get", endpoint)
            message = f"Cannot get {endpoint}:\n{response.text}"
            assert response.status_code == self.status_codes.HTTP_200_OK, (
                message
            )
            payload = response.json()
            products = (
                payload["products"] if "pageNumber" in endpoint else [payload]
            )
            listed = next(
                product
                for product in products
                if product["id"] == user_product.id
            )
            message = f"Build {build_id} is missing from {endpoint}"
            assert build_id in [
                build["id"] for build in listed["builds"]
            ], message

    async def test_public_reads_return_newest_builds_only(
        self,
        user_product: Product,
        async_session: AsyncSession,
        monkeypatch,
    ):
        monkeypatch.setattr(products_crud, "PRODUCT_BUILDS_LIMIT", 2)
        builds = [Build(mock_options={}) for _ in range(3)]
        async_session.add_all(builds)
        await async_session.flush()
        await async_session.execute(
            insert(ProductBuilds),
            [
                {"product_id": user_product.id, "build_id": build.id}
                for build in builds
            ],
        )
        await async_session.commit()
        total = (
            await async_session.execute(
                select(func.count()).where(
                    ProductBuilds.c.product_id == user_product.id
                )
            )
        ).scalar()
        newest = sorted((build.id for build in builds), reverse=True)[:2]

        self.headers = {}
        for endpoint in (
            f"/api/v1/products/{user_product.id}/",
            "/api/v1/products/?pageNumber=1",
            "/api/v1/products/",
        ):
            response = await self.make_request("get", endpoint)
            message = f"Cannot get {endpoint}:\n{response.text}"
            assert (
                response.status_code == self.status_codes.HTTP_200_OK
            ), message
            payload = response.json()
            if "pageNumber" in endpoint:
                payload = payload["products"]
            elif isinstance(payload, dict):
                payload = [payload]
            listed = next(
                product
                for product in payload
                if product["id"] == user_product.id
            )
            message = f"Wrong builds in {endpoint}: {listed['builds']}"
            assert [
                build["id"] for build in listed["builds"]
            ] == newest, message
            assert listed["builds_count"] == total
