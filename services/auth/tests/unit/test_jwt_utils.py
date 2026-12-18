"""
Unit tests for refresh-token lifetimes in `utils/jwt_utils.py`.

`/auth/login` accepts an optional `clientType`. Only "web" changes anything: it gets the shorter
WEB_REFRESH_TOKEN_EXPIRATION_MINUTES. Everything else — including iOS, which never sends the
field — must keep the default lifetime byte-for-byte. These tests pin both halves of that.

The SSM-backed signing key is monkeypatched, so nothing here touches AWS.

To run:
    pytest services/auth/tests/unit/test_jwt_utils.py -v
"""

import sys
from pathlib import Path

import pytest

# PyJWT ships in the auth Lambda layer, not the dev virtualenv. Skip (visibly) rather than break
# `make test` when it isn't installed: `pip install pyjwt` to run these.
jwt = pytest.importorskip("jwt")

lambda_path = Path(__file__).parent.parent.parent / "lambda"
sys.path.insert(0, str(lambda_path))

from utils import jwt_utils  # noqa: E402

SECRET = "test-secret"


@pytest.fixture(autouse=True)
def fixed_secret_and_lifetimes(monkeypatch):
    monkeypatch.setattr(jwt_utils, "get_secret_key", lambda: SECRET)
    monkeypatch.setattr(jwt_utils, "REFRESH_TOKEN_EXPIRATION_MINUTES", 10080)  # 7 days
    monkeypatch.setattr(jwt_utils, "WEB_REFRESH_TOKEN_EXPIRATION_MINUTES", 1440)  # 1 day


def lifetime_minutes(token: str) -> float:
    claims = jwt.decode(token, SECRET, algorithms=["HS256"])
    assert claims["type"] == "refresh"
    return (claims["exp"] - claims["iat"]) / 60


@pytest.mark.parametrize("client_type", [None, "ios", "", "WEB", 1])
def test_anything_but_web_gets_default_lifetime(client_type):
    assert jwt_utils.refresh_expiration_minutes_for(client_type) == 10080


def test_web_gets_web_lifetime():
    assert jwt_utils.refresh_expiration_minutes_for("web") == 1440


def test_refresh_token_default_lifetime_unchanged():
    assert lifetime_minutes(jwt_utils.generate_refresh_token("user-1")) == 10080


def test_token_pair_with_override_shortens_refresh_only():
    access, refresh = jwt_utils.generate_token_pair("user-1", "a@example.com", 1440)
    assert lifetime_minutes(refresh) == 1440
    access_claims = jwt.decode(access, SECRET, algorithms=["HS256"])
    assert access_claims["type"] == "access"


def test_token_pair_without_override_matches_previous_behaviour():
    _, refresh = jwt_utils.generate_token_pair("user-1", "a@example.com")
    assert lifetime_minutes(refresh) == 10080
