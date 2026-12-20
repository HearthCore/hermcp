"""Optional OIDC configuration must fail closed without disabling legacy auth."""
import json

import pytest

from hermcp.settings import load_settings, oidc_error

ISSUER = "https://idp.example/application/o/hermcp/"
BINDING = {"issuer": ISSUER, "subject": "subject-1", "key_id": "key-id"}
PUBLIC = "https://hermcp.example/mcp"


def test_oidc_opt_in():
    s = load_settings({"HERMCP_OIDC_ENABLED": "0", "HERMCP_OIDC_IDENTITIES": "bad"})
    assert not s.oidc_enabled
    assert not s.oidc_identities
    assert not oidc_error(s)


def test_oidc_explicit_identity():
    s = load_settings({"HERMCP_OIDC_ENABLED": "1", "HERMCP_PUBLIC_URL": PUBLIC,
                       "HERMCP_OIDC_IDENTITIES": json.dumps([BINDING])})
    assert s.oidc_enabled
    assert not oidc_error(s)
    assert s.oidc_identities == {(ISSUER, "subject-1"): "key-id"}
    assert (ISSUER.rstrip("/"), "subject-1") not in s.oidc_identities


@pytest.mark.parametrize("bindings", [
    "invalid-json", "{}", "[]",
    json.dumps([BINDING, BINDING]),
    json.dumps([{**BINDING, "issuer": "http://insecure.example"}]),
    json.dumps([{**BINDING, "subject": ""}]),
    json.dumps([{**BINDING, "key_id": 123}]),
    json.dumps([{**BINDING, "extra": True}]),
])
def test_bad_mapping_disables_oidc_only(bindings):
    s = load_settings({"HERMCP_OIDC_ENABLED": "1", "HERMCP_PUBLIC_URL": PUBLIC,
                       "HERMCP_OIDC_IDENTITIES": bindings, "HERMCP_OAUTH_DCR": "1"})
    assert oidc_error(s)
    assert not s.oidc_identities
    assert s.oauth_dcr


@pytest.mark.parametrize("url", ["", "http://hermcp.example/mcp", "https://user@hermcp.example/mcp"])
def test_oidc_requires_https_origin(url):
    s = load_settings({"HERMCP_OIDC_ENABLED": "1", "HERMCP_PUBLIC_URL": url,
                       "HERMCP_OIDC_IDENTITIES": json.dumps([BINDING])})
    assert oidc_error(s)
