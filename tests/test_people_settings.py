"""People settings: every flag off by default, nothing
implied by another feature's flag, and a keyring that is missing,
malformed, incomplete or rolled back refuses startup - without its key
material ever appearing in an error, a repr or a log."""

from __future__ import annotations

import base64
import logging

import pytest
from pydantic import ValidationError

from app.core.settings import PeopleSettingsError, Settings
from app.domain.people_suppression import KeyringError, SuppressionUnavailableError
from app.services.people_config import PeopleFlags, load_keyring
from tests.people_helpers import TEST_KEY_V1, TEST_KEY_V2, b64

GOOD = f"1:verify:{b64(TEST_KEY_V1)},2:active:{b64(TEST_KEY_V2)}"
# A key the test can search for in every error and repr.
CANARY = base64.b64encode(b"canary-key-material-0123456789ab").decode()
PEOPLE_ENV = (
    "ENV",
    "PEOPLE_COLLECTION_ENABLED",
    "PEOPLE_PROVIDER_FIRST_PARTY_ENABLED",
    "PEOPLE_READ_ENABLED",
    "PEOPLE_SUPPRESSION_KEYS",
    "PEOPLE_COLLECT_CALLERS",
    "PEOPLE_READ_CALLERS",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in PEOPLE_ENV:
        monkeypatch.delenv(name, raising=False)


def make(**kwargs) -> Settings:
    return Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@h/db", **kwargs)


def test_every_people_setting_is_off_or_empty_by_default():
    s = make()
    assert not s.people_collection_enabled
    assert not s.people_provider_first_party_enabled
    assert not s.people_read_enabled
    assert not s.any_people_flag
    assert s.people_suppression_keys is None
    assert s.people_collect_callers == [] and s.people_read_callers == []
    assert PeopleFlags.from_settings(s) == PeopleFlags(False, False, False)


def test_other_features_flags_never_enable_people():
    s = make(
        env="development",
        job_ingestion_enabled=True,
        signal_collection_enabled=True,
        signal_provider_first_party_enabled=True,
        signal_provider_gdelt_enabled=True,
    )
    assert PeopleFlags.from_settings(s) == PeopleFlags(False, False, False)
    assert PeopleFlags.from_settings(s).collection_refusal() is not None


def test_existing_settings_keep_their_defaults():
    s = make()
    assert s.env == "development"
    assert s.job_ingestion_enabled is False
    assert s.signal_collection_enabled is False
    assert s.signal_provider_first_party_enabled is False
    assert s.signal_provider_gdelt_enabled is False


@pytest.mark.parametrize(
    "flag",
    ["people_collection_enabled", "people_provider_first_party_enabled", "people_read_enabled"],
)
def test_a_flag_without_a_keyring_refuses_to_start(flag):
    with pytest.raises(PeopleSettingsError, match="PEOPLE_SUPPRESSION_KEYS is required"):
        make(env="development", **{flag: True})


@pytest.mark.parametrize(
    "flag",
    ["people_collection_enabled", "people_provider_first_party_enabled", "people_read_enabled"],
)
def test_a_flag_with_env_unset_refuses_to_start(flag):
    # ENV unset means the "development" default - which must not be enough.
    with pytest.raises(PeopleSettingsError, match="ENV must be set explicitly"):
        make(people_suppression_keys=GOOD, **{flag: True})


def test_env_unset_from_the_environment_is_refused_too(monkeypatch):
    monkeypatch.setenv("PEOPLE_READ_ENABLED", "true")
    monkeypatch.setenv("PEOPLE_SUPPRESSION_KEYS", GOOD)
    with pytest.raises(PeopleSettingsError, match="ENV must be set explicitly"):
        make()
    monkeypatch.setenv("ENV", "production")
    assert make().people_read_enabled is True


@pytest.mark.parametrize("env", ["development", "staging", "production"])
def test_flags_with_an_explicit_env_and_a_valid_keyring_start(env):
    s = make(env=env, people_collection_enabled=True, people_suppression_keys=GOOD)
    assert s.people_collection_enabled
    assert load_keyring(s).active.version == 2


@pytest.mark.parametrize(
    ("spec", "code"),
    [
        ("not-a-keyring", KeyringError.MALFORMED),
        (f"1:active:{CANARY}x", KeyringError.MALFORMED),
        (f"0:active:{CANARY}", KeyringError.MALFORMED),
        (f"1:sometimes:{CANARY}", KeyringError.MALFORMED),
        (f"1:active:{base64.b64encode(b'short').decode()}", KeyringError.SHORT_KEY),
        (f"1:verify:{CANARY}", KeyringError.NO_ACTIVE),
        (f"1:active:{CANARY},2:active:{b64(TEST_KEY_V2)}", KeyringError.MULTIPLE_ACTIVE),
        (f"1:active:{CANARY},1:verify:{b64(TEST_KEY_V2)}", KeyringError.DUPLICATE_VERSION),
        # A verify key newer than the active one: the deployment rolled back.
        (f"1:active:{CANARY},2:verify:{b64(TEST_KEY_V2)}", KeyringError.ROLLBACK),
        ("", KeyringError.MALFORMED),
    ],
)
def test_a_bad_keyring_refuses_to_start_with_a_code_and_no_key_material(spec, code, caplog):
    caplog.set_level(logging.DEBUG)
    # Refused even with every flag off: a broken secret is never silently held.
    with pytest.raises(PeopleSettingsError) as caught:
        make(people_suppression_keys=spec)
    error = caught.value
    text = f"{error}\n{error!r}\n{error.args}\n{error.__cause__!r}\n{error.__context__!r}"
    assert f"refused: {code.value}" in text
    assert CANARY not in text and CANARY[:16] not in text
    assert b64(TEST_KEY_V2) not in text
    assert CANARY not in caplog.text


def test_key_material_never_appears_in_repr_or_dump():
    s = make(env="production", people_read_enabled=True, people_suppression_keys=GOOD)
    for text in (repr(s), str(s), str(s.model_dump()), s.model_dump_json(), repr(load_keyring(s))):
        assert b64(TEST_KEY_V1) not in text and b64(TEST_KEY_V2) not in text


def test_load_keyring_fails_closed_when_absent():
    with pytest.raises(SuppressionUnavailableError) as caught:
        load_keyring(make())
    assert caught.value.code is KeyringError.ABSENT


def test_collection_refusal_needs_both_flags():
    assert PeopleFlags(False, False, False).collection_refusal().value == "collection_disabled"
    assert PeopleFlags(False, True, True).collection_refusal().value == "collection_disabled"
    assert PeopleFlags(True, False, True).collection_refusal().value == "no_providers_enabled"
    assert PeopleFlags(True, True, False).collection_refusal() is None


def test_quota_and_capacity_limits_are_bounded():
    s = make()
    assert s.people_quota_run_requests_per_hour == 100
    assert s.research_quota_run_requests_per_hour == 100
    assert s.signal_quota_run_requests_per_hour == 100
    assert s.people_quota_status_requests_per_minute == 60
    assert s.people_quota_read_requests_per_minute == 30
    assert s.people_max_live_runs == 2
    for name, bad in (
        ("people_quota_run_requests_per_hour", 0),
        ("people_quota_read_requests_per_minute", 10**6),
        ("people_max_live_runs", 0),
        ("people_max_live_runs", 21),
    ):
        with pytest.raises(ValidationError):
            make(**{name: bad})


def test_no_setting_can_enable_unauthenticated_people_access():
    # D17's PEOPLE_ALLOW_UNAUTHENTICATED_LOCAL was deliberately not built:
    # nothing in the settings names a bypass, a dev auth or a token secret.
    names = " ".join(Settings.model_fields)
    for word in ("allow_unauth", "bypass", "unauthenticated", "dev_auth", "auth_token", "secret"):
        assert word not in names
