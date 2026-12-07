import typing

from pydantic import BaseModel

from alws.perms import actions

__all__ = [
    'Contributor',
    'Manager',
    'Observer',
    'ProductMaintainer',
    'Signer',
    'ErrataAdmin',
    'PlatformAdmin',
    'Service',
    'SYSTEM_ROLES',
    'RolesList',
]


class Role(BaseModel):
    name: str
    actions: typing.List[str]


Manager = Role(
    name='manager',
    actions=[
        actions.ReadTeam.name,
        actions.ReadBuild.name,
        actions.GenKey.name,
        actions.AssignTeamRole.name,
        actions.RemoveFromTeam.name,
        actions.InviteToTeam.name,
        actions.LeaveTeam.name,
        actions.UpdateTeam.name,
        actions.CreateTeam.name,
        actions.DeleteTeam.name,
        actions.CreateBuild.name,
        actions.DeleteBuild.name,
        actions.CreatePlatform.name,
        actions.ReadPlatform.name,
        actions.UpdatePlatform.name,
        actions.DeletePlatform.name,
        actions.CreateProduct.name,
        actions.ReadProduct.name,
        actions.UpdateProduct.name,
        actions.DeleteProduct.name,
        actions.ReadSignKeyInfo.name,
        actions.UpdateTest.name,
        actions.DeleteTest.name,
    ],
)

Contributor = Role(
    name='contributor',
    actions=[
        actions.ReadTeam.name,
        actions.ReadBuild.name,
        actions.LeaveTeam.name,
        actions.CreateTeam.name,
        actions.CreateBuild.name,
        actions.CreateProduct.name,
        actions.ReadProduct.name,
        actions.ReadPlatform.name,
        actions.UpdateTest.name,
    ],
)

Observer = Role(
    name='observer',
    actions=[
        actions.ReadTeam.name,
        actions.ReadBuild.name,
        actions.LeaveTeam.name,
        actions.ReadPlatform.name,
        actions.ReadProduct.name,
    ],
)

ProductMaintainer = Role(
    name='product_maintainer',
    actions=[
        actions.ReadTeam.name,
        actions.GenKey.name,
        actions.ReadBuild.name,
        actions.LeaveTeam.name,
        actions.CreateTeam.name,
        actions.CreateBuild.name,
        actions.CreateProduct.name,
        actions.ReadProduct.name,
        actions.ReadPlatform.name,
        actions.ReleaseBuild.name,
        actions.ReleaseToProduct.name,
        actions.ReadSignKeyInfo.name,
        actions.DeleteRelease.name,
    ],
)

Signer = Role(
    name='signer',
    actions=[
        actions.ReadTeam.name,
        actions.ReadBuild.name,
        actions.LeaveTeam.name,
        actions.CreateTeam.name,
        actions.CreateBuild.name,
        actions.CreateProduct.name,
        actions.ReadProduct.name,
        actions.ReadPlatform.name,
        actions.SignBuild.name,
        actions.ReadSignKeyInfo.name,
        actions.UseSignKey.name,
    ],
)

# The roles below carry system-wide actions and take effect only in the
# default team. Their names must not end with the name of another role:
# fix_roles_actions() matches a team role to its definition by suffix.
ErrataAdmin = Role(
    name='errata_admin',
    actions=[actions.ManageErrata.name],
)

PlatformAdmin = Role(
    name='platform_admin',
    actions=[actions.ManagePlatforms.name],
)

Service = Role(
    name='service',
    actions=[actions.ActAsService.name],
)

# Only superusers can assign these, see alws.crud.user.can_edit_teams_roles
SYSTEM_ROLES = [ErrataAdmin, PlatformAdmin, Service]

RolesList = [
    Contributor,
    Observer,
    Manager,
    ProductMaintainer,
    Signer,
    ErrataAdmin,
    PlatformAdmin,
    Service,
]
