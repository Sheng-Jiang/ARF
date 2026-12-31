#!/usr/bin/env bash
#
# setup_oauth_secret.sh — Idempotently create/update the GCP Secret Manager
# secret (`arf-webapp-auth-secrets`) holding Streamlit's OIDC `secrets.toml`
# and grant `roles/secretmanager.secretAccessor` to the `arf-webapp` Cloud Run
# runtime service account.
#
# Prerequisites:
#   1. Copy `.streamlit/secrets.toml.example` -> `.streamlit/secrets.toml`
#      (gitignored) and fill in your Google OAuth Client ID, Client Secret,
#      random 64-hex `cookie_secret`, and `operator_emails`.
#   2. Register Authorized Redirect URI in Google Cloud Console:
#        https://stock.thekingfilter.com/oauth2callback
#
# Usage:
#   scripts/setup_oauth_secret.sh --dry-run
#   scripts/setup_oauth_secret.sh --from-file .streamlit/secrets.toml
#
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-ai-rf-497701}"
REGION="${REGION:-asia-east1}"
SERVICE="${SERVICE:-arf-webapp}"
SECRET_NAME="${SECRET_NAME:-arf-webapp-auth-secrets}"
SECRETS_FILE=".streamlit/secrets.toml"
DRY_RUN=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --from-file)
            SECRETS_FILE="${2:-}"
            if [[ -z "${SECRETS_FILE}" ]]; then
                echo "error: --from-file requires a path" >&2
                exit 2
            fi
            shift 2
            ;;
        --help|-h)
            sed -n '2,18p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

# Validate TOML structure and ensure no placeholder values remain before uploading
# (never prints secret values).
validate_secrets_file() {
    local file="$1"
    if [[ ! -f "${file}" ]]; then
        echo "error: secrets file not found: ${file}" >&2
        echo "hint: cp .streamlit/secrets.toml.example .streamlit/secrets.toml and fill in Google OAuth values." >&2
        exit 2
    fi
    python3 - "${file}" <<'PY'
import sys, tomllib
from pathlib import Path

path = Path(sys.argv[1])
data = tomllib.loads(path.read_text(encoding="utf-8"))
auth = data.get("auth")
if not isinstance(auth, dict):
    raise SystemExit("error: missing [auth] table in secrets file")
for key in ("redirect_uri", "cookie_secret"):
    val = str(auth.get(key) or "").strip()
    if not val or val.upper().startswith("REPLACE_WITH_"):
        raise SystemExit(f"error: [auth].{key} is missing or still a placeholder")
if len(str(auth["cookie_secret"]).strip()) < 16:
    raise SystemExit("error: [auth].cookie_secret must be at least 16 characters")

sub_providers = {
    k: v
    for k, v in auth.items()
    if isinstance(v, dict) and k not in ("client_kwargs", "expose_tokens")
}
if not sub_providers:
    for req in ("client_id", "client_secret", "server_metadata_url"):
        val = str(auth.get(req) or "").strip()
        if not val or val.upper().startswith("REPLACE_WITH_"):
            raise SystemExit(f"error: [auth].{req} is missing or still a placeholder (default provider)")
else:
    for pname, pcfg in sub_providers.items():
        if "_" in pname:
            raise SystemExit(f"error: provider '{pname}' contains '_' (use 'google' or 'entra')")
        for req in ("client_id", "client_secret", "server_metadata_url"):
            val = str(pcfg.get(req) or "").strip()
            if not val or val.upper().startswith("REPLACE_WITH_"):
                raise SystemExit(f"error: [auth.{pname}].{req} is missing or still a placeholder")

policy = data.get("auth_policy") or {}
ops = [
    str(e).strip()
    for e in (policy.get("operator_emails") or [])
    if str(e).strip() and not str(e).strip().upper().startswith("REPLACE_WITH_")
]
if not ops:
    raise SystemExit("error: [auth_policy].operator_emails must contain at least one real operator email")

print(f"Validated {path}: providers={list(sub_providers.keys())}, operators={len(ops)}")
PY
}

run_gcloud() {
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        printf '[dry-run] gcloud'
        printf ' %q' "$@"
        printf '\n'
        return 0
    fi
    CLOUDSDK_METRICS_ENVIRONMENT="${CLOUDSDK_METRICS_ENVIRONMENT:+$CLOUDSDK_METRICS_ENVIRONMENT }datacloud.antigravity" \
        gcloud "$@"
}

if [[ "${DRY_RUN}" -eq 1 && ! -f "${SECRETS_FILE}" ]]; then
    echo "[dry-run] (${SECRETS_FILE} not created yet — skipping local TOML validation)"
else
    validate_secrets_file "${SECRETS_FILE}"
fi

if [[ "${DRY_RUN}" -eq 0 ]]; then
    if ! CLOUDSDK_METRICS_ENVIRONMENT="${CLOUDSDK_METRICS_ENVIRONMENT:+$CLOUDSDK_METRICS_ENVIRONMENT }datacloud.antigravity" \
        gcloud secrets describe "${SECRET_NAME}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        run_gcloud secrets create "${SECRET_NAME}" \
            --project="${PROJECT_ID}" \
            --replication-policy="automatic"
    fi
else
    run_gcloud secrets create "${SECRET_NAME}" --project="${PROJECT_ID}" --replication-policy="automatic"
fi

run_gcloud secrets versions add "${SECRET_NAME}" \
    --project="${PROJECT_ID}" \
    --data-file="${SECRETS_FILE}"

# Resolve the Cloud Run runtime service account (falls back to default compute SA).
RUNTIME_SA=""
if [[ "${DRY_RUN}" -eq 0 ]]; then
    RUNTIME_SA="$(
        CLOUDSDK_METRICS_ENVIRONMENT="${CLOUDSDK_METRICS_ENVIRONMENT:+$CLOUDSDK_METRICS_ENVIRONMENT }datacloud.antigravity" \
            gcloud run services describe "${SERVICE}" \
                --project="${PROJECT_ID}" \
                --region="${REGION}" \
                --format='value(spec.template.spec.serviceAccountName)' 2>/dev/null || true
    )"
    if [[ -z "${RUNTIME_SA}" ]]; then
        PROJECT_NUM="$(
            CLOUDSDK_METRICS_ENVIRONMENT="${CLOUDSDK_METRICS_ENVIRONMENT:+$CLOUDSDK_METRICS_ENVIRONMENT }datacloud.antigravity" \
                gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)'
        )"
        RUNTIME_SA="${PROJECT_NUM}-compute@developer.gserviceaccount.com"
    fi
else
    RUNTIME_SA="<arf-webapp-runtime-sa>"
fi

IAM_ARGS=(
    secrets add-iam-policy-binding "${SECRET_NAME}"
    --project="${PROJECT_ID}"
    --member="serviceAccount:${RUNTIME_SA}"
    --role="roles/secretmanager.secretAccessor"
)
if [[ "${DRY_RUN}" -eq 1 ]]; then
    run_gcloud "${IAM_ARGS[@]}"
else
    run_gcloud "${IAM_ARGS[@]}" >/dev/null
fi

echo "Done. Secret '${SECRET_NAME}' is ready to be mounted at /app/.streamlit/secrets.toml on ${SERVICE}."

