import typing

from pydantic import BaseModel

__all__ = [
    'LoginGithub',
    'PublicUser',
    'User',
    'UserListItem',
    'UserOpResult',
]


class LoginGithub(BaseModel):
    code: str


class PublicUser(BaseModel):
    """User fields that are safe to return to any caller."""

    id: int
    username: str

    class Config:
        from_attributes = True


class UserListItem(PublicUser):
    """Entry of the users list.

    Contact and account details are filled in only for superusers;
    a regular user additionally sees the superuser flag of their own
    account, which the frontend uses to detect admin rights.
    """

    email: typing.Optional[str] = None
    is_active: typing.Optional[bool] = None
    is_superuser: typing.Optional[bool] = None


class User(BaseModel):
    id: int
    username: str
    email: str
    is_active: bool
    is_superuser: bool

    class Config:
        from_attributes = True


class UserUpdate(BaseModel):
    id: int
    is_active: typing.Optional[bool] = None
    is_verified: typing.Optional[bool] = None
    is_superuser: typing.Optional[bool] = None


class UserOpResult(BaseModel):
    success: bool
    message: typing.Optional[str] = None


class UserTeam(BaseModel):
    id: int
    name: str
