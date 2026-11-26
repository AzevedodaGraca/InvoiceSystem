import os
import sys

import pytest

# Ensure project root is on sys.path for all test modules
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.api.router import require_authenticated_user
from src.main import app


@pytest.fixture(autouse=True)
def _override_auth_for_feature_tests(request):
    """
    Provide an authenticated test user override for existing feature/integration tests
    so they continue testing business logic without duplicating login boilerplate.
    Security and authentication tests in test_auth_security.py ALWAYS run against
    the real, un-overridden authentication dependency.
    """
    fspath = str(getattr(request.node, "fspath", ""))
    if "test_auth_security" in fspath:
        app.dependency_overrides.pop(require_authenticated_user, None)
        yield
        app.dependency_overrides.pop(require_authenticated_user, None)
        return

    app.dependency_overrides[require_authenticated_user] = lambda: "test-admin"
    try:
        yield
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)
