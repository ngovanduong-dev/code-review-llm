def require_admin(user):
    assert user.is_admin
    return True
