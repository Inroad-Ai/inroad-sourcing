from __future__ import annotations

from app.discovery.url_normalizer import is_tracking_param, normalize, resolve


def test_lowercases_scheme_and_host():
    assert normalize("HTTPS://WWW.Example.com/Path") == "https://www.example.com/Path"


def test_strips_default_https_port():
    assert normalize("https://example.com:443/a") == "https://example.com/a"


def test_strips_default_http_port():
    assert normalize("http://example.com:80/a") == "http://example.com/a"


def test_keeps_non_default_port():
    assert normalize("https://example.com:8443/a") == "https://example.com:8443/a"


def test_removes_fragment():
    assert normalize("https://example.com/a#section") == "https://example.com/a"


def test_collapses_duplicate_slashes():
    assert normalize("https://example.com/a//b///c") == "https://example.com/a/b/c"


def test_strips_trailing_slash_except_root():
    assert normalize("https://example.com/a/b/") == "https://example.com/a/b"
    assert normalize("https://example.com/") == "https://example.com/"


def test_defaults_empty_path_to_root():
    assert normalize("https://example.com") == "https://example.com/"


def test_removes_known_tracking_params():
    result = normalize("https://example.com/careers?utm_source=li&utm_campaign=x&gclid=abc")
    assert result == "https://example.com/careers"


def test_keeps_meaningful_query_params():
    result = normalize("https://example.com/careers?gh_jid=12345")
    assert result == "https://example.com/careers?gh_jid=12345"


def test_keeps_non_tracking_params_alongside_tracking_ones():
    result = normalize("https://example.com/jobs?dept=eng&utm_source=li")
    assert result == "https://example.com/jobs?dept=eng"


def test_equivalent_urls_dedupe_to_same_normalized_form():
    a = normalize("HTTPS://Example.com:443/careers/?utm_source=x#top")
    b = normalize("https://example.com/careers")
    assert a == b


def test_is_tracking_param_matches_utm_prefix():
    assert is_tracking_param("utm_source")
    assert is_tracking_param("UTM_Campaign")
    assert not is_tracking_param("source")


def test_is_tracking_param_matches_known_names():
    assert is_tracking_param("gclid")
    assert is_tracking_param("fbclid")
    assert not is_tracking_param("gh_jid")


def test_resolve_relative_path():
    assert resolve("https://example.com/careers/", "../about") == "https://example.com/about"


def test_resolve_absolute_url_overrides_base():
    assert resolve("https://example.com/", "https://other.com/x") == "https://other.com/x"


def test_resolve_root_relative_path():
    assert resolve("https://example.com/deep/path", "/careers") == "https://example.com/careers"
