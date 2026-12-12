from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alws.errors import PermissionDenied
from alws.models import BuildTask
from alws.routers import uploads as uploads_router
from alws.utils.modularity import IndexWrapper
from tests.mock_classes import BaseAsyncTestCase


@pytest.mark.usefixtures(
    "create_repo",
    "create_module_by_payload",
    "create_rpm_publication",
    "get_rpm_repo_by_params",
    "get_latest_version",
    "get_latest_repo_present_content",
    "get_latest_repo_removed_content",
    "get_removed_rpm_packages_from_latest_repo_version",
    "get_repo_modules",
    "get_by_href",
    "modify_repository",
    "upload_file",
    "upload_rpm_modules",
)
class TestUploadsEndpoints(BaseAsyncTestCase):
    async def test_module_upload_prod_repo(
        self,
        modules_yaml: bytes,
        product_with_repo,
    ):
        response = await self.make_request(
            "post",
            "/api/v1/uploads/upload_repometada/",
            files={"modules": modules_yaml},
            data={"repository": "almalinux-8-appstream-x86_64"},
        )
        message = f"Cannot upload module template:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message

    async def test_superuser_upload_may_change_shared_content(
        self,
        modules_yaml: bytes,
        product_with_repo,
        monkeypatch,
    ):
        created = []
        uploader_class = uploads_router.MetadataUploader

        def make_uploader(*args, **kwargs):
            uploader = uploader_class(*args, **kwargs)
            created.append(uploader)
            return uploader

        monkeypatch.setattr(uploads_router, "MetadataUploader", make_uploader)

        response = await self.make_request(
            "post",
            "/api/v1/uploads/upload_repometada/",
            files={"modules": modules_yaml},
            data={"repository": "almalinux-8-appstream-x86_64"},
        )

        message = f"Cannot upload module template:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        assert len(created) == 1
        assert created[0].can_change_shared_content is True

    async def test_module_upload_build_repo(
        self,
        async_session: AsyncSession,
        modules_yaml: bytes,
        base_platform,
        base_product,
        modular_build,
        start_modular_build,
    ):
        response = await self.make_request(
            "post",
            "/api/v1/uploads/upload_repometada/",
            files={"modules": modules_yaml},
            data={"repository": "AlmaLinux-8-i686-1-br"},
        )
        message = f"Cannot upload module template:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message

        build_task = (
            (
                await async_session.execute(
                    select(BuildTask)
                    .where(
                        BuildTask.build_id == modular_build.id,
                        BuildTask.arch == "i686",
                    )
                    .options(selectinload(BuildTask.rpm_modules))
                )
            )
            .scalars()
            .first()
        )
        rpm_modules = build_task.rpm_modules
        if not rpm_modules:
            assert False, "rpm_modules not found"
        module_index = IndexWrapper.from_template(modules_yaml.decode())
        modules = module_index.iter_modules()
        for rpm_module, module in zip(rpm_modules, modules):
            for attr in (
                "name",
                "version",
                "stream",
                "context",
                "arch",
            ):
                module_value = str(getattr(module, attr))
                db_module_value = str(getattr(rpm_module, attr))
                if module_value != db_module_value:
                    assert False, f"{module_value=} not equal to {db_module_value=}"

    async def test_build_repo_is_matched_by_exact_name(
        self,
        modules_yaml: bytes,
        base_platform,
        base_product,
        modular_build,
        start_modular_build,
    ):
        for repository in (
            "lmaLinux-8-i686-1-br",
            "almalinux-8-i686-1-br",
            "AlmaLinux_8-i686-1-br",
        ):
            response = await self.make_request(
                "post",
                "/api/v1/uploads/upload_repometada/",
                files={"modules": modules_yaml},
                data={"repository": repository},
            )
            assert response.status_code == self.status_codes.HTTP_200_OK
            assert "couldn't find" in response.json()["error"], repository


@pytest.mark.anyio
async def test_upload_needs_permission_on_every_product_of_repo(monkeypatch):
    allowed = SimpleNamespace(name="allowed")
    denied = SimpleNamespace(name="denied")
    user = SimpleNamespace(id=1, is_superuser=False)
    uploads = []

    async def get_user(*args, **kwargs):
        return user

    async def get_repo_products(session, repository):
        assert repository == "shared-x86_64"
        return [allowed, denied]

    class Uploader:
        def __init__(self, *args, **kwargs):
            pass

        async def process_uploaded_files(self, *args):
            uploads.append(args)
            return ["modules.yaml"]

    monkeypatch.setattr(uploads_router.user_crud, "get_user", get_user)
    monkeypatch.setattr(
        uploads_router.products_crud, "get_repo_products", get_repo_products
    )
    monkeypatch.setattr(
        uploads_router,
        "can_perform",
        lambda obj, *args: obj is allowed,
    )
    monkeypatch.setattr(uploads_router, "MetadataUploader", Uploader)

    with pytest.raises(PermissionDenied):
        await uploads_router.upload_repometada(
            modules=object(),
            repository="shared-x86_64",
            session=None,
            user=user,
        )
    assert not uploads
