import datetime
import typing

from pydantic import BaseModel, BeforeValidator, ConfigDict, field_validator
from typing_extensions import Annotated

from alws.schemas.perf_stats_schema import PerformanceStats
from alws.schemas.platform_schema import Platform
from alws.schemas.user_schema import PublicUser

__all__ = [
    'Release',
    'ReleaseCommitResult',
    'ReleaseCreate',
    'ReleasePlanUpdate',
    'ReleaseUpdate',
]


class ReleaseProduct(BaseModel):
    id: int
    name: str
    title: typing.Optional[str] = None
    description: typing.Optional[str] = None
    is_community: bool

    class Config:
        from_attributes = True


class Release(BaseModel):
    id: int
    status: int
    build_ids: typing.List[int]
    build_task_ids: typing.Optional[typing.List[int]] = []
    plan: typing.Optional[typing.Dict[str, typing.Any]] = None
    owner: PublicUser
    platform: Platform
    product: ReleaseProduct
    performance_stats: typing.Optional[typing.List[PerformanceStats]] = None
    created_at: typing.Optional[datetime.datetime] = None

    class Config:
        from_attributes = True


class ReleaseResponse(BaseModel):
    releases: typing.List[Release]
    total_releases: typing.Optional[int] = None
    current_page: typing.Optional[int] = None


class ReleaseCreate(BaseModel):
    builds: typing.List[int]
    build_tasks: typing.Optional[typing.List[int]] = None
    platform_id: int
    product_id: int


def _as_str(value: typing.Any) -> typing.Any:
    # the frontend may send numbers, the plan keeps them as strings
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


TextOrNumber = Annotated[str, BeforeValidator(_as_str)]


class _PlanItem(BaseModel):
    # the plan carries more keys than are read here, they are kept as is
    model_config = ConfigDict(extra='allow')


class ReleasePlanPackageInfo(_PlanItem):
    artifact_href: str
    name: str
    epoch: TextOrNumber
    version: str
    release: str
    arch: str
    full_name: str


class ReleasePlanPackage(_PlanItem):
    package: ReleasePlanPackageInfo
    repositories: typing.List[typing.Dict[str, typing.Any]] = []


class ReleasePlanModuleInfo(_PlanItem):
    name: str
    stream: TextOrNumber
    version: TextOrNumber
    context: str
    arch: str


class ReleasePlanModule(_PlanItem):
    module: ReleasePlanModuleInfo
    repositories: typing.List[typing.Dict[str, typing.Any]] = []


class ReleasePlanErrata(_PlanItem):
    id: str
    platform_id: int


class ReleasePlanUpdate(_PlanItem):
    """
    A release plan edited by a client.

    What is released, and where to, is taken from the database when the
    release is committed; the plan only selects among it.
    """

    packages: typing.List[ReleasePlanPackage] = []
    repositories: typing.List[typing.Dict[str, typing.Any]] = []
    modules: typing.List[ReleasePlanModule] = []
    errata: typing.List[ReleasePlanErrata] = []

    @field_validator('errata', mode='before')
    @classmethod
    def errata_validator(cls, value):
        # the errata list of the plan is read as a list, never null
        return value or []

    @field_validator('modules', mode='before')
    @classmethod
    def modules_validator(cls, value):
        # a plan without modules has an empty object in place of the list
        return value or []


class ReleaseUpdate(BaseModel):
    builds: typing.Optional[typing.List[int]] = None
    build_tasks: typing.Optional[typing.List[int]] = None
    plan: typing.Optional[ReleasePlanUpdate] = None


class ReleaseCommitResult(BaseModel):
    message: str
