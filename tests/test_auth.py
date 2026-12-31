"""Unit and AppTest verification for Google OAuth / OIDC IAM (webapp/auth.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from streamlit.testing.v1 import AppTest

from webapp import auth

_VALID_AUTH_SECRETS: dict[str, Any] = {
    "redirect_uri": "https://stock.thekingfilter.com/oauth2callback",
    "cookie_secret": "a" * 64,
    "google": {
        "client_id": "1234567890-abc.apps.googleusercontent.com",
        "client_secret": "GOCSPX-test-secret-value",
        "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration",
    },
}


def _patch_secrets(monkeypatch, mapping: dict[str, Any]) -> None:
    monkeypatch.setattr(auth, "_read_secrets_section", lambda key: mapping.get(key))


def _clear_auth_env(monkeypatch) -> None:
    for var in (
        "DATA_SOURCE",
        "ARF_AUTH_MODE",
        "ARF_PUBLIC_READ",
        "ARF_OPERATOR_EMAILS",
        "ARF_VIEWER_EMAILS",
        "ARF_ALLOWED_DOMAINS",
    ):
        monkeypatch.delenv(var, raising=False)


def test_local_mode_without_secrets_defaults_to_local_operator(monkeypatch):
    _clear_auth_env(monkeypatch)
    _patch_secrets(monkeypatch, {})

    ctx = auth.get_auth_context()
    assert ctx.mode == "local_operator"
    assert ctx.role == "operator"
    assert ctx.is_authenticated is True
    assert auth.can_operate(ctx) is True
    assert auth.can_view_protected(ctx) is True


def test_gcs_mode_always_enforces_and_fails_closed_when_secrets_missing(monkeypatch):
    _clear_auth_env(monkeypatch)
    _patch_secrets(monkeypatch, {})
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    # Even an accidental local_operator override must be ignored in GCS production.
    monkeypatch.setenv("ARF_AUTH_MODE", "local_operator")

    ctx_pub = auth.get_auth_context()
    assert ctx_pub.mode == "enforced"
    assert ctx_pub.role == "guest"
    assert ctx_pub.is_authenticated is False
    assert auth.can_view_protected(ctx_pub) is False
    assert auth.can_operate(ctx_pub) is False
    assert ctx_pub.misconfigured_error is not None

    monkeypatch.setenv("ARF_PUBLIC_READ", "false")
    ctx_priv = auth.get_auth_context()
    assert ctx_priv.mode == "enforced"
    assert ctx_priv.role == "unauthorized"
    assert auth.has_role("guest", ctx_priv) is False


def test_discover_providers_rejects_underscore_and_orders_google_first():
    bad_underscore = {
        "redirect_uri": "https://stock.thekingfilter.com/oauth2callback",
        "cookie_secret": "b" * 32,
        "entra_id": {
            "client_id": "cid",
            "client_secret": "csec",
            "server_metadata_url": "https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration",
        },
    }
    providers, err = auth._discover_providers(bad_underscore)
    assert providers == ()
    assert err is not None and "underscore" in err

    placeholder = {
        "redirect_uri": "https://stock.thekingfilter.com/oauth2callback",
        "cookie_secret": "REPLACE_WITH_64_HEX_CHAR_RANDOM_SECRET",
        "google": _VALID_AUTH_SECRETS["google"],
    }
    p_ph, err_ph = auth._discover_providers(placeholder)
    assert p_ph == ()
    assert err_ph is not None

    both = {
        **_VALID_AUTH_SECRETS,
        "entra": {
            "client_id": "entra-cid",
            "client_secret": "entra-sec",
            "server_metadata_url": "https://login.microsoftonline.com/tenant/v2.0/.well-known/openid-configuration",
        },
    }
    ordered, err_both = auth._discover_providers(both)
    assert ordered == ("google", "entra")
    assert err_both is None


def test_google_oauth_role_resolution_and_email_verified_enforcement(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    monkeypatch.setenv("ARF_OPERATOR_EMAILS", "cio@thekingfilter.com")
    monkeypatch.setenv("ARF_VIEWER_EMAILS", "partner@vc.com")
    monkeypatch.setenv("ARF_ALLOWED_DOMAINS", "@familyoffice.hk")
    _patch_secrets(monkeypatch, {"auth": _VALID_AUTH_SECRETS})

    # 1. Verified operator
    op_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://accounts.google.com",
            "email": "CIO@TheKingFilter.com",
            "email_verified": True,
            "name": "Sheng",
        }
    )
    assert op_ctx.role == "operator"
    assert op_ctx.provider == "google"
    assert auth.can_operate(op_ctx) is True

    # 2. Unverified Google email matching operator -> MUST be rejected
    unverified_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://accounts.google.com",
            "email": "cio@thekingfilter.com",
            "email_verified": False,
        }
    )
    assert unverified_ctx.role == "unauthorized"
    assert auth.can_operate(unverified_ctx) is False

    # 3. Missing email_verified on Google token -> MUST be rejected
    missing_ver_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://accounts.google.com",
            "email": "cio@thekingfilter.com",
        }
    )
    assert missing_ver_ctx.role == "unauthorized"

    # 4. Explicit viewer email
    vw_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://accounts.google.com",
            "email": "partner@vc.com",
            "email_verified": True,
        }
    )
    assert vw_ctx.role == "viewer"
    assert auth.can_view_protected(vw_ctx) is True
    assert auth.can_operate(vw_ctx) is False

    # 5. Allowed domain viewer
    dom_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://accounts.google.com",
            "email": "pm@familyoffice.hk",
            "email_verified": True,
        }
    )
    assert dom_ctx.role == "viewer"

    # 6. Signed-in unlisted Google user -> unauthorized
    stranger_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://accounts.google.com",
            "email": "random@gmail.com",
            "email_verified": True,
        }
    )
    assert stranger_ctx.role == "unauthorized"
    assert stranger_ctx.denial_reason is not None


def test_entra_organizational_vs_consumer_msa_token(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    monkeypatch.setenv("ARF_OPERATOR_EMAILS", "cio@corp.com")
    _patch_secrets(monkeypatch, {"auth": _VALID_AUTH_SECRETS})

    org_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/v2.0",
            "tid": "11111111-2222-3333-4444-555555555555",
            "oid": "obj-123",
            "preferred_username": "cio@corp.com",
        }
    )
    assert org_ctx.role == "operator"
    assert org_ctx.provider == "entra"

    # `oid` is mandatory — a token with only `sub` must be rejected.
    sub_only_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/v2.0",
            "tid": "11111111-2222-3333-4444-555555555555",
            "sub": "obj-123",
            "preferred_username": "cio@corp.com",
        }
    )
    assert sub_only_ctx.role == "unauthorized"

    # Consumer MSA tenant cannot spoof an organizational UPN via preferred_username.
    msa_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": f"https://login.microsoftonline.com/{auth._MSA_CONSUMER_TID}/v2.0",
            "tid": auth._MSA_CONSUMER_TID,
            "oid": "obj-999",
            "preferred_username": "cio@corp.com",
        }
    )
    assert msa_ctx.role == "unauthorized"
    assert auth.can_operate(msa_ctx) is False

    # Consumer MSA tenant with an `email` claim matching the allowlist is also rejected.
    msa_email_ctx = auth.get_auth_context(
        user_override={
            "is_logged_in": True,
            "iss": f"https://login.microsoftonline.com/{auth._MSA_CONSUMER_TID}/v2.0",
            "tid": auth._MSA_CONSUMER_TID,
            "oid": "obj-999",
            "email": "cio@corp.com",
        }
    )
    assert msa_email_ctx.role == "unauthorized"


def test_secrets_auth_policy_and_env_override_precedence(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    _patch_secrets(
        monkeypatch,
        {
            "auth": _VALID_AUTH_SECRETS,
            "auth_policy": {
                "public_read": True,
                "operator_emails": ["secret-op@firm.com"],
                "viewer_emails": ["secret-view@firm.com"],
            },
        },
    )

    user_secret_op = {
        "is_logged_in": True,
        "iss": "https://accounts.google.com",
        "email": "secret-op@firm.com",
        "email_verified": True,
    }
    assert auth.get_auth_context(user_override=user_secret_op).role == "operator"

    # Env var explicitly overrides secrets.toml [auth_policy].operator_emails
    monkeypatch.setenv("ARF_OPERATOR_EMAILS", "env-op@firm.com")
    assert auth.get_auth_context(user_override=user_secret_op).role == "unauthorized"
    user_env_op = {**user_secret_op, "email": "env-op@firm.com"}
    assert auth.get_auth_context(user_override=user_env_op).role == "operator"

    # Blank/whitespace env vars are treated as unset and must not wipe secrets.
    monkeypatch.setenv("ARF_OPERATOR_EMAILS", "   ")
    monkeypatch.setenv("ARF_VIEWER_EMAILS", "")
    monkeypatch.setenv("ARF_ALLOWED_DOMAINS", "")
    assert auth.get_auth_context(user_override=user_secret_op).role == "operator"
    viewer_secret = {**user_secret_op, "email": "secret-view@firm.com"}
    assert auth.get_auth_context(user_override=viewer_secret).role == "viewer"


def test_secrets_public_read_respected_when_env_unset(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    _patch_secrets(
        monkeypatch,
        {
            "auth": _VALID_AUTH_SECRETS,
            "auth_policy": {"public_read": False, "operator_emails": ["op@firm.com"]},
        },
    )
    monkeypatch.setenv("ARF_PUBLIC_READ", "   ")
    ctx = auth.get_auth_context(user_override={"is_logged_in": False})
    assert ctx.public_read is False
    assert ctx.role == "unauthorized"

    # Explicit non-blank env var still overrides the secrets value.
    monkeypatch.setenv("ARF_PUBLIC_READ", "true")
    assert auth.get_auth_context(user_override={"is_logged_in": False}).role == "guest"


def test_discover_providers_ignores_root_client_kwargs():
    default_provider = {
        "redirect_uri": "https://stock.thekingfilter.com/oauth2callback",
        "cookie_secret": "c" * 32,
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "csec",
        "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration",
        "client_kwargs": {"prompt": "select_account"},
        "expose_tokens": ["email"],
    }
    providers, err = auth._discover_providers(default_provider)
    assert providers == ("default",)
    assert err is None


def test_partial_provider_error_is_rendered_with_valid_login_button(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("DATA_SOURCE", "gcs")
    auth_sec = {
        **_VALID_AUTH_SECRETS,
        "entra": {"client_id": "missing-other-credentials"},
    }
    _patch_secrets(monkeypatch, {"auth": auth_sec})
    ctx = auth.get_auth_context(user_override={"is_logged_in": False})
    assert ctx.configured_providers == ("google",)
    assert ctx.misconfigured_error is not None

    class _Sidebar:
        errors: list[str]
        labels: list[str]

        def __init__(self) -> None:
            self.errors = []
            self.labels = []

        def error(self, message: str) -> None:
            self.errors.append(message)

        def button(self, label: str, **kwargs: Any) -> bool:
            self.labels.append(label)
            return False

    sidebar = _Sidebar()
    auth.render_login_buttons(ctx, container=sidebar)
    assert any("Auth misconfiguration" in message for message in sidebar.errors)
    assert any("Sign in with Google" in label for label in sidebar.labels)


def test_screener_sql_validation_blocks_file_access_and_writes():
    from webapp import gemini

    ok_sql = (
        "SELECT s.ticker, s.name, s.arf FROM snapshots s "
        "JOIN technical_metrics t ON s.ticker = t.ticker AND s.as_of_date = t.as_of_date "
        "WHERE s.as_of_date = '2026-05-28' AND s.layer = 'L2' ORDER BY s.arf DESC"
    )
    assert gemini.validate_screener_sql(ok_sql)[0] is True
    assert gemini.validate_screener_sql(
        "WITH hi AS (SELECT ticker FROM snapshots WHERE arf > 70) SELECT * FROM hi"
    )[0] is True

    for bad in (
        "SELECT * FROM read_text('/app/.streamlit/secrets.toml')",
        "SELECT * FROM '/app/.streamlit/secrets.toml'",
        "SELECT * FROM glob('/app/*')",
        "SELECT * FROM other_table",
        "SELECT * FROM main.secrets",
        "SELECT * FROM snapshots; DROP TABLE snapshots",
        "PRAGMA database_list",
        "SELECT * FROM snapshots WHERE name = '/etc/passwd'",
        "-- Generated query was invalid",
        "DELETE FROM snapshots",
    ):
        assert gemini.validate_screener_sql(bad)[0] is False, bad


def test_router_filtering_and_apptest_enforced_gates(monkeypatch):
    from streamlit.util import calc_hash

    from webapp.app import _visible_page_specs

    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("ARF_AUTH_MODE", "enforced")
    _patch_secrets(monkeypatch, {"auth": _VALID_AUTH_SECRETS})

    guest_ctx = auth.get_auth_context(user_override={"is_logged_in": False})
    assert guest_ctx.role == "guest"
    guest_nav = _visible_page_specs("en", guest_ctx)
    guest_slugs = {s.get("url_path") for group in guest_nav.values() for s in group}
    assert "cio-desk" not in guest_slugs
    assert "technical-backtest" not in guest_slugs
    assert "system-admin" not in guest_slugs
    assert "valuation-leaderboard" in guest_slugs
    assert "System" not in guest_nav

    viewer_ctx = auth.AuthContext(
        mode="enforced",
        role="viewer",
        is_authenticated=True,
        email="v@firm.com",
        configured_providers=("google",),
    )
    viewer_nav = _visible_page_specs("en", viewer_ctx)
    viewer_slugs = {s.get("url_path") for group in viewer_nav.values() for s in group}
    assert "cio-desk" not in viewer_slugs
    assert "technical-backtest" in viewer_slugs
    assert "system-admin" not in viewer_slugs

    operator_ctx = auth.AuthContext(
        mode="enforced",
        role="operator",
        is_authenticated=True,
        email="op@firm.com",
        configured_providers=("google",),
    )
    op_nav = _visible_page_specs("en", operator_ctx)
    op_slugs = {s.get("url_path") for group in op_nav.values() for s in group}
    assert {"cio-desk", "technical-backtest", "system-admin"} <= op_slugs

    # End-to-end AppTest router check: guest attempting direct hash to system-admin
    # cannot render System Administration and lands on default page instead.
    app_path = Path(__file__).resolve().parents[1] / "webapp" / "app.py"
    at_guest = AppTest.from_file(app_path, default_timeout=30)
    at_guest._page_hash = calc_hash("system-admin")
    at_guest.run()
    assert not at_guest.exception
    assert all("System Administration" not in t.value for t in at_guest.title)
    assert any("Sign in with Google" in b.label for b in at_guest.sidebar.button)

    # Full-app AppTest when ARF_PUBLIC_READ=false stops cleanly at the Google Sign-In card.
    monkeypatch.setenv("ARF_PUBLIC_READ", "false")
    at_locked = AppTest.from_file(app_path, default_timeout=30)
    at_locked.run()
    assert not at_locked.exception
    btn_labels = [b.label for b in at_locked.button] + [b.label for b in at_locked.sidebar.button]
    assert any("Sign in with Google" in lbl for lbl in btn_labels)


def test_require_role_blocks_viewer_from_operator_seat(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("ARF_AUTH_MODE", "enforced")
    monkeypatch.setenv("ARF_VIEWER_EMAILS", "viewer@firm.com")
    _patch_secrets(monkeypatch, {"auth": _VALID_AUTH_SECRETS})

    script = """
import streamlit as st
from webapp import auth

ctx = auth.AuthContext(
    mode="enforced",
    role="viewer",
    is_authenticated=True,
    email="viewer@firm.com",
    configured_providers=("google",),
)
auth.require_role("operator", ctx=ctx, section_title="System Administration")
st.write("SECRET_OPERATOR_PAYLOAD")
"""
    at = AppTest.from_string(script, default_timeout=30)
    at.run()
    assert not at.exception
    rendered_text = " ".join(m.value for m in at.markdown) + " " + " ".join(w.value for w in at.warning)
    assert "SECRET_OPERATOR_PAYLOAD" not in rendered_text
    assert "Operator (CIO)" in rendered_text
    assert any("Sign out" in b.label for b in at.button)
