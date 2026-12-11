from alws.app import app


def test_password_login_disabled_by_default():
    paths = {getattr(route, 'path', None) for route in app.routes}
    assert '/api/v1/auth/login' not in paths
    assert '/api/v1/auth/logout' not in paths
    # the OAuth login stays
    assert '/api/v1/auth/github/authorize' in paths
    assert '/api/v1/auth/almalinux/authorize' in paths
