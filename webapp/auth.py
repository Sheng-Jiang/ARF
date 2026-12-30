"""OIDC authentication & role-based access control for the ARF Analyst Desktop.

Supports Google OAuth first (``[auth.google]``) and optional Microsoft Entra ID
(``[auth.entra]``) via Streamlit 1.68+ native OIDC (``st.login`` / ``st.user``).

Security invariants:
1. Production (``DATA_SOURCE=gcs``) ALWAYS runs in ``enforced`` mode — even if
   ``ARF_AUTH_MODE=local_operator`` is set in the environment — and fails closed
   to ``guest`` (or ``unauthorized`` when ``ARF_PUBLIC_READ=false``) if OIDC
   secrets are missing or malformed.
2. Local development & headless ``pytest`` / ``AppTest`` (``DATA_SOURCE=local``
   with no ``[auth]`` secrets configured) default to ``local_operator`` so local
   workflows and existing tests require zero OAuth callback setup unless
   ``ARF_AUTH_MODE=enforced`` is explicitly set.
3. Google OIDC tokens MUST carry ``email_verified=True``; Entra ID v2.0 tokens
   MUST carry non-empty organizational ``tid`` and ``oid`` claims.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import streamlit as st

log = logging.getLogger(__name__)

Role = Literal["unauthorized", "guest", "viewer", "operator"]
AuthMode = Literal["enforced", "local_operator"]

_ROLE_RANK: dict[Role, int] = {
    "unauthorized": 0,
    "guest": 1,
    "viewer": 2,
    "operator": 3,
}

_REQUIRED_PROVIDER_KEYS = ("client_id", "client_secret", "server_metadata_url")
# Microsoft consumer account (MSA) tenant GUID — consumer tokens are rejected.
_MSA_CONSUMER_TID = "9188040d-6c67-4c5b-b112-36a304b66dad"
# Streamlit OIDC keys that may live directly under [auth] but are not providers.
_NON_PROVIDER_AUTH_KEYS = frozenset({"client_kwargs", "expose_tokens"})

_PROVIDER_LABELS: dict[str, tuple[str, str]] = {
    "google": ("🔐 使用 Google 登录", "🔐 Sign in with Google"),
    "entra": ("🔐 使用 Microsoft 登录", "🔐 Sign in with Microsoft"),
    "default": ("🔐 单点登录 (SSO)", "🔐 Sign in with SSO"),
}


@dataclass(frozen=True)
class AuthPolicy:
    """Resolved authorization allowlists and public-read posture."""

    public_read: bool
    operator_emails: frozenset[str]
    viewer_emails: frozenset[str]
    allowed_domains: frozenset[str]


@dataclass(frozen=True)
class AuthContext:
    """Immutable per-request authentication and role state."""

    mode: AuthMode
    role: Role
    is_authenticated: bool
    email: str | None = None
    name: str | None = None
    provider: str | None = None
    public_read: bool = True
    configured_providers: tuple[str, ...] = ()
    misconfigured_error: str | None = None
    denial_reason: str | None = None


def _tr(zh: str, en: str) -> str:
    """Translate using active session language without circular top-level imports."""
    lang = str(st.session_state.get("lang", "en")).strip().lower()
    return zh if lang.startswith("zh") else en


def _parse_bool(raw: object, *, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    token = str(raw).strip().lower()
    if token in ("1", "true", "yes", "on"):
        return True
    if token in ("0", "false", "no", "off"):
        return False
    return default


def _parse_csv_or_iter(raw: object, *, strip_at: bool = False) -> frozenset[str]:
    if raw is None:
        return frozenset()
    items: Iterable[object]
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, Iterable):
        items = raw
    else:
        return frozenset()

    cleaned: set[str] = set()
    for item in items:
        token = str(item).strip().lower()
        if strip_at:
            token = token.lstrip("@")
        if not token or token.startswith("replace_with_"):
            continue
        cleaned.add(token)
    return frozenset(cleaned)


def _read_secrets_section(section: str) -> Mapping[str, Any] | None:
    """Safely read a top-level mapping from ``st.secrets`` without raising when absent."""
    try:
        val = st.secrets.get(section)
    except Exception:  # noqa: BLE001 — missing secrets.toml raises StreamlitSecretNotFoundError
        return None
    if isinstance(val, Mapping):
        return val
    return None


def _is_placeholder(val: object) -> bool:
    text = str(val or "").strip()
    return not text or text.upper().startswith("REPLACE_WITH_")


def _discover_providers(auth_sec: Mapping[str, Any] | None) -> tuple[tuple[str, ...], str | None]:
    """Validate ``[auth]`` secrets and return ``(provider_names, error_message)``."""
    if auth_sec is None:
        return (), "Missing [auth] configuration in .streamlit/secrets.toml."

    redirect_uri = str(auth_sec.get("redirect_uri") or "").strip()
    cookie_secret = str(auth_sec.get("cookie_secret") or "").strip()
    if _is_placeholder(redirect_uri) or not redirect_uri.startswith(("http://", "https://")):
        return (), "Invalid or missing [auth].redirect_uri (must be an absolute http/https URL)."
    if _is_placeholder(cookie_secret) or len(cookie_secret) < 16:
        return (), "Invalid or missing [auth].cookie_secret (must be at least 16 characters)."

    # Known root-level single-provider keys (client_id/client_secret/...) take
    # precedence over sub-table scanning; Streamlit's documented nested
    # `client_kwargs = {...}` / `expose_tokens` keys are not providers.
    sub_tables = {
        k: v
        for k, v in auth_sec.items()
        if isinstance(v, Mapping) and k not in _NON_PROVIDER_AUTH_KEYS
    }
    if sub_tables:
        valid: list[str] = []
        errors: list[str] = []
        for name, cfg in sub_tables.items():
            if "_" in name:
                errors.append(
                    f"Provider '{name}' contains an underscore (Streamlit OIDC requires names like 'google' or 'entra')."
                )
                continue
            missing = [k for k in _REQUIRED_PROVIDER_KEYS if _is_placeholder(cfg.get(k))]
            if missing:
                errors.append(f"Provider '{name}' is missing required keys: {missing}.")
                continue
            valid.append(name)

        # Keep deterministic ordering with Google primary.
        priority = {"google": 0, "entra": 1}
        ordered = tuple(sorted(valid, key=lambda n: (priority.get(n, 99), n)))
        if ordered:
            return ordered, ("; ".join(errors) if errors else None)
        return (), ("; ".join(errors) or "No valid OIDC provider configured under [auth].")

    # Unnamed single-provider fallback directly inside [auth].
    missing_default = [k for k in _REQUIRED_PROVIDER_KEYS if _is_placeholder(auth_sec.get(k))]
    if missing_default:
        return (), f"Default [auth] provider is missing required keys: {missing_default}."
    return ("default",), None


def _env_override(name: str) -> str | None:
    """Return the env var value, treating unset and blank/whitespace as ``None``."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    return raw


def _load_auth_policy() -> AuthPolicy:
    """Resolve role policy from ``[auth_policy]`` secrets overlaid by environment variables."""
    sec = _read_secrets_section("auth_policy") or {}

    raw_public = _env_override("ARF_PUBLIC_READ")
    public_read = (
        _parse_bool(raw_public, default=True)
        if raw_public is not None
        else _parse_bool(sec.get("public_read"), default=True)
    )

    op_secrets = _parse_csv_or_iter(sec.get("operator_emails"))
    raw_op_env = _env_override("ARF_OPERATOR_EMAILS")
    operator_emails = _parse_csv_or_iter(raw_op_env) if raw_op_env is not None else op_secrets

    vw_secrets = _parse_csv_or_iter(sec.get("viewer_emails"))
    raw_vw_env = _env_override("ARF_VIEWER_EMAILS")
    viewer_emails = _parse_csv_or_iter(raw_vw_env) if raw_vw_env is not None else vw_secrets

    dom_secrets = _parse_csv_or_iter(sec.get("allowed_domains"), strip_at=True)
    raw_dom_env = _env_override("ARF_ALLOWED_DOMAINS")
    allowed_domains = _parse_csv_or_iter(raw_dom_env, strip_at=True) if raw_dom_env is not None else dom_secrets

    return AuthPolicy(
        public_read=public_read,
        operator_emails=operator_emails,
        viewer_emails=viewer_emails,
        allowed_domains=allowed_domains,
    )


def _uget(user_obj: Any, key: str) -> Any:
    if isinstance(user_obj, Mapping):
        return user_obj.get(key)
    getter = getattr(user_obj, "get", None)
    if callable(getter):
        try:
            return getter(key)
        except Exception:  # noqa: BLE001
            pass
    return getattr(user_obj, key, None)


def _is_user_logged_in(user_obj: Any) -> bool:
    if user_obj is None:
        return False
    try:
        flag = getattr(user_obj, "is_logged_in", None)
        if flag is None and isinstance(user_obj, Mapping):
            flag = user_obj.get("is_logged_in")
        return bool(flag)
    except Exception:  # noqa: BLE001
        return False


def _extract_verified_identity(
    user_obj: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Validate OIDC ID-token claims and return ``(email, name, provider, denial_reason)``."""
    iss = str(_uget(user_obj, "iss") or "").strip().lower()
    raw_email = str(_uget(user_obj, "email") or "").strip().lower()
    pref_user = str(_uget(user_obj, "preferred_username") or "").strip().lower()
    display_name = str(_uget(user_obj, "name") or "").strip() or None
    email_verified = _uget(user_obj, "email_verified")

    if email_verified is not None:
        is_verified = email_verified is True or str(email_verified).strip().lower() == "true"
        if not is_verified:
            return None, display_name, None, "Identity provider reported an unverified email address."

    # 1. Google OIDC
    if "accounts.google.com" in iss:
        is_verified = email_verified is True or str(email_verified).strip().lower() == "true"
        if not is_verified:
            return None, display_name, "google", "Google account email is not verified."
        if "@" not in raw_email:
            return None, display_name, "google", "Google ID token did not include a valid email claim."
        return raw_email, display_name, "google", None

    # 2. Microsoft Entra ID v2.0
    if "login.microsoftonline.com" in iss or "sts.windows.net" in iss:
        tid = str(_uget(user_obj, "tid") or "").strip().lower()
        oid = str(_uget(user_obj, "oid") or "").strip()
        if not tid or not oid:
            return None, display_name, "entra", "Entra ID token is missing required tid/oid claims."
        if tid == _MSA_CONSUMER_TID:
            return None, display_name, "entra", "Consumer Microsoft accounts (MSA) are not permitted."
        candidate = raw_email if "@" in raw_email else pref_user
        if "@" not in candidate:
            return None, display_name, "entra", "Entra ID token did not include a verified work email."
        return candidate, display_name, "entra", None

    # 3. Generic OIDC provider fallback: require explicit email_verified=True
    is_verified = email_verified is True or str(email_verified).strip().lower() == "true"
    if "@" in raw_email and is_verified:
        return raw_email, display_name, "oidc", None

    return None, display_name, None, "OIDC token lacks a verified email claim."


def _resolve_auth_mode(has_valid_providers: bool) -> AuthMode:
    data_source = os.getenv("DATA_SOURCE", "local").strip().lower()
    raw_mode = os.getenv("ARF_AUTH_MODE", "auto").strip().lower()

    if data_source == "gcs":
        if raw_mode == "local_operator":
            log.warning(
                "Ignoring ARF_AUTH_MODE=local_operator because DATA_SOURCE=gcs requires enforced OIDC."
            )
        return "enforced"

    if raw_mode == "enforced":
        return "enforced"
    if raw_mode == "local_operator":
        return "local_operator"
    # "auto": enforce locally when valid [auth] secrets exist, else zero-friction local_operator.
    return "enforced" if has_valid_providers else "local_operator"


def get_auth_context(*, user_override: Any = None) -> AuthContext:
    """Compute the current session's authentication context and role."""
    policy = _load_auth_policy()
    auth_sec = _read_secrets_section("auth")
    providers, config_error = _discover_providers(auth_sec)
    mode = _resolve_auth_mode(bool(providers))

    if mode == "local_operator":
        return AuthContext(
            mode="local_operator",
            role="operator",
            is_authenticated=True,
            email="local@localhost",
            name="Local Operator",
            provider="local",
            public_read=policy.public_read,
            configured_providers=providers,
        )

    # Enforced mode: fail closed when OIDC secrets are absent or invalid.
    if not providers:
        if config_error:
            log.error("OIDC authentication misconfigured: %s", config_error)
        fallback_role: Role = "guest" if policy.public_read else "unauthorized"
        return AuthContext(
            mode="enforced",
            role=fallback_role,
            is_authenticated=False,
            public_read=policy.public_read,
            configured_providers=(),
            misconfigured_error=config_error or "OIDC authentication is not configured.",
        )

    if config_error:
        log.error("OIDC authentication partially misconfigured: %s", config_error)

    user_obj = user_override if user_override is not None else getattr(st, "user", None)
    if not _is_user_logged_in(user_obj):
        unauth_role: Role = "guest" if policy.public_read else "unauthorized"
        return AuthContext(
            mode="enforced",
            role=unauth_role,
            is_authenticated=False,
            public_read=policy.public_read,
            configured_providers=providers,
            misconfigured_error=config_error,
        )

    email, name, provider, denial = _extract_verified_identity(user_obj)
    if email is None:
        raw_hint = str(_uget(user_obj, "email") or _uget(user_obj, "preferred_username") or "").strip() or None
        return AuthContext(
            mode="enforced",
            role="unauthorized",
            is_authenticated=True,
            email=raw_hint,
            name=name,
            provider=provider,
            public_read=policy.public_read,
            configured_providers=providers,
            misconfigured_error=config_error,
            denial_reason=denial,
        )

    domain = email.rsplit("@", 1)[1]
    if email in policy.operator_emails:
        resolved_role: Role = "operator"
        denial_msg = None
    elif (
        "*" in policy.viewer_emails
        or email in policy.viewer_emails
        or domain in policy.allowed_domains
    ):
        resolved_role = "viewer"
        denial_msg = None
    else:
        resolved_role = "unauthorized"
        denial_msg = f"Account '{email}' is not on the authorized operator or viewer allowlist."

    return AuthContext(
        mode="enforced",
        role=resolved_role,
        is_authenticated=True,
        email=email,
        name=name,
        provider=provider,
        public_read=policy.public_read,
        configured_providers=providers,
        misconfigured_error=config_error,
        denial_reason=denial_msg,
    )


def has_role(min_role: Role, ctx: AuthContext | None = None) -> bool:
    """Return True when the session meets or exceeds *min_role*."""
    active = ctx if ctx is not None else get_auth_context()
    return _ROLE_RANK[active.role] >= _ROLE_RANK[min_role]


def can_view_protected(ctx: AuthContext | None = None) -> bool:
    """Return True for signed-in ``viewer`` and ``operator`` sessions."""
    return has_role("viewer", ctx)


def can_operate(ctx: AuthContext | None = None) -> bool:
    """Return True strictly for ``operator`` sessions (mutations & paid compute)."""
    return has_role("operator", ctx)


def render_login_buttons(
    ctx: AuthContext | None = None,
    *,
    container: Any = None,
    key_prefix: str = "arf_login",
) -> None:
    """Render OIDC sign-in button(s) for all configured providers."""
    active = ctx if ctx is not None else get_auth_context()
    host = container if container is not None else st

    if not active.configured_providers:
        host.caption(
            _tr(
                "⚠️ 尚未挂载 OAuth 登录凭据（`arf-webapp-auth-secrets`）。受保护视图当前已安全锁定。",
                "⚠️ OAuth credentials (`arf-webapp-auth-secrets`) are not mounted yet. Protected views remain locked.",
            )
        )
        if active.misconfigured_error:
            host.error(
                _tr(
                    f"认证配置错误：{active.misconfigured_error}",
                    f"Auth misconfiguration: {active.misconfigured_error}",
                )
            )
        return

    for provider in active.configured_providers:
        zh_lbl, en_lbl = _PROVIDER_LABELS.get(
            provider,
            (f"🔐 使用 {provider.title()} 登录", f"🔐 Sign in with {provider.title()}"),
        )
        if host.button(
            _tr(zh_lbl, en_lbl),
            key=f"{key_prefix}_{provider}",
            use_container_width=True,
            type="primary" if provider == active.configured_providers[0] else "secondary",
        ):
            if provider == "default":
                st.login()
            else:
                st.login(provider)


def render_account_sidebar(ctx: AuthContext | None = None) -> AuthContext:
    """Render the compact identity & sign-in/sign-out card at the top of the sidebar."""
    active = ctx if ctx is not None else get_auth_context()

    if active.mode == "local_operator":
        st.sidebar.caption(
            _tr("🛠️ 本地开发模式 · Operator", "🛠️ Local Dev · Operator")
        )
        return active

    if active.is_authenticated:
        ident = active.name or active.email or _tr("已登录用户", "Signed-in User")
        role_badge = {
            "operator": _tr("Operator · 投资总监", "Operator · CIO"),
            "viewer": _tr("Viewer · 只读访客", "Viewer · Read-Only"),
            "unauthorized": _tr("未授权账号", "Unauthorized"),
            "guest": _tr("公开访客", "Guest"),
        }[active.role]
        icon = "🛡️" if active.role == "operator" else ("👁️" if active.role == "viewer" else "⛔")
        st.sidebar.markdown(f"**{icon} {ident}**")
        st.sidebar.caption(
            f"{role_badge}" + (f" · `{active.email}`" if active.email and active.name else "")
        )
        if st.sidebar.button(
            _tr("退出登录", "Sign out"),
            key="arf_sidebar_logout",
            use_container_width=True,
        ):
            st.logout()
    else:
        st.sidebar.caption(
            _tr(
                "🔓 公开投研视图 · 登录解锁实盘账本与实验室",
                "🔓 Public Research View · Sign in for Books & Lab",
            )
        )
        render_login_buttons(active, container=st.sidebar, key_prefix="arf_sidebar_login")

    st.sidebar.divider()
    return active


def require_role(
    min_role: Role,
    *,
    ctx: AuthContext | None = None,
    section_title: str | None = None,
    stop: bool = True,
) -> bool:
    """Enforce *min_role* at the top of a view or tab.

    When unauthorized, renders a clean institutional sign-in or access-denied
    card. Calls ``st.stop()`` when *stop* is True (use ``stop=False`` inside a
    tab so sibling public tabs on the same page still render).
    """
    active = ctx if ctx is not None else get_auth_context()
    if has_role(min_role, active):
        return True

    role_label = (
        _tr("Operator（投资总监）", "Operator (CIO)")
        if min_role == "operator"
        else _tr("Viewer（授权访客）", "Viewer (Authorized Partner)")
    )
    heading = section_title or _tr("受保护的工作台席位", "Protected Analyst Seat")

    with st.container(border=True):
        st.markdown(f"### 🔒 {heading}")
        if not active.is_authenticated:
            st.markdown(
                _tr(
                    f"此模块需要 **{role_label}** 权限。请使用授权的 Google 账号登录以继续。",
                    f"This seat requires **{role_label}** access. Sign in with an authorized Google account to continue.",
                )
            )
            c_btn, _ = st.columns([1, 2])
            with c_btn:
                render_login_buttons(active, key_prefix=f"gate_{min_role}_{heading[:16]}")
        else:
            acct = active.email or _tr("当前账号", "current account")
            st.warning(
                _tr(
                    f"当前登录账号 `{acct}` 权限不足（需要 **{role_label}**）。",
                    f"Signed-in account `{acct}` does not have **{role_label}** access.",
                )
            )
            if active.denial_reason:
                st.caption(active.denial_reason)
            c_out, _ = st.columns([1, 3])
            with c_out:
                if st.button(
                    _tr("切换账号 / 退出登录", "Switch account / Sign out"),
                    key=f"gate_logout_{min_role}_{heading[:16]}",
                    use_container_width=True,
                ):
                    st.logout()

    if stop:
        st.stop()
    return False


def render_operator_action_hint(action_label: str | None = None) -> None:
    """Subtle inline caption shown in place of operator-only mutation/LLM buttons."""
    target = action_label or _tr("此操作", "This action")
    st.caption(
        _tr(
            f"🔒 {target}仅限 Operator（投资总监）账号执行。",
            f"🔒 {target} is restricted to Operator (CIO) accounts.",
        )
    )

