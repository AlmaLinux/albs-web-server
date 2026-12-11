import re
import typing

from pydantic import BaseModel, field_validator

from alws.schemas.platform_schema import Platform
from alws.schemas.repository_schema import Repository
from alws.schemas.team_schema import Team
from alws.schemas.user_schema import PublicUser

__all__ = ['ProductCreate', 'Product', 'ProductOpResult']

# The name goes into Pulp repository names, export paths and .repo files
PRODUCT_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,99}')


class ProductCreate(BaseModel):
    name: str
    owner_id: int
    title: str
    description: typing.Optional[str] = None
    platforms: typing.List[Platform] = []
    is_community: bool = True

    @field_validator('name')
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not PRODUCT_NAME_RE.fullmatch(value):
            raise ValueError(
                'Product name must start with a letter or a digit and may '
                'contain only letters, digits, ".", "_", "+" and "-", up '
                'to 100 characters'
            )
        return value


class ProductBuild(BaseModel):
    id: int

    class Config:
        from_attributes = True


class Product(BaseModel):
    id: int
    name: str
    title: typing.Optional[str] = None
    description: typing.Optional[str] = None
    # public reads return only the newest builds, builds_count counts all
    builds: typing.List[ProductBuild] = []
    builds_count: typing.Optional[int] = None
    repositories: typing.List[Repository] = []
    platforms: typing.List[Platform] = []
    owner: PublicUser
    team: Team
    is_community: bool

    class Config:
        from_attributes = True


class ProductResponse(BaseModel):
    products: typing.List[Product]
    total_products: typing.Optional[int] = None
    current_page: typing.Optional[int] = None


class ProductOpResult(BaseModel):
    success: bool
    message: typing.Optional[str] = None
