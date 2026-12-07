import logging
import typing

from alws.models import User
from alws.perms.actions import ActionsMaskMapping


def has_team_action(team: typing.Any, user: User, action: str) -> bool:
    """
    Tells if the user holds a role of the team that allows the action.

    Unlike can_perform() it looks at the team roles only, so it also works
    for objects without an owner and for actions not bound to an object.
    The user roles, the team roles and the actions of the user roles
    must be loaded already.
    """
    if action not in ActionsMaskMapping:
        raise ValueError(
            f'Cannot detect if user can perform action: '
            f'{action} is missing in mapping'
        )
    if user.is_superuser:
        return True
    if team is None:
        return False
    team_role_ids = {role.id for role in team.roles}
    return any(
        role.id in team_role_ids
        and action in {act.name for act in role.actions}
        for role in user.roles
    )


def can_perform(obj: typing.Any, user: User, action: str) -> bool:
    if action not in ActionsMaskMapping:
        raise ValueError(
            f'Cannot detect if user can perform action: '
            f'{action} is missing in mapping'
        )

    if user.is_superuser:
        return True

    action_mask = ActionsMaskMapping[action]

    # Need to find intersection between user and object groups
    if not hasattr(obj, 'roles') and not hasattr(obj, 'team'):
        raise ValueError('Cannot detect object roles')
    obj_roles = []
    if hasattr(obj, 'roles'):
        obj_roles.extend(obj.roles)
    # Objects created before owners and teams were introduced may have
    # neither: they get no team roles and are nobody's own
    team = getattr(obj, 'team', None)
    if team is not None:
        obj_roles.extend(team.roles)

    logging.debug('Object roles: %s', str(obj_roles))
    logging.debug('User roles: %s', str(user.roles))

    groups_intersection = list(set(user.roles) & set(obj_roles))
    logging.debug(
        'Intersection between object and user roles: %s',
        str(groups_intersection),
    )
    object_permissions = obj.permissions_triad
    owner = getattr(obj, 'owner', None)
    if owner is not None and owner.id == user.id:
        is_performable = bool(object_permissions.owner & action_mask)
    else:
        if groups_intersection:
            is_performable = bool(object_permissions.group & action_mask)
        else:
            is_performable = bool(object_permissions.other & action_mask)

    if not is_performable:
        return False

    is_allowed = False
    for group in groups_intersection:
        action_names = {act.name for act in group.actions}
        logging.debug(
            'Action names for group %s: %s',
            group.name,
            str(action_names),
        )
        is_allowed = action in action_names
        if is_allowed:
            break

    return is_allowed
