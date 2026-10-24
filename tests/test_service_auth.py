"""Service authentication policy (app/core/service_auth, PR #8 Stage 5).
Pure: the claims every verified A-03 token must pass, bearer parsing, and
the fact that production has no binding and no way to get one."""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from starlette.requests import Request

import app.core.service_auth as service_auth
from app.core.errors import AppError
from app.core.service_auth import (
    ServiceAuthPolicy,
    ServiceScope,
    ServiceTokenClaims,
    authorize_claims,
    bearer_token,
    get_service_auth,
)

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)
POLICY = ServiceAuthPolicy(issuer="https://a03.test")
APP = Path(__file__).resolve().parents[1] / "app"


def claims(**overrides) -> ServiceTokenClaims:
    values = {
        "issuer": "https://a03.test",
        "audience": ("inroad-sourcing",),
        "subject": "inroad-api",
        "scopes": frozenset({"people:collect", "people:read"}),
        "expires_at": NOW + timedelta(minutes=5),
        "issued_at": NOW - timedelta(seconds=10),
        "not_before": None,
    }
    values.update(overrides)
    return ServiceTokenClaims(**values)


def authorize(c: ServiceTokenClaims, scope=ServiceScope.PEOPLE_READ, allowed=("inroad-api",)):
    return authorize_claims(c, policy=POLICY, scope=scope, allowed_services=allowed, now=NOW)


def code(c: ServiceTokenClaims, **kwargs) -> tuple[int, str]:
    with pytest.raises(AppError) as caught:
        authorize(c, **kwargs)
    return caught.value.status_code, caught.value.code


def test_a_valid_token_yields_the_calling_service():
    caller = authorize(claims())
    assert caller.service == "inroad-api" and caller.scope is ServiceScope.PEOPLE_READ


@pytest.mark.parametrize(
    "overrides",
    [
        {"issuer": "https://evil.test"},
        {"issuer": ""},
        {"audience": ("inroad-api",)},
        {"audience": ()},
        {"expires_at": NOW - timedelta(seconds=31)},
        {"expires_at": NOW - timedelta(seconds=30)},
        {"not_before": NOW + timedelta(seconds=31)},
        {"issued_at": NOW + timedelta(seconds=31)},
        {"expires_at": NOW + timedelta(minutes=16), "issued_at": NOW},
        {"expires_at": NOW + timedelta(days=365), "issued_at": None},
        {"expires_at": datetime(2026, 10, 21, 12, 5)},  # naive
        {"subject": "Inroad API"},
        {"subject": "inroad-api/../x"},
        {"subject": ""},
    ],
)
def test_bad_tokens_are_401(overrides):
    assert code(claims(**overrides)) == (401, "invalid_service_token")


def test_leeway_is_bounded_and_tolerates_small_skew():
    assert authorize(claims(expires_at=NOW - timedelta(seconds=29)))
    assert authorize(claims(not_before=NOW + timedelta(seconds=29)))
    assert authorize(claims(issued_at=NOW + timedelta(seconds=29)))
    assert authorize(claims(issued_at=NOW, expires_at=NOW + timedelta(minutes=15)))
    with pytest.raises(ValueError):
        ServiceAuthPolicy(issuer="x", leeway=timedelta(minutes=5))
    with pytest.raises(ValueError):
        ServiceAuthPolicy(issuer="")


def test_an_unlisted_service_is_403_even_with_every_scope():
    assert code(claims(subject="inroad-web")) == (403, "caller_not_authorized")
    assert code(claims(), allowed=()) == (403, "caller_not_authorized")


@pytest.mark.parametrize(
    ("scopes", "scope"),
    [
        (frozenset({"people:read"}), ServiceScope.PEOPLE_COLLECT),
        (frozenset({"people:collect"}), ServiceScope.PEOPLE_READ),
        (frozenset(), ServiceScope.PEOPLE_READ),
        (frozenset({"people:*", "admin"}), ServiceScope.PEOPLE_READ),
    ],
)
def test_the_route_scope_is_required(scopes, scope):
    assert code(claims(scopes=scopes), scope=scope) == (403, "insufficient_scope")


def _request(*headers: tuple[bytes, bytes]) -> Request:
    return Request({"type": "http", "headers": list(headers), "method": "GET", "path": "/"})


def test_bearer_parsing_is_strict():
    assert bearer_token(_request((b"authorization", b"Bearer abc.def"))) == "abc.def"
    assert bearer_token(_request((b"authorization", b"bearer abc"))) == "abc"
    with pytest.raises(AppError) as missing:
        bearer_token(_request())
    assert (missing.value.status_code, missing.value.code) == (401, "missing_service_token")
    for bad in (
        [(b"authorization", b"Basic dXNlcjpwYXNz")],
        [(b"authorization", b"Bearer")],
        [(b"authorization", b"Bearer a b")],
        [(b"authorization", b"Bearer " + b"a" * 9000)],
        [(b"authorization", b"Bearer a"), (b"authorization", b"Bearer b")],
    ):
        with pytest.raises(AppError) as caught:
            bearer_token(_request(*bad))
        assert caught.value.code == "invalid_service_token"


def test_auth_errors_carry_fixed_codes_and_no_details():
    for failure in service_auth.ServiceAuthFailure:
        error = service_auth.auth_error(failure)
        assert error.code == failure.value and error.details == {}


def test_production_has_no_binding():
    assert get_service_auth() is None


def test_the_binding_reads_no_setting_or_environment():
    """get_service_auth hands back only what startup installed from
    verified keys; nothing a deployment sets can make it admit a request
    without a token."""
    source = inspect.getsource(get_service_auth)
    tree = ast.parse(source)
    returns = [node for node in ast.walk(tree) if isinstance(node, ast.Return)]
    assert len(returns) == 1
    assert isinstance(returns[0].value, ast.Name) and returns[0].value.id == "_installed"
    module = inspect.getsource(service_auth)
    for forbidden in ("os.environ", "getenv", "settings"):
        assert forbidden not in module


def test_nothing_in_app_imports_the_test_authority():
    for path in APP.rglob("*.py"):
        assert "service_auth_helpers" not in path.read_text(), path
        assert "TestTokenAuthority" not in path.read_text(), path
