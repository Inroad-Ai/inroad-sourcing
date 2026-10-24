"""A-03 verification with real Ed25519 tokens: configuration parsing, the
verifier, and the claims policy together, exactly as a route runs them."""

from __future__ import annotations

import base64
import dataclasses
import json
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.errors import AppError
from app.core.service_auth import (
    InvalidServiceTokenError,
    ServiceAuthBinding,
    ServiceAuthPolicy,
    ServiceScope,
    authorize_claims,
)
from app.core.service_auth_keys import (
    ServiceAuthSettingsError,
    build_binding,
    parse_trusted_issuers,
)
from app.core.settings import Settings
from tests.a03_helpers import Issuer, b64, trusted

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)
API = Issuer("inroad-api", "k-1")

# Produced by inroad-api's ServiceTokenSigner (tests/test_service_tokens.py
# asserts it reproduces this exact string). Both sides change together.
GOLDEN_PUBLIC_KEY = "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg"
GOLDEN_TOKEN = (
    "eyJhbGciOiJFZERTQSIsImtpZCI6ImdvbGRlbi0yMDI2LTEwIiwidHlwIjoiSldUIn0."
    "eyJpc3MiOiJpbnJvYWQtYXBpIiwic3ViIjoiaW5yb2FkLWFwaSIsImF1ZCI6Imlucm9hZC1zb3VyY2luZyIsInNjb3Bl"
    "IjoicmVzZWFyY2g6Y29sbGVjdCIsImlhdCI6MTc5MjY3MDQwMCwibmJmIjoxNzkyNjcwNDAwLCJleHAiOjE3OTI2NzA1"
    "MjAsImp0aSI6IjAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAxIn0."
    "WG0valNf9nkKvx_FrG-dy3DGbE8-p0Z4na7kp2jeEpkpPFB7my-wnAaW2_mn4A7JZk3YoSckWS79B87P5GPlAA"
)


def binding_for(*entries: dict, now: datetime = NOW) -> ServiceAuthBinding:
    built = build_binding(trusted(*entries))
    assert built is not None
    return dataclasses.replace(built, clock=lambda: now)


def check(
    token: str,
    binding: ServiceAuthBinding | None = None,
    *,
    scope: ServiceScope = ServiceScope.RESEARCH_COLLECT,
    allowed: tuple[str, ...] = ("inroad-api",),
):
    """verify + authorize_claims, the same two steps require_service_caller
    runs. Returns the caller, or the refusal code."""
    binding = binding or binding_for(API.entry())
    try:
        claims = binding.verifier.verify(token)
    except InvalidServiceTokenError:
        return "invalid_service_token"
    try:
        return authorize_claims(
            claims,
            policy=binding.policy,
            scope=scope,
            allowed_services=allowed,
            now=binding.clock(),
        )
    except AppError as exc:
        return exc.code


# --- the happy path and the cross-repo contract --------------------------------------


def test_a_valid_token_authenticates_its_service():
    caller = check(API.token(now=NOW))
    assert caller.service == "inroad-api"
    assert caller.scope is ServiceScope.RESEARCH_COLLECT


def test_the_token_id_is_kept_for_audit():
    claims = binding_for(API.entry()).verifier.verify(API.token(now=NOW))
    assert claims.token_id == "test-jti"


def test_inroad_apis_signer_output_is_accepted():
    entry = {
        "issuer": "inroad-api",
        "subjects": ["inroad-api"],
        "keys": {"golden-2026-10": GOLDEN_PUBLIC_KEY},
    }
    caller = check(GOLDEN_TOKEN, binding_for(entry))
    assert caller.service == "inroad-api"
    # Two-minute token plus 30 s leeway: gone three minutes later.
    late = binding_for(entry, now=NOW + timedelta(minutes=3))
    assert check(GOLDEN_TOKEN, late) == "invalid_service_token"


# --- issuer, audience, subject, scope --------------------------------------------------


def test_an_untrusted_issuer_is_refused_even_with_a_known_kid():
    other = Issuer("evil-svc", "k-1")
    assert check(other.token(now=NOW)) == "invalid_service_token"
    # A trusted key, but the token names an issuer the key does not belong to.
    assert check(API.token(now=NOW, issuer="evil-svc")) == "invalid_service_token"


def test_an_issuer_cannot_assert_a_service_it_does_not_speak_for():
    token = API.token(now=NOW, subject="inroad-intelligence")
    assert check(token, allowed=("inroad-api", "inroad-intelligence")) == "invalid_service_token"


@pytest.mark.parametrize(
    "audience", ["inroad-api", ["inroad-api", "inroad-intelligence"], "", [], None, 7]
)
def test_the_wrong_audience_is_refused(audience):
    token = API.token(now=NOW, audience=audience)
    assert check(token) == "invalid_service_token"


def test_an_audience_list_including_sourcing_is_accepted():
    assert check(API.token(now=NOW, audience=["x-svc", "inroad-sourcing"])).service == "inroad-api"


def test_a_service_off_the_routes_allow_list_is_403():
    assert check(API.token(now=NOW), allowed=()) == "caller_not_authorized"
    assert check(API.token(now=NOW), allowed=("inroad-intelligence",)) == "caller_not_authorized"


def test_a_missing_scope_is_403():
    token = API.token("research:read", now=NOW)
    assert check(token, scope=ServiceScope.RESEARCH_COLLECT) == "insufficient_scope"


@pytest.mark.parametrize(
    ("granted", "required"),
    [
        ("research:collect research:read", ServiceScope.PEOPLE_READ),
        ("research:collect research:read", ServiceScope.PEOPLE_COLLECT),
        ("people:collect people:read", ServiceScope.RESEARCH_COLLECT),
        ("people:collect people:read", ServiceScope.RESEARCH_READ),
    ],
)
def test_scopes_never_cross_between_research_and_people(granted, required):
    assert check(API.token(granted, now=NOW), scope=required) == "insufficient_scope"


@pytest.mark.parametrize("scope", ["", "research:collect  research:read", " research:read"])
def test_malformed_scope_claims_are_refused(scope):
    assert check(API.token(scope, now=NOW)) == "invalid_service_token"


# --- timing ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "accepted"),
    [
        ({"now": NOW - timedelta(minutes=2, seconds=29)}, True),  # inside the leeway
        ({"now": NOW - timedelta(minutes=2, seconds=31)}, False),  # expired
        ({"now": NOW, "not_before": NOW + timedelta(seconds=29)}, True),
        ({"now": NOW, "not_before": NOW + timedelta(seconds=31)}, False),  # future nbf
        ({"now": NOW + timedelta(seconds=31)}, False),  # future iat (and nbf)
        ({"now": NOW, "lifetime": timedelta(minutes=15)}, True),
        ({"now": NOW, "lifetime": timedelta(minutes=15, seconds=1)}, False),  # overlong
    ],
)
def test_expiry_not_before_issued_at_and_lifetime(kwargs, accepted):
    result = check(API.token(**kwargs))
    assert (result != "invalid_service_token") is accepted


def test_a_future_iat_alone_is_refused():
    token = API.token(now=NOW, claims={"iat": int((NOW + timedelta(minutes=1)).timestamp())})
    assert check(token) == "invalid_service_token"


@pytest.mark.parametrize("claim", ["exp", "iat", "iss", "sub", "scope"])
def test_required_claims_must_be_present(claim):
    assert check(API.token(now=NOW, drop=(claim,))) == "invalid_service_token"


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": 1792670520.5},
        {"iat": True},
        {"exp": "1792670520"},
        {"nbf": None, "exp": -5},
        {"exp": 2**41},
        {"jti": 12},
        {"jti": "x" * 129},
        {"sub": "Inroad API"},
    ],
)
def test_claims_of_the_wrong_type_or_shape_are_refused(claims):
    assert check(API.token(now=NOW, claims=claims)) == "invalid_service_token"


# --- keys, algorithms, signatures, header ------------------------------------------------


def test_an_unknown_kid_is_refused():
    assert check(API.token(now=NOW, kid="k-unknown")) == "invalid_service_token"


@pytest.mark.parametrize("kid", ["", "../k-1", "k 1", "x" * 65])
def test_a_missing_or_malformed_kid_is_refused(kid):
    token = API.token(now=NOW, kid=kid) if kid else API.token(now=NOW, kid="")
    assert check(token) == "invalid_service_token"


def test_a_token_without_kid_is_refused():
    payload = jwt.decode(API.token(now=NOW), options={"verify_signature": False})
    token = jwt.encode(payload, API.key, algorithm="EdDSA")
    assert "kid" not in jwt.get_unverified_header(token)
    assert check(token) == "invalid_service_token"


def test_hs256_signed_with_the_public_key_is_refused():
    payload = jwt.decode(API.token(now=NOW), options={"verify_signature": False})
    public_raw = base64.urlsafe_b64decode(API.public_b64 + "=")
    token = jwt.encode(payload, public_raw, algorithm="HS256", headers={"kid": "k-1"})
    assert check(token) == "invalid_service_token"


def test_an_unsigned_token_is_refused():
    header = b64(json.dumps({"alg": "none", "kid": "k-1", "typ": "JWT"}).encode())
    body = API.token(now=NOW).split(".")[1]
    assert check(f"{header}.{body}.") == "invalid_service_token"


def test_a_token_signed_by_another_key_under_a_known_kid_is_refused():
    impostor = Ed25519PrivateKey.generate()
    assert check(API.token(now=NOW, key=impostor)) == "invalid_service_token"


def test_a_tampered_payload_is_refused():
    header, _, signature = API.token("research:read", now=NOW).split(".")
    body = API.token("research:collect people:read", now=NOW).split(".")[1]
    assert check(f"{header}.{body}.{signature}") == "invalid_service_token"


@pytest.mark.parametrize(
    "extra",
    [
        {"jku": "https://evil.test/keys"},
        {"jwk": {"kty": "OKP"}},
        {"x5u": "https://evil.test/cert"},
        {"crit": ["exp"]},
        {"typ": "at+jwt"},
    ],
)
def test_headers_that_point_at_keys_or_extensions_are_refused(extra):
    assert check(API.token(now=NOW, headers=extra)) == "invalid_service_token"


@pytest.mark.parametrize(
    "token", ["", "abc", "a.b.c", "a.b", "....", "x" * 9000, "eyJhbGciOiJFZERTQSJ9.e30."]
)
def test_malformed_tokens_are_refused(token):
    assert check(token) == "invalid_service_token"


# --- rotation and further issuers ----------------------------------------------------------


def test_rotation_accepts_both_keys_then_only_the_new_one():
    old, new = Issuer("inroad-api", "k-old"), Issuer("inroad-api", "k-new")
    both = binding_for(API.entry(keys={"k-old": old.public_b64, "k-new": new.public_b64}))
    assert check(old.token(now=NOW), both).service == "inroad-api"
    assert check(new.token(now=NOW), both).service == "inroad-api"

    after = binding_for(API.entry(keys={"k-new": new.public_b64}))
    assert check(old.token(now=NOW), after) == "invalid_service_token"
    assert check(new.token(now=NOW), after).service == "inroad-api"


def test_an_additional_issuer_speaks_only_for_its_own_subjects():
    intel = Issuer("inroad-intelligence", "i-1")
    binding = binding_for(API.entry(), intel.entry())
    allowed = ("inroad-api", "inroad-intelligence")

    assert check(intel.token(now=NOW), binding, allowed=allowed).service == "inroad-intelligence"
    impersonation = intel.token(now=NOW, subject="inroad-api")
    assert check(impersonation, binding, allowed=allowed) == "invalid_service_token"
    # Its key does not verify the primary issuer's tokens either.
    cross = intel.token(now=NOW, issuer="inroad-api")
    assert check(cross, binding, allowed=allowed) == "invalid_service_token"


# --- configuration -------------------------------------------------------------------------


def test_no_configuration_means_no_binding():
    assert build_binding("") is None
    assert build_binding("   ") is None
    assert parse_trusted_issuers("") == ()


@pytest.mark.parametrize(
    "config",
    [
        "not json",
        "{}",
        "[]",
        json.dumps([{"issuer": "inroad-api", "subjects": ["inroad-api"]}]),
        json.dumps([{"issuer": "Inroad API", "subjects": ["inroad-api"], "keys": {"k": "a"}}]),
        json.dumps([{"issuer": "inroad-api", "subjects": [], "keys": {"k": API.public_b64}}]),
        json.dumps([{"issuer": "inroad-api", "subjects": ["inroad-api"], "keys": {}}]),
        json.dumps([{"issuer": "inroad-api", "subjects": ["inroad-api"], "keys": {"k": "!!"}}]),
        json.dumps(
            [{"issuer": "inroad-api", "subjects": ["inroad-api"], "keys": {"k": b64(b"short")}}]
        ),
        json.dumps(
            [
                {
                    "issuer": "inroad-api",
                    "subjects": ["inroad-api"],
                    "keys": {"bad kid": API.public_b64},
                }
            ]
        ),
        json.dumps([API.entry(), API.entry()]),
        json.dumps([{**API.entry(), "jwks_url": "https://evil.test"}]),
        json.dumps([API.entry(keys={f"k{i}": API.public_b64 for i in range(5)})]),
    ],
)
def test_malformed_configuration_refuses_to_start(config, monkeypatch):
    with pytest.raises(ServiceAuthSettingsError) as raised:
        parse_trusted_issuers(config)
    assert API.public_b64 not in str(raised.value)

    monkeypatch.setenv("SERVICE_AUTH_TRUSTED_ISSUERS", config)
    with pytest.raises(ServiceAuthSettingsError):
        Settings(_env_file=None)


def test_a_valid_configuration_loads_through_settings(monkeypatch):
    monkeypatch.setenv("SERVICE_AUTH_TRUSTED_ISSUERS", trusted(API.entry()))
    loaded = Settings(_env_file=None)
    binding = build_binding(loaded.service_auth_trusted_issuers)
    assert binding is not None
    assert binding.policy.issuer == "inroad-api"
    assert binding.policy.subjects == frozenset({"inroad-api"})


def test_the_policy_caps_lifetime_at_fifteen_minutes():
    with pytest.raises(ValueError):
        ServiceAuthPolicy(issuer="inroad-api", max_lifetime=timedelta(minutes=16))
