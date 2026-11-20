"""
Every route that changes state must say who may call it.

A route passes when one of its dependencies checks the caller's rights
(a system-wide role or superuser), or when it is listed in
CHECKED_IN_HANDLER: those check permissions on the object they change, in
the handler or in the crud function it calls, and each entry names the call
that makes the check, which has to stay in the handler's source.

A new mutating route fails this test until it gets a permission dependency
or a reviewed entry here.
"""

import inspect

from fastapi.routing import APIRoute, APIWebSocketRoute

from alws.app import app
from alws.auth import get_current_superuser, get_current_user
from alws.perms.dependencies import (
    require_build_node,
    require_errata_admin,
    require_platform_admin,
    require_service,
)

MUTATING_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}

PERMISSION_DEPENDENCIES = {
    get_current_superuser,
    require_build_node,
    require_errata_admin,
    require_platform_admin,
    require_service,
}

AUTH_DEPENDENCIES = PERMISSION_DEPENDENCIES | {get_current_user}

# (method, path): (call that must appear in the handler, where the check is)
CHECKED_IN_HANDLER = {
    ('POST', '/api/v1/builds/'): (
        'create_build',
        'crud.build.create_build: CreateBuild on the product',
    ),
    ('POST', '/api/v1/builds/get_module_preview/'): (
        'get_module_preview',
        'read-only: renders a module preview, changes nothing',
    ),
    ('PATCH', '/api/v1/builds/{build_id}/restart-failed'): (
        'check_build_permission',
        'CreateBuild on the build team',
    ),
    ('PATCH', '/api/v1/builds/{build_id}/cancel'): (
        'check_build_permission',
        'CreateBuild on the build team',
    ),
    ('PATCH', '/api/v1/builds/{build_id}/parallel-restart-failed'): (
        'check_build_permission',
        'CreateBuild on the build team',
    ),
    ('DELETE', '/api/v1/builds/{build_id}/remove'): (
        'check_build_permission',
        'DeleteBuild on the build team',
    ),
    ('POST', '/api/v1/products/'): (
        '_check_product_create',
        'owner is the caller; joining an existing team needs UpdateTeam',
    ),
    ('POST', '/api/v1/products/{product_id}/gen-sign-key/'): (
        'create_gen_key_task',
        'crud.sign_task.create_gen_key_task: GenKey on the product',
    ),
    ('POST', '/api/v1/products/{product_id}/add-platforms/'): (
        'add_platform_to_product',
        'crud.products.add_platform_to_product: UpdateProduct',
    ),
    ('POST', '/api/v1/products/add/{build_id}/{product}/'): (
        'modify_product',
        'crud.products.modify_product: UpdateProduct',
    ),
    ('POST', '/api/v1/products/remove/{build_id}/{product}/'): (
        'modify_product',
        'crud.products.modify_product: UpdateProduct',
    ),
    ('DELETE', '/api/v1/products/{product_id}/remove/'): (
        'remove_product',
        'crud.products.remove_product: DeleteProduct',
    ),
    ('POST', '/api/v1/releases/new/'): (
        'create_release',
        'release planner: ReleaseBuild on builds, ReleaseToProduct',
    ),
    ('PUT', '/api/v1/releases/{release_id}/'): (
        'update_release',
        'release planner: ReleaseToProduct on the release',
    ),
    ('POST', '/api/v1/releases/{release_id}/commit/'): (
        '_check_release_permission',
        'ReleaseToProduct on the release, before it is marked in progress',
    ),
    ('POST', '/api/v1/releases/{release_id}/revert/'): (
        '_check_release_permission',
        'ReleaseToProduct on the release, before it is marked in progress',
    ),
    ('DELETE', '/api/v1/releases/{release_id}/delete'): (
        'remove_release',
        'crud.release.remove_release: DeleteRelease',
    ),
    ('POST', '/api/v1/sign-tasks/'): (
        'create_sign_task',
        'crud.sign_task.create_sign_task: SignBuild and UseSignKey',
    ),
    ('POST', '/api/v1/sign-tasks/sync_sign_task/'): (
        'can_use_key_for_sync_sign',
        'service accounts, or UseSignKey on the key',
    ),
    ('POST', '/api/v1/teams/{team_id}/members/add/'): (
        'update_members',
        'crud.teams.update_members: UpdateTeam',
    ),
    ('POST', '/api/v1/teams/{team_id}/members/remove/'): (
        'update_members',
        'crud.teams.update_members: UpdateTeam',
    ),
    ('POST', '/api/v1/teams/create/'): (
        'is_superuser',
        'any user may create a team, owned by the caller unless superuser',
    ),
    ('DELETE', '/api/v1/teams/{team_id}/remove/'): (
        'remove_team',
        'crud.teams.remove_team: DeleteTeam',
    ),
    ('PUT', '/api/v1/tests/build/{build_id}/restart'): (
        'check_build_permission',
        'CreateBuild on the build team',
    ),
    ('PUT', '/api/v1/tests/build_task/{build_task_id}/restart'): (
        'check_build_permission',
        'CreateBuild on the build team',
    ),
    ('PUT', '/api/v1/tests/build/{build_id}/cancel'): (
        'check_build_permission',
        'CreateBuild on the build team',
    ),
    ('POST', '/api/v1/uploads/upload_repometada/'): (
        'can_perform',
        'ReleaseToProduct on the product owning the repository',
    ),
    ('PATCH', '/api/v1/users/{user_id}/roles/add'): (
        'add_roles',
        'crud.user.can_edit_teams_roles: AssignTeamRole, superuser-only '
        'for system roles and roles of no team',
    ),
    ('PATCH', '/api/v1/users/{user_id}/roles/remove'): (
        'remove_roles',
        'crud.user.can_edit_teams_roles: AssignTeamRole, superuser-only '
        'for system roles and roles of no team',
    ),
    ('POST', '/api/v1/test_repositories/create/'): (
        'check_repository_create_permission',
        'owner of the team, or a team role other than observer',
    ),
    ('PATCH', '/api/v1/test_repositories/{repository_id}/'): (
        'update_repository',
        'crud.test_repository.update_repository: UpdateTest',
    ),
    ('DELETE', '/api/v1/test_repositories/{repository_id}/remove/'): (
        'delete_repository',
        'crud.test_repository.delete_repository: DeleteTest',
    ),
    ('POST', '/api/v1/test_repositories/{repository_id}/packages/create/'): (
        'check_package_mapping_permission',
        'UpdateTest on the repository',
    ),
    (
        'POST',
        '/api/v1/test_repositories/{repository_id}/packages/bulk_create/',
    ): (
        'check_package_mapping_permission',
        'UpdateTest on the repository',
    ),
    ('DELETE', '/api/v1/test_repositories/packages/{package_id}/remove/'): (
        'check_package_mapping_permission',
        'UpdateTest on the repository',
    ),
    (
        'POST',
        '/api/v1/test_repositories/{repository_id}/packages/bulk_remove/',
    ): (
        'check_package_mapping_permission',
        'UpdateTest on the repository',
    ),
}

# Routes that change state without a logged-in user, and why that's fine
ANONYMOUS_ROUTES = {
    ('POST', '/api/v1/auth/session/logout/'): (
        'clears the session cookie, even an expired one; needs the CSRF '
        'header'
    ),
}

# Websockets get no dependencies from routers: the handler checks
WEBSOCKETS_CHECKED_IN_HANDLER = {
    '/api/v1/sign-tasks/sign_task_queue/': 'is_service_websocket',
}


def _dependency_calls(dependant, calls=None):
    calls = set() if calls is None else calls
    for dependency in dependant.dependencies:
        if dependency.call is not None:
            calls.add(dependency.call)
        _dependency_calls(dependency, calls)
    return calls


def _is_fastapi_users_route(route: APIRoute) -> bool:
    # login, logout, OAuth callbacks: fastapi-users checks those itself
    return route.endpoint.__module__.startswith('fastapi_users.')


def _mutating_routes():
    for route in app.routes:
        if not isinstance(route, APIRoute) or _is_fastapi_users_route(route):
            continue
        for method in sorted(route.methods & MUTATING_METHODS):
            yield method, route


def test_mutating_routes_require_authentication():
    anonymous = [
        f'{method} {route.path}'
        for method, route in _mutating_routes()
        if not _dependency_calls(route.dependant) & AUTH_DEPENDENCIES
        and (method, route.path) not in ANONYMOUS_ROUTES
    ]
    assert not anonymous, f'Routes open to anonymous callers: {anonymous}'


def test_mutating_routes_check_permissions():
    unchecked = []
    for method, route in _mutating_routes():
        if _dependency_calls(route.dependant) & PERMISSION_DEPENDENCIES:
            continue
        if (method, route.path) in CHECKED_IN_HANDLER:
            continue
        if (method, route.path) in ANONYMOUS_ROUTES:
            continue
        unchecked.append(f'{method} {route.path}')
    assert not unchecked, (
        'Routes without a permission check: add a permission dependency, '
        'or a reviewed entry to CHECKED_IN_HANDLER: '
        f'{unchecked}'
    )


def test_reviewed_handlers_keep_their_check():
    routes = {
        (method, route.path): route for method, route in _mutating_routes()
    }
    stale = [
        f'{method} {path}'
        for method, path in CHECKED_IN_HANDLER
        if (method, path) not in routes
    ]
    assert not stale, f'Reviewed routes that no longer exist: {stale}'
    missing = [
        f'{method} {path}: {call}'
        for (method, path), (call, _) in CHECKED_IN_HANDLER.items()
        if call not in inspect.getsource(routes[(method, path)].endpoint)
    ]
    assert not missing, f'Reviewed handlers that lost their check: {missing}'


def test_reviewed_handlers_have_no_permission_dependency():
    # an entry for a route a dependency covers would hide its removal
    redundant = [
        f'{method} {route.path}'
        for method, route in _mutating_routes()
        if (method, route.path) in CHECKED_IN_HANDLER
        and _dependency_calls(route.dependant) & PERMISSION_DEPENDENCIES
    ]
    assert not redundant, f'Entries a dependency covers: {redundant}'


def test_websockets_check_permissions():
    websockets = {
        route.path: route
        for route in app.routes
        if isinstance(route, APIWebSocketRoute)
    }
    assert set(websockets) == set(WEBSOCKETS_CHECKED_IN_HANDLER)
    for path, call in WEBSOCKETS_CHECKED_IN_HANDLER.items():
        assert call in inspect.getsource(websockets[path].endpoint), path
